//! #284 测试侧替身存储与中立输入构造器。
//!
//! 由 `identity/mod.rs` 以 `#[cfg(test)] mod test_support;` 接入，只在测试构建可见。
//! 替身实现端口的 `KeyStore`（不依赖真实数据库），构造器只产出三段中立事实；
//! 不构造库表行类型、不写 SQL、不改生产行为。可供 #285 的存储契约测试复用（另见
//! `docs/test/284-语义与存储各管各的.md` 的「与 #285 协同」）。
//!
//! 所有样本值都是明显哨兵 `agw-284-*`，不写真实密钥、哈希或口令。
#![allow(dead_code)]

use std::sync::{
    atomic::{AtomicUsize, Ordering},
    Arc,
};

use sha2::{Digest, Sha256};

use super::port::{
    AgentFact, IdentityFacts, KeyFacts, KeyStore, OrgMembershipFact, OrganizationFact, ProjectFact,
    StoreFuture, StoreUnavailable, SubjectFacts, TeamFact, TeamMembershipFact, UserFact,
};

/// 出示的明文哨兵（测试用，非真实密钥）。
pub(crate) const PLAIN: &[u8] = b"agw-284-plain-sentinel";
pub(crate) const TENANT: &str = "agw-284-tenant";
pub(crate) const OTHER_TENANT: &str = "agw-284-other-tenant";
pub(crate) const USER: &str = "agw-284-user";
pub(crate) const TEAM: &str = "agw-284-team";
pub(crate) const OTHER_TEAM: &str = "agw-284-other-team";
pub(crate) const PROJECT: &str = "agw-284-project";
pub(crate) const AGENT: &str = "agw-284-agent";
pub(crate) const ORG: &str = "agw-284-org";
pub(crate) const OTHER_ORG: &str = "agw-284-other-org";
pub(crate) const KEY_ID: &str = "agw-284-key";

/// 哨兵明文的 SHA-256 十六进制串；等价于端口查询摘要（不依赖语义层函数名）。
pub(crate) fn digest(plain: &[u8]) -> String {
    let digest = Sha256::digest(plain);
    let mut out = String::with_capacity(digest.len() * 2);
    for byte in digest {
        out.push_str(&format!("{byte:02x}"));
    }
    out
}

/// 相对当前时间偏移的 RFC 3339 秒级 UTC 串，不写死绝对日期。
pub(crate) fn rfc3339_in(offset_secs: i64) -> String {
    let secs = crate::time::unix_now() + offset_secs;
    crate::time::rfc3339_from_unix(secs.max(0) as u64)
}

pub(crate) fn key_base() -> KeyFacts {
    KeyFacts {
        id: KEY_ID.into(),
        tenant: TENANT.into(),
        query_digest: digest(PLAIN),
        active: true,
        banned: None,
        expiry_raw: None,
        model_allowlist_raw: None,
        default_project_ref: None,
        default_application_ref: None,
        default_tool_ref: None,
        user_ref: Some(USER.into()),
        organization_ref: Some(ORG.into()),
        team_ref: None,
        project_ref: None,
        agent_ref: None,
        service_account: None,
    }
}

pub(crate) fn user_active() -> UserFact {
    UserFact {
        id: USER.into(),
        tenant: TENANT.into(),
        active: true,
        account_state_raw: "active".into(),
    }
}

pub(crate) fn team_active() -> TeamFact {
    TeamFact {
        id: TEAM.into(),
        tenant: TENANT.into(),
        organization_ref: Some(ORG.into()),
        active: true,
        model_limit_raw: None,
    }
}

pub(crate) fn project_active() -> ProjectFact {
    ProjectFact {
        id: PROJECT.into(),
        tenant: TENANT.into(),
        team_ref: Some(TEAM.into()),
        active: true,
        model_limit_raw: None,
    }
}

pub(crate) fn agent_active() -> AgentFact {
    AgentFact {
        id: AGENT.into(),
        tenant: TENANT.into(),
        active: true,
        stop_switch: None,
    }
}

pub(crate) fn org_active(id: &str) -> OrganizationFact {
    OrganizationFact {
        id: id.into(),
        tenant: TENANT.into(),
        org_type_raw: "internal".into(),
        active: true,
        model_limit_raw: None,
    }
}

pub(crate) fn org_membership(organization_ref: &str, active: bool) -> OrgMembershipFact {
    OrgMembershipFact {
        organization_ref: organization_ref.into(),
        active,
    }
}

pub(crate) fn team_membership(team_ref: &str, active: bool) -> TeamMembershipFact {
    TeamMembershipFact {
        team_ref: team_ref.into(),
        active,
    }
}

