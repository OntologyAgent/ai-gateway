//! admin_apply · dry-run 计划：遍历变更文档算差异、生成快照视图并判断是否需要重载。

use super::*;

/// 同一变更文档内某用户在某组织的成员关系有效状态（按文档顺序累计，覆盖改前库状态）。
#[derive(Clone, Copy)]
enum DocOrgMemberState {
    Enabled,
    Disabled,
    Removed,
}

pub(super) async fn plan(pool: &SqlitePool, doc: &ChangeDoc) -> Result<Report, sqlx::Error> {
    let display = DisplayColumns::detect(pool).await;
    plan_with(pool, doc, display, false)
        .await
        .map(|(report, _)| report)
}

/// 校验并算差异。`issuing` = 这是 apply、会写库：签发操作在这一遍里就把明文生成出来，
/// 差异里的前缀、创建时间取自它；预览不生成明文，这两项留空。
///
/// 第二个返回值与 `doc.ops` 按下标一一对应：是签发操作的位置放着定下来的签发材料，其余为 None。
pub(super) async fn plan_with(
    pool: &SqlitePool,
    doc: &ChangeDoc,
    display: DisplayColumns,
    issuing: bool,
) -> Result<(Report, Vec<Option<KeyDraft>>), sqlx::Error> {
    let mut report = Report::empty("plan", &doc.change_id);
    let mut issued: Vec<Option<KeyDraft>> = doc.ops.iter().map(|_| None).collect();
    // #543：同一份变更文档内按顺序累计组织成员关系的有效状态，后续团队成员操作据此
    // 认可「先入组织再入团队」；仅记录本操作校验通过的写入，后续停用/移除会撤销累计。
    let mut doc_org_members: std::collections::HashMap<(String, String), DocOrgMemberState> =
        std::collections::HashMap::new();

    for (index, op) in doc.ops.iter().enumerate() {
        let errors_before = report.errors.len();
        report.errors.extend(validate_op(op, display));
        match op {
            Op::ProviderUpsert {
                id,
                name,
                credential_ref,
                enabled,
                logo,
                logo_color,
                provider_type,
                website,
                api_key_url,
                sort_order,
            } => {
                let before = existing_provider(pool, id, display).await?;
                report.changes.push(Change {
                    op: "provider.upsert".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: to_value(&ProviderRow {
                        id: id.clone(),
                        name: name.clone(),
                        credential_ref: credential_ref.clone(),
                        enabled: *enabled,
                        logo: logo.clone(),
                        logo_color: logo_color.clone(),
                        provider_type: provider_type.clone(),
                        website: website.clone(),
                        api_key_url: api_key_url.clone(),
                        sort_order: *sort_order,
                    }),
                });
            }
            Op::ProviderSetSecret { id, secret } => {
                // 报告与审计只出现掩码与指纹；密文与明文都不进这两处。
                let before = existing_provider(pool, id, display).await?;
                if before.is_none() {
                    report.errors.push(format!("接入方不存在：{id}"));
                }
                report.changes.push(Change {
                    op: "provider.set_secret".into(),
                    id: id.clone(),
                    secret: None,
                    before: None,
                    after: Some(serde_json::json!({
                        "credential_hint": crate::secret_box::hint(secret),
                        "credential_fingerprint": crate::secret_box::fingerprint(secret),
                    })),
                });
            }
            Op::ProviderDisable { id } => {
                let before = existing_provider(pool, id, display).await?;
                if before.is_none() {
                    report.errors.push(format!("接入方不存在：{id}"));
                }
                report.changes.push(Change {
                    op: "provider.disable".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: None,
                });
            }
            Op::EndpointUpsert {
                id,
                provider_id,
                model_name,
                native_format,
                upstream_model,
                base_url,
                model_kind,
                priority,
                enabled,
                model_version,
                context_window,
                max_output_tokens,
                input_modalities,
                effort_levels,
                effort_default,
                mcp_bridge_enabled,
            } => {
                if !provider_exists(pool, provider_id).await? {
                    report.errors.push(format!("接入方不存在：{provider_id}"));
                }
                let before = existing_endpoint(pool, id, display).await?;
                report.changes.push(Change {
                    op: "endpoint.upsert".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: to_value(&EndpointRow {
                        id: id.clone(),
                        provider_id: provider_id.clone(),
                        model_name: model_name.clone(),
                        native_format: native_format.clone(),
                        upstream_model: upstream_model.clone(),
                        base_url: base_url.clone(),
                        model_kind: model_kind.clone(),
                        priority: *priority,
                        enabled: *enabled,
                        model_version: model_version.clone(),
                        context_window: *context_window,
                        max_output_tokens: *max_output_tokens,
                        input_modalities: list_value(input_modalities.as_deref()),
                        effort_levels: list_value(effort_levels.as_deref()),
                        effort_default: effort_default.clone(),
                        mcp_bridge_enabled: mcp_bridge_enabled
                            .or_else(|| before.as_ref().and_then(|row| row.mcp_bridge_enabled)),
                    }),
                });
            }
            Op::EndpointDisable { id } => {
                let before = existing_endpoint(pool, id, display).await?;
                if before.is_none() {
                    report.errors.push(format!("接入点不存在：{id}"));
                }
                report.changes.push(Change {
                    op: "endpoint.disable".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: None,
                });
            }
            Op::OrgUpsert {
                id,
                tenant_id,
                kind,
                enabled,
                name,
                cost_center,
                contact_name,
                contact_email,
                models,
            } => {
                let before = existing_org(pool, id, display).await?;
                // 撞上已有编号按修改处理，但类型与租户必须和库里一致
                if let Some(before) = &before {
                    if before.kind != *kind {
                        report.errors.push(format!(
                            "组织类型建好后不可修改（{id} 现在是 {}，不能改成 {kind}）",
                            before.kind
                        ));
                    }
                    if before.tenant_id != *tenant_id {
                        report.errors.push(format!(
                            "组织所属租户建好后不可修改（{id} 现在是 {}，不能改成 {tenant_id}）",
                            before.tenant_id
                        ));
                    }
                    // #140：已停用组织不得修改或清空模型上限（规范化名单比较，NULL 视同空名单）
                    if !before.enabled {
                        if let Some(requested) = models {
                            let current = normalized_org_models(before.models.as_ref());
                            let wanted = normalized_models_list(requested);
                            if wanted != current {
                                report.errors.push(format!(
                                    "组织 {id} 已停用，不能修改或清空模型上限；请先启用组织，再修改模型名单"
                                ));
                            }
                        }
                    }
                }
                report.changes.push(Change {
                    op: "org.upsert".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: to_value(&OrgRow {
                        id: id.clone(),
                        tenant_id: tenant_id.clone(),
                        kind: kind.clone(),
                        enabled: *enabled,
                        name: name.clone(),
                        cost_center: cost_center.clone(),
                        contact_name: contact_name.clone(),
                        contact_email: contact_email.clone(),
                        models: models
                            .as_ref()
                            .map(|list| serde_json::json!(list))
                            .or_else(|| before.as_ref().and_then(|row| row.models.clone())),
                    }),
                });
            }
            Op::OrgDisable { id } => {
                let before = existing_org(pool, id, display).await?;
                if before.is_none() {
                    report.errors.push(format!("组织不存在：{id}"));
                }
                report.changes.push(Change {
                    op: "org.disable".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: None,
                });
            }
            Op::OrgDelete { id } => {
                let mut conn = pool.acquire().await?;
                let check = org_delete_check(&mut conn, id, display).await?;
                drop(conn);
                let before = check.row.as_ref().and_then(to_value);
                report.errors.extend(check.errors);
                let index = report.changes.len();
                report.changes.push(Change {
                    op: "org.delete".into(),
                    id: id.clone(),
                    secret: None,
                    before,
                    after: None,
                });
                if let Some(info) = check.info {
                    report.org_deletes.insert(index, info);
                }
            }
            Op::UserUpsert {
                id,
                tenant_id,
                kind,
                login_name,
                display_name,
                enabled,
                status,
            } => {
                let before = if display.users {
                    existing_user(pool, id).await?
                } else {
                    None
                };
                if let Some(before) = &before {
                    if before.kind != *kind {
                        report.errors.push(format!(
                            "用户类型建好后不可修改（{id} 现在是 {}，不能改成 {kind}）",
                            before.kind
                        ));
                    }
                    if before.tenant_id != *tenant_id {
                        report.errors.push(format!(
                            "用户所属租户建好后不可修改（{id} 现在是 {}，不能改成 {tenant_id}）",
                            before.tenant_id
                        ));
                    }
                    let stays_enabled = *enabled && status.as_str() != "disabled";
                    if display.users
                        && display.org_memberships
                        && user_enabled(before)
                        && !stays_enabled
                    {
                        let mut conn = pool.acquire().await?;
                        report
                            .errors
                            .extend(user_disable_last_admin_errors(&mut conn, id).await?);
                    }
                }
                report.changes.push(Change {
                    op: "user.upsert".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: to_value(&UserRow {
                        id: id.clone(),
                        tenant_id: tenant_id.clone(),
                        kind: kind.clone(),
                        login_name: login_name.clone(),
                        display_name: display_name.clone(),
                        enabled: *enabled,
                        status: status.clone(),
                    }),
                });
            }
            Op::UserDisable { id } => {
                let before = if display.users {
                    existing_user(pool, id).await?
                } else {
                    None
                };
                if before.is_none() {
                    report.errors.push(format!("用户不存在：{id}"));
                }
                if let Some(before) = &before {
                    if display.users && display.org_memberships && user_enabled(before) {
                        let mut conn = pool.acquire().await?;
                        report
                            .errors
                            .extend(user_disable_last_admin_errors(&mut conn, id).await?);
                    }
                }
                let after = before.clone().map(|mut row| {
                    row.enabled = false;
                    row.status = "disabled".into();
                    row
                });
                report.changes.push(Change {
                    op: "user.disable".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: after.as_ref().and_then(to_value),
                });
            }
            Op::UserEnable { id } => {
                let before = if display.users {
                    existing_user(pool, id).await?
                } else {
                    None
                };
                if before.is_none() {
                    report.errors.push(format!("用户不存在：{id}"));
                }
                let after = before.clone().map(|mut row| {
                    row.enabled = true;
                    row.status = "active".into();
                    row
                });
                report.changes.push(Change {
                    op: "user.enable".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: after.as_ref().and_then(to_value),
                });
            }
            Op::UserDelete { id } => {
                let before = existing_user(pool, id).await?;
                if before.is_none() {
                    report.errors.push(format!("用户不存在：{id}"));
                }
                report.changes.push(Change {
                    op: "user.delete".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: None,
                });
            }
            Op::UserMerge {
                source_user_id,
                target_user_id,
            } => {
                let source = if display.users {
                    existing_user(pool, source_user_id).await?
                } else {
                    None
                };
                let target = if display.users {
                    existing_user(pool, target_user_id).await?
                } else {
                    None
                };
                if display.users {
                    if source.is_none() {
                        report
                            .errors
                            .push(format!("待合并用户不存在：{source_user_id}"));
                    }
                    if target.is_none() {
                        report
                            .errors
                            .push(format!("目标用户不存在：{target_user_id}"));
                    }
                    if let Some(target) = &target {
                        if !target.enabled || target.status == "disabled" {
                            report.errors.push(format!(
                                "目标用户已停用，不能作为合并目标：{target_user_id}（先启用目标用户再来）"
                            ));
                        }
                    }
                }
                let mut key_ids: Vec<String> = Vec::new();
                let mut org_ids: Vec<String> = Vec::new();
                let mut team_ids: Vec<String> = Vec::new();
                if display.users
                    && display.org_memberships
                    && display.team_memberships
                    && display.key.ownership_ready()
                    && source.is_some()
                    && target.is_some()
                {
                    let mut conn = pool.acquire().await?;
                    key_ids = sqlx::query_scalar(
                        "SELECT id FROM virtual_keys WHERE user_id = ?1 ORDER BY id",
                    )
                    .bind(source_user_id)
                    .fetch_all(&mut *conn)
                    .await?;
                    org_ids = sqlx::query_scalar(
                        "SELECT organization_id FROM organization_memberships WHERE user_id = ?1 ORDER BY organization_id",
                    )
                    .bind(source_user_id)
                    .fetch_all(&mut *conn)
                    .await?;
                    team_ids = sqlx::query_scalar(
                        "SELECT team_id FROM team_memberships WHERE user_id = ?1 ORDER BY team_id",
                    )
                    .bind(source_user_id)
                    .fetch_all(&mut *conn)
                    .await?;
                }
                let before = match (&source, &target) {
                    (Some(source), Some(target)) => Some(serde_json::json!({
                        "source_user": source,
                        "target_user": target,
                    })),
                    _ => None,
                };
                let after = target.as_ref().map(|target| {
                    serde_json::json!({
                        "target_user": target,
                        "moved_key_ids": key_ids,
                        "merged_org_ids": org_ids,
                        "merged_team_ids": team_ids,
                    })
                });
                report.changes.push(Change {
                    op: "user.merge".into(),
                    id: format!("{source_user_id}->{target_user_id}"),
                    secret: None,
                    before,
                    after,
                });
            }
            Op::OrgMemberUpsert {
                user_id,
                organization_id,
                user_role,
                enabled,
            } => {
                let before = if display.org_memberships {
                    existing_org_member(pool, user_id, organization_id).await?
                } else {
                    None
                };
                if display.users && display.org_memberships {
                    let mut conn = pool.acquire().await?;
                    let user = existing_user(&mut *conn, user_id).await?;
                    let org = org_tenant_and_enabled(&mut *conn, organization_id).await?;
                    match (&user, &org) {
                        (None, _) => report.errors.push(format!("用户不存在：{user_id}")),
                        (_, None) => report.errors.push(format!("组织不存在：{organization_id}")),
                        (Some(user), Some((org_tenant, _))) => {
                            if user.tenant_id != *org_tenant {
                                report.errors.push(format!(
                                    "组织成员的用户与组织必须在同一个租户（用户 {user_id} 属于 {}，组织 {organization_id} 属于 {org_tenant}）",
                                    user.tenant_id
                                ));
                            }
                        }
                    }
                    let was_user_enabled = user.as_ref().is_some_and(user_enabled);
                    let stays_enabled_admin =
                        *enabled && user_role == "org_admin" && was_user_enabled;
                    if let Some(error) = removed_last_admin_error(
                        &mut conn,
                        before.as_ref(),
                        organization_id,
                        user_id,
                        stays_enabled_admin,
                        was_user_enabled,
                    )
                    .await?
                    {
                        report.errors.push(error);
                    }
                }
                report.changes.push(Change {
                    op: "org.member.upsert".into(),
                    id: format!("{user_id}@{organization_id}"),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: to_value(&OrgMemberRow {
                        user_id: user_id.clone(),
                        organization_id: organization_id.clone(),
                        user_role: user_role.clone(),
                        enabled: *enabled,
                    }),
                });
                if report.errors.len() == errors_before {
                    doc_org_members.insert(
                        (user_id.clone(), organization_id.clone()),
                        if *enabled {
                            DocOrgMemberState::Enabled
                        } else {
                            DocOrgMemberState::Disabled
                        },
                    );
                }
            }
            Op::OrgMemberRemove {
                user_id,
                organization_id,
            } => {
                let before = if display.org_memberships {
                    existing_org_member(pool, user_id, organization_id).await?
                } else {
                    None
                };
                if before.is_none() {
                    report
                        .errors
                        .push(format!("组织成员关系不存在：{user_id}@{organization_id}"));
                }
                if display.users && display.org_memberships {
                    let mut conn = pool.acquire().await?;
                    let user = existing_user(&mut *conn, user_id).await?;
                    let was_user_enabled = user.as_ref().is_some_and(user_enabled);
                    if let Some(error) = removed_last_admin_error(
                        &mut conn,
                        before.as_ref(),
                        organization_id,
                        user_id,
                        false,
                        was_user_enabled,
                    )
                    .await?
                    {
                        report.errors.push(error);
                    }
                }
                report.changes.push(Change {
                    op: "org.member.remove".into(),
                    id: format!("{user_id}@{organization_id}"),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: None,
                });
                if report.errors.len() == errors_before {
                    doc_org_members.insert(
                        (user_id.clone(), organization_id.clone()),
                        DocOrgMemberState::Removed,
                    );
                }
            }
            Op::TeamUpsert {
                id,
                tenant_id,
                organization_id,
                name,
                team_alias,
                description,
                models,
                enabled,
            } => {
                let before = if display.teams {
                    existing_team(pool, id).await?
                } else {
                    None
                };
                if let Some(before) = &before {
                    if before.tenant_id != *tenant_id {
                        report.errors.push(format!(
                            "团队所属租户建好后不可修改（{id} 现在是 {}，不能改成 {tenant_id}）",
                            before.tenant_id
                        ));
                    }
                }
                if display.teams {
                    if let Some(org_id) = organization_id {
                        match org_tenant_and_enabled(pool, org_id).await? {
                            None => report.errors.push(format!("所属组织不存在：{org_id}")),
                            Some((org_tenant, org_enabled)) => {
                                if org_tenant != *tenant_id {
                                    report.errors.push(format!(
                                        "团队与所属组织必须在同一个租户（组织 {org_id} 属于租户 {org_tenant}，团队属于 {tenant_id}）"
                                    ));
                                }
                                if !org_enabled {
                                    report.errors.push(format!(
                                        "所属组织已停用，不能保存团队：{org_id}（先启用组织再来）"
                                    ));
                                }
                            }
                        }
                    }
                }
                report.changes.push(Change {
                    op: "team.upsert".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: to_value(&TeamRow {
                        id: id.clone(),
                        tenant_id: tenant_id.clone(),
                        organization_id: organization_id.clone(),
                        name: name.clone(),
                        team_alias: team_alias.clone(),
                        description: description.clone(),
                        models: models
                            .as_ref()
                            .map(|list| serde_json::json!(list))
                            .or_else(|| before.as_ref().and_then(|row| row.models.clone())),
                        enabled: *enabled,
                    }),
                });
            }
            Op::TeamDisable { id } => {
                let before = if display.teams {
                    existing_team(pool, id).await?
                } else {
                    None
                };
                if before.is_none() {
                    report.errors.push(format!("团队不存在：{id}"));
                }
                let after = before.clone().map(|mut row| {
                    row.enabled = false;
                    row
                });
                report.changes.push(Change {
                    op: "team.disable".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: after.as_ref().and_then(to_value),
                });
            }
            Op::TeamEnable { id } => {
                let before = if display.teams {
                    existing_team(pool, id).await?
                } else {
                    None
                };
                if before.is_none() {
                    report.errors.push(format!("团队不存在：{id}"));
                }
                let after = before.clone().map(|mut row| {
                    row.enabled = true;
                    row
                });
                report.changes.push(Change {
                    op: "team.enable".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: after.as_ref().and_then(to_value),
                });
            }
            Op::TeamDelete { id } => {
                let before = existing_team(pool, id).await?;
                if before.is_none() {
                    report.errors.push(format!("团队不存在：{id}"));
                } else {
                    let mut conn = pool.acquire().await?;
                    report
                        .errors
                        .extend(team_delete_reference_errors(&mut conn, id, display).await?);
                }
                report.changes.push(Change {
                    op: "team.delete".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: None,
                });
            }
            Op::TeamMemberUpsert {
                team_id,
                user_id,
                role,
                enabled,
            } => {
                let before = if display.team_memberships {
                    existing_team_member(pool, team_id, user_id).await?
                } else {
                    None
                };
                if display.team_memberships && display.teams && display.users {
                    let mut conn = pool.acquire().await?;
                    let team = team_tenant_org_enabled(&mut *conn, team_id).await?;
                    let user = existing_user(&mut *conn, user_id).await?;
                    match (&team, &user) {
                        (None, _) => report.errors.push(format!("团队不存在：{team_id}")),
                        (_, None) => report.errors.push(format!("用户不存在：{user_id}")),
                        (Some((team_tenant, team_org, _)), Some(user)) => {
                            if user.tenant_id != *team_tenant {
                                report.errors.push(format!(
                                    "团队成员的用户与团队必须在同一个租户（用户 {user_id} 属于 {}，团队 {team_id} 属于 {team_tenant}）",
                                    user.tenant_id
                                ));
                            }
                            if let Some(org_id) = team_org {
                                if !display.org_memberships {
                                    report.errors.push(
                                        "身份库缺少组织成员表，无法校验团队成员是否属于团队所属组织；先运行 admin migrate --keys <path> 补齐".into(),
                                    );
                                } else {
                                    let doc_state = doc_org_members
                                        .get(&(user_id.clone(), org_id.clone()))
                                        .copied();
                                    match doc_state {
                                        Some(DocOrgMemberState::Enabled) => {}
                                        Some(DocOrgMemberState::Disabled) => {
                                            match existing_org_member(&mut *conn, user_id, org_id)
                                                .await?
                                            {
                                                Some(_) => report.errors.push(format!(
                                                    "用户 {user_id} 在团队所属组织 {org_id} 的成员关系已停用，不能加入该团队"
                                                )),
                                                None => report.errors.push(format!(
                                                    "用户 {user_id} 还不是团队所属组织 {org_id} 的成员，不能加入该团队（先加入组织）"
                                                )),
                                            }
                                        }
                                        Some(DocOrgMemberState::Removed) => {
                                            report.errors.push(format!(
                                                "用户 {user_id} 还不是团队所属组织 {org_id} 的成员，不能加入该团队（先加入组织）"
                                            ));
                                        }
                                        None => match existing_org_member(&mut *conn, user_id, org_id)
                                            .await?
                                        {
                                            Some(member) if member.enabled => {}
                                            Some(_) => report.errors.push(format!(
                                                "用户 {user_id} 在团队所属组织 {org_id} 的成员关系已停用，不能加入该团队"
                                            )),
                                            None => report.errors.push(format!(
                                                "用户 {user_id} 还不是团队所属组织 {org_id} 的成员，不能加入该团队（先加入组织）"
                                            )),
                                        },
                                    }
                                }
                            }
                            if before.is_none() && !user_enabled(user) {
                                report
                                    .errors
                                    .push(format!("用户已停用，不能加入团队：{user_id}"));
                            }
                            let stays_enabled_admin = *enabled && role == "admin";
                            if let Some(error) = removed_last_team_admin_error(
                                &mut conn,
                                before.as_ref(),
                                team_id,
                                user_id,
                                stays_enabled_admin,
                                user_enabled(user),
                            )
                            .await?
                            {
                                report.errors.push(error);
                            }
                        }
                    }
                }
                report.changes.push(Change {
                    op: "team.member.upsert".into(),
                    id: format!("{user_id}@{team_id}"),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: to_value(&TeamMemberRow {
                        team_id: team_id.clone(),
                        user_id: user_id.clone(),
                        role: role.clone(),
                        enabled: *enabled,
                    }),
                });
            }
            Op::TeamMemberRemove { team_id, user_id } => {
                let before = if display.team_memberships {
                    existing_team_member(pool, team_id, user_id).await?
                } else {
                    None
                };
                if before.is_none() {
                    report
                        .errors
                        .push(format!("团队成员关系不存在：{user_id}@{team_id}"));
                }
                if display.team_memberships && display.users {
                    let mut conn = pool.acquire().await?;
                    let was_user_enabled = existing_user(&mut *conn, user_id)
                        .await?
                        .as_ref()
                        .is_some_and(user_enabled);
                    if let Some(error) = removed_last_team_admin_error(
                        &mut conn,
                        before.as_ref(),
                        team_id,
                        user_id,
                        false,
                        was_user_enabled,
                    )
                    .await?
                    {
                        report.errors.push(error);
                    }
                }
                report.changes.push(Change {
                    op: "team.member.remove".into(),
                    id: format!("{user_id}@{team_id}"),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: None,
                });
            }
            Op::ProjectUpsert {
                id,
                tenant_id,
                team_id,
                project_alias,
                name,
                description,
                models,
                enabled,
            } => {
                let before = if display.projects {
                    existing_project(pool, id).await?
                } else {
                    None
                };
                if let Some(before) = &before {
                    if before.tenant_id != *tenant_id {
                        report.errors.push(format!(
                            "项目所属租户建好后不可修改（{id} 现在是 {}，不能改成 {tenant_id}）",
                            before.tenant_id
                        ));
                    }
                }
                if display.projects && display.teams {
                    match team_tenant_org_enabled(pool, team_id).await? {
                        None => report.errors.push(format!("所属团队不存在：{team_id}")),
                        Some((team_tenant, _, team_enabled)) => {
                            if team_tenant != *tenant_id {
                                report.errors.push(format!(
                                    "项目与所属团队必须在同一个租户（团队 {team_id} 属于租户 {team_tenant}，项目属于 {tenant_id}）"
                                ));
                            }
                            let newly_attached =
                                before.as_ref().is_none_or(|row| row.team_id != *team_id);
                            if newly_attached && !team_enabled {
                                report.errors.push(format!(
                                    "所属团队已停用，不能把项目挂到它下面：{team_id}（先启用团队再来）"
                                ));
                            }
                        }
                    }
                }
                report.changes.push(Change {
                    op: "project.upsert".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: to_value(&ProjectRow {
                        id: id.clone(),
                        tenant_id: tenant_id.clone(),
                        team_id: team_id.clone(),
                        project_alias: project_alias.clone(),
                        name: name.clone(),
                        description: description.clone(),
                        models: models
                            .as_ref()
                            .map(|list| serde_json::json!(list))
                            .or_else(|| before.as_ref().and_then(|row| row.models.clone())),
                        enabled: *enabled,
                    }),
                });
            }
            Op::ProjectDisable { id } => {
                let before = if display.projects {
                    existing_project(pool, id).await?
                } else {
                    None
                };
                if before.is_none() {
                    report.errors.push(format!("项目不存在：{id}"));
                }
                let after = before.clone().map(|mut row| {
                    row.enabled = false;
                    row
                });
                report.changes.push(Change {
                    op: "project.disable".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: after.as_ref().and_then(to_value),
                });
            }
            Op::ProjectDelete { id } => {
                let before = existing_project(pool, id).await?;
                if before.is_none() {
                    report.errors.push(format!("项目不存在：{id}"));
                }
                report.changes.push(Change {
                    op: "project.delete".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: None,
                });
            }
            Op::AgentUpsert {
                id,
                tenant_id,
                name,
                enabled,
                kill_switch,
            } => {
                let before = existing_agent_record(pool, id).await?;
                if let Some(before) = &before {
                    if before.tenant_id != *tenant_id {
                        report.errors.push(format!(
                            "Agent 所属租户建好后不可修改（{id} 现在是 {}，不能改成 {tenant_id}）",
                            before.tenant_id
                        ));
                    }
                }
                report.changes.push(Change {
                    op: "agent.upsert".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: to_value(&AgentRecord {
                        id: id.clone(),
                        tenant_id: tenant_id.clone(),
                        name: name.clone(),
                        enabled: *enabled,
                        kill_switch: *kill_switch,
                    }),
                });
            }
            Op::AgentDisable { id } => {
                let before = existing_agent_record(pool, id).await?;
                if before.is_none() {
                    report.errors.push(format!("Agent 不存在：{id}"));
                }
                let after = before.clone().map(|mut row| {
                    row.enabled = false;
                    row
                });
                report.changes.push(Change {
                    op: "agent.disable".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: after.as_ref().and_then(to_value),
                });
            }
            Op::AgentEnable { id } => {
                let before = existing_agent_record(pool, id).await?;
                if before.is_none() {
                    report.errors.push(format!("Agent 不存在：{id}"));
                }
                let after = before.clone().map(|mut row| {
                    row.enabled = true;
                    row
                });
                report.changes.push(Change {
                    op: "agent.enable".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: after.as_ref().and_then(to_value),
                });
            }
            Op::DictionaryUpsert {
                kind,
                id,
                tenant_id,
                enabled,
                name,
            } => {
                let before = if display.dictionary {
                    existing_dictionary(pool, kind, id).await?
                } else {
                    None
                };
                if let Some(before) = &before {
                    if before.tenant_id != *tenant_id {
                        report.errors.push(format!(
                            "字典条目所属租户建好后不可修改（{kind}/{id} 现在是 {}，不能改成 {tenant_id}）",
                            before.tenant_id
                        ));
                    }
                }
                report.changes.push(Change {
                    op: "dictionary.upsert".into(),
                    id: format!("{kind}/{id}"),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: to_value(&DictionaryRow {
                        kind: kind.clone(),
                        id: id.clone(),
                        tenant_id: tenant_id.clone(),
                        name: name.clone(),
                        enabled: *enabled,
                    }),
                });
            }
            Op::DictionaryDisable { kind, id } => {
                let before = if display.dictionary {
                    existing_dictionary(pool, kind, id).await?
                } else {
                    None
                };
                if before.is_none() {
                    report.errors.push(format!("字典条目不存在：{kind}/{id}"));
                }
                report.changes.push(Change {
                    op: "dictionary.disable".into(),
                    id: format!("{kind}/{id}"),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: None,
                });
            }
            Op::KeyCreate {
                id,
                user_id,
                team_id,
                organization_id,
                agent_id,
                service_account,
                project_id,
                application_id,
                tool_id,
                expires_at,
                note,
                allowed_models,
                key_alias,
            } => {
                // 编号：自带就用自带的，否则从变更号推——同一份变更重试时推出来的编号相同
                let key_id = key_create_id(id.as_deref(), &doc.change_id, index);
                let mut draft = KeyDraft {
                    id: key_id.clone(),
                    user_id: user_id.clone(),
                    team_id: team_id.clone(),
                    organization_id: organization_id.clone(),
                    agent_id: agent_id.clone(),
                    service_account: *service_account,
                    // 形状不合法的值在校验里已经报了错，这里留空，不往差异里放
                    project_id: project_id.as_deref().and_then(crate::usage::valid_value),
                    application_id: application_id
                        .as_deref()
                        .and_then(crate::usage::valid_value),
                    tool_id: tool_id.as_deref().and_then(crate::usage::valid_value),
                    expires_at: expires_at
                        .as_deref()
                        .and_then(crate::time::unix_from_rfc3339)
                        .map(|secs| crate::time::rfc3339_from_unix(secs.max(0) as u64)),
                    note: note.clone(),
                    key_alias: key_alias.clone(),
                    allowed_models: allowed_models.clone(),
                    sealed: None,
                };
                let (errors, tenant) = {
                    let mut conn = pool.acquire().await?;
                    check_key_issue(&mut conn, &draft, display).await?
                };
                report.errors.extend(errors);
                // 明文只在签发模式生成。没有可用租户就拼不出——这份变更一定被拒。
                if issuing {
                    if let Some(tenant) = &tenant {
                        draft.sealed = Some(SealedKey::issue(tenant));
                    }
                }
                report.changes.push(Change {
                    op: "key.create".into(),
                    id: key_id,
                    secret: None,
                    // 新增：改前为空。归属不全就给不出改后的样子（这份变更一定被拒）。
                    before: None,
                    after: tenant
                        .as_ref()
                        .map(|tenant| draft.row(tenant, true, display.key))
                        .and_then(|row| to_value(&row)),
                });
                issued[index] = Some(draft);
            }
            Op::KeyRevoke { id } => {
                let before = existing_key(pool, id.as_str(), display.key).await?;
                if before.is_none() {
                    report.errors.push(format!("密钥不存在：{id}"));
                }
                // 吊销不动行里的其它字段：改前改后是同一行的非机密视图，只有启用标志变了
                let after = before.clone().map(|mut row| {
                    row.enabled = false;
                    row
                });
                report.changes.push(Change {
                    op: "key.revoke".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: after.as_ref().and_then(to_value),
                });
            }
            Op::KeySetAllowedModels { id, allowed_models } => {
                let before = existing_key(pool, id.as_str(), display.key).await?;
                if before.is_none() {
                    report.errors.push(format!("密钥不存在：{id}"));
                }
                let after = before.clone().map(|mut row| {
                    row.allowed_models = if allowed_models.is_empty() {
                        None
                    } else {
                        list_value(Some(allowed_models))
                    };
                    row
                });
                report.changes.push(Change {
                    op: "key.set_allowed_models".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: after.as_ref().and_then(to_value),
                });
            }
            Op::ModelGroupUpsert {
                id,
                display_name,
                description,
                published,
                default_context_window,
                default_max_output_tokens,
                sort_strategy,
                sort_order,
                visibility_mode,
                visible_orgs,
            } => {
                let before = if display.model_catalog {
                    existing_model_group(pool, id).await?
                } else {
                    None
                };
                let mut visible = visible_orgs.clone();
                visible.sort();
                visible.dedup();
                report.changes.push(Change {
                    op: "model_group.upsert".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: to_value(&ModelGroupRow {
                        id: id.clone(),
                        display_name: display_name.clone(),
                        description: description.clone(),
                        published: *published,
                        default_context_window: *default_context_window,
                        default_max_output_tokens: *default_max_output_tokens,
                        sort_strategy: sort_strategy.clone(),
                        sort_order: *sort_order,
                        visibility_mode: visibility_mode.clone(),
                        visible_orgs: if visibility_mode == "selected" {
                            visible
                        } else {
                            Vec::new()
                        },
                    }),
                });
            }
            Op::QuotaUpsert {
                scope_kind,
                scope_id,
                period,
                max_amount_micros,
                max_tokens,
                max_requests,
                rpm,
                tpm,
                concurrency,
                limit_mode,
                overage_action,
                reason,
            } => {
                let before = if display.quota_policies {
                    existing_quota(pool, scope_kind, scope_id).await?
                } else {
                    None
                };
                report.changes.push(Change {
                    op: "quota.upsert".into(),
                    id: format!("{scope_kind}/{scope_id}"),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: to_value(&QuotaRow {
                        scope_kind: scope_kind.clone(),
                        scope_id: scope_id.clone(),
                        period: period.clone(),
                        max_amount_micros: *max_amount_micros,
                        max_tokens: *max_tokens,
                        max_requests: *max_requests,
                        rpm: *rpm,
                        tpm: *tpm,
                        concurrency: *concurrency,
                        limit_mode: limit_mode.clone(),
                        overage_action: overage_action.clone(),
                        reason: reason.clone().unwrap_or_default(),
                    }),
                });
            }
            Op::QuotaRemove {
                scope_kind,
                scope_id,
            } => {
                let before = if display.quota_policies {
                    existing_quota(pool, scope_kind, scope_id).await?
                } else {
                    None
                };
                if before.is_none() {
                    report
                        .errors
                        .push(format!("配额策略不存在：{scope_kind}/{scope_id}"));
                }
                report.changes.push(Change {
                    op: "quota.remove".into(),
                    id: format!("{scope_kind}/{scope_id}"),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: None,
                });
            }
            Op::SettingUpsert { key, value } => {
                let before = existing_setting(pool, key).await?;
                let normalized = normalize_setting_value(key, value);
                let view = |raw: &str| serde_json::json!({"key": key, "value": raw});
                report.changes.push(Change {
                    op: "setting.upsert".into(),
                    id: key.clone(),
                    secret: None,
                    before: before.as_deref().map(view),
                    after: normalized.as_deref().map(view),
                });
            }
            Op::McpCredentialSet { origin, secret } => {
                let normalized = crate::mcp_bridge::policy::normalize_origin_entry(origin)
                    .unwrap_or_else(|_| origin.clone());
                let before = existing_mcp_credential(pool, &normalized).await?;
                report.changes.push(Change {
                    op: "mcp_credential.set".into(),
                    id: normalized.clone(),
                    secret: None,
                    before,
                    after: Some(serde_json::json!({
                        "hint": crate::secret_box::hint(secret),
                        "fingerprint": crate::secret_box::fingerprint(secret),
                    })),
                });
            }
            Op::McpCredentialRemove { origin } => {
                let normalized = crate::mcp_bridge::policy::normalize_origin_entry(origin)
                    .unwrap_or_else(|_| origin.clone());
                let before = existing_mcp_credential(pool, &normalized).await?;
                report.changes.push(Change {
                    op: "mcp_credential.remove".into(),
                    id: normalized,
                    secret: None,
                    before,
                    after: None,
                });
            }
            Op::KeyBlock { id } => {
                let before = existing_key(pool, id.as_str(), display.key).await?;
                match &before {
                    None => report.errors.push(format!("密钥不存在：{id}")),
                    Some(row) if display.key.blocked => {
                        let status = plan_key_status(pool, row).await?;
                        if let Some(reason) = block_rejection(status) {
                            report.errors.push(reason);
                        }
                    }
                    Some(_) => {}
                }
                let after = before.clone().map(|mut row| {
                    row.blocked = Some(true);
                    row
                });
                report.changes.push(Change {
                    op: "key.block".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: after.as_ref().and_then(to_value),
                });
            }
            Op::KeyUnblock { id } => {
                let before = existing_key(pool, id.as_str(), display.key).await?;
                match &before {
                    None => report.errors.push(format!("密钥不存在：{id}")),
                    Some(row) if display.key.blocked => {
                        let status = plan_key_status(pool, row).await?;
                        if let Some(reason) = unblock_rejection(status) {
                            report.errors.push(reason);
                        }
                    }
                    Some(_) => {}
                }
                let after = before.clone().map(|mut row| {
                    row.blocked = Some(false);
                    row
                });
                report.changes.push(Change {
                    op: "key.unblock".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: after.as_ref().and_then(to_value),
                });
            }
            Op::KeyDelete { id } => {
                let before = existing_key(pool, id.as_str(), display.key).await?;
                if before.is_none() {
                    report.errors.push(format!("密钥不存在：{id}"));
                }
                report.changes.push(Change {
                    op: "key.delete".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: None,
                });
            }
            Op::KeySetAlias { id, key_alias } => {
                let before = existing_key(pool, id.as_str(), display.key).await?;
                if before.is_none() {
                    report.errors.push(format!("密钥不存在：{id}"));
                }
                let after = before.clone().map(|mut row| {
                    row.key_alias = key_alias.clone().filter(|value| !value.trim().is_empty());
                    row
                });
                report.changes.push(Change {
                    op: "key.set_alias".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: after.as_ref().and_then(to_value),
                });
            }
            Op::KeySetNote { id, note } => {
                let before = existing_key(pool, id.as_str(), display.key).await?;
                if before.is_none() {
                    report.errors.push(format!("密钥不存在：{id}"));
                }
                let after = before.clone().map(|mut row| {
                    row.note = note.clone().filter(|value| !value.trim().is_empty());
                    row
                });
                report.changes.push(Change {
                    op: "key.set_note".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: after.as_ref().and_then(to_value),
                });
            }
            Op::KeySetExpiry { id, expires_at } => {
                let before = existing_key(pool, id.as_str(), display.key).await?;
                if before.is_none() {
                    report.errors.push(format!("密钥不存在：{id}"));
                }
                // 只动 expires_at：规范成协调世界时写法，与签发时一致；None 表示清掉到期时间。
                let normalized = expires_at.as_deref().and_then(|raw| {
                    crate::time::unix_from_rfc3339(raw)
                        .map(|secs| crate::time::rfc3339_from_unix(secs.max(0) as u64))
                });
                let after = match (&before, expires_at) {
                    (Some(row), None) => {
                        let mut row = row.clone();
                        row.expires_at = None;
                        Some(row)
                    }
                    (Some(row), Some(_)) => {
                        let mut row = row.clone();
                        row.expires_at = normalized;
                        Some(row)
                    }
                    _ => None,
                };
                report.changes.push(Change {
                    op: "key.set_expiry".into(),
                    id: id.clone(),
                    secret: None,
                    before: before.as_ref().and_then(to_value),
                    after: after.as_ref().and_then(to_value),
                });
            }
        }
    }

    report.ok = report.errors.is_empty();
    // 要不要重载按「网关眼里的前后」算：只动了展示用列的操作免重载；组织层、密钥层与
    // 团队成员预算按请求实时读取，也免重载（#140/#485 共享配额契约）；其余一律要（含原样重试与停用）。
    // 被拒绝的变更没有落到数据上，自然也不需要。
    report.reload_required = report.ok
        && doc.ops.iter().enumerate().any(|(index, op)| {
            if matches!(
                op,
                Op::QuotaUpsert { scope_kind, .. } | Op::QuotaRemove { scope_kind, .. }
                    if scope_kind == "org" || scope_kind == "key" || scope_kind == "team_member"
            ) {
                return false;
            }
            report
                .changes
                .get(index)
                .is_some_and(|change| !touches_only_display_columns(change))
        });
    report.exit_code = if report.ok { EXIT_OK } else { EXIT_INVALID };
    Ok((report, issued))
}

