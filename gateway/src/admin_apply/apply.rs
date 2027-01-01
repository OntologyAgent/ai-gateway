//! admin_apply · 事务落库：按操作写登记库与身份库；密钥签发复用 keys 模块准备好的材料。

use super::*;

/// 事务里写一条操作。`issued` 是签发操作定下来的材料（编号、哈希、明文）——只有 apply 才有，
/// 其它操作不看它。
/// 总钥匙来源固定读环境的普通路径；生产与既有调用方都用它。
pub(super) async fn apply_op(
    conn: &mut sqlx::SqliteConnection,
    op: &Op,
    display: DisplayColumns,
    issued: Option<&KeyDraft>,
    actor: &str,
) -> Result<(), sqlx::Error> {
    apply_op_with_secret(conn, op, display, issued, actor, &|| {
        crate::secret_box::SecretBox::from_env()
    })
    .await
}

pub(super) async fn apply_op_with_secret<F>(
    conn: &mut sqlx::SqliteConnection,
    op: &Op,
    display: DisplayColumns,
    issued: Option<&KeyDraft>,
    actor: &str,
    secret_box: &F,
) -> Result<(), sqlx::Error>
where
    F: Fn() -> Result<crate::secret_box::SecretBox, crate::secret_box::SecretBoxError>,
{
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
            sqlx::query(PROVIDER_UPSERT_SQL)
                .bind(id)
                .bind(name)
                .bind(credential_ref)
                .bind(if *enabled { 1_i64 } else { 0 })
                .execute(&mut *conn)
                .await?;
            // 展示列跟在整行 upsert 后面写。库没有这两列就不写——想写而没地方存的，校验阶段已经拦下。
            if display.provider {
                sqlx::query(PROVIDER_DISPLAY_UPDATE_SQL)
                    .bind(id)
                    .bind(logo.as_deref())
                    .bind(logo_color.as_deref())
                    .execute(&mut *conn)
                    .await?;
            }
            // 目录列（M2.1）同理：缺列不写，想写就被校验拦下。
            if display.provider_catalog {
                sqlx::query(PROVIDER_CATALOG_UPDATE_SQL)
                    .bind(id)
                    .bind(provider_type.as_deref())
                    .bind(website.as_deref())
                    .bind(api_key_url.as_deref())
                    .bind(sort_order)
                    .execute(&mut *conn)
                    .await?;
            }
        }
        Op::ProviderSetSecret { id, secret } => {
            let keys = secret_box().map_err(|error| sqlx::Error::Protocol(error.to_string()))?;
            let ciphertext = keys
                .seal(secret)
                .map_err(|error| sqlx::Error::Protocol(error.to_string()))?;
            sqlx::query(PROVIDER_SECRET_UPDATE_SQL)
                .bind(id)
                .bind(ciphertext)
                .bind(crate::secret_box::fingerprint(secret))
                .bind(crate::secret_box::hint(secret))
                .execute(&mut *conn)
                .await?;
        }
        Op::ProviderDisable { id } => {
            sqlx::query("UPDATE providers SET enabled = 0 WHERE id = ?1")
                .bind(id)
                .execute(&mut *conn)
                .await?;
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
            sqlx::query(ENDPOINT_UPSERT_SQL)
                .bind(id)
                .bind(provider_id)
                .bind(model_name)
                .bind(native_format)
                .bind(upstream_model)
                .bind(base_url)
                .bind(model_kind)
                .bind(priority)
                .bind(if *enabled { 1_i64 } else { 0 })
                .bind(model_version)
                .bind(context_window)
                .bind(max_output_tokens)
                .execute(&mut *conn)
                .await?;
            if display.endpoint {
                sqlx::query(ENDPOINT_DISPLAY_UPDATE_SQL)
                    .bind(id)
                    .bind(input_modalities.as_deref().map(json_text))
                    .bind(effort_levels.as_deref().map(json_text))
                    .bind(effort_default.as_deref())
                    .execute(&mut *conn)
                    .await?;
            }
            // #349：开关只在显式给值时才写；不传保持原值，新建行由列默认 0 关闭。
            if let (Some(bridge), true) = (mcp_bridge_enabled, display.endpoint_bridge) {
                sqlx::query(ENDPOINT_BRIDGE_UPDATE_SQL)
                    .bind(id)
                    .bind(if *bridge { 1_i64 } else { 0 })
                    .execute(&mut *conn)
                    .await?;
            }
        }
        Op::EndpointDisable { id } => {
            sqlx::query("UPDATE endpoints SET enabled = 0 WHERE id = ?1")
                .bind(id)
                .execute(&mut *conn)
                .await?;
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
            let done = sqlx::query(ORG_UPSERT_SQL)
                .bind(id)
                .bind(tenant_id)
                .bind(kind)
                .bind(if *enabled { 1_i64 } else { 0 })
                .execute(&mut *conn)
                .await?;
            // 一行都没动：编号已存在，而类型或租户和要写的不一样
            if done.rows_affected() == 0 {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}组织类型或所属租户与库里不一致：{id}（建好后不可修改）"
                )));
            }
            // 展示名列同样「库里才有」；想写而没有的，校验阶段已经拦下。
            if display.org_name {
                sqlx::query(ORG_DISPLAY_UPDATE_SQL)
                    .bind(id)
                    .bind(name.as_deref())
                    .execute(&mut *conn)
                    .await?;
            }
            if display.org_cost_center {
                sqlx::query(ORG_COST_CENTER_UPDATE_SQL)
                    .bind(id)
                    .bind(cost_center.as_deref())
                    .execute(&mut *conn)
                    .await?;
            }
            if display.org_models {
                if let Some(list) = models {
                    // 规范化名单不变（顺序不同或 NULL↔空名单）不算修改：保留库里原值，不重排也不误写
                    let existing = sqlx::query_scalar::<_, Option<String>>(
                        "SELECT models FROM organizations WHERE id = ?1",
                    )
                    .bind(id)
                    .fetch_optional(&mut *conn)
                    .await?
                    .flatten()
                    .and_then(|raw| serde_json::from_str::<serde_json::Value>(&raw).ok());
                    if normalized_models_list(list) != normalized_org_models(existing.as_ref()) {
                        sqlx::query(ORG_MODELS_UPDATE_SQL)
                            .bind(id)
                            .bind(Some(json_text(list)))
                            .execute(&mut *conn)
                            .await?;
                    }
                }
            }
            if display.org_contact {
                sqlx::query(ORG_CONTACT_UPDATE_SQL)
                    .bind(id)
                    .bind(contact_name.as_deref())
                    .bind(contact_email.as_deref())
                    .execute(&mut *conn)
                    .await?;
            }
        }
        Op::OrgDisable { id } => {
            sqlx::query(ORG_DISABLE_SQL)
                .bind(id)
                .execute(&mut *conn)
                .await?;
        }
        Op::OrgDelete { id } => {
            let exists = sqlx::query("SELECT 1 FROM organizations WHERE id = ?1")
                .bind(id)
                .fetch_optional(&mut *conn)
                .await?;
            if exists.is_none() {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}组织不存在：{id}"
                )));
            }
            for (table, column, label) in [
                ("organization_memberships", "organization_id", "成员关系"),
                ("teams", "organization_id", "团队"),
                ("virtual_keys", "organization_id", "密钥"),
            ] {
                if count_refs(&mut *conn, table, column, id).await? > 0 {
                    return Err(sqlx::Error::Protocol(format!(
                        "{REJECTED_PREFIX}组织下还有{label}引用，先清理再删除：{id}"
                    )));
                }
            }
            sqlx::query(ORG_DELETE_SQL)
                .bind(id)
                .execute(&mut *conn)
                .await?;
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
            let before = existing_user(&mut *conn, id).await?;
            if let Some(before) = &before {
                if before.kind != *kind {
                    return Err(sqlx::Error::Protocol(format!(
                        "{REJECTED_PREFIX}用户类型建好后不可修改：{id}"
                    )));
                }
                if before.tenant_id != *tenant_id {
                    return Err(sqlx::Error::Protocol(format!(
                        "{REJECTED_PREFIX}用户所属租户建好后不可修改：{id}"
                    )));
                }
                let stays_enabled = *enabled && status.as_str() != "disabled";
                if display.users
                    && display.org_memberships
                    && user_enabled(before)
                    && !stays_enabled
                {
                    let errors = user_disable_last_admin_errors(conn, id).await?;
                    if !errors.is_empty() {
                        return Err(sqlx::Error::Protocol(format!(
                            "{REJECTED_PREFIX}{}",
                            errors.join("；")
                        )));
                    }
                }
            }
            let done = sqlx::query(USER_UPSERT_SQL)
                .bind(id)
                .bind(tenant_id)
                .bind(kind)
                .bind(login_name.as_deref())
                .bind(display_name.as_deref())
                .bind(if *enabled { 1_i64 } else { 0 })
                .bind(status)
                .execute(&mut *conn)
                .await?;
            if done.rows_affected() == 0 {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}用户的类型或所属租户与库里不一致：{id}（建好后不可修改）"
                )));
            }
        }
        Op::UserDisable { id } => {
            let Some(before) = existing_user(&mut *conn, id).await? else {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}用户不存在：{id}"
                )));
            };
            if display.users && display.org_memberships && user_enabled(&before) {
                let errors = user_disable_last_admin_errors(conn, id).await?;
                if !errors.is_empty() {
                    return Err(sqlx::Error::Protocol(format!(
                        "{REJECTED_PREFIX}{}",
                        errors.join("；")
                    )));
                }
            }
            sqlx::query(USER_DISABLE_SQL)
                .bind(id)
                .execute(&mut *conn)
                .await?;
            // 停用用户级联禁用其名下密钥（服务账号密钥无主人，保留）。
            if display.key.ownership_ready() {
                sqlx::query(KEY_DISABLE_USER_SQL)
                    .bind(id)
                    .execute(&mut *conn)
                    .await?;
            }
        }
        Op::UserEnable { id } => {
            if existing_user(&mut *conn, id).await?.is_none() {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}用户不存在：{id}"
                )));
            }
            sqlx::query(USER_ENABLE_SQL)
                .bind(id)
                .execute(&mut *conn)
                .await?;
        }
        Op::UserDelete { id } => {
            if existing_user(&mut *conn, id).await?.is_none() {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}用户不存在：{id}"
                )));
            }
            for (table, column, label) in [
                ("virtual_keys", "user_id", "密钥"),
                ("organization_memberships", "user_id", "组织成员关系"),
                ("team_memberships", "user_id", "团队成员关系"),
            ] {
                if count_refs(&mut *conn, table, column, id).await? > 0 {
                    return Err(sqlx::Error::Protocol(format!(
                        "{REJECTED_PREFIX}用户还有{label}引用，先清理再删除：{id}"
                    )));
                }
            }
            sqlx::query(USER_DELETE_SQL)
                .bind(id)
                .execute(&mut *conn)
                .await?;
        }
        Op::UserMerge {
            source_user_id,
            target_user_id,
        } => {
            if !display.users
                || !display.org_memberships
                || !display.team_memberships
                || !display.key.ownership_ready()
            {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}身份库缺少用户合并所需的表或列，先运行 admin migrate --keys <path> 补齐"
                )));
            }
            if source_user_id == target_user_id {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}不能把用户合并到自己：{source_user_id}"
                )));
            }
            if existing_user(&mut *conn, source_user_id).await?.is_none() {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}待合并用户不存在：{source_user_id}"
                )));
            }
            let Some(target) = existing_user(&mut *conn, target_user_id).await? else {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}目标用户不存在：{target_user_id}"
                )));
            };
            if !target.enabled || target.status == "disabled" {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}目标用户已停用，不能作为合并目标：{target_user_id}"
                )));
            }
            // 组织成员关系：冲突时管理员角色优先、启用优先；否则改挂目标。
            let org_rows = sqlx::query(
                "SELECT organization_id, user_role, enabled FROM organization_memberships WHERE user_id = ?1 ORDER BY organization_id",
            )
            .bind(source_user_id)
            .fetch_all(&mut *conn)
            .await?;
            for row in org_rows {
                let org_id: String = row.try_get("organization_id")?;
                let source_role: String = row.try_get("user_role")?;
                let source_enabled: i64 = row.try_get("enabled")?;
                let existing = sqlx::query(
                    "SELECT user_role, enabled FROM organization_memberships WHERE user_id = ?1 AND organization_id = ?2",
                )
                .bind(target_user_id)
                .bind(&org_id)
                .fetch_optional(&mut *conn)
                .await?;
                if let Some(existing) = existing {
                    let target_role: String = existing.try_get("user_role")?;
                    let target_enabled: i64 = existing.try_get("enabled")?;
                    let role = if source_role == "org_admin" || target_role == "org_admin" {
                        "org_admin"
                    } else {
                        "org_member"
                    };
                    let enabled = i64::from(source_enabled != 0 || target_enabled != 0);
                    sqlx::query(
                        "UPDATE organization_memberships SET user_role = ?1, enabled = ?2 WHERE user_id = ?3 AND organization_id = ?4",
                    )
                    .bind(role)
                    .bind(enabled)
                    .bind(target_user_id)
                    .bind(&org_id)
                    .execute(&mut *conn)
                    .await?;
                    sqlx::query(
                        "DELETE FROM organization_memberships WHERE user_id = ?1 AND organization_id = ?2",
                    )
                    .bind(source_user_id)
                    .bind(&org_id)
                    .execute(&mut *conn)
                    .await?;
                } else {
                    sqlx::query(
                        "UPDATE organization_memberships SET user_id = ?1 WHERE user_id = ?2 AND organization_id = ?3",
                    )
                    .bind(target_user_id)
                    .bind(source_user_id)
                    .bind(&org_id)
                    .execute(&mut *conn)
                    .await?;
                }
            }
            // 团队成员关系：冲突时 admin 角色优先、启用优先；否则改挂目标。
            let team_rows = sqlx::query(
                "SELECT team_id, role, enabled FROM team_memberships WHERE user_id = ?1 ORDER BY team_id",
            )
            .bind(source_user_id)
            .fetch_all(&mut *conn)
            .await?;
            for row in team_rows {
                let team_id: String = row.try_get("team_id")?;
                let source_role: String = row.try_get("role")?;
                let source_enabled: i64 = row.try_get("enabled")?;
                let existing = sqlx::query(
                    "SELECT role, enabled FROM team_memberships WHERE user_id = ?1 AND team_id = ?2",
                )
                .bind(target_user_id)
                .bind(&team_id)
                .fetch_optional(&mut *conn)
                .await?;
                if let Some(existing) = existing {
                    let target_role: String = existing.try_get("role")?;
                    let target_enabled: i64 = existing.try_get("enabled")?;
                    let role = if source_role == "admin" || target_role == "admin" {
                        "admin"
                    } else {
                        "user"
                    };
                    let enabled = i64::from(source_enabled != 0 || target_enabled != 0);
                    sqlx::query(
                        "UPDATE team_memberships SET role = ?1, enabled = ?2 WHERE user_id = ?3 AND team_id = ?4",
                    )
                    .bind(role)
                    .bind(enabled)
                    .bind(target_user_id)
                    .bind(&team_id)
                    .execute(&mut *conn)
                    .await?;
                    sqlx::query("DELETE FROM team_memberships WHERE user_id = ?1 AND team_id = ?2")
                        .bind(source_user_id)
                        .bind(&team_id)
                        .execute(&mut *conn)
                        .await?;
                } else {
                    sqlx::query(
                        "UPDATE team_memberships SET user_id = ?1 WHERE user_id = ?2 AND team_id = ?3",
                    )
                    .bind(target_user_id)
                    .bind(source_user_id)
                    .bind(&team_id)
                    .execute(&mut *conn)
                    .await?;
                }
            }
            // 密钥归属改挂目标（服务账号 user_id 为空，不在其中）。
            sqlx::query("UPDATE virtual_keys SET user_id = ?1 WHERE user_id = ?2")
                .bind(target_user_id)
                .bind(source_user_id)
                .execute(&mut *conn)
                .await?;
            let deleted = sqlx::query("DELETE FROM users WHERE id = ?1")
                .bind(source_user_id)
                .execute(&mut *conn)
                .await?;
            if deleted.rows_affected() == 0 {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}待合并用户不存在：{source_user_id}"
                )));
            }
        }
        Op::OrgMemberUpsert {
            user_id,
            organization_id,
            user_role,
            enabled,
        } => {
            let before = existing_org_member(&mut *conn, user_id, organization_id).await?;
            let user = existing_user(&mut *conn, user_id).await?;
            let org = org_tenant_and_enabled(&mut *conn, organization_id).await?;
            let Some(user) = user else {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}用户不存在：{user_id}"
                )));
            };
            let Some((org_tenant, _)) = org else {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}组织不存在：{organization_id}"
                )));
            };
            if user.tenant_id != org_tenant {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}组织成员的用户与组织必须在同一个租户：{user_id}@{organization_id}"
                )));
            }
            let was_user_enabled = user_enabled(&user);
            let stays_enabled_admin = *enabled && user_role == "org_admin" && was_user_enabled;
            if let Some(error) = removed_last_admin_error(
                conn,
                before.as_ref(),
                organization_id,
                user_id,
                stays_enabled_admin,
                was_user_enabled,
            )
            .await?
            {
                return Err(sqlx::Error::Protocol(format!("{REJECTED_PREFIX}{error}")));
            }
            sqlx::query(ORG_MEMBER_UPSERT_SQL)
                .bind(user_id)
                .bind(organization_id)
                .bind(user_role)
                .bind(if *enabled { 1_i64 } else { 0 })
                .execute(&mut *conn)
                .await?;
        }
        Op::OrgMemberRemove {
            user_id,
            organization_id,
        } => {
            let before = existing_org_member(&mut *conn, user_id, organization_id).await?;
            if before.is_none() {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}组织成员关系不存在：{user_id}@{organization_id}"
                )));
            }
            if let Some(error) = {
                let user = existing_user(&mut *conn, user_id).await?;
                let was_user_enabled = user.as_ref().is_some_and(user_enabled);
                removed_last_admin_error(
                    conn,
                    before.as_ref(),
                    organization_id,
                    user_id,
                    false,
                    was_user_enabled,
                )
                .await?
            } {
                return Err(sqlx::Error::Protocol(format!("{REJECTED_PREFIX}{error}")));
            }
            sqlx::query(ORG_MEMBER_REMOVE_SQL)
                .bind(user_id)
                .bind(organization_id)
                .execute(&mut *conn)
                .await?;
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
            let before = existing_team(&mut *conn, id).await?;
            if let Some(before) = &before {
                if before.tenant_id != *tenant_id {
                    return Err(sqlx::Error::Protocol(format!(
                        "{REJECTED_PREFIX}团队所属租户建好后不可修改：{id}"
                    )));
                }
            }
            if let Some(org_id) = organization_id {
                let Some((org_tenant, org_enabled)) =
                    org_tenant_and_enabled(&mut *conn, org_id).await?
                else {
                    return Err(sqlx::Error::Protocol(format!(
                        "{REJECTED_PREFIX}所属组织不存在：{org_id}"
                    )));
                };
                if org_tenant != *tenant_id {
                    return Err(sqlx::Error::Protocol(format!(
                        "{REJECTED_PREFIX}团队与所属组织必须在同一个租户：{id}@{org_id}"
                    )));
                }
                let newly_attached = before
                    .as_ref()
                    .is_none_or(|row| row.organization_id.as_deref() != Some(org_id.as_str()));
                if newly_attached && !org_enabled {
                    return Err(sqlx::Error::Protocol(format!(
                        "{REJECTED_PREFIX}所属组织已停用，不能把团队挂到它下面：{org_id}"
                    )));
                }
            }
            let models_text = models.as_ref().map(|list| json_text(list));
            let done = if display.team_models {
                sqlx::query(TEAM_UPSERT_SQL_MODELS)
                    .bind(id)
                    .bind(tenant_id)
                    .bind(organization_id.as_deref())
                    .bind(name.as_deref())
                    .bind(team_alias.as_deref())
                    .bind(description.as_deref())
                    .bind(if *enabled { 1_i64 } else { 0 })
                    .bind(models_text.as_deref())
                    .execute(&mut *conn)
                    .await?
            } else {
                sqlx::query(TEAM_UPSERT_SQL)
                    .bind(id)
                    .bind(tenant_id)
                    .bind(organization_id.as_deref())
                    .bind(name.as_deref())
                    .bind(team_alias.as_deref())
                    .bind(description.as_deref())
                    .bind(if *enabled { 1_i64 } else { 0 })
                    .execute(&mut *conn)
                    .await?
            };
            if done.rows_affected() == 0 {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}团队的所属租户与库里不一致：{id}（建好后不可修改）"
                )));
            }
        }
        Op::TeamDisable { id } => {
            if existing_team(&mut *conn, id).await?.is_none() {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}团队不存在：{id}"
                )));
            }
            sqlx::query(TEAM_DISABLE_SQL)
                .bind(id)
                .execute(&mut *conn)
                .await?;
        }
        Op::TeamEnable { id } => {
            if existing_team(&mut *conn, id).await?.is_none() {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}团队不存在：{id}"
                )));
            }
            sqlx::query(TEAM_ENABLE_SQL)
                .bind(id)
                .execute(&mut *conn)
                .await?;
        }
        Op::TeamDelete { id } => {
            if existing_team(&mut *conn, id).await?.is_none() {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}团队不存在：{id}"
                )));
            }
            for (table, column, label) in [
                ("projects", "team_id", "项目"),
                ("virtual_keys", "team_id", "密钥"),
            ] {
                if count_refs(&mut *conn, table, column, id).await? > 0 {
                    return Err(sqlx::Error::Protocol(format!(
                        "{REJECTED_PREFIX}团队下还有{label}引用，先清理再删除：{id}"
                    )));
                }
            }
            sqlx::query("DELETE FROM team_memberships WHERE team_id = ?1")
                .bind(id)
                .execute(&mut *conn)
                .await?;
            sqlx::query(TEAM_DELETE_SQL)
                .bind(id)
                .execute(&mut *conn)
                .await?;
        }
        Op::TeamMemberUpsert {
            team_id,
            user_id,
            role,
            enabled,
        } => {
            let before = existing_team_member(&mut *conn, team_id, user_id).await?;
            let Some((team_tenant, team_org, _)) =
                team_tenant_org_enabled(&mut *conn, team_id).await?
            else {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}团队不存在：{team_id}"
                )));
            };
            let Some(user) = existing_user(&mut *conn, user_id).await? else {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}用户不存在：{user_id}"
                )));
            };
            if user.tenant_id != team_tenant {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}团队成员的用户与团队必须在同一个租户：{user_id}@{team_id}"
                )));
            }
            if let Some(org_id) = team_org {
                match existing_org_member(&mut *conn, user_id, &org_id).await? {
                    Some(member) if member.enabled => {}
                    Some(_) => {
                        return Err(sqlx::Error::Protocol(format!(
                            "{REJECTED_PREFIX}用户 {user_id} 在团队所属组织 {org_id} 的成员关系已停用，不能加入该团队"
                        )))
                    }
                    None => {
                        return Err(sqlx::Error::Protocol(format!(
                            "{REJECTED_PREFIX}用户 {user_id} 还不是团队所属组织 {org_id} 的成员，不能加入该团队"
                        )))
                    }
                }
            }
            if before.is_none() && !user_enabled(&user) {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}用户已停用，不能加入团队：{user_id}"
                )));
            }
            let stays_enabled_admin = *enabled && role == "admin";
            if let Some(error) = removed_last_team_admin_error(
                conn,
                before.as_ref(),
                team_id,
                user_id,
                stays_enabled_admin,
                user_enabled(&user),
            )
            .await?
            {
                return Err(sqlx::Error::Protocol(format!("{REJECTED_PREFIX}{error}")));
            }
            sqlx::query(TEAM_MEMBER_UPSERT_SQL)
                .bind(team_id)
                .bind(user_id)
                .bind(role)
                .bind(if *enabled { 1_i64 } else { 0 })
                .execute(&mut *conn)
                .await?;
            // 成员关系停用等同移出团队：禁用其在该团队下的密钥。
            if !*enabled && display.key.ownership_ready() {
                sqlx::query(KEY_DISABLE_TEAM_MEMBER_SQL)
                    .bind(user_id)
                    .bind(team_id)
                    .execute(&mut *conn)
                    .await?;
            }
        }
        Op::TeamMemberRemove { team_id, user_id } => {
            let before = existing_team_member(&mut *conn, team_id, user_id).await?;
            if before.is_none() {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}团队成员关系不存在：{user_id}@{team_id}"
                )));
            }
            let was_user_enabled = existing_user(&mut *conn, user_id)
                .await?
                .as_ref()
                .is_some_and(user_enabled);
            if let Some(error) = removed_last_team_admin_error(
                conn,
                before.as_ref(),
                team_id,
                user_id,
                false,
                was_user_enabled,
            )
            .await?
            {
                return Err(sqlx::Error::Protocol(format!("{REJECTED_PREFIX}{error}")));
            }
            sqlx::query(TEAM_MEMBER_REMOVE_SQL)
                .bind(team_id)
                .bind(user_id)
                .execute(&mut *conn)
                .await?;
            // 移出团队时禁用该用户在该团队下的密钥（其个人/其他团队密钥不受影响）。
            if display.key.ownership_ready() {
                sqlx::query(KEY_DISABLE_TEAM_MEMBER_SQL)
                    .bind(user_id)
                    .bind(team_id)
                    .execute(&mut *conn)
                    .await?;
            }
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
            let before = existing_project(&mut *conn, id).await?;
            if let Some(before) = &before {
                if before.tenant_id != *tenant_id {
                    return Err(sqlx::Error::Protocol(format!(
                        "{REJECTED_PREFIX}项目所属租户建好后不可修改：{id}"
                    )));
                }
            }
            let Some((team_tenant, _, team_enabled)) =
                team_tenant_org_enabled(&mut *conn, team_id).await?
            else {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}所属团队不存在：{team_id}"
                )));
            };
            if team_tenant != *tenant_id {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}项目与所属团队必须在同一个租户：{id}@{team_id}"
                )));
            }
            let newly_attached = before.as_ref().is_none_or(|row| row.team_id != *team_id);
            if newly_attached && !team_enabled {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}所属团队已停用，不能把项目挂到它下面：{team_id}"
                )));
            }
            let models_text = models.as_ref().map(|list| json_text(list));
            let done = if display.project_models {
                sqlx::query(PROJECT_UPSERT_SQL_MODELS)
                    .bind(id)
                    .bind(tenant_id)
                    .bind(team_id)
                    .bind(project_alias.as_deref())
                    .bind(name.as_deref())
                    .bind(description.as_deref())
                    .bind(if *enabled { 1_i64 } else { 0 })
                    .bind(models_text.as_deref())
                    .execute(&mut *conn)
                    .await?
            } else {
                sqlx::query(PROJECT_UPSERT_SQL)
                    .bind(id)
                    .bind(tenant_id)
                    .bind(team_id)
                    .bind(project_alias.as_deref())
                    .bind(name.as_deref())
                    .bind(description.as_deref())
                    .bind(if *enabled { 1_i64 } else { 0 })
                    .execute(&mut *conn)
                    .await?
            };
            if done.rows_affected() == 0 {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}项目的所属租户与库里不一致：{id}（建好后不可修改）"
                )));
            }
        }
        Op::ProjectDisable { id } => {
            if existing_project(&mut *conn, id).await?.is_none() {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}项目不存在：{id}"
                )));
            }
            sqlx::query(PROJECT_DISABLE_SQL)
                .bind(id)
                .execute(&mut *conn)
                .await?;
        }
        Op::ProjectDelete { id } => {
            if existing_project(&mut *conn, id).await?.is_none() {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}项目不存在：{id}"
                )));
            }
            let key_ids: Vec<String> =
                sqlx::query_scalar("SELECT id FROM virtual_keys WHERE project_id = ?1 ORDER BY id")
                    .bind(id)
                    .fetch_all(&mut *conn)
                    .await?;
            if !key_ids.is_empty() {
                const LIST_LIMIT: usize = 20;
                let listed = key_ids
                    .iter()
                    .take(LIST_LIMIT)
                    .map(String::as_str)
                    .collect::<Vec<_>>()
                    .join("、");
                let detail = if key_ids.len() > LIST_LIMIT {
                    format!("共 {} 把，前 {} 把：{}", key_ids.len(), LIST_LIMIT, listed)
                } else {
                    format!("{} 把：{}", key_ids.len(), listed)
                };
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}项目下还有密钥引用（{detail}），先清理再删除：{id}"
                )));
            }
            sqlx::query(PROJECT_DELETE_SQL)
                .bind(id)
                .execute(&mut *conn)
                .await?;
        }
        Op::AgentUpsert {
            id,
            tenant_id,
            name,
            enabled,
            kill_switch,
        } => {
            let before = existing_agent_record(&mut *conn, id).await?;
            if let Some(before) = &before {
                if before.tenant_id != *tenant_id {
                    return Err(sqlx::Error::Protocol(format!(
                        "{REJECTED_PREFIX}Agent 所属租户建好后不可修改：{id}"
                    )));
                }
            }
            sqlx::query(AGENT_UPSERT_SQL)
                .bind(id)
                .bind(tenant_id)
                .bind(name)
                .bind(i64::from(*enabled))
                .bind(i64::from(*kill_switch))
                .execute(&mut *conn)
                .await?;
        }
        Op::AgentDisable { id } => {
            if existing_agent_record(&mut *conn, id).await?.is_none() {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}Agent 不存在：{id}"
                )));
            }
            sqlx::query(AGENT_DISABLE_SQL)
                .bind(id)
                .execute(&mut *conn)
                .await?;
        }
        Op::AgentEnable { id } => {
            if existing_agent_record(&mut *conn, id).await?.is_none() {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}Agent 不存在：{id}"
                )));
            }
            sqlx::query(AGENT_ENABLE_SQL)
                .bind(id)
                .execute(&mut *conn)
                .await?;
        }
        Op::DictionaryUpsert {
            kind,
            id,
            tenant_id,
            enabled,
            name,
        } => {
            let done = sqlx::query(DICTIONARY_UPSERT_SQL)
                .bind(kind)
                .bind(id)
                .bind(tenant_id)
                .bind(name.as_deref())
                .bind(if *enabled { 1_i64 } else { 0 })
                .execute(&mut *conn)
                .await?;
            // 一行都没动：编号已存在，而租户和要写的不一样（并发写入时的最后一道关）
            if done.rows_affected() == 0 {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}字典条目所属租户与库里不一致：{kind}/{id}（建好后不可修改）"
                )));
            }
        }
        Op::DictionaryDisable { kind, id } => {
            sqlx::query(DICTIONARY_DISABLE_SQL)
                .bind(kind)
                .bind(id)
                .execute(&mut *conn)
                .await?;
        }
        Op::KeyCreate { .. } => {
            // 签发材料（编号、明文、哈希）在算差异时就定下了；这里只是事务里的重读与写入。
            let Some((draft, sealed)) =
                issued.and_then(|draft| Some((draft, draft.sealed.as_ref()?)))
            else {
                return Err(sqlx::Error::Protocol(
                    "key.create 没有签发材料：apply 才生成明文，预览不写库".into(),
                ));
            };
            // 预览之后、写入之前，归属可能被停用或删掉、编号可能被占：事务里重读一遍
            let (errors, tenant) = check_key_issue(&mut *conn, draft, display).await?;
            if let Some(error) = errors.first() {
                return Err(sqlx::Error::Protocol(format!("{REJECTED_PREFIX}{error}")));
            }
            // 明文的租户前缀是按预览时读到的租户拼的：归属租户变了就对不上，拒掉
            if tenant
                .as_ref()
                .is_some_and(|tenant| *tenant != sealed.tenant_id)
            {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}密钥归属的租户在预览之后变了：{}（重新预览再来）",
                    draft.id
                )));
            }
            if !insert_key(conn, sealed, draft, display.key).await? {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}密钥编号已存在：{}（密钥不支持按修改处理）",
                    draft.id
                )));
            }
        }
        Op::KeyRevoke { id } => {
            // 先读后写：不存在就按被拒绝处理，一行都不动。已吊销的照常 UPDATE，实际没有变化。
            if existing_key(&mut *conn, id.as_str(), display.key)
                .await?
                .is_none()
            {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}密钥不存在：{id}"
                )));
            }
            sqlx::query(KEY_DISABLE_SQL)
                .bind(id.as_str())
                .execute(&mut *conn)
                .await?;
        }
        Op::SettingUpsert { key, value } => {
            let Some(normalized) = normalize_setting_value(key, value) else {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}设置值不合法：{key} = {value}"
                )));
            };
            sqlx::query(
                "INSERT INTO settings (key, value) VALUES (?1, ?2)
                 ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            )
            .bind(key)
            .bind(normalized)
            .execute(&mut *conn)
            .await?;
        }
        Op::McpCredentialSet { origin, secret } => {
            let origin =
                crate::mcp_bridge::policy::normalize_origin_entry(origin).map_err(|message| {
                    sqlx::Error::Protocol(format!("{REJECTED_PREFIX}MCP 凭证来源非法：{message}"))
                })?;
            let keys = secret_box().map_err(|error| sqlx::Error::Protocol(error.to_string()))?;
            let ciphertext = keys
                .seal(secret)
                .map_err(|error| sqlx::Error::Protocol(error.to_string()))?;
            sqlx::query(MCP_CREDENTIAL_UPSERT_SQL)
                .bind(&origin)
                .bind(ciphertext)
                .bind(crate::secret_box::fingerprint(secret))
                .bind(crate::secret_box::hint(secret))
                .bind(crate::time::rfc3339_now())
                .execute(&mut *conn)
                .await?;
        }
        Op::McpCredentialRemove { origin } => {
            let origin =
                crate::mcp_bridge::policy::normalize_origin_entry(origin).map_err(|message| {
                    sqlx::Error::Protocol(format!("{REJECTED_PREFIX}MCP 凭证来源非法：{message}"))
                })?;
            sqlx::query(MCP_CREDENTIAL_DELETE_SQL)
                .bind(origin)
                .execute(&mut *conn)
                .await?;
        }
        Op::KeySetAllowedModels { id, allowed_models } => {
            if existing_key(&mut *conn, id.as_str(), display.key)
                .await?
                .is_none()
            {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}密钥不存在：{id}"
                )));
            }
            // 老库没有 allowed_models 列：空数组是清空，本就无可清，跳过写列照常成功；
            // 非空名单已在 validate 阶段按缺列拒绝，到不了这里。
            if display.key.allowed_models {
                let value = if allowed_models.is_empty() {
                    None
                } else {
                    Some(json_text(allowed_models))
                };
                sqlx::query(KEY_SET_ALLOWED_MODELS_SQL)
                    .bind(value)
                    .bind(id.as_str())
                    .execute(&mut *conn)
                    .await?;
            }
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
            sqlx::query(MODEL_GROUP_UPSERT_SQL)
                .bind(id)
                .bind(display_name.as_deref())
                .bind(description.as_deref())
                .bind(if *published { 1_i64 } else { 0 })
                .bind(*default_context_window)
                .bind(*default_max_output_tokens)
                .bind(sort_strategy)
                .bind(*sort_order)
                .execute(&mut *conn)
                .await?;
            sqlx::query("DELETE FROM model_group_visibility WHERE model_group_id = ?1")
                .bind(id)
                .execute(&mut *conn)
                .await?;
            if visibility_mode == "selected" {
                let mut seen: Vec<&String> = visible_orgs.iter().collect();
                seen.sort();
                seen.dedup();
                for org_id in seen {
                    sqlx::query(
                        "INSERT OR IGNORE INTO model_group_visibility (model_group_id, org_id) VALUES (?1, ?2)",
                    )
                    .bind(id)
                    .bind(org_id)
                    .execute(&mut *conn)
                    .await?;
                }
            }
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
            sqlx::query(QUOTA_UPSERT_SQL)
                .bind(scope_kind)
                .bind(scope_id)
                .bind(period)
                .bind(*max_amount_micros)
                .bind(*max_tokens)
                .bind(*max_requests)
                .bind(*rpm)
                .bind(*tpm)
                .bind(*concurrency)
                .bind(limit_mode)
                .bind(overage_action)
                .bind(reason.as_deref().unwrap_or(""))
                .bind(actor)
                .bind(crate::time::rfc3339_now())
                .execute(&mut *conn)
                .await?;
        }
        Op::QuotaRemove {
            scope_kind,
            scope_id,
        } => {
            sqlx::query(QUOTA_REMOVE_SQL)
                .bind(scope_kind)
                .bind(scope_id)
                .execute(&mut *conn)
                .await?;
        }
        Op::KeyBlock { id } => {
            if existing_key(&mut *conn, id.as_str(), display.key)
                .await?
                .is_none()
            {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}密钥不存在：{id}"
                )));
            }
            sqlx::query(KEY_BLOCK_SQL)
                .bind(id.as_str())
                .execute(&mut *conn)
                .await?;
        }
        Op::KeyUnblock { id } => {
            if existing_key(&mut *conn, id.as_str(), display.key)
                .await?
                .is_none()
            {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}密钥不存在：{id}"
                )));
            }
            sqlx::query(KEY_UNBLOCK_SQL)
                .bind(id.as_str())
                .execute(&mut *conn)
                .await?;
        }
        Op::KeyDelete { id } => {
            if existing_key(&mut *conn, id.as_str(), display.key)
                .await?
                .is_none()
            {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}密钥不存在：{id}"
                )));
            }
            sqlx::query(KEY_DELETE_SQL)
                .bind(id.as_str())
                .execute(&mut *conn)
                .await?;
        }
        Op::KeySetAlias { id, key_alias } => {
            if existing_key(&mut *conn, id.as_str(), display.key)
                .await?
                .is_none()
            {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}密钥不存在：{id}"
                )));
            }
            let value = key_alias
                .as_deref()
                .map(str::trim)
                .filter(|value| !value.is_empty());
            sqlx::query(KEY_SET_ALIAS_SQL)
                .bind(value)
                .bind(id.as_str())
                .execute(&mut *conn)
                .await?;
        }
        Op::KeySetNote { id, note } => {
            if existing_key(&mut *conn, id.as_str(), display.key)
                .await?
                .is_none()
            {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}密钥不存在：{id}"
                )));
            }
            let value = note
                .as_deref()
                .map(str::trim)
                .filter(|value| !value.is_empty());
            sqlx::query(KEY_SET_NOTE_SQL)
                .bind(value)
                .bind(id.as_str())
                .execute(&mut *conn)
                .await?;
        }
        Op::KeySetExpiry { id, expires_at } => {
            // 事务里重读：预览之后密钥可能被别的写入删掉 / 改走。不存在按被拒绝处理。
            if existing_key(&mut *conn, id.as_str(), display.key)
                .await?
                .is_none()
            {
                return Err(sqlx::Error::Protocol(format!(
                    "{REJECTED_PREFIX}密钥不存在：{id}"
                )));
            }
            let normalized = match expires_at.as_deref() {
                None => None,
                Some(raw) => {
                    let Some(secs) = crate::time::unix_from_rfc3339(raw) else {
                        return Err(sqlx::Error::Protocol(format!(
                            "{REJECTED_PREFIX}到期时间不合法：{raw}"
                        )));
                    };
                    Some(crate::time::rfc3339_from_unix(secs.max(0) as u64))
                }
            };
            sqlx::query(KEY_SET_EXPIRY_SQL)
                .bind(normalized)
                .bind(id.as_str())
                .execute(&mut *conn)
                .await?;
        }
    }
    Ok(())
}
pub(super) async fn apply(pool: &SqlitePool, doc: &ChangeDoc) -> Result<Report, sqlx::Error> {
    apply_with_secret(pool, doc, &|| crate::secret_box::SecretBox::from_env()).await
}