/// 个人密钥：用户 + 显式组织 + 组织成员关系。
pub(crate) fn personal_facts() -> IdentityFacts {
    IdentityFacts {
        key: Some(key_base()),
        subject: Some(SubjectFacts {
            user: Some(user_active()),
            team: None,
            project: None,
            agent: None,
            org_membership_records: vec![org_membership(ORG, true)],
            team_membership_records: Vec::new(),
        }),
        candidate_organizations: vec![org_active(ORG)],
    }
}

/// 团队成员密钥：用户 + 团队（组织从团队继承）+ 两条成员关系。
pub(crate) fn team_member_facts() -> IdentityFacts {
    let mut key = key_base();
    key.organization_ref = None;
    key.team_ref = Some(TEAM.into());
    IdentityFacts {
        key: Some(key),
        subject: Some(SubjectFacts {
            user: Some(user_active()),
            team: Some(team_active()),
            project: None,
            agent: None,
            org_membership_records: vec![org_membership(ORG, true)],
            team_membership_records: vec![team_membership(TEAM, true)],
        }),
        candidate_organizations: vec![org_active(ORG)],
    }
}

/// 团队密钥：无用户，主体取团队，组织从团队继承。
pub(crate) fn team_facts() -> IdentityFacts {
    let mut key = key_base();
    key.user_ref = None;
    key.organization_ref = None;
    key.team_ref = Some(TEAM.into());
    IdentityFacts {
        key: Some(key),
        subject: Some(SubjectFacts {
            user: None,
            team: Some(team_active()),
            project: None,
            agent: None,
            org_membership_records: Vec::new(),
            team_membership_records: Vec::new(),
        }),
        candidate_organizations: vec![org_active(ORG)],
    }
}

/// 服务账号：团队密钥 + `service_account = Some(true)`。
pub(crate) fn service_account_facts() -> IdentityFacts {
    let mut facts = team_facts();
    if let Some(key) = facts.key.as_mut() {
        key.service_account = Some(true);
    }
    facts
}

/// Agent 密钥：无用户，Agent + 显式组织。
pub(crate) fn agent_facts() -> IdentityFacts {
    let mut key = key_base();
    key.user_ref = None;
    key.agent_ref = Some(AGENT.into());
    IdentityFacts {
        key: Some(key),
        subject: Some(SubjectFacts {
            user: None,
            team: None,
            project: None,
            agent: Some(agent_active()),
            org_membership_records: Vec::new(),
            team_membership_records: Vec::new(),
        }),
        candidate_organizations: vec![org_active(ORG)],
    }
}

/// 用户 + Agent 允许组合（#281 确认 B）：主体取用户，归属类别取 Agent。
pub(crate) fn user_agent_facts() -> IdentityFacts {
    let mut key = key_base();
    key.agent_ref = Some(AGENT.into());
    IdentityFacts {
        key: Some(key),
        subject: Some(SubjectFacts {
            user: Some(user_active()),
            team: None,
            project: None,
            agent: Some(agent_active()),
            org_membership_records: vec![org_membership(ORG, true)],
            team_membership_records: Vec::new(),
        }),
        candidate_organizations: vec![org_active(ORG)],
    }
}

/// 内存替身存储：每次 `load` 计入一次逻辑读；可切换为不可用。
pub(crate) struct FakeKeyStore {
    facts: IdentityFacts,
    unavailable: bool,
    loads: Arc<AtomicUsize>,
}

impl FakeKeyStore {
    pub(crate) fn available(facts: IdentityFacts) -> Self {
        Self {
            facts,
            unavailable: false,
            loads: Arc::new(AtomicUsize::new(0)),
        }
    }

    pub(crate) fn unavailable(facts: IdentityFacts) -> Self {
        Self {
            facts,
            unavailable: true,
            loads: Arc::new(AtomicUsize::new(0)),
        }
    }

    /// 取出逻辑读计数句柄，可在存储移入解析器后继续观察。
    pub(crate) fn load_counter(&self) -> Arc<AtomicUsize> {
        Arc::clone(&self.loads)
    }
}

impl KeyStore for FakeKeyStore {
    fn load<'a>(&'a self, _query_digest: &'a str) -> StoreFuture<'a, IdentityFacts> {
        self.loads.fetch_add(1, Ordering::SeqCst);
        Box::pin(async move {
            if self.unavailable {
                Err(StoreUnavailable)
            } else {
                Ok(self.facts.clone())
            }
        })
    }
}
