//! admin_apply · 读现状：登记库与身份库里已有行的读取，供 dry-run 与写入前对比；行字段读取小工具。

use super::*;

/// 读一列文本。读不出来（类型不对等）当没有——展示字段不该让整次预览失败。
pub(super) fn text_column(row: &sqlx::sqlite::SqliteRow, column: &str) -> Option<String> {
    row.try_get::<Option<String>, _>(column).ok().flatten()
}

/// 库里的 JSON 数组列读成值。存的不是合法 JSON 时原样当字符串留着——差异要如实反映库里的内容。
pub(super) fn json_column(raw: Option<String>) -> Option<serde_json::Value> {
    raw.map(|text| serde_json::from_str(&text).unwrap_or(serde_json::Value::String(text)))
}

/// 列表写进库时的样子：紧凑的 JSON 数组。
pub(super) fn json_text(list: &[String]) -> String {
    serde_json::to_string(list).unwrap_or_else(|_| "[]".into())
}

/// 模型名单的规范化比较口径：去空、排序、去重；NULL 与空名单同视为未设置。
pub(super) fn normalized_models_list(list: &[String]) -> Vec<String> {
    let mut out: Vec<String> = list
        .iter()
        .filter(|item| !item.is_empty())
        .cloned()
        .collect();
    out.sort();
    out.dedup();
    out
}

/// 库里 `models` 列（解析后的 JSON 值）按同一口径规范化。
pub(super) fn normalized_org_models(value: Option<&serde_json::Value>) -> Vec<String> {
    let list: Vec<String> = match value {
        None | Some(serde_json::Value::Null) => Vec::new(),
        Some(serde_json::Value::Array(items)) => items
            .iter()
            .filter_map(|item| item.as_str().map(str::to_string))
            .collect(),
        Some(other) => vec![other.to_string()],
    };
    normalized_models_list(&list)
}

/// #352：读一条已保存 MCP 凭证的元数据（不含密文）。
pub(super) async fn existing_mcp_credential(
    pool: &SqlitePool,
    origin: &str,
) -> Result<Option<serde_json::Value>, sqlx::Error> {
    if schema::table_columns(pool, "mcp_credentials")
        .await
        .is_empty()
    {
        return Ok(None);
    }
    let row = sqlx::query(
        "SELECT origin, fingerprint, hint, updated_at FROM mcp_credentials WHERE origin = ?1",
    )
    .bind(origin)
    .fetch_optional(pool)
    .await?;
    Ok(row.map(|row| {
        serde_json::json!({
            "origin": text_column(&row, "origin").unwrap_or_default(),
            "fingerprint": text_column(&row, "fingerprint").unwrap_or_default(),
            "hint": text_column(&row, "hint").unwrap_or_default(),
            "updated_at": text_column(&row, "updated_at").unwrap_or_default(),
        })
    }))
}

/// 操作里的列表在报告里的样子：解析后的数组。
pub(super) fn list_value(list: Option<&[String]>) -> Option<serde_json::Value> {
    list.map(|items| {
        serde_json::Value::Array(
            items
                .iter()
                .map(|item| serde_json::Value::String(item.clone()))
                .collect(),
        )
    })
}

/// 读一条设置当前值；settings 表不存在时返回 None（写前校验会单独报缺表，预览仍可出差异行）。
pub(super) async fn existing_setting(
    pool: &SqlitePool,
    key: &str,
) -> Result<Option<String>, sqlx::Error> {
    match sqlx::query("SELECT value FROM settings WHERE key = ?1")
        .bind(key)
        .fetch_optional(pool)
        .await
    {
        Ok(row) => Ok(row.and_then(|row| row.try_get("value").ok())),
        Err(_) => Ok(None),
    }
}

