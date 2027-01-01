//! 议题 #481：组织删除的引用保护与审计快照（数据面 `admin apply` 行为）。
//!
//! 对应 `docs/test/481-组织删除引用保护与审计快照.md` 的 AC-1、AC-2、AC-4 与风险验证项。
//! 直接调用 `plan_keys` / `apply_keys` 与内存 SQLite：覆盖一次列全的团队/密钥阻断清单、
//! 成员关系影响面、启用中拒绝、停用后删除并清理成员关系、`#139` 守卫豁免、成功删除审计
//! `snapshot` / `member_impact`、被拒审计 `detail` / `scope`、老库缺列降级、并发复查、
//! 大清单完整与跨库登记库引用不被清理。
//! 测试数据全部是明显哨兵（`SENTINEL-*`），不读本机口令与库。

use super::org_write_tests::{audit_column, change, registry_pool};
use super::*;
use std::collections::BTreeSet;

const FULL_KEYS_DDL: &[&str] = &[
    "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, name TEXT, cost_center TEXT, contact_name TEXT, contact_email TEXT, models TEXT)",
    "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, login_name TEXT, display_name TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
    "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
    "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT)",
    "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
    "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT)",
    "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, key_prefix TEXT, key_alias TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0, metadata TEXT)",
];

/// 老库：缺组织展示列、teams.name/team_alias、users.login_name/display_name、
/// organization_memberships.user_role、virtual_keys.key_prefix/key_alias。
const OLD_KEYS_DDL: &[&str] = &[
    "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)",
    "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
    "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
    "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, description TEXT, enabled INTEGER NOT NULL)",
    "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL)",
    "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT)",
];

async fn pool_with(ddls: &[&'static str]) -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    for ddl in ddls {
        sqlx::query(*ddl).execute(&pool).await.unwrap();
    }
    pool
}

async fn full_keys_pool() -> SqlitePool {
    pool_with(FULL_KEYS_DDL).await
}

async fn old_keys_pool() -> SqlitePool {
    pool_with(OLD_KEYS_DDL).await
}

#[allow(clippy::too_many_arguments)]
async fn seed_org(
    pool: &SqlitePool,
    id: &str,
    enabled: bool,
    name: Option<&str>,
    cost_center: Option<&str>,
    contact_name: Option<&str>,
    contact_email: Option<&str>,
    models: Option<&str>,
) {
    sqlx::query(
        "INSERT INTO organizations (id, tenant_id, kind, enabled, name, cost_center, contact_name, contact_email, models) \
         VALUES (?1, 't1', 'internal', ?2, ?3, ?4, ?5, ?6, ?7)",
    )
    .bind(id)
    .bind(i64::from(enabled))
    .bind(name)
    .bind(cost_center)
    .bind(contact_name)
    .bind(contact_email)
    .bind(models)
    .execute(pool)
    .await
    .unwrap();
}

async fn seed_org_basic(pool: &SqlitePool, id: &str, enabled: bool) {
    seed_org(pool, id, enabled, Some(id), None, None, None, None).await;
}

async fn seed_user(pool: &SqlitePool, id: &str, login: &str, display: &str, enabled: bool) {
    sqlx::query(
        "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) \
         VALUES (?1, 't1', 'internal', ?2, ?3, ?4, ?5)",
    )
    .bind(id)
    .bind(login)
    .bind(display)
    .bind(i64::from(enabled))
    .bind(if enabled { "active" } else { "disabled" })
    .execute(pool)
    .await
    .unwrap();
}

async fn seed_member(pool: &SqlitePool, user_id: &str, org_id: &str, role: &str, enabled: bool) {
    sqlx::query(
        "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) \
         VALUES (?1, ?2, ?3, ?4)",
    )
    .bind(user_id)
    .bind(org_id)
    .bind(role)
    .bind(i64::from(enabled))
    .execute(pool)
    .await
    .unwrap();
}

async fn seed_team(
    pool: &SqlitePool,
    id: &str,
    org_id: Option<&str>,
    name: Option<&str>,
    team_alias: Option<&str>,
    enabled: bool,
) {
    sqlx::query(
        "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) \
         VALUES (?1, 't1', ?2, ?3, ?4, 'desc', ?5)",
    )
    .bind(id)
    .bind(org_id)
    .bind(name)
    .bind(team_alias)
    .bind(i64::from(enabled))
    .execute(pool)
    .await
    .unwrap();
}

async fn seed_project(pool: &SqlitePool, id: &str, team_id: &str) {
    sqlx::query(
        "INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) \
         VALUES (?1, 't1', ?2, NULL, ?1, 'desc', 1)",
    )
    .bind(id)
    .bind(team_id)
    .execute(pool)
    .await
    .unwrap();
}

async fn seed_key(
    pool: &SqlitePool,
    id: &str,
    org_id: Option<&str>,
    team_id: Option<&str>,
    key_prefix: Option<&str>,
    key_alias: Option<&str>,
    enabled: bool,
) {
    let hash = format!("SENTINEL-HASH-481-{id}");
    let metadata = format!("SENTINEL-META-481-{id}");
    sqlx::query(
        "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, key_alias, user_id, organization_id, team_id, is_service_account, metadata) \
         VALUES (?1, 't1', ?2, ?3, ?4, ?5, NULL, ?6, ?7, 0, ?8)",
    )
    .bind(id)
    .bind(hash)
    .bind(i64::from(enabled))
    .bind(key_prefix)
    .bind(key_alias)
    .bind(org_id)
    .bind(team_id)
    .bind(metadata)
    .execute(pool)
    .await
    .unwrap();
}

async fn org_exists(pool: &SqlitePool, id: &str) -> bool {
    sqlx::query("SELECT 1 FROM organizations WHERE id = ?1")
        .bind(id)
        .fetch_optional(pool)
        .await
        .unwrap()
        .is_some()
}

async fn org_enabled(pool: &SqlitePool, id: &str) -> Option<bool> {
    sqlx::query_scalar::<_, i64>("SELECT enabled FROM organizations WHERE id = ?1")
        .bind(id)
        .fetch_optional(pool)
        .await
        .unwrap()
        .map(|value| value != 0)
}

async fn count(pool: &SqlitePool, sql: &str, id: &str) -> i64 {
    sqlx::query_scalar::<_, i64>(sqlx::AssertSqlSafe(sql))
        .bind(id)
        .fetch_one(pool)
        .await
        .unwrap()
}

async fn audit_scope(pool: &SqlitePool, change_id: &str) -> Option<String> {
    let row = sqlx::query("SELECT scope FROM admin_changes WHERE change_id = ?1")
        .bind(change_id)
        .fetch_one(pool)
        .await
        .unwrap();
    row.try_get::<Option<String>, _>("scope").unwrap()
}

