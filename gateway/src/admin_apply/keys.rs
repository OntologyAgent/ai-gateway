//! admin_apply · 密钥领域：编号推导、明文生成与哈希、签发 / 吊销 / 改到期的计划、写入与重放补完。

use super::*;

// ─── 密钥：签发与吊销（M4.1 / M4.3）───────────────────────────────────────────
//
// 密钥和组织、主体走同一条身份库写入（占位 → 写数据 → 记成功），不同处只有两点：
// 签发会生成明文，签发不可重放。

/// 签发操作的编号：自带就用自带的，否则从变更号推。
pub(super) fn key_create_id(id: Option<&str>, change_id: &str, index: usize) -> String {
    id.map(str::to_string)
        .unwrap_or_else(|| derived_key_id(change_id, index))
}

/// 没给编号时：`vk_` 加「变更号加序号」的 SHA-256 前 12 位十六进制。
///
/// 不靠随机：同一份变更重试时推出来的编号相同，才认得出「这把密钥是不是上次已经签过」。
/// 序号是操作在文档里的下标，所以同一份文档里两条签发操作编号不同。
pub(super) fn derived_key_id(change_id: &str, index: usize) -> String {
    let digest = Sha256::digest(format!("{change_id}:{index}").as_bytes());
    let mut out = String::with_capacity(15);
    out.push_str("vk_");
    for byte in digest.iter().take(6) {
        out.push_str(&format!("{byte:02x}"));
    }
    out
}

/// 读密钥行的语句。只选非机密列——**哈希列永远不在里面**；
/// 可选列按探测结果拼，旧库绝不能执行引用不存在列的 SQL。
pub(super) fn key_select_sql(key: KeyColumns) -> String {
    let mut select = String::from("SELECT id, tenant_id, enabled");
    for (present, column) in [
        (key.expires_at, KEY_EXPIRES_AT_COLUMN),
        (key.key_prefix, KEY_PREFIX_COLUMN),
        (key.created_at, KEY_CREATED_AT_COLUMN),
        (key.note, KEY_NOTE_COLUMN),
        (key.project, KEY_PROJECT_COLUMN),
        (key.application, KEY_APPLICATION_COLUMN),
        (key.tool, KEY_TOOL_COLUMN),
        (key.allowed_models, KEY_ALLOWED_MODELS_COLUMN),
        (key.blocked, KEY_BLOCKED_COLUMN),
        (key.key_alias, KEY_ALIAS_COLUMN),
        (key.user, KEY_USER_COLUMN),
        (key.organization, KEY_ORGANIZATION_COLUMN),
        (key.team, KEY_TEAM_COLUMN),
        (key.owner_project, KEY_OWNER_PROJECT_COLUMN),
        (key.agent, KEY_AGENT_COLUMN),
        (key.service_account, KEY_SERVICE_ACCOUNT_COLUMN),
    ] {
        if present {
            select.push_str(", ");
            select.push_str(column);
        }
    }
    select.push_str(" FROM virtual_keys WHERE id = ?1");
    select
}

/// 读一行密钥的非机密视图。报告里的改前改后都从这里来，审计的差异又是从报告算的，
/// 所以哈希进不了任何一处。
pub(super) async fn existing_key<'a, E>(
    executor: E,
    id: &str,
    key: KeyColumns,
) -> Result<Option<KeyRow>, sqlx::Error>
where
    E: sqlx::Executor<'a, Database = sqlx::Sqlite>,
{
    let row = sqlx::query(sqlx::AssertSqlSafe(key_select_sql(key)))
        .bind(id)
        .fetch_optional(executor)
        .await?;
    Ok(row.map(|r| {
        let mut out = KeyRow {
            id: r.get("id"),
            tenant_id: r.get("tenant_id"),
            enabled: r.get::<i64, _>("enabled") != 0,
            expires_at: None,
            key_prefix: None,
            created_at: None,
            note: None,
            default_project_id: None,
            default_application_id: None,
            default_tool_id: None,
            allowed_models: None,
            blocked: None,
            key_alias: None,
            user_id: None,
            organization_id: None,
            team_id: None,
            owner_project_id: None,
            agent_id: None,
            service_account: false,
        };
        if key.expires_at {
            out.expires_at = text_column(&r, KEY_EXPIRES_AT_COLUMN);
        }
        if key.key_prefix {
            out.key_prefix = text_column(&r, KEY_PREFIX_COLUMN);
        }
        if key.created_at {
            out.created_at = text_column(&r, KEY_CREATED_AT_COLUMN);
        }
        if key.note {
            out.note = text_column(&r, KEY_NOTE_COLUMN);
        }
        if key.project {
            out.default_project_id = text_column(&r, KEY_PROJECT_COLUMN);
        }
        if key.application {
            out.default_application_id = text_column(&r, KEY_APPLICATION_COLUMN);
        }
        if key.tool {
            out.default_tool_id = text_column(&r, KEY_TOOL_COLUMN);
        }
        if key.allowed_models {
            out.allowed_models = json_column(text_column(&r, KEY_ALLOWED_MODELS_COLUMN));
        }
        if key.blocked {
            out.blocked = Some(r.get::<i64, _>(KEY_BLOCKED_COLUMN) != 0);
        }
        if key.key_alias {
            out.key_alias = text_column(&r, KEY_ALIAS_COLUMN);
        }
        if key.user {
            out.user_id = text_column(&r, KEY_USER_COLUMN);
        }
        if key.organization {
            out.organization_id = text_column(&r, KEY_ORGANIZATION_COLUMN);
        }
        if key.team {
            out.team_id = text_column(&r, KEY_TEAM_COLUMN);
        }
        if key.owner_project {
            out.owner_project_id = text_column(&r, KEY_OWNER_PROJECT_COLUMN);
        }
        if key.agent {
            out.agent_id = text_column(&r, KEY_AGENT_COLUMN);
        }
        if key.service_account {
            out.service_account = r
                .try_get::<Option<i64>, _>(KEY_SERVICE_ACCOUNT_COLUMN)
                .ok()
                .flatten()
                .is_some_and(|value| value != 0);
        }
        out
    }))
}

// ─── 密钥写侧状态判定（#270）：与数据面身份链同序全集 ──────────────────────────
//
// 封禁 / 解封的状态边界：已吊销 → 已封禁 → 到期 → 归属链，与数据面 `identity::validate_chain`
// 和读侧 `key_status` 同序。预览与应用共用这一套判定；应用在事务里重读状态，挡住预览之后的并发变化。

/// 写侧密钥状态（判定顺序固定；`label` 与读侧状态文案一致）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum KeyLifecycleStatus {
    Active,
    Blocked,
    Revoked,
    Expired,
    ExpiryInvalid,
    ServiceAccountInvalid,
    KeyOwnerMissing,
    TeamMissing,
    TeamDisabled,
    TeamMemberMissing,
    TeamMemberDisabled,
    ProjectMissing,
    ProjectDisabled,
    ProjectTeamMismatch,
    AgentMissing,
    AgentDisabled,
    OrganizationTeamMismatch,
    OrganizationMissing,
    OrganizationKindInvalid,
    TenantMismatch,
    UserMissing,
    UserDisabled,
    OrgMemberMissing,
    OrgMemberDisabled,
    OrganizationDisabled,
}

