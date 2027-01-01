//! #139 最后一名启用组织管理员全路径保护（网关 admin_apply 层）。
//!
//! 覆盖：启用中组织管理员口径（成员关系启用 + org_admin + 用户启用）、user.disable /
//! user.upsert 跨组织检查、org.member.* 复用修正口径、已停用组织不豁免、存量 0 管理员不阻塞、
//! 预览与应用双点拒绝且零回滚、提升第二名启用管理员后成功并留审计、既有删除/合并引用守卫回归。
//! 本文件只放测试与夹具，不改运行代码。

use super::org_write_tests::{audit_column, audit_rows, change, registry_pool};
use super::*;

async fn keys_pool() -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    for ddl in [
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, login_name TEXT, display_name TEXT, password_hash TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL, must_change_password INTEGER NOT NULL DEFAULT 0, user_role TEXT, budget_id TEXT, spend_micros INTEGER NOT NULL DEFAULT 0, last_login_at TEXT, name TEXT, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT)",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL, enabled INTEGER NOT NULL, spend_micros INTEGER NOT NULL DEFAULT 0, budget_id TEXT, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
        // #137：用户写操作要求完整身份模型（六核心表 + virtual_keys 六归属列）。
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
    ] {
        sqlx::query(ddl).execute(&pool).await.unwrap();
    }
    pool
}

async fn seed_org(pool: &SqlitePool, id: &str, enabled: bool) {
    sqlx::query(
        "INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES (?1, 't1', 'internal', ?2)",
    )
    .bind(id)
    .bind(if enabled { 1_i64 } else { 0_i64 })
    .execute(pool)
    .await
    .unwrap();
}

async fn seed_user(pool: &SqlitePool, id: &str, enabled: bool, status: &str) {
    sqlx::query(
        "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES (?1, 't1', 'internal', ?1, ?1, ?2, ?3)",
    )
    .bind(id)
    .bind(if enabled { 1_i64 } else { 0_i64 })
    .bind(status)
    .execute(pool)
    .await
    .unwrap();
}

async fn seed_member(pool: &SqlitePool, user_id: &str, org_id: &str, role: &str, enabled: bool) {
    sqlx::query(
        "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (?1, ?2, ?3, ?4)",
    )
    .bind(user_id)
    .bind(org_id)
    .bind(role)
    .bind(if enabled { 1_i64 } else { 0_i64 })
    .execute(pool)
    .await
    .unwrap();
}

async fn seed_key(pool: &SqlitePool, id: &str, user_id: &str) {
    sqlx::query(
        "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, is_service_account) VALUES (?1, 't1', ?1, 1, ?2, 0)",
    )
    .bind(id)
    .bind(user_id)
    .execute(pool)
    .await
    .unwrap();
}

fn member_op(user_id: &str, org_id: &str, role: &str, enabled: bool) -> Op {
    Op::OrgMemberUpsert {
        user_id: user_id.into(),
        organization_id: org_id.into(),
        user_role: role.into(),
        enabled,
    }
}

fn user_upsert_op(id: &str, enabled: bool, status: &str) -> Op {
    Op::UserUpsert {
        id: id.into(),
        tenant_id: "t1".into(),
        kind: "internal".into(),
        login_name: Some(id.into()),
        display_name: Some(id.into()),
        enabled,
        status: status.into(),
    }
}

async fn user_state(pool: &SqlitePool, id: &str) -> Option<(bool, String)> {
    let row = sqlx::query("SELECT enabled, status FROM users WHERE id = ?1")
        .bind(id)
        .fetch_optional(pool)
        .await
        .unwrap()?;
    Some((row.get::<i64, _>("enabled") != 0, row.get("status")))
}

async fn member_state(pool: &SqlitePool, user_id: &str, org_id: &str) -> Option<(String, bool)> {
    let row = sqlx::query(
        "SELECT user_role, enabled FROM organization_memberships WHERE user_id = ?1 AND organization_id = ?2",
    )
    .bind(user_id)
    .bind(org_id)
    .fetch_optional(pool)
    .await
    .unwrap()?;
    Some((row.get("user_role"), row.get::<i64, _>("enabled") != 0))
}

async fn key_enabled(pool: &SqlitePool, id: &str) -> bool {
    let row = sqlx::query("SELECT enabled FROM virtual_keys WHERE id = ?1")
        .bind(id)
        .fetch_one(pool)
        .await
        .unwrap();
    row.get::<i64, _>("enabled") != 0
}

async fn org_enabled(pool: &SqlitePool, id: &str) -> bool {
    let row = sqlx::query("SELECT enabled FROM organizations WHERE id = ?1")
        .bind(id)
        .fetch_one(pool)
        .await
        .unwrap();
    row.get::<i64, _>("enabled") != 0
}

