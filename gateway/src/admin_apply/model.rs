//! admin_apply · 数据模型与常量：变更文档 / 操作枚举 / 行与报告结构、写入 SQL 常量与操作分类；不做 I/O。

use super::*;

pub(super) const ALLOWED_FORMATS: [&str; 3] =
    ["anthropic_messages", "openai_chat", "openai_responses"];

/// 写入语句单列成常量：测试据此核对「写了哪些列」，防止写的列超出 `registry::REQUIRED_TABLES` 的声明。
pub(super) const PROVIDER_UPSERT_SQL: &str =
    "INSERT INTO providers (id, name, credential_ref, enabled) VALUES (?1,?2,?3,?4)
                 ON CONFLICT(id) DO UPDATE SET name=excluded.name,
                   credential_ref=excluded.credential_ref, enabled=excluded.enabled";

pub(super) const ENDPOINT_UPSERT_SQL: &str = "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model,
                   base_url, model_kind, priority, enabled, model_version, context_window, max_output_tokens)
                 VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12)
                 ON CONFLICT(id) DO UPDATE SET provider_id=excluded.provider_id,
                   model_name=excluded.model_name, native_format=excluded.native_format,
                   upstream_model=excluded.upstream_model, base_url=excluded.base_url,
                   model_kind=excluded.model_kind, priority=excluded.priority,
                   enabled=excluded.enabled, model_version=excluded.model_version,
                   context_window=excluded.context_window, max_output_tokens=excluded.max_output_tokens";

/// 展示用列（M2.1 / M2.2）：接入方的图标与品牌色，接入点的输入模态与思考档位。
///
/// 建表脚本 registry-schema.sql 里有它们，但数据面不读，REQUIRED_TABLES 也不要求——老库可以缺。
/// 所以它们不进上面的整行 upsert，单独成句：库的展示列齐全才跟着写；缺列的库照常改其它字段，
/// 想改展示字段时会被校验拦下，并指名缺哪几列。
pub(super) const PROVIDER_DISPLAY_COLUMNS: [&str; 2] = ["logo", "logo_color"];
pub(super) const ENDPOINT_DISPLAY_COLUMNS: [&str; 3] =
    ["input_modalities", "effort_levels", "effort_default"];
/// 接入方目录列（M2.1）：类型、官网、取 key 链接、排序。
/// 口径同展示列——数据面不读，`REQUIRED_TABLES` 不要求，老库可以缺；缺列时想写这几项会被校验拦下并指名。
pub(super) const PROVIDER_CATALOG_COLUMNS: [&str; 4] =
    ["type", "website", "api_key_url", "sort_order"];
/// 凭证列（M2.1）：密文、指纹、掩码、模式。缺列时不能存密钥——由校验指名。
pub(super) const PROVIDER_SECRET_COLUMNS: [&str; 4] = [
    "credential_mode",
    "credential_ciphertext",
    "credential_fingerprint",
    "credential_hint",
];
pub(super) const PROVIDER_SECRET_UPDATE_SQL: &str = concat!(
    "UPDATE providers SET credential_mode = 'stored', credential_ciphertext = ?2,",
    " credential_fingerprint = ?3, credential_hint = ?4 WHERE id = ?1"
);
pub(super) const PROVIDER_CATALOG_UPDATE_SQL: &str =
    "UPDATE providers SET type = ?2, website = ?3, api_key_url = ?4, sort_order = ?5 WHERE id = ?1";
pub(super) const PROVIDER_DISPLAY_UPDATE_SQL: &str =
    "UPDATE providers SET logo = ?2, logo_color = ?3 WHERE id = ?1";
pub(super) const ENDPOINT_DISPLAY_UPDATE_SQL: &str = "UPDATE endpoints SET input_modalities = ?2, effort_levels = ?3, effort_default = ?4 WHERE id = ?1";
/// #349：MCP 桥接开关列，可空缺省列（迁移版本 12 补列）。缺列时想写会被校验拦下并指名。
pub(super) const ENDPOINT_BRIDGE_COLUMN: &str = "mcp_bridge_enabled";
pub(super) const ENDPOINT_BRIDGE_UPDATE_SQL: &str =
    "UPDATE endpoints SET mcp_bridge_enabled = ?2 WHERE id = ?1";
/// 读改前值的语句：核心列一份，核心列加展示列一份，按库的实际情况二选一。
pub(super) const PROVIDER_SELECT_SQL: &str =
    "SELECT id, name, credential_ref, enabled FROM providers WHERE id = ?1";
pub(super) const PROVIDER_SELECT_DISPLAY_SQL: &str =
    "SELECT id, name, credential_ref, enabled, logo, logo_color FROM providers WHERE id = ?1";
pub(super) const PROVIDER_SELECT_CATALOG_SQL: &str = concat!(
    "SELECT id, name, credential_ref, enabled, logo, logo_color, type, website, api_key_url, sort_order",
    " FROM providers WHERE id = ?1"
);

/// 身份库的展示用列（M1.1）：组织的展示名与成本中心（M1.5）。口径同上——数据面不读，老库可以缺。
pub(super) const ORG_DISPLAY_COLUMNS: [&str; 1] = ["name"];
pub(super) const ORG_COST_CENTER_COLUMN: &str = "cost_center";
/// 组织联系人（M1.6）：对接人姓名与邮箱，用于配额告警与结算单发送。老库可以缺。
pub(super) const ORG_CONTACT_COLUMNS: [&str; 2] = ["contact_name", "contact_email"];
pub(super) const ORG_CONTACT_UPDATE_SQL: &str =
    "UPDATE organizations SET contact_name = ?2, contact_email = ?3 WHERE id = ?1";
/// 整行写入只补启用标志：撞上已有编号、而类型或租户和要写的不一样时，一行都不会动——
/// 校验阶段拦得住单进程，拦不住并发的两个进程，这里是事务里的最后一道关。
pub(super) const ORG_UPSERT_SQL: &str =
    "INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES (?1,?2,?3,?4)
                 ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled
                 WHERE organizations.kind = excluded.kind AND organizations.tenant_id = excluded.tenant_id";
pub(super) const ORG_DISPLAY_UPDATE_SQL: &str = "UPDATE organizations SET name = ?2 WHERE id = ?1";
pub(super) const ORG_COST_CENTER_UPDATE_SQL: &str =
    "UPDATE organizations SET cost_center = ?2 WHERE id = ?1";
pub(super) const ORG_DISABLE_SQL: &str = "UPDATE organizations SET enabled = 0 WHERE id = ?1";
pub(super) const ORG_DELETE_SQL: &str = "DELETE FROM organizations WHERE id = ?1";
pub(super) const ORG_MODELS_COLUMN: &str = "models";
pub(super) const ORG_MODELS_UPDATE_SQL: &str = "UPDATE organizations SET models = ?2 WHERE id = ?1";
/// 组织类型只有这两种。建好后不可修改——改它等于换主体性质。
pub(super) const ORG_KINDS: [&str; 2] = ["internal", "external"];
/// 展示名最长多少个字。
pub(super) const MAX_NAME_CHARS: usize = 64;