impl KeyLifecycleStatus {
    /// 状态文案（与读侧 `key_status` / 页面 `keyStatusLabel` 同一套）。
    pub(super) fn label(self) -> &'static str {
        match self {
            Self::Active => "启用中",
            Self::Blocked => "已封禁",
            Self::Revoked => "已吊销",
            Self::Expired => "已过期",
            Self::ExpiryInvalid => "到期时间无效",
            Self::ServiceAccountInvalid => "服务账号归属异常",
            Self::KeyOwnerMissing => "缺少归属",
            Self::TeamMissing => "团队缺失",
            Self::TeamDisabled => "团队已停用",
            Self::TeamMemberMissing => "非团队成员",
            Self::TeamMemberDisabled => "团队成员关系已停用",
            Self::ProjectMissing => "项目缺失",
            Self::ProjectDisabled => "项目已停用",
            Self::ProjectTeamMismatch => "项目与团队不一致",
            Self::AgentMissing => "Agent 缺失",
            Self::AgentDisabled => "Agent 已停用或已隔离",
            Self::OrganizationTeamMismatch => "组织与团队不一致",
            Self::OrganizationMissing => "组织缺失",
            Self::OrganizationKindInvalid => "组织类型不受支持",
            Self::TenantMismatch => "租户不一致",
            Self::UserMissing => "用户缺失",
            Self::UserDisabled => "用户已停用",
            Self::OrgMemberMissing => "非组织成员",
            Self::OrgMemberDisabled => "组织成员关系已停用",
            Self::OrganizationDisabled => "组织已停用",
        }
    }
}

/// 归属链事实（只取判定必需列；缺表缺列由写前结构校验拦下）。
#[derive(Default)]
struct KeyChainFacts {
    user: Option<ChainUser>,
    team: Option<ChainTeam>,
    project: Option<ChainProject>,
    agent: Option<ChainAgent>,
    organization: Option<ChainOrganization>,
    org_member_enabled: Option<bool>,
    team_member_enabled: Option<bool>,
}

struct ChainUser {
    tenant_id: String,
    enabled: bool,
    status: String,
}

struct ChainTeam {
    tenant_id: String,
    organization_id: Option<String>,
    enabled: bool,
}

struct ChainProject {
    tenant_id: String,
    team_id: Option<String>,
    enabled: bool,
}

struct ChainAgent {
    tenant_id: String,
    enabled: bool,
    kill_switch: bool,
}

struct ChainOrganization {
    tenant_id: String,
    kind: String,
    enabled: bool,
}

/// 读一把密钥判定状态所需的归属链事实。有效组织取密钥自己的组织，缺省取团队所属组织。
async fn load_key_chain_facts(
    conn: &mut sqlx::SqliteConnection,
    key: &KeyRow,
) -> Result<KeyChainFacts, sqlx::Error> {
    let user = match key.user_id.as_deref() {
        Some(id) => sqlx::query("SELECT tenant_id, enabled, status FROM users WHERE id = ?1")
            .bind(id)
            .fetch_optional(&mut *conn)
            .await?
            .map(|row| {
                Ok::<_, sqlx::Error>(ChainUser {
                    tenant_id: row.get("tenant_id"),
                    enabled: row.get::<i64, _>("enabled") != 0,
                    status: row.get("status"),
                })
            })
            .transpose()?,
        None => None,
    };
    let team = match key.team_id.as_deref() {
        Some(id) => {
            sqlx::query("SELECT tenant_id, organization_id, enabled FROM teams WHERE id = ?1")
                .bind(id)
                .fetch_optional(&mut *conn)
                .await?
                .map(|row| {
                    Ok::<_, sqlx::Error>(ChainTeam {
                        tenant_id: row.get("tenant_id"),
                        organization_id: text_column(&row, "organization_id"),
                        enabled: row.get::<i64, _>("enabled") != 0,
                    })
                })
                .transpose()?
        }
        None => None,
    };
    let project = match key.owner_project_id.as_deref() {
        Some(id) => sqlx::query("SELECT tenant_id, team_id, enabled FROM projects WHERE id = ?1")
            .bind(id)
            .fetch_optional(&mut *conn)
            .await?
            .map(|row| {
                Ok::<_, sqlx::Error>(ChainProject {
                    tenant_id: row.get("tenant_id"),
                    team_id: text_column(&row, "team_id"),
                    enabled: row.get::<i64, _>("enabled") != 0,
                })
            })
            .transpose()?,
        None => None,
    };
    let agent = match key.agent_id.as_deref() {
        Some(id) => sqlx::query("SELECT tenant_id, enabled, kill_switch FROM agents WHERE id = ?1")
            .bind(id)
            .fetch_optional(&mut *conn)
            .await?
            .map(|row| {
                Ok::<_, sqlx::Error>(ChainAgent {
                    tenant_id: row.get("tenant_id"),
                    enabled: row.get::<i64, _>("enabled") != 0,
                    kill_switch: row.get::<i64, _>("kill_switch") != 0,
                })
            })
            .transpose()?,
        None => None,
    };
    let team_org = team.as_ref().and_then(|team| team.organization_id.clone());
    let effective_org = key.organization_id.clone().or(team_org);
    let organization = match effective_org.as_deref() {
        Some(id) => sqlx::query("SELECT tenant_id, kind, enabled FROM organizations WHERE id = ?1")
            .bind(id)
            .fetch_optional(&mut *conn)
            .await?
            .map(|row| {
                Ok::<_, sqlx::Error>(ChainOrganization {
                    tenant_id: row.get("tenant_id"),
                    kind: row.get("kind"),
                    enabled: row.get::<i64, _>("enabled") != 0,
                })
            })
            .transpose()?,
        None => None,
    };
    let org_member_enabled = match (key.user_id.as_deref(), effective_org.as_deref()) {
        (Some(user_id), Some(org_id)) => sqlx::query(
            "SELECT enabled FROM organization_memberships WHERE user_id = ?1 AND organization_id = ?2",
        )
        .bind(user_id)
        .bind(org_id)
        .fetch_optional(&mut *conn)
        .await?
        .map(|row| row.get::<i64, _>("enabled") != 0),
        _ => None,
    };
    let team_member_enabled = match (key.team_id.as_deref(), key.user_id.as_deref()) {
        (Some(team_id), Some(user_id)) => {
            sqlx::query("SELECT enabled FROM team_memberships WHERE team_id = ?1 AND user_id = ?2")
                .bind(team_id)
                .bind(user_id)
                .fetch_optional(&mut *conn)
                .await?
                .map(|row| row.get::<i64, _>("enabled") != 0)
        }
        _ => None,
    };
    Ok(KeyChainFacts {
        user,
        team,
        project,
        agent,
        organization,
        org_member_enabled,
        team_member_enabled,
    })
}

