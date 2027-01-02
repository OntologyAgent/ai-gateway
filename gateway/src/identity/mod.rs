//! 主题1 身份解析的**语义层**：把调用端出示的 API Key 解析成完整的
//! `VirtualKey → Subject → Organization`，任何一环不成立即失败关闭。
//!
//! 分层（依赖单向）：
//!   query_digest → model → error → validate_chain → resolver
//! 存储在端口（`port.rs`）后面；具体存储实现是适配器（`store_sqlite.rs`，将来还会有别的）。
//! 本文件**不依赖任何存储库**，只认端口。
//!
//! 不变量：
//! - 库里只存 key 的 SHA-256 哈希；明文与哈希都不进日志、不进响应体、不进错误信息；
//! - 解析器一次返回完整身份链，不返回孤立 key；
//! - key 不存在 → `Ok(None)`；key 存在但链不成立 → `Err(ChainBroken)`；两者都失败关闭；
//! - 带到期时间的 key 到点即不通过，恰好等于到期时刻也算过期；到期值读不出来同样不通过。

#[path = "store_adapter.rs"]
pub(crate) mod adapter;
mod port;
pub(crate) mod store_sqlite;

use std::future::Future;
use std::pin::Pin;

use sha2::{Digest, Sha256};
use subtle::ConstantTimeEq;

pub(crate) use port::StoreUnavailable;
use port::{IdentityFacts, KeyFacts, KeyStore};

// ─── query_digest ────────────────────────────────────────────────────────────

/// 出示的 key → 64 位小写十六进制 SHA-256 查询摘要。
///
/// 存储里的哈希列存的就是这个值；端口按它做一次逻辑读，明文不落库。
pub fn query_digest(presented: &[u8]) -> String {
    let digest = Sha256::digest(presented);
    let mut out = String::with_capacity(digest.len() * 2);
    for byte in digest {
        out.push(char::from_digit((byte >> 4) as u32, 16).expect("nibble is a hex digit"));
        out.push(char::from_digit((byte & 0x0f) as u32, 16).expect("nibble is a hex digit"));
    }
    out
}

// ─── model ───────────────────────────────────────────────────────────────────
//
// 本主题只负责解析与校验；字段由后续主题（归属、用量事件）消费。

/// 主体类型：人、Agent 或团队（团队密钥 / 服务账号的新模型身份）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SubjectKind {
    Person,
    Agent,
    /// 新模型（keys v7）下团队密钥 / 服务账号没有主人，主体取团队。
    Team,
}

/// 密钥归属类别（#280）：五类固定值，判定顺序与页面 / 对话密钥列表的 `key_type_of` 一致：
/// 服务账号 → Agent → 纯团队 → 团队成员 → 个人。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum KeyType {
    Personal,
    TeamMember,
    Team,
    ServiceAccount,
    Agent,
}

impl KeyType {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Personal => "personal",
            Self::TeamMember => "team_member",
            Self::Team => "team",
            Self::ServiceAccount => "service_account",
            Self::Agent => "agent",
        }
    }
}

/// 组织类型：内部或外部。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OrgKind {
    Internal,
    External,
}

impl OrgKind {
    pub fn parse(raw: &str) -> Option<Self> {
        match raw {
            "internal" => Some(Self::Internal),
            "external" => Some(Self::External),
            _ => None,
        }
    }
}

/// 解析后的虚拟 key。**不带摘要**：摘要只用于查询与常量时间复核，不随身份流转。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VirtualKey {
    pub id: String,
    pub tenant: String,
    pub active: bool,
    /// 可选默认归属；调用端合法非空值可按用量主题的规则覆盖。
    /// 语义层不知道「列是否存在」——缺列由适配器映射为 `None`。
    pub default_project_ref: Option<String>,
    pub default_application_ref: Option<String>,
    pub default_tool_ref: Option<String>,
    /// 密钥级模型可见性（M4.7）：空格分隔的模型组名单；None / 空 = 不限。
    pub model_allowlist: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Subject {
    pub id: String,
    pub tenant: String,
    pub subject_type: SubjectKind,
    pub organization_ref: String,
    pub active: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Organization {
    pub id: String,
    pub tenant: String,
    pub org_type: OrgKind,
    pub active: bool,
}

/// 一次解析的完整结果。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ResolvedKey {
    pub key: VirtualKey,
    pub subject: Subject,
    pub organization: Organization,
    /// keys v7 新模型归属（用量落库的新维度）：旧模型下 user/agent 从 subject 推导，team/project 为空。
    pub user_ref: Option<String>,
    pub team_ref: Option<String>,
    pub project_ref: Option<String>,
    pub agent_ref: Option<String>,
    /// #280 密钥归属类别（五类固定值），分辨团队密钥与服务账号、供用量记录保真。
    pub key_type: KeyType,
    /// 组织级 / 团队级 / 项目级模型限制原文；None = 不限制。
    pub organization_model_limit: Option<String>,
    pub team_model_limit: Option<String>,
    pub project_model_limit: Option<String>,
}

// ─── error ───────────────────────────────────────────────────────────────────