pub(super) async fn existing_provider(
    pool: &SqlitePool,
    id: &str,
    display: DisplayColumns,
) -> Result<Option<ProviderRow>, sqlx::Error> {
    let sql = if display.provider_catalog {
        PROVIDER_SELECT_CATALOG_SQL
    } else if display.provider {
        PROVIDER_SELECT_DISPLAY_SQL
    } else {
        PROVIDER_SELECT_SQL
    };
    let row = sqlx::query(sql).bind(id).fetch_optional(pool).await?;
    Ok(row.map(|r| {
        let mut out = ProviderRow {
            id: r.get("id"),
            name: r.get("name"),
            credential_ref: r.get("credential_ref"),
            enabled: r.get::<i64, _>("enabled") != 0,
            logo: None,
            logo_color: None,
            provider_type: None,
            website: None,
            api_key_url: None,
            sort_order: None,
        };
        if display.provider || display.provider_catalog {
            out.logo = text_column(&r, "logo");
            out.logo_color = text_column(&r, "logo_color");
        }
        if display.provider_catalog {
            out.provider_type = text_column(&r, "type");
            out.website = text_column(&r, "website");
            out.api_key_url = text_column(&r, "api_key_url");
            out.sort_order = r.try_get::<Option<i64>, _>("sort_order").ok().flatten();
        }
        out
    }))
}
pub(super) async fn existing_endpoint(
    pool: &SqlitePool,
    id: &str,
    display: DisplayColumns,
) -> Result<Option<EndpointRow>, sqlx::Error> {
    let mut sql = String::from(
        "SELECT id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled, model_version, context_window, max_output_tokens",
    );
    if display.endpoint {
        sql.push_str(", input_modalities, effort_levels, effort_default");
    }
    if display.endpoint_bridge {
        sql.push_str(", mcp_bridge_enabled");
    }
    sql.push_str(" FROM endpoints WHERE id = ?1");
    let row = sqlx::query(sqlx::AssertSqlSafe(sql))
        .bind(id)
        .fetch_optional(pool)
        .await?;
    Ok(row.map(|r| {
        let mut out = EndpointRow {
            id: r.get("id"),
            provider_id: r.get("provider_id"),
            model_name: r.get("model_name"),
            native_format: r.get("native_format"),
            upstream_model: r.get("upstream_model"),
            base_url: r.get("base_url"),
            model_kind: r.get("model_kind"),
            priority: r.get("priority"),
            enabled: r.get::<i64, _>("enabled") != 0,
            model_version: r.get("model_version"),
            context_window: r.get("context_window"),
            max_output_tokens: r.get("max_output_tokens"),
            input_modalities: None,
            effort_levels: None,
            effort_default: None,
            mcp_bridge_enabled: None,
        };
        if display.endpoint {
            out.input_modalities = json_column(text_column(&r, "input_modalities"));
            out.effort_levels = json_column(text_column(&r, "effort_levels"));
            out.effort_default = text_column(&r, "effort_default");
        }
        if display.endpoint_bridge {
            out.mcp_bridge_enabled = Some(r.get::<i64, _>(ENDPOINT_BRIDGE_COLUMN) != 0);
        }
        out
    }))
}
pub(super) async fn provider_exists<'a, E>(executor: E, id: &str) -> Result<bool, sqlx::Error>
where
    E: sqlx::Executor<'a, Database = sqlx::Sqlite>,
{
    let row = sqlx::query("SELECT 1 FROM providers WHERE id = ?1")
        .bind(id)
        .fetch_optional(executor)
        .await?;
    Ok(row.is_some())
}

pub(super) async fn existing_org(
    pool: &SqlitePool,
    id: &str,
    display: DisplayColumns,
) -> Result<Option<OrgRow>, sqlx::Error> {
    // 两个可选列各自探测：可能只有 name、只有 cost_center，或都没有。
    let mut sql = String::from("SELECT id, tenant_id, kind, enabled");
    if display.org_name {
        sql.push_str(", name");
    }
    if display.org_cost_center {
        sql.push_str(", cost_center");
    }
    if display.org_contact {
        sql.push_str(", contact_name, contact_email");
    }
    if display.org_models {
        sql.push_str(", models");
    }
    sql.push_str(" FROM organizations WHERE id = ?1");
    let row = sqlx::query(sqlx::AssertSqlSafe(sql))
        .bind(id)
        .fetch_optional(pool)
        .await?;
    Ok(row.map(|r| {
        let mut out = OrgRow {
            id: r.get("id"),
            tenant_id: r.get("tenant_id"),
            kind: r.get("kind"),
            enabled: r.get::<i64, _>("enabled") != 0,
            name: None,
            cost_center: None,
            contact_name: None,
            contact_email: None,
            models: None,
        };
        if display.org_name {
            out.name = text_column(&r, "name");
        }
        if display.org_cost_center {
            out.cost_center = text_column(&r, ORG_COST_CENTER_COLUMN);
        }
        if display.org_contact {
            out.contact_name = text_column(&r, "contact_name");
            out.contact_email = text_column(&r, "contact_email");
        }
        if display.org_models {
            out.models = json_column(text_column(&r, ORG_MODELS_COLUMN));
        }
        out
    }))
}

/// 读一条归属字典条目（按 kind + id）。连接与连接池都能传：预览用连接池，写入在事务里用连接。
pub(super) async fn existing_dictionary<'a, E>(
    executor: E,
    kind: &str,
    id: &str,
) -> Result<Option<DictionaryRow>, sqlx::Error>
where
    E: sqlx::Executor<'a, Database = sqlx::Sqlite>,
{
    let row = sqlx::query(DICTIONARY_SELECT_SQL)
        .bind(kind)
        .bind(id)
        .fetch_optional(executor)
        .await?;
    Ok(row.map(|r| DictionaryRow {
        kind: r.get("kind"),
        id: r.get("id"),
        tenant_id: r.get("tenant_id"),
        name: text_column(&r, "name"),
        enabled: r.get::<i64, _>("enabled") != 0,
    }))
}

/// 归属字典种类的中文名（校验消息用）；未知种类按「条目」兜底。
pub(super) fn dictionary_kind_label(kind: &str) -> &'static str {
    match kind {
        "application" => "应用",
        "tool" => "工具",
        _ => "条目",
    }
}

/// 新密钥的默认应用 / 工具引用校验（只在身份库具备字典表全列时调用）：
/// 条目必须存在、与主体同租户、处于启用状态。
pub(super) fn dictionary_ref_errors(
    entry: Option<DictionaryRow>,
    kind: &str,
    id: &str,
    tenant_id: &str,
) -> Vec<String> {
    let label = dictionary_kind_label(kind);
    let Some(entry) = entry else {
        return vec![format!(
            "{label}不在归属字典：{id}（先在归属字典里建好并启用）"
        )];
    };
    let mut errors = Vec::new();
    if entry.tenant_id != tenant_id {
        errors.push(format!(
            "{label} {id} 属于租户 {}，与主体租户 {tenant_id} 不一致（不能引用）",
            entry.tenant_id
        ));
    }
    if !entry.enabled {
        errors.push(format!("{label}已停用，不能作为新密钥的默认{label}：{id}"));
    }
    errors
}