/// 按「已吊销 → 已封禁 → 到期 → 归属链」判定当前状态，判定顺序与失败环对齐数据面 `validate_chain`。
fn judge_key_status(key: &KeyRow, facts: &KeyChainFacts, now_unix: i64) -> KeyLifecycleStatus {
    if !key.enabled {
        return KeyLifecycleStatus::Revoked;
    }
    if key.blocked.unwrap_or(false) {
        return KeyLifecycleStatus::Blocked;
    }
    if let Some(raw) = key.expires_at.as_deref() {
        match crate::time::unix_from_rfc3339(raw) {
            None => return KeyLifecycleStatus::ExpiryInvalid,
            Some(expires_unix) if now_unix >= expires_unix => return KeyLifecycleStatus::Expired,
            Some(_) => {}
        }
    }
    let user_ref = key.user_id.as_deref();
    let team_ref = key.team_id.as_deref();
    let project_ref = key.owner_project_id.as_deref();
    let agent_ref = key.agent_id.as_deref();
    let org_ref = key.organization_id.as_deref();
    if key.service_account && (user_ref.is_some() || team_ref.is_none() || agent_ref.is_some()) {
        return KeyLifecycleStatus::ServiceAccountInvalid;
    }
    if user_ref.is_none() && team_ref.is_none() && agent_ref.is_none() {
        return KeyLifecycleStatus::KeyOwnerMissing;
    }
    if team_ref.is_some() && facts.team.is_none() {
        return KeyLifecycleStatus::TeamMissing;
    }
    if project_ref.is_some() {
        let Some(project) = &facts.project else {
            return KeyLifecycleStatus::ProjectMissing;
        };
        let Some(key_team) = team_ref else {
            return KeyLifecycleStatus::ProjectTeamMismatch;
        };
        if project.team_id.as_deref() != Some(key_team) {
            return KeyLifecycleStatus::ProjectTeamMismatch;
        }
    }
    if agent_ref.is_some() && facts.agent.is_none() {
        return KeyLifecycleStatus::AgentMissing;
    }
    let team_org = facts
        .team
        .as_ref()
        .and_then(|team| team.organization_id.as_deref());
    if let (Some(left), Some(right)) = (org_ref, team_org) {
        if left != right {
            return KeyLifecycleStatus::OrganizationTeamMismatch;
        }
    }
    let effective_org = org_ref.or(team_org);
    if effective_org.is_none() {
        return KeyLifecycleStatus::OrganizationMissing;
    }
    let Some(organization) = &facts.organization else {
        return KeyLifecycleStatus::OrganizationMissing;
    };
    if crate::identity::OrgKind::parse(&organization.kind).is_none() {
        return KeyLifecycleStatus::OrganizationKindInvalid;
    }
    let tenant = key.tenant_id.as_str();
    if organization.tenant_id != tenant {
        return KeyLifecycleStatus::TenantMismatch;
    }
    if let Some(team) = &facts.team {
        if team.tenant_id != tenant {
            return KeyLifecycleStatus::TenantMismatch;
        }
    }
    if let Some(project) = &facts.project {
        if project.tenant_id != tenant {
            return KeyLifecycleStatus::TenantMismatch;
        }
    }
    if let Some(user) = &facts.user {
        if user.tenant_id != tenant {
            return KeyLifecycleStatus::TenantMismatch;
        }
    }
    if let Some(agent) = &facts.agent {
        if agent.tenant_id != tenant {
            return KeyLifecycleStatus::TenantMismatch;
        }
    }
    if user_ref.is_some() {
        let Some(user) = &facts.user else {
            return KeyLifecycleStatus::UserMissing;
        };
        if !user.enabled || user.status == "disabled" {
            return KeyLifecycleStatus::UserDisabled;
        }
        match facts.org_member_enabled {
            Some(true) => {}
            Some(false) => return KeyLifecycleStatus::OrgMemberDisabled,
            None => return KeyLifecycleStatus::OrgMemberMissing,
        }
        if team_ref.is_some() {
            match facts.team_member_enabled {
                Some(true) => {}
                Some(false) => return KeyLifecycleStatus::TeamMemberDisabled,
                None => return KeyLifecycleStatus::TeamMemberMissing,
            }
        }
    }
    if let Some(team) = &facts.team {
        if !team.enabled {
            return KeyLifecycleStatus::TeamDisabled;
        }
    }
    if let Some(project) = &facts.project {
        if !project.enabled {
            return KeyLifecycleStatus::ProjectDisabled;
        }
    }
    if let Some(agent) = &facts.agent {
        if !agent.enabled || agent.kill_switch {
            return KeyLifecycleStatus::AgentDisabled;
        }
    }
    if !organization.enabled {
        return KeyLifecycleStatus::OrganizationDisabled;
    }
    KeyLifecycleStatus::Active
}

/// 预览判定：临时取一条连接读归属链事实（身份库连接池只有一条连接，读现状的查询已先结束）。
pub(super) async fn plan_key_status(
    pool: &SqlitePool,
    key: &KeyRow,
) -> Result<KeyLifecycleStatus, sqlx::Error> {
    let mut conn = pool.acquire().await?;
    let facts = load_key_chain_facts(&mut conn, key).await?;
    Ok(judge_key_status(key, &facts, crate::time::unix_now()))
}

/// 事务内判定：应用阶段在写前重读当前状态，挡住预览之后的并发变化。
pub(super) async fn apply_key_status(
    conn: &mut sqlx::SqliteConnection,
    key: &KeyRow,
) -> Result<KeyLifecycleStatus, sqlx::Error> {
    let facts = load_key_chain_facts(conn, key).await?;
    Ok(judge_key_status(key, &facts, crate::time::unix_now()))
}

/// 封禁拒绝原因：仅启用中可封禁；已封禁重复封禁拒绝（幂等零变化）。
pub(super) fn block_rejection(status: KeyLifecycleStatus) -> Option<String> {
    match status {
        KeyLifecycleStatus::Active => None,
        KeyLifecycleStatus::Blocked => Some("密钥已封禁，无需重复封禁".into()),
        KeyLifecycleStatus::Revoked => Some("密钥已吊销，不能封禁".into()),
        KeyLifecycleStatus::Expired => Some("密钥已过期，不能封禁".into()),
        KeyLifecycleStatus::ExpiryInvalid => Some("密钥到期时间无效，不能封禁".into()),
        other => Some(format!("密钥当前不是启用中（{}），不能封禁", other.label())),
    }
}

/// 解封拒绝原因：仅已封禁可解封（含封禁期间到期与归属链异常）。
pub(super) fn unblock_rejection(status: KeyLifecycleStatus) -> Option<String> {
    match status {
        KeyLifecycleStatus::Blocked => None,
        KeyLifecycleStatus::Revoked => Some("密钥已吊销，不能解封".into()),
        _ => Some("密钥未封禁，不能解封".into()),
    }
}

/// 一条签发操作定下来的非机密部分：编号、归属、规范化之后的到期时间与默认项目 / 应用 / 工具。
pub(super) struct KeyDraft {
    pub(super) id: String,
    /// keys v7 新归属。
    pub(super) user_id: Option<String>,
    pub(super) team_id: Option<String>,
    pub(super) organization_id: Option<String>,
    pub(super) agent_id: Option<String>,
    pub(super) service_account: bool,
    /// trim 后的合法值，与请求路径读出来的同一个形状。
    pub(super) project_id: Option<String>,
    /// 默认应用（M4.6）：口径同默认项目。
    pub(super) application_id: Option<String>,
    /// 默认工具（M4.6）：口径同默认项目。
    pub(super) tool_id: Option<String>,
    /// 规范写法：协调世界时、到秒、以 Z 结尾，与 `time::rfc3339_now` 同一种。
    pub(super) expires_at: Option<String>,
    pub(super) note: Option<String>,
    /// 密钥别名（keys v13）。
    pub(super) key_alias: Option<String>,
    /// 可用模型（M4.7）：None / 空 = 不限。
    pub(super) allowed_models: Option<Vec<String>>,
    /// 只有签发模式（apply）才有；预览一律是 None。
    pub(super) sealed: Option<SealedKey>,
}