async fn audit_row_count(pool: &SqlitePool) -> i64 {
    match sqlx::query_scalar::<_, i64>("SELECT COUNT(*) FROM admin_changes")
        .fetch_one(pool)
        .await
    {
        Ok(count) => count,
        // 仅 --plan 预览不得建表或写审计：登记库还没有 admin_changes 表时按 0 条审计处理。
        Err(error) => {
            assert!(
                error.to_string().contains("no such table"),
                "读取审计条数失败：{error}"
            );
            0
        }
    }
}

async fn audit_table_exists(pool: &SqlitePool) -> bool {
    sqlx::query_scalar::<_, i64>(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'admin_changes'",
    )
    .fetch_one(pool)
    .await
    .unwrap()
        > 0
}

fn report_json(report: &Report) -> serde_json::Value {
    serde_json::to_value(report).unwrap()
}

fn change_org_delete(report: &Report) -> Option<serde_json::Value> {
    let value = report_json(report);
    value
        .get("changes")
        .and_then(|changes| changes.get(0))
        .and_then(|change| change.get("org_delete"))
        .cloned()
}

fn sorted_by_id(value: &serde_json::Value) -> Vec<serde_json::Value> {
    let mut items = value.as_array().cloned().unwrap_or_default();
    items.sort_by(|left, right| {
        left["id"]
            .as_str()
            .unwrap_or("")
            .cmp(right["id"].as_str().unwrap_or(""))
    });
    items
}

fn assert_no_sensitive(text: &str) {
    for needle in [
        "SENTINEL-HASH-481",
        "SENTINEL-META-481",
        "key_hash",
        "password_hash",
        "\"metadata\"",
    ] {
        assert!(
            !text.contains(needle),
            "不得出现敏感字段或哨兵：{needle}：{text}"
        );
    }
}

#[tokio::test]
async fn org_delete_plan_lists_all_teams_keys_and_member_impact_and_blocks() {
    let registry = registry_pool().await;
    let keys = full_keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;

    seed_org_basic(&keys, "org-a", false).await;
    seed_org_basic(&keys, "org-b", false).await;
    for (id, login, display_name, enabled) in [
        ("u1", "alice", "Alice", true),
        ("u2", "bob", "Bob", true),
        ("u3", "carol", "Carol", false),
    ] {
        seed_user(&keys, id, login, display_name, enabled).await;
    }
    seed_team(&keys, "tm-1", Some("org-a"), Some("平台组"), None, true).await;
    seed_team(
        &keys,
        "tm-2",
        Some("org-a"),
        Some("运维组"),
        Some("ops"),
        false,
    )
    .await;
    seed_project(&keys, "p-1", "tm-1").await;
    seed_key(
        &keys,
        "k-1",
        Some("org-a"),
        None,
        Some("agw-p1"),
        Some("主密钥"),
        true,
    )
    .await;
    seed_key(
        &keys,
        "k-2",
        None,
        Some("tm-1"),
        Some("agw-p2"),
        None,
        false,
    )
    .await;
    seed_key(
        &keys,
        "k-other",
        Some("org-b"),
        None,
        Some("agw-other"),
        None,
        true,
    )
    .await;
    // 故意乱序写入，成员影响面必须按 user_id 升序
    seed_member(&keys, "u3", "org-a", "org_member", false).await;
    seed_member(&keys, "u1", "org-a", "org_admin", true).await;
    seed_member(&keys, "u2", "org-a", "org_member", true).await;

    let doc = change(
        "c481_plan_blocked",
        vec![Op::OrgDelete { id: "org-a".into() }],
    );
    let (report, _) = plan_keys(&keys, &doc, display, false).await.unwrap();
    assert!(!report.ok, "有团队或密钥引用的组织预览必须拒绝");
    let joined = report.errors.join("；");
    assert!(
        report
            .errors
            .iter()
            .any(|error| error.contains("团队") && error.contains('2')),
        "错误文案要一次列出团队类别的数量：{joined}"
    );
    assert!(
        report
            .errors
            .iter()
            .any(|error| error.contains("密钥") && error.contains('2')),
        "错误文案要一次列出密钥类别的数量：{joined}"
    );
    assert!(
        joined.contains("平台组") && joined.contains("运维组"),
        "{joined}"
    );
    assert!(
        joined.contains("agw-p1") && joined.contains("agw-p2"),
        "{joined}"
    );
    assert!(
        !joined.contains("启用中"),
        "已停用组织不应报启用中：{joined}"
    );
    assert!(!joined.contains("组织不存在"), "{joined}");

    let org_delete = change_org_delete(&report).expect("组织存在时必须带 org_delete");
    assert_eq!(org_delete["id"], "org-a");
    assert_eq!(org_delete["enabled"], false);
    assert_eq!(org_delete["blocking"]["teams"].as_array().unwrap().len(), 2);
    assert_eq!(org_delete["blocking"]["keys"].as_array().unwrap().len(), 2);
    let expected_teams = vec![
        serde_json::json!({"id": "tm-1", "name": "平台组", "team_alias": null, "enabled": true, "project_count": 1}),
        serde_json::json!({"id": "tm-2", "name": "运维组", "team_alias": "ops", "enabled": false, "project_count": 0}),
    ];
    let mut expected_teams_sorted = expected_teams.clone();
    expected_teams_sorted.sort_by(|a, b| a["id"].as_str().cmp(&b["id"].as_str()));
    assert_eq!(
        sorted_by_id(&org_delete["blocking"]["teams"]),
        expected_teams_sorted
    );
    let expected_keys = vec![
        serde_json::json!({"id": "k-1", "key_prefix": "agw-p1", "key_alias": "主密钥", "enabled": true}),
        serde_json::json!({"id": "k-2", "key_prefix": "agw-p2", "key_alias": null, "enabled": false}),
    ];
    let mut expected_keys_sorted = expected_keys.clone();
    expected_keys_sorted.sort_by(|a, b| a["id"].as_str().cmp(&b["id"].as_str()));
    assert_eq!(
        sorted_by_id(&org_delete["blocking"]["keys"]),
        expected_keys_sorted
    );
    assert_eq!(
        org_delete["member_impact"],
        serde_json::json!({
            "count": 3,
            "members": [
                {"user_id": "u1", "login_name": "alice", "display_name": "Alice", "user_role": "org_admin", "enabled": true},
                {"user_id": "u2", "login_name": "bob", "display_name": "Bob", "user_role": "org_member", "enabled": true},
                {"user_id": "u3", "login_name": "carol", "display_name": "Carol", "user_role": "org_member", "enabled": false}
            ]
        }),
        "member_impact 必须按 user_id 升序并只给白名单字段"
    );
    assert_no_sensitive(&report_json(&report).to_string());
    assert!(
        !audit_table_exists(&registry).await,
        "仅 --plan 预览不得建 admin_changes 表"
    );
    assert_eq!(audit_row_count(&registry).await, 0, "预览被拒不得写审计");

    // 绕过预览直接提交（文档未带受影响组织）：同一份完整清单拒绝、零变化、被拒审计有 detail 与 scope。
    let doc_apply = change(
        "c481_direct_blocked",
        vec![Op::OrgDelete { id: "org-a".into() }],
    );
    let apply_report = apply_keys(&registry, &keys, &doc_apply, display)
        .await
        .unwrap();
    assert!(!apply_report.ok, "直接提交删除也必须被拒");
    assert_eq!(
        change_org_delete(&apply_report).expect("被拒报告仍带 org_delete"),
        org_delete,
        "预览与应用的清单必须同源同字段"
    );
    assert_eq!(apply_report.errors, report.errors, "预览与应用文案同源");
    assert!(org_exists(&keys, "org-a").await, "被拒零变化：组织仍在");
    assert_eq!(
        count(
            &keys,
            "SELECT COUNT(*) FROM teams WHERE organization_id = ?1",
            "org-a"
        )
        .await,
        2
    );
    assert_eq!(
        count(
            &keys,
            "SELECT COUNT(*) FROM virtual_keys WHERE organization_id = ?1",
            "org-a"
        )
        .await,
        1
    );
    assert_eq!(
        count(
            &keys,
            "SELECT COUNT(*) FROM organization_memberships WHERE organization_id = ?1",
            "org-a"
        )
        .await,
        3
    );
    assert_eq!(
        audit_column(&registry, "c481_direct_blocked", "result").await,
        "rejected"
    );
    assert_eq!(
        audit_column(&registry, "c481_direct_blocked", "category").await,
        "permission"
    );
    assert_eq!(
        audit_column(&registry, "c481_direct_blocked", "changes_json").await,
        "[]"
    );
    let detail = audit_column(&registry, "c481_direct_blocked", "detail").await;
    assert!(!detail.trim().is_empty(), "应用阶段被拒必须写可读 detail");
    assert!(detail.contains('；'), "多条原因以「；」连接：{detail}");
    assert!(
        detail.contains("平台组") && detail.contains("agw-p1"),
        "detail 应给出完整引用清单：{detail}"
    );
    assert!(detail.chars().count() <= 500, "detail 最多 500 字");
    assert_no_sensitive(&detail);
    assert_eq!(
        audit_scope(&registry, "c481_direct_blocked").await,
        Some("org-a".to_string()),
        "绕过预览被拒审计 scope 取被删组织"
    );
}

