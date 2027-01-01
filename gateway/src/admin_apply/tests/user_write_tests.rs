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
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL)",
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

    let missing_enable = apply_keys(
        &registry,
        &keys,
        &change("c_user_8", vec![Op::UserEnable { id: "nope".into() }]),
        display,
    )
    .await
    .unwrap();
    assert!(!missing_enable.ok, "不存在的用户启用也应被拒");
    assert!(missing_enable
        .errors
        .iter()
        .any(|e| e.contains("用户不存在")));
    let (preview, _) = plan_keys(
        &keys,
        &change("c_user_9", vec![Op::UserEnable { id: "nope".into() }]),
        display,
        false,
    )
    .await
    .unwrap();
    assert!(!preview.ok, "不存在的用户启用预览也应被拒");
    assert!(preview.errors.iter().any(|e| e.contains("用户不存在")));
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
    // #137：用户写操作统一按完整身份模型就绪检查，提示保留「身份库缺少……admin migrate --keys」
    assert!(message.contains("身份库缺少"), "{message}");
    assert!(message.contains("users"), "{message}");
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

// ─── #137：内部用户启停不变量、级联审计与老库失败关闭 ───────────────────────────

/// 完整的新身份模型夹具：六张核心表 + virtual_keys 六列归属列。
async fn identity_pool_missing(
    missing_table: Option<&str>,
    missing_key_column: Option<&str>,
) -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    let key_columns = [
        "id TEXT PRIMARY KEY",
        "tenant_id TEXT NOT NULL",
        "key_hash TEXT NOT NULL UNIQUE",
        "enabled INTEGER NOT NULL",
        "expires_at TEXT",
        "key_prefix TEXT",
        "created_at TEXT",
        "note TEXT",
        "allowed_models TEXT",
        "blocked INTEGER NOT NULL DEFAULT 0",
        "key_alias TEXT",
        "user_id TEXT",
        "organization_id TEXT",
        "team_id TEXT",
        "project_id TEXT",
        "agent_id TEXT",
        "is_service_account INTEGER NOT NULL DEFAULT 0",
        "metadata TEXT",
    ];
    let key_ddl = key_columns
        .iter()
        .copied()
        .filter(|column| column.split_whitespace().next() != missing_key_column)
        .collect::<Vec<_>>()
        .join(", ");
    let tables: [(&str, String); 7] = [
        (
            "organizations",
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)".into(),
        ),
        (
            "users",
            "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, login_name TEXT, display_name TEXT, name TEXT, password_hash TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL)".into(),
        ),
        (
            "organization_memberships",
            "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))".into(),
        ),
        (
            "teams",
            "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL)".into(),
        ),
        (
            "team_memberships",
            "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))".into(),
        ),
        (
            "projects",
            "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL)".into(),
        ),
        (
            "agents",
            "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)".into(),
        ),
    ];
    for (name, ddl) in tables {
        if missing_table == Some(name) {
            continue;
        }
        sqlx::query(sqlx::AssertSqlSafe(ddl))
            .execute(&pool)
            .await
            .unwrap();
    }
    if missing_table != Some("virtual_keys") {
        let ddl = format!("CREATE TABLE virtual_keys ({key_ddl})");
        sqlx::query(sqlx::AssertSqlSafe(ddl))
            .execute(&pool)
            .await
            .unwrap();
    }
    pool
}

async fn full_identity_pool() -> SqlitePool {
    identity_pool_missing(None, None).await
}

async fn seed_identity_user(pool: &SqlitePool, id: &str, enabled: bool, status: &str) {
    sqlx::query(
        "INSERT INTO users (id, tenant_id, kind, login_name, display_name, password_hash, enabled, status) VALUES (?1, 't1', 'internal', ?1, ?1, 'SENTINEL-137-PW-HASH', ?2, ?3)",
    )
    .bind(id)
    .bind(i64::from(enabled))
    .bind(status)
    .execute(pool)
    .await
    .unwrap();
}

async fn key_enabled(pool: &SqlitePool, id: &str) -> bool {
    let enabled: i64 = sqlx::query_scalar("SELECT enabled FROM virtual_keys WHERE id = ?1")
        .bind(id)
        .fetch_one(pool)
        .await
        .unwrap();
    enabled != 0
}

async fn seed_identity_key(
    pool: &SqlitePool,
    id: &str,
    user_id: Option<&str>,
    team_id: Option<&str>,
    service_account: bool,
    enabled: bool,
) {
    sqlx::query(
        "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id, team_id, is_service_account) VALUES (?1, 't1', ?2, ?3, ?4, 'o1', ?5, ?6)",
    )
    .bind(id)
    .bind(format!("HASH-137-{id}"))
    .bind(i64::from(enabled))
    .bind(user_id)
    .bind(team_id)
    .bind(i64::from(service_account))
    .execute(pool)
    .await
    .unwrap();
}