fn has_error(report: &Report, message: &str) -> bool {
    report.errors.iter().any(|item| item.contains(message))
}

#[tokio::test]
async fn user_disable_rejects_last_enabled_org_admin_on_plan_and_apply() {
    let registry = registry_pool().await;
    let keys = keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert!(
        display.users && display.org_memberships && display.key.ownership_ready(),
        "夹具身份模型应就绪"
    );
    seed_org(&keys, "org-a", true).await;
    seed_user(&keys, "u1", true, "active").await;
    seed_user(&keys, "u2", true, "active").await;
    seed_member(&keys, "u1", "org-a", "org_admin", true).await;
    seed_member(&keys, "u2", "org-a", "org_member", true).await;
    seed_key(&keys, "k-u1", "u1").await;

    let doc = change(
        "c139_disable_plan",
        vec![Op::UserDisable { id: "u1".into() }],
    );
    let (plan, _) = plan_keys(&keys, &doc, display, false).await.unwrap();
    assert!(!plan.ok, "预览阶段应拒绝停用最后一名启用组织管理员");
    assert!(has_error(&plan, "至少保留一个启用中的组织管理员：org-a"));
    assert_eq!(audit_rows(&registry).await, 0, "预览不写审计");
    assert_eq!(user_state(&keys, "u1").await, Some((true, "active".into())));
    assert!(key_enabled(&keys, "k-u1").await);

    let report = apply_keys(&registry, &keys, &doc, display).await.unwrap();
    assert!(!report.ok, "应用阶段重查后仍应拒绝");
    assert_eq!(report.exit_code, 2);
    assert!(has_error(&report, "至少保留一个启用中的组织管理员：org-a"));
    assert_eq!(
        user_state(&keys, "u1").await,
        Some((true, "active".into())),
        "被拒绝的停用不得改动用户"
    );
    assert!(
        key_enabled(&keys, "k-u1").await,
        "被拒绝的停用不得级联停用密钥"
    );
    assert_eq!(
        member_state(&keys, "u1", "org-a").await,
        Some(("org_admin".into(), true))
    );
    assert_eq!(
        audit_column(&registry, "c139_disable_plan", "result").await,
        "rejected"
    );
    assert_eq!(
        audit_column(&registry, "c139_disable_plan", "changes_json").await,
        "[]"
    );
}