/// 读一条内部用户行。没有这张表/列时由上层校验先拦住，这里照常查询。
pub(super) async fn existing_user<'a, E>(
    executor: E,
    id: &str,
) -> Result<Option<UserRow>, sqlx::Error>
where
    E: sqlx::Executor<'a, Database = sqlx::Sqlite>,
{
    let row = sqlx::query(USER_SELECT_SQL)
        .bind(id)
        .fetch_optional(executor)
        .await?;
    Ok(row.map(|r| UserRow {
        id: r.get("id"),
        tenant_id: r.get("tenant_id"),
        kind: r.get("kind"),
        login_name: text_column(&r, "login_name"),
        display_name: text_column(&r, "display_name"),
        enabled: r.get::<i64, _>("enabled") != 0,
        status: r.get("status"),
    }))
}

/// 读一条组织成员关系。
pub(super) async fn existing_org_member<'a, E>(
    executor: E,
    user_id: &str,
    organization_id: &str,
) -> Result<Option<OrgMemberRow>, sqlx::Error>
where
    E: sqlx::Executor<'a, Database = sqlx::Sqlite>,
{
    let row = sqlx::query(
        "SELECT user_id, organization_id, user_role, enabled FROM organization_memberships WHERE user_id = ?1 AND organization_id = ?2",
    )
    .bind(user_id)
    .bind(organization_id)
    .fetch_optional(executor)
    .await?;
    Ok(row.map(|r| OrgMemberRow {
        user_id: r.get("user_id"),
        organization_id: r.get("organization_id"),
        user_role: r.get("user_role"),
        enabled: r.get::<i64, _>("enabled") != 0,
    }))
}

/// 读一条团队行。
pub(super) async fn existing_team<'a, E>(
    executor: E,
    id: &str,
) -> Result<Option<TeamRow>, sqlx::Error>
where
    E: sqlx::Executor<'a, Database = sqlx::Sqlite>,
{
    let row = sqlx::query(TEAM_SELECT_SQL)
        .bind(id)
        .fetch_optional(executor)
        .await?;
    Ok(row.map(|r| TeamRow {
        id: r.get("id"),
        tenant_id: r.get("tenant_id"),
        organization_id: text_column(&r, "organization_id"),
        name: text_column(&r, "name"),
        team_alias: text_column(&r, "team_alias"),
        description: text_column(&r, "description"),
        models: json_column(text_column(&r, "models")),
        enabled: r.get::<i64, _>("enabled") != 0,
    }))
}

/// 读一条团队成员关系。
pub(super) async fn existing_team_member<'a, E>(
    executor: E,
    team_id: &str,
    user_id: &str,
) -> Result<Option<TeamMemberRow>, sqlx::Error>
where
    E: sqlx::Executor<'a, Database = sqlx::Sqlite>,
{
    let row = sqlx::query(
        "SELECT team_id, user_id, role, enabled FROM team_memberships WHERE team_id = ?1 AND user_id = ?2",
    )
    .bind(team_id)
    .bind(user_id)
    .fetch_optional(executor)
    .await?;
    Ok(row.map(|r| TeamMemberRow {
        team_id: r.get("team_id"),
        user_id: r.get("user_id"),
        role: r.get("role"),
        enabled: r.get::<i64, _>("enabled") != 0,
    }))
}

/// 读一条项目行。
pub(super) async fn existing_project<'a, E>(
    executor: E,
    id: &str,
) -> Result<Option<ProjectRow>, sqlx::Error>
where
    E: sqlx::Executor<'a, Database = sqlx::Sqlite>,
{
    let row = sqlx::query(PROJECT_SELECT_SQL)
        .bind(id)
        .fetch_optional(executor)
        .await?;
    Ok(row.map(|r| ProjectRow {
        id: r.get("id"),
        tenant_id: r.get("tenant_id"),
        team_id: r
            .try_get::<Option<String>, _>("team_id")
            .ok()
            .flatten()
            .unwrap_or_default(),
        project_alias: text_column(&r, "project_alias"),
        name: text_column(&r, "name"),
        description: text_column(&r, "description"),
        models: json_column(text_column(&r, "models")),
        enabled: r.get::<i64, _>("enabled") != 0,
    }))
}

/// 读一条 Agent 完整行（M16.16，含展示名）。
pub(super) async fn existing_agent_record<'a, E>(
    executor: E,
    id: &str,
) -> Result<Option<AgentRecord>, sqlx::Error>
where
    E: sqlx::Executor<'a, Database = sqlx::Sqlite>,
{
    let row = sqlx::query(AGENT_RECORD_SELECT_SQL)
        .bind(id)
        .fetch_optional(executor)
        .await?;
    Ok(row.map(|r| AgentRecord {
        id: r.get("id"),
        tenant_id: r.get("tenant_id"),
        name: text_column(&r, "name"),
        enabled: r.get::<i64, _>("enabled") != 0,
        kill_switch: r.get::<i64, _>("kill_switch") != 0,
    }))
}