/// 内部用户（keys v7 `users`）：表列（用于探测）、种类与状态枚举、写入语句。
pub(super) const USER_COLUMNS: [&str; 7] = [
    "id",
    "tenant_id",
    "kind",
    "login_name",
    "display_name",
    "enabled",
    "status",
];
pub(super) const USER_KINDS: [&str; 2] = ["internal", "external"];
pub(super) const USER_STATUSES: [&str; 3] = ["invited", "active", "disabled"];
pub(super) const USER_UPSERT_SQL: &str = "INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status) VALUES (?1,?2,?3,?4,?5,?5,?6,?7) ON CONFLICT(id) DO UPDATE SET login_name=excluded.login_name, display_name=excluded.display_name, name=excluded.name, enabled=excluded.enabled, status=excluded.status WHERE users.kind = excluded.kind AND users.tenant_id = excluded.tenant_id";
pub(super) const USER_SELECT_SQL: &str =
    "SELECT id, tenant_id, kind, login_name, display_name, enabled, status FROM users WHERE id = ?1";
pub(super) const USER_DISABLE_SQL: &str =
    "UPDATE users SET enabled = 0, status = 'disabled' WHERE id = ?1";
pub(super) const USER_ENABLE_SQL: &str =
    "UPDATE users SET enabled = 1, status = 'active' WHERE id = ?1";
pub(super) const USER_DELETE_SQL: &str = "DELETE FROM users WHERE id = ?1";

/// 组织成员关系（keys v7 `organization_memberships`）。
pub(super) const ORG_MEMBERSHIP_COLUMNS: [&str; 4] =
    ["user_id", "organization_id", "user_role", "enabled"];
pub(super) const ORG_MEMBER_ROLES: [&str; 2] = ["org_admin", "org_member"];
pub(super) const ORG_MEMBER_UPSERT_SQL: &str = "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (?1,?2,?3,?4) ON CONFLICT(user_id, organization_id) DO UPDATE SET user_role=excluded.user_role, enabled=excluded.enabled";
pub(super) const ORG_MEMBER_REMOVE_SQL: &str =
    "DELETE FROM organization_memberships WHERE user_id = ?1 AND organization_id = ?2";

/// 团队（keys v7 `teams`）。`organization_id` 可空（独立团队）。
pub(super) const TEAM_COLUMNS: [&str; 7] = [
    "id",
    "tenant_id",
    "organization_id",
    "name",
    "team_alias",
    "description",
    "enabled",
];
pub(super) const TEAM_UPSERT_SQL: &str = "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) VALUES (?1,?2,?3,?4,?5,?6,?7) ON CONFLICT(id) DO UPDATE SET organization_id=excluded.organization_id, name=excluded.name, team_alias=excluded.team_alias, description=excluded.description, enabled=excluded.enabled WHERE teams.tenant_id = excluded.tenant_id";
pub(super) const TEAM_MODELS_COLUMN: &str = "models";
pub(super) const TEAM_SELECT_SQL: &str = "SELECT * FROM teams WHERE id = ?1";
pub(super) const TEAM_UPSERT_SQL_MODELS: &str = "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models) VALUES (?1,?2,?3,?4,?5,?6,?7,?8) ON CONFLICT(id) DO UPDATE SET organization_id=excluded.organization_id, name=excluded.name, team_alias=excluded.team_alias, description=excluded.description, enabled=excluded.enabled, models=CASE WHEN excluded.models IS NOT NULL THEN excluded.models ELSE teams.models END WHERE teams.tenant_id = excluded.tenant_id";
pub(super) const TEAM_DISABLE_SQL: &str = "UPDATE teams SET enabled = 0 WHERE id = ?1";
pub(super) const TEAM_ENABLE_SQL: &str = "UPDATE teams SET enabled = 1 WHERE id = ?1";
pub(super) const TEAM_DELETE_SQL: &str = "DELETE FROM teams WHERE id = ?1";

/// 团队成员关系（keys v7 `team_memberships`）。
pub(super) const TEAM_MEMBERSHIP_COLUMNS: [&str; 4] = ["team_id", "user_id", "role", "enabled"];
pub(super) const TEAM_MEMBER_ROLES: [&str; 2] = ["admin", "user"];
pub(super) const TEAM_MEMBER_UPSERT_SQL: &str = "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES (?1,?2,?3,?4) ON CONFLICT(team_id, user_id) DO UPDATE SET role=excluded.role, enabled=excluded.enabled";
pub(super) const TEAM_MEMBER_REMOVE_SQL: &str =
    "DELETE FROM team_memberships WHERE team_id = ?1 AND user_id = ?2";

/// Agent（keys v7 `agents`）：密钥新归属校验用（老库可能缺 name 列，签发不依赖它）。
pub(super) const AGENT_COLUMNS: [&str; 4] = ["id", "tenant_id", "enabled", "kill_switch"];
pub(super) const AGENT_SELECT_SQL: &str =
    "SELECT tenant_id, enabled, kill_switch FROM agents WHERE id = ?1";
/// Agent 管理（M16.16）：完整表形状（含展示名 name）。
pub(super) const AGENT_MANAGE_COLUMNS: [&str; 5] =
    ["id", "tenant_id", "name", "enabled", "kill_switch"];
pub(super) const AGENT_RECORD_SELECT_SQL: &str =
    "SELECT id, tenant_id, name, enabled, kill_switch FROM agents WHERE id = ?1";
pub(super) const AGENT_UPSERT_SQL: &str = "INSERT INTO agents (id, tenant_id, name, enabled, kill_switch) VALUES (?1,?2,?3,?4,?5) ON CONFLICT(id) DO UPDATE SET name=excluded.name, enabled=excluded.enabled, kill_switch=excluded.kill_switch WHERE agents.tenant_id = excluded.tenant_id";
pub(super) const AGENT_DISABLE_SQL: &str = "UPDATE agents SET enabled = 0 WHERE id = ?1";
pub(super) const AGENT_ENABLE_SQL: &str = "UPDATE agents SET enabled = 1 WHERE id = ?1";

/// 项目（keys v7 `projects`）：新建必填 `team_id`。
pub(super) const PROJECT_COLUMNS: [&str; 7] = [
    "id",
    "tenant_id",
    "team_id",
    "project_alias",
    "name",
    "description",
    "enabled",
];
pub(super) const PROJECT_UPSERT_SQL: &str = "INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) VALUES (?1,?2,?3,?4,?5,?6,?7) ON CONFLICT(id) DO UPDATE SET team_id=excluded.team_id, project_alias=excluded.project_alias, name=excluded.name, description=excluded.description, enabled=excluded.enabled WHERE projects.tenant_id = excluded.tenant_id";
pub(super) const PROJECT_MODELS_COLUMN: &str = "models";
pub(super) const PROJECT_SELECT_SQL: &str = "SELECT * FROM projects WHERE id = ?1";
pub(super) const PROJECT_UPSERT_SQL_MODELS: &str = "INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models) VALUES (?1,?2,?3,?4,?5,?6,?7,?8) ON CONFLICT(id) DO UPDATE SET team_id=excluded.team_id, project_alias=excluded.project_alias, name=excluded.name, description=excluded.description, enabled=excluded.enabled, models=CASE WHEN excluded.models IS NOT NULL THEN excluded.models ELSE projects.models END WHERE projects.tenant_id = excluded.tenant_id";
pub(super) const PROJECT_DISABLE_SQL: &str = "UPDATE projects SET enabled = 0 WHERE id = ?1";
pub(super) const PROJECT_DELETE_SQL: &str = "DELETE FROM projects WHERE id = ?1";

