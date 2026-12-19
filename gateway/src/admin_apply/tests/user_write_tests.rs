use super::org_write_tests::{audit_column, change, registry_pool};
use super::*;

/// 身份库：v7 关键表（users / organization_memberships）再加上组织表。
async fn keys_pool(with_model_tables: bool) -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    let mut ddls = vec![
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE subjects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, org_id TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL)",
    ];
    if with_model_tables {
        ddls.push("CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, login_name TEXT, display_name TEXT, password_hash TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL, must_change_password INTEGER NOT NULL DEFAULT 0, user_role TEXT, budget_id TEXT, spend_micros INTEGER NOT NULL DEFAULT 0, last_login_at TEXT, name TEXT, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT)");
        ddls.push("CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL, enabled INTEGER NOT NULL, spend_micros INTEGER NOT NULL DEFAULT 0, budget_id TEXT, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT, PRIMARY KEY (user_id, organization_id))");
    }
    for ddl in ddls {
        sqlx::query(ddl).execute(&pool).await.unwrap();
    }
    pool
}

async fn seed_org(pool: &SqlitePool, id: &str, tenant: &str) {
    sqlx::query(
        "INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES (?1, ?2, 'internal', 1)",
    )
    .bind(id)
    .bind(tenant)
    .execute(pool)
    .await
    .unwrap();
}

async fn seed_user(pool: &SqlitePool, id: &str, tenant: &str) {
    sqlx::query("INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES (?1, ?2, 'internal', 1, 'active')")
        .bind(id)
        .bind(tenant)
        .execute(pool)
        .await
        .unwrap();
}

fn user_op(id: &str, display_name: Option<&str>, enabled: bool, status: &str) -> Op {
    Op::UserUpsert {
        id: id.into(),
        tenant_id: "t1".into(),
        kind: "internal".into(),
        login_name: Some("zhangsan".into()),
        display_name: display_name.map(Into::into),
        enabled,
        status: status.into(),
    }
}

fn member_op(user_id: &str, org_id: &str, role: &str, enabled: bool) -> Op {
    Op::OrgMemberUpsert {
        user_id: user_id.into(),
        organization_id: org_id.into(),
        user_role: role.into(),
        enabled,
    }
}

async fn user_row(pool: &SqlitePool, id: &str) -> Option<(String, Option<String>, bool, String)> {
    let row =
        sqlx::query("SELECT tenant_id, display_name, enabled, status FROM users WHERE id = ?1")
            .bind(id)
            .fetch_optional(pool)
            .await
            .unwrap()?;
    Some((
        row.get("tenant_id"),
        row.get("display_name"),
        row.get::<i64, _>("enabled") != 0,
        row.get("status"),
    ))
}