/// 网关加载快照时，这一行在它眼里的样子：只留 REQUIRED_TABLES 声明的列（网关要读的、或写入必需的），
/// 停用的行整个儿不算——加载查询只取启用的。
///
/// 只有 `provider.*` 与 `endpoint.*` 的行在网关快照里；其它表（模型组、配额、系统设置等）一律返回 None，
/// 因而改动它们都要求重载，不会落进「只动展示列」的免重载判断。
///
/// 展示用列不在 REQUIRED_TABLES 里，所以只改图标、品牌色、输入模态、思考档位、接入方目录列时
/// 前后两个样子相同，快照没有过期，不用重载。
pub(super) fn snapshot_view(
    op: &str,
    row: Option<&serde_json::Value>,
) -> Option<serde_json::Value> {
    let row = row?;
    let table = if op.starts_with("provider.") {
        "providers"
    } else if op.starts_with("endpoint.") {
        "endpoints"
    } else {
        return None;
    };
    let declared = crate::registry::REQUIRED_TABLES
        .iter()
        .find(|required| required.name == table)?
        .columns;
    if row.get("enabled") == Some(&serde_json::Value::Bool(false)) {
        return None;
    }
    let mut view = serde_json::Map::new();
    for column in declared.iter().filter(|column| **column != "id") {
        view.insert(
            (*column).to_string(),
            row.get(*column).cloned().unwrap_or(serde_json::Value::Null),
        );
    }
    Some(serde_json::Value::Object(view))
}

/// 展示用列与接入方目录列（数据面不读）在变更报告里的键名。
pub(super) const DISPLAY_KEYS: [&str; 9] = [
    "logo",
    "logo_color",
    "type",
    "website",
    "api_key_url",
    "sort_order",
    "input_modalities",
    "effort_levels",
    "effort_default",
];

/// 这条操作是不是只动了展示用列：两头都是网关会加载的行（启用中），网关眼里的前后相同，
/// 而展示字段里至少一项变了。
///
/// 只有这种操作免重载。其余一律要重载——包括一个字段都没改的操作（多半是「上次落库了、
/// 重载失败」之后的原样重试），和落在停用行上的一切改动（看不出网关那边是不是还留着旧状态：
/// 上次停用落库后重载失败时，网关还开着它）。
pub(super) fn touches_only_display_columns(change: &Change) -> bool {
    let (Some(before), Some(after)) = (&change.before, &change.after) else {
        return false;
    };
    let loaded = snapshot_view(&change.op, Some(before));
    if loaded.is_none() || loaded != snapshot_view(&change.op, Some(after)) {
        return false;
    }
    DISPLAY_KEYS
        .iter()
        .any(|key| before.get(*key) != after.get(*key))
}
