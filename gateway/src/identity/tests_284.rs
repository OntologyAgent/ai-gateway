//! #284 替身存储语义保护测试（AC-3、AC-4）。
//!
//! 由 `identity/mod.rs` 以 `#[cfg(test)] mod tests_284;` 接入（与 `mod test_support;` 一起）。
//! 只经 `KeyResolver` + 替身 `FakeKeyStore` 驱动语义层，不需要真实数据库：
//! - AC-3：五类归属、全部断链原因、三段各自可缺/不完整组合、存储不可用统一原因、一次逻辑读；
//! - AC-4：判定顺序、缺省含义、原因词表与成功路径身份字段（`key_type`、主体/组织标识）保持不变。
//!
//! 不写绝对日期：到期时间由 `rfc3339_in` 相对当前时间生成，余量 2 天。

use std::collections::BTreeSet;
use std::sync::atomic::Ordering;

use super::port::{IdentityFacts, StoreUnavailable};
use super::test_support::{
    agent_active, agent_facts, digest, key_base, org_active, org_membership, personal_facts,
    project_active, rfc3339_in, service_account_facts, team_facts, team_member_facts,
    team_membership, user_agent_facts, FakeKeyStore, AGENT, KEY_ID, ORG, OTHER_ORG, OTHER_TEAM,
    OTHER_TENANT, PLAIN, PROJECT, TEAM, USER,
};
use super::{
    ChainReason, IdentityError, IdentityFailure, KeyResolver, KeyType, ResolvedKey,
    VirtualKeyResolver,
};

const REASON_TABLE: [(ChainReason, &str); 24] = [
    (ChainReason::KeyDisabled, "key_disabled"),
    (ChainReason::KeyBlocked, "key_blocked"),
    (ChainReason::KeyExpired, "key_expired"),
    (ChainReason::KeyExpiryInvalid, "key_expiry_invalid"),
    (ChainReason::OrganizationMissing, "organization_missing"),
    (ChainReason::OrganizationDisabled, "organization_disabled"),
    (
        ChainReason::OrganizationKindInvalid,
        "organization_kind_invalid",
    ),
    (ChainReason::TenantMismatch, "tenant_mismatch"),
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
];

async fn resolve(facts: IdentityFacts) -> Result<Option<ResolvedKey>, IdentityError> {
    let resolver = KeyResolver::new(FakeKeyStore::available(facts));
    resolver.resolve(PLAIN).await
}

async fn resolve_ok(facts: IdentityFacts) -> ResolvedKey {
    let resolver = KeyResolver::new(FakeKeyStore::available(facts));
    match resolver.resolve(PLAIN).await {
        Ok(Some(resolved)) => resolved,
        other => panic!("期望命中并解析成功，实际 {other:?}"),
    }
}

async fn reason_of(facts: IdentityFacts) -> ChainReason {
    match resolve(facts).await {
        Err(IdentityError::ChainBroken(reason)) => reason,
        other => panic!("期望 ChainBroken，实际 {other:?}"),
    }
}

#[tokio::test]
async fn ac3_fake_store_passes_all_five_key_types_without_database() {
    let personal = resolve_ok(personal_facts()).await;
    assert_eq!(personal.key_type, KeyType::Personal);
    assert_eq!(personal.subject.id, USER);
    assert_eq!(personal.organization.id, ORG);
    assert_eq!(personal.key.id, KEY_ID);

    let member = resolve_ok(team_member_facts()).await;
    assert_eq!(member.key_type, KeyType::TeamMember);
    assert_eq!(member.subject.id, USER);
    assert_eq!(member.organization.id, ORG);

    let team = resolve_ok(team_facts()).await;
    assert_eq!(team.key_type, KeyType::Team);
    assert_eq!(team.subject.id, TEAM);
    assert_eq!(team.organization.id, ORG);

    let service_account = resolve_ok(service_account_facts()).await;
    assert_eq!(service_account.key_type, KeyType::ServiceAccount);
    assert_eq!(service_account.subject.id, TEAM);
    assert_eq!(service_account.organization.id, ORG);

    let agent = resolve_ok(agent_facts()).await;
    assert_eq!(agent.key_type, KeyType::Agent);
    assert_eq!(agent.subject.id, AGENT);
    assert_eq!(agent.organization.id, ORG);

    // #281 确认 B：用户 + Agent 允许，主体取用户，归属类别取 Agent。
    let user_agent = resolve_ok(user_agent_facts()).await;
    assert_eq!(user_agent.key_type, KeyType::Agent);
    assert_eq!(user_agent.subject.id, USER);
    assert_eq!(user_agent.organization.id, ORG);
}