#[tokio::test]
async fn user_upsert_disabling_last_enabled_org_admin_is_rejected_and_second_admin_allows() {
    let registry = registry_pool().await;
    let keys = keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_org(&keys, "org-a", true).await;
    seed_user(&keys, "u1", true, "active").await;
    seed_user(&keys, "u2", true, "active").await;
    seed_member(&keys, "u1", "org-a", "org_admin", true).await;
    seed_member(&keys, "u2", "org-a", "org_member", true).await;
    seed_key(&keys, "k-u1", "u1").await;

    // 停用用户的两类输入（enabled=false 或 status='disabled'）都要触发最后管理员检查。
    for (change_id, op) in [
        ("c139_upsert_off", user_upsert_op("u1", false, "disabled")),
        ("c139_upsert_status", user_upsert_op("u1", true, "disabled")),
    ] {
        let report = apply_keys(&registry, &keys, &change(change_id, vec![op]), display)
            .await
            .unwrap();
        assert!(!report.ok, "{change_id} 应被拒绝");
        assert!(
            has_error(&report, "至少保留一个启用中的组织管理员：org-a"),
            "{change_id}: {:?}",
            report.errors
        );
        assert_eq!(
            user_state(&keys, "u1").await,
            Some((true, "active".into())),
            "{change_id} 被拒后用户保持启用"
        );
        assert_eq!(
            audit_column(&registry, change_id, "result").await,
            "rejected"
        );
    }

    // 保持启用不拦。
    let kept = apply_keys(
        &registry,
        &keys,
        &change(
            "c139_upsert_keep",
            vec![user_upsert_op("u1", true, "active")],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(kept.ok, "{:?}", kept.errors);

    // 先提升第二名启用组织管理员，再停用 u1 成功并留 applied 审计。
    let promoted = apply_keys(
        &registry,
        &keys,
        &change(
            "c139_upsert_promote",
            vec![member_op("u2", "org-a", "org_admin", true)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(promoted.ok, "{:?}", promoted.errors);
    assert_eq!(
        audit_column(&registry, "c139_upsert_promote", "result").await,
        "applied"
    );

    let disabled = apply_keys(
        &registry,
        &keys,
        &change(
            "c139_upsert_after_promote",
            vec![user_upsert_op("u1", false, "disabled")],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(disabled.ok, "{:?}", disabled.errors);
    assert_eq!(
        user_state(&keys, "u1").await,
        Some((false, "disabled".into()))
    );
    assert_eq!(
        audit_column(&registry, "c139_upsert_after_promote", "category").await,
        "permission"
    );
    assert_eq!(
        audit_column(&registry, "c139_upsert_after_promote", "result").await,
        "applied"
    );
}

#[tokio::test]
async fn user_disable_checks_each_org_that_would_lose_its_last_enabled_admin() {
    let registry = registry_pool().await;
    let keys = keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;
    for org in ["org-a", "org-b", "org-c"] {
        seed_org(&keys, org, true).await;
    }
    for user in ["u1", "u2", "u3", "u4"] {
        seed_user(&keys, user, true, "active").await;
    }
    // u1 同时是 org-a、org-b 的唯一启用管理员；org-c 还有 u3 也在担任启用管理员。
    seed_member(&keys, "u1", "org-a", "org_admin", true).await;
    seed_member(&keys, "u1", "org-b", "org_admin", true).await;
    seed_member(&keys, "u2", "org-a", "org_member", true).await;
    seed_member(&keys, "u4", "org-b", "org_member", true).await;
    seed_member(&keys, "u1", "org-c", "org_admin", true).await;
    seed_member(&keys, "u3", "org-c", "org_admin", true).await;

    let report = apply_keys(
        &registry,
        &keys,
        &change("c139_multi_1", vec![Op::UserDisable { id: "u1".into() }]),
        display,
    )
    .await
    .unwrap();
    assert!(!report.ok);
    assert!(has_error(&report, "至少保留一个启用中的组织管理员：org-a"));
    assert!(has_error(&report, "至少保留一个启用中的组织管理员：org-b"));
    assert!(
        !has_error(&report, "org-c"),
        "仍有其他启用管理员的组织不应报错：{:?}",
        report.errors
    );
    assert_eq!(user_state(&keys, "u1").await, Some((true, "active".into())));

    // 只补 org-a 的第二名管理员：仍因 org-b 被拒，且只报 org-b。
    let promoted_a = apply_keys(
        &registry,
        &keys,
        &change(
            "c139_multi_2",
            vec![member_op("u2", "org-a", "org_admin", true)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(promoted_a.ok, "{:?}", promoted_a.errors);
    let still_blocked = apply_keys(
        &registry,
        &keys,
        &change("c139_multi_3", vec![Op::UserDisable { id: "u1".into() }]),
        display,
    )
    .await
    .unwrap();
    assert!(!still_blocked.ok);
    assert!(has_error(
        &still_blocked,
        "至少保留一个启用中的组织管理员：org-b"
    ));
    assert!(
        !has_error(&still_blocked, "org-a"),
        "{:?}",
        still_blocked.errors
    );

    // 再补 org-b：停用成功并记 applied 审计。
    let promoted_b = apply_keys(
        &registry,
        &keys,
        &change(
            "c139_multi_4",
            vec![member_op("u4", "org-b", "org_admin", true)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(promoted_b.ok, "{:?}", promoted_b.errors);
    let disabled = apply_keys(
        &registry,
        &keys,
        &change("c139_multi_5", vec![Op::UserDisable { id: "u1".into() }]),
        display,
    )
    .await
    .unwrap();
    assert!(disabled.ok, "{:?}", disabled.errors);
    assert_eq!(
        user_state(&keys, "u1").await,
        Some((false, "disabled".into()))
    );
    assert_eq!(
        audit_column(&registry, "c139_multi_5", "result").await,
        "applied"
    );
    assert_eq!(
        audit_column(&registry, "c139_multi_5", "category").await,
        "permission"
    );
}

#[tokio::test]
async fn disabled_or_non_admin_memberships_do_not_count_as_enabled_org_admins() {
    let registry = registry_pool().await;
    let keys = keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_org(&keys, "org-a", true).await;
    seed_org(&keys, "org-b", true).await;
    seed_user(&keys, "u1", true, "active").await;
    seed_user(&keys, "u2", false, "disabled").await;
    seed_user(&keys, "u3", true, "active").await;
    seed_user(&keys, "u4", true, "active").await;
    seed_user(&keys, "u5", false, "disabled").await;
    seed_user(&keys, "u6", true, "active").await;
    // org-a：u2 的成员关系是启用的 org_admin，但用户已停用；u3 的成员关系停用；u4 只是成员。
    seed_member(&keys, "u1", "org-a", "org_admin", true).await;
    seed_member(&keys, "u2", "org-a", "org_admin", true).await;
    seed_member(&keys, "u3", "org-a", "org_admin", false).await;
    seed_member(&keys, "u4", "org-a", "org_member", true).await;

    for (change_id, op) in [
        (
            "c139_rule_remove",
            Op::OrgMemberRemove {
                user_id: "u1".into(),
                organization_id: "org-a".into(),
            },
        ),
        (
            "c139_rule_demote",
            member_op("u1", "org-a", "org_member", true),
        ),
        (
            "c139_rule_member_off",
            member_op("u1", "org-a", "org_admin", false),
        ),
        ("c139_rule_user_off", Op::UserDisable { id: "u1".into() }),
    ] {
        let report = apply_keys(&registry, &keys, &change(change_id, vec![op]), display)
            .await
            .unwrap();
        assert!(!report.ok, "{change_id} 应被拒绝");
        assert!(
            has_error(&report, "至少保留一个启用中的组织管理员：org-a"),
            "{change_id}: {:?}",
            report.errors
        );
        assert_eq!(
            member_state(&keys, "u1", "org-a").await,
            Some(("org_admin".into(), true)),
            "{change_id} 零变化"
        );
    }
    assert_eq!(user_state(&keys, "u1").await, Some((true, "active".into())));

    // 存量 0 名启用管理员：移除/停用已停用用户的管理员成员关系不被额外阻塞。
    seed_member(&keys, "u5", "org-b", "org_admin", true).await;
    let remove_stock = apply_keys(
        &registry,
        &keys,
        &change(
            "c139_stock_remove",
            vec![Op::OrgMemberRemove {
                user_id: "u5".into(),
                organization_id: "org-b".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(remove_stock.ok, "{:?}", remove_stock.errors);
    assert_eq!(member_state(&keys, "u5", "org-b").await, None);
    assert_eq!(
        audit_column(&registry, "c139_stock_remove", "result").await,
        "applied"
    );

    // 成员关系已停用的启用用户不受保护。
    seed_member(&keys, "u6", "org-b", "org_admin", false).await;
    let disable_u6 = apply_keys(
        &registry,
        &keys,
        &change(
            "c139_member_off_user",
            vec![Op::UserDisable { id: "u6".into() }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(disable_u6.ok, "{:?}", disable_u6.errors);
    assert_eq!(
        user_state(&keys, "u6").await,
        Some((false, "disabled".into()))
    );
}

#[tokio::test]
async fn org_disable_does_not_trigger_last_admin_rule_and_disabled_org_still_counts() {
    let registry = registry_pool().await;
    let keys = keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_org(&keys, "org-a", true).await;
    seed_user(&keys, "u1", true, "active").await;
    seed_member(&keys, "u1", "org-a", "org_admin", true).await;

    let disabled_org = apply_keys(
        &registry,
        &keys,
        &change(
            "c139_org_disable",
            vec![Op::OrgDisable { id: "org-a".into() }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(
        disabled_org.ok,
        "停用组织本身不触发最后管理员规则：{:?}",
        disabled_org.errors
    );
    assert!(!org_enabled(&keys, "org-a").await);
    assert_eq!(
        audit_column(&registry, "c139_org_disable", "result").await,
        "applied"
    );

    // 组织启停状态不参与计数：已停用组织里的唯一启用管理员仍受保护。
    let user_off = apply_keys(
        &registry,
        &keys,
        &change(
            "c139_org_off_user",
            vec![Op::UserDisable { id: "u1".into() }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!user_off.ok);
    assert!(has_error(
        &user_off,
        "至少保留一个启用中的组织管理员：org-a"
    ));
    let member_off = apply_keys(
        &registry,
        &keys,
        &change(
            "c139_org_off_member",
            vec![Op::OrgMemberRemove {
                user_id: "u1".into(),
                organization_id: "org-a".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!member_off.ok);
    assert!(has_error(
        &member_off,
        "至少保留一个启用中的组织管理员：org-a"
    ));
    assert_eq!(
        member_state(&keys, "u1", "org-a").await,
        Some(("org_admin".into(), true))
    );
}

#[tokio::test]
async fn last_admin_protections_lift_for_member_ops_after_second_enabled_admin_promoted() {
    let registry = registry_pool().await;
    let keys = keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_org(&keys, "org-a", true).await;
    for user in ["u1", "u2"] {
        seed_user(&keys, user, true, "active").await;
    }
    seed_member(&keys, "u1", "org-a", "org_admin", true).await;
    seed_member(&keys, "u2", "org-a", "org_member", true).await;

    let promoted = apply_keys(
        &registry,
        &keys,
        &change(
            "c139_promote_1",
            vec![member_op("u2", "org-a", "org_admin", true)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(promoted.ok, "{:?}", promoted.errors);

    // 降级、停用成员关系、移除最后管理员在提升第二名管理员后逐一成功并留审计。
    for (change_id, op, expected) in [
        (
            "c139_promote_demote",
            member_op("u1", "org-a", "org_member", true),
            Some(("org_member".to_string(), true)),
        ),
        (
            "c139_promote_member_off",
            member_op("u1", "org-a", "org_admin", false),
            Some(("org_admin".to_string(), false)),
        ),
        (
            "c139_promote_remove",
            Op::OrgMemberRemove {
                user_id: "u1".into(),
                organization_id: "org-a".into(),
            },
            None,
        ),
    ] {
        if change_id == "c139_promote_member_off" {
            // 先把 u1 提回启用管理员，再停用其成员关系。
            let repromote = apply_keys(
                &registry,
                &keys,
                &change(
                    "c139_promote_repromote",
                    vec![member_op("u1", "org-a", "org_admin", true)],
                ),
                display,
            )
            .await
            .unwrap();
            assert!(repromote.ok, "{:?}", repromote.errors);
        }
        let report = apply_keys(&registry, &keys, &change(change_id, vec![op]), display)
            .await
            .unwrap();
        assert!(report.ok, "{change_id}: {:?}", report.errors);
        assert_eq!(
            member_state(&keys, "u1", "org-a").await,
            expected,
            "{change_id}"
        );
        assert_eq!(
            audit_column(&registry, change_id, "result").await,
            "applied"
        );
        assert_eq!(
            audit_column(&registry, change_id, "category").await,
            "permission"
        );
    }

    // 提升后 u2 成为唯一启用管理员，再被保护。
    let remove_sole = apply_keys(
        &registry,
        &keys,
        &change(
            "c139_promote_sole_blocked",
            vec![Op::OrgMemberRemove {
                user_id: "u2".into(),
                organization_id: "org-a".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!remove_sole.ok);
    assert!(has_error(
        &remove_sole,
        "至少保留一个启用中的组织管理员：org-a"
    ));
}

#[tokio::test]
async fn existing_delete_merge_and_reference_guards_regression() {
    let registry = registry_pool().await;
    let keys = keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_org(&keys, "org-a", true).await;
    for user in ["u1", "u2", "u3", "u4"] {
        seed_user(&keys, user, true, "active").await;
    }
    seed_user(&keys, "u5", false, "disabled").await;
    seed_member(&keys, "u1", "org-a", "org_admin", true).await;
    seed_member(&keys, "u2", "org-a", "org_member", true).await;
    seed_key(&keys, "k-u1", "u1").await;

    // user.delete / org.delete 的现有引用拒绝保持不变。
    let delete_user = apply_keys(
        &registry,
        &keys,
        &change(
            "c139_ref_user_delete",
            vec![Op::UserDelete { id: "u1".into() }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!delete_user.ok, "有成员关系/密钥引用的用户不能物理删除");
    assert_eq!(user_state(&keys, "u1").await, Some((true, "active".into())));
    let delete_org = apply_keys(
        &registry,
        &keys,
        &change(
            "c139_ref_org_delete",
            vec![Op::OrgDelete { id: "org-a".into() }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!delete_org.ok, "有成员关系的组织不能物理删除");
    assert!(org_enabled(&keys, "org-a").await);

    // user.merge 目标必须启用；合并后成员关系迁给目标并保留 org_admin。
    let merge_disabled_target = apply_keys(
        &registry,
        &keys,
        &change(
            "c139_ref_merge_bad",
            vec![Op::UserMerge {
                source_user_id: "u1".into(),
                target_user_id: "u5".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!merge_disabled_target.ok, "不能合并到已停用用户");
    assert_eq!(
        member_state(&keys, "u1", "org-a").await,
        Some(("org_admin".into(), true))
    );

    let merged = apply_keys(
        &registry,
        &keys,
        &change(
            "c139_ref_merge",
            vec![Op::UserMerge {
                source_user_id: "u1".into(),
                target_user_id: "u3".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(merged.ok, "{:?}", merged.errors);
    assert_eq!(user_state(&keys, "u1").await, None);
    assert_eq!(
        member_state(&keys, "u3", "org-a").await,
        Some(("org_admin".into(), true)),
        "合并后保留目标的管理员成员关系"
    );
    assert_eq!(
        audit_column(&registry, "c139_ref_merge", "result").await,
        "applied"
    );
}