/// 归属字典（M1.4）：应用 / 工具两类共表，kind + id 为主键。放身份库，供密钥默认归属引用。
pub(super) const DICTIONARY_KINDS: [&str; 2] = ["application", "tool"];
pub(super) const DICTIONARY_COLUMNS: [&str; 5] = ["kind", "id", "tenant_id", "name", "enabled"];
pub(super) const DICTIONARY_SELECT_SQL: &str =
    "SELECT kind, id, tenant_id, name, enabled FROM dictionary_entries WHERE kind = ?1 AND id = ?2";
/// 撞上已有 (kind, id) 按修改处理，只能改 name / enabled；租户建好后不可改（WHERE 让它一行都动不了）。
pub(super) const DICTIONARY_UPSERT_SQL: &str =
    "INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled) VALUES (?1,?2,?3,?4,?5)
                 ON CONFLICT(kind, id) DO UPDATE SET name=excluded.name, enabled=excluded.enabled
                 WHERE dictionary_entries.tenant_id = excluded.tenant_id";
pub(super) const DICTIONARY_DISABLE_SQL: &str =
    "UPDATE dictionary_entries SET enabled = 0 WHERE kind = ?1 AND id = ?2";

/// 密钥表上签发用得到的可选列（M4.1）：建库脚本建全，老库可以缺。四列都不进
/// `identity::store_sqlite::REQUIRED_TABLES`——迁移由 `admin migrate` 补列，老库缺列不算不兼容，按「有列才写」处理。
/// 到期列是四列里唯一数据面要读的；填了到期时间而库里没有这一列，签发被拒并指名这一列。
pub(super) const KEY_EXPIRES_AT_COLUMN: &str = "expires_at";
/// 脱敏前缀：明文的开头一小段，只在列表上认钥匙用。
pub(super) const KEY_PREFIX_COLUMN: &str = "key_prefix";
/// 签发时刻。
pub(super) const KEY_CREATED_AT_COLUMN: &str = "created_at";
/// 备注。
pub(super) const KEY_NOTE_COLUMN: &str = "note";
/// 默认项目落在既有的三个默认归属列之一上。
pub(super) const KEY_PROJECT_COLUMN: &str = "default_project_id";
/// 默认应用（M4.6）：与默认项目并列的默认归属列。
pub(super) const KEY_APPLICATION_COLUMN: &str = "default_application_id";
/// 默认工具（M4.6）：与默认项目并列的默认归属列。
pub(super) const KEY_TOOL_COLUMN: &str = "default_tool_id";
/// 密钥可用模型（M4.7）：JSON 数组文本（模型组名单）；NULL / 空 = 不限。
pub(super) const KEY_ALLOWED_MODELS_COLUMN: &str = "allowed_models";
/// 密钥封禁列（keys v10）：block/unblock 改写它；老库缺列时被拒并提示迁移。
pub(super) const KEY_BLOCKED_COLUMN: &str = "blocked";
/// 密钥别名列（keys v13）：给人看的短标签；老库缺列时被拒并提示迁移。
pub(super) const KEY_ALIAS_COLUMN: &str = "key_alias";
pub(super) const KEY_SET_ALIAS_SQL: &str = "UPDATE virtual_keys SET key_alias = ?1 WHERE id = ?2";
pub(super) const KEY_BLOCK_SQL: &str = "UPDATE virtual_keys SET blocked = 1 WHERE id = ?1";
pub(super) const KEY_UNBLOCK_SQL: &str = "UPDATE virtual_keys SET blocked = 0 WHERE id = ?1";
pub(super) const KEY_DELETE_SQL: &str = "DELETE FROM virtual_keys WHERE id = ?1";
/// 级联停用：用户停用 / 移出团队成员时禁用其名下密钥（服务账号密钥保留）。
pub(super) const KEY_DISABLE_USER_SQL: &str =
    "UPDATE virtual_keys SET enabled = 0 WHERE user_id = ?1 AND is_service_account = 0";
pub(super) const KEY_DISABLE_TEAM_MEMBER_SQL: &str =
    "UPDATE virtual_keys SET enabled = 0 WHERE user_id = ?1 AND team_id = ?2 AND is_service_account = 0";
/// keys v7 新归属列（可选，六列全齐才启用新模型签发校验）。
pub(super) const KEY_USER_COLUMN: &str = "user_id";
pub(super) const KEY_ORGANIZATION_COLUMN: &str = "organization_id";
pub(super) const KEY_TEAM_COLUMN: &str = "team_id";
pub(super) const KEY_OWNER_PROJECT_COLUMN: &str = "project_id";
pub(super) const KEY_AGENT_COLUMN: &str = "agent_id";
pub(super) const KEY_SERVICE_ACCOUNT_COLUMN: &str = "is_service_account";
pub(super) const KEY_METADATA_COLUMN: &str = "metadata";
pub(super) const KEY_SET_ALLOWED_MODELS_SQL: &str =
    "UPDATE virtual_keys SET allowed_models = ?1 WHERE id = ?2";
/// 备注最长多少个字。
pub(super) const MAX_NOTE_CHARS: usize = 256;
/// 明文的形状：`agw-<租户编号>-<64 位十六进制>`。32 字节随机来自两段 v4 UUID（各 122 位随机，合计 244 位）。
pub(super) const KEY_RANDOM_HEX_CHARS: usize = 64;
/// 脱敏前缀取 `agw-<租户编号>-` 加随机部分的前 8 位。
pub(super) const KEY_PREFIX_RANDOM_CHARS: usize = 8;
/// 吊销只动启用标志：立即生效、不可逆，没有「恢复」这个动作。
pub(super) const KEY_DISABLE_SQL: &str = "UPDATE virtual_keys SET enabled = 0 WHERE id = ?1";
/// 改到期时间只动这一列：轮换时把旧 key 设到宽限截止（M4.4）。立即生效，不需要重载。
pub(super) const KEY_SET_EXPIRY_SQL: &str = "UPDATE virtual_keys SET expires_at = ?1 WHERE id = ?2";
/// 改写密钥备注（M16.14）：只动 note 列，不改归属与启用状态。
pub(super) const KEY_SET_NOTE_SQL: &str = "UPDATE virtual_keys SET note = ?1 WHERE id = ?2";

/// 模型组属性（M3.2）：登记库 model_groups；对外发布矩阵（M3.3）落在 model_group_visibility。
pub(super) const MODEL_GROUP_UPSERT_SQL: &str =
    "INSERT INTO model_groups (id, display_name, description, published, default_context_window, default_max_output_tokens, sort_strategy, sort_order)\n     VALUES (?1,?2,?3,?4,?5,?6,?7,?8)\n     ON CONFLICT(id) DO UPDATE SET display_name=excluded.display_name, description=excluded.description,\n       published=excluded.published, default_context_window=excluded.default_context_window,\n       default_max_output_tokens=excluded.default_max_output_tokens, sort_strategy=excluded.sort_strategy,\n       sort_order=excluded.sort_order";
pub(super) const MODEL_GROUP_SELECT_SQL: &str =
    "SELECT id, display_name, description, published, default_context_window, default_max_output_tokens, sort_strategy, sort_order FROM model_groups WHERE id = ?1";
pub(super) const MODEL_GROUP_SORT_STRATEGIES: [&str; 2] = ["priority", "alphabetical"];
pub(super) const MODEL_GROUP_VISIBILITY_MODES: [&str; 2] = ["all", "selected"];