#[tokio::test]
async fn ac3_fake_store_covers_every_broken_link_reason_and_stable_reason_strings() {
    let mut cases: Vec<(ChainReason, IdentityFacts)> = Vec::new();

    let mut facts = personal_facts();
    facts.key.as_mut().unwrap().active = false;
    cases.push((ChainReason::KeyDisabled, facts));

    let mut facts = personal_facts();
    facts.key.as_mut().unwrap().banned = Some(true);
    cases.push((ChainReason::KeyBlocked, facts));

    let mut facts = personal_facts();
    facts.key.as_mut().unwrap().expiry_raw = Some(rfc3339_in(-172_800));
    cases.push((ChainReason::KeyExpired, facts));

    let mut facts = personal_facts();
    facts.key.as_mut().unwrap().expiry_raw = Some("not-a-timestamp".into());
    cases.push((ChainReason::KeyExpiryInvalid, facts));

    let mut facts = personal_facts();
    facts.key.as_mut().unwrap().organization_ref = None;
    cases.push((ChainReason::OrganizationMissing, facts));

    let mut facts = personal_facts();
    facts.candidate_organizations.clear();
    cases.push((ChainReason::OrganizationMissing, facts));

    let mut facts = personal_facts();
    facts.candidate_organizations[0].active = false;
    cases.push((ChainReason::OrganizationDisabled, facts));

    let mut facts = personal_facts();
    facts.candidate_organizations[0].org_type_raw = "partner".into();
    cases.push((ChainReason::OrganizationKindInvalid, facts));

    let mut facts = personal_facts();
    facts.candidate_organizations[0].tenant = OTHER_TENANT.into();
    cases.push((ChainReason::TenantMismatch, facts));

    let mut facts = personal_facts();
    let key = facts.key.as_mut().unwrap();
    key.user_ref = None;
    key.organization_ref = None;
    key.team_ref = None;
    key.agent_ref = None;
    cases.push((ChainReason::KeyOwnerMissing, facts));

    let mut facts = service_account_facts();
    facts.key.as_mut().unwrap().user_ref = Some(USER.into());
    cases.push((ChainReason::ServiceAccountInvalid, facts));

    let mut facts = service_account_facts();
    facts.key.as_mut().unwrap().team_ref = None;
    facts.key.as_mut().unwrap().organization_ref = Some(ORG.into());
    cases.push((ChainReason::ServiceAccountInvalid, facts));

    // #281 确认 A：服务账号不得同时带 Agent。
    let mut facts = service_account_facts();
    facts.key.as_mut().unwrap().agent_ref = Some(AGENT.into());
    cases.push((ChainReason::ServiceAccountInvalid, facts));

    let mut facts = personal_facts();
    facts.subject.as_mut().unwrap().user = None;
    cases.push((ChainReason::UserMissing, facts));

    let mut facts = personal_facts();
    facts
        .subject
        .as_mut()
        .unwrap()
        .user
        .as_mut()
        .unwrap()
        .active = false;
    cases.push((ChainReason::UserDisabled, facts));

    let mut facts = personal_facts();
    facts
        .subject
        .as_mut()
        .unwrap()
        .user
        .as_mut()
        .unwrap()
        .account_state_raw = "disabled".into();
    cases.push((ChainReason::UserDisabled, facts));

    let mut facts = personal_facts();
    facts
        .subject
        .as_mut()
        .unwrap()
        .org_membership_records
        .clear();
    cases.push((ChainReason::OrgMemberMissing, facts));

    let mut facts = personal_facts();
    facts.subject.as_mut().unwrap().org_membership_records[0].active = false;
    cases.push((ChainReason::OrgMemberDisabled, facts));

    let mut facts = team_facts();
    facts.subject.as_mut().unwrap().team = None;
    cases.push((ChainReason::TeamMissing, facts));

    let mut facts = team_facts();
    facts
        .subject
        .as_mut()
        .unwrap()
        .team
        .as_mut()
        .unwrap()
        .active = false;
    cases.push((ChainReason::TeamDisabled, facts));

    let mut facts = team_member_facts();
    facts
        .subject
        .as_mut()
        .unwrap()
        .team_membership_records
        .clear();
    cases.push((ChainReason::TeamMemberMissing, facts));

    let mut facts = team_member_facts();
    facts.subject.as_mut().unwrap().team_membership_records[0].active = false;
    cases.push((ChainReason::TeamMemberDisabled, facts));

    let mut facts = team_member_facts();
    facts.key.as_mut().unwrap().project_ref = Some(PROJECT.into());
    cases.push((ChainReason::ProjectMissing, facts));

    let mut facts = team_member_facts();
    facts.key.as_mut().unwrap().project_ref = Some(PROJECT.into());
    facts.subject.as_mut().unwrap().project = Some(project_active());
    facts
        .subject
        .as_mut()
        .unwrap()
        .project
        .as_mut()
        .unwrap()
        .active = false;
    cases.push((ChainReason::ProjectDisabled, facts));

    let mut facts = team_member_facts();
    facts.key.as_mut().unwrap().project_ref = Some(PROJECT.into());
    facts.subject.as_mut().unwrap().project = Some(project_active());
    facts
        .subject
        .as_mut()
        .unwrap()
        .project
        .as_mut()
        .unwrap()
        .team_ref = Some(OTHER_TEAM.into());
    cases.push((ChainReason::ProjectTeamMismatch, facts));

    let mut facts = personal_facts();
    facts.key.as_mut().unwrap().project_ref = Some(PROJECT.into());
    facts.subject.as_mut().unwrap().project = Some(project_active());
    cases.push((ChainReason::ProjectTeamMismatch, facts));

    let mut facts = agent_facts();
    facts.subject.as_mut().unwrap().agent = None;
    cases.push((ChainReason::AgentMissing, facts));

    let mut facts = agent_facts();
    facts
        .subject
        .as_mut()
        .unwrap()
        .agent
        .as_mut()
        .unwrap()
        .active = false;
    cases.push((ChainReason::AgentDisabled, facts));

    let mut facts = agent_facts();
    facts
        .subject
        .as_mut()
        .unwrap()
        .agent
        .as_mut()
        .unwrap()
        .stop_switch = Some(true);
    cases.push((ChainReason::AgentDisabled, facts));

    let mut facts = team_member_facts();
    facts.key.as_mut().unwrap().organization_ref = Some(OTHER_ORG.into());
    facts.candidate_organizations = vec![org_active(ORG), org_active(OTHER_ORG)];
    cases.push((ChainReason::OrganizationTeamMismatch, facts));

    // 租户一致逐行核对：团队 / 用户 / 项目 / Agent。
    let mut facts = team_member_facts();
    facts
        .subject
        .as_mut()
        .unwrap()
        .team
        .as_mut()
        .unwrap()
        .tenant = OTHER_TENANT.into();
    cases.push((ChainReason::TenantMismatch, facts));

    let mut facts = personal_facts();
    facts
        .subject
        .as_mut()
        .unwrap()
        .user
        .as_mut()
        .unwrap()
        .tenant = OTHER_TENANT.into();
    cases.push((ChainReason::TenantMismatch, facts));

    let mut facts = team_member_facts();
    facts.key.as_mut().unwrap().project_ref = Some(PROJECT.into());
    facts.subject.as_mut().unwrap().project = Some(project_active());
    facts
        .subject
        .as_mut()
        .unwrap()
        .project
        .as_mut()
        .unwrap()
        .tenant = OTHER_TENANT.into();
    cases.push((ChainReason::TenantMismatch, facts));

    let mut facts = agent_facts();
    facts
        .subject
        .as_mut()
        .unwrap()
        .agent
        .as_mut()
        .unwrap()
        .tenant = OTHER_TENANT.into();
    cases.push((ChainReason::TenantMismatch, facts));

    let mut seen: BTreeSet<&'static str> = BTreeSet::new();
    for (expected, facts) in &cases {
        let actual = reason_of(facts.clone()).await;
        assert_eq!(
            actual,
            *expected,
            "期望原因 {}，实际 {}",
            expected.as_str(),
            actual.as_str()
        );
        assert_eq!(
            IdentityFailure::ChainBroken(actual).reason(),
            expected.as_str()
        );
        seen.insert(actual.as_str());
    }
    let all_expected: BTreeSet<&'static str> = REASON_TABLE.iter().map(|(_, text)| *text).collect();
    assert_eq!(seen, all_expected, "每个断链原因都必须经替身存储覆盖");
    assert_eq!(all_expected.len(), 24);
}