/// 读一条 Agent 行（keys v7 agents）。
pub(super) async fn existing_agent<'a, E>(
    executor: E,
    id: &str,
) -> Result<Option<AgentRow>, sqlx::Error>
where
    E: sqlx::Executor<'a, Database = sqlx::Sqlite>,
{
    let row = sqlx::query(AGENT_SELECT_SQL)
        .bind(id)
        .fetch_optional(executor)
        .await?;
    Ok(row.map(|r| AgentRow {
        tenant_id: r.get("tenant_id"),
        enabled: r.get::<i64, _>("enabled") != 0,
        kill_switch: r.get::<i64, _>("kill_switch") != 0,
    }))
}

/// 团队的（租户, 所属组织, 是否启用）。没有这个团队就是 None。
pub(super) async fn team_tenant_org_enabled<'a, E>(
    executor: E,
    team_id: &str,
) -> Result<Option<(String, Option<String>, bool)>, sqlx::Error>
where
    E: sqlx::Executor<'a, Database = sqlx::Sqlite>,
{
    let row = sqlx::query("SELECT tenant_id, organization_id, enabled FROM teams WHERE id = ?1")
        .bind(team_id)
        .fetch_optional(executor)
        .await?;
    Ok(row.map(|r| {
        (
            r.get("tenant_id"),
            text_column(&r, "organization_id"),
            r.get::<i64, _>("enabled") != 0,
        )
    }))
}

/// 用户本身是否启用：与数据面认证链同一判定（enabled=1 且 status 不是 disabled）。
pub(super) fn user_enabled(user: &UserRow) -> bool {
    user.enabled && user.status != "disabled"
}

/// 最后一名启用组织管理员的冲突文案（网关与管理面共用同一句）。
fn last_org_admin_error(organization_id: &str) -> String {
    format!("至少保留一个启用中的组织管理员：{organization_id}")
}

/// 组织里除指定用户外还有多少个启用中的组织管理员（成员关系与用户本身都要启用）。
pub(super) async fn other_enabled_org_admins(
    conn: &mut sqlx::SqliteConnection,
    organization_id: &str,
    exclude_user_id: &str,
) -> Result<i64, sqlx::Error> {
    let row = sqlx::query(
        "SELECT COUNT(*) AS n FROM organization_memberships m JOIN users u ON u.id = m.user_id WHERE m.organization_id = ?1 AND m.user_role = 'org_admin' AND m.enabled = 1 AND m.user_id <> ?2 AND u.enabled = 1 AND u.status <> 'disabled'",
    )
    .bind(organization_id)
    .bind(exclude_user_id)
    .fetch_one(&mut *conn)
    .await?;
    Ok(row.get("n"))
}

/// 组织成员关系变更的最后一道保护：不能把组织最后一个启用中的管理员删掉/降级/停用。
/// `was_user_enabled` 是变更前用户本身是否启用——已停用用户的成员关系不算启用管理员。
pub(super) async fn removed_last_admin_error(
    conn: &mut sqlx::SqliteConnection,
    existing: Option<&OrgMemberRow>,
    organization_id: &str,
    user_id: &str,
    stays_enabled_admin: bool,
    was_user_enabled: bool,
) -> Result<Option<String>, sqlx::Error> {
    let was_enabled_admin = was_user_enabled
        && existing.is_some_and(|member| member.enabled && member.user_role == "org_admin");
    if was_enabled_admin
        && !stays_enabled_admin
        && other_enabled_org_admins(conn, organization_id, user_id).await? == 0
    {
        return Ok(Some(last_org_admin_error(organization_id)));
    }
    Ok(None)
}

/// 用户丧失启用状态时，逐个检查其所有启用 org_admin 成员关系所在组织：返回会让这些组织
/// 失去最后一名启用管理员的冲突文案（按组织编号排序；本来就没有启用管理员的组织不加阻塞）。
pub(super) async fn user_disable_last_admin_errors(
    conn: &mut sqlx::SqliteConnection,
    user_id: &str,
) -> Result<Vec<String>, sqlx::Error> {
    let rows = sqlx::query(
        "SELECT m.organization_id FROM organization_memberships m JOIN users u ON u.id = m.user_id WHERE m.user_id = ?1 AND m.user_role = 'org_admin' AND m.enabled = 1 AND u.enabled = 1 AND u.status <> 'disabled' AND NOT EXISTS (SELECT 1 FROM organization_memberships o JOIN users ou ON ou.id = o.user_id WHERE o.organization_id = m.organization_id AND o.user_role = 'org_admin' AND o.enabled = 1 AND o.user_id <> m.user_id AND ou.enabled = 1 AND ou.status <> 'disabled') ORDER BY m.organization_id",
    )
    .bind(user_id)
    .fetch_all(&mut *conn)
    .await?;
    Ok(rows
        .iter()
        .map(|row| last_org_admin_error(&row.get::<String, _>("organization_id")))
        .collect())
}

/// 团队里除指定用户外还有多少个启用中的团队管理员（成员关系与用户本身都要启用）。
pub(super) async fn other_enabled_team_admins(
    conn: &mut sqlx::SqliteConnection,
    team_id: &str,
    exclude_user_id: &str,
) -> Result<i64, sqlx::Error> {
    let row = sqlx::query(
        "SELECT COUNT(*) AS n FROM team_memberships tm JOIN users u ON u.id = tm.user_id WHERE tm.team_id = ?1 AND tm.role = 'admin' AND tm.enabled = 1 AND tm.user_id <> ?2 AND u.enabled = 1 AND u.status <> 'disabled'",
    )
    .bind(team_id)
    .bind(exclude_user_id)
    .fetch_one(&mut *conn)
    .await?;
    Ok(row.get("n"))
}

