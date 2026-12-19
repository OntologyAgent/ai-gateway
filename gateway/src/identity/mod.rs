//! 主题1 身份解析的**语义层**：把调用端出示的 API Key 解析成完整的
//! `VirtualKey → Subject → Organization`，任何一环不成立即失败关闭。
//!
//! 分层（依赖单向）：
//!   key_hash → model → error → validate_chain → resolver
//! 存储在端口（`port.rs`）后面；具体存储实现是适配器（`store_sqlite.rs`，将来还会有别的）。
//! 本文件**不依赖任何存储库**，只认端口。
//!
//! 不变量：
//! - 库里只存 key 的 SHA-256 哈希；明文与哈希都不进日志、不进响应体、不进错误信息；
//! - 解析器一次返回完整身份链，不返回孤立 key；
//! - key 不存在 → `Ok(None)`；key 存在但链不成立 → `Err(ChainBroken)`；两者都失败关闭；
//! - 带到期时间的 key 到点即不通过，恰好等于到期时刻也算过期；到期值读不出来同样不通过。

mod port;
pub(crate) mod store_sqlite;

use std::future::Future;
use std::pin::Pin;

use sha2::{Digest, Sha256};
use subtle::ConstantTimeEq;

use port::{IdentityRows, KeyStore, OrganizationRow, StoreUnavailable, SubjectRow, VirtualKeyRow};

// ─── key_hash ────────────────────────────────────────────────────────────────