/// 身份链不成立的原因。只用于日志与测试断言，不进响应体。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ChainReason {
    KeyDisabled,
    /// 密钥被临时封禁（blocked=1）：可解封，区别于不可逆的吊销。
    KeyBlocked,
    /// 到了到期时刻（`now >= expires_at`）。
    KeyExpired,
    /// 库里的到期时间读不出来（不是带时区的秒级 RFC 3339）。与「已过期」分得开：一个是正常到期，
    /// 一个是数据坏了；两者都失败关闭。
    KeyExpiryInvalid,
    OrganizationMissing,
    OrganizationDisabled,
    OrganizationKindInvalid,
    TenantMismatch,
    /// keys v7 新模型下的失败原因：旧库不会出现这些值。
    KeyOwnerMissing,
    ServiceAccountInvalid,
    UserMissing,
    UserDisabled,
    OrgMemberMissing,
    OrgMemberDisabled,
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
}

impl ChainReason {
    /// 日志里的稳定标识。
    pub fn as_str(self) -> &'static str {
        match self {
            Self::KeyDisabled => "key_disabled",
            Self::KeyBlocked => "key_blocked",
            Self::KeyExpired => "key_expired",
            Self::KeyExpiryInvalid => "key_expiry_invalid",
            Self::OrganizationMissing => "organization_missing",
            Self::OrganizationDisabled => "organization_disabled",
            Self::OrganizationKindInvalid => "organization_kind_invalid",
            Self::TenantMismatch => "tenant_mismatch",
            Self::KeyOwnerMissing => "key_owner_missing",
            Self::ServiceAccountInvalid => "service_account_invalid",
            Self::UserMissing => "user_missing",
            Self::UserDisabled => "user_disabled",
            Self::OrgMemberMissing => "org_member_missing",
            Self::OrgMemberDisabled => "org_member_disabled",
            Self::TeamMissing => "team_missing",
            Self::TeamDisabled => "team_disabled",
            Self::TeamMemberMissing => "team_member_missing",
            Self::TeamMemberDisabled => "team_member_disabled",
            Self::ProjectMissing => "project_missing",
            Self::ProjectDisabled => "project_disabled",
            Self::ProjectTeamMismatch => "project_team_mismatch",
            Self::AgentMissing => "agent_missing",
            Self::AgentDisabled => "agent_disabled",
            Self::OrganizationTeamMismatch => "organization_team_mismatch",
        }
    }
}

/// 解析器失败。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum IdentityError {
    /// key 存在但身份链不成立。
    ChainBroken(ChainReason),
    /// 存储不可用。
    StoreUnavailable,
}

/// 入口看到的失败类别。响应一律是现有 401，区别只体现在身份错误事件里。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum IdentityFailure {
    /// 没有 Authorization 头，或不是合法的 Bearer。
    Malformed,
    /// 存储里没有这把 key。
    UnknownKey,
    /// key 存在但身份链不成立。
    ChainBroken(ChainReason),
    /// 存储不可用。
    StoreUnavailable,
}

impl IdentityFailure {
    /// 日志里的稳定标识。
    pub fn reason(self) -> &'static str {
        match self {
            Self::Malformed => "malformed_authorization",
            Self::UnknownKey => "unknown_key",
            Self::ChainBroken(reason) => reason.as_str(),
            Self::StoreUnavailable => "store_unavailable",
        }
    }
}

// ─── 链校验（纯函数）─────────────────────────────────────────────────────────