#[tokio::test]
async fn ac3_fake_store_handles_three_segment_absence_and_incomplete_combinations() {
    // 密钥段整段缺：存储里没有这把钥匙 → 未知密钥（Ok(None)），不是断链。
    let empty = IdentityFacts {
        key: None,
        subject: None,
        candidate_organizations: Vec::new(),
    };
    assert!(resolve(empty).await.unwrap().is_none());

    // 密钥段在但查询摘要不一致：常量时间复核拒绝，等同未知密钥。
    let mut mismatched = personal_facts();
    mismatched.key.as_mut().unwrap().query_digest = digest(b"agw-284-someone-else");
    assert!(resolve(mismatched).await.unwrap().is_none());

    // 主体段整段缺：按判定顺序落到第一处缺失。
    let no_subject_personal = IdentityFacts {
        key: Some(key_base()),
        subject: None,
        candidate_organizations: vec![org_active(ORG)],
    };
    assert_eq!(
        reason_of(no_subject_personal).await,
        ChainReason::UserMissing
    );
    let mut no_subject_team = team_facts();
    no_subject_team.subject = None;
    assert_eq!(reason_of(no_subject_team).await, ChainReason::TeamMissing);
    let mut no_subject_agent = agent_facts();
    no_subject_agent.subject = None;
    assert_eq!(reason_of(no_subject_agent).await, ChainReason::AgentMissing);

    // 组织段缺或空：未取回候选组织 → 组织缺失（含组织只能从团队继承的团队密钥）。
    let no_org_personal = IdentityFacts {
        key: Some(key_base()),
        subject: personal_facts().subject,
        candidate_organizations: Vec::new(),
    };
    assert_eq!(
        reason_of(no_org_personal).await,
        ChainReason::OrganizationMissing
    );
    let mut no_org_team = team_facts();
    no_org_team.candidate_organizations.clear();
    assert_eq!(
        reason_of(no_org_team).await,
        ChainReason::OrganizationMissing
    );

    // 候选组织不匹配有效组织（只取回了别的组织）→ 组织缺失。
    let mut wrong_candidate = personal_facts();
    wrong_candidate.candidate_organizations = vec![org_active(OTHER_ORG)];
    assert_eq!(
        reason_of(wrong_candidate).await,
        ChainReason::OrganizationMissing
    );

    // 成员关系按候选组织 / 团队引用匹配：只有别的组织的记录也算缺失。
    let mut wrong_org_membership = personal_facts();
    wrong_org_membership
        .subject
        .as_mut()
        .unwrap()
        .org_membership_records = vec![org_membership(OTHER_ORG, true)];
    assert_eq!(
        reason_of(wrong_org_membership).await,
        ChainReason::OrgMemberMissing
    );

    let mut wrong_team_membership = team_member_facts();
    wrong_team_membership
        .subject
        .as_mut()
        .unwrap()
        .team_membership_records = vec![team_membership(OTHER_TEAM, true)];
    assert_eq!(
        reason_of(wrong_team_membership).await,
        ChainReason::TeamMemberMissing
    );

    // 不完整主体段：只缺内部关联记录（主体段存在但 user 缺）同样按规则判定。
    let mut incomplete_subject = personal_facts();
    incomplete_subject.subject.as_mut().unwrap().user = None;
    assert_eq!(
        reason_of(incomplete_subject).await,
        ChainReason::UserMissing
    );
}