/// 总钥匙来源由调用方传入，便于测试注入；生产路径 `apply` 只从环境读。
pub(super) async fn apply_with_secret<F>(
    pool: &SqlitePool,
    doc: &ChangeDoc,
    secret_box: &F,
) -> Result<Report, sqlx::Error>
where
    F: Fn() -> Result<crate::secret_box::SecretBox, crate::secret_box::SecretBoxError>,
{
    ensure_audit(pool).await?;
    let hash = payload_hash(doc);
    // 分类与结果在入口已经校验过；这里再算一次，是为了测试直接调用时也有值。
    let category = category_of(doc).unwrap_or_else(|_| "config".into());
    let result = result_of(doc).unwrap_or("applied");

    let display = DisplayColumns::detect(pool).await;
    let (mut report, _) = plan_with(pool, doc, display, false).await?;
    report.mode = "apply".into();
    if !report.ok {
        // 幂等删除类操作（如配额移除）第二次预览会因目标已不存在而报错；已应用的同内容
        // 变更号在这里认出重放，保留计划算出的免重载口径，不再记成被拒绝。
        let mut conn = pool.acquire().await?;
        if let Some((prior_hash, prior_result)) = prior_change(&mut conn, &doc.change_id).await? {
            if prior_result == "applied" && prior_hash == hash {
                report.ok = true;
                report.replayed = true;
                report.mode = "replay".into();
                report.exit_code = EXIT_OK;
                report.errors.clear();
                report.reload_required = !doc.ops.iter().all(|op| {
                    matches!(
                        op,
                        Op::QuotaUpsert { scope_kind, .. } | Op::QuotaRemove { scope_kind, .. }
                            if scope_kind == "org" || scope_kind == "key" || scope_kind == "team_member"
                    )
                });
                return Ok(report);
            }
        }
        // 被拒绝的变更没有落到数据上，所以没有改前改后
        Audit::new(doc, &hash, &category, "[]", "rejected")
            .insert(&mut conn, true)
            .await?;
        report.exit_code = EXIT_INVALID;
        report.reload_required = false;
        return Ok(report);
    }

    let changes_json =
        serde_json::to_string(&key_changes(&report.changes)).unwrap_or_else(|_| "[]".into());
    let audit = Audit::new(doc, &hash, &category, &changes_json, result);

    let mut tx = pool.begin().await?;
    match claim_change_id(&mut tx, &audit).await? {
        None => {}
        Some((previous_hash, previous_result)) => {
            if previous_result == "applied" {
                // 内容一致 = 幂等重放；不一致 = 409。两种都不写库，直接回滚。
                tx.rollback().await?;
                report.ok = previous_hash == hash;
                report.replayed = report.ok;
                report.mode = if report.ok {
                    "replay".into()
                } else {
                    "apply".into()
                };
                report.exit_code = if report.ok { EXIT_OK } else { EXIT_CONFLICT };
                report.reload_required = report.ok && report.reload_required;
                report.errors = if report.ok {
                    Vec::new()
                } else {
                    vec![format!(
                        "change_id 已用于另一份变更内容：{}（换一个 change_id 再提交）",
                        doc.change_id
                    )]
                };
                return Ok(report);
            }
            // 上次被拒绝的是同一个 id：同一条事务里改写审计行，接着写这次的 ops。
            audit.overwrite(&mut tx).await?;
        }
    }

    for op in &doc.ops {
        apply_op_with_secret(&mut tx, op, display, None, &doc.actor, secret_box).await?;
    }
    tx.commit().await?;

    report.ok = true;
    report.exit_code = EXIT_OK;
    // reload_required 由 plan_with 按实际差异算好，这里不再按「有没有操作」覆盖：
    // 只记审计的行（例如重载）和只改展示用列的变更，都不动网关的快照。
    Ok(report)
}