/// 团队成员变更的保护：每个团队至少保留一个启用中的团队管理员。
/// `was_user_enabled` 是变更前用户本身是否启用——已停用用户的成员关系不算启用管理员。
pub(super) async fn removed_last_team_admin_error(
    conn: &mut sqlx::SqliteConnection,
    existing: Option<&TeamMemberRow>,
    team_id: &str,
    user_id: &str,
    stays_enabled_admin: bool,
    was_user_enabled: bool,
) -> Result<Option<String>, sqlx::Error> {
    let was_enabled_admin =
        was_user_enabled && existing.is_some_and(|member| member.enabled && member.role == "admin");
    if was_enabled_admin
        && !stays_enabled_admin
        && other_enabled_team_admins(conn, team_id, user_id).await? == 0
    {
        return Ok(Some(format!("至少保留一个启用中的团队管理员：{team_id}")));
    }
    Ok(None)
}

/// 所属组织的（租户, 是否启用）。没有这个组织就是 None。
pub(super) async fn org_tenant_and_enabled<'a, E>(
    executor: E,
    org_id: &str,
) -> Result<Option<(String, bool)>, sqlx::Error>
where
    E: sqlx::Executor<'a, Database = sqlx::Sqlite>,
{
    let row = sqlx::query("SELECT tenant_id, enabled FROM organizations WHERE id = ?1")
        .bind(org_id)
        .fetch_optional(executor)
        .await?;
    Ok(row.map(|r| (r.get("tenant_id"), r.get::<i64, _>("enabled") != 0)))
}

/// 要查库才判得了的三条规则：所属组织存在、和主体同租户、**新建时**组织处于启用状态。
///
/// 已有的主体不受组织启停的影响——组织停用时它名下的主体原样保留，恢复后继续可用。
/// 预览和写入各调一次，写入时在事务里重读。
/// 读一条模型组及其发布矩阵（M3.2 / M3.3）。
pub(super) async fn existing_model_group(
    pool: &SqlitePool,
    id: &str,
) -> Result<Option<ModelGroupRow>, sqlx::Error> {
    let row = sqlx::query(MODEL_GROUP_SELECT_SQL)
        .bind(id)
        .fetch_optional(pool)
        .await?;
    let Some(r) = row else {
        return Ok(None);
    };
    let mut visible_orgs: Vec<String> = sqlx::query(
        "SELECT org_id FROM model_group_visibility WHERE model_group_id = ?1 ORDER BY org_id",
    )
    .bind(id)
    .fetch_all(pool)
    .await?
    .iter()
    .filter_map(|row| row.try_get::<String, _>(0).ok())
    .collect();
    visible_orgs.sort();
    let visibility_mode = if visible_orgs.is_empty() {
        "all".to_string()
    } else {
        "selected".to_string()
    };
    Ok(Some(ModelGroupRow {
        id: r.get("id"),
        display_name: text_column(&r, "display_name"),
        description: text_column(&r, "description"),
        published: r.get::<i64, _>("published") != 0,
        default_context_window: r
            .try_get::<Option<i64>, _>("default_context_window")
            .ok()
            .flatten(),
        default_max_output_tokens: r
            .try_get::<Option<i64>, _>("default_max_output_tokens")
            .ok()
            .flatten(),
        sort_strategy: r
            .try_get::<String, _>("sort_strategy")
            .unwrap_or_else(|_| "priority".into()),
        sort_order: r.try_get::<Option<i64>, _>("sort_order").ok().flatten(),
        visibility_mode,
        visible_orgs,
    }))
}

/// 读一条配额策略（M4.5 / M6）。
pub(super) async fn existing_quota(
    pool: &SqlitePool,
    scope_kind: &str,
    scope_id: &str,
) -> Result<Option<QuotaRow>, sqlx::Error> {
    let row = sqlx::query(QUOTA_SELECT_SQL)
        .bind(scope_kind)
        .bind(scope_id)
        .fetch_optional(pool)
        .await?;
    Ok(row.map(|r| QuotaRow {
        scope_kind: r.get("scope_kind"),
        scope_id: r.get("scope_id"),
        period: r.get("period"),
        max_amount_micros: r
            .try_get::<Option<i64>, _>("max_amount_micros")
            .ok()
            .flatten(),
        max_tokens: r.try_get::<Option<i64>, _>("max_tokens").ok().flatten(),
        max_requests: r.try_get::<Option<i64>, _>("max_requests").ok().flatten(),
        rpm: r.try_get::<Option<i64>, _>("rpm").ok().flatten(),
        tpm: r.try_get::<Option<i64>, _>("tpm").ok().flatten(),
        concurrency: r.try_get::<Option<i64>, _>("concurrency").ok().flatten(),
        limit_mode: r.get("limit_mode"),
        overage_action: r.get("overage_action"),
        reason: r.get("reason"),
    }))
}

/// 统计一张表里某列等于给定值的行数（删除前依赖检查用）。
pub(super) async fn count_refs(
    conn: &mut sqlx::SqliteConnection,
    table: &str,
    column: &str,
    value: &str,
) -> Result<i64, sqlx::Error> {
    let sql = format!("SELECT COUNT(*) AS n FROM {table} WHERE {column} = ?1");
    let row = sqlx::query(sqlx::AssertSqlSafe(sql))
        .bind(value)
        .fetch_one(conn)
        .await?;
    Ok(row.get::<i64, _>("n"))
}