#[tokio::test]
async fn ac3_fake_store_reports_store_unavailable_without_details_and_single_read_per_resolve() {
    // 存储不可用：统一原因，不带底层细节；StoreUnavailable 是无字段单元结构。
    let detail_free: StoreUnavailable = StoreUnavailable;
    assert_eq!(
        IdentityError::from(detail_free),
        IdentityError::StoreUnavailable
    );
    let unavailable = KeyResolver::new(FakeKeyStore::unavailable(personal_facts()));
    assert_eq!(
        unavailable.resolve(PLAIN).await.unwrap_err(),
        IdentityError::StoreUnavailable
    );
    assert_eq!(
        IdentityFailure::StoreUnavailable.reason(),
        "store_unavailable"
    );

    // 一次逻辑读：成功解析只调用一次 load。
    let store = FakeKeyStore::available(personal_facts());
    let counter = store.load_counter();
    let resolver = KeyResolver::new(store);
    let resolved = resolver
        .resolve(PLAIN)
        .await
        .expect("解析应成功")
        .expect("应命中密钥");
    assert_eq!(resolved.key_type, KeyType::Personal);
    assert_eq!(counter.load(Ordering::SeqCst), 1, "一次解析只能一次逻辑读");

    // 密钥段缺失：同样只读一次，不追加查询。
    let store = FakeKeyStore::available(IdentityFacts {
        key: None,
        subject: None,
        candidate_organizations: Vec::new(),
    });
    let counter = store.load_counter();
    let resolver = KeyResolver::new(store);
    assert!(resolver.resolve(PLAIN).await.expect("应返回 Ok").is_none());
    assert_eq!(counter.load(Ordering::SeqCst), 1);

    // 查询摘要不一致：不追加查询，直接按下未知密钥返回。
    let mut mismatched = personal_facts();
    mismatched.key.as_mut().unwrap().query_digest = digest(b"agw-284-someone-else");
    let store = FakeKeyStore::available(mismatched);
    let counter = store.load_counter();
    let resolver = KeyResolver::new(store);
    assert!(resolver.resolve(PLAIN).await.expect("应返回 Ok").is_none());
    assert_eq!(counter.load(Ordering::SeqCst), 1);
}