#[tokio::test]
async fn org_delete_enabled_rejected_then_disabled_deletes_memberships_including_enabled_admin() {
    let registry = registry_pool().await;
    let keys = full_keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;

    seed_org_basic(&keys, "org-e", true).await;
    seed_org_basic(&keys, "org-r", true).await;
    seed_org_basic(&keys, "org-b", false).await;
    for (id, login) in [
        ("u-admin", "admin"),
        ("u-admin2", "admin2"),
        ("u-other", "other"),
    ] {
        seed_user(&keys, id, login, login, true).await;
    }
    seed_member(&keys, "u-admin", "org-e", "org_admin", true).await;
    seed_member(&keys, "u-other", "org-r", "org_member", true).await;
    seed_team(&keys, "tm-r", Some("org-r"), Some("阻断团队"), None, true).await;
    seed_key(&keys, "k-r", Some("org-r"), None, Some("agw-r"), None, true).await;
    // 其他组织对照
    seed_member(&keys, "u-other", "org-b", "org_admin", true).await;
    seed_team(&keys, "tm-b", Some("org-b"), Some("别处团队"), None, true).await;
    seed_key(&keys, "k-b", Some("org-b"), None, Some("agw-b"), None, true).await;

    let org_b_before = (
        count(
            &keys,
            "SELECT COUNT(*) FROM teams WHERE organization_id = ?1",
            "org-b",
        )
        .await,
        count(
            &keys,
            "SELECT COUNT(*) FROM virtual_keys WHERE organization_id = ?1",
            "org-b",
        )
        .await,
        count(
            &keys,
            "SELECT COUNT(*) FROM organization_memberships WHERE organization_id = ?1",
            "org-b",
        )
        .await,
    );

    // 启用中（无引用）：预览与提交均拒绝并提示先停用。
    let doc_e = change(
        "c481_enabled_plan",
        vec![Op::OrgDelete { id: "org-e".into() }],
    );
    let (plan, _) = plan_keys(&keys, &doc_e, display, false).await.unwrap();
    assert!(!plan.ok);
    assert!(
        plan.errors
            .iter()
            .any(|error| error.contains("启用中的组织不可删除，请先停用：org-e")),
        "{:?}",
        plan.errors
    );
    let org_delete_e = change_org_delete(&plan).expect("启用中组织也给出 org_delete 清单");
    assert_eq!(org_delete_e["enabled"], true);
    assert_eq!(
        org_delete_e["blocking"],
        serde_json::json!({"teams": [], "keys": []})
    );
    assert_eq!(org_delete_e["member_impact"]["count"], 1);

    let failed = apply_keys(&registry, &keys, &doc_e, display).await.unwrap();
    assert!(!failed.ok, "启用中组织提交删除必须被拒");
    assert_eq!(
        org_enabled(&keys, "org-e").await,
        Some(true),
        "零变化：仍启用"
    );
    assert_eq!(
        count(
            &keys,
            "SELECT COUNT(*) FROM organization_memberships WHERE organization_id = ?1",
            "org-e"
        )
        .await,
        1,
        "成员关系不被删除"
    );
    assert_eq!(
        audit_column(&registry, "c481_enabled_plan", "result").await,
        "rejected"
    );
    let detail = audit_column(&registry, "c481_enabled_plan", "detail").await;
    assert!(
        detail.contains("启用中的组织不可删除，请先停用：org-e"),
        "{detail}"
    );
    assert_eq!(
        audit_scope(&registry, "c481_enabled_plan").await,
        Some("org-e".to_string())
    );

    // 启用中且有引用：启用中提示与全部引用一次列全。
    let doc_r = change(
        "c481_enabled_refs",
        vec![Op::OrgDelete { id: "org-r".into() }],
    );
    let (plan_r, _) = plan_keys(&keys, &doc_r, display, false).await.unwrap();
    assert!(!plan_r.ok);
    let joined_r = plan_r.errors.join("；");
    assert!(
        joined_r.contains("启用中的组织不可删除，请先停用：org-r"),
        "{joined_r}"
    );
    assert!(
        joined_r.contains("阻断团队") && joined_r.contains("agw-r"),
        "{joined_r}"
    );
    let org_delete_r = change_org_delete(&plan_r).unwrap();
    assert_eq!(
        org_delete_r["blocking"]["teams"].as_array().unwrap().len(),
        1
    );
    assert_eq!(
        org_delete_r["blocking"]["keys"].as_array().unwrap().len(),
        1
    );

    // 停用后可删：含启用中的 org_admin 也不被 #139 最后管理员保护阻拦；成员关系随删清理。
    let disabled = apply_keys(
        &registry,
        &keys,
        &change(
            "c481_disable_e",
            vec![Op::OrgDisable { id: "org-e".into() }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(disabled.ok, "{:?}", disabled.errors);
    assert_eq!(org_enabled(&keys, "org-e").await, Some(false));

    let deleted = apply_keys(
        &registry,
        &keys,
        &change("c481_delete_e", vec![Op::OrgDelete { id: "org-e".into() }]),
        display,
    )
    .await
    .unwrap();
    assert!(deleted.ok, "{:?}", deleted.errors);
    assert!(!org_exists(&keys, "org-e").await, "组织行物理删除");
    assert_eq!(
        count(
            &keys,
            "SELECT COUNT(*) FROM organization_memberships WHERE organization_id = ?1",
            "org-e"
        )
        .await,
        0,
        "成员关系行随组织一并删除"
    );
    assert_eq!(
        count(&keys, "SELECT COUNT(*) FROM users WHERE id = ?1", "u-admin").await,
        1,
        "不删除用户"
    );
    assert_eq!(
        audit_column(&registry, "c481_delete_e", "result").await,
        "applied"
    );
    assert_eq!(
        audit_column(&registry, "c481_delete_e", "category").await,
        "permission"
    );
    let changes: serde_json::Value =
        serde_json::from_str(&audit_column(&registry, "c481_delete_e", "changes_json").await)
            .unwrap();
    assert_eq!(
        changes[0]["snapshot"]["enabled"], false,
        "快照取删除前已停用状态"
    );
    assert_eq!(changes[0]["member_impact"]["count"], 1);

    // 不误伤其他组织
    assert_eq!(
        (
            count(
                &keys,
                "SELECT COUNT(*) FROM teams WHERE organization_id = ?1",
                "org-b"
            )
            .await,
            count(
                &keys,
                "SELECT COUNT(*) FROM virtual_keys WHERE organization_id = ?1",
                "org-b"
            )
            .await,
            count(
                &keys,
                "SELECT COUNT(*) FROM organization_memberships WHERE organization_id = ?1",
                "org-b"
            )
            .await,
        ),
        org_b_before
    );
}

#[tokio::test]
async fn org_delete_cleanup_keys_projects_teams_then_delete_succeeds_and_missing_schemas() {
    let registry = registry_pool().await;
    let keys = full_keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;

    seed_org_basic(&keys, "org-a", false).await;
    seed_org_basic(&keys, "org-t", false).await;
    seed_org_basic(&keys, "org-k", false).await;
    seed_user(&keys, "u1", "alice", "Alice", true).await;
    seed_member(&keys, "u1", "org-a", "org_member", true).await;
    seed_member(&keys, "u1", "org-t", "org_member", true).await;
    seed_member(&keys, "u1", "org-k", "org_member", true).await;
    seed_team(&keys, "tm-1", Some("org-a"), Some("清理团队"), None, true).await;
    seed_project(&keys, "p-1", "tm-1").await;
    seed_key(
        &keys,
        "k-1",
        Some("org-a"),
        None,
        Some("agw-a1"),
        None,
        true,
    )
    .await;
    seed_key(&keys, "k-2", None, Some("tm-1"), Some("agw-a2"), None, true).await;
    sqlx::query(
        "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm-1', 'u1', 'user', 1)",
    )
    .execute(&keys)
    .await
    .unwrap();
    seed_team(&keys, "tm-t", Some("org-t"), Some("仅团队团队"), None, true).await;
    seed_key(&keys, "k-k", Some("org-k"), None, Some("agw-k"), None, true).await;

    // 有团队/密钥：拒绝
    let doc = change(
        "c481_cleanup_blocked",
        vec![Op::OrgDelete { id: "org-a".into() }],
    );
    let (blocked, _) = plan_keys(&keys, &doc, display, false).await.unwrap();
    assert!(!blocked.ok);
    let org_delete = change_org_delete(&blocked).unwrap();
    assert_eq!(org_delete["blocking"]["teams"][0]["id"], "tm-1");
    assert_eq!(org_delete["blocking"]["teams"][0]["project_count"], 1);
    assert_eq!(org_delete["blocking"]["keys"].as_array().unwrap().len(), 2);

    // 仅团队、仅密钥分别只看对应类别
    let (only_team, _) = plan_keys(
        &keys,
        &change("c481_only_team", vec![Op::OrgDelete { id: "org-t".into() }]),
        display,
        false,
    )
    .await
    .unwrap();
    assert!(!only_team.ok);
    let only_team_info = change_org_delete(&only_team).unwrap();
    assert_eq!(only_team_info["blocking"]["teams"][0]["id"], "tm-t");
    assert_eq!(
        only_team_info["blocking"]["keys"].as_array().unwrap().len(),
        0
    );
    assert!(only_team.errors.join("；").contains("仅团队团队"));

    let (only_key, _) = plan_keys(
        &keys,
        &change("c481_only_key", vec![Op::OrgDelete { id: "org-k".into() }]),
        display,
        false,
    )
    .await
    .unwrap();
    assert!(!only_key.ok);
    let only_key_info = change_org_delete(&only_key).unwrap();
    assert_eq!(
        only_key_info["blocking"]["teams"].as_array().unwrap().len(),
        0
    );
    assert_eq!(only_key_info["blocking"]["keys"][0]["id"], "k-k");
    assert!(only_key.errors.join("；").contains("agw-k"));

    // 按既有规则清理：密钥 → 项目 → 团队（每步独立文档）
    for (id, op) in [
        ("c481_del_key1", Op::KeyDelete { id: "k-1".into() }),
        ("c481_del_key2", Op::KeyDelete { id: "k-2".into() }),
        ("c481_del_project", Op::ProjectDelete { id: "p-1".into() }),
        ("c481_del_team", Op::TeamDelete { id: "tm-1".into() }),
    ] {
        let report = apply_keys(&registry, &keys, &change(id, vec![op]), display)
            .await
            .unwrap();
        assert!(report.ok, "{id}: {:?}", report.errors);
    }
    assert_eq!(
        count(
            &keys,
            "SELECT COUNT(*) FROM team_memberships WHERE team_id = ?1",
            "tm-1"
        )
        .await,
        0,
        "团队删除一并清理团队成员关系"
    );
    let deleted = apply_keys(
        &registry,
        &keys,
        &change(
            "c481_cleanup_deleted",
            vec![Op::OrgDelete { id: "org-a".into() }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(deleted.ok, "{:?}", deleted.errors);
    assert!(!org_exists(&keys, "org-a").await);
    assert_eq!(
        count(
            &keys,
            "SELECT COUNT(*) FROM organization_memberships WHERE organization_id = ?1",
            "org-a"
        )
        .await,
        0
    );
    assert_eq!(
        count(&keys, "SELECT COUNT(*) FROM users WHERE id = ?1", "u1").await,
        1
    );

    // 不存在的组织：统一提示未找到、不带 org_delete、无变更、被拒审计有可读原因。
    let missing_doc = change(
        "c481_missing",
        vec![Op::OrgDelete {
            id: "org-missing".into(),
        }],
    );
    let (missing_plan, _) = plan_keys(&keys, &missing_doc, display, false)
        .await
        .unwrap();
    assert!(!missing_plan.ok);
    assert_eq!(
        missing_plan.errors,
        vec!["组织不存在：org-missing".to_string()]
    );
    assert!(
        change_org_delete(&missing_plan).is_none(),
        "组织不存在时不带 org_delete"
    );
    let missing_apply = apply_keys(&registry, &keys, &missing_doc, display)
        .await
        .unwrap();
    assert!(!missing_apply.ok);
    assert_eq!(
        change_org_delete(&missing_apply),
        None,
        "应用阶段同样不带 org_delete"
    );
    assert_eq!(
        audit_column(&registry, "c481_missing", "result").await,
        "rejected"
    );
    assert_eq!(
        audit_column(&registry, "c481_missing", "changes_json").await,
        "[]"
    );
    let missing_detail = audit_column(&registry, "c481_missing", "detail").await;
    assert!(
        missing_detail.contains("组织不存在：org-missing"),
        "{missing_detail}"
    );
}

#[tokio::test]
async fn org_delete_audit_snapshot_matches_pre_delete_and_keeps_null_columns() {
    let registry = registry_pool().await;
    let keys = full_keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;

    seed_org(
        &keys,
        "org-full",
        false,
        Some("研发一部"),
        Some("CC-01"),
        Some("张三"),
        Some("owner-481@example.com"),
        Some(r#"["m-a","m-b"]"#),
    )
    .await;
    seed_org(
        &keys,
        "org-partial",
        false,
        Some("部分信息"),
        None,
        None,
        None,
        None,
    )
    .await;
    seed_org_basic(&keys, "org-explicit", false).await;
    for (id, login, display_name) in [
        ("u1", "alice", "Alice"),
        ("u2", "bob", "Bob"),
        ("u3", "carol", "Carol"),
    ] {
        seed_user(&keys, id, login, display_name, id != "u3").await;
    }
    seed_member(&keys, "u3", "org-full", "org_member", false).await;
    seed_member(&keys, "u1", "org-full", "org_admin", true).await;
    seed_member(&keys, "u2", "org-full", "org_member", true).await;

    let report = apply_keys(
        &registry,
        &keys,
        &change(
            "c481_snapshot_full",
            vec![Op::OrgDelete {
                id: "org-full".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(report.ok, "{:?}", report.errors);
    let changes_text = audit_column(&registry, "c481_snapshot_full", "changes_json").await;
    assert_no_sensitive(&changes_text);
    let entries: serde_json::Value = serde_json::from_str(&changes_text).unwrap();
    let entries = entries.as_array().unwrap();
    assert_eq!(entries.len(), 1);
    let entry = &entries[0];
    let entry_keys: BTreeSet<&str> = entry
        .as_object()
        .unwrap()
        .keys()
        .map(String::as_str)
        .collect();
    assert_eq!(
        entry_keys,
        ["id", "member_impact", "op", "snapshot"]
            .into_iter()
            .collect(),
        "成功删除审计不再写旧 diff，只留 op/id/snapshot/member_impact"
    );
    assert_eq!(entry["op"], "org.delete");
    assert_eq!(entry["id"], "org-full");
    assert_eq!(
        entry["snapshot"],
        serde_json::json!({
            "id": "org-full",
            "tenant_id": "t1",
            "kind": "internal",
            "enabled": false,
            "name": "研发一部",
            "cost_center": "CC-01",
            "contact_name": "张三",
            "contact_email": "owner-481@example.com",
            "models": ["m-a", "m-b"]
        }),
        "快照与删除前组织详情逐项一致（含所属租户、已停用状态与解析后的模型名单）"
    );
    assert_eq!(
        entry["member_impact"],
        serde_json::json!({
            "count": 3,
            "members": [
                {"user_id": "u1", "login_name": "alice", "display_name": "Alice", "user_role": "org_admin", "enabled": true},
                {"user_id": "u2", "login_name": "bob", "display_name": "Bob", "user_role": "org_member", "enabled": true},
                {"user_id": "u3", "login_name": "carol", "display_name": "Carol", "user_role": "org_member", "enabled": false}
            ]
        })
    );
    assert_eq!(
        audit_column(&registry, "c481_snapshot_full", "result").await,
        "applied"
    );
    assert_eq!(
        audit_column(&registry, "c481_snapshot_full", "category").await,
        "permission"
    );
    assert_eq!(
        audit_scope(&registry, "c481_snapshot_full").await,
        Some("org-full".to_string()),
        "文档未带受影响组织时 scope 取被删组织"
    );
    assert!(!audit_column(&registry, "c481_snapshot_full", "ts")
        .await
        .is_empty());
    assert_eq!(
        audit_column(&registry, "c481_snapshot_full", "actor").await,
        "admin"
    );

    // 空值写 null、不省略：有展示列但未填。
    let partial = apply_keys(
        &registry,
        &keys,
        &change(
            "c481_snapshot_partial",
            vec![Op::OrgDelete {
                id: "org-partial".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(partial.ok, "{:?}", partial.errors);
    let partial_changes: serde_json::Value = serde_json::from_str(
        &audit_column(&registry, "c481_snapshot_partial", "changes_json").await,
    )
    .unwrap();
    assert_eq!(
        partial_changes[0]["snapshot"],
        serde_json::json!({
            "id": "org-partial",
            "tenant_id": "t1",
            "kind": "internal",
            "enabled": false,
            "name": "部分信息",
            "cost_center": null,
            "contact_name": null,
            "contact_email": null,
            "models": null
        })
    );
    assert_eq!(
        partial_changes[0]["member_impact"],
        serde_json::json!({"count": 0, "members": []})
    );

    // 带受影响组织时 scope 取该组织。
    let mut explicit_doc = change(
        "c481_snapshot_explicit",
        vec![Op::OrgDelete {
            id: "org-explicit".into(),
        }],
    );
    explicit_doc.affected_orgs = Some(vec!["org-explicit".into()]);
    let explicit = apply_keys(&registry, &keys, &explicit_doc, display)
        .await
        .unwrap();
    assert!(explicit.ok, "{:?}", explicit.errors);
    assert_eq!(
        audit_scope(&registry, "c481_snapshot_explicit").await,
        Some("org-explicit".to_string())
    );
}

#[tokio::test]
async fn org_delete_audit_old_schema_omits_missing_display_columns() {
    let registry = registry_pool().await;
    let keys = old_keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;

    sqlx::query("INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('org-old-ref','t1','internal',0)")
        .execute(&keys)
        .await
        .unwrap();
    sqlx::query("INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('org-old-empty','t1','external',0)")
        .execute(&keys)
        .await
        .unwrap();
    sqlx::query("INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u-old','t1','internal',1,'active')")
        .execute(&keys)
        .await
        .unwrap();
    sqlx::query("INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u-old2','t1','internal',1,'active')")
        .execute(&keys)
        .await
        .unwrap();
    sqlx::query("INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u-old','org-old-ref',1)")
        .execute(&keys)
        .await
        .unwrap();
    sqlx::query("INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u-old2','org-old-empty',1)")
        .execute(&keys)
        .await
        .unwrap();
    sqlx::query("INSERT INTO teams (id, tenant_id, organization_id, description, enabled) VALUES ('tm-old','t1','org-old-ref','desc',1)")
        .execute(&keys)
        .await
        .unwrap();
    sqlx::query("INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) VALUES ('p-old','t1','tm-old',NULL,'p-old','desc',1)")
        .execute(&keys)
        .await
        .unwrap();
    sqlx::query("INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id, team_id) VALUES ('k-old','t1','SENTINEL-HASH-481-OLD',1,'u-old','org-old-ref',NULL)")
        .execute(&keys)
        .await
        .unwrap();

    let (plan, _) = plan_keys(
        &keys,
        &change(
            "c481_old_plan",
            vec![Op::OrgDelete {
                id: "org-old-ref".into(),
            }],
        ),
        display,
        false,
    )
    .await
    .unwrap();
    assert!(!plan.ok, "有团队/密钥引用仍必须拒绝");
    assert!(
        !plan
            .errors
            .iter()
            .any(|error| error.contains("缺") && error.contains("列")),
        "老库缺可选列不得报缺列：{:?}",
        plan.errors
    );
    let info = change_org_delete(&plan).expect("老库也要给出 org_delete");
    assert_eq!(info["blocking"]["teams"][0]["id"], "tm-old");
    assert_eq!(info["blocking"]["teams"][0]["project_count"], 1);
    assert_eq!(info["blocking"]["keys"][0]["id"], "k-old");
    assert_eq!(info["member_impact"]["count"], 1);
    assert_eq!(info["member_impact"]["members"][0]["user_id"], "u-old");
    assert_no_sensitive(&report_json(&plan).to_string());

    // 老库删除成功：缺列时 snapshot 不出现这些字段，成员影响面仍给 user_id。
    let deleted = apply_keys(
        &registry,
        &keys,
        &change(
            "c481_old_delete",
            vec![Op::OrgDelete {
                id: "org-old-empty".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(
        deleted.ok,
        "老库缺可选列应降级而非报错：{:?}",
        deleted.errors
    );
    assert!(!org_exists(&keys, "org-old-empty").await);
    let changes_text = audit_column(&registry, "c481_old_delete", "changes_json").await;
    assert_no_sensitive(&changes_text);
    let changes: serde_json::Value = serde_json::from_str(&changes_text).unwrap();
    let snapshot = changes[0]["snapshot"].as_object().unwrap();
    let snapshot_keys: BTreeSet<&str> = snapshot.keys().map(String::as_str).collect();
    assert_eq!(
        snapshot_keys,
        ["enabled", "id", "kind", "tenant_id"].into_iter().collect(),
        "老库缺展示列时 snapshot 不出现这些字段"
    );
    assert_eq!(changes[0]["snapshot"]["enabled"], false);
    assert_eq!(changes[0]["member_impact"]["count"], 1);
    assert_eq!(
        changes[0]["member_impact"]["members"][0]["user_id"],
        "u-old2"
    );
}

#[tokio::test]
async fn org_delete_rejected_detail_joins_errors_truncates_500_and_hides_secrets() {
    let registry = registry_pool().await;
    let keys = full_keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;

    seed_org_basic(&keys, "org-short", false).await;
    seed_team(
        &keys,
        "tm-short",
        Some("org-short"),
        Some("短团队"),
        None,
        true,
    )
    .await;
    seed_key(
        &keys,
        "k-short",
        Some("org-short"),
        None,
        Some("agw-short"),
        None,
        true,
    )
    .await;

    let short = apply_keys(
        &registry,
        &keys,
        &change(
            "c481_detail_short",
            vec![Op::OrgDelete {
                id: "org-short".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!short.ok);
    let detail = audit_column(&registry, "c481_detail_short", "detail").await;
    assert_eq!(
        detail,
        short.errors.join("；"),
        "短拒绝原因按多条以「；」连接原样写入 detail"
    );
    assert!(
        detail.contains("短团队") && detail.contains("agw-short"),
        "{detail}"
    );
    assert!(detail.contains('；'), "{detail}");
    assert!(detail.chars().count() <= 500);
    assert_eq!(
        audit_column(&registry, "c481_detail_short", "changes_json").await,
        "[]"
    );

    seed_org_basic(&keys, "org-big", false).await;
    for index in 0..12 {
        let team_id = format!("tm-big-{index:02}");
        let name = format!("很长的团队名称用于触发截断-{index:02}-{}", "甲".repeat(20));
        seed_team(&keys, &team_id, Some("org-big"), Some(&name), None, true).await;
    }
    for index in 0..10 {
        let key_id = format!("k-big-{index:02}");
        let prefix = format!("agw-big-{index:02}-{}", "b".repeat(16));
        seed_key(
            &keys,
            &key_id,
            None,
            Some("tm-big-00"),
            Some(&prefix),
            None,
            true,
        )
        .await;
    }
    let big = apply_keys(
        &registry,
        &keys,
        &change(
            "c481_detail_big",
            vec![Op::OrgDelete {
                id: "org-big".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!big.ok);
    let joined = big.errors.join("；");
    assert!(
        joined.chars().count() > 500,
        "夹具应产生超过 500 字的拒绝原因：{}",
        joined.chars().count()
    );
    let big_detail = audit_column(&registry, "c481_detail_big", "detail").await;
    assert!(big_detail.chars().count() <= 500, "detail 截断到 500 字");
    assert!(big_detail.chars().count() >= 480, "截断后仍保留足够内容");
    let trimmed = big_detail.trim_end_matches('…');
    assert!(
        joined.starts_with(trimmed),
        "截断内容应是完整拒绝原因的前缀"
    );
    assert_no_sensitive(&big_detail);
    assert_eq!(
        audit_column(&registry, "c481_detail_big", "changes_json").await,
        "[]"
    );
}

#[tokio::test]
async fn org_delete_large_reference_and_member_lists_are_complete() {
    let registry = registry_pool().await;
    let keys = full_keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;

    seed_org_basic(&keys, "org-large", false).await;
    for index in 0..40 {
        let user_id = format!("u-{index:02}");
        let login = format!("login-{index:02}");
        let name = format!("成员{index:02}");
        seed_user(&keys, &user_id, &login, &name, index % 5 != 0).await;
        seed_member(
            &keys,
            &user_id,
            "org-large",
            if index == 0 {
                "org_admin"
            } else {
                "org_member"
            },
            index % 5 != 0,
        )
        .await;
    }
    for index in 0..12 {
        let team_id = format!("tm-{index:02}");
        let name = format!("团队-{index:02}");
        seed_team(&keys, &team_id, Some("org-large"), Some(&name), None, true).await;
    }
    seed_project(&keys, "p-large-1", "tm-00").await;
    seed_project(&keys, "p-large-2", "tm-00").await;
    for index in 0..15 {
        let key_id = format!("k-{index:02}");
        let prefix = format!("agw-large-{index:02}");
        if index % 2 == 0 {
            seed_key(
                &keys,
                &key_id,
                Some("org-large"),
                None,
                Some(&prefix),
                None,
                true,
            )
            .await;
        } else {
            const TEAM: &str = "tm-01";
            seed_key(&keys, &key_id, None, Some(TEAM), Some(&prefix), None, true).await;
        }
    }

    let (report, _) = plan_keys(
        &keys,
        &change(
            "c481_large_plan",
            vec![Op::OrgDelete {
                id: "org-large".into(),
            }],
        ),
        display,
        false,
    )
    .await
    .unwrap();
    assert!(!report.ok);
    let info = change_org_delete(&report).unwrap();
    let teams = info["blocking"]["teams"].as_array().unwrap();
    assert_eq!(teams.len(), 12, "团队清单必须完整");
    let team_ids: BTreeSet<&str> = teams
        .iter()
        .map(|team| team["id"].as_str().unwrap())
        .collect();
    for index in 0..12 {
        assert!(team_ids.contains(format!("tm-{index:02}").as_str()));
    }
    let project_total: i64 = teams
        .iter()
        .map(|team| team["project_count"].as_i64().unwrap())
        .sum();
    assert_eq!(project_total, 2, "项目数按团队归属汇总且完整");
    let keys_list = info["blocking"]["keys"].as_array().unwrap();
    assert_eq!(keys_list.len(), 15, "密钥清单必须完整");
    let key_ids: BTreeSet<&str> = keys_list
        .iter()
        .map(|key| key["id"].as_str().unwrap())
        .collect();
    for index in 0..15 {
        assert!(key_ids.contains(format!("k-{index:02}").as_str()));
    }
    let member_impact = &info["member_impact"];
    assert_eq!(member_impact["count"], 40, "成员关系影响面必须完整");
    let members = member_impact["members"].as_array().unwrap();
    assert_eq!(members.len(), 40);
    let expected_ids: Vec<String> = (0..40).map(|index| format!("u-{index:02}")).collect();
    let actual_ids: Vec<String> = members
        .iter()
        .map(|member| member["user_id"].as_str().unwrap().to_string())
        .collect();
    assert_eq!(actual_ids, expected_ids, "成员按 user_id 升序且不丢行");
    let joined = report.errors.join("；");
    assert!(
        joined.contains("团队-00") && joined.contains("团队-11"),
        "{joined}"
    );
    assert!(
        joined.contains("agw-large-00") && joined.contains("agw-large-14"),
        "{joined}"
    );
    assert_no_sensitive(&report_json(&report).to_string());

    // 被拒零变化
    let rows_before = (
        count(
            &keys,
            "SELECT COUNT(*) FROM teams WHERE organization_id = ?1",
            "org-large",
        )
        .await,
        count(
            &keys,
            "SELECT COUNT(*) FROM organization_memberships WHERE organization_id = ?1",
            "org-large",
        )
        .await,
    );
    let failed = apply_keys(
        &registry,
        &keys,
        &change(
            "c481_large_apply",
            vec![Op::OrgDelete {
                id: "org-large".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!failed.ok);
    assert_eq!(
        (
            count(
                &keys,
                "SELECT COUNT(*) FROM teams WHERE organization_id = ?1",
                "org-large"
            )
            .await,
            count(
                &keys,
                "SELECT COUNT(*) FROM organization_memberships WHERE organization_id = ?1",
                "org-large"
            )
            .await,
        ),
        rows_before
    );
}

#[tokio::test]
async fn org_delete_apply_rechecks_concurrent_changes() {
    let registry = registry_pool().await;
    let keys = full_keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;

    for (org, user) in [("org-c1", "u-c1"), ("org-c2", "u-c2"), ("org-c3", "u-c3")] {
        seed_org_basic(&keys, org, false).await;
        seed_user(&keys, user, user, user, true).await;
        seed_member(&keys, user, org, "org_admin", true).await;
    }

    // 预览后并发新增团队：应用阶段复查拒绝，零删除。
    let doc_c1 = change(
        "c481_concurrent_block",
        vec![Op::OrgDelete {
            id: "org-c1".into(),
        }],
    );
    let (plan_c1, _) = plan_keys(&keys, &doc_c1, display, false).await.unwrap();
    assert!(plan_c1.ok, "{:?}", plan_c1.errors);
    seed_team(
        &keys,
        "tm-concurrent",
        Some("org-c1"),
        Some("并发团队"),
        None,
        true,
    )
    .await;
    let blocked = apply_keys(&registry, &keys, &doc_c1, display)
        .await
        .unwrap();
    assert!(!blocked.ok, "应用阶段必须复查引用并拒绝");
    assert!(org_exists(&keys, "org-c1").await, "被拒不得删除组织");
    assert_eq!(
        count(
            &keys,
            "SELECT COUNT(*) FROM organization_memberships WHERE organization_id = ?1",
            "org-c1"
        )
        .await,
        1,
        "被拒不得删除成员关系"
    );
    assert_eq!(
        count(
            &keys,
            "SELECT COUNT(*) FROM teams WHERE organization_id = ?1",
            "org-c1"
        )
        .await,
        1
    );
    assert!(
        blocked.errors.join("；").contains("并发团队"),
        "{:?}",
        blocked.errors
    );
    assert_eq!(
        audit_column(&registry, "c481_concurrent_block", "result").await,
        "rejected"
    );
    assert_eq!(
        audit_column(&registry, "c481_concurrent_block", "changes_json").await,
        "[]"
    );
    assert!(audit_column(&registry, "c481_concurrent_block", "detail")
        .await
        .contains("并发团队"));
    assert_eq!(
        audit_scope(&registry, "c481_concurrent_block").await,
        Some("org-c1".to_string())
    );

    // 预览后并发新增成员/停用成员：应用成功，快照与影响面取事务内删除前状态。
    seed_user(&keys, "u-c2b", "c2b", "C2B", true).await;
    let doc_c2 = change(
        "c481_concurrent_members",
        vec![Op::OrgDelete {
            id: "org-c2".into(),
        }],
    );
    let (plan_c2, _) = plan_keys(&keys, &doc_c2, display, false).await.unwrap();
    assert!(plan_c2.ok, "{:?}", plan_c2.errors);
    seed_member(&keys, "u-c2b", "org-c2", "org_member", true).await;
    sqlx::query(
        "UPDATE organization_memberships SET enabled = 0 WHERE user_id = 'u-c2' AND organization_id = 'org-c2'",
    )
    .execute(&keys)
    .await
    .unwrap();
    let applied = apply_keys(&registry, &keys, &doc_c2, display)
        .await
        .unwrap();
    assert!(applied.ok, "{:?}", applied.errors);
    let changes: serde_json::Value = serde_json::from_str(
        &audit_column(&registry, "c481_concurrent_members", "changes_json").await,
    )
    .unwrap();
    assert_eq!(
        changes[0]["member_impact"]["count"], 2,
        "影响面取事务内成员关系行"
    );
    let members = changes[0]["member_impact"]["members"].as_array().unwrap();
    assert_eq!(
        members
            .iter()
            .map(|member| member["user_id"].as_str().unwrap())
            .collect::<Vec<_>>(),
        vec!["u-c2", "u-c2b"]
    );
    assert_eq!(
        members[0]["enabled"], false,
        "并发停用的成员关系按删除前状态记录"
    );
    assert_eq!(members[1]["enabled"], true);

    // 预览后并发启用：应用阶段拒绝并提示先停用。
    let doc_c3 = change(
        "c481_concurrent_enabled",
        vec![Op::OrgDelete {
            id: "org-c3".into(),
        }],
    );
    let (plan_c3, _) = plan_keys(&keys, &doc_c3, display, false).await.unwrap();
    assert!(plan_c3.ok, "{:?}", plan_c3.errors);
    sqlx::query("UPDATE organizations SET enabled = 1 WHERE id = 'org-c3'")
        .execute(&keys)
        .await
        .unwrap();
    let enabled_blocked = apply_keys(&registry, &keys, &doc_c3, display)
        .await
        .unwrap();
    assert!(!enabled_blocked.ok);
    assert!(enabled_blocked
        .errors
        .iter()
        .any(|error| error.contains("启用中的组织不可删除，请先停用：org-c3")));
    assert_eq!(org_enabled(&keys, "org-c3").await, Some(true));
    assert!(org_exists(&keys, "org-c3").await);
}

#[tokio::test]
async fn org_delete_leaves_registry_cross_db_references_untouched() {
    let registry = registry_pool().await;
    let keys = full_keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;

    // 跨库引用里网关可见的两类（模型可见范围、组织配额）保留不清理；其余四类在管理库，
    // 由管理面后端用例覆盖。
    sqlx::query(
        "CREATE TABLE model_group_visibility (model_group_id TEXT NOT NULL, org_id TEXT NOT NULL, PRIMARY KEY (model_group_id, org_id))",
    )
    .execute(&registry)
    .await
    .unwrap();
    sqlx::query(
        "CREATE TABLE quota_policies (scope_kind TEXT NOT NULL, scope_id TEXT NOT NULL, PRIMARY KEY (scope_kind, scope_id))",
    )
    .execute(&registry)
    .await
    .unwrap();
    sqlx::query(
        "INSERT INTO model_group_visibility (model_group_id, org_id) VALUES ('mg-481', 'org-x')",
    )
    .execute(&registry)
    .await
    .unwrap();
    sqlx::query("INSERT INTO quota_policies (scope_kind, scope_id) VALUES ('org', 'org-x')")
        .execute(&registry)
        .await
        .unwrap();

    seed_org_basic(&keys, "org-x", false).await;
    seed_user(&keys, "u-x", "ux", "UX", true).await;
    seed_member(&keys, "u-x", "org-x", "org_admin", true).await;

    let deleted = apply_keys(
        &registry,
        &keys,
        &change("c481_cross_db", vec![Op::OrgDelete { id: "org-x".into() }]),
        display,
    )
    .await
    .unwrap();
    assert!(deleted.ok, "{:?}", deleted.errors);
    assert!(!org_exists(&keys, "org-x").await);
    let visibility = sqlx::query_scalar::<_, i64>(
        "SELECT COUNT(*) FROM model_group_visibility WHERE org_id = 'org-x'",
    )
    .fetch_one(&registry)
    .await
    .unwrap();
    let quota = sqlx::query_scalar::<_, i64>(
        "SELECT COUNT(*) FROM quota_policies WHERE scope_kind = 'org' AND scope_id = 'org-x'",
    )
    .fetch_one(&registry)
    .await
    .unwrap();
    assert_eq!(visibility, 1, "模型可见范围跨库引用只登记不清理");
    assert_eq!(quota, 1, "组织配额跨库引用只登记不清理");
    let changes_text = audit_column(&registry, "c481_cross_db", "changes_json").await;
    let changes: serde_json::Value = serde_json::from_str(&changes_text).unwrap();
    assert_eq!(changes[0]["snapshot"]["id"], "org-x");
    assert_eq!(changes[0]["member_impact"]["count"], 1);
}