/// 新模型链校验（纯函数）：按 LiteLLM 归属规则把 key 的 user / team / project /
/// agent / organization 绑定逐项校验，任何一环缺失、停用或不一致都失败关闭。
///
/// 判定顺序：key 状态（已吊销 → 到期）→ 服务账号形状 → 归属存在性 → 团队/项目一致性 →
/// Agent 存在性 → 组织一致性 → 租户一致 → 用户启用 → 成员关系 → 团队/项目/Agent/组织启用。
pub(crate) fn validate_chain(
    key: KeyFacts,
    facts: IdentityFacts,
    now_unix: i64,
) -> Result<ResolvedKey, ChainReason> {
    if !key.active {
        return Err(ChainReason::KeyDisabled);
    }
    if key.banned.unwrap_or(false) {
        return Err(ChainReason::KeyBlocked);
    }
    if let Some(expiry_raw) = key.expiry_raw.as_deref() {
        let expires_unix =
            crate::time::unix_from_rfc3339(expiry_raw).ok_or(ChainReason::KeyExpiryInvalid)?;
        if now_unix >= expires_unix {
            return Err(ChainReason::KeyExpired);
        }
    }
    let service_account = key.service_account.unwrap_or(false);
    if service_account
        && (key.user_ref.is_some() || key.team_ref.is_none() || key.agent_ref.is_some())
    {
        return Err(ChainReason::ServiceAccountInvalid);
    }
    if key.user_ref.is_none() && key.team_ref.is_none() && key.agent_ref.is_none() {
        return Err(ChainReason::KeyOwnerMissing);
    }
    let subject_facts = facts.subject.unwrap_or_default();
    let team = subject_facts.team.as_ref();
    if key.team_ref.is_some() && team.is_none() {
        return Err(ChainReason::TeamMissing);
    }
    if key.project_ref.is_some() {
        let project = subject_facts
            .project
            .as_ref()
            .ok_or(ChainReason::ProjectMissing)?;
        let Some(key_team) = key.team_ref.as_deref() else {
            return Err(ChainReason::ProjectTeamMismatch);
        };
        if project.team_ref.as_deref() != Some(key_team) {
            return Err(ChainReason::ProjectTeamMismatch);
        }
    }
    if key.agent_ref.is_some() && subject_facts.agent.is_none() {
        return Err(ChainReason::AgentMissing);
    }

    let key_org = key.organization_ref.as_deref();
    let team_org = team.and_then(|team| team.organization_ref.as_deref());
    if let (Some(left), Some(right)) = (key_org, team_org) {
        if left != right {
            return Err(ChainReason::OrganizationTeamMismatch);
        }
    }
    let effective_org = key_org
        .or(team_org)
        .ok_or(ChainReason::OrganizationMissing)?;
    let organization = facts
        .candidate_organizations
        .iter()
        .find(|candidate| candidate.id == effective_org)
        .ok_or(ChainReason::OrganizationMissing)?;
    let org_kind =
        OrgKind::parse(&organization.org_type_raw).ok_or(ChainReason::OrganizationKindInvalid)?;

    let tenant = key.tenant.clone();
    if organization.tenant != tenant {
        return Err(ChainReason::TenantMismatch);
    }
    if let Some(team) = team {
        if team.tenant != tenant {
            return Err(ChainReason::TenantMismatch);
        }
    }
    if let Some(project) = &subject_facts.project {
        if project.tenant != tenant {
            return Err(ChainReason::TenantMismatch);
        }
    }
    if let Some(user) = &subject_facts.user {
        if user.tenant != tenant {
            return Err(ChainReason::TenantMismatch);
        }
    }
    if let Some(agent) = &subject_facts.agent {
        if agent.tenant != tenant {
            return Err(ChainReason::TenantMismatch);
        }
    }

    if key.user_ref.is_some() {
        let user = subject_facts
            .user
            .as_ref()
            .ok_or(ChainReason::UserMissing)?;
        if !user.active || user.account_state_raw == "disabled" {
            return Err(ChainReason::UserDisabled);
        }
        match subject_facts
            .org_membership_records
            .iter()
            .find(|record| record.organization_ref == effective_org)
        {
            Some(record) if record.active => {}
            Some(_) => return Err(ChainReason::OrgMemberDisabled),
            None => return Err(ChainReason::OrgMemberMissing),
        }
        if let Some(team_ref) = key.team_ref.as_deref() {
            match subject_facts
                .team_membership_records
                .iter()
                .find(|record| record.team_ref == team_ref)
            {
                Some(record) if record.active => {}
                Some(_) => return Err(ChainReason::TeamMemberDisabled),
                None => return Err(ChainReason::TeamMemberMissing),
            }
        }
    }

    if let Some(team) = team {
        if !team.active {
            return Err(ChainReason::TeamDisabled);
        }
    }
    if let Some(project) = &subject_facts.project {
        if !project.active {
            return Err(ChainReason::ProjectDisabled);
        }
    }
    if let Some(agent) = &subject_facts.agent {
        if !agent.active || agent.stop_switch.unwrap_or(false) {
            return Err(ChainReason::AgentDisabled);
        }
    }
    if !organization.active {
        return Err(ChainReason::OrganizationDisabled);
    }

    let (subject_id, subject_type) = if let Some(user_ref) = &key.user_ref {
        (user_ref.clone(), SubjectKind::Person)
    } else if let Some(agent_ref) = &key.agent_ref {
        (agent_ref.clone(), SubjectKind::Agent)
    } else {
        (key.team_ref.clone().unwrap_or_default(), SubjectKind::Team)
    };
    // #280：归属类别五选一，顺序与页面/对话密钥列表的 key_type_of 一致。
    let key_type = if service_account {
        KeyType::ServiceAccount
    } else if key.agent_ref.is_some() {
        KeyType::Agent
    } else if key.team_ref.is_some() && key.user_ref.is_none() {
        KeyType::Team
    } else if key.team_ref.is_some() {
        KeyType::TeamMember
    } else {
        KeyType::Personal
    };
    Ok(ResolvedKey {
        key: VirtualKey {
            id: key.id,
            tenant: key.tenant,
            active: key.active,
            default_project_ref: key.default_project_ref,
            default_application_ref: key.default_application_ref,
            default_tool_ref: key.default_tool_ref,
            model_allowlist: key.model_allowlist_raw,
        },
        subject: Subject {
            id: subject_id,
            tenant: tenant.clone(),
            subject_type,
            organization_ref: organization.id.clone(),
            active: true,
        },
        organization: Organization {
            id: organization.id.clone(),
            tenant: organization.tenant.clone(),
            org_type: org_kind,
            active: organization.active,
        },
        user_ref: key.user_ref.clone(),
        team_ref: key.team_ref.clone(),
        project_ref: key.project_ref.clone(),
        agent_ref: key.agent_ref.clone(),
        key_type,
        organization_model_limit: organization.model_limit_raw.clone(),
        team_model_limit: team.and_then(|team| team.model_limit_raw.clone()),
        project_model_limit: subject_facts
            .project
            .as_ref()
            .and_then(|project| project.model_limit_raw.clone()),
    })
}

// ─── resolver ────────────────────────────────────────────────────────────────

pub type ResolveFuture<'a> =
    Pin<Box<dyn Future<Output = Result<Option<ResolvedKey>, IdentityError>> + Send + 'a>>;

/// 虚拟 key 解析器。入口只依赖这个 trait，将来换存储不动入口。
///
/// 用 boxed future 表达异步：这样 trait 对象可用（`Arc<dyn VirtualKeyResolver>`），
/// 又不需要引入 `async-trait` 依赖。
pub trait VirtualKeyResolver: Send + Sync {
    /// 解析一把出示的 key（明文字节）。
    ///
    /// `Ok(None)` 只表示「存储里没有这把 key」；key 存在但身份链不成立是 `Err`。
    fn resolve<'a>(&'a self, presented: &'a [u8]) -> ResolveFuture<'a>;
}

