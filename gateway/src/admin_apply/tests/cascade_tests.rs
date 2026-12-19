use super::org_write_tests::{change, registry_pool};
use super::*;

async fn keys_pool() -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    for ddl in [
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE subjects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, org_id TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, login_name TEXT, display_name TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE dictionary_entries (kind TEXT NOT NULL, id TEXT NOT NULL, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, PRIMARY KEY (kind, id))",
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT, allowed_models TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0, metadata TEXT)",
    ] {
        sqlx::query(ddl).execute(&pool).await.unwrap();
    }
    for sql in [
        "INSERT INTO organizations VALUES ('o1','t1','internal',1)",
        "INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u1','t1','internal',1,'active')",
        "INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u2','t1','internal',1,'active')",
        "INSERT INTO organization_memberships VALUES ('u1','o1','org_member',1)",
        "INSERT INTO organization_memberships VALUES ('u2','o1','org_member',1)",
        "INSERT INTO teams VALUES ('tm1','t1','o1','团队1',NULL,NULL,1)",
        "INSERT INTO teams VALUES ('tm2','t1','o1','团队2',NULL,NULL,1)",
        "INSERT INTO team_memberships VALUES ('tm1','u1','user',1)",
        "INSERT INTO team_memberships VALUES ('tm1','u2','admin',1)",
        "INSERT INTO team_memberships VALUES ('tm2','u1','admin',1)",
    ] {
        sqlx::query(sql).execute(&pool).await.unwrap();
    }
    pool
}

async fn seed_key(
    pool: &SqlitePool,
    id: &str,
    user_id: Option<&str>,
    team_id: Option<&str>,
    service_account: bool,
) {
    sqlx::query(
        "INSERT INTO virtual_keys (id, tenant_id, subject_id, key_hash, enabled, user_id, organization_id, team_id, is_service_account) VALUES (?1, 't1', 'sub', ?2, 1, ?3, 'o1', ?4, ?5)",
    )
    .bind(id)
    .bind(format!("hash-{id}"))
    .bind(user_id)
    .bind(team_id)
    .bind(i64::from(service_account))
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

#[tokio::test]
async fn user_disable_cascades_its_keys_but_keeps_service_account_keys() {
    let registry = registry_pool().await;
    let keys = keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert!(display.key.ownership_ready());
    seed_key(&keys, "k-user", Some("u1"), None, false).await;
    seed_key(&keys, "k-team", Some("u1"), Some("tm1"), false).await;
    seed_key(&keys, "k-sa", None, Some("tm1"), true).await;
    seed_key(&keys, "k-other", Some("u2"), Some("tm1"), false).await;

    let report = apply_keys(
        &registry,
        &keys,
        &change("c_cascade_user", vec![Op::UserDisable { id: "u1".into() }]),
        display,
    )
    .await
    .unwrap();
    assert!(report.ok, "{:?}", report.errors);
    assert!(!key_enabled(&keys, "k-user").await);
    assert!(!key_enabled(&keys, "k-team").await);
    assert!(key_enabled(&keys, "k-sa").await, "服务账号密钥不受影响");
    assert!(
        key_enabled(&keys, "k-other").await,
        "其他用户的密钥不受影响"
    );

    // 重新启用用户不会自动恢复已停用的密钥
    let report = apply_keys(
        &registry,
        &keys,
        &change(
            "c_cascade_user_enable",
            vec![Op::UserEnable { id: "u1".into() }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(report.ok, "{:?}", report.errors);
    assert!(!key_enabled(&keys, "k-user").await);
}

#[tokio::test]
async fn removing_team_member_disables_only_its_keys_in_that_team() {
    let registry = registry_pool().await;
    let keys = keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_key(&keys, "k-tm1", Some("u1"), Some("tm1"), false).await;
    seed_key(&keys, "k-tm2", Some("u1"), Some("tm2"), false).await;
    seed_key(&keys, "k-personal", Some("u1"), None, false).await;
    seed_key(&keys, "k-sa", None, Some("tm1"), true).await;
    seed_key(&keys, "k-other", Some("u2"), Some("tm1"), false).await;

    let report = apply_keys(
        &registry,
        &keys,
        &change(
            "c_cascade_tm_remove",
            vec![Op::TeamMemberRemove {
                team_id: "tm1".into(),
                user_id: "u1".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(report.ok, "{:?}", report.errors);
    assert!(!key_enabled(&keys, "k-tm1").await);
    assert!(key_enabled(&keys, "k-tm2").await, "其他团队的密钥不受影响");
    assert!(key_enabled(&keys, "k-personal").await, "个人密钥不受影响");
    assert!(key_enabled(&keys, "k-sa").await, "服务账号密钥保留");
    assert!(
        key_enabled(&keys, "k-other").await,
        "其他用户的密钥不受影响"
    );
}

#[tokio::test]
async fn disabling_team_membership_also_disables_its_team_keys() {
    let registry = registry_pool().await;
    let keys = keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_key(&keys, "k-tm1", Some("u1"), Some("tm1"), false).await;
    seed_key(&keys, "k-tm2", Some("u1"), Some("tm2"), false).await;

    let report = apply_keys(
        &registry,
        &keys,
        &change(
            "c_cascade_tm_disable",
            vec![Op::TeamMemberUpsert {
                team_id: "tm1".into(),
                user_id: "u1".into(),
                role: "user".into(),
                enabled: false,
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(report.ok, "{:?}", report.errors);
    assert!(!key_enabled(&keys, "k-tm1").await);
    assert!(key_enabled(&keys, "k-tm2").await);
}
