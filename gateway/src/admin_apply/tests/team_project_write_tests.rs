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
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT)",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, login_name TEXT, display_name TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
    ];
    if with_model_tables {
        ddls.push("CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT)");
        ddls.push("CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))");
        ddls.push("CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT)");
    }
    for ddl in ddls {
        sqlx::query(ddl).execute(&pool).await.unwrap();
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

async fn seed_user(pool: &SqlitePool, id: &str, tenant: &str) {
    sqlx::query(
        "INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES (?1, ?2, 'internal', 1, 'active')",
    )
    .bind(id)
    .bind(tenant)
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

fn team(id: &str, org_id: Option<&str>, name: Option<&str>, enabled: bool) -> Op {
    Op::TeamUpsert {
        id: id.into(),
        tenant_id: "t1".into(),
        organization_id: org_id.map(Into::into),
        name: name.map(Into::into),
        team_alias: None,
        description: None,
        models: None,
        enabled,
    }
}

fn team_member(team_id: &str, user_id: &str, role: &str, enabled: bool) -> Op {
    Op::TeamMemberUpsert {
        team_id: team_id.into(),
        user_id: user_id.into(),
        role: role.into(),
        enabled,
    }
}

fn project(id: &str, team_id: &str, name: Option<&str>, enabled: bool) -> Op {
    Op::ProjectUpsert {
        id: id.into(),
        tenant_id: "t1".into(),
        team_id: team_id.into(),
        project_alias: None,
        name: name.map(Into::into),
        description: None,
        models: None,
        enabled,
    }
}

async fn team_row(
    pool: &SqlitePool,
    id: &str,
) -> Option<(String, Option<String>, Option<String>, bool)> {
    let row =
        sqlx::query("SELECT tenant_id, organization_id, name, enabled FROM teams WHERE id = ?1")
            .bind(id)
            .fetch_optional(pool)
            .await
            .unwrap()?;
    Some((
        row.get("tenant_id"),
        row.get("organization_id"),
        row.get("name"),
        row.get::<i64, _>("enabled") != 0,
    ))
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

async fn project_row(
    pool: &SqlitePool,
    id: &str,
) -> Option<(String, String, Option<String>, bool)> {
    let row = sqlx::query("SELECT tenant_id, team_id, name, enabled FROM projects WHERE id = ?1")
        .bind(id)
        .fetch_optional(pool)
        .await
        .unwrap()?;
    Some((
        row.get("tenant_id"),
        row.get("team_id"),
        row.get("name"),
        row.get::<i64, _>("enabled") != 0,
    ))
}

#[tokio::test]
async fn team_upsert_lands_moves_and_checks_org_tenant() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert!(display.teams && display.team_memberships && display.projects);
    seed_org(&keys, "org-a", "t1", true).await;
    seed_org(&keys, "org-b", "t2", true).await;
    seed_org(&keys, "org-off", "t1", false).await;

    // 独立团队（不挂组织）允许
    let independent = apply_keys(
        &registry,
        &keys,
        &change(
            "c_team_1",
            vec![team("tm-free", None, Some("自由团队"), true)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(independent.ok, "{:?}", independent.errors);
    assert!(!independent.reload_required);
    assert_eq!(
        team_row(&keys, "tm-free").await,
        Some(("t1".into(), None, Some("自由团队".into()), true))
    );

    // 挂到组织
    let attached = apply_keys(
        &registry,
        &keys,
        &change(
            "c_team_2",
            vec![team("tm-a", Some("org-a"), Some("研发团队"), true)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(attached.ok, "{:?}", attached.errors);
    assert_eq!(
        team_row(&keys, "tm-a").await,
        Some((
            "t1".into(),
            Some("org-a".into()),
            Some("研发团队".into()),
            true
        ))
    );

    for (change_id, org_id, expected) in [
        ("c_team_3", "nope", "所属组织不存在"),
        ("c_team_4", "org-b", "必须在同一个租户"),
        ("c_team_5", "org-off", "所属组织已停用"),
    ] {
        let report = apply_keys(
            &registry,
            &keys,
            &change(change_id, vec![team("tm-x", Some(org_id), None, true)]),
            display,
        )
        .await
        .unwrap();
        assert!(!report.ok, "{change_id} 应被拒绝");
        assert!(
            report.errors.iter().any(|e| e.contains(expected)),
            "{change_id}: {:?}",
            report.errors
        );
    }
    assert!(team_row(&keys, "tm-x").await.is_none());

    let mut retenant = team("tm-a", Some("org-a"), None, true);
    if let Op::TeamUpsert { tenant_id, .. } = &mut retenant {
        *tenant_id = "t2".into();
    }
    let report = apply_keys(
        &registry,
        &keys,
        &change("c_team_6", vec![retenant]),
        display,
    )
    .await
    .unwrap();
    assert!(!report.ok);
    assert!(report
        .errors
        .iter()
        .any(|e| e.contains("团队所属租户建好后不可修改")));
}

#[tokio::test]
async fn team_disable_and_enable_toggle_the_flag() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    apply_keys(
        &registry,
        &keys,
        &change("c_team_7", vec![team("tm1", None, None, true)]),
        display,
    )
    .await
    .unwrap();

    let disabled = apply_keys(
        &registry,
        &keys,
        &change("c_team_8", vec![Op::TeamDisable { id: "tm1".into() }]),
        display,
    )
    .await
    .unwrap();
    assert!(disabled.ok, "{:?}", disabled.errors);
    assert!(!team_row(&keys, "tm1").await.unwrap().3);

    let enabled = apply_keys(
        &registry,
        &keys,
        &change("c_team_9", vec![Op::TeamEnable { id: "tm1".into() }]),
        display,
    )
    .await
    .unwrap();
    assert!(enabled.ok, "{:?}", enabled.errors);
    assert!(team_row(&keys, "tm1").await.unwrap().3);

    let missing = apply_keys(
        &registry,
        &keys,
        &change("c_team_10", vec![Op::TeamDisable { id: "nope".into() }]),
        display,
    )
    .await
    .unwrap();
    assert!(!missing.ok);
    assert!(missing.errors.iter().any(|e| e.contains("团队不存在")));
}

#[tokio::test]
async fn team_member_checks_org_membership_and_protects_last_admin() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_org(&keys, "org-a", "t1", true).await;
    for (id, tenant) in [("u1", "t1"), ("u2", "t1"), ("u3", "t1"), ("u-other", "t2")] {
        seed_user(&keys, id, tenant).await;
    }
    seed_org_member(&keys, "u1", "org-a", true).await;
    seed_org_member(&keys, "u2", "org-a", true).await;
    seed_org_member(&keys, "u3", "org-a", false).await;
    apply_keys(
        &registry,
        &keys,
        &change("c_tm_1", vec![team("tm-a", Some("org-a"), None, true)]),
        display,
    )
    .await
    .unwrap();

    // 停用的组织成员关系与跨租户用户都不能加入团队
    for (change_id, user_id, expected) in [
        ("c_tm_2", "u3", "成员关系已停用"),
        ("c_tm_3", "u-other", "必须在同一个租户"),
    ] {
        let report = apply_keys(
            &registry,
            &keys,
            &change(change_id, vec![team_member("tm-a", user_id, "user", true)]),
            display,
        )
        .await
        .unwrap();
        assert!(!report.ok, "{change_id}");
        assert!(
            report.errors.iter().any(|e| e.contains(expected)),
            "{change_id}: {:?}",
            report.errors
        );
    }
    let missing = apply_keys(
        &registry,
        &keys,
        &change("c_tm_4", vec![team_member("nope", "u1", "user", true)]),
        display,
    )
    .await
    .unwrap();
    assert!(!missing.ok);
    assert!(missing.errors.iter().any(|e| e.contains("团队不存在")));

    for (change_id, op) in [
        ("c_tm_5", team_member("tm-a", "u1", "admin", true)),
        ("c_tm_6", team_member("tm-a", "u2", "user", true)),
    ] {
        let report = apply_keys(&registry, &keys, &change(change_id, vec![op]), display)
            .await
            .unwrap();
        assert!(report.ok, "{:?}", report.errors);
    }
    assert_eq!(
        team_member_row(&keys, "tm-a", "u1").await,
        Some(("admin".into(), true))
    );

    // 最后一个启用管理员不能被移除、降级、停用
    for (change_id, op) in [
        (
            "c_tm_7",
            Op::TeamMemberRemove {
                team_id: "tm-a".into(),
                user_id: "u1".into(),
            },
        ),
        ("c_tm_8", team_member("tm-a", "u1", "user", true)),
        ("c_tm_9", team_member("tm-a", "u1", "admin", false)),
    ] {
        let report = apply_keys(&registry, &keys, &change(change_id, vec![op]), display)
            .await
            .unwrap();
        assert!(!report.ok, "{change_id}");
        assert!(
            report
                .errors
                .iter()
                .any(|e| e.contains("至少保留一个启用中的团队管理员")),
            "{change_id}: {:?}",
            report.errors
        );
    }
    let promoted = apply_keys(
        &registry,
        &keys,
        &change("c_tm_10", vec![team_member("tm-a", "u2", "admin", true)]),
        display,
    )
    .await
    .unwrap();
    assert!(promoted.ok, "{:?}", promoted.errors);
    let demoted = apply_keys(
        &registry,
        &keys,
        &change("c_tm_11", vec![team_member("tm-a", "u1", "user", true)]),
        display,
    )
    .await
    .unwrap();
    assert!(demoted.ok, "{:?}", demoted.errors);

    // 独立团队（不挂组织）不要求组织成员关系
    let free_team = apply_keys(
        &registry,
        &keys,
        &change("c_tm_12", vec![team("tm-free", None, None, true)]),
        display,
    )
    .await
    .unwrap();
    assert!(free_team.ok, "{:?}", free_team.errors);
    let no_org = apply_keys(
        &registry,
        &keys,
        &change(
            "c_tm_13",
            vec![team_member("tm-free", "u-other", "admin", true)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!no_org.ok, "跨租户仍拒绝");
    let free = apply_keys(
        &registry,
        &keys,
        &change("c_tm_14", vec![team_member("tm-free", "u3", "user", true)]),
        display,
    )
    .await
    .unwrap();
    assert!(free.ok, "{:?}", free.errors);
}

#[tokio::test]
async fn project_upsert_requires_a_valid_team_and_disable_works() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_org(&keys, "org-a", "t1", true).await;
    seed_user(&keys, "u1", "t1").await;
    for (change_id, op) in [
        ("c_pj_team_1", team("tm-a", Some("org-a"), None, true)),
        ("c_pj_team_2", team("tm-off", None, None, false)),
        ("c_pj_team_3", team("tm-t2", None, None, true)),
    ] {
        let report = apply_keys(&registry, &keys, &change(change_id, vec![op]), display)
            .await
            .unwrap();
        assert!(report.ok, "{:?}", report.errors);
    }
    sqlx::query("UPDATE teams SET tenant_id = 't2' WHERE id = 'tm-t2'")
        .execute(&keys)
        .await
        .unwrap();

    let created = apply_keys(
        &registry,
        &keys,
        &change(
            "c_pj_1",
            vec![project("p1", "tm-a", Some("结算项目"), true)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(created.ok, "{:?}", created.errors);
    assert_eq!(
        project_row(&keys, "p1").await,
        Some(("t1".into(), "tm-a".into(), Some("结算项目".into()), true))
    );

    for (change_id, team_id, expected) in [
        ("c_pj_2", "nope", "所属团队不存在"),
        ("c_pj_3", "tm-t2", "必须在同一个租户"),
        ("c_pj_4", "tm-off", "所属团队已停用"),
    ] {
        let report = apply_keys(
            &registry,
            &keys,
            &change(change_id, vec![project("p2", team_id, None, true)]),
            display,
        )
        .await
        .unwrap();
        assert!(!report.ok, "{change_id}");
        assert!(
            report.errors.iter().any(|e| e.contains(expected)),
            "{change_id}: {:?}",
            report.errors
        );
    }
    assert!(project_row(&keys, "p2").await.is_none());

    let disabled = apply_keys(
        &registry,
        &keys,
        &change("c_pj_5", vec![Op::ProjectDisable { id: "p1".into() }]),
        display,
    )
    .await
    .unwrap();
    assert!(disabled.ok, "{:?}", disabled.errors);
    assert!(!project_row(&keys, "p1").await.unwrap().3);

    let missing = apply_keys(
        &registry,
        &keys,
        &change("c_pj_6", vec![Op::ProjectDisable { id: "nope".into() }]),
        display,
    )
    .await
    .unwrap();
    assert!(!missing.ok);
    assert!(missing.errors.iter().any(|e| e.contains("项目不存在")));
}

#[tokio::test]
async fn old_keys_store_without_team_and_project_tables_is_refused() {
    let registry = registry_pool().await;
    let keys = keys_pool(false).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    for (change_id, op, expected) in [
        ("c_team_old", team("tm1", None, None, true), "缺少团队表"),
        (
            "c_tm_old",
            team_member("tm1", "u1", "user", true),
            "缺少团队成员表",
        ),
        ("c_pj_old", project("p1", "tm1", None, true), "缺少项目表"),
    ] {
        let report = apply_keys(&registry, &keys, &change(change_id, vec![op]), display)
            .await
            .unwrap();
        assert!(!report.ok, "{change_id}");
        let message = report.errors.join("；");
        assert!(message.contains(expected), "{change_id}: {message}");
        assert!(message.contains("admin migrate --keys"), "{message}");
    }
}

#[tokio::test]
async fn team_and_project_models_are_saved_preserved_and_cleared() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert!(display.team_models && display.project_models);
    let mut create_team = team("tm-m", None, Some("模型团队"), true);
    if let Op::TeamUpsert { models, .. } = &mut create_team {
        *models = Some(vec!["g2".into(), "g4".into()]);
    }
    let created = apply_keys(
        &registry,
        &keys,
        &change("c_models_1", vec![create_team]),
        display,
    )
    .await
    .unwrap();
    assert!(created.ok, "{:?}", created.errors);
    let raw: Option<String> = sqlx::query_scalar("SELECT models FROM teams WHERE id = 'tm-m'")
        .fetch_one(&keys)
        .await
        .unwrap();
    assert_eq!(raw.as_deref(), Some(r#"["g2","g4"]"#));

    // 不传 models 时保留原值
    let kept = apply_keys(
        &registry,
        &keys,
        &change("c_models_2", vec![team("tm-m", None, Some("改名"), true)]),
        display,
    )
    .await
    .unwrap();
    assert!(kept.ok, "{:?}", kept.errors);
    let raw: Option<String> = sqlx::query_scalar("SELECT models FROM teams WHERE id = 'tm-m'")
        .fetch_one(&keys)
        .await
        .unwrap();
    assert_eq!(raw.as_deref(), Some(r#"["g2","g4"]"#));

    // 传空数组清空
    let mut clear_team = team("tm-m", None, Some("改名"), true);
    if let Op::TeamUpsert { models, .. } = &mut clear_team {
        *models = Some(vec![]);
    }
    let cleared = apply_keys(
        &registry,
        &keys,
        &change("c_models_3", vec![clear_team]),
        display,
    )
    .await
    .unwrap();
    assert!(cleared.ok, "{:?}", cleared.errors);
    let raw: Option<String> = sqlx::query_scalar("SELECT models FROM teams WHERE id = 'tm-m'")
        .fetch_one(&keys)
        .await
        .unwrap();
    assert_eq!(raw.as_deref(), Some("[]"));

    // 项目同理
    let mut create_project = project("p-m", "tm-m", Some("模型项目"), true);
    if let Op::ProjectUpsert { models, .. } = &mut create_project {
        *models = Some(vec!["g2".into()]);
    }
    let created = apply_keys(
        &registry,
        &keys,
        &change("c_models_4", vec![create_project]),
        display,
    )
    .await
    .unwrap();
    assert!(created.ok, "{:?}", created.errors);
    let raw: Option<String> = sqlx::query_scalar("SELECT models FROM projects WHERE id = 'p-m'")
        .fetch_one(&keys)
        .await
        .unwrap();
    assert_eq!(raw.as_deref(), Some(r#"["g2"]"#));
}

#[tokio::test]
async fn physical_delete_checks_references_and_keeps_audit_snapshot() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_org(&keys, "org-a", "t1", true).await;
    seed_user(&keys, "u-del", "t1").await;
    let created_org = apply_keys(
        &registry,
        &keys,
        &change(
            "c_del_org",
            vec![Op::OrgUpsert {
                id: "org-del".into(),
                tenant_id: "t1".into(),
                kind: "internal".into(),
                enabled: true,
                name: None,
                cost_center: None,
                contact_name: None,
                contact_email: None,
                models: None,
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(created_org.ok, "{:?}", created_org.errors);

    // 空组织可删；有团队引用被拒
    let create_team = apply_keys(
        &registry,
        &keys,
        &change(
            "c_del_team_new",
            vec![team("tm-del", Some("org-del"), None, true)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(create_team.ok, "{:?}", create_team.errors);
    let blocked = apply_keys(
        &registry,
        &keys,
        &change(
            "c_del_org_blocked",
            vec![Op::OrgDelete {
                id: "org-del".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!blocked.ok);
    assert!(
        blocked.errors.iter().any(|e| e.contains("团队")),
        "{:?}",
        blocked.errors
    );

    // 团队下有项目不能删；项目删掉后团队可删
    let create_project = apply_keys(
        &registry,
        &keys,
        &change(
            "c_del_project",
            vec![project("p-del", "tm-del", None, true)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(create_project.ok, "{:?}", create_project.errors);
    let blocked_team = apply_keys(
        &registry,
        &keys,
        &change(
            "c_del_team_blocked",
            vec![Op::TeamDelete {
                id: "tm-del".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!blocked_team.ok);
    assert!(
        blocked_team.errors.iter().any(|e| e.contains("项目")),
        "{:?}",
        blocked_team.errors
    );
    let deleted_project = apply_keys(
        &registry,
        &keys,
        &change(
            "c_del_project_ok",
            vec![Op::ProjectDelete { id: "p-del".into() }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(deleted_project.ok, "{:?}", deleted_project.errors);
    assert!(project_row(&keys, "p-del").await.is_none());
    let deleted_team = apply_keys(
        &registry,
        &keys,
        &change(
            "c_del_team_ok",
            vec![Op::TeamDelete {
                id: "tm-del".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(deleted_team.ok, "{:?}", deleted_team.errors);
    assert!(team_row(&keys, "tm-del").await.is_none());
    // #481 起启用中的组织不可删除，先停用再删；成员关系随组织一并清理。
    let disabled_org = apply_keys(
        &registry,
        &keys,
        &change(
            "c_del_org_disable",
            vec![Op::OrgDisable {
                id: "org-del".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(disabled_org.ok, "{:?}", disabled_org.errors);
    let deleted_org = apply_keys(
        &registry,
        &keys,
        &change(
            "c_del_org_ok",
            vec![Op::OrgDelete {
                id: "org-del".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(deleted_org.ok, "{:?}", deleted_org.errors);
    assert!(audit_column(&registry, "c_del_org_ok", "changes_json")
        .await
        .contains("org-del"));

    // 用户有成员关系不能删；清掉后可删
    let add_member = apply_keys(
        &registry,
        &keys,
        &change(
            "c_del_user_member",
            vec![Op::OrgMemberUpsert {
                user_id: "u-del".into(),
                organization_id: "org-a".into(),
                user_role: "org_member".into(),
                enabled: true,
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(add_member.ok, "{:?}", add_member.errors);
    let blocked_user = apply_keys(
        &registry,
        &keys,
        &change(
            "c_del_user_blocked",
            vec![Op::UserDelete { id: "u-del".into() }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!blocked_user.ok);
    let remove_member = apply_keys(
        &registry,
        &keys,
        &change(
            "c_del_user_member_rm",
            vec![Op::OrgMemberRemove {
                user_id: "u-del".into(),
                organization_id: "org-a".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(remove_member.ok, "{:?}", remove_member.errors);
    let deleted_user = apply_keys(
        &registry,
        &keys,
        &change("c_del_user_ok", vec![Op::UserDelete { id: "u-del".into() }]),
        display,
    )
    .await
    .unwrap();
    assert!(deleted_user.ok, "{:?}", deleted_user.errors);
    assert!(existing_user(&keys, "u-del").await.unwrap().is_none());
}

#[tokio::test]
async fn project_delete_rejection_lists_remaining_key_ids_first_20_with_total() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    seed_org(&keys, "org-a", "t1", true).await;
    let created_team = apply_keys(
        &registry,
        &keys,
        &change("c_pk_team", vec![team("tm-pk", Some("org-a"), None, true)]),
        display,
    )
    .await
    .unwrap();
    assert!(created_team.ok, "{:?}", created_team.errors);
    let created_project = apply_keys(
        &registry,
        &keys,
        &change(
            "c_pk_proj",
            vec![project("p-pk", "tm-pk", Some("待删项目"), true)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(created_project.ok, "{:?}", created_project.errors);
    for i in (1..=25).rev() {
        sqlx::query(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, project_id) VALUES (?1, 't1', ?2, 1, 'p-pk')",
        )
        .bind(format!("k-pk-{i:03}"))
        .bind(format!("hash-pk-{i:03}"))
        .execute(&keys)
        .await
        .unwrap();
    }

    let blocked = apply_keys(
        &registry,
        &keys,
        &change(
            "c_pk_del_blocked",
            vec![Op::ProjectDelete { id: "p-pk".into() }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!blocked.ok);
    assert_eq!(blocked.exit_code, EXIT_INVALID);
    let message = blocked.errors.join(" ");
    assert!(message.contains("项目下还有密钥引用"), "{message}");
    assert!(message.contains("p-pk"), "{message}");
    for i in 1..=20 {
        assert!(
            message.contains(&format!("k-pk-{i:03}")),
            "应列出前 20 把密钥中的 k-pk-{i:03}：{message}"
        );
    }
    assert!(message.contains("25"), "超过 20 把时注明总数：{message}");
    assert!(
        !message.contains("k-pk-021"),
        "超过 20 把只列前 20 把：{message}"
    );
    assert!(
        project_row(&keys, "p-pk").await.is_some(),
        "被拒删除不删项目"
    );

    // 清理引用后可删，且审计保留改前快照
    sqlx::query("DELETE FROM virtual_keys WHERE project_id = 'p-pk'")
        .execute(&keys)
        .await
        .unwrap();
    let deleted = apply_keys(
        &registry,
        &keys,
        &change("c_pk_del_ok", vec![Op::ProjectDelete { id: "p-pk".into() }]),
        display,
    )
    .await
    .unwrap();
    assert!(deleted.ok, "{:?}", deleted.errors);
    assert!(project_row(&keys, "p-pk").await.is_none());
    let audit = audit_column(&registry, "c_pk_del_ok", "changes_json").await;
    assert!(
        audit.contains("p-pk") && audit.contains("待删项目"),
        "删除审计保留改前快照：{audit}"
    );
}