/// 解析器实现：一次逻辑读 → 判定哪一段缺 → 常量时间复核 → 链校验。
pub struct KeyResolver<S> {
    store: S,
}

impl<S: KeyStore> KeyResolver<S> {
    pub fn new(store: S) -> Self {
        Self { store }
    }
}

impl<S: KeyStore> VirtualKeyResolver for KeyResolver<S> {
    fn resolve<'a>(&'a self, presented: &'a [u8]) -> ResolveFuture<'a> {
        Box::pin(async move {
            let digest = query_digest(presented);
            let facts = self
                .store
                .load(&digest)
                .await
                .map_err(|_| IdentityError::StoreUnavailable)?;
            let Some(key) = facts.key.clone() else {
                return Ok(None);
            };
            // 命中后再做一次常量时间复核：存储侧的匹配不是常量时间路径。
            if key
                .query_digest
                .as_bytes()
                .ct_eq(digest.as_bytes())
                .unwrap_u8()
                != 1
            {
                return Ok(None);
            }
            // 时钟只在这里取一次；`validate_chain` 是纯函数，单测里可以钉死「现在」。
            let now_unix = crate::time::unix_now();
            validate_chain(key, facts, now_unix)
                .map(Some)
                .map_err(IdentityError::ChainBroken)
        })
    }
}

#[cfg(test)]
mod tests {
    use super::port::{
        AgentFact, IdentityFacts, KeyFacts, OrgMembershipFact, OrganizationFact, ProjectFact,
        StoreFuture, SubjectFacts, TeamFact, TeamMembershipFact, UserFact,
    };
    use super::*;

    // ─── query_digest ───