/// 团队删除前的引用清单：预览与事务内复查共用同一份检查，项目与密钥两类各一行、按编号排序、一次列全不截断。
/// 旧库缺 projects 表或必需列时失败关闭并给迁移提示；virtual_keys 缺 key_alias 列时只列密钥编号。
pub(super) async fn team_delete_reference_errors(
    conn: &mut sqlx::SqliteConnection,
    team_id: &str,
    display: DisplayColumns,
) -> Result<Vec<String>, sqlx::Error> {
    let mut errors = Vec::new();
    if !display.projects {
        errors.push(
            "身份库缺少项目表或列不全（需要 projects：id / tenant_id / team_id / project_alias / name / description / enabled），先运行 admin migrate --keys <path> 补齐".into(),
        );
    } else {
        let rows = sqlx::query(
            "SELECT id, name, project_alias FROM projects WHERE team_id = ?1 ORDER BY id",
        )
        .bind(team_id)
        .fetch_all(&mut *conn)
        .await?;
        if !rows.is_empty() {
            let items: Vec<String> = rows
                .iter()
                .map(|row| {
                    let id: String = row.get("id");
                    let labels = [text_column(row, "name"), text_column(row, "project_alias")];
                    reference_item(&id, &labels)
                })
                .collect();
            errors.push(format!(
                "团队下还有项目引用 {} 个，先清理再删除：{team_id}（{}）",
                rows.len(),
                items.join("、")
            ));
        }
    }
    let key_sql = if display.key.key_alias {
        "SELECT id, key_alias FROM virtual_keys WHERE team_id = ?1 ORDER BY id"
    } else {
        "SELECT id FROM virtual_keys WHERE team_id = ?1 ORDER BY id"
    };
    let rows = sqlx::query(key_sql)
        .bind(team_id)
        .fetch_all(&mut *conn)
        .await?;
    if !rows.is_empty() {
        let items: Vec<String> = rows
            .iter()
            .map(|row| {
                let id: String = row.get("id");
                let alias = if display.key.key_alias {
                    text_column(row, "key_alias")
                } else {
                    None
                };
                reference_item(&id, &[alias])
            })
            .collect();
        errors.push(format!(
            "团队下还有密钥引用 {} 把，先清理再删除：{team_id}（{}）",
            rows.len(),
            items.join("、")
        ));
    }
    Ok(errors)
}

/// 引用清单里的一个对象：编号有名称/别名时附在括号里，多个标签用「/」分隔。
fn reference_item(id: &str, labels: &[Option<String>]) -> String {
    let labels: Vec<&str> = labels
        .iter()
        .flatten()
        .map(String::as_str)
        .map(str::trim)
        .filter(|label| !label.is_empty())
        .collect();
    if labels.is_empty() {
        id.to_string()
    } else {
        format!("{id}（{}）", labels.join("/"))
    }
}

// ─── #481 组织删除：一次列全的引用/成员影响面检查与事务内删除 ─────────────────

/// 一次组织删除检查的完整结果：组织行（不存在为 None）、删除前快照、报告用清单、审计用成员影响面与拒绝原因。
pub(super) struct OrgDeleteCheck {
    pub(super) row: Option<OrgRow>,
    pub(super) snapshot: Option<serde_json::Value>,
    pub(super) info: Option<serde_json::Value>,
    pub(super) member_impact: Option<serde_json::Value>,
    pub(super) errors: Vec<String>,
}

/// 在当前连接上探测一张表的列（与 `schema::table_columns` 同口径，事务内也能用）。
async fn conn_columns(conn: &mut sqlx::SqliteConnection, table: &str) -> Vec<String> {
    let quoted = format!("\"{}\"", table.replace('"', "\"\""));
    match sqlx::query(sqlx::AssertSqlSafe(format!("PRAGMA table_info({quoted})")))
        .fetch_all(&mut *conn)
        .await
    {
        Ok(rows) => rows
            .iter()
            .filter_map(|row| row.try_get::<String, _>("name").ok())
            .collect(),
        Err(_) => Vec::new(),
    }
}

fn has_column(columns: &[String], name: &str) -> bool {
    columns.iter().any(|column| column == name)
}