/// 配额与限流策略（M4.5 / M6）：登记库 quota_policies。
pub(super) const QUOTA_UPSERT_SQL: &str =
    "INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, rpm, tpm, concurrency, limit_mode, overage_action, reason, updated_by, updated_at)\n     VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13,?14)\n     ON CONFLICT(scope_kind, scope_id) DO UPDATE SET period=excluded.period, max_amount_micros=excluded.max_amount_micros,\n       max_tokens=excluded.max_tokens, max_requests=excluded.max_requests, rpm=excluded.rpm, tpm=excluded.tpm,\n       concurrency=excluded.concurrency, limit_mode=excluded.limit_mode, overage_action=excluded.overage_action,\n       reason=excluded.reason, updated_by=excluded.updated_by, updated_at=excluded.updated_at";
pub(super) const QUOTA_SELECT_SQL: &str =
    "SELECT scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, rpm, tpm, concurrency, limit_mode, overage_action, reason, updated_by, updated_at FROM quota_policies WHERE scope_kind = ?1 AND scope_id = ?2";
pub(super) const QUOTA_REMOVE_SQL: &str =
    "DELETE FROM quota_policies WHERE scope_kind = ?1 AND scope_id = ?2";
pub(super) const QUOTA_SCOPE_KINDS: [&str; 7] = [
    "org",
    "team",
    "team_member",
    "project",
    "user",
    "key",
    "agent",
];
pub(super) const QUOTA_PERIODS: [&str; 3] = ["day", "month", "total"];
pub(super) const QUOTA_LIMIT_MODES: [&str; 2] = ["soft", "hard"];
pub(super) const QUOTA_OVERAGE_ACTIONS: [&str; 3] = ["reject", "alert", "downgrade"];

pub(super) const EXIT_OK: i32 = 0;
pub(super) const EXIT_INVALID: i32 = 2;
pub(super) const EXIT_CONFLICT: i32 = 3;

#[derive(Debug, Deserialize)]
pub(super) struct ChangeDoc {
    pub(super) change_id: String,
    #[serde(default)]
    pub(super) actor: String,
    #[serde(default)]
    pub(super) reason: String,
    #[serde(default)]
    pub(super) source_ip: String,
    pub(super) ops: Vec<Op>,
    /// 审计分类（M9.1）：config / key / quota / price / permission / reload。
    /// 不给就从操作里推：密钥操作记 key，组织与主体记 permission，接入点与接入方记 config；
    /// 只记审计、没有操作时必须给。
    #[serde(default)]
    pub(super) kind: Option<String>,
    /// 数据范围：这次变更影响哪些组织（由管理面按用量估出后传入）。
    /// None = 未知（没接用量库，估不出来）；Some(空) = 估过了，近 N 天没有人调过。两者不能混。
    #[serde(default)]
    pub(super) affected_orgs: Option<Vec<String>>,
    /// 结果摘要：重载的审计行记「加载了几个接入点」或失败原因。
    #[serde(default)]
    pub(super) detail: Option<String>,
    /// 只记审计的行用它说明结果：ok / failed；没给按 ok。
    #[serde(default)]
    pub(super) outcome: Option<String>,
}

/// #352 复审：凭证明文输入包一层，`Debug` 永远脱敏；反序列化保持透明字符串。
#[derive(Clone, Deserialize)]
#[serde(transparent)]
pub(super) struct SecretInput(String);

impl std::fmt::Debug for SecretInput {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("SecretInput(<redacted>)")
    }
}

impl std::ops::Deref for SecretInput {
    type Target = str;

    fn deref(&self) -> &str {
        &self.0
    }
}

impl From<String> for SecretInput {
    fn from(value: String) -> Self {
        Self(value)
    }
}

impl From<&str> for SecretInput {
    fn from(value: &str) -> Self {
        Self(value.to_string())
    }
}