    #[test]
    fn key_hash_matches_sha256_test_vector() {
        assert_eq!(
            query_digest(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
    }

    #[test]
    fn key_hash_is_64_lowercase_hex_and_input_sensitive() {
        let a = query_digest(b"key-one");
        let b = query_digest(b"key-two");
        assert_eq!(a.len(), 64);
        assert!(a
            .chars()
            .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase()));
        assert_ne!(a, b);
        assert_eq!(a, query_digest(b"key-one"), "同输入必须同哈希");
    }

    // ─── kind 解析 ───

    #[test]
    fn kind_parsing_accepts_only_known_values() {
        assert_eq!(OrgKind::parse("internal"), Some(OrgKind::Internal));
        assert_eq!(OrgKind::parse("external"), Some(OrgKind::External));
        assert_eq!(OrgKind::parse("partner"), None);
    }

    // ─── 链校验 ───

    /// 链校验用例里随便取的一个「现在」（2023-11-14），与到期无关的用例都传它。
    const NOW: i64 = 1_700_000_000;

    fn org_fact() -> OrganizationFact {
        OrganizationFact {
            id: "o1".into(),
            tenant: "t1".into(),
            org_type_raw: "internal".into(),
            active: true,
            model_limit_raw: None,
        }
    }

    const EXPIRY_UTC: &str = "2999-12-31T23:59:59Z";
    const EXPIRY_UNIX: i64 = 32_503_679_999;

    // ─── keys v7 新模型（LiteLLM 归属）链校验 ───

    fn key_expiring_at(expires_at: &str) -> KeyFacts {
        let mut key = lite_key();
        key.expiry_raw = Some(expires_at.into());
        key
    }

    fn lite_key() -> KeyFacts {
        KeyFacts {
            id: "k1".into(),
            tenant: "t1".into(),
            query_digest: query_digest(b"plain"),
            active: true,
            banned: None,
            expiry_raw: None,
            model_allowlist_raw: None,
            default_project_ref: None,
            default_application_ref: None,
            default_tool_ref: None,
            user_ref: Some("u1".into()),
            organization_ref: Some("o1".into()),
            team_ref: None,
            project_ref: None,
            agent_ref: None,
            service_account: None,
        }
    }

    fn lite_user() -> UserFact {
        UserFact {
            id: "u1".into(),
            tenant: "t1".into(),
            active: true,
            account_state_raw: "active".into(),
        }
    }

    fn lite_team() -> TeamFact {
        TeamFact {
            id: "tm1".into(),
            tenant: "t1".into(),
            organization_ref: Some("o1".into()),
            active: true,
            model_limit_raw: None,
        }
    }

    fn lite_project() -> ProjectFact {
        ProjectFact {
            id: "p1".into(),
            tenant: "t1".into(),
            team_ref: Some("tm1".into()),
            active: true,
            model_limit_raw: None,
        }
    }

    fn lite_agent() -> AgentFact {
        AgentFact {
            id: "a1".into(),
            tenant: "t1".into(),
            active: true,
            stop_switch: None,
        }
    }

    fn lite_subject() -> SubjectFacts {
        SubjectFacts {
            user: Some(lite_user()),
            team: None,
            project: None,
            agent: None,
            org_membership_records: vec![OrgMembershipFact {
                organization_ref: "o1".into(),
                active: true,
            }],
            team_membership_records: Vec::new(),
        }
    }

    /// 个人密钥的完整新模型事实：用户 u1 + 候选组织 o1 + 组织成员关系记录。
    fn lite_facts() -> IdentityFacts {
        IdentityFacts {
            key: Some(lite_key()),
            subject: Some(lite_subject()),
            candidate_organizations: vec![org_fact()],
        }
    }

    fn validate_lite(
        key: KeyFacts,
        facts: IdentityFacts,
        now: i64,
    ) -> Result<ResolvedKey, ChainReason> {
        validate_chain(key, facts, now)
    }

    #[test]
    fn validate_chain_accepts_personal_team_service_account_and_agent_keys() {
        // 个人密钥：user_ref + organization_ref。
        let resolved = validate_lite(lite_key(), lite_facts(), NOW).unwrap();
        assert_eq!(resolved.subject.id, "u1");
        assert_eq!(resolved.subject.subject_type, SubjectKind::Person);
        assert_eq!(resolved.organization.id, "o1");
        assert_eq!(resolved.user_ref.as_deref(), Some("u1"));
        assert_eq!(resolved.team_ref, None);

        // 团队成员密钥：user_ref + team_ref + 两条成员关系。
        let mut key = lite_key();
        key.team_ref = Some("tm1".into());
        let mut facts = lite_facts();
        {
            let subject = facts.subject.as_mut().unwrap();
            subject.team = Some(lite_team());
            subject.team_membership_records = vec![TeamMembershipFact {
                team_ref: "tm1".into(),
                active: true,
            }];
        }
        let resolved = validate_lite(key, facts, NOW).unwrap();
        assert_eq!(resolved.subject.id, "u1");
        assert_eq!(resolved.subject.subject_type, SubjectKind::Person);

        // 团队密钥：user_ref 为空，归属从团队组织继承。
        let mut key = lite_key();
        key.user_ref = None;
        key.organization_ref = None;
        key.team_ref = Some("tm1".into());
        let mut facts = lite_facts();
        {
            let subject = facts.subject.as_mut().unwrap();
            subject.team = Some(lite_team());
            subject.user = None;
            subject.org_membership_records.clear();
        }
        let resolved = validate_lite(key.clone(), facts.clone(), NOW).unwrap();
        assert_eq!(resolved.subject.id, "tm1");
        assert_eq!(resolved.subject.subject_type, SubjectKind::Team);
        assert_eq!(resolved.organization.id, "o1");
        assert_eq!(resolved.team_ref.as_deref(), Some("tm1"));
        assert_eq!(resolved.user_ref, None);

        // 服务账号：团队密钥 + service_account 标记。
        let mut service = key.clone();
        service.service_account = Some(true);
        let resolved = validate_lite(service, facts, NOW).unwrap();
        assert_eq!(resolved.subject.subject_type, SubjectKind::Team);

        // Agent 密钥：agent_ref + organization_ref，主体取 Agent。
        let mut key = lite_key();
        key.user_ref = None;
        key.agent_ref = Some("a1".into());
        let mut facts = lite_facts();
        {
            let subject = facts.subject.as_mut().unwrap();
            subject.user = None;
            subject.org_membership_records.clear();
            subject.agent = Some(lite_agent());
        }
        let resolved = validate_lite(key, facts, NOW).unwrap();
        assert_eq!(resolved.subject.id, "a1");
        assert_eq!(resolved.subject.subject_type, SubjectKind::Agent);
        assert_eq!(resolved.agent_ref.as_deref(), Some("a1"));
    }

    #[test]
    fn validate_chain_rejects_each_broken_link() {
        // key 自己的状态优先。
        let mut key = lite_key();
        key.active = false;
        assert_eq!(
            validate_lite(key, lite_facts(), NOW).unwrap_err(),
            ChainReason::KeyDisabled
        );
        let mut key = lite_key();
        key.expiry_raw = Some(EXPIRY_UTC.into());
        assert_eq!(
            validate_lite(key, lite_facts(), EXPIRY_UNIX).unwrap_err(),
            ChainReason::KeyExpired
        );
        let mut key = lite_key();
        key.expiry_raw = Some("not-a-timestamp".into());
        assert_eq!(
            validate_lite(key, lite_facts(), NOW).unwrap_err(),
            ChainReason::KeyExpiryInvalid
        );

        // 服务账号必须无主人且有团队。
        let mut key = lite_key();
        key.service_account = Some(true);
        assert_eq!(
            validate_lite(key, lite_facts(), NOW).unwrap_err(),
            ChainReason::ServiceAccountInvalid
        );
        let mut key = lite_key();
        key.user_ref = None;
        key.service_account = Some(true);
        assert_eq!(
            validate_lite(key, lite_facts(), NOW).unwrap_err(),
            ChainReason::ServiceAccountInvalid
        );

        // 没有任何归属。
        let mut key = lite_key();
        key.user_ref = None;
        key.organization_ref = None;
        assert_eq!(
            validate_lite(key, lite_facts(), NOW).unwrap_err(),
            ChainReason::KeyOwnerMissing
        );

        // 团队/项目/Agent 缺失或不一致。
        let mut key = lite_key();
        key.team_ref = Some("tm1".into());
        assert_eq!(
            validate_lite(key.clone(), lite_facts(), NOW).unwrap_err(),
            ChainReason::TeamMissing
        );
        let mut facts = lite_facts();
        facts.subject.as_mut().unwrap().team = Some(lite_team());
        let mut project_key = key.clone();
        project_key.project_ref = Some("p1".into());
        assert_eq!(
            validate_lite(project_key.clone(), facts.clone(), NOW).unwrap_err(),
            ChainReason::ProjectMissing
        );
        let mut facts_with_project = facts.clone();
        facts_with_project.subject.as_mut().unwrap().project = Some(lite_project());
        let mut wrong_project = facts_with_project
            .subject
            .as_ref()
            .unwrap()
            .project
            .clone()
            .unwrap();
        wrong_project.team_ref = Some("other".into());
        let mut wrong_facts = facts_with_project.clone();
        wrong_facts.subject.as_mut().unwrap().project = Some(wrong_project);
        assert_eq!(
            validate_lite(project_key.clone(), wrong_facts, NOW).unwrap_err(),
            ChainReason::ProjectTeamMismatch
        );
        let mut no_team = lite_key();
        no_team.project_ref = Some("p1".into());
        let mut facts_project_only = lite_facts();
        facts_project_only.subject.as_mut().unwrap().project = Some(lite_project());
        assert_eq!(
            validate_lite(no_team, facts_project_only, NOW).unwrap_err(),
            ChainReason::ProjectTeamMismatch
        );
        let mut agent_key = lite_key();
        agent_key.user_ref = None;
        agent_key.agent_ref = Some("a1".into());
        let mut facts_no_agent = lite_facts();
        {
            let subject = facts_no_agent.subject.as_mut().unwrap();
            subject.user = None;
            subject.org_membership_records.clear();
        }
        assert_eq!(
            validate_lite(agent_key.clone(), facts_no_agent.clone(), NOW).unwrap_err(),
            ChainReason::AgentMissing
        );
        facts_no_agent.subject.as_mut().unwrap().agent = Some(lite_agent());

        // 组织：团队组织与显式组织冲突、有效组织缺失、组织缺行。
        let mut conflict_team = lite_team();
        conflict_team.organization_ref = Some("o2".into());
        let mut facts_conflict = facts_with_project.clone();
        facts_conflict.subject.as_mut().unwrap().team = Some(conflict_team);
        assert_eq!(
            validate_lite(project_key.clone(), facts_conflict, NOW).unwrap_err(),
            ChainReason::OrganizationTeamMismatch
        );
        let mut no_org = lite_key();
        no_org.organization_ref = None;
        let mut facts_no_org = lite_facts();
        {
            let subject = facts_no_org.subject.as_mut().unwrap();
            subject.team = Some(lite_team());
            subject.team.as_mut().unwrap().organization_ref = None;
        }
        assert_eq!(
            validate_lite(no_org, facts_no_org, NOW).unwrap_err(),
            ChainReason::OrganizationMissing
        );

        // 用户：缺行、禁用、状态 disabled。
        let mut facts = lite_facts();
        facts.subject.as_mut().unwrap().user = None;
        assert_eq!(
            validate_lite(lite_key(), facts, NOW).unwrap_err(),
            ChainReason::UserMissing
        );
        let mut facts = lite_facts();
        facts
            .subject
            .as_mut()
            .unwrap()
            .user
            .as_mut()
            .unwrap()
            .active = false;
        assert_eq!(
            validate_lite(lite_key(), facts, NOW).unwrap_err(),
            ChainReason::UserDisabled
        );
        let mut facts = lite_facts();
        facts
            .subject
            .as_mut()
            .unwrap()
            .user
            .as_mut()
            .unwrap()
            .account_state_raw = "disabled".into();
        assert_eq!(
            validate_lite(lite_key(), facts, NOW).unwrap_err(),
            ChainReason::UserDisabled
        );

        // 用户成员关系：组织、团队。
        let mut facts = lite_facts();
        facts
            .subject
            .as_mut()
            .unwrap()
            .org_membership_records
            .clear();
        assert_eq!(
            validate_lite(lite_key(), facts, NOW).unwrap_err(),
            ChainReason::OrgMemberMissing
        );
        let mut facts = lite_facts();
        facts.subject.as_mut().unwrap().org_membership_records[0].active = false;
        assert_eq!(
            validate_lite(lite_key(), facts, NOW).unwrap_err(),
            ChainReason::OrgMemberDisabled
        );
        let mut team_key = lite_key();
        team_key.team_ref = Some("tm1".into());
        let mut facts = lite_facts();
        facts.subject.as_mut().unwrap().team = Some(lite_team());
        assert_eq!(
            validate_lite(team_key.clone(), facts.clone(), NOW).unwrap_err(),
            ChainReason::TeamMemberMissing
        );
        facts
            .subject
            .as_mut()
            .unwrap()
            .team_membership_records
            .push(TeamMembershipFact {
                team_ref: "tm1".into(),
                active: false,
            });
        assert_eq!(
            validate_lite(team_key.clone(), facts, NOW).unwrap_err(),
            ChainReason::TeamMemberDisabled
        );

        // 启用标志：团队、项目、Agent、组织。
        let mut facts = lite_facts();
        {
            let subject = facts.subject.as_mut().unwrap();
            subject.team = Some(lite_team());
            subject.team_membership_records = vec![TeamMembershipFact {
                team_ref: "tm1".into(),
                active: true,
            }];
            subject.team.as_mut().unwrap().active = false;
        }
        assert_eq!(
            validate_lite(team_key.clone(), facts, NOW).unwrap_err(),
            ChainReason::TeamDisabled
        );
        let mut facts = lite_facts();
        {
            let subject = facts.subject.as_mut().unwrap();
            subject.team = Some(lite_team());
            subject.team_membership_records = vec![TeamMembershipFact {
                team_ref: "tm1".into(),
                active: true,
            }];
            subject.project = Some(lite_project());
            subject.project.as_mut().unwrap().active = false;
        }
        let mut key = team_key.clone();
        key.project_ref = Some("p1".into());
        assert_eq!(
            validate_lite(key, facts, NOW).unwrap_err(),
            ChainReason::ProjectDisabled
        );
        let mut facts = facts_no_agent;
        facts
            .subject
            .as_mut()
            .unwrap()
            .agent
            .as_mut()
            .unwrap()
            .active = false;
        assert_eq!(
            validate_lite(agent_key.clone(), facts, NOW).unwrap_err(),
            ChainReason::AgentDisabled
        );
        let mut facts = lite_facts();
        {
            let subject = facts.subject.as_mut().unwrap();
            subject.user = None;
            subject.org_membership_records.clear();
            subject.agent = Some(lite_agent());
            subject.agent.as_mut().unwrap().stop_switch = Some(true);
        }
        let mut agent_key = lite_key();
        agent_key.user_ref = None;
        agent_key.agent_ref = Some("a1".into());
        assert_eq!(
            validate_lite(agent_key, facts, NOW).unwrap_err(),
            ChainReason::AgentDisabled
        );
        let mut facts = lite_facts();
        facts.candidate_organizations[0].active = false;
        assert_eq!(
            validate_lite(lite_key(), facts, NOW).unwrap_err(),
            ChainReason::OrganizationDisabled
        );
    }

    #[test]
    fn validate_chain_rejects_service_account_with_agent() {
        // #281 确认 A：服务账号只能归团队（可带项目），不能同时带 Agent。
        let mut key = lite_key();
        key.user_ref = None;
        key.team_ref = Some("tm1".into());
        key.agent_ref = Some("a1".into());
        key.service_account = Some(true);
        let mut facts = lite_facts();
        {
            let subject = facts.subject.as_mut().unwrap();
            subject.user = None;
            subject.org_membership_records.clear();
            subject.team = Some(lite_team());
            subject.agent = Some(lite_agent());
        }
        assert_eq!(
            validate_lite(key, facts, NOW).unwrap_err(),
            ChainReason::ServiceAccountInvalid
        );
    }

    #[test]
    fn validate_chain_rejects_unknown_organization_kind() {
        for kind in ["Internal", "partner", ""] {
            let mut facts = lite_facts();
            facts.candidate_organizations[0].org_type_raw = kind.into();
            assert_eq!(
                validate_lite(lite_key(), facts, NOW).unwrap_err(),
                ChainReason::OrganizationKindInvalid,
                "kind={kind:?}"
            );
        }
    }

    #[test]
    fn validate_chain_checks_tenant_across_every_row() {
        let mut facts = lite_facts();
        facts.candidate_organizations[0].tenant = "t2".into();
        assert_eq!(
            validate_lite(lite_key(), facts, NOW).unwrap_err(),
            ChainReason::TenantMismatch
        );
        let mut facts = lite_facts();
        facts
            .subject
            .as_mut()
            .unwrap()
            .user
            .as_mut()
            .unwrap()
            .tenant = "t2".into();
        assert_eq!(
            validate_lite(lite_key(), facts, NOW).unwrap_err(),
            ChainReason::TenantMismatch
        );

        // 团队、项目、Agent 同理。
        let mut key = lite_key();
        key.team_ref = Some("tm1".into());
        key.project_ref = Some("p1".into());
        let mut facts = lite_facts();
        {
            let subject = facts.subject.as_mut().unwrap();
            subject.team = Some(lite_team());
            subject.team_membership_records = vec![TeamMembershipFact {
                team_ref: "tm1".into(),
                active: true,
            }];
            subject.project = Some(lite_project());
            subject.team.as_mut().unwrap().tenant = "t2".into();
        }
        assert_eq!(
            validate_lite(key.clone(), facts.clone(), NOW).unwrap_err(),
            ChainReason::TenantMismatch
        );
        let mut facts = lite_facts();
        {
            let subject = facts.subject.as_mut().unwrap();
            subject.team = Some(lite_team());
            subject.team_membership_records = vec![TeamMembershipFact {
                team_ref: "tm1".into(),
                active: true,
            }];
            subject.project = Some(lite_project());
            subject.project.as_mut().unwrap().tenant = "t2".into();
        }
        assert_eq!(
            validate_lite(key, facts, NOW).unwrap_err(),
            ChainReason::TenantMismatch
        );
        let mut agent_key = lite_key();
        agent_key.user_ref = None;
        agent_key.agent_ref = Some("a1".into());
        let mut facts = lite_facts();
        {
            let subject = facts.subject.as_mut().unwrap();
            subject.user = None;
            subject.org_membership_records.clear();
            subject.agent = Some(lite_agent());
            subject.agent.as_mut().unwrap().tenant = "t2".into();
        }
        assert_eq!(
            validate_lite(agent_key, facts, NOW).unwrap_err(),
            ChainReason::TenantMismatch
        );
    }

    // ─── resolver（内存假存储：实现端口的一次逻辑读）───

    #[derive(Default)]
    struct FakeStore {
        facts: IdentityFacts,
        fail: bool,
    }

    impl FakeStore {
        fn healthy() -> Self {
            Self {
                facts: lite_facts(),
                fail: false,
            }
        }
    }

    impl KeyStore for FakeStore {
        fn load<'a>(&'a self, _query_digest: &'a str) -> StoreFuture<'a, IdentityFacts> {
            Box::pin(async move {
                if self.fail {
                    return Err(StoreUnavailable);
                }
                Ok(self.facts.clone())
            })
        }
    }

    #[tokio::test]
    async fn resolver_returns_full_identity_for_a_valid_key() {
        let resolver = KeyResolver::new(FakeStore::healthy());
        let resolved = resolver.resolve(b"plain").await.unwrap().unwrap();
        assert_eq!(resolved.key.id, "k1");
        assert_eq!(resolved.subject.id, "u1");
        assert_eq!(resolved.organization.id, "o1");
    }

    #[tokio::test]
    async fn resolver_returns_none_when_key_is_absent() {
        let mut store = FakeStore::healthy();
        store.facts.key = None;
        let resolver = KeyResolver::new(store);
        assert_eq!(resolver.resolve(b"plain").await.unwrap(), None);
    }

    #[tokio::test]
    async fn resolver_returns_none_when_stored_hash_differs() {
        let mut store = FakeStore::healthy();
        // 存储返回的密钥段摘要与查询用的摘要不一致：常量时间复核必须拒绝。
        if let Some(key) = store.facts.key.as_mut() {
            key.query_digest = query_digest(b"someone-else");
        }
        let resolver = KeyResolver::new(store);
        assert_eq!(resolver.resolve(b"plain").await.unwrap(), None);
    }

    #[tokio::test]
    async fn resolver_fails_closed_when_organization_or_user_is_missing() {
        let mut no_user = FakeStore::healthy();
        no_user.facts.subject.as_mut().unwrap().user = None;
        no_user
            .facts
            .subject
            .as_mut()
            .unwrap()
            .org_membership_records
            .clear();
        let resolver = KeyResolver::new(no_user);
        assert_eq!(
            resolver.resolve(b"plain").await.unwrap_err(),
            IdentityError::ChainBroken(ChainReason::UserMissing)
        );

        let mut no_org = FakeStore::healthy();
        no_org.facts.candidate_organizations.clear();
        let resolver = KeyResolver::new(no_org);
        assert_eq!(
            resolver.resolve(b"plain").await.unwrap_err(),
            IdentityError::ChainBroken(ChainReason::OrganizationMissing)
        );
    }

    #[tokio::test]
    async fn resolver_fails_closed_for_an_expired_key_on_the_wall_clock() {
        // 解析器里取的是真实时钟；2000 年早就过了。到期判定经 resolve 真的走得到。
        let mut store = FakeStore::healthy();
        store.facts.key = Some(key_expiring_at("2000-01-01T00:00:00Z"));
        let resolver = KeyResolver::new(store);
        assert_eq!(
            resolver.resolve(b"plain").await.unwrap_err(),
            IdentityError::ChainBroken(ChainReason::KeyExpired)
        );
    }

    #[tokio::test]
    async fn resolver_reports_store_unavailable() {
        let mut store = FakeStore::healthy();
        store.fail = true;
        let resolver = KeyResolver::new(store);
        assert_eq!(
            resolver.resolve(b"plain").await.unwrap_err(),
            IdentityError::StoreUnavailable
        );
    }

    #[test]
    fn failure_reasons_are_stable_strings() {
        assert_eq!(IdentityFailure::UnknownKey.reason(), "unknown_key");
        assert_eq!(
            IdentityFailure::ChainBroken(ChainReason::TenantMismatch).reason(),
            "tenant_mismatch"
        );
        assert_eq!(
            IdentityFailure::ChainBroken(ChainReason::UserMissing).reason(),
            "user_missing"
        );
        assert_eq!(
            IdentityFailure::ChainBroken(ChainReason::OrganizationMissing).reason(),
            "organization_missing"
        );
        assert_eq!(
            IdentityFailure::StoreUnavailable.reason(),
            "store_unavailable"
        );
        assert_eq!(
            IdentityFailure::Malformed.reason(),
            "malformed_authorization"
        );
        assert_eq!(
            IdentityFailure::ChainBroken(ChainReason::KeyExpired).reason(),
            "key_expired"
        );
        assert_eq!(
            IdentityFailure::ChainBroken(ChainReason::KeyExpiryInvalid).reason(),
            "key_expiry_invalid"
        );
        for (reason, expected) in [
            (ChainReason::KeyOwnerMissing, "key_owner_missing"),
            (
                ChainReason::ServiceAccountInvalid,
                "service_account_invalid",
            ),
            (ChainReason::UserMissing, "user_missing"),
            (ChainReason::UserDisabled, "user_disabled"),
            (ChainReason::OrgMemberMissing, "org_member_missing"),
            (ChainReason::OrgMemberDisabled, "org_member_disabled"),
            (ChainReason::TeamMissing, "team_missing"),
            (ChainReason::TeamDisabled, "team_disabled"),
            (ChainReason::TeamMemberMissing, "team_member_missing"),
            (ChainReason::TeamMemberDisabled, "team_member_disabled"),
            (ChainReason::ProjectMissing, "project_missing"),
            (ChainReason::ProjectDisabled, "project_disabled"),
            (ChainReason::ProjectTeamMismatch, "project_team_mismatch"),
            (ChainReason::AgentMissing, "agent_missing"),
            (ChainReason::AgentDisabled, "agent_disabled"),
            (
                ChainReason::OrganizationTeamMismatch,
                "organization_team_mismatch",
            ),
        ] {
            assert_eq!(IdentityFailure::ChainBroken(reason).reason(), expected);
        }
    }
}

#[cfg(test)]
mod store_adapter_contract_285_tests;
#[cfg(test)]
mod store_config_descriptor_286_tests;
#[cfg(test)]
mod test_support;
#[cfg(test)]
mod tests_284;
