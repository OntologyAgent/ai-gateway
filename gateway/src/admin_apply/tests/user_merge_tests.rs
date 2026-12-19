use super::org_write_tests::{audit_column, change, registry_pool};
use super::*;

async fn keys_pool(with_model_tables: bool) -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    let mut ddls = vec![
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE subjects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, org_id TEXT NOT NULL, enabled INTEGER NOT NULL)",
    ];
    if with_model_tables {
        ddls.push("CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, login_name TEXT, display_name TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL)");
        ddls.push("CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))");
        ddls.push("CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))");
        ddls.push("CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL)");
        ddls.push("CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL)");
        ddls.push("CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)");
        ddls.push("CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT, allowed_models TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0, metadata TEXT)");
    } else {
        ddls.push("CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL)");
    }
    for ddl in ddls {
        sqlx::query(ddl).execute(&pool).await.unwrap();
    }
    if with_model_tables {
        for sql in [
            "INSERT INTO organizations VALUES ('o1','t1','internal',1)",
            "INSERT INTO organizations VALUES ('o2','t1','internal',1)",
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('u-src','t1','internal','old','旧用户',1,'active')",
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('u-dst','t1','internal','new','新用户',1,'active')",
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('u-off','t1','internal','off','停用',0,'disabled')",
            "INSERT INTO organization_memberships VALUES ('u-src','o1','org_member',1)",
            "INSERT INTO organization_memberships VALUES ('u-src','o2','org_member',0)",
            "INSERT INTO organization_memberships VALUES ('u-dst','o1','org_admin',1)",
            "INSERT INTO team_memberships VALUES ('tm1','u-src','user',1)",
            "INSERT INTO team_memberships VALUES ('tm2','u-src','admin',1)",
            "INSERT INTO team_memberships VALUES ('tm1','u-dst','admin',1)",
            "INSERT INTO virtual_keys (id, tenant_id, subject_id, key_hash, enabled, user_id, team_id, is_service_account) VALUES ('k1','t1','u-src','h1',1,'u-src',NULL,0)",
            "INSERT INTO virtual_keys (id, tenant_id, subject_id, key_hash, enabled, user_id, team_id, is_service_account) VALUES ('k2','t1','u-src','h2',1,'u-src','tm1',0)",
            "INSERT INTO virtual_keys (id, tenant_id, subject_id, key_hash, enabled, user_id, team_id, is_service_account) VALUES ('k3','t1','u-dst','h3',1,'u-dst',NULL,0)",
            "INSERT INTO virtual_keys (id, tenant_id, subject_id, key_hash, enabled, user_id, team_id, is_service_account) VALUES ('k4','t1','tm1','h4',1,NULL,'tm1',1)",
        ] {
            sqlx::query(sql).execute(&pool).await.unwrap();
        }
    }
    pool
}

fn merge(source: &str, target: &str) -> Op {
    Op::UserMerge {
        source_user_id: source.into(),
        target_user_id: target.into(),
    }
}

#[tokio::test]
async fn user_merge_moves_keys_memberships_and_deletes_source() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert!(display.users && display.org_memberships && display.team_memberships);
    assert!(display.key.ownership_ready());

    let doc = change("c_merge_1", vec![merge("u-src", "u-dst")]);
    let (preview, _) = plan_keys(&keys, &doc, display, false).await.unwrap();
    assert!(preview.ok, "{:?}", preview.errors);
    assert!(!preview.reload_required, "身份库写入不需要重载");
    let preview_count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM users")
        .fetch_one(&keys)
        .await
        .unwrap();
    assert_eq!(preview_count, 3, "预览不改数据");

    let report = apply_keys(&registry, &keys, &doc, display).await.unwrap();
    assert!(report.ok, "{:?}", report.errors);
    assert_eq!(
        audit_column(&registry, "c_merge_1", "category").await,
        "permission"
    );
    let diff = audit_column(&registry, "c_merge_1", "changes_json").await;
    assert!(diff.contains("user.merge"), "{diff}");

    let users: Vec<String> = sqlx::query_scalar("SELECT id FROM users ORDER BY id")
        .fetch_all(&keys)
        .await
        .unwrap();
    assert_eq!(users, vec!["u-dst".to_string(), "u-off".to_string()]);

    let org_members: Vec<(String, String, i64)> = sqlx::query_as(
        "SELECT organization_id, user_role, enabled FROM organization_memberships WHERE user_id='u-dst' ORDER BY organization_id",
    )
    .fetch_all(&keys)
    .await
    .unwrap();
    assert_eq!(
        org_members,
        vec![
            ("o1".to_string(), "org_admin".to_string(), 1),
            ("o2".to_string(), "org_member".to_string(), 0),
        ]
    );
    let source_org_count: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM organization_memberships WHERE user_id='u-src'")
            .fetch_one(&keys)
            .await
            .unwrap();
    assert_eq!(source_org_count, 0);

    let team_members: Vec<(String, String, i64)> = sqlx::query_as(
        "SELECT team_id, role, enabled FROM team_memberships WHERE user_id='u-dst' ORDER BY team_id",
    )
    .fetch_all(&keys)
    .await
    .unwrap();
    assert_eq!(
        team_members,
        vec![
            ("tm1".to_string(), "admin".to_string(), 1),
            ("tm2".to_string(), "admin".to_string(), 1),
        ]
    );

    let key_owners: Vec<(String, Option<String>)> =
        sqlx::query_as("SELECT id, user_id FROM virtual_keys ORDER BY id")
            .fetch_all(&keys)
            .await
            .unwrap();
    assert_eq!(
        key_owners,
        vec![
            ("k1".to_string(), Some("u-dst".to_string())),
            ("k2".to_string(), Some("u-dst".to_string())),
            ("k3".to_string(), Some("u-dst".to_string())),
            ("k4".to_string(), None),
        ]
    );

    let replay = apply_keys(&registry, &keys, &doc, display).await.unwrap();
    assert!(replay.ok && replay.replayed, "{:?}", replay.errors);
}

#[tokio::test]
async fn user_merge_rejects_missing_self_disabled_and_old_store() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    for (index, op, expected) in [
        (1, merge("u-src", "u-src"), "不能把用户合并到自己"),
        (2, merge("nope", "u-dst"), "待合并用户不存在"),
        (3, merge("u-src", "u-dst2"), "目标用户不存在"),
        (4, merge("u-src", "u-off"), "目标用户已停用"),
        // 目标已停用后即使源不存在也不该动数据
        (5, merge("u-src", "u-off"), "目标用户已停用"),
    ] {
        let report = apply_keys(
            &registry,
            &keys,
            &change(&format!("c_merge_bad_{index}"), vec![op]),
            display,
        )
        .await
        .unwrap();
        assert!(!report.ok, "case {index} 应被拒绝");
        let message = report.errors.join("；");
        assert!(message.contains(expected), "case {index}: {message}");
    }
    let count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM users")
        .fetch_one(&keys)
        .await
        .unwrap();
    assert_eq!(count, 3, "被拒绝的合并不得改动数据");

    let old_registry = registry_pool().await;
    let old_keys = keys_pool(false).await;
    let old_display = DisplayColumns::detect_keys(&old_keys).await;
    let report = apply_keys(
        &old_registry,
        &old_keys,
        &change("c_merge_old", vec![merge("u-src", "u-dst")]),
        old_display,
    )
    .await
    .unwrap();
    assert!(!report.ok);
    let message = report.errors.join("；");
    assert!(message.contains("缺少用户合并所需的表或列"), "{message}");
    assert!(message.contains("admin migrate --keys"), "{message}");
}
