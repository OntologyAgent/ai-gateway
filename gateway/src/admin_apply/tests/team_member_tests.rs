//! #141 团队成员：停用用户新加入拒绝、最后一名启用团队管理员口径与旧身份库失败关闭（网关侧）。
//!
//! 对应 docs/test/141-维护团队成员与成员密钥级联.md 的 AC-1、AC-2。只写测试与夹具，不改产品实现。

use super::org_write_tests::{change, registry_pool};
use super::*;

async fn keys_pool_full() -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    for ddl in [
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, login_name TEXT, display_name TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0)",
    ] {
        sqlx::query(ddl).execute(&pool).await.unwrap();
    }
    pool
}

/// 旧身份库：其余表齐全，但 `users` 表缺失或缺少展示列（`kind` / `login_name` / `display_name` / `status`）。
enum UsersShape {
    MissingTable,
    MissingColumn(&'static str),
    /// 只满足 CLI 结构门槛的 4 列（id/tenant_id/enabled/status），缺 kind/login_name/display_name。
    CoreOnly,
}

async fn keys_pool_old(shape: UsersShape) -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    let mut ddls: Vec<String> = vec![
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)".to_string(),
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))".to_string(),
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL)".to_string(),
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))".to_string(),
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL)".to_string(),
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)".to_string(),
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0)".to_string(),
    ];
    match shape {
        UsersShape::MissingTable => {}
        UsersShape::MissingColumn(column) => {
            let columns = [
                "id TEXT PRIMARY KEY",
                "tenant_id TEXT NOT NULL",
                "kind TEXT NOT NULL",
                "login_name TEXT",
                "display_name TEXT",
                "enabled INTEGER NOT NULL",
                "status TEXT NOT NULL",
            ]
            .into_iter()
            .filter(|ddl| !ddl.starts_with(column))
            .collect::<Vec<_>>()
            .join(", ");
            ddls.push(format!("CREATE TABLE users ({columns})"));
        }
        UsersShape::CoreOnly => ddls.push(
            "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, status TEXT NOT NULL)"
                .to_string(),
        ),
    }
    for ddl in ddls {
        sqlx::query(sqlx::AssertSqlSafe(ddl))
            .execute(&pool)
            .await
            .unwrap();
    }
    pool
}

async fn seed_org(pool: &SqlitePool, id: &str, tenant: &str, enabled: bool) {
    sqlx::query(
        "INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES (?1, ?2, 'internal', ?3)",
    )
    .bind(id)
    .bind(tenant)
    .bind(i64::from(enabled))
    .execute(pool)
    .await
    .unwrap();
}

async fn seed_user(pool: &SqlitePool, id: &str, tenant: &str, enabled: bool, status: &str) {
    sqlx::query(
        "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES (?1, ?2, 'internal', ?1, ?1, ?3, ?4)",
    )
    .bind(id)
    .bind(tenant)
    .bind(i64::from(enabled))
    .bind(status)
    .execute(pool)
    .await
    .unwrap();
}

async fn seed_org_member(pool: &SqlitePool, user_id: &str, org_id: &str, enabled: bool) {
    sqlx::query(
        "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (?1, ?2, 'org_member', ?3)",
    )
    .bind(user_id)
    .bind(org_id)
    .bind(i64::from(enabled))
    .execute(pool)
    .await
    .unwrap();
}

async fn seed_team(pool: &SqlitePool, id: &str, org_id: Option<&str>, enabled: bool) {
    sqlx::query(
        "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) VALUES (?1, 't1', ?2, ?1, NULL, NULL, ?3)",
    )
    .bind(id)
    .bind(org_id)
    .bind(i64::from(enabled))
    .execute(pool)
    .await
    .unwrap();
}

async fn seed_team_member(
    pool: &SqlitePool,
    team_id: &str,
    user_id: &str,
    role: &str,
    enabled: bool,
) {
    sqlx::query(
        "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES (?1, ?2, ?3, ?4)",
    )
    .bind(team_id)
    .bind(user_id)
    .bind(role)
    .bind(i64::from(enabled))
    .execute(pool)
    .await
    .unwrap();
}

fn team_member(team_id: &str, user_id: &str, role: &str, enabled: bool) -> Op {
    Op::TeamMemberUpsert {
        team_id: team_id.into(),
        user_id: user_id.into(),
        role: role.into(),
        enabled,
    }
}