#[derive(Debug, Deserialize, Serialize, Clone)]
#[serde(tag = "op")]
pub(super) enum Op {
    #[serde(rename = "provider.upsert")]
    ProviderUpsert {
        id: String,
        name: String,
        credential_ref: String,
        #[serde(default = "default_true")]
        enabled: bool,
        /// 展示用（M2.1）：图标键与品牌色。不给就是清空——upsert 是整行替换，表单每次带全量字段。
        #[serde(default, skip_serializing_if = "Option::is_none")]
        logo: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        logo_color: Option<String>,
        /// 接入方目录（M2.1）：模板键（`deepseek` / `dashscope` …）。只用于界面与默认值，不参与选路。
        #[serde(rename = "type", default, skip_serializing_if = "Option::is_none")]
        provider_type: Option<String>,
        /// 官网与「去取 key」的页面。缺密钥时界面直接给链接。
        #[serde(default, skip_serializing_if = "Option::is_none")]
        website: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        api_key_url: Option<String>,
        /// 列表排序；空则按名字排。
        #[serde(default, skip_serializing_if = "Option::is_none")]
        sort_order: Option<i64>,
    },
    /// 写入或更换上游密钥（M2.1）：明文只在这一条 op 里出现，落库前加密；
    /// `skip_serializing` 让它不进审计的 ops_json 与任何报告。
    #[serde(rename = "provider.set_secret")]
    ProviderSetSecret {
        id: String,
        #[serde(skip_serializing)]
        secret: String,
    },
    #[serde(rename = "provider.disable")]
    ProviderDisable { id: String },
    #[serde(rename = "endpoint.upsert")]
    EndpointUpsert {
        id: String,
        provider_id: String,
        model_name: String,
        native_format: String,
        upstream_model: String,
        base_url: String,
        #[serde(default = "default_kind")]
        model_kind: String,
        priority: i64,
        #[serde(default = "default_true")]
        enabled: bool,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        model_version: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        context_window: Option<i64>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        max_output_tokens: Option<i64>,
        /// 模型元数据（M2.2）：只登记，不参与选路。不给就是清空，口径同上。
        #[serde(default, skip_serializing_if = "Option::is_none")]
        input_modalities: Option<Vec<String>>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        effort_levels: Option<Vec<String>>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        effort_default: Option<String>,
        /// #349：MCP 桥接开关。不传即保持原值（新建默认关闭）；只有 openai_chat 可开。
        #[serde(default, skip_serializing_if = "Option::is_none")]
        mcp_bridge_enabled: Option<bool>,
    },
    #[serde(rename = "endpoint.disable")]
    EndpointDisable { id: String },
    /// 新建或修改组织（M1.1）。撞上已有编号按修改处理：能改的只有展示名与启用状态，
    /// 类型与租户必须和库里一致。展示名不给就是清空，口径与其它展示字段相同。
    #[serde(rename = "org.upsert")]
    OrgUpsert {
        id: String,
        tenant_id: String,
        kind: String,
        #[serde(default = "default_true")]
        enabled: bool,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        name: Option<String>,
        /// 成本中心编码（M1.5）：不传就是清空，口径同展示名；老库缺列时想写会被拦下并指名。
        #[serde(default, skip_serializing_if = "Option::is_none")]
        cost_center: Option<String>,
        /// 组织联系人（M1.6）：对接人姓名；老库缺列时想写会被拦下并指名。
        #[serde(default, skip_serializing_if = "Option::is_none")]
        contact_name: Option<String>,
        /// 组织联系人邮箱（M1.6）。
        #[serde(default, skip_serializing_if = "Option::is_none")]
        contact_email: Option<String>,
        /// 组织可用模型上限（organizations.models）；不传保留原值，空数组清空（不限）。
        #[serde(default, skip_serializing_if = "Option::is_none")]
        models: Option<Vec<String>>,
    },
    #[serde(rename = "org.disable")]
    OrgDisable { id: String },
    /// 物理删除组织（仅当没有团队成员、成员关系与密钥引用时允许）；审计保留改前快照。
    #[serde(rename = "org.delete")]
    OrgDelete { id: String },
    /// 新建或修改内部用户（keys v7 users）。撞上已有编号按修改处理：可改登录名、展示名、启用与状态；
    /// 类型与租户建好后不可修改。
    #[serde(rename = "user.upsert")]
    UserUpsert {
        id: String,
        tenant_id: String,
        #[serde(default = "default_user_kind")]
        kind: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        login_name: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        display_name: Option<String>,
        #[serde(default = "default_true")]
        enabled: bool,
        #[serde(default = "default_user_status")]
        status: String,
    },
    #[serde(rename = "user.disable")]
    UserDisable { id: String },
    #[serde(rename = "user.enable")]
    UserEnable { id: String },
    /// 物理删除用户（仅当没有成员关系与密钥引用时允许）；审计保留改前快照。
    #[serde(rename = "user.delete")]
    UserDelete { id: String },
    /// 手工把同一个人在两个不同 id 下的用户记录合并（source 并入 target，随后删除 source）：
    /// 密钥归属、组织成员、团队成员全部改挂 target；成员关系冲突时管理员角色优先、启用优先。
    #[serde(rename = "user.merge")]
    UserMerge {
        source_user_id: String,
        target_user_id: String,
    },
    /// 新建或修改组织成员关系：组织内角色 org_admin / org_member。
    #[serde(rename = "org.member.upsert")]
    OrgMemberUpsert {
        user_id: String,
        organization_id: String,
        #[serde(default = "default_org_member_role")]
        user_role: String,
        #[serde(default = "default_true")]
        enabled: bool,
    },
    #[serde(rename = "org.member.remove")]
    OrgMemberRemove {
        user_id: String,
        organization_id: String,
    },
    /// 新建或修改团队（keys v7 teams）。`organization_id` 可空（独立团队）；挂组织时校验存在/同租户。
    #[serde(rename = "team.upsert")]
    TeamUpsert {
        id: String,
        tenant_id: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        organization_id: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        name: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        team_alias: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        description: Option<String>,
        /// 团队可用模型名单（teams.models）；不传保留原值，空数组清空（不限）。
        #[serde(default, skip_serializing_if = "Option::is_none")]
        models: Option<Vec<String>>,
        #[serde(default = "default_true")]
        enabled: bool,
    },
    #[serde(rename = "team.disable")]
    TeamDisable { id: String },
    #[serde(rename = "team.enable")]
    TeamEnable { id: String },
    /// 物理删除团队（仅当没有项目与密钥引用时允许，团队成员关系一并清掉）；审计保留改前快照。
    #[serde(rename = "team.delete")]
    TeamDelete { id: String },
    /// 团队成员关系：admin = team_admin / user = team_member。
    #[serde(rename = "team.member.upsert")]
    TeamMemberUpsert {
        team_id: String,
        user_id: String,
        #[serde(default = "default_team_role")]
        role: String,
        #[serde(default = "default_true")]
        enabled: bool,
    },
    #[serde(rename = "team.member.remove")]
    TeamMemberRemove { team_id: String, user_id: String },
    /// 新建或修改项目：新建必填 `team_id`（团队不存在/停用拒绝）。
    #[serde(rename = "project.upsert")]
    ProjectUpsert {
        id: String,
        tenant_id: String,
        team_id: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        project_alias: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        name: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        description: Option<String>,
        /// 项目可用模型名单（projects.models）；不传保留原值，空数组清空（不限）。
        #[serde(default, skip_serializing_if = "Option::is_none")]
        models: Option<Vec<String>>,
        #[serde(default = "default_true")]
        enabled: bool,
    },
    #[serde(rename = "project.disable")]
    ProjectDisable { id: String },
    /// 物理删除项目（仅当没有密钥引用时允许）；审计保留改前快照。
    #[serde(rename = "project.delete")]
    ProjectDelete { id: String },
    /// 新建或修改 Agent（keys v7 agents，M16.16）。撞上已有编号按修改处理：可改名称、启用与隔离开关；
    /// 租户建好后不可修改。agent.kill_switch 为 true 时即使密钥本身有效也拒绝认证。
    #[serde(rename = "agent.upsert")]
    AgentUpsert {
        id: String,
        tenant_id: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        name: Option<String>,
        #[serde(default = "default_true")]
        enabled: bool,
        #[serde(default)]
        kill_switch: bool,
    },
    #[serde(rename = "agent.disable")]
    AgentDisable { id: String },
    #[serde(rename = "agent.enable")]
    AgentEnable { id: String },
    /// 新建或修改归属字典条目（M1.4）：kind ∈ application / tool（项目已迁到 projects 表，不再走字典）。
    /// 撞上已有条目按修改处理，只改展示名与启用状态；租户建好后不可改。
    #[serde(rename = "dictionary.upsert")]
    DictionaryUpsert {
        kind: String,
        id: String,
        tenant_id: String,
        #[serde(default = "default_true")]
        enabled: bool,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        name: Option<String>,
    },
    /// 停用一个归属字典条目（M1.4）：只把 enabled 置 0，不删行；重复执行幂等。
    #[serde(rename = "dictionary.disable")]
    DictionaryDisable { kind: String, id: String },
    /// 签发一把密钥（M4.1）。租户取自主体，所以不收 `tenant_id`；编号不给就由变更号推出来。
    /// 撞上已有编号按被拒绝处理——密钥不支持「按修改处理」，改一把密钥等于换一把。
    #[serde(rename = "key.create")]
    KeyCreate {
        #[serde(default, skip_serializing_if = "Option::is_none")]
        id: Option<String>,
        /// keys v7 新归属：用户 / 团队 / 组织 / Agent；`service_account` 表示服务账号（必须无用户、有团队）。
        #[serde(default, skip_serializing_if = "Option::is_none")]
        user_id: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        team_id: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        organization_id: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        agent_id: Option<String>,
        #[serde(default, alias = "is_service_account")]
        service_account: bool,
        /// 默认项目（新模型）：必须与密钥同团队且属于 projects 表；不再查归属字典。
        #[serde(default, skip_serializing_if = "Option::is_none")]
        project_id: Option<String>,
        /// 默认应用（M4.6）：归属字典条目，必须存在、同租户且启用。
        #[serde(default, skip_serializing_if = "Option::is_none")]
        application_id: Option<String>,
        /// 默认工具（M4.6）：归属字典条目，必须存在、同租户且启用。
        #[serde(default, skip_serializing_if = "Option::is_none")]
        tool_id: Option<String>,
        /// 到期时间：带时区的 RFC 3339 写法，存库时换算成协调世界时。
        #[serde(default, skip_serializing_if = "Option::is_none")]
        expires_at: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        note: Option<String>,
        /// 密钥可用模型（M4.7）：模型组名单；不传 = 不限。
        #[serde(default, skip_serializing_if = "Option::is_none")]
        allowed_models: Option<Vec<String>>,
        /// 密钥别名（keys v13）：给人看的短标签。
        #[serde(default, skip_serializing_if = "Option::is_none")]
        key_alias: Option<String>,
    },
    /// 改写密钥可用模型（M4.7）：空数组 = 不限；不带字段按清空处理（同空数组）；立即生效，不需要重载。
    #[serde(rename = "key.set_allowed_models")]
    KeySetAllowedModels {
        id: String,
        #[serde(default)]
        allowed_models: Vec<String>,
    },
    /// 改写密钥备注（M16.14）：置空就是清空；不改归属与可用模型。
    #[serde(rename = "key.set_note")]
    KeySetNote {
        id: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        note: Option<String>,
    },
    /// 改写密钥别名（keys v13）：置空清空。
    #[serde(rename = "key.set_alias")]
    KeySetAlias {
        id: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        key_alias: Option<String>,
    },
    /// 临时封禁密钥：认证失败但保留行，可解封（区别于不可逆的吊销）。
    #[serde(rename = "key.block")]
    KeyBlock { id: String },
    #[serde(rename = "key.unblock")]
    KeyUnblock { id: String },
    /// 物理删除密钥：行删掉，审计 changes_json 保留改前快照可追溯。
    #[serde(rename = "key.delete")]
    KeyDelete { id: String },
    /// 新建或修改模型组属性（M3.2）与对外发布范围（M3.3）。
    #[serde(rename = "model_group.upsert")]
    ModelGroupUpsert {
        id: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        display_name: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        description: Option<String>,
        #[serde(default = "default_true")]
        published: bool,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        default_context_window: Option<i64>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        default_max_output_tokens: Option<i64>,
        #[serde(default = "default_sort_strategy")]
        sort_strategy: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        sort_order: Option<i64>,
        #[serde(default = "default_visibility_mode")]
        visibility_mode: String,
        #[serde(default)]
        visible_orgs: Vec<String>,
    },
    /// 设置组织 / 项目 / 密钥配额与限流（M4.5 / M6）。
    #[serde(rename = "quota.upsert")]
    QuotaUpsert {
        scope_kind: String,
        scope_id: String,
        #[serde(default = "default_period")]
        period: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        max_amount_micros: Option<i64>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        max_tokens: Option<i64>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        max_requests: Option<i64>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        rpm: Option<i64>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        tpm: Option<i64>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        concurrency: Option<i64>,
        #[serde(default = "default_limit_mode")]
        limit_mode: String,
        #[serde(default = "default_overage_action")]
        overage_action: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        reason: Option<String>,
    },
    /// 移除一条配额策略（M6）：撤销限制。
    #[serde(rename = "quota.remove")]
    QuotaRemove {
        scope_kind: String,
        scope_id: String,
    },
    /// 吊销一把密钥（M4.3）：只把启用标志置零，立即生效、不可逆。已吊销的允许再吊销。
    #[serde(rename = "key.revoke")]
    KeyRevoke { id: String },
    /// 改一把密钥的到期时间（M4.4 轮换用）：只动 `expires_at`，立即生效、不需要重载。
    /// 普通签发仍不在创建后提供改到期；这个操作给轮换流程把旧 key 设到宽限截止。
    #[serde(rename = "key.set_expiry")]
    KeySetExpiry {
        id: String,
        /// 到期时间：带时区的 RFC 3339 写法，存库时换算成协调世界时；缺省 / null 表示清掉到期时间。
        #[serde(default, skip_serializing_if = "Option::is_none")]
        expires_at: Option<String>,
    },
    /// 改一条全局设置（M5.2/M5.3）：支持 usage.day_offset、routing.policy、
    /// upstream.timing、circuit.policy 与 mcp.policy。
    #[serde(rename = "setting.upsert")]
    SettingUpsert { key: String, value: String },
    /// #352：写入或更换按来源保存的 MCP 凭证；`secret` 跳过序列化，不进审计与报告。
    #[serde(rename = "mcp_credential.set")]
    McpCredentialSet {
        origin: String,
        #[serde(skip_serializing)]
        secret: SecretInput,
    },
    /// #352：删除一条按来源保存的 MCP 凭证。
    #[serde(rename = "mcp_credential.remove")]
    McpCredentialRemove { origin: String },
}