#[tokio::test]
async fn user_upsert_rejects_contradictory_enabled_and_status() {
    let registry = registry_pool().await;
    let keys = full_identity_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert!(display.users && display.key.ownership_ready());
    seed_identity_user(&keys, "u1", true, "active").await;

    for (index, (enabled, status)) in [(true, "disabled"), (false, "active"), (true, "invited")]
        .into_iter()
        .enumerate()
    {
        let plan_doc = change(
            &format!("c_contra_plan_{index}"),
            vec![user_op("u1", Some("张三"), enabled, status)],
        );
        let (preview, _) = plan_keys(&keys, &plan_doc, display, false).await.unwrap();
        assert!(!preview.ok, "矛盾组合 {enabled}/{status} 的预览应被拒绝");
        let message = preview.errors.join("；");
        assert!(
            message.contains("启用") && message.contains("状态"),
            "矛盾原因要可读：{message}"
        );
        assert_eq!(
            user_row(&keys, "u1").await,
            Some(("t1".into(), Some("u1".into()), true, "active".into())),
            "预览被拒绝不改数据"
        );

        let apply_doc = change(
            &format!("c_contra_apply_{index}"),
            vec![user_op("u1", Some("改名"), enabled, status)],
        );
        let report = apply_keys(&registry, &keys, &apply_doc, display)
            .await
            .unwrap();
        assert!(!report.ok, "矛盾组合 {enabled}/{status} 的应用应被拒绝");
        let message = report.errors.join("；");
        assert!(
            message.contains("启用") && message.contains("状态"),
            "应用拒绝原因要可读：{message}"
        );
        assert_eq!(
            user_row(&keys, "u1").await,
            Some(("t1".into(), Some("u1".into()), true, "active".into())),
            "被拒绝的变更不得改动数据"
        );
        assert_eq!(
            audit_column(&registry, &format!("c_contra_apply_{index}"), "result").await,
            "rejected"
        );
    }
}