impl KeyDraft {
    /// 这次签发用得到的可选列及其值，顺序固定。库里没有的列不出现——缺哪列就不写哪列。
    /// 前缀与创建时间是签发时才有的：预览没有 `sealed`，这两列的值就是 None（差异里留空）。
    pub(super) fn optional_columns(&self, key: KeyColumns) -> Vec<(&'static str, Option<String>)> {
        let sealed = self.sealed.as_ref();
        let mut out = Vec::new();
        if key.expires_at {
            out.push((KEY_EXPIRES_AT_COLUMN, self.expires_at.clone()));
        }
        if key.key_prefix {
            out.push((
                KEY_PREFIX_COLUMN,
                sealed.map(|sealed| sealed.key_prefix.clone()),
            ));
        }
        if key.created_at {
            out.push((
                KEY_CREATED_AT_COLUMN,
                sealed.map(|sealed| sealed.created_at.clone()),
            ));
        }
        if key.note {
            out.push((KEY_NOTE_COLUMN, self.note.clone()));
        }
        if key.key_alias {
            out.push((KEY_ALIAS_COLUMN, self.key_alias.clone()));
        }
        if key.project {
            out.push((KEY_PROJECT_COLUMN, self.project_id.clone()));
        }
        if key.application {
            out.push((KEY_APPLICATION_COLUMN, self.application_id.clone()));
        }
        if key.tool {
            out.push((KEY_TOOL_COLUMN, self.tool_id.clone()));
        }
        if key.allowed_models {
            out.push((
                KEY_ALLOWED_MODELS_COLUMN,
                self.allowed_models
                    .as_ref()
                    .filter(|list| !list.is_empty())
                    .map(|list| json_text(list)),
            ));
        }
        if key.user {
            out.push((KEY_USER_COLUMN, self.user_id.clone()));
        }
        if key.organization {
            out.push((KEY_ORGANIZATION_COLUMN, self.organization_id.clone()));
        }
        if key.team {
            out.push((KEY_TEAM_COLUMN, self.team_id.clone()));
        }
        if key.owner_project {
            // 新模型的项目所有权必须与 team_id 同团队（校验阶段已查 projects 表）。
            out.push((KEY_OWNER_PROJECT_COLUMN, self.project_id.clone()));
        }
        if key.agent {
            out.push((KEY_AGENT_COLUMN, self.agent_id.clone()));
        }
        if key.service_account {
            out.push((
                KEY_SERVICE_ACCOUNT_COLUMN,
                Some(if self.service_account { "1" } else { "0" }.to_string()),
            ));
        }
        out
    }

    /// 这一行在报告里的样子：非机密视图，没有哈希。
    pub(super) fn row(&self, tenant_id: &str, enabled: bool, key: KeyColumns) -> KeyRow {
        let value = |wanted: &str| {
            self.optional_columns(key)
                .into_iter()
                .find(|(column, _)| *column == wanted)
                .and_then(|(_, value)| value)
        };
        KeyRow {
            id: self.id.clone(),
            tenant_id: tenant_id.to_string(),
            enabled,
            expires_at: value(KEY_EXPIRES_AT_COLUMN),
            key_prefix: value(KEY_PREFIX_COLUMN),
            created_at: value(KEY_CREATED_AT_COLUMN),
            note: value(KEY_NOTE_COLUMN),
            key_alias: value(KEY_ALIAS_COLUMN),
            default_project_id: value(KEY_PROJECT_COLUMN),
            default_application_id: value(KEY_APPLICATION_COLUMN),
            default_tool_id: value(KEY_TOOL_COLUMN),
            allowed_models: self
                .allowed_models
                .as_deref()
                .filter(|list| !list.is_empty())
                .and_then(|list| list_value(Some(list))),
            blocked: None,
            user_id: value(KEY_USER_COLUMN),
            organization_id: value(KEY_ORGANIZATION_COLUMN),
            team_id: value(KEY_TEAM_COLUMN),
            owner_project_id: value(KEY_OWNER_PROJECT_COLUMN),
            agent_id: value(KEY_AGENT_COLUMN),
            service_account: value(KEY_SERVICE_ACCOUNT_COLUMN).is_some_and(|value| value == "1"),
        }
    }
}

/// 签发模式才生成的部分：明文，以及从明文算出来的东西。预览里没有它。
pub(super) struct SealedKey {
    /// 明文的租户前缀是按它拼的；写入时主体还是这个租户才写得进去。
    pub(super) tenant_id: String,
    pub(super) key_hash: String,
    pub(super) key_prefix: String,
    pub(super) created_at: String,
    /// 明文。`Debug` / `Display` 都脱敏。全文件 `expose()` 只有两处调用：
    /// 这里（算哈希与前缀）和 `Exposed::serialize`（写标准输出）。
    pub(super) secret: SecretString,
}

impl SealedKey {
    /// 生成明文，并从明文本身算出哈希与前缀——两者必然与明文对得上。
    pub(super) fn issue(tenant_id: &str) -> Self {
        let secret = SecretString::new(format!(
            "agw-{tenant_id}-{}{}",
            uuid::Uuid::new_v4().simple(),
            uuid::Uuid::new_v4().simple()
        ));
        // `expose()` 调用处 1／2：哈希与前缀都从明文算，不另拼一份。
        let plain = secret.expose();
        let key_hash = crate::identity::query_digest(plain.as_bytes());
        // 随机部分固定 64 位十六进制，切口在倒数第 64 个字节处。
        let random_at = plain.len() - KEY_RANDOM_HEX_CHARS;
        let key_prefix = format!(
            "{}{}",
            &plain[..random_at],
            &plain[random_at..random_at + KEY_PREFIX_RANDOM_CHARS]
        );
        Self {
            tenant_id: tenant_id.to_string(),
            key_hash,
            key_prefix,
            created_at: crate::time::rfc3339_now(),
            secret,
        }
    }
}

/// 项目模型上限校验：密钥可用模型名单每一项都须在项目模型名单内。
/// 密钥名单为空或含 `*`、项目未配置模型或含 `*` 时都不限制；只作用于 `key.create`。
fn project_models_limit_error(
    project_id: &str,
    project_models: &Option<serde_json::Value>,
    key_models: &Option<Vec<String>>,
) -> Option<String> {
    let key_models = key_models.as_deref().unwrap_or(&[]);
    if key_models.is_empty() || key_models.iter().any(|model| model == "*") {
        return None;
    }
    let project_models = models_value_list(project_models.as_ref());
    if project_models.is_empty() || project_models.iter().any(|model| model == "*") {
        return None;
    }
    let missing: Vec<&str> = key_models
        .iter()
        .filter(|model| !project_models.contains(model))
        .map(String::as_str)
        .collect();
    if missing.is_empty() {
        return None;
    }
    Some(format!(
        "密钥可用模型超出项目模型上限：{}（项目 {project_id} 可用模型：{}）",
        missing.join("、"),
        project_models.join("、")
    ))
}