/// 预览与应用共用的组织删除检查：存在、启用状态、团队与密钥引用（一次列全）、随删成员关系影响面。
/// 老库缺可选列时降级（不出现该字段、标识退回编号），不得报缺列。
pub(super) async fn org_delete_check(
    conn: &mut sqlx::SqliteConnection,
    id: &str,
    display: DisplayColumns,
) -> Result<OrgDeleteCheck, sqlx::Error> {
    let mut sql = String::from("SELECT id, tenant_id, kind, enabled");
    if display.org_name {
        sql.push_str(", name");
    }
    if display.org_cost_center {
        sql.push_str(", cost_center");
    }
    if display.org_contact {
        sql.push_str(", contact_name, contact_email");
    }
    if display.org_models {
        sql.push_str(", models");
    }
    sql.push_str(" FROM organizations WHERE id = ?1");
    let row = sqlx::query(sqlx::AssertSqlSafe(sql))
        .bind(id)
        .fetch_optional(&mut *conn)
        .await?;
    let Some(row) = row else {
        return Ok(OrgDeleteCheck {
            row: None,
            snapshot: None,
            info: None,
            member_impact: None,
            errors: vec![format!("组织不存在：{id}")],
        });
    };
    let mut org = OrgRow {
        id: row.get("id"),
        tenant_id: row.get("tenant_id"),
        kind: row.get("kind"),
        enabled: row.get::<i64, _>("enabled") != 0,
        name: None,
        cost_center: None,
        contact_name: None,
        contact_email: None,
        models: None,
    };
    if display.org_name {
        org.name = text_column(&row, "name");
    }
    if display.org_cost_center {
        org.cost_center = text_column(&row, ORG_COST_CENTER_COLUMN);
    }
    if display.org_contact {
        org.contact_name = text_column(&row, "contact_name");
        org.contact_email = text_column(&row, "contact_email");
    }
    if display.org_models {
        org.models = json_column(text_column(&row, ORG_MODELS_COLUMN));
    }

    // 删除前快照：固定四列 + 身份库存在的展示列（空值写 null，不省略、不臆造；缺列不出现）。
    let mut snapshot = serde_json::Map::new();
    snapshot.insert("id".into(), serde_json::json!(org.id));
    snapshot.insert("tenant_id".into(), serde_json::json!(org.tenant_id));
    snapshot.insert("kind".into(), serde_json::json!(org.kind));
    snapshot.insert("enabled".into(), serde_json::json!(org.enabled));
    if display.org_name {
        snapshot.insert("name".into(), serde_json::json!(org.name));
    }
    if display.org_cost_center {
        snapshot.insert("cost_center".into(), serde_json::json!(org.cost_center));
    }
    if display.org_contact {
        snapshot.insert("contact_name".into(), serde_json::json!(org.contact_name));
        snapshot.insert("contact_email".into(), serde_json::json!(org.contact_email));
    }
    if display.org_models {
        snapshot.insert(
            "models".into(),
            org.models.clone().unwrap_or(serde_json::Value::Null),
        );
    }

    let team_columns = conn_columns(&mut *conn, "teams").await;
    let project_columns = conn_columns(&mut *conn, "projects").await;
    let user_columns = conn_columns(&mut *conn, "users").await;
    let member_columns = conn_columns(&mut *conn, "organization_memberships").await;
    let teams_table = !team_columns.is_empty();
    let team_name = has_column(&team_columns, "name");
    let team_alias = has_column(&team_columns, "team_alias");
    let projects_table = !project_columns.is_empty();
    let users_table = !user_columns.is_empty();
    let user_login_name = has_column(&user_columns, "login_name");
    let user_display_name = has_column(&user_columns, "display_name");
    let memberships_table = !member_columns.is_empty();
    let membership_role = has_column(&member_columns, "user_role");

    let mut teams: Vec<OrgDeleteTeam> = Vec::new();
    if teams_table {
        let mut team_sql = String::from("SELECT id, enabled");
        if team_name {
            team_sql.push_str(", name");
        }
        if team_alias {
            team_sql.push_str(", team_alias");
        }
        team_sql.push_str(" FROM teams WHERE organization_id = ?1 ORDER BY id");
        let rows = sqlx::query(sqlx::AssertSqlSafe(team_sql))
            .bind(id)
            .fetch_all(&mut *conn)
            .await?;
        for row in rows {
            let team_id: String = row.get("id");
            let enabled = row.get::<i64, _>("enabled") != 0;
            let mut extra = serde_json::Map::new();
            let mut name = None;
            let mut alias = None;
            if team_name {
                let value = text_column(&row, "name");
                name = value.clone();
                extra.insert("name".into(), serde_json::json!(value));
            }
            if team_alias {
                let value = text_column(&row, "team_alias");
                alias = value.clone();
                extra.insert("team_alias".into(), serde_json::json!(value));
            }
            let project_count = if projects_table {
                sqlx::query_scalar::<_, i64>("SELECT COUNT(*) FROM projects WHERE team_id = ?1")
                    .bind(&team_id)
                    .fetch_one(&mut *conn)
                    .await?
            } else {
                0
            };
            let label = name
                .filter(|value| !value.is_empty())
                .or_else(|| alias.filter(|value| !value.is_empty()))
                .unwrap_or_else(|| team_id.clone());
            teams.push(OrgDeleteTeam {
                id: team_id,
                display: extra,
                label,
                enabled,
                project_count,
            });
        }
    }

    // 组织归属密钥口径与组织目录/详情一致：COALESCE(virtual_keys.organization_id, teams.organization_id)。
    let mut keys: Vec<OrgDeleteKey> = Vec::new();
    if display.key.organization {
        let mut key_sql = String::from("SELECT k.id, k.enabled");
        if display.key.key_prefix {
            key_sql.push_str(", k.key_prefix");
        }
        if display.key.key_alias {
            key_sql.push_str(", k.key_alias");
        }
        if display.key.team && teams_table {
            key_sql.push_str(
                " FROM virtual_keys k LEFT JOIN teams t ON t.id = k.team_id \
                 WHERE COALESCE(k.organization_id, t.organization_id) = ?1 ORDER BY k.id",
            );
        } else {
            key_sql.push_str(" FROM virtual_keys k WHERE k.organization_id = ?1 ORDER BY k.id");
        }
        let rows = sqlx::query(sqlx::AssertSqlSafe(key_sql))
            .bind(id)
            .fetch_all(&mut *conn)
            .await?;
        for row in rows {
            let key_id: String = row.get("id");
            let enabled = row.get::<i64, _>("enabled") != 0;
            let mut extra = serde_json::Map::new();
            let mut prefix = None;
            if display.key.key_prefix {
                let value = text_column(&row, "key_prefix");
                prefix = value.clone();
                extra.insert("key_prefix".into(), serde_json::json!(value));
            }
            if display.key.key_alias {
                let value = text_column(&row, "key_alias");
                extra.insert("key_alias".into(), serde_json::json!(value));
            }
            let label = prefix
                .filter(|value| !value.is_empty())
                .unwrap_or_else(|| key_id.clone());
            keys.push(OrgDeleteKey {
                id: key_id,
                display: extra,
                label,
                enabled,
            });
        }
    }

    let mut members: Vec<OrgDeleteMember> = Vec::new();
    if memberships_table {
        let mut member_sql = String::from("SELECT m.user_id, m.enabled AS membership_enabled");
        if membership_role {
            member_sql.push_str(", m.user_role");
        }
        if users_table {
            if user_login_name {
                member_sql.push_str(", u.login_name");
            }
            if user_display_name {
                member_sql.push_str(", u.display_name");
            }
        }
        member_sql.push_str(" FROM organization_memberships m");
        if users_table {
            member_sql.push_str(" LEFT JOIN users u ON u.id = m.user_id");
        }
        member_sql.push_str(" WHERE m.organization_id = ?1 ORDER BY m.user_id");
        let rows = sqlx::query(sqlx::AssertSqlSafe(member_sql))
            .bind(id)
            .fetch_all(&mut *conn)
            .await?;
        for row in rows {
            let mut extra = serde_json::Map::new();
            if user_login_name {
                extra.insert(
                    "login_name".into(),
                    serde_json::json!(text_column(&row, "login_name")),
                );
            }
            if user_display_name {
                extra.insert(
                    "display_name".into(),
                    serde_json::json!(text_column(&row, "display_name")),
                );
            }
            if membership_role {
                extra.insert(
                    "user_role".into(),
                    serde_json::json!(text_column(&row, "user_role")),
                );
            }
            members.push(OrgDeleteMember {
                user_id: row.get("user_id"),
                extra,
                enabled: row.get::<i64, _>("membership_enabled") != 0,
            });
        }
    }

    let mut errors = Vec::new();
    if org.enabled {
        errors.push(format!("启用中的组织不可删除，请先停用：{id}"));
    }
    if !teams.is_empty() {
        let labels = teams
            .iter()
            .map(|team| format!("{}（{}）", team.label, team.id))
            .collect::<Vec<_>>()
            .join("、");
        errors.push(format!(
            "组织仍有团队引用 {} 个：{labels}（项目请先按既有规则清理，不单列阻断类别）",
            teams.len()
        ));
    }
    if !keys.is_empty() {
        let labels = keys
            .iter()
            .map(|key| format!("{}（{}）", key.label, key.id))
            .collect::<Vec<_>>()
            .join("、");
        errors.push(format!("组织仍有密钥引用 {} 个：{labels}", keys.len()));
    }

    let member_impact = MemberImpact {
        count: members.len(),
        members,
    };
    let info = OrgDeleteInfo {
        id: id.to_string(),
        enabled: org.enabled,
        blocking: OrgDeleteBlocking { teams, keys },
        member_impact,
    };
    let info_value = serde_json::to_value(&info).ok();
    let member_impact_value = serde_json::to_value(&info.member_impact).ok();
    Ok(OrgDeleteCheck {
        row: Some(org),
        snapshot: Some(serde_json::Value::Object(snapshot)),
        info: info_value,
        member_impact: member_impact_value,
        errors,
    })
}