pub(super) fn default_kind() -> String {
    "chat".to_string()
}

pub(super) fn default_user_kind() -> String {
    "internal".to_string()
}

pub(super) fn default_user_status() -> String {
    "active".to_string()
}

pub(super) fn default_org_member_role() -> String {
    "org_member".to_string()
}

pub(super) fn default_team_role() -> String {
    "user".to_string()
}

pub(super) fn default_true() -> bool {
    true
}

pub(super) fn default_sort_strategy() -> String {
    "priority".to_string()
}

pub(super) fn default_visibility_mode() -> String {
    "all".to_string()
}

pub(super) fn default_period() -> String {
    "month".to_string()
}

pub(super) fn default_limit_mode() -> String {
    "soft".to_string()
}

pub(super) fn default_overage_action() -> String {
    "alert".to_string()
}

#[derive(Debug, Serialize, Clone)]
pub(super) struct ProviderRow {
    pub(super) id: String,
    pub(super) name: String,
    pub(super) credential_ref: String,
    pub(super) enabled: bool,
    /// 展示用列。库缺这两列时恒为 None——改前改后都没有，差异里就不会冒出它们。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) logo: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) logo_color: Option<String>,
    /// 目录列（M2.1）。同理：库缺列时恒为 None，差异里不出现。
    #[serde(rename = "type", default, skip_serializing_if = "Option::is_none")]
    pub(super) provider_type: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) website: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) api_key_url: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) sort_order: Option<i64>,
}

#[derive(Debug, Serialize, Clone)]
pub(super) struct EndpointRow {
    pub(super) id: String,
    pub(super) provider_id: String,
    pub(super) model_name: String,
    pub(super) native_format: String,
    pub(super) upstream_model: String,
    pub(super) base_url: String,
    pub(super) model_kind: String,
    pub(super) priority: i64,
    pub(super) enabled: bool,
    pub(super) model_version: Option<String>,
    pub(super) context_window: Option<i64>,
    pub(super) max_output_tokens: Option<i64>,
    /// JSON 数组列按解析后的值放，改前改后按内容比较，不受库里空白的影响。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) input_modalities: Option<serde_json::Value>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) effort_levels: Option<serde_json::Value>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) effort_default: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) mcp_bridge_enabled: Option<bool>,
}

#[derive(Debug, Serialize, Clone)]
pub(super) struct OrgRow {
    pub(super) id: String,
    pub(super) tenant_id: String,
    pub(super) kind: String,
    pub(super) enabled: bool,
    /// 展示名。库缺这一列时恒为 None。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) name: Option<String>,
    /// 成本中心（M1.5）。库缺这一列时恒为 None。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) cost_center: Option<String>,
    /// 组织联系人（M1.6）。库缺这两列时恒为 None。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) contact_name: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) contact_email: Option<String>,
    /// 组织模型上限（organizations.models 解析后的 JSON 数组）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) models: Option<serde_json::Value>,
}

#[derive(Debug, Serialize, Clone)]
pub(super) struct DictionaryRow {
    pub(super) kind: String,
    pub(super) id: String,
    pub(super) tenant_id: String,
    pub(super) name: Option<String>,
    pub(super) enabled: bool,
}