/// projects.models 列的解析结果转名单：JSON 数组或逗号分隔文本；NULL / 坏值按不限（空名单）。
fn models_value_list(value: Option<&serde_json::Value>) -> Vec<String> {
    let raw = match value {
        None | Some(serde_json::Value::Null) => return Vec::new(),
        Some(serde_json::Value::Array(items)) => {
            return items
                .iter()
                .map(|item| match item {
                    serde_json::Value::String(text) => text.clone(),
                    other => other.to_string(),
                })
                .filter(|item| !item.is_empty())
                .collect();
        }
        Some(serde_json::Value::String(text)) => text.trim(),
        Some(other) => {
            let text = other.to_string();
            return models_text_list(text.trim());
        }
    };
    models_text_list(raw)
}

fn models_text_list(raw: &str) -> Vec<String> {
    if raw.is_empty() {
        return Vec::new();
    }
    if let Ok(parsed) = serde_json::from_str::<Vec<String>>(raw) {
        return parsed.into_iter().filter(|item| !item.is_empty()).collect();
    }
    raw.split(',')
        .map(|item| item.trim().to_string())
        .filter(|item| !item.is_empty())
        .collect()
}

/// 签发要查库才判得了的三条规则：主体存在且启用、主体的所属组织存在且启用、编号没被占用。
/// 返回（错误, 主体行）——主体在就带回来，调用方还要用它的租户拼明文和差异。
///
/// 预览和写入各调一次，写入时在事务里重读：预览之后主体可能被停用，编号也可能被别人占了。
pub(super) async fn check_key_issue(
    conn: &mut sqlx::SqliteConnection,
    draft: &KeyDraft,
    display: DisplayColumns,
) -> Result<(Vec<String>, Option<String>), sqlx::Error> {
    let key = display.key;
    let mut errors = Vec::new();
    let mut tenant: Option<String> = None;
    let new_model_ready = key.ownership_ready()
        && display.users
        && display.teams
        && display.projects
        && display.agents
        && display.org_memberships
        && display.team_memberships;
    if !new_model_ready {
        errors.push(
            "身份库缺少新身份模型表或新归属列，先运行 admin migrate --keys <path> 补齐".into(),
        );
    } else {
        let mut tenants: Vec<(&'static str, String)> = Vec::new();
        if draft.service_account && (draft.user_id.is_some() || draft.team_id.is_none()) {
            errors.push("服务账号密钥必须指定 team_id，且 user_id 必须为空".into());
        }
        if draft.service_account && draft.agent_id.is_some() {
            errors.push("服务账号密钥不能同时指定 agent_id".into());
        }
        if draft.user_id.is_none() && draft.team_id.is_none() && draft.agent_id.is_none() {
            errors.push(
                "新模型密钥至少要有 user_id / team_id / agent_id 之一（组织不是所有者）".into(),
            );
        }
        if let Some(uid) = &draft.user_id {
            match existing_user(&mut *conn, uid).await? {
                None => errors.push(format!("用户不存在：{uid}")),
                Some(user) => {
                    if !user.enabled || user.status == "disabled" {
                        errors.push(format!("用户已停用，不能给它签发密钥：{uid}"));
                    }
                    tenants.push(("用户", user.tenant_id));
                }
            }
        }
        let team_org = match &draft.team_id {
            Some(tid) => match team_tenant_org_enabled(&mut *conn, tid).await? {
                None => {
                    errors.push(format!("团队不存在：{tid}"));
                    None
                }
                Some((team_tenant, team_org, enabled)) => {
                    if !enabled {
                        errors.push(format!("团队已停用，不能签发密钥：{tid}"));
                    }
                    tenants.push(("团队", team_tenant));
                    team_org
                }
            },
            None => None,
        };
        if let Some(pid) = &draft.project_id {
            match &draft.team_id {
                None => {
                    errors.push("密钥指定了项目时必须有 team_id（项目必须与密钥同团队）".into())
                }
                Some(tid) => match existing_project(&mut *conn, pid).await? {
                    None => errors.push(format!("项目不存在：{pid}")),
                    Some(project) => {
                        if !project.enabled {
                            errors.push(format!("项目已停用，不能签发密钥：{pid}"));
                        }
                        tenants.push(("项目", project.tenant_id));
                        if project.team_id != *tid {
                            errors.push(format!(
                                "项目 {pid} 属于团队 {}，与密钥团队 {tid} 不一致",
                                project.team_id
                            ));
                        }
                        if let Some(limit_error) =
                            project_models_limit_error(pid, &project.models, &draft.allowed_models)
                        {
                            errors.push(limit_error);
                        }
                    }
                },
            }
        }
        if let Some(aid) = &draft.agent_id {
            match existing_agent(&mut *conn, aid).await? {
                None => errors.push(format!("Agent 不存在：{aid}")),
                Some(agent) => {
                    if !agent.enabled || agent.kill_switch {
                        errors.push(format!("Agent 已停用或被隔离，不能签发密钥：{aid}"));
                    }
                    tenants.push(("Agent", agent.tenant_id));
                }
            }
        }
        if let (Some(explicit), Some(team_org_id)) = (&draft.organization_id, &team_org) {
            if explicit != team_org_id {
                errors.push(format!(
                    "密钥显式组织 {explicit} 与团队所属组织 {team_org_id} 冲突"
                ));
            }
        }
        let effective_org = draft.organization_id.clone().or(team_org);
        if let Some(oid) = &effective_org {
            match org_tenant_and_enabled(&mut *conn, oid).await? {
                None => errors.push(format!("组织不存在：{oid}")),
                Some((org_tenant, org_enabled)) => {
                    if !org_enabled {
                        errors.push(format!("组织已停用，不能签发密钥：{oid}"));
                    }
                    tenants.push(("组织", org_tenant));
                }
            }
        } else {
            errors.push("密钥缺少有效组织：organization_id 为空且团队没有所属组织".into());
        }
        if let Some(uid) = &draft.user_id {
            if let Some(oid) = &effective_org {
                match existing_org_member(&mut *conn, uid, oid).await? {
                    Some(member) if member.enabled => {}
                    Some(_) => errors.push(format!(
                        "用户 {uid} 在组织 {oid} 的成员关系已停用，不能签发密钥"
                    )),
                    None => {
                        errors.push(format!("用户 {uid} 还不是组织 {oid} 的成员，不能签发密钥"))
                    }
                }
            }
            if let Some(tid) = &draft.team_id {
                match existing_team_member(&mut *conn, tid, uid).await? {
                    Some(member) if member.enabled => {}
                    Some(_) => errors.push(format!(
                        "用户 {uid} 在团队 {tid} 的成员关系已停用，不能签发密钥"
                    )),
                    None => {
                        errors.push(format!("用户 {uid} 还不是团队 {tid} 的成员，不能签发密钥"))
                    }
                }
            }
        }
        if let Some((_, first)) = tenants.first() {
            if tenants.iter().any(|(_, other)| other != first) {
                let detail = tenants
                    .iter()
                    .map(|(label, value)| format!("{label} {value}"))
                    .collect::<Vec<_>>()
                    .join("、");
                errors.push(format!("密钥归属的租户不一致：{detail}"));
            }
            tenant = Some(first.clone());
        }
        if display.dictionary {
            let scope_tenant = tenant.clone().unwrap_or_default();
            for (kind, wanted) in [
                ("application", &draft.application_id),
                ("tool", &draft.tool_id),
            ] {
                if let Some(id) = wanted {
                    let entry = existing_dictionary(&mut *conn, kind, id).await?;
                    errors.extend(dictionary_ref_errors(entry, kind, id, &scope_tenant));
                }
            }
        }
    }
    if existing_key(&mut *conn, &draft.id, key).await?.is_some() {
        errors.push(format!(
            "密钥编号已存在：{}（密钥不支持按修改处理，要换一把请吊销后重新签发）",
            draft.id
        ));
    }
    Ok((errors, tenant))
}

/// 签发的写入语句，按可选列拼列清单。`WHERE NOT EXISTS` 是事务里的最后一道关：
/// 校验拦得住单进程，拦不住并发的两个进程拿同一个编号签两次——后到的那次一行都写不进去
/// （按被拒绝处理），而不是撞唯一约束报成 IO 错误。
pub(super) fn key_insert_sql(optional: &[(&'static str, Option<String>)]) -> String {
    let mut columns = String::from("id, tenant_id, key_hash, enabled");
    let mut values = String::from("?1, ?2, ?3, ?4");
    for (offset, (column, _)) in optional.iter().enumerate() {
        columns.push_str(", ");
        columns.push_str(column);
        values.push_str(&format!(", ?{}", 5 + offset));
    }
    format!("INSERT INTO virtual_keys ({columns}) SELECT {values} WHERE NOT EXISTS (SELECT 1 FROM virtual_keys WHERE id = ?1)")
}

/// 写入一行密钥，值全部参数化绑定。返回 false = 编号已被占用，一行都没写。
pub(super) async fn insert_key(
    conn: &mut sqlx::SqliteConnection,
    sealed: &SealedKey,
    draft: &KeyDraft,
    key: KeyColumns,
) -> Result<bool, sqlx::Error> {
    let optional = draft.optional_columns(key);
    let sql = key_insert_sql(&optional);
    let mut query = sqlx::query(sqlx::AssertSqlSafe(sql))
        .bind(&draft.id)
        .bind(&sealed.tenant_id)
        .bind(&sealed.key_hash)
        .bind(1_i64);
    for (_, value) in &optional {
        query = query.bind(value.as_deref());
    }
    Ok(query.execute(conn).await?.rows_affected() == 1)
}

/// 身份库的差异：不要求重载——每次请求按哈希查库，改完即生效。预览与 apply 共用这一遍。
pub(super) async fn plan_keys(
    pool: &SqlitePool,
    doc: &ChangeDoc,
    display: DisplayColumns,
    issuing: bool,
) -> Result<(Report, Vec<Option<KeyDraft>>), sqlx::Error> {
    let (mut report, issued) = plan_with(pool, doc, display, issuing).await?;
    report.reload_required = false;
    Ok((report, issued))
}

/// 审计结果里「未完成」的取值：同一变更号已经占位，数据还没写成功。
pub(super) const RESULT_PENDING: &str = "pending";

/// 事务里「按被拒绝处理」的信号前缀。借道 sqlx 的错误通道，但靠这个前缀和驱动自己的协议错误区分开。
pub(super) const REJECTED_PREFIX: &str = "rejected: ";

/// 身份库事务里的写入结果。校验性质的失败（撞上类型或租户不同的已有组织）回滚后按「被拒绝」记，
/// 读写失败按「失败」记——两种都不会留下写了一半的数据。
#[derive(Debug)]
pub(super) enum KeysWrite {
    Ok,
    Rejected(String),
    Io(sqlx::Error),
}

/// `issued` 是 `plan_keys` 定下来的签发材料，与 `doc.ops` 按下标对应——签发操作缺了它写不进去。
/// 只要写入结果、不要组织删除审计材料时的入口（测试与旧调用点用）。
#[cfg_attr(not(test), allow(dead_code))]
pub(super) async fn write_keys(
    keys: &SqlitePool,
    doc: &ChangeDoc,
    display: DisplayColumns,
    issued: &[Option<KeyDraft>],
) -> KeysWrite {
    let mut audits: Vec<Option<OrgDeleteAudit>> = vec![None; doc.ops.len()];
    write_keys_with_audit(keys, doc, display, issued, &mut audits).await
}

/// 同 [`write_keys`]，另外收集组织删除时事务内取到的删除前快照与成员影响面（审计用）。
async fn write_keys_with_audit(
    keys: &SqlitePool,
    doc: &ChangeDoc,
    display: DisplayColumns,
    issued: &[Option<KeyDraft>],
    audits: &mut [Option<OrgDeleteAudit>],
) -> KeysWrite {
    let mut conn = match keys.acquire().await {
        Ok(conn) => conn,
        Err(error) => return KeysWrite::Io(error),
    };
    // 一开始就按写事务进入（BEGIN IMMEDIATE）：两个进程同时写同一份签发变更时，后到者在
    // 连接的 busy_timeout 内排队等先到者提交，而不会在「读后写升级」时被 SQLite 立刻判 BUSY；
    // 轮到后再读现状，密钥已在库里就按编号占用被拒，由调用方走重放/补完判定。
    if let Err(error) = sqlx::query("BEGIN IMMEDIATE").execute(&mut *conn).await {
        return KeysWrite::Io(error);
    }
    for (index, op) in doc.ops.iter().enumerate() {
        let issued = issued.get(index).and_then(Option::as_ref);
        let result = match op {
            Op::OrgDelete { id } => {
                apply_org_delete_row(&mut conn, id, display, audits.get_mut(index)).await
            }
            _ => apply_op(&mut conn, op, display, issued, &doc.actor).await,
        };
        if let Err(error) = result {
            let _ = sqlx::query("ROLLBACK").execute(&mut *conn).await;
            return match error {
                sqlx::Error::Protocol(message) => match message.strip_prefix(REJECTED_PREFIX) {
                    Some(reason) => KeysWrite::Rejected(reason.to_string()),
                    None => KeysWrite::Io(sqlx::Error::Protocol(message)),
                },
                other => KeysWrite::Io(other),
            };
        }
    }
    match sqlx::query("COMMIT").execute(&mut *conn).await {
        Ok(_) => KeysWrite::Ok,
        Err(error) => KeysWrite::Io(error),
    }
}

/// 成功审计的 changes_json：组织删除条目写删除前快照与成员影响面（不再写旧 diff），其余条目照旧。
fn audit_changes(changes: &[Change], org_audits: &[Option<OrgDeleteAudit>]) -> serde_json::Value {
    let mut entries = key_changes(changes);
    if let Some(items) = entries.as_array_mut() {
        for (entry, audit) in items.iter_mut().zip(org_audits.iter()) {
            if let Some(audit) = audit {
                *entry = serde_json::json!({
                    "op": "org.delete",
                    "id": audit.id,
                    "snapshot": audit.snapshot,
                    "member_impact": audit.member_impact,
                });
            }
        }
    }
    entries
}

/// 审计表里这个变更号的那一行：(内容哈希, 结果)。没有就是 None。
pub(super) async fn prior_change(
    conn: &mut sqlx::SqliteConnection,
    change_id: &str,
) -> Result<Option<(String, String)>, sqlx::Error> {
    let row = sqlx::query("SELECT payload_sha256, result FROM admin_changes WHERE change_id = ?1")
        .bind(change_id)
        .fetch_optional(&mut *conn)
        .await?;
    Ok(row.map(|row| {
        (
            row.get::<String, _>("payload_sha256"),
            row.get::<String, _>("result"),
        )
    }))
}

/// 这份文档要签的每一把密钥都已经在库里，而且签给了同一个主体。
pub(super) async fn every_key_issued(
    keys: &SqlitePool,
    doc: &ChangeDoc,
) -> Result<bool, sqlx::Error> {
    let key_columns = DisplayColumns::detect_key_columns(keys).await;
    for (index, op) in doc.ops.iter().enumerate() {
        if let Op::KeyCreate {
            id,
            user_id,
            team_id,
            organization_id,
            agent_id,
            service_account,
            ..
        } = op
        {
            let key_id = key_create_id(id.as_deref(), &doc.change_id, index);
            let row = existing_key(keys, key_id.as_str(), key_columns).await?;
            let matched = row.is_some_and(|row| {
                row.user_id == *user_id
                    && row.team_id == *team_id
                    && row.organization_id == *organization_id
                    && row.agent_id == *agent_id
                    && row.service_account == *service_account
            });
            if !matched {
                return Ok(false);
            }
        }
    }
    Ok(true)
}

/// 重放与补完两种「不再给明文」的报告共用的一句提示。
pub(super) const PLAINTEXT_NOT_RETURNED: &str =
    "明文只在第一次应用时给过，这次不再返回。没保存的话，到密钥列表里找到这把密钥、吊销后重新签发。";

/// 重放与补完的报告：都成功、都不带改动明细（这次没有写任何东西）、都不带明文，只带一句提示。
pub(super) fn key_replay_report(
    mode: &str,
    change_id: &str,
    replayed: bool,
    note: String,
) -> Report {
    let mut report = Report::empty(mode, change_id);
    report.ok = true;
    report.replayed = replayed;
    report.exit_code = EXIT_OK;
    report.notes = Some(vec![note]);
    report
}

/// 这份签发的内容已经落了库，审计却还没记成「已应用」——上次占位之后、记成功之前挂了，
/// 或者并发的另一个进程刚签完、这一边在事务里撞了编号。把审计补成「已应用」，交一份不带明文的报告。
///
/// 条件：审计行的内容哈希相同、结果是「已应用」或「未完成」，且要签的每一把密钥都已在库里。
/// 不满足返回 None，调用方按原来的路走。
pub(super) async fn key_create_settled(
    conn: &mut sqlx::SqliteConnection,
    keys: &SqlitePool,
    doc: &ChangeDoc,
    hash: &str,
    category: &str,
) -> Result<Option<Report>, sqlx::Error> {
    let Some((prior_hash, prior_result)) = prior_change(conn, &doc.change_id).await? else {
        return Ok(None);
    };
    if prior_hash != hash
        || !matches!(prior_result.as_str(), "applied" | RESULT_PENDING)
        || !every_key_issued(keys, doc).await?
    {
        return Ok(None);
    }
    let completed = prior_result == RESULT_PENDING;
    if completed {
        // 改前的状态没留下，差异无从还原，只把结果如实补成「已应用」；操作本身在 ops_json 里
        Audit::new(doc, hash, category, "[]", "applied")
            .overwrite(conn)
            .await?;
    }
    let (mode, replayed, lead) = if completed {
        (
            "apply",
            false,
            "上次的数据其实已经写入，这次只把变更记录补成「已应用」，不重复签发。",
        )
    } else {
        ("replay", true, "这份变更之前已经应用过，不重复签发。")
    };
    Ok(Some(key_replay_report(
        mode,
        &doc.change_id,
        replayed,
        format!("{lead}{PLAINTEXT_NOT_RETURNED}"),
    )))
}

/// 签发不可重放（关键设计决定 3）。apply 且文档里有签发操作时，在读库校验之前、占位之前调用：
/// - 已应用、内容相同 → 重放：`replayed`、退出码 0、不给明文；
/// - 已应用、内容不同 → 冲突，退出码 3；
/// - 占位未完成、内容相同、推出来的编号已在库里 → 上次数据其实落了，见 [`key_create_settled`]；
/// - 其余（没有审计行、上次被拒绝或失败、占位未完成而数据没落）→ None，按首次写入继续；
///   没有审计行而编号已被占的，在校验里按被拒绝处理。
///
/// 不先查这一遍，重放会走进「占位 → 再写一次 → 撞编号被拒 → 审计被记成被拒绝」那条老路。
pub(super) async fn key_create_replay(
    conn: &mut sqlx::SqliteConnection,
    keys: &SqlitePool,
    doc: &ChangeDoc,
    hash: &str,
    category: &str,
) -> Result<Option<Report>, sqlx::Error> {
    let Some((prior_hash, prior_result)) = prior_change(conn, &doc.change_id).await? else {
        return Ok(None);
    };
    if prior_result == "applied" {
        if prior_hash != hash {
            let mut report = Report::empty("apply", &doc.change_id);
            report.exit_code = EXIT_CONFLICT;
            report.errors = vec![format!(
                "change_id 已用于另一份变更内容：{}（换一个 change_id 再提交）",
                doc.change_id
            )];
            return Ok(Some(report));
        }
        let note = format!("这份变更之前已经应用过，不重复签发。{PLAINTEXT_NOT_RETURNED}");
        return Ok(Some(key_replay_report(
            "replay",
            &doc.change_id,
            true,
            note,
        )));
    }
    if prior_hash == hash && prior_result == RESULT_PENDING {
        return key_create_settled(conn, keys, doc, hash, category).await;
    }
    Ok(None)
}

/// 用户停用前实际会被级联停用的密钥编号：名下非服务账号且启用中的密钥（#137 审计用）。
/// 只按既有 user_id 与 is_service_account 两列判断；缺列时用户写操作已被校验拒绝。
async fn cascade_key_ids(keys: &SqlitePool, op: &Op) -> Result<Option<Vec<String>>, sqlx::Error> {
    let Op::UserDisable { id } = op else {
        return Ok(None);
    };
    let ids = sqlx::query_scalar::<_, String>(
        "SELECT id FROM virtual_keys WHERE user_id = ?1 AND is_service_account = 0 AND enabled = 1 ORDER BY id",
    )
    .bind(id)
    .fetch_all(keys)
    .await?;
    Ok(Some(ids))
}

/// 把级联停用的密钥编号写进审计差异（只进 admin_changes.changes_json，不进报告/响应结构）。
fn attach_cascade_key_ids(changes: &mut serde_json::Value, cascade_ids: &[Option<Vec<String>>]) {
    let Some(entries) = changes.as_array_mut() else {
        return;
    };
    for (entry, ids) in entries.iter_mut().zip(cascade_ids.iter()) {
        let Some(ids) = ids else {
            continue;
        };
        if let Some(diff) = entry
            .get_mut("diff")
            .and_then(|value| value.as_object_mut())
        {
            diff.insert(
                "cascade_key_ids".into(),
                serde_json::json!([serde_json::Value::Null, ids]),
            );
        }
    }
}

/// 身份库的写入。审计表在登记库，两个文件做不到同一个事务，所以分三步：
/// 先在登记库给同一变更号占位（记一行「未完成」，带内容哈希）→ 身份库一个事务写数据 →
/// 成功后把那一行改成「已应用」。
///
/// 这样不会有「审计记了成功、数据没写」；占位之后挂掉的，用同一份内容重放会接着写完。
/// 占位带内容哈希，并发的第二个进程在这里排队，轮到时看得到它：内容不同就冲突（退出码 3），
/// 不会出现两个都报成功、审计和数据对不上。
///
/// 签发是例外，不能照这条「接着写完」走：数据上次其实落了，再写一次会撞编号、审计被记成「被拒绝」。
/// 所以 apply 且文档里有签发操作时，先查审计（[`key_create_replay`]），占位之前就把重放和补完认出来。
pub(super) async fn apply_keys(
    registry: &SqlitePool,
    keys: &SqlitePool,
    doc: &ChangeDoc,
    display: DisplayColumns,
) -> Result<Report, sqlx::Error> {
    ensure_audit(registry).await?;
    let hash = payload_hash(doc);
    let category = category_of(doc).unwrap_or_else(|_| "config".into());
    let result = result_of(doc).unwrap_or("applied");
    let issuing = doc.ops.iter().any(is_key_create);

    let mut conn = registry.acquire().await?;

    // 签发不可重放：在读库校验之前、占位之前，先看审计表里这个变更号的那一行。
    if issuing {
        if let Some(report) = key_create_replay(&mut conn, keys, doc, &hash, &category).await? {
            return Ok(report);
        }
    } else if let Some((prior_hash, prior_result)) = prior_change(&mut conn, &doc.change_id).await?
    {
        if prior_result == "applied" {
            // 已应用的同号变更：在跑预览之前就认出重放/冲突（否则幂等删除类操作如 user.merge
            // 第二次预览会因数据已变而报错，把重放误判成被拒绝）。
            let mut report = Report::empty("replay", &doc.change_id);
            if prior_hash == hash {
                report.ok = true;
                report.replayed = true;
                report.exit_code = EXIT_OK;
            } else {
                report.exit_code = EXIT_CONFLICT;
                report.errors = vec![format!(
                    "change_id 已用于另一份变更内容：{}（换一个 change_id 再提交）",
                    doc.change_id
                )];
            }
            return Ok(report);
        }
    }

    let (mut report, issued) = plan_keys(keys, doc, display, issuing).await?;
    report.mode = "apply".into();
    if !report.ok {
        // 并发的另一个进程可能刚把同一份签发做完：开头查重放时还没有审计行，等这里校验
        // 读到「编号已存在」时，对方已经写完了密钥并（或还没）把审计记成已应用。回头再认
        // 一次重放/补完，认出来就按成功返回，不能记成被拒绝。
        if issuing {
            if let Some(report) = key_create_replay(&mut conn, keys, doc, &hash, &category).await? {
                return Ok(report);
            }
        }
        // 被拒绝的变更没有落到数据上，所以没有改前改后；detail 写明可读拒绝原因（#481）
        let mut audit = Audit::new(doc, &hash, &category, "[]", "rejected");
        audit.detail = rejection_detail(&report.errors);
        audit.insert(&mut conn, true).await?;
        report.exit_code = EXIT_INVALID;
        return Ok(report);
    }

    // 写前记下每步 user.disable 实际会级联停用的密钥编号；只进审计差异，不改报告形状。
    let mut cascade_ids: Vec<Option<Vec<String>>> = Vec::with_capacity(doc.ops.len());
    for op in &doc.ops {
        cascade_ids.push(cascade_key_ids(keys, op).await?);
    }

    // 占位。就在这个连接上开事务：登记库的连接池只有一个连接，另开一个会自己等自己。
    let placeholder = Audit::new(doc, &hash, &category, "[]", RESULT_PENDING);
    let mut claim = sqlx::Connection::begin(&mut *conn).await?;
    match claim_change_id(&mut claim, &placeholder).await? {
        None => claim.commit().await?,
        Some((previous_hash, previous_result)) => {
            // 能接着写的三种：上次被拒绝、上次失败、同一份内容上次没写完
            let resumable = matches!(previous_result.as_str(), "rejected" | "failed")
                || (previous_result == RESULT_PENDING && previous_hash == hash);
            if !resumable {
                claim.rollback().await?;
                report.ok = previous_result == "applied" && previous_hash == hash;
                report.replayed = report.ok;
                report.mode = if report.ok {
                    "replay".into()
                } else {
                    "apply".into()
                };
                report.exit_code = if report.ok { EXIT_OK } else { EXIT_CONFLICT };
                report.errors = if report.ok {
                    Vec::new()
                } else {
                    vec![format!(
                        "change_id 已用于另一份变更内容，或同一变更号的上一次还没写完：{}（换一个 change_id 再提交）",
                        doc.change_id
                    )]
                };
                return Ok(report);
            }
            placeholder.overwrite(&mut claim).await?;
            claim.commit().await?;
        }
    }

    let mut org_audits: Vec<Option<OrgDeleteAudit>> = vec![None; doc.ops.len()];
    match write_keys_with_audit(keys, doc, display, &issued, &mut org_audits).await {
        KeysWrite::Ok => {}
        KeysWrite::Rejected(message) => {
            // 只有并发才会走到：另一个进程刚把同一份变更签完（或签完数据、还没记审计就挂了）。
            // 数据在库里，不能把审计改写成「被拒绝」——按重放或补完处理，同样不给明文。
            if issuing {
                if let Some(settled) =
                    key_create_settled(&mut conn, keys, doc, &hash, &category).await?
                {
                    return Ok(settled);
                }
            }
            report.errors.push(message);
            report.ok = false;
            report.exit_code = EXIT_INVALID;
            let mut audit = Audit::new(doc, &hash, &category, "[]", "rejected");
            audit.detail = rejection_detail(&report.errors);
            audit.overwrite(&mut conn).await?;
            return Ok(report);
        }
        KeysWrite::Io(error) => {
            // 数据没写成功：把占位那一行如实记成失败，不留一个悬着的「未完成」
            let _ = Audit::new(doc, &hash, &category, "[]", "failed")
                .overwrite(&mut conn)
                .await;
            return Err(error);
        }
    }

    let mut audit_changes = audit_changes(&report.changes, &org_audits);
    attach_cascade_key_ids(&mut audit_changes, &cascade_ids);
    let changes_json = serde_json::to_string(&audit_changes).unwrap_or_else(|_| "[]".into());
    Audit::new(doc, &hash, &category, &changes_json, result)
        .overwrite(&mut conn)
        .await?;
    // 明文只在这第一次成功应用时交出去：数据与审计此刻都对得上。预览、重放、补完、被拒绝
    // 的路径都走不到这里，报告里也就没有明文。
    for (change, draft) in report.changes.iter_mut().zip(issued) {
        if let Some(draft) = draft {
            change.secret = draft.sealed.map(|sealed| sealed.secret);
        }
    }
    report.ok = true;
    report.exit_code = EXIT_OK;
    Ok(report)
}