#[tokio::test]
async fn user_upsert_accepts_consistent_enabled_status_and_normalizes_old_row() {
    let registry = registry_pool().await;
    let keys = full_identity_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_identity_user(&keys, "u1", true, "active").await;

    for (index, (enabled, status)) in [(true, "active"), (false, "invited"), (false, "disabled")]
        .into_iter()
        .enumerate()
    {
        let id = format!("u-consistent-{index}");
        let doc = change(
            &format!("c_consistent_{index}"),
            vec![user_op(&id, Some("一致用户"), enabled, status)],
        );
        let report = apply_keys(&registry, &keys, &doc, display).await.unwrap();
        assert!(report.ok, "{:?}", report.errors);
        assert_eq!(
            user_row(&keys, &id).await,
            Some(("t1".into(), Some("一致用户".into()), enabled, status.into()))
        );
    }

    // 旧矛盾行（enabled=1 但 status=disabled）在下次编辑时按一致组合自然修正
    seed_identity_user(&keys, "u-old", true, "disabled").await;
    let fixed = apply_keys(
        &registry,
        &keys,
        &change(
            "c_normalize_old",
            vec![user_op("u-old", Some("归一"), false, "disabled")],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(fixed.ok, "{:?}", fixed.errors);
    assert_eq!(
        user_row(&keys, "u-old").await,
        Some(("t1".into(), Some("归一".into()), false, "disabled".into()))
    );

    // 旧矛盾行收到一致组合（enabled=true/status=active）允许修正回启用
    let reenabled = apply_keys(
        &registry,
        &keys,
        &change(
            "c_normalize_reenabled",
            vec![user_op("u-old", Some("又启用"), true, "active")],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(reenabled.ok, "{:?}", reenabled.errors);
    assert_eq!(
        user_row(&keys, "u-old").await,
        Some(("t1".into(), Some("又启用".into()), true, "active".into()))
    );
    let contradiction = apply_keys(
        &registry,
        &keys,
        &change(
            "c_normalize_rejected",
            vec![user_op("u-old", Some("拒绝"), false, "active")],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!contradiction.ok);
    assert_eq!(
        user_row(&keys, "u-old").await,
        Some(("t1".into(), Some("又启用".into()), true, "active".into())),
        "矛盾组合不得改动数据"
    );
}

#[tokio::test]
async fn user_disable_audit_lists_cascade_key_ids_and_keeps_report_shape() {
    let registry = registry_pool().await;
    let keys = full_identity_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_identity_user(&keys, "u1", true, "active").await;
    seed_identity_user(&keys, "u2", true, "active").await;
    seed_identity_key(&keys, "k-user", Some("u1"), None, false, true).await;
    seed_identity_key(&keys, "k-team", Some("u1"), Some("tm1"), false, true).await;
    seed_identity_key(&keys, "k-sa", None, Some("tm1"), true, true).await;
    seed_identity_key(&keys, "k-sa-owned", Some("u1"), None, true, true).await;
    seed_identity_key(&keys, "k-other", Some("u2"), None, false, true).await;
    seed_identity_key(&keys, "k-already-off", Some("u1"), None, false, false).await;

    let doc = change("c_cascade_audit", vec![Op::UserDisable { id: "u1".into() }]);
    let report = apply_keys(&registry, &keys, &doc, display).await.unwrap();
    assert!(report.ok, "{:?}", report.errors);
    assert!(!report.reload_required);

    assert!(!key_enabled(&keys, "k-user").await);
    assert!(!key_enabled(&keys, "k-team").await);
    assert!(key_enabled(&keys, "k-sa").await, "服务账号密钥保留");
    assert!(key_enabled(&keys, "k-sa-owned").await, "服务账号密钥保留");
    assert!(key_enabled(&keys, "k-other").await, "其他用户密钥保留");
    assert!(!key_enabled(&keys, "k-already-off").await);

    let diff: serde_json::Value =
        serde_json::from_str(&audit_column(&registry, "c_cascade_audit", "changes_json").await)
            .unwrap();
    let entry = diff
        .as_array()
        .unwrap()
        .iter()
        .find(|item| item["op"] == "user.disable" && item["id"] == "u1")
        .expect("审计包含 user.disable 改动");
    let cascade = &entry["diff"]["cascade_key_ids"];
    let pair = cascade
        .as_array()
        .expect("cascade_key_ids 按 [改前, 改后] 记录");
    assert_eq!(pair.len(), 2, "{cascade}");
    assert!(
        pair[0].is_null() || pair[0].as_array().is_some_and(Vec::is_empty),
        "改前为空：{cascade}"
    );
    let after = pair[1]
        .as_array()
        .unwrap()
        .iter()
        .map(|item| item.as_str().unwrap().to_string())
        .collect::<std::collections::BTreeSet<_>>();
    let expected = ["k-team", "k-user"]
        .into_iter()
        .map(str::to_string)
        .collect::<std::collections::BTreeSet<_>>();
    assert_eq!(after, expected, "只列实际被级联停用的密钥编号");

    // 报告/响应结构不变：报告里没有 cascade_key_ids 或敏感字段
    let report_json = serde_json::to_string(&report).unwrap();
    let report_value = serde_json::to_value(&report).unwrap();
    let change_value = &report_value["changes"][0];
    assert!(
        change_value.get("cascade_key_ids").is_none(),
        "{change_value}"
    );
    assert!(change_value.get("secret").is_none(), "{change_value}");
    for forbidden in ["HASH-137-", "SENTINEL-137-PW-HASH", "cascade_key_ids"] {
        assert!(!report_json.contains(forbidden), "报告不得含 {forbidden}");
    }
    let audit_dump = [
        audit_column(&registry, "c_cascade_audit", "changes_json").await,
        audit_column(&registry, "c_cascade_audit", "ops_json").await,
        audit_column(&registry, "c_cascade_audit", "detail").await,
    ]
    .join("；");
    for forbidden in ["HASH-137-", "SENTINEL-137-PW-HASH"] {
        assert!(!audit_dump.contains(forbidden), "审计不得含 {forbidden}");
    }

    // 重新启用用户：密钥保持停用
    let enabled = apply_keys(
        &registry,
        &keys,
        &change(
            "c_cascade_audit_enable",
            vec![Op::UserEnable { id: "u1".into() }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(enabled.ok, "{:?}", enabled.errors);
    assert!(!key_enabled(&keys, "k-user").await);
    assert!(!key_enabled(&keys, "k-team").await);
    assert_eq!(
        user_row(&keys, "u1").await,
        Some(("t1".into(), Some("u1".into()), true, "active".into()))
    );
}

async fn seed_old_db_key(
    pool: &SqlitePool,
    id: &str,
    user_id: Option<&str>,
    service_account: bool,
    missing_key_column: Option<&str>,
) {
    let mut columns = vec!["id", "tenant_id", "key_hash", "enabled"];
    let mut values: Vec<String> = vec![
        format!("'{id}'"),
        "'t1'".into(),
        format!("'HASH-137-{id}'"),
        "1".into(),
    ];
    if missing_key_column != Some("user_id") {
        columns.push("user_id");
        values.push(match user_id {
            Some(user) => format!("'{user}'"),
            None => "NULL".into(),
        });
    }
    if missing_key_column != Some("is_service_account") {
        columns.push("is_service_account");
        values.push(if service_account {
            "1".into()
        } else {
            "0".into()
        });
    }
    let sql = format!(
        "INSERT INTO virtual_keys ({}) VALUES ({})",
        columns.join(", "),
        values.join(", ")
    );
    sqlx::query(sqlx::AssertSqlSafe(sql))
        .execute(pool)
        .await
        .unwrap();
}

async fn assert_old_store_user_writes_rejected(
    registry: &SqlitePool,
    tag: &str,
    missing_table: Option<&str>,
    missing_key_column: Option<&str>,
) {
    let missing = missing_key_column.unwrap_or_else(|| missing_table.unwrap_or("unknown"));
    let keys = identity_pool_missing(missing_table, missing_key_column).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    if missing_table != Some("users") {
        seed_identity_user(&keys, "u1", true, "active").await;
    }
    seed_old_db_key(&keys, "k1", Some("u1"), false, missing_key_column).await;

    let ops: [(&str, Op); 3] = [
        (
            "upsert",
            Op::UserUpsert {
                id: "u-new".into(),
                tenant_id: "t1".into(),
                kind: "internal".into(),
                login_name: None,
                display_name: None,
                enabled: true,
                status: "active".into(),
            },
        ),
        ("disable", Op::UserDisable { id: "u1".into() }),
        ("enable", Op::UserEnable { id: "u1".into() }),
    ];
    for (suffix, op) in ops {
        let plan_doc = change(&format!("c_old_plan_{tag}_{suffix}"), vec![op.clone()]);
        let (preview, _) = plan_keys(&keys, &plan_doc, display, false).await.unwrap();
        assert!(
            !preview.ok,
            "缺 {missing} 时用户写操作预览应被拒绝（{suffix}）"
        );
        let message = preview.errors.join("；");
        assert!(
            message.contains("身份库") && message.contains("admin migrate --keys"),
            "缺 {missing} 应给迁移提示：{message}"
        );
        if let Some(column) = missing_key_column {
            assert!(
                message.contains("virtual_keys")
                    || message.contains("归属")
                    || message.contains(column),
                "迁移提示应指出 virtual_keys 缺列 {column}：{message}"
            );
        } else if let Some(table) = missing_table {
            assert!(
                message.contains(table),
                "迁移提示应指出缺表 {table}：{message}"
            );
        }

        let apply_doc = change(&format!("c_old_apply_{tag}_{suffix}"), vec![op]);
        let report = apply_keys(registry, &keys, &apply_doc, display)
            .await
            .unwrap();
        assert!(
            !report.ok,
            "缺 {missing} 时用户写操作应用应被拒绝（{suffix}）"
        );
        let message = report.errors.join("；");
        assert!(message.contains("admin migrate --keys"), "{message}");
        assert_eq!(
            audit_column(registry, &format!("c_old_apply_{tag}_{suffix}"), "result").await,
            "rejected"
        );
        if missing_table != Some("users") {
            assert_eq!(
                user_row(&keys, "u1").await,
                Some(("t1".into(), Some("u1".into()), true, "active".into())),
                "缺 {missing} 被拒时不得出现用户已停用/已改写的半截状态"
            );
            let created: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM users WHERE id = 'u-new'")
                .fetch_one(&keys)
                .await
                .unwrap();
            assert_eq!(created, 0, "缺 {missing} 被拒时不得新建用户");
        }
        assert!(
            key_enabled(&keys, "k1").await,
            "缺 {missing} 被拒时密钥状态不得变化"
        );
    }
}

#[tokio::test]
async fn user_writes_require_complete_identity_model_on_old_store() {
    let registry = registry_pool().await;
    for (index, table) in [
        "users",
        "organization_memberships",
        "teams",
        "team_memberships",
        "projects",
        "agents",
    ]
    .into_iter()
    .enumerate()
    {
        let tag = format!("t{index}");
        assert_old_store_user_writes_rejected(&registry, &tag, Some(table), None).await;
    }
    for (offset, column) in [
        "user_id",
        "organization_id",
        "team_id",
        "project_id",
        "agent_id",
        "is_service_account",
    ]
    .into_iter()
    .enumerate()
    {
        let tag = format!("c{offset}");
        assert_old_store_user_writes_rejected(&registry, &tag, None, Some(column)).await;
    }
}