/// 内部用户行在报告里的样子（不含密码哈希等敏感列）。
#[derive(Debug, Serialize, Clone)]
pub(super) struct UserRow {
    pub(super) id: String,
    pub(super) tenant_id: String,
    pub(super) kind: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) login_name: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) display_name: Option<String>,
    pub(super) enabled: bool,
    pub(super) status: String,
}

/// 组织成员关系在报告里的样子。
#[derive(Debug, Serialize, Clone)]
pub(super) struct OrgMemberRow {
    pub(super) user_id: String,
    pub(super) organization_id: String,
    pub(super) user_role: String,
    pub(super) enabled: bool,
}

/// 团队行在报告里的样子。
#[derive(Debug, Serialize, Clone)]
pub(super) struct TeamRow {
    pub(super) id: String,
    pub(super) tenant_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) organization_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) name: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) team_alias: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) description: Option<String>,
    /// 模型名单（teams.models 解析后的 JSON 数组）；缺列 / NULL 不出现。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) models: Option<serde_json::Value>,
    pub(super) enabled: bool,
}

/// 团队成员关系在报告里的样子。
#[derive(Debug, Serialize, Clone)]
pub(super) struct TeamMemberRow {
    pub(super) team_id: String,
    pub(super) user_id: String,
    pub(super) role: String,
    pub(super) enabled: bool,
}

/// 项目行在报告里的样子。
#[derive(Debug, Serialize, Clone)]
pub(super) struct ProjectRow {
    pub(super) id: String,
    pub(super) tenant_id: String,
    pub(super) team_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) project_alias: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) name: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) description: Option<String>,
    /// 模型名单（projects.models 解析后的 JSON 数组）；缺列 / NULL 不出现。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) models: Option<serde_json::Value>,
    pub(super) enabled: bool,
}

/// Agent 行（keys v7 agents）：签发校验用。
#[derive(Debug, Clone)]
pub(super) struct AgentRow {
    pub(super) tenant_id: String,
    pub(super) enabled: bool,
    pub(super) kill_switch: bool,
}

/// Agent 管理报告里的完整行（M16.16）：带展示名，用于改前改后差异。
#[derive(Debug, Clone, Serialize)]
pub(super) struct AgentRecord {
    pub(super) id: String,
    pub(super) tenant_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) name: Option<String>,
    pub(super) enabled: bool,
    pub(super) kill_switch: bool,
}

/// 密钥行在报告里的样子：非机密视图，**没有哈希**。
#[derive(Debug, Serialize, Clone)]
pub(super) struct KeyRow {
    pub(super) id: String,
    pub(super) tenant_id: String,
    pub(super) enabled: bool,
    /// 以下几列库里可能没有：没有就恒为 None，改前改后都不出现。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) expires_at: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) key_prefix: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) created_at: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) note: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) default_project_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) default_application_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) default_tool_id: Option<String>,
    /// 可用模型（M4.7）：解析后的模型组名单；空 / 缺列时恒为 None。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) allowed_models: Option<serde_json::Value>,
    /// 是否封禁（keys v10）：缺列为 None，不出现。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) blocked: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) key_alias: Option<String>,
    /// keys v7 新归属（库缺列时恒为 None）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) user_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) organization_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) team_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) owner_project_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) agent_id: Option<String>,
    #[serde(default, skip_serializing_if = "is_false")]
    pub(super) service_account: bool,
}

/// 模型组在报告里的样子（M3.2 / M3.3）。
#[derive(Debug, Serialize, Clone)]
pub(super) struct ModelGroupRow {
    pub(super) id: String,
    pub(super) display_name: Option<String>,
    pub(super) description: Option<String>,
    pub(super) published: bool,
    pub(super) default_context_window: Option<i64>,
    pub(super) default_max_output_tokens: Option<i64>,
    pub(super) sort_strategy: String,
    pub(super) sort_order: Option<i64>,
    pub(super) visibility_mode: String,
    pub(super) visible_orgs: Vec<String>,
}

/// 配额策略在报告里的样子（M4.5 / M6）。
#[derive(Debug, Serialize, Clone)]
pub(super) struct QuotaRow {
    pub(super) scope_kind: String,
    pub(super) scope_id: String,
    pub(super) period: String,
    pub(super) max_amount_micros: Option<i64>,
    pub(super) max_tokens: Option<i64>,
    pub(super) max_requests: Option<i64>,
    pub(super) rpm: Option<i64>,
    pub(super) tpm: Option<i64>,
    pub(super) concurrency: Option<i64>,
    pub(super) limit_mode: String,
    pub(super) overage_action: String,
    pub(super) reason: String,
}

#[derive(Debug, Serialize)]
pub(super) struct Change {
    pub(super) op: String,
    pub(super) id: String,
    pub(super) before: Option<serde_json::Value>,
    pub(super) after: Option<serde_json::Value>,
    /// 签发的明文（M4.1）：只有 apply 第一次成功时才有，**本身不序列化**。
    /// 报告写往标准输出之前转成输出视图（`stdout_report`），明文只从那一条路出去；
    /// 审计用的 `key_changes` 只看 before / after，天然带不上它。
    #[serde(skip_serializing)]
    pub(super) secret: Option<SecretString>,
}

#[derive(Debug)]
pub(super) struct Report {
    pub(super) ok: bool,
    pub(super) mode: String,
    pub(super) change_id: String,
    pub(super) replayed: bool,
    pub(super) exit_code: i32,
    pub(super) changes: Vec<Change>,
    pub(super) errors: Vec<String>,
    pub(super) reload_required: bool,
    /// 写入被拦下的原因（M0.4）。只有被拦时才出现这个字段。
    pub(super) write_blocked: Option<String>,
    /// 给调用方看的提示（M4.1）：签发的重放与补完不再返回明文，在这里说一声。没有就不出现。
    pub(super) notes: Option<Vec<String>>,
    /// #481：按 changes 下标挂上的 `org_delete` 清单，序列化时合并进对应改动条目。
    /// 不进 `Change` 本身，旧构造点不必逐个补字段。
    pub(super) org_deletes: std::collections::BTreeMap<usize, serde_json::Value>,
}

/// `notes` 没有或为空时都不序列化。
pub(super) fn no_notes(notes: &Option<Vec<String>>) -> bool {
    notes.as_ref().is_none_or(Vec::is_empty)
}

pub(super) fn is_false(value: &bool) -> bool {
    !*value
}

impl Serialize for Report {
    fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: serde::Serializer,
    {
        use serde::ser::SerializeMap;
        let mut map = serializer.serialize_map(None)?;
        map.serialize_entry("ok", &self.ok)?;
        map.serialize_entry("mode", &self.mode)?;
        map.serialize_entry("change_id", &self.change_id)?;
        map.serialize_entry("replayed", &self.replayed)?;
        map.serialize_entry("exit_code", &self.exit_code)?;
        let changes: Vec<serde_json::Value> = self
            .changes
            .iter()
            .enumerate()
            .map(|(index, change)| {
                let mut item = serde_json::to_value(change).unwrap_or(serde_json::Value::Null);
                if let Some(info) = self.org_deletes.get(&index) {
                    if let Some(object) = item.as_object_mut() {
                        object.insert("org_delete".into(), info.clone());
                    }
                }
                item
            })
            .collect();
        map.serialize_entry("changes", &changes)?;
        map.serialize_entry("errors", &self.errors)?;
        map.serialize_entry("reload_required", &self.reload_required)?;
        if let Some(blocked) = &self.write_blocked {
            map.serialize_entry("write_blocked", blocked)?;
        }
        if !no_notes(&self.notes) {
            map.serialize_entry("notes", &self.notes)?;
        }
        map.end()
    }
}