#[tokio::test]
async fn ac4_fake_store_preserves_judgment_order_defaults_and_reason_vocabulary() {
    // 缺省含义：封禁、服务账号、停止开关缺省为否；到期缺省不过期；模型限制与默认归属缺省无。
    let defaults = personal_facts();
    let key = defaults.key.as_ref().unwrap();
    assert_eq!(key.banned, None);
    assert_eq!(key.service_account, None);
    assert_eq!(key.expiry_raw, None);
    assert_eq!(key.model_allowlist_raw, None);
    assert_eq!(key.default_project_ref, None);
    assert_eq!(key.default_application_ref, None);
    assert_eq!(key.default_tool_ref, None);
    assert_eq!(resolve_ok(defaults).await.key_type, KeyType::Personal);

    // 团队密钥未标服务账号 → Team；停止开关缺省 → Agent 可放行。
    assert_eq!(resolve_ok(team_facts()).await.key_type, KeyType::Team);
    let mut agent = agent_facts();
    agent
        .subject
        .as_mut()
        .unwrap()
        .agent
        .as_mut()
        .unwrap()
        .stop_switch = None;
    assert_eq!(resolve_ok(agent).await.key_type, KeyType::Agent);

    // 未到期（相对当前时间 +2 天）放行；账号状态非 active 但启用且非 disabled 放行。
    let mut future = personal_facts();
    future.key.as_mut().unwrap().expiry_raw = Some(rfc3339_in(172_800));
    assert_eq!(resolve_ok(future).await.subject.id, USER);
    let mut invited = personal_facts();
    invited
        .subject
        .as_mut()
        .unwrap()
        .user
        .as_mut()
        .unwrap()
        .account_state_raw = "invited".into();
    assert_eq!(resolve_ok(invited).await.subject.id, USER);
    // 外部组织允许；类型原文只认小写 internal / external。
    let mut external = personal_facts();
    external.candidate_organizations[0].org_type_raw = "external".into();
    assert_eq!(resolve_ok(external).await.organization.id, ORG);
    for bad_kind in ["Internal", "partner", ""] {
        let mut facts = personal_facts();
        facts.candidate_organizations[0].org_type_raw = bad_kind.into();
        assert_eq!(
            reason_of(facts).await,
            ChainReason::OrganizationKindInvalid,
            "kind={bad_kind:?}"
        );
    }

    // 判定顺序：密钥状态（停用 > 封禁 > 到期 > 到期解析）优先。
    let mut facts = personal_facts();
    let key = facts.key.as_mut().unwrap();
    key.active = false;
    key.banned = Some(true);
    key.expiry_raw = Some(rfc3339_in(-172_800));
    assert_eq!(reason_of(facts).await, ChainReason::KeyDisabled);

    let mut facts = personal_facts();
    let key = facts.key.as_mut().unwrap();
    key.banned = Some(true);
    key.expiry_raw = Some(rfc3339_in(-172_800));
    assert_eq!(reason_of(facts).await, ChainReason::KeyBlocked);

    let mut facts = service_account_facts();
    facts.key.as_mut().unwrap().expiry_raw = Some("not-a-timestamp".into());
    facts.key.as_mut().unwrap().user_ref = Some(USER.into());
    assert_eq!(reason_of(facts).await, ChainReason::KeyExpiryInvalid);

    // 服务账号形状先于归属缺失。
    let mut facts = service_account_facts();
    let key = facts.key.as_mut().unwrap();
    key.user_ref = None;
    key.team_ref = None;
    key.agent_ref = None;
    key.service_account = Some(true);
    assert_eq!(reason_of(facts).await, ChainReason::ServiceAccountInvalid);

    // 归属缺失先于团队缺失；团队缺失先于项目检查。
    let mut facts = personal_facts();
    let key = facts.key.as_mut().unwrap();
    key.user_ref = None;
    key.organization_ref = None;
    key.agent_ref = None;
    assert_eq!(reason_of(facts).await, ChainReason::KeyOwnerMissing);

    let mut facts = team_member_facts();
    facts.subject.as_mut().unwrap().team = None;
    facts.key.as_mut().unwrap().project_ref = Some(PROJECT.into());
    assert_eq!(reason_of(facts).await, ChainReason::TeamMissing);

    // 项目检查先于 Agent 缺失；Agent 缺失先于组织检查。
    let mut facts = team_member_facts();
    facts.key.as_mut().unwrap().project_ref = Some(PROJECT.into());
    facts.key.as_mut().unwrap().agent_ref = Some(AGENT.into());
    assert_eq!(reason_of(facts).await, ChainReason::ProjectMissing);

    let mut facts = agent_facts();
    facts.subject.as_mut().unwrap().agent = None;
    facts.key.as_mut().unwrap().organization_ref = None;
    assert_eq!(reason_of(facts).await, ChainReason::AgentMissing);

    // 组织冲突先于组织缺失；组织缺失先于类型非法；类型非法先于租户不一致。
    let mut facts = team_member_facts();
    facts.key.as_mut().unwrap().organization_ref = Some(OTHER_ORG.into());
    facts.candidate_organizations.clear();
    assert_eq!(
        reason_of(facts).await,
        ChainReason::OrganizationTeamMismatch
    );

    let mut facts = personal_facts();
    facts.candidate_organizations.clear();
    assert_eq!(reason_of(facts).await, ChainReason::OrganizationMissing);

    let mut facts = personal_facts();
    facts.candidate_organizations[0].org_type_raw = "partner".into();
    facts.candidate_organizations[0].tenant = OTHER_TENANT.into();
    assert_eq!(reason_of(facts).await, ChainReason::OrganizationKindInvalid);

    // 租户不一致先于用户缺失/停用与成员关系。
    let mut facts = personal_facts();
    facts.candidate_organizations[0].tenant = OTHER_TENANT.into();
    facts.subject.as_mut().unwrap().user = None;
    assert_eq!(reason_of(facts).await, ChainReason::TenantMismatch);

    // 用户缺失先于成员关系缺失；用户停用先于成员关系缺失。
    let mut facts = personal_facts();
    facts.subject.as_mut().unwrap().user = None;
    facts
        .subject
        .as_mut()
        .unwrap()
        .org_membership_records
        .clear();
    assert_eq!(reason_of(facts).await, ChainReason::UserMissing);

    let mut facts = personal_facts();
    facts
        .subject
        .as_mut()
        .unwrap()
        .user
        .as_mut()
        .unwrap()
        .active = false;
    facts
        .subject
        .as_mut()
        .unwrap()
        .org_membership_records
        .clear();
    assert_eq!(reason_of(facts).await, ChainReason::UserDisabled);

    // 组织成员先于团队成员；团队成员检查先于启用标志。
    let mut facts = team_member_facts();
    facts
        .subject
        .as_mut()
        .unwrap()
        .org_membership_records
        .clear();
    facts
        .subject
        .as_mut()
        .unwrap()
        .team_membership_records
        .clear();
    assert_eq!(reason_of(facts).await, ChainReason::OrgMemberMissing);

    let mut facts = team_member_facts();
    facts
        .subject
        .as_mut()
        .unwrap()
        .team_membership_records
        .clear();
    facts
        .subject
        .as_mut()
        .unwrap()
        .team
        .as_mut()
        .unwrap()
        .active = false;
    assert_eq!(reason_of(facts).await, ChainReason::TeamMemberMissing);

    // 启用标志顺序：团队 > 项目 > Agent > 组织。
    let mut facts = team_member_facts();
    facts.key.as_mut().unwrap().project_ref = Some(PROJECT.into());
    facts.key.as_mut().unwrap().agent_ref = Some(AGENT.into());
    facts.subject.as_mut().unwrap().project = Some(project_active());
    facts.subject.as_mut().unwrap().agent = Some(agent_active());
    facts
        .subject
        .as_mut()
        .unwrap()
        .team
        .as_mut()
        .unwrap()
        .active = false;
    facts
        .subject
        .as_mut()
        .unwrap()
        .project
        .as_mut()
        .unwrap()
        .active = false;
    facts
        .subject
        .as_mut()
        .unwrap()
        .agent
        .as_mut()
        .unwrap()
        .active = false;
    facts.candidate_organizations[0].active = false;
    assert_eq!(reason_of(facts).await, ChainReason::TeamDisabled);

    let mut facts = team_member_facts();
    facts.key.as_mut().unwrap().project_ref = Some(PROJECT.into());
    facts.key.as_mut().unwrap().agent_ref = Some(AGENT.into());
    facts.subject.as_mut().unwrap().project = Some(project_active());
    facts.subject.as_mut().unwrap().agent = Some(agent_active());
    facts
        .subject
        .as_mut()
        .unwrap()
        .project
        .as_mut()
        .unwrap()
        .active = false;
    facts
        .subject
        .as_mut()
        .unwrap()
        .agent
        .as_mut()
        .unwrap()
        .active = false;
    facts.candidate_organizations[0].active = false;
    assert_eq!(reason_of(facts).await, ChainReason::ProjectDisabled);

    let mut facts = team_member_facts();
    facts.key.as_mut().unwrap().agent_ref = Some(AGENT.into());
    facts.subject.as_mut().unwrap().agent = Some(agent_active());
    facts
        .subject
        .as_mut()
        .unwrap()
        .agent
        .as_mut()
        .unwrap()
        .active = false;
    facts.candidate_organizations[0].active = false;
    assert_eq!(reason_of(facts).await, ChainReason::AgentDisabled);

    // 原因词表 27 项保持稳定且唯一（24 个断链 + malformed/unknown/store_unavailable）。
    let mut vocabulary: BTreeSet<&str> = BTreeSet::new();
    vocabulary.insert(IdentityFailure::Malformed.reason());
    vocabulary.insert(IdentityFailure::UnknownKey.reason());
    vocabulary.insert(IdentityFailure::StoreUnavailable.reason());
    for (reason, expected) in REASON_TABLE {
        assert_eq!(
            IdentityFailure::ChainBroken(reason).reason(),
            expected,
            "原因词表漂移：{reason:?}"
        );
        vocabulary.insert(expected);
    }
    assert_eq!(
        IdentityFailure::Malformed.reason(),
        "malformed_authorization"
    );
    assert_eq!(IdentityFailure::UnknownKey.reason(), "unknown_key");
    assert_eq!(
        IdentityFailure::StoreUnavailable.reason(),
        "store_unavailable"
    );
    assert_eq!(vocabulary.len(), 27, "原因词表必须是 27 项且互不相同");
}