/// 出示的 key → 64 位小写十六进制 SHA-256。
///
/// 存储里的哈希列存的就是这个值；端口按它做一次逻辑读，明文不落库。
pub fn key_hash(presented: &[u8]) -> String {
    let digest = Sha256::digest(presented);
    let mut out = String::with_capacity(digest.len() * 2);
    for byte in digest {
        out.push(char::from_digit(u32::from(byte >> 4), 16).expect("nibble is a hex digit"));
        out.push(char::from_digit(u32::from(byte & 0x0f), 16).expect("nibble is a hex digit"));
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

impl SubjectKind {
    /// 存储里的字符串 → 枚举。非法值返回 `None`，由调用方按链不完整处理。
    pub fn parse(raw: &str) -> Option<Self> {
        match raw {
            "person" => Some(Self::Person),
            "agent" => Some(Self::Agent),
            _ => None,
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

/// 解析后的虚拟 key。**不带哈希**：哈希只用于查询与常量时间复核，不随身份流转。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VirtualKey {
    pub id: String,
    pub tenant_id: String,
    pub subject_id: String,
    pub enabled: bool,
    /// 可选默认归属；调用端合法非空值可按用量主题的规则覆盖。
    /// 语义层不知道「列是否存在」——缺列由适配器映射为 `None`。
    pub default_project_id: Option<String>,
    pub default_application_id: Option<String>,
    pub default_tool_id: Option<String>,
    /// 密钥级模型可见性（M4.7）：空格分隔的模型组名单；None / 空 = 不限。
    pub allowed_models: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Subject {
    pub id: String,
    pub tenant_id: String,
    pub kind: SubjectKind,
    pub org_id: String,
    pub enabled: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Organization {
    pub id: String,
    pub tenant_id: String,
    pub kind: OrgKind,
    pub enabled: bool,
}

/// 一次解析的完整结果。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ResolvedKey {
    pub key: VirtualKey,
    pub subject: Subject,
    pub organization: Organization,
    /// keys v7 新模型归属（用量落库的新维度）：旧模型下 user/agent 从 subject 推导，team/project 为空。
    pub user_id: Option<String>,
    pub team_id: Option<String>,
    pub project_id: Option<String>,
    pub agent_id: Option<String>,
}

// ─── error ───────────────────────────────────────────────────────────────────

/// 身份链不成立的原因。只用于日志与测试断言，不进响应体。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ChainReason {
    KeyDisabled,
    /// 到了到期时刻（`now >= expires_at`）。
    KeyExpired,
    /// 库里的到期时间读不出来（不是带时区的秒级 RFC 3339）。与「已过期」分得开：一个是正常到期，
    /// 一个是数据坏了；两者都失败关闭。
    KeyExpiryInvalid,
    SubjectMissing,
    SubjectDisabled,
    SubjectKindInvalid,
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
            Self::KeyExpired => "key_expired",
            Self::KeyExpiryInvalid => "key_expiry_invalid",
            Self::SubjectMissing => "subject_missing",
            Self::SubjectDisabled => "subject_disabled",
            Self::SubjectKindInvalid => "subject_kind_invalid",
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

impl From<StoreUnavailable> for IdentityError {
    fn from(_: StoreUnavailable) -> Self {
        Self::StoreUnavailable
    }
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

/// 三段原始数据 → 完整身份，或链不成立的原因。
///
/// 校验：key / Subject / Organization 都启用；两个 kind 合法；三者 tenant 相同。
/// 「Subject 或 Organization 根本不存在」由 resolver 在读取后判定，不在这里。
///
/// 纯函数：「现在」由调用方以 Unix 秒传入，这里不取时钟。
///
/// 判定顺序是 **已吊销 → 到期 → 主体 → 组织 → 租户**：先看 key 自己的两个状态，再看链。
/// 一把既过期又已吊销的 key 报「已吊销」。到期只在 key 带到期值时判——没有值（到期列不存在
/// 或为 `NULL`）就是永不过期，老库因此行为不变。
pub(crate) fn validate_chain(
    key: VirtualKeyRow,
    subject: SubjectRow,
    organization: OrganizationRow,
    now_unix: i64,
) -> Result<ResolvedKey, ChainReason> {
    if !key.enabled {
        return Err(ChainReason::KeyDisabled);
    }
    if let Some(expires_at) = key.expires_at.as_deref() {
        // 读不出来按不通过处理，原因与「已过期」分开。
        let expires_unix =
            crate::time::unix_from_rfc3339(expires_at).ok_or(ChainReason::KeyExpiryInvalid)?;
        if now_unix >= expires_unix {
            return Err(ChainReason::KeyExpired);
        }
    }
    if !subject.enabled {
        return Err(ChainReason::SubjectDisabled);
    }
    if !organization.enabled {
        return Err(ChainReason::OrganizationDisabled);
    }
    let subject_kind = SubjectKind::parse(&subject.kind).ok_or(ChainReason::SubjectKindInvalid)?;
    let org_kind =
        OrgKind::parse(&organization.kind).ok_or(ChainReason::OrganizationKindInvalid)?;
    if key.tenant_id != subject.tenant_id || subject.tenant_id != organization.tenant_id {
        return Err(ChainReason::TenantMismatch);
    }
    let (user_id, agent_id) = match subject_kind {
        SubjectKind::Person => (Some(subject.id.clone()), None),
        SubjectKind::Agent => (None, Some(subject.id.clone())),
        SubjectKind::Team => (None, None),
    };
    Ok(ResolvedKey {
        key: VirtualKey {
            id: key.id,
            tenant_id: key.tenant_id,
            subject_id: key.subject_id,
            enabled: key.enabled,
            default_project_id: key.default_project_id,
            default_application_id: key.default_application_id,
            default_tool_id: key.default_tool_id,
            allowed_models: key.allowed_models,
        },
        subject: Subject {
            id: subject.id,
            tenant_id: subject.tenant_id,
            kind: subject_kind,
            org_id: subject.org_id,
            enabled: subject.enabled,
        },
        organization: Organization {
            id: organization.id,
            tenant_id: organization.tenant_id,
            kind: org_kind,
            enabled: organization.enabled,
        },
        user_id,
        team_id: None,
        project_id: None,
        agent_id,
    })
}

/// keys v7 新模型的链校验（纯函数）：按 LiteLLM 归属规则把 key 的 user / team / project /
/// agent / organization 绑定逐项校验，任何一环缺失、停用或不一致都失败关闭。
///
/// 判定顺序：key 状态（已吊销 → 到期）→ 服务账号形状 → 归属存在性 → 团队/项目一致性 →
/// Agent 存在性 → 组织一致性 → 租户一致 → 用户启用 → 成员关系 → 团队/项目/Agent/组织启用。
pub(crate) fn validate_chain_lite(
    key: VirtualKeyRow,
    rows: IdentityRows,
    now_unix: i64,
) -> Result<ResolvedKey, ChainReason> {
    if !key.enabled {
        return Err(ChainReason::KeyDisabled);
    }
    if let Some(expires_at) = key.expires_at.as_deref() {
        let expires_unix =
            crate::time::unix_from_rfc3339(expires_at).ok_or(ChainReason::KeyExpiryInvalid)?;
        if now_unix >= expires_unix {
            return Err(ChainReason::KeyExpired);
        }
    }
    if key.is_service_account && (key.user_id.is_some() || key.team_id.is_none()) {
        return Err(ChainReason::ServiceAccountInvalid);
    }
    if key.user_id.is_none() && key.team_id.is_none() && key.agent_id.is_none() {
        return Err(ChainReason::KeyOwnerMissing);
    }
    if key.team_id.is_some() && rows.team.is_none() {
        return Err(ChainReason::TeamMissing);
    }
    if key.project_id.is_some() {
        let project = rows.project.as_ref().ok_or(ChainReason::ProjectMissing)?;
        let Some(key_team) = key.team_id.as_deref() else {
            return Err(ChainReason::ProjectTeamMismatch);
        };
        if project.team_id.as_deref() != Some(key_team) {
            return Err(ChainReason::ProjectTeamMismatch);
        }
    }
    if key.agent_id.is_some() && rows.agent.is_none() {
        return Err(ChainReason::AgentMissing);
    }

    let key_org = key.organization_id.as_deref();
    let team_org = rows
        .team
        .as_ref()
        .and_then(|team| team.organization_id.as_deref());
    if let (Some(left), Some(right)) = (key_org, team_org) {
        if left != right {
            return Err(ChainReason::OrganizationTeamMismatch);
        }
    }
    let effective_org = key_org
        .or(team_org)
        .ok_or(ChainReason::OrganizationMissing)?;
    let organization = rows
        .organization
        .as_ref()
        .ok_or(ChainReason::OrganizationMissing)?;
    if organization.id != effective_org {
        return Err(ChainReason::OrganizationMissing);
    }
    let org_kind =
        OrgKind::parse(&organization.kind).ok_or(ChainReason::OrganizationKindInvalid)?;

    let tenant = key.tenant_id.clone();
    if organization.tenant_id != tenant {
        return Err(ChainReason::TenantMismatch);
    }
    if let Some(team) = &rows.team {
        if team.tenant_id != tenant {
            return Err(ChainReason::TenantMismatch);
        }
    }
    if let Some(project) = &rows.project {
        if project.tenant_id != tenant {
            return Err(ChainReason::TenantMismatch);
        }
    }
    if let Some(user) = &rows.user {
        if user.tenant_id != tenant {
            return Err(ChainReason::TenantMismatch);
        }
    }
    if let Some(agent) = &rows.agent {
        if agent.tenant_id != tenant {
            return Err(ChainReason::TenantMismatch);
        }
    }

    if key.user_id.is_some() {
        let user = rows.user.as_ref().ok_or(ChainReason::UserMissing)?;
        if !user.enabled || user.status == "disabled" {
            return Err(ChainReason::UserDisabled);
        }
        match &rows.org_membership {
            Some(membership) if membership.enabled => {}
            Some(_) => return Err(ChainReason::OrgMemberDisabled),
            None => return Err(ChainReason::OrgMemberMissing),
        }
        if key.team_id.is_some() {
            match &rows.team_membership {
                Some(membership) if membership.enabled => {}
                Some(_) => return Err(ChainReason::TeamMemberDisabled),
                None => return Err(ChainReason::TeamMemberMissing),
            }
        }
    }

    if let Some(team) = &rows.team {
        if !team.enabled {
            return Err(ChainReason::TeamDisabled);
        }
    }
    if let Some(project) = &rows.project {
        if !project.enabled {
            return Err(ChainReason::ProjectDisabled);
        }
    }
    if let Some(agent) = &rows.agent {
        if !agent.enabled || agent.kill_switch {
            return Err(ChainReason::AgentDisabled);
        }
    }
    if !organization.enabled {
        return Err(ChainReason::OrganizationDisabled);
    }

    let (subject_id, subject_kind) = if let Some(user_id) = &key.user_id {
        (user_id.clone(), SubjectKind::Person)
    } else if let Some(agent_id) = &key.agent_id {
        (agent_id.clone(), SubjectKind::Agent)
    } else {
        (key.team_id.clone().unwrap_or_default(), SubjectKind::Team)
    };
    Ok(ResolvedKey {
        key: VirtualKey {
            id: key.id,
            tenant_id: key.tenant_id,
            subject_id: key.subject_id,
            enabled: key.enabled,
            default_project_id: key.default_project_id,
            default_application_id: key.default_application_id,
            default_tool_id: key.default_tool_id,
            allowed_models: key.allowed_models,
        },
        subject: Subject {
            id: subject_id,
            tenant_id: tenant.clone(),
            kind: subject_kind,
            org_id: organization.id.clone(),
            enabled: true,
        },
        organization: Organization {
            id: organization.id.clone(),
            tenant_id: organization.tenant_id.clone(),
            kind: org_kind,
            enabled: organization.enabled,
        },
        user_id: key.user_id.clone(),
        team_id: key.team_id.clone(),
        project_id: key.project_id.clone(),
        agent_id: key.agent_id.clone(),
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
            let hash = key_hash(presented);
            let rows = self.store.load(&hash).await?;
            let Some(key) = rows.key.clone() else {
                return Ok(None);
            };
            // 命中后再做一次常量时间复核：存储侧的匹配不是常量时间路径。
            if !bool::from(key.key_hash.as_bytes().ct_eq(hash.as_bytes())) {
                return Ok(None);
            }
            // 时钟只在这里取一次；`validate_chain*` 是纯函数，单测里可以钉死「现在」。
            let now_unix = crate::time::unix_now();
            if rows.ownership_model {
                validate_chain_lite(key, rows, now_unix)
                    .map(Some)
                    .map_err(IdentityError::ChainBroken)
            } else {
                let subject = rows
                    .subject
                    .ok_or(IdentityError::ChainBroken(ChainReason::SubjectMissing))?;
                let organization = rows
                    .organization
                    .ok_or(IdentityError::ChainBroken(ChainReason::OrganizationMissing))?;
                validate_chain(key, subject, organization, now_unix)
                    .map(Some)
                    .map_err(IdentityError::ChainBroken)
            }
        })
    }
}

#[cfg(test)]
mod tests {
    use super::port::{
        AgentRow, IdentityRows, MembershipRow, ProjectRow, StoreFuture, TeamRow, UserRow,
    };
    use super::*;

    // ─── key_hash ───

    #[test]
    fn key_hash_matches_sha256_test_vector() {
        assert_eq!(
            key_hash(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
    }

    #[test]
    fn key_hash_is_64_lowercase_hex_and_input_sensitive() {
        let a = key_hash(b"key-one");
        let b = key_hash(b"key-two");
        assert_eq!(a.len(), 64);
        assert!(a
            .chars()
            .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase()));
        assert_ne!(a, b);
        assert_eq!(a, key_hash(b"key-one"), "同输入必须同哈希");
    }

    // ─── kind 解析 ───

    #[test]
    fn kind_parsing_accepts_only_known_values() {
        assert_eq!(SubjectKind::parse("person"), Some(SubjectKind::Person));
        assert_eq!(SubjectKind::parse("agent"), Some(SubjectKind::Agent));
        assert_eq!(SubjectKind::parse("Person"), None);
        assert_eq!(SubjectKind::parse(""), None);
        assert_eq!(OrgKind::parse("internal"), Some(OrgKind::Internal));
        assert_eq!(OrgKind::parse("external"), Some(OrgKind::External));
        assert_eq!(OrgKind::parse("partner"), None);
    }

    // ─── 链校验 ───

    /// 链校验用例里随便取的一个「现在」（2023-11-14），与到期无关的用例都传它。
    const NOW: i64 = 1_700_000_000;

    fn key_row() -> VirtualKeyRow {
        VirtualKeyRow {
            id: "k1".into(),
            tenant_id: "t1".into(),
            subject_id: "u1".into(),
            key_hash: key_hash(b"plain"),
            enabled: true,
            default_project_id: None,
            default_application_id: None,
            default_tool_id: None,
            expires_at: None,
            allowed_models: None,
            user_id: None,
            organization_id: None,
            team_id: None,
            project_id: None,
            agent_id: None,
            is_service_account: false,
        }
    }

    fn subject_row() -> SubjectRow {
        SubjectRow {
            id: "u1".into(),
            tenant_id: "t1".into(),
            kind: "person".into(),
            org_id: "o1".into(),
            enabled: true,
        }
    }

    fn org_row() -> OrganizationRow {
        OrganizationRow {
            id: "o1".into(),
            tenant_id: "t1".into(),
            kind: "internal".into(),
            enabled: true,
        }
    }

    #[test]
    fn validate_chain_accepts_a_complete_chain() {
        let resolved = validate_chain(key_row(), subject_row(), org_row(), NOW).unwrap();
        assert_eq!(resolved.key.id, "k1");
        assert_eq!(resolved.subject.kind, SubjectKind::Person);
        assert_eq!(resolved.organization.kind, OrgKind::Internal);
        assert_eq!(resolved.subject.tenant_id, "t1");
        assert_eq!(resolved.user_id.as_deref(), Some("u1"));
        assert_eq!(resolved.team_id, None);
    }

    #[test]
    fn validate_chain_rejects_every_broken_link() {
        let mut key = key_row();
        key.enabled = false;
        assert_eq!(
            validate_chain(key, subject_row(), org_row(), NOW).unwrap_err(),
            ChainReason::KeyDisabled
        );

        let mut subject = subject_row();
        subject.enabled = false;
        assert_eq!(
            validate_chain(key_row(), subject, org_row(), NOW).unwrap_err(),
            ChainReason::SubjectDisabled
        );

        let mut organization = org_row();
        organization.enabled = false;
        assert_eq!(
            validate_chain(key_row(), subject_row(), organization, NOW).unwrap_err(),
            ChainReason::OrganizationDisabled
        );

        let mut subject = subject_row();
        subject.kind = "robot".into();
        assert_eq!(
            validate_chain(key_row(), subject, org_row(), NOW).unwrap_err(),
            ChainReason::SubjectKindInvalid
        );

        let mut organization = org_row();
        organization.kind = "partner".into();
        assert_eq!(
            validate_chain(key_row(), subject_row(), organization, NOW).unwrap_err(),
            ChainReason::OrganizationKindInvalid
        );

        // tenant 三者必须相同：分别破坏 key↔Subject 与 Subject↔Organization。
        let mut key = key_row();
        key.tenant_id = "t2".into();
        assert_eq!(
            validate_chain(key, subject_row(), org_row(), NOW).unwrap_err(),
            ChainReason::TenantMismatch
        );
        let mut organization = org_row();
        organization.tenant_id = "t2".into();
        assert_eq!(
            validate_chain(key_row(), subject_row(), organization, NOW).unwrap_err(),
            ChainReason::TenantMismatch
        );
    }

    // ─── 到期判定 ───
    //
    // 时间边界用显式的「现在」钉死，不靠休眠：到期取 2000-01-01T00:00:00Z。

    /// 2000-01-01T00:00:00Z 的 Unix 秒（time.rs 的单测独立核对过）。
    const EXPIRY_UNIX: i64 = 946_684_800;
    const EXPIRY_UTC: &str = "2000-01-01T00:00:00Z";

    fn key_expiring_at(expires_at: &str) -> VirtualKeyRow {
        let mut key = key_row();
        key.expires_at = Some(expires_at.to_string());
        key
    }

    #[test]
    fn validate_chain_passes_until_the_expiry_second_and_fails_from_it_on() {
        let key = key_expiring_at(EXPIRY_UTC);
        assert!(
            validate_chain(key.clone(), subject_row(), org_row(), EXPIRY_UNIX - 1).is_ok(),
            "到期前一秒通过"
        );
        // 恰好等于到期时刻也算过期。
        for now in [EXPIRY_UNIX, EXPIRY_UNIX + 1] {
            assert_eq!(
                validate_chain(key.clone(), subject_row(), org_row(), now).unwrap_err(),
                ChainReason::KeyExpired,
                "now = {now}"
            );
        }
    }

    #[test]
    fn validate_chain_judges_an_offset_expiry_at_the_same_instant() {
        // 东八区的 08:00 就是协调世界时的 00:00：按同一时刻判。
        let key = key_expiring_at("2000-01-01T08:00:00+08:00");
        assert!(validate_chain(key.clone(), subject_row(), org_row(), EXPIRY_UNIX - 1).is_ok());
        assert_eq!(
            validate_chain(key, subject_row(), org_row(), EXPIRY_UNIX).unwrap_err(),
            ChainReason::KeyExpired
        );
    }

    #[test]
    fn validate_chain_reports_revoked_before_expired() {
        let mut key = key_expiring_at(EXPIRY_UTC);
        key.enabled = false;
        assert_eq!(
            validate_chain(key, subject_row(), org_row(), EXPIRY_UNIX + 1).unwrap_err(),
            ChainReason::KeyDisabled,
            "既吊销又过期：报已吊销，不被已过期盖掉"
        );
    }

    #[test]
    fn validate_chain_checks_expiry_before_the_rest_of_the_chain() {
        // 过期的 key 挂在停用的主体下：先到期，后主体。
        let mut subject = subject_row();
        subject.enabled = false;
        assert_eq!(
            validate_chain(key_expiring_at(EXPIRY_UTC), subject, org_row(), EXPIRY_UNIX)
                .unwrap_err(),
            ChainReason::KeyExpired
        );
    }

    #[test]
    fn validate_chain_fails_closed_when_the_expiry_cannot_be_read() {
        // 形状不对、不带时区、日期非法、小数秒、空串：都读不出来，哪怕「现在」远早于到期也一律
        // 不通过，而且原因与「已过期」分得开。
        for expires_at in [
            "not-a-timestamp",
            "2000-01-01T00:00:00",
            "2000-02-30T00:00:00Z",
            "2000-01-01T00:00:00.000Z",
            "",
        ] {
            assert_eq!(
                validate_chain(key_expiring_at(expires_at), subject_row(), org_row(), 0)
                    .unwrap_err(),
                ChainReason::KeyExpiryInvalid,
                "{expires_at:?}"
            );
        }
    }

    #[test]
    fn validate_chain_ignores_the_clock_when_the_key_never_expires() {
        assert!(
            validate_chain(key_row(), subject_row(), org_row(), i64::MAX).is_ok(),
            "没有到期值：再晚也不过期"
        );
    }

    // ─── keys v7 新模型（LiteLLM 归属）链校验 ───

    fn lite_key() -> VirtualKeyRow {
        let mut key = key_row();
        key.user_id = Some("u1".into());
        key.organization_id = Some("o1".into());
        key
    }

    fn lite_user() -> UserRow {
        UserRow {
            id: "u1".into(),
            tenant_id: "t1".into(),
            enabled: true,
            status: "active".into(),
        }
    }

    fn lite_team() -> TeamRow {
        TeamRow {
            id: "tm1".into(),
            tenant_id: "t1".into(),
            organization_id: Some("o1".into()),
            enabled: true,
        }
    }

    fn lite_project() -> ProjectRow {
        ProjectRow {
            id: "p1".into(),
            tenant_id: "t1".into(),
            team_id: Some("tm1".into()),
            enabled: true,
        }
    }

    fn lite_agent() -> AgentRow {
        AgentRow {
            id: "a1".into(),
            tenant_id: "t1".into(),
            enabled: true,
            kill_switch: false,
        }
    }

    /// 个人密钥的完整新模型行：用户 u1 + 组织 o1 + 两条成员关系。
    fn lite_rows() -> IdentityRows {
        IdentityRows {
            organization: Some(org_row()),
            ownership_model: true,
            user: Some(lite_user()),
            org_membership: Some(MembershipRow { enabled: true }),
            ..IdentityRows::default()
        }
    }

    fn validate_lite(
        key: VirtualKeyRow,
        rows: IdentityRows,
        now: i64,
    ) -> Result<ResolvedKey, ChainReason> {
        validate_chain_lite(key, rows, now)
    }

    #[test]
    fn validate_chain_lite_accepts_personal_team_service_account_and_agent_keys() {
        // 个人密钥：user_id + organization_id。
        let resolved = validate_lite(lite_key(), lite_rows(), NOW).unwrap();
        assert_eq!(resolved.subject.id, "u1");
        assert_eq!(resolved.subject.kind, SubjectKind::Person);
        assert_eq!(resolved.organization.id, "o1");
        assert_eq!(resolved.user_id.as_deref(), Some("u1"));
        assert_eq!(resolved.team_id, None);

        // 团队成员密钥：user_id + team_id + 两条成员关系。
        let mut key = lite_key();
        key.team_id = Some("tm1".into());
        let mut rows = lite_rows();
        rows.team = Some(lite_team());
        rows.team_membership = Some(MembershipRow { enabled: true });
        let resolved = validate_lite(key, rows, NOW).unwrap();
        assert_eq!(resolved.subject.id, "u1");
        assert_eq!(resolved.subject.kind, SubjectKind::Person);

        // 团队密钥：user_id 为空，归属从团队组织继承。
        let mut key = lite_key();
        key.user_id = None;
        key.organization_id = None;
        key.team_id = Some("tm1".into());
        let mut rows = lite_rows();
        rows.team = Some(lite_team());
        rows.user = None;
        rows.org_membership = None;
        let resolved = validate_lite(key.clone(), rows.clone(), NOW).unwrap();
        assert_eq!(resolved.subject.id, "tm1");
        assert_eq!(resolved.subject.kind, SubjectKind::Team);
        assert_eq!(resolved.organization.id, "o1");
        assert_eq!(resolved.team_id.as_deref(), Some("tm1"));
        assert_eq!(resolved.user_id, None);

        // 服务账号：团队密钥 + is_service_account 标记。
        let mut service = key.clone();
        service.is_service_account = true;
        let resolved = validate_lite(service, rows, NOW).unwrap();
        assert_eq!(resolved.subject.kind, SubjectKind::Team);

        // Agent 密钥：agent_id + organization_id，主体取 Agent。
        let mut key = lite_key();
        key.user_id = None;
        key.agent_id = Some("a1".into());
        let mut rows = lite_rows();
        rows.user = None;
        rows.org_membership = None;
        rows.agent = Some(lite_agent());
        let resolved = validate_lite(key, rows, NOW).unwrap();
        assert_eq!(resolved.subject.id, "a1");
        assert_eq!(resolved.subject.kind, SubjectKind::Agent);
        assert_eq!(resolved.agent_id.as_deref(), Some("a1"));
    }

    #[test]
    fn validate_chain_lite_rejects_each_broken_link() {
        // key 自己的状态优先。
        let mut key = lite_key();
        key.enabled = false;
        assert_eq!(
            validate_lite(key, lite_rows(), NOW).unwrap_err(),
            ChainReason::KeyDisabled
        );
        let mut key = lite_key();
        key.expires_at = Some(EXPIRY_UTC.into());
        assert_eq!(
            validate_lite(key, lite_rows(), EXPIRY_UNIX).unwrap_err(),
            ChainReason::KeyExpired
        );
        let mut key = lite_key();
        key.expires_at = Some("not-a-timestamp".into());
        assert_eq!(
            validate_lite(key, lite_rows(), NOW).unwrap_err(),
            ChainReason::KeyExpiryInvalid
        );

        // 服务账号必须无主人且有团队。
        let mut key = lite_key();
        key.is_service_account = true;
        assert_eq!(
            validate_lite(key, lite_rows(), NOW).unwrap_err(),
            ChainReason::ServiceAccountInvalid
        );
        let mut key = lite_key();
        key.user_id = None;
        key.is_service_account = true;
        assert_eq!(
            validate_lite(key, lite_rows(), NOW).unwrap_err(),
            ChainReason::ServiceAccountInvalid
        );

        // 没有任何归属。
        let mut key = lite_key();
        key.user_id = None;
        key.organization_id = None;
        assert_eq!(
            validate_lite(key, lite_rows(), NOW).unwrap_err(),
            ChainReason::KeyOwnerMissing
        );

        // 团队/项目/Agent 缺失或不一致。
        let mut key = lite_key();
        key.team_id = Some("tm1".into());
        assert_eq!(
            validate_lite(key.clone(), lite_rows(), NOW).unwrap_err(),
            ChainReason::TeamMissing
        );
        let mut rows = lite_rows();
        rows.team = Some(lite_team());
        let mut project_key = key.clone();
        project_key.project_id = Some("p1".into());
        assert_eq!(
            validate_lite(project_key.clone(), rows.clone(), NOW).unwrap_err(),
            ChainReason::ProjectMissing
        );
        let mut rows_with_project = rows.clone();
        rows_with_project.project = Some(lite_project());
        let mut wrong_project = rows_with_project.project.clone().unwrap();
        wrong_project.team_id = Some("other".into());
        let mut wrong_rows = rows_with_project.clone();
        wrong_rows.project = Some(wrong_project);
        assert_eq!(
            validate_lite(project_key.clone(), wrong_rows, NOW).unwrap_err(),
            ChainReason::ProjectTeamMismatch
        );
        let mut no_team = lite_key();
        no_team.project_id = Some("p1".into());
        let mut rows_project_only = lite_rows();
        rows_project_only.project = Some(lite_project());
        assert_eq!(
            validate_lite(no_team, rows_project_only, NOW).unwrap_err(),
            ChainReason::ProjectTeamMismatch
        );
        let mut agent_key = lite_key();
        agent_key.user_id = None;
        agent_key.agent_id = Some("a1".into());
        let mut rows_no_agent = lite_rows();
        rows_no_agent.user = None;
        rows_no_agent.org_membership = None;
        assert_eq!(
            validate_lite(agent_key.clone(), rows_no_agent.clone(), NOW).unwrap_err(),
            ChainReason::AgentMissing
        );
        rows_no_agent.agent = Some(lite_agent());

        // 组织：团队组织与显式组织冲突、有效组织缺失、组织缺行。
        let mut conflict_team = lite_team();
        conflict_team.organization_id = Some("o2".into());
        let mut rows_conflict = rows_with_project.clone();
        rows_conflict.team = Some(conflict_team);
        assert_eq!(
            validate_lite(project_key.clone(), rows_conflict, NOW).unwrap_err(),
            ChainReason::OrganizationTeamMismatch
        );
        let mut no_org = lite_key();
        no_org.organization_id = None;
        let mut rows_no_org = lite_rows();
        rows_no_org.team = Some(lite_team());
        rows_no_org.team.as_mut().unwrap().organization_id = None;
        assert_eq!(
            validate_lite(no_org, rows_no_org, NOW).unwrap_err(),
            ChainReason::OrganizationMissing
        );

        // 用户：缺行、禁用、状态 disabled。
        let mut rows = lite_rows();
        rows.user = None;
        assert_eq!(
            validate_lite(lite_key(), rows, NOW).unwrap_err(),
            ChainReason::UserMissing
        );
        let mut rows = lite_rows();
        rows.user.as_mut().unwrap().enabled = false;
        assert_eq!(
            validate_lite(lite_key(), rows, NOW).unwrap_err(),
            ChainReason::UserDisabled
        );
        let mut rows = lite_rows();
        rows.user.as_mut().unwrap().status = "disabled".into();
        assert_eq!(
            validate_lite(lite_key(), rows, NOW).unwrap_err(),
            ChainReason::UserDisabled
        );

        // 用户成员关系：组织、团队。
        let mut rows = lite_rows();
        rows.org_membership = None;
        assert_eq!(
            validate_lite(lite_key(), rows, NOW).unwrap_err(),
            ChainReason::OrgMemberMissing
        );
        let mut rows = lite_rows();
        rows.org_membership = Some(MembershipRow { enabled: false });
        assert_eq!(
            validate_lite(lite_key(), rows, NOW).unwrap_err(),
            ChainReason::OrgMemberDisabled
        );
        let mut team_key = lite_key();
        team_key.team_id = Some("tm1".into());
        let mut rows = lite_rows();
        rows.team = Some(lite_team());
        assert_eq!(
            validate_lite(team_key.clone(), rows.clone(), NOW).unwrap_err(),
            ChainReason::TeamMemberMissing
        );
        rows.team_membership = Some(MembershipRow { enabled: false });
        assert_eq!(
            validate_lite(team_key.clone(), rows, NOW).unwrap_err(),
            ChainReason::TeamMemberDisabled
        );

        // 启用标志：团队、项目、Agent、组织。
        let mut rows = lite_rows();
        rows.team = Some(lite_team());
        rows.team_membership = Some(MembershipRow { enabled: true });
        rows.team.as_mut().unwrap().enabled = false;
        assert_eq!(
            validate_lite(team_key.clone(), rows, NOW).unwrap_err(),
            ChainReason::TeamDisabled
        );
        let mut rows = lite_rows();
        rows.team = Some(lite_team());
        rows.team_membership = Some(MembershipRow { enabled: true });
        rows.project = Some(lite_project());
        rows.project.as_mut().unwrap().enabled = false;
        let mut key = team_key.clone();
        key.project_id = Some("p1".into());
        assert_eq!(
            validate_lite(key, rows, NOW).unwrap_err(),
            ChainReason::ProjectDisabled
        );
        let mut rows = rows_no_agent;
        rows.agent.as_mut().unwrap().enabled = false;
        assert_eq!(
            validate_lite(agent_key.clone(), rows, NOW).unwrap_err(),
            ChainReason::AgentDisabled
        );
        let mut rows = lite_rows();
        rows.user = None;
        rows.org_membership = None;
        rows.agent = Some(lite_agent());
        rows.agent.as_mut().unwrap().kill_switch = true;
        let mut agent_key = lite_key();
        agent_key.user_id = None;
        agent_key.agent_id = Some("a1".into());
        assert_eq!(
            validate_lite(agent_key, rows, NOW).unwrap_err(),
            ChainReason::AgentDisabled
        );
        let mut rows = lite_rows();
        rows.organization.as_mut().unwrap().enabled = false;
        assert_eq!(
            validate_lite(lite_key(), rows, NOW).unwrap_err(),
            ChainReason::OrganizationDisabled
        );
    }

    #[test]
    fn validate_chain_lite_checks_tenant_across_every_row() {
        for mutate in [
            |rows: &mut IdentityRows| rows.organization.as_mut().unwrap().tenant_id = "t2".into(),
            |rows: &mut IdentityRows| rows.user.as_mut().unwrap().tenant_id = "t2".into(),
        ] {
            let mut rows = lite_rows();
            mutate(&mut rows);
            assert_eq!(
                validate_lite(lite_key(), rows, NOW).unwrap_err(),
                ChainReason::TenantMismatch
            );
        }
        // 团队、项目、Agent 行同理。
        let mut key = lite_key();
        key.team_id = Some("tm1".into());
        key.project_id = Some("p1".into());
        let mut rows = lite_rows();
        rows.team = Some(lite_team());
        rows.team_membership = Some(MembershipRow { enabled: true });
        rows.project = Some(lite_project());
        rows.team.as_mut().unwrap().tenant_id = "t2".into();
        assert_eq!(
            validate_lite(key.clone(), rows.clone(), NOW).unwrap_err(),
            ChainReason::TenantMismatch
        );
        let mut rows = lite_rows();
        rows.team = Some(lite_team());
        rows.team_membership = Some(MembershipRow { enabled: true });
        rows.project = Some(lite_project());
        rows.project.as_mut().unwrap().tenant_id = "t2".into();
        assert_eq!(
            validate_lite(key, rows, NOW).unwrap_err(),
            ChainReason::TenantMismatch
        );
        let mut agent_key = lite_key();
        agent_key.user_id = None;
        agent_key.agent_id = Some("a1".into());
        let mut rows = lite_rows();
        rows.user = None;
        rows.org_membership = None;
        rows.agent = Some(lite_agent());
        rows.agent.as_mut().unwrap().tenant_id = "t2".into();
        assert_eq!(
            validate_lite(agent_key, rows, NOW).unwrap_err(),
            ChainReason::TenantMismatch
        );
    }

    // ─── resolver（内存假存储：实现端口的一次逻辑读）───

    #[derive(Default)]
    struct FakeStore {
        rows: IdentityRows,
        fail: bool,
    }

    impl FakeStore {
        fn healthy() -> Self {
            Self {
                rows: IdentityRows {
                    key: Some(key_row()),
                    subject: Some(subject_row()),
                    organization: Some(org_row()),
                    ..IdentityRows::default()
                },
                fail: false,
            }
        }
    }

    impl KeyStore for FakeStore {
        fn load<'a>(&'a self, _key_hash: &'a str) -> StoreFuture<'a, IdentityRows> {
            Box::pin(async move {
                if self.fail {
                    return Err(StoreUnavailable);
                }
                Ok(self.rows.clone())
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
        store.rows.key = None;
        let resolver = KeyResolver::new(store);
        assert_eq!(resolver.resolve(b"plain").await.unwrap(), None);
    }

    #[tokio::test]
    async fn resolver_returns_none_when_stored_hash_differs() {
        let mut store = FakeStore::healthy();
        // 存储返回的 key 行哈希与查询用的哈希不一致：常量时间复核必须拒绝。
        if let Some(key) = store.rows.key.as_mut() {
            key.key_hash = key_hash(b"someone-else");
        }
        let resolver = KeyResolver::new(store);
        assert_eq!(resolver.resolve(b"plain").await.unwrap(), None);
    }

    #[tokio::test]
    async fn resolver_fails_closed_when_subject_or_organization_is_missing() {
        let mut no_subject = FakeStore::healthy();
        no_subject.rows.subject = None;
        no_subject.rows.organization = None;
        let resolver = KeyResolver::new(no_subject);
        assert_eq!(
            resolver.resolve(b"plain").await.unwrap_err(),
            IdentityError::ChainBroken(ChainReason::SubjectMissing)
        );

        let mut no_org = FakeStore::healthy();
        no_org.rows.organization = None;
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
        store.rows.key = Some(key_expiring_at(EXPIRY_UTC));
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
            IdentityFailure::ChainBroken(ChainReason::SubjectMissing).reason(),
            "subject_missing"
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