/// #481：`org.delete` 报告里的影响清单（一次列全）。
#[derive(Debug, Serialize, Clone)]
pub(super) struct OrgDeleteTeam {
    pub(super) id: String,
    /// 有该列时原样写入（空值写 null）；老库缺列时整组不出现。
    #[serde(flatten)]
    pub(super) display: serde_json::Map<String, serde_json::Value>,
    #[serde(skip)]
    pub(super) label: String,
    pub(super) enabled: bool,
    pub(super) project_count: i64,
}

#[derive(Debug, Serialize, Clone)]
pub(super) struct OrgDeleteKey {
    pub(super) id: String,
    #[serde(flatten)]
    pub(super) display: serde_json::Map<String, serde_json::Value>,
    #[serde(skip)]
    pub(super) label: String,
    pub(super) enabled: bool,
}

#[derive(Debug, Serialize, Clone)]
pub(super) struct OrgDeleteMember {
    pub(super) user_id: String,
    #[serde(flatten)]
    pub(super) extra: serde_json::Map<String, serde_json::Value>,
    pub(super) enabled: bool,
}

#[derive(Debug, Serialize, Clone)]
pub(super) struct MemberImpact {
    pub(super) count: usize,
    pub(super) members: Vec<OrgDeleteMember>,
}

#[derive(Debug, Serialize, Clone)]
pub(super) struct OrgDeleteBlocking {
    pub(super) teams: Vec<OrgDeleteTeam>,
    pub(super) keys: Vec<OrgDeleteKey>,
}

#[derive(Debug, Serialize, Clone)]
pub(super) struct OrgDeleteInfo {
    pub(super) id: String,
    pub(super) enabled: bool,
    pub(super) blocking: OrgDeleteBlocking,
    pub(super) member_impact: MemberImpact,
}

/// 事务内删除组织前采集的审计材料：删除前快照与随删成员关系影响面。
#[derive(Debug, Clone)]
pub(super) struct OrgDeleteAudit {
    pub(super) id: String,
    pub(super) snapshot: serde_json::Value,
    pub(super) member_impact: serde_json::Value,
}

impl Report {
    pub(super) fn empty(mode: &str, change_id: &str) -> Self {
        Report {
            ok: false,
            mode: mode.into(),
            change_id: change_id.into(),
            replayed: false,
            exit_code: EXIT_OK,
            changes: Vec::new(),
            errors: Vec::new(),
            reload_required: false,
            write_blocked: None,
            notes: None,
            org_deletes: std::collections::BTreeMap::new(),
        }
    }
}

pub(super) fn to_value<T: Serialize>(v: &T) -> Option<serde_json::Value> {
    serde_json::to_value(v).ok()
}

/// setting.upsert 的归一化值：统计时区归一成 ±HH:MM，引擎运行设置归一成紧凑 JSON。
pub(super) fn normalize_setting_value(key: &str, value: &str) -> Option<String> {
    if key == crate::usage_time::DAY_OFFSET_KEY {
        return crate::usage_time::parse_offset_minutes(value)
            .and_then(crate::usage_time::normalize_offset);
    }
    if key == crate::mcp_bridge::policy::MCP_POLICY_KEY {
        return crate::mcp_bridge::policy::McpPolicy::parse_json(value)
            .ok()
            .map(|policy| policy.canonical_json());
    }
    if matches!(key, "routing.policy" | "upstream.timing" | "circuit.policy") {
        let parsed: serde_json::Value = serde_json::from_str(value).ok()?;
        if !parsed.is_object() {
            return None;
        }
        return serde_json::to_string(&parsed).ok();
    }
    None
}

/// #352：MCP 凭证写入/删除语句。
pub(super) const MCP_CREDENTIAL_UPSERT_SQL: &str = concat!(
    "INSERT INTO mcp_credentials (origin, ciphertext, fingerprint, hint, updated_at) ",
    "VALUES (?1, ?2, ?3, ?4, ?5) ",
    "ON CONFLICT(origin) DO UPDATE SET ciphertext = excluded.ciphertext, ",
    "fingerprint = excluded.fingerprint, hint = excluded.hint, updated_at = excluded.updated_at"
);
pub(super) const MCP_CREDENTIAL_DELETE_SQL: &str = "DELETE FROM mcp_credentials WHERE origin = ?1";

/// 这份变更动的是哪个库：(动登记库, 动身份库)。
///
/// 两个库是两个文件，没有原子提交。一个变更文档只许动一个库——同时动两个的在校验阶段拒绝，
/// 不制造「一半生效」。
pub(super) fn store_usage(doc: &ChangeDoc) -> (bool, bool) {
    let keys = doc.ops.iter().any(is_keys_op);
    let registry = doc.ops.iter().any(|op| !is_keys_op(op));
    (registry, keys)
}

/// 身份库里的操作：组织、主体与密钥。它们的数据在身份库，审计表在登记库。
pub(super) fn is_keys_op(op: &Op) -> bool {
    is_principal_op(op) || is_key_op(op)
}

/// 签发操作。文档里有没有它，决定要不要在占位之前先查审计。
pub(super) fn is_key_create(op: &Op) -> bool {
    matches!(op, Op::KeyCreate { .. })
}

/// 组织与主体的操作：审计分类记 `permission`。
pub(super) fn is_principal_op(op: &Op) -> bool {
    matches!(
        op,
        Op::OrgUpsert { .. }
            | Op::OrgDisable { .. }
            | Op::OrgDelete { .. }
            | Op::UserUpsert { .. }
            | Op::UserDisable { .. }
            | Op::UserEnable { .. }
            | Op::UserDelete { .. }
            | Op::UserMerge { .. }
            | Op::OrgMemberUpsert { .. }
            | Op::OrgMemberRemove { .. }
            | Op::TeamUpsert { .. }
            | Op::TeamDisable { .. }
            | Op::TeamEnable { .. }
            | Op::TeamDelete { .. }
            | Op::TeamMemberUpsert { .. }
            | Op::TeamMemberRemove { .. }
            | Op::ProjectUpsert { .. }
            | Op::ProjectDisable { .. }
            | Op::ProjectDelete { .. }
            | Op::AgentUpsert { .. }
            | Op::AgentDisable { .. }
            | Op::AgentEnable { .. }
            | Op::DictionaryUpsert { .. }
            | Op::DictionaryDisable { .. }
    )
}

/// 密钥的操作（签发、吊销、改到期）：审计分类记 `key`。
pub(super) fn is_key_op(op: &Op) -> bool {
    matches!(
        op,
        Op::KeyCreate { .. }
            | Op::KeyRevoke { .. }
            | Op::KeySetExpiry { .. }
            | Op::KeySetAllowedModels { .. }
            | Op::KeySetNote { .. }
            | Op::KeySetAlias { .. }
            | Op::KeyBlock { .. }
            | Op::KeyUnblock { .. }
            | Op::KeyDelete { .. }
    )
}

/// 配额类操作（M6）：审计分类记 `quota`。
pub(super) fn is_quota_op(op: &Op) -> bool {
    matches!(op, Op::QuotaUpsert { .. } | Op::QuotaRemove { .. })
}