/// 事务内复查并删除组织：先检查存在、启用状态与引用，全部通过后取删除前快照与成员影响面，
/// 再一并删除成员关系行与组织行；被拒时返回带 `REJECTED_PREFIX` 的完整原因（零改库）。
pub(super) async fn apply_org_delete_row(
    conn: &mut sqlx::SqliteConnection,
    id: &str,
    display: DisplayColumns,
    audit: Option<&mut Option<OrgDeleteAudit>>,
) -> Result<(), sqlx::Error> {
    let check = org_delete_check(&mut *conn, id, display).await?;
    if !check.errors.is_empty() {
        return Err(sqlx::Error::Protocol(format!(
            "{REJECTED_PREFIX}{}",
            check.errors.join("；")
        )));
    }
    if conn_columns(&mut *conn, "organization_memberships")
        .await
        .iter()
        .any(|column| column == "organization_id")
    {
        sqlx::query("DELETE FROM organization_memberships WHERE organization_id = ?1")
            .bind(id)
            .execute(&mut *conn)
            .await?;
    }
    sqlx::query(ORG_DELETE_SQL)
        .bind(id)
        .execute(&mut *conn)
        .await?;
    if let Some(slot) = audit {
        *slot = Some(OrgDeleteAudit {
            id: id.to_string(),
            snapshot: check.snapshot.unwrap_or(serde_json::Value::Null),
            member_impact: check
                .member_impact
                .unwrap_or_else(|| serde_json::json!({"count": 0, "members": []})),
        });
    }
    Ok(())
}