async fn member_row(pool: &SqlitePool, user_id: &str, org_id: &str) -> Option<(String, bool)> {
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

#[tokio::test]
async fn user_upsert_lands_updates_and_is_audited_as_permission() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert!(display.users && display.org_memberships);

    let created = apply_keys(
        &registry,
        &keys,
        &change(
            "c_user_1",
            vec![user_op("u1", Some("张三"), true, "active")],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(created.ok, "{:?}", created.errors);
    assert!(!created.reload_required);
    assert_eq!(
        user_row(&keys, "u1").await,
        Some(("t1".into(), Some("张三".into()), true, "active".into()))
    );
    assert_eq!(
        audit_column(&registry, "c_user_1", "category").await,
        "permission"
    );

    let updated = apply_keys(
        &registry,
        &keys,
        &change(
            "c_user_2",
            vec![user_op("u1", Some("张三（新）"), true, "active")],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(updated.ok, "{:?}", updated.errors);
    assert_eq!(
        user_row(&keys, "u1").await,
        Some((
            "t1".into(),
            Some("张三（新）".into()),
            true,
            "active".into()
        ))
    );
    let diff: serde_json::Value =
        serde_json::from_str(&audit_column(&registry, "c_user_2", "changes_json").await).unwrap();
    assert_eq!(
        diff[0]["diff"]["display_name"],
        serde_json::json!(["张三", "张三（新）"])
    );

    // 类型与租户建好后不可修改
    let mut rekind = user_op("u1", None, true, "active");
    if let Op::UserUpsert { kind, .. } = &mut rekind {
        *kind = "external".into();
    }
    let report = apply_keys(&registry, &keys, &change("c_user_3", vec![rekind]), display)
        .await
        .unwrap();
    assert!(!report.ok);
    assert!(report
        .errors
        .iter()
        .any(|e| e.contains("用户类型建好后不可修改")));
    let mut retenant = user_op("u1", None, true, "active");
    if let Op::UserUpsert { tenant_id, .. } = &mut retenant {
        *tenant_id = "t2".into();
    }
    let report = apply_keys(
        &registry,
        &keys,
        &change("c_user_4", vec![retenant]),
        display,
    )
    .await
    .unwrap();
    assert!(!report.ok);
    assert!(report
        .errors
        .iter()
        .any(|e| e.contains("用户所属租户建好后不可修改")));
    assert_eq!(
        user_row(&keys, "u1").await,
        Some((
            ("t1".into()),
            Some("张三（新）".into()),
            true,
            "active".into()
        )),
        "被拒绝的变更不得改动数据"
    );
}

#[tokio::test]
async fn user_disable_and_enable_toggle_the_flags() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_user(&keys, "u1", "t1").await;

    let disabled = apply_keys(
        &registry,
        &keys,
        &change("c_user_5", vec![Op::UserDisable { id: "u1".into() }]),
        display,
    )
    .await
    .unwrap();
    assert!(disabled.ok, "{:?}", disabled.errors);
    assert_eq!(
        user_row(&keys, "u1").await,
        Some(("t1".into(), None, false, "disabled".into()))
    );

    let enabled = apply_keys(
        &registry,
        &keys,
        &change("c_user_6", vec![Op::UserEnable { id: "u1".into() }]),
        display,
    )
    .await
    .unwrap();
    assert!(enabled.ok, "{:?}", enabled.errors);
    assert_eq!(
        user_row(&keys, "u1").await,
        Some(("t1".into(), None, true, "active".into()))
    );

    let missing = apply_keys(
        &registry,
        &keys,
        &change("c_user_7", vec![Op::UserDisable { id: "nope".into() }]),
        display,
    )
    .await
    .unwrap();
    assert!(!missing.ok);
    assert!(missing.errors.iter().any(|e| e.contains("用户不存在")));
}

#[tokio::test]
async fn org_member_upsert_checks_user_and_org_tenant() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_org(&keys, "org-a", "t1").await;
    seed_org(&keys, "org-b", "t2").await;
    seed_user(&keys, "u1", "t1").await;

    let ok = apply_keys(
        &registry,
        &keys,
        &change(
            "c_mem_1",
            vec![member_op("u1", "org-a", "org_member", true)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(ok.ok, "{:?}", ok.errors);
    assert_eq!(
        member_row(&keys, "u1", "org-a").await,
        Some(("org_member".into(), true))
    );

    let missing_user = apply_keys(
        &registry,
        &keys,
        &change(
            "c_mem_2",
            vec![member_op("nope", "org-a", "org_member", true)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!missing_user.ok);
    assert!(missing_user.errors.iter().any(|e| e.contains("用户不存在")));

    let missing_org = apply_keys(
        &registry,
        &keys,
        &change("c_mem_3", vec![member_op("u1", "nope", "org_member", true)]),
        display,
    )
    .await
    .unwrap();
    assert!(!missing_org.ok);
    assert!(missing_org.errors.iter().any(|e| e.contains("组织不存在")));

    let cross_tenant = apply_keys(
        &registry,
        &keys,
        &change(
            "c_mem_4",
            vec![member_op("u1", "org-b", "org_member", true)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!cross_tenant.ok);
    assert!(cross_tenant
        .errors
        .iter()
        .any(|e| e.contains("必须在同一个租户")));
    assert!(member_row(&keys, "u1", "org-b").await.is_none());
}

#[tokio::test]
async fn last_enabled_org_admin_is_protected() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_org(&keys, "org-a", "t1").await;
    seed_user(&keys, "u1", "t1").await;
    seed_user(&keys, "u2", "t1").await;

    for (change_id, op) in [
        ("c_adm_1", member_op("u1", "org-a", "org_admin", true)),
        ("c_adm_2", member_op("u2", "org-a", "org_member", true)),
    ] {
        let report = apply_keys(&registry, &keys, &change(change_id, vec![op]), display)
            .await
            .unwrap();
        assert!(report.ok, "{:?}", report.errors);
    }

    // 唯一的启用管理员不能被移除、停用或降级
    for (change_id, op) in [
        (
            "c_adm_3",
            Op::OrgMemberRemove {
                user_id: "u1".into(),
                organization_id: "org-a".into(),
            },
        ),
        ("c_adm_4", member_op("u1", "org-a", "org_admin", false)),
        ("c_adm_5", member_op("u1", "org-a", "org_member", true)),
    ] {
        let report = apply_keys(&registry, &keys, &change(change_id, vec![op]), display)
            .await
            .unwrap();
        assert!(!report.ok, "{change_id} 应被拒绝");
        assert!(
            report
                .errors
                .iter()
                .any(|e| e.contains("至少保留一个启用中的组织管理员")),
            "{change_id}: {:?}",
            report.errors
        );
    }
    assert_eq!(
        member_row(&keys, "u1", "org-a").await,
        Some(("org_admin".into(), true))
    );

    // 先把 u2 提为管理员，再降级 u1 就允许了
    let promoted = apply_keys(
        &registry,
        &keys,
        &change("c_adm_6", vec![member_op("u2", "org-a", "org_admin", true)]),
        display,
    )
    .await
    .unwrap();
    assert!(promoted.ok, "{:?}", promoted.errors);
    let demoted = apply_keys(
        &registry,
        &keys,
        &change(
            "c_adm_7",
            vec![member_op("u1", "org-a", "org_member", true)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(demoted.ok, "{:?}", demoted.errors);
    assert_eq!(
        member_row(&keys, "u1", "org-a").await,
        Some(("org_member".into(), true))
    );

    // 移除不存在的成员关系按被拒绝处理
    let missing = apply_keys(
        &registry,
        &keys,
        &change(
            "c_adm_8",
            vec![Op::OrgMemberRemove {
                user_id: "u2".into(),
                organization_id: "org-missing".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!missing.ok);
    assert!(missing
        .errors
        .iter()
        .any(|e| e.contains("组织成员关系不存在")));
}

#[tokio::test]
async fn old_keys_store_without_new_tables_is_refused_with_migration_advice() {
    let registry = registry_pool().await;
    let keys = keys_pool(false).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert!(!display.users && !display.org_memberships);

    let report = apply_keys(
        &registry,
        &keys,
        &change("c_user_old", vec![user_op("u1", None, true, "active")]),
        display,
    )
    .await
    .unwrap();
    assert!(!report.ok);
    let message = report.errors.join("；");
    assert!(message.contains("身份库缺少用户表"), "{message}");
    assert!(message.contains("admin migrate --keys"), "{message}");

    let report = apply_keys(
        &registry,
        &keys,
        &change(
            "c_mem_old",
            vec![member_op("u1", "org-a", "org_member", true)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!report.ok);
    let message = report.errors.join("；");
    assert!(message.contains("身份库缺少组织成员表"), "{message}");
    assert!(message.contains("admin migrate --keys"), "{message}");
}

#[tokio::test]
async fn legacy_subject_ops_mirror_person_into_users_and_org_memberships() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_org(&keys, "org-a", "t1").await;
    let report = apply_keys(
        &registry,
        &keys,
        &change(
            "c_sub_mirror_1",
            vec![Op::SubjectUpsert {
                id: "subj-m".into(),
                tenant_id: "t1".into(),
                kind: "person".into(),
                org_id: "org-a".into(),
                enabled: true,
                name: None,
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(report.ok, "{:?}", report.errors);
    let user_enabled: i64 = sqlx::query_scalar("SELECT enabled FROM users WHERE id='subj-m'")
        .fetch_one(&keys)
        .await
        .unwrap();
    assert_eq!(user_enabled, 1);
    let member_enabled: i64 = sqlx::query_scalar(
        "SELECT enabled FROM organization_memberships WHERE user_id='subj-m' AND organization_id='org-a'",
    )
    .fetch_one(&keys)
    .await
    .unwrap();
    assert_eq!(member_enabled, 1);

    let disabled = apply_keys(
        &registry,
        &keys,
        &change(
            "c_sub_mirror_2",
            vec![Op::SubjectDisable {
                id: "subj-m".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(disabled.ok, "{:?}", disabled.errors);
    let user_status: (i64, String) =
        sqlx::query_as("SELECT enabled, status FROM users WHERE id='subj-m'")
            .fetch_one(&keys)
            .await
            .unwrap();
    assert_eq!(user_status, (0, "disabled".into()));

    let restored = apply_keys(
        &registry,
        &keys,
        &change(
            "c_sub_mirror_3",
            vec![Op::SubjectUpsert {
                id: "subj-m".into(),
                tenant_id: "t1".into(),
                kind: "person".into(),
                org_id: "org-a".into(),
                enabled: true,
                name: None,
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(restored.ok, "{:?}", restored.errors);
    let user_status: (i64, String) =
        sqlx::query_as("SELECT enabled, status FROM users WHERE id='subj-m'")
            .fetch_one(&keys)
            .await
            .unwrap();
    assert_eq!(user_status, (1, "active".into()));
}