fn team_member_remove(team_id: &str, user_id: &str) -> Op {
    Op::TeamMemberRemove {
        team_id: team_id.into(),
        user_id: user_id.into(),
    }
}

async fn team_member_row(
    pool: &SqlitePool,
    team_id: &str,
    user_id: &str,
) -> Option<(String, bool)> {
    let row = sqlx::query(
        "SELECT role, enabled FROM team_memberships WHERE team_id = ?1 AND user_id = ?2",
    )
    .bind(team_id)
    .bind(user_id)
    .fetch_optional(pool)
    .await
    .unwrap()?;
    Some((row.get("role"), row.get::<i64, _>("enabled") != 0))
}

async fn memberships_snapshot(pool: &SqlitePool) -> Vec<(String, String, String, i64)> {
    sqlx::query(
        "SELECT team_id, user_id, role, enabled FROM team_memberships ORDER BY team_id, user_id",
    )
    .fetch_all(pool)
    .await
    .unwrap()
    .into_iter()
    .map(|row| {
        (
            row.get("team_id"),
            row.get("user_id"),
            row.get("role"),
            row.get("enabled"),
        )
    })
    .collect()
}

fn error_text(report: &Report) -> String {
    report.errors.join("；")
}

#[tokio::test]
async fn disabled_user_cannot_join_team_newly_but_existing_membership_can_be_modified_or_removed() {
    let registry = registry_pool().await;
    let keys = keys_pool_full().await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert!(display.users && display.teams && display.team_memberships);
    seed_org(&keys, "o1", "t1", true).await;
    seed_user(&keys, "u-active", "t1", true, "active").await;
    seed_user(&keys, "u-disabled", "t1", false, "disabled").await;
    seed_user(&keys, "u-status-off", "t1", true, "disabled").await;
    seed_user(&keys, "u-existing", "t1", false, "disabled").await;
    for user_id in ["u-active", "u-disabled", "u-status-off", "u-existing"] {
        seed_org_member(&keys, user_id, "o1", true).await;
    }
    seed_team(&keys, "tm1", Some("o1"), true).await;
    seed_team(&keys, "tm-free", None, true).await;
    // 已存在的停用用户成员关系：改角色 / 启停 / 移除都要放行。
    seed_team_member(&keys, "tm1", "u-existing", "user", true).await;

    let before = memberships_snapshot(&keys).await;
    for (change_id, team_id, user_id) in [
        ("c_141_dis_new", "tm1", "u-disabled"),
        ("c_141_dis_status", "tm1", "u-status-off"),
        ("c_141_dis_free", "tm-free", "u-disabled"),
    ] {
        let op = team_member(team_id, user_id, "user", true);
        let (preview, _) = plan_keys(
            &keys,
            &change(&format!("{change_id}_plan"), vec![op.clone()]),
            display,
            false,
        )
        .await
        .unwrap();
        assert!(!preview.ok, "{change_id} 预览应拒绝");
        assert!(
            error_text(&preview).contains("用户已停用") && error_text(&preview).contains(user_id),
            "{change_id}: {:?}",
            preview.errors
        );
        let report = apply_keys(
            &registry,
            &keys,
            &change(&format!("{change_id}_apply"), vec![op]),
            display,
        )
        .await
        .unwrap();
        assert!(!report.ok, "{change_id} 应用应拒绝");
        assert!(
            error_text(&report).contains("用户已停用") && error_text(&report).contains(user_id),
            "{change_id}: {:?}",
            report.errors
        );
        assert_eq!(report.exit_code, EXIT_INVALID, "{change_id} 退出码应为 2");
    }
    assert_eq!(
        memberships_snapshot(&keys).await,
        before,
        "停用用户新加入被拒后零落库"
    );

    // 存量停用用户成员关系：改角色、停用、启用、移除都放行。
    for (change_id, op) in [
        (
            "c_141_exist_role",
            team_member("tm1", "u-existing", "admin", true),
        ),
        (
            "c_141_exist_off",
            team_member("tm1", "u-existing", "user", false),
        ),
        (
            "c_141_exist_on",
            team_member("tm1", "u-existing", "user", true),
        ),
    ] {
        let report = apply_keys(&registry, &keys, &change(change_id, vec![op]), display)
            .await
            .unwrap();
        assert!(report.ok, "{change_id}: {:?}", report.errors);
    }
    let removed = apply_keys(
        &registry,
        &keys,
        &change(
            "c_141_exist_remove",
            vec![team_member_remove("tm1", "u-existing")],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(removed.ok, "{:?}", removed.errors);
    assert_eq!(team_member_row(&keys, "tm1", "u-existing").await, None);

    // 启用用户重复添加按修改处理：同一行更新，不新增成员行。
    let added = apply_keys(
        &registry,
        &keys,
        &change(
            "c_141_active_add",
            vec![team_member("tm1", "u-active", "user", true)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(added.ok, "{:?}", added.errors);
    let again = apply_keys(
        &registry,
        &keys,
        &change(
            "c_141_active_update",
            vec![team_member("tm1", "u-active", "admin", true)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(again.ok, "{:?}", again.errors);
    assert_eq!(
        team_member_row(&keys, "tm1", "u-active").await,
        Some(("admin".into(), true))
    );
    let count: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM team_memberships WHERE team_id = 'tm1' AND user_id = 'u-active'",
    )
    .fetch_one(&keys)
    .await
    .unwrap();
    assert_eq!(count, 1, "重复添加不新增成员行");
}

#[tokio::test]
async fn last_team_admin_counting_excludes_disabled_users_and_disabled_memberships() {
    let registry = registry_pool().await;
    let keys = keys_pool_full().await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_org(&keys, "o1", "t1", true).await;
    for (id, enabled, status) in [
        ("u-admin-a", true, "active"),
        ("u-admin-b", true, "active"),
        ("u-dead-admin", false, "disabled"),
        ("u-off-admin", true, "active"),
    ] {
        seed_user(&keys, id, "t1", enabled, status).await;
        seed_org_member(&keys, id, "o1", true).await;
    }
    // tm1：唯一启用管理员是 u-admin-a；停用用户管理员与停用成员关系管理员都不计入。
    seed_team(&keys, "tm1", Some("o1"), true).await;
    seed_team_member(&keys, "tm1", "u-admin-a", "admin", true).await;
    seed_team_member(&keys, "tm1", "u-dead-admin", "admin", true).await;
    seed_team_member(&keys, "tm1", "u-off-admin", "admin", false).await;

    let before = memberships_snapshot(&keys).await;
    for (change_id, op) in [
        ("c_141_last_remove", team_member_remove("tm1", "u-admin-a")),
        (
            "c_141_last_demote",
            team_member("tm1", "u-admin-a", "user", true),
        ),
        (
            "c_141_last_disable",
            team_member("tm1", "u-admin-a", "admin", false),
        ),
    ] {
        let (preview, _) = plan_keys(
            &keys,
            &change(&format!("{change_id}_plan"), vec![op.clone()]),
            display,
            false,
        )
        .await
        .unwrap();
        assert!(!preview.ok, "{change_id} 预览应拒绝");
        assert!(
            error_text(&preview).contains("至少保留一个启用中的团队管理员：tm1"),
            "{change_id}: {:?}",
            preview.errors
        );
        let report = apply_keys(
            &registry,
            &keys,
            &change(&format!("{change_id}_apply"), vec![op]),
            display,
        )
        .await
        .unwrap();
        assert!(!report.ok, "{change_id} 应用应拒绝");
        assert!(
            error_text(&report).contains("至少保留一个启用中的团队管理员：tm1"),
            "{change_id}: {:?}",
            report.errors
        );
    }
    assert_eq!(
        memberships_snapshot(&keys).await,
        before,
        "最后管理员保护拒绝后零变化"
    );

    // 存量 0 启用管理员（唯一管理员是停用用户）不额外阻塞清理。
    seed_team(&keys, "tm-zero", Some("o1"), true).await;
    seed_team_member(&keys, "tm-zero", "u-dead-admin", "admin", true).await;
    let cleaned = apply_keys(
        &registry,
        &keys,
        &change(
            "c_141_zero_clean",
            vec![team_member_remove("tm-zero", "u-dead-admin")],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(cleaned.ok, "{:?}", cleaned.errors);
    assert_eq!(
        team_member_row(&keys, "tm-zero", "u-dead-admin").await,
        None
    );

    // 停用团队下的最后管理员同样受保护。
    seed_team(&keys, "tm-off", Some("o1"), false).await;
    seed_team_member(&keys, "tm-off", "u-admin-b", "admin", true).await;
    let off_team = apply_keys(
        &registry,
        &keys,
        &change(
            "c_141_off_team",
            vec![team_member_remove("tm-off", "u-admin-b")],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!off_team.ok, "停用团队的最后管理员仍受保护");
    assert!(error_text(&off_team).contains("至少保留一个启用中的团队管理员：tm-off"));
    assert!(team_member_row(&keys, "tm-off", "u-admin-b")
        .await
        .is_some());

    // 双管理员对照：提为两名启用管理员后允许移除其中一名；另一组允许降级其中一名。
    seed_team(&keys, "tm-dual", Some("o1"), true).await;
    seed_team_member(&keys, "tm-dual", "u-admin-a", "admin", true).await;
    seed_team_member(&keys, "tm-dual", "u-admin-b", "admin", true).await;
    let removed = apply_keys(
        &registry,
        &keys,
        &change(
            "c_141_dual_remove",
            vec![team_member_remove("tm-dual", "u-admin-a")],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(removed.ok, "{:?}", removed.errors);
    assert_eq!(team_member_row(&keys, "tm-dual", "u-admin-a").await, None);

    seed_team(&keys, "tm-dual2", Some("o1"), true).await;
    seed_team_member(&keys, "tm-dual2", "u-admin-a", "admin", true).await;
    seed_team_member(&keys, "tm-dual2", "u-admin-b", "admin", true).await;
    let demoted = apply_keys(
        &registry,
        &keys,
        &change(
            "c_141_dual_demote",
            vec![team_member("tm-dual2", "u-admin-a", "user", true)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(demoted.ok, "{:?}", demoted.errors);
    assert_eq!(
        team_member_row(&keys, "tm-dual2", "u-admin-a").await,
        Some(("user".into(), true))
    );
}

#[tokio::test]
async fn team_member_ops_fail_closed_when_users_store_incomplete() {
    for (label, shape) in [
        ("缺 users 表", UsersShape::MissingTable),
        ("users 缺 status 列", UsersShape::MissingColumn("status")),
        (
            "users 缺 display_name 列",
            UsersShape::MissingColumn("display_name"),
        ),
        ("users 只有 4 个核心列", UsersShape::CoreOnly),
    ] {
        let registry = registry_pool().await;
        let keys = keys_pool_old(shape).await;
        let display = DisplayColumns::detect_keys(&keys).await;
        assert!(display.team_memberships && display.teams, "{label}");
        assert!(!display.users, "{label}");
        seed_team(&keys, "tm1", None, true).await;
        seed_team_member(&keys, "tm1", "u1", "admin", true).await;
        let before = memberships_snapshot(&keys).await;

        for (change_id, op) in [
            ("c_141_old_upsert", team_member("tm1", "u2", "user", true)),
            ("c_141_old_remove", team_member_remove("tm1", "u1")),
        ] {
            let (preview, _) = plan_keys(
                &keys,
                &change(&format!("{change_id}_plan"), vec![op.clone()]),
                display,
                false,
            )
            .await
            .unwrap();
            assert!(!preview.ok, "{label}/{change_id} 预览应拒绝");
            let text = error_text(&preview);
            assert!(
                text.contains("用户表") && text.contains("admin migrate --keys"),
                "{label}/{change_id} 预览提示：{text}"
            );
            assert_eq!(
                preview.exit_code, EXIT_INVALID,
                "{label}/{change_id} 预览退出码 2"
            );

            let report = apply_keys(
                &registry,
                &keys,
                &change(&format!("{change_id}_apply"), vec![op]),
                display,
            )
            .await
            .unwrap();
            assert!(!report.ok, "{label}/{change_id} 应用应拒绝");
            let text = error_text(&report);
            assert!(
                text.contains("用户表") && text.contains("admin migrate --keys"),
                "{label}/{change_id} 应用提示：{text}"
            );
            assert_eq!(
                report.exit_code, EXIT_INVALID,
                "{label}/{change_id} 应用退出码 2"
            );
        }
        assert_eq!(
            memberships_snapshot(&keys).await,
            before,
            "{label} 拒绝后零落库"
        );

        // 其他操作照常：团队停用不依赖 users 表。
        let disabled = apply_keys(
            &registry,
            &keys,
            &change(
                "c_141_old_team_disable",
                vec![Op::TeamDisable { id: "tm1".into() }],
            ),
            display,
        )
        .await
        .unwrap();
        assert!(disabled.ok, "{label} 其他操作应照常：{:?}", disabled.errors);
    }
}
