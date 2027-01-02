use super::org_write_tests::{change, registry_pool};
use super::*;

async fn keys_pool(with_ownership_columns: bool) -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    let mut ddls = vec![
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, login_name TEXT, display_name TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE dictionary_entries (kind TEXT NOT NULL, id TEXT NOT NULL, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, PRIMARY KEY (kind, id))",
    ];
    if with_ownership_columns {
        ddls.push("CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT, allowed_models TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0, metadata TEXT)");
    } else {
        ddls.push("CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT)");
    }
    for ddl in ddls {
        sqlx::query(ddl).execute(&pool).await.unwrap();
    }
    for sql in [
        "INSERT INTO organizations VALUES ('o1','t1','internal',1)",
        "INSERT INTO organizations VALUES ('o2','t2','internal',1)",
        "INSERT INTO organizations VALUES ('o-off','t1','internal',0)",
        "INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u1','t1','internal',1,'active')",
        "INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u-off','t1','internal',0,'disabled')",
        "INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u-free','t1','internal',1,'active')",
        "INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u-other','t2','internal',1,'active')",
        "INSERT INTO organization_memberships VALUES ('u1','o1','org_member',1)",
        "INSERT INTO organization_memberships VALUES ('u-disabled-org','o1','org_member',0)",
        "INSERT INTO teams VALUES ('tm1','t1','o1','团队1',NULL,NULL,1)",
        "INSERT INTO teams VALUES ('tm2','t1','o1','团队2',NULL,NULL,1)",
        "INSERT INTO teams VALUES ('tm-off','t1','o1','停用团队',NULL,NULL,0)",
        "INSERT INTO teams VALUES ('tm-free','t1',NULL,'独立团队',NULL,NULL,1)",
        "INSERT INTO teams VALUES ('tm-t2','t2','o2','跨租户团队',NULL,NULL,1)",
        "INSERT INTO team_memberships VALUES ('tm1','u1','admin',1)",
        "INSERT INTO team_memberships VALUES ('tm2','u1','admin',1)",
        "INSERT INTO projects VALUES ('p1','t1','tm1','项目1',NULL,NULL,1)",
        "INSERT INTO projects VALUES ('p-off','t1','tm1','停用项目',NULL,NULL,0)",
        "INSERT INTO projects VALUES ('p-other','t1','tm2','别的团队项目',NULL,NULL,1)",
        "INSERT INTO agents VALUES ('a1','t1',1,0)",
        "INSERT INTO agents VALUES ('a-off','t1',0,0)",
        "INSERT INTO agents VALUES ('a-kill','t1',1,1)",
    ] {
        sqlx::query(sql).execute(&pool).await.unwrap();
    }
    pool
}

fn key_op(
    user_id: Option<&str>,
    team_id: Option<&str>,
    organization_id: Option<&str>,
    agent_id: Option<&str>,
    project_id: Option<&str>,
    service_account: bool,
) -> Op {
    Op::KeyCreate {
        id: None,
        user_id: user_id.map(Into::into),
        team_id: team_id.map(Into::into),
        organization_id: organization_id.map(Into::into),
        agent_id: agent_id.map(Into::into),
        service_account,
        project_id: project_id.map(Into::into),
        application_id: None,
        tool_id: None,
        expires_at: None,
        note: None,
        allowed_models: None,
        key_alias: None,
    }
}

struct OwnedKeyRow {
    tenant_id: String,
    user_id: Option<String>,
    organization_id: Option<String>,
    team_id: Option<String>,
    project_id: Option<String>,
    agent_id: Option<String>,
    service_account: bool,
    default_project_id: Option<String>,
}

async fn owned_key(pool: &SqlitePool, id: &str) -> Option<OwnedKeyRow> {
    let row = sqlx::query(
        "SELECT tenant_id, user_id, organization_id, team_id, project_id, agent_id, is_service_account, default_project_id FROM virtual_keys WHERE id = ?1",
    )
    .bind(id)
    .fetch_optional(pool)
    .await
    .unwrap()?;
    Some(OwnedKeyRow {
        tenant_id: row.get("tenant_id"),
        user_id: row.get("user_id"),
        organization_id: row.get("organization_id"),
        team_id: row.get("team_id"),
        project_id: row.get("project_id"),
        agent_id: row.get("agent_id"),
        service_account: row.get::<i64, _>("is_service_account") != 0,
        default_project_id: row.get("default_project_id"),
    })
}

#[tokio::test]
async fn new_model_keys_issue_for_personal_team_member_service_account_and_agent() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert!(display.key.ownership_ready());

    for (change_id, key_id, op) in [
        (
            "c_own_ok_1",
            "k-personal",
            key_op(Some("u1"), None, Some("o1"), None, None, false),
        ),
        (
            "c_own_ok_2",
            "k-team-project",
            key_op(Some("u1"), Some("tm1"), Some("o1"), None, Some("p1"), false),
        ),
        (
            "c_own_ok_3",
            "k-service",
            key_op(None, Some("tm1"), None, None, None, true),
        ),
        (
            "c_own_ok_4",
            "k-agent",
            key_op(None, None, Some("o1"), Some("a1"), None, false),
        ),
    ] {
        let mut op = op;
        if let Op::KeyCreate { id, .. } = &mut op {
            *id = Some(key_id.into());
        }
        let report = apply_keys(&registry, &keys, &change(change_id, vec![op]), display)
            .await
            .unwrap();
        assert!(report.ok, "{change_id}: {:?}", report.errors);
        assert!(
            report.changes[0].secret.is_some(),
            "{change_id} 签发应返回一次明文"
        );
    }

    let personal = owned_key(&keys, "k-personal").await.expect("personal row");
    assert_eq!(personal.tenant_id, "t1");
    assert_eq!(personal.user_id.as_deref(), Some("u1"));
    assert_eq!(personal.organization_id.as_deref(), Some("o1"));
    assert_eq!(personal.team_id, None);
    assert!(!personal.service_account);

    let team_project = owned_key(&keys, "k-team-project").await.unwrap();
    assert_eq!(team_project.user_id.as_deref(), Some("u1"));
    assert_eq!(team_project.team_id.as_deref(), Some("tm1"));
    assert_eq!(team_project.project_id.as_deref(), Some("p1"));
    assert_eq!(
        team_project.default_project_id.as_deref(),
        Some("p1"),
        "所有权项目镜像到 default_project_id（用量归属沿用旧列）"
    );

    let service = owned_key(&keys, "k-service").await.unwrap();
    assert_eq!(service.user_id, None);
    assert_eq!(service.team_id.as_deref(), Some("tm1"));
    assert!(service.service_account);

    let agent = owned_key(&keys, "k-agent").await.unwrap();
    assert_eq!(agent.agent_id.as_deref(), Some("a1"));
    assert_eq!(agent.user_id, None);

    // 同一份文档重放：不重复签发也不给明文
    let op = key_op(Some("u1"), None, Some("o1"), None, None, false);
    let doc = change("c_own_replay", vec![op]);
    let first = apply_keys(&registry, &keys, &doc, display).await.unwrap();
    assert!(first.ok, "{:?}", first.errors);
    let replay = apply_keys(&registry, &keys, &doc, display).await.unwrap();
    assert!(replay.ok && replay.replayed, "{:?}", replay.errors);
    assert!(replay.changes.iter().all(|change| change.secret.is_none()));
}

#[tokio::test]
async fn new_model_key_issue_rejects_broken_ownership() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    sqlx::query("INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u-off-org','t1','internal',1,'active')")
        .execute(&keys)
        .await
        .unwrap();
    sqlx::query("INSERT INTO organization_memberships VALUES ('u-off-org','o1','org_member',0)")
        .execute(&keys)
        .await
        .unwrap();
    sqlx::query("INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u-no-team','t1','internal',1,'active')")
        .execute(&keys)
        .await
        .unwrap();
    sqlx::query("INSERT INTO organization_memberships VALUES ('u-no-team','o1','org_member',1)")
        .execute(&keys)
        .await
        .unwrap();
    sqlx::query("UPDATE team_memberships SET enabled = 0 WHERE team_id = 'tm2' AND user_id = 'u1'")
        .execute(&keys)
        .await
        .unwrap();

    let cases: Vec<(&str, Op, &str)> = vec![
        (
            "owner_missing",
            key_op(None, None, Some("o1"), None, None, false),
            "至少要有 user_id / team_id / agent_id",
        ),
        (
            "service_with_user",
            key_op(Some("u1"), Some("tm1"), Some("o1"), None, None, true),
            "服务账号密钥必须指定 team_id，且 user_id 必须为空",
        ),
        (
            "service_without_team",
            key_op(None, None, Some("o1"), None, None, true),
            "服务账号密钥必须指定 team_id",
        ),
        (
            "user_missing",
            key_op(Some("nope"), None, Some("o1"), None, None, false),
            "用户不存在",
        ),
        (
            "user_disabled",
            key_op(Some("u-off"), None, Some("o1"), None, None, false),
            "用户已停用",
        ),
        (
            "team_missing",
            key_op(Some("u1"), Some("nope"), Some("o1"), None, None, false),
            "团队不存在",
        ),
        (
            "team_disabled",
            key_op(Some("u1"), Some("tm-off"), Some("o1"), None, None, false),
            "团队已停用",
        ),
        (
            "project_missing",
            key_op(
                Some("u1"),
                Some("tm1"),
                Some("o1"),
                None,
                Some("nope"),
                false,
            ),
            "项目不存在",
        ),
        (
            "project_disabled",
            key_op(
                Some("u1"),
                Some("tm1"),
                Some("o1"),
                None,
                Some("p-off"),
                false,
            ),
            "项目已停用",
        ),
        (
            "project_mismatch",
            key_op(
                Some("u1"),
                Some("tm1"),
                Some("o1"),
                None,
                Some("p-other"),
                false,
            ),
            "不一致",
        ),
        (
            "project_without_team",
            key_op(Some("u1"), None, Some("o1"), None, Some("p1"), false),
            "必须有 team_id",
        ),
        (
            "agent_missing",
            key_op(None, None, Some("o1"), Some("nope"), None, false),
            "Agent 不存在",
        ),
        (
            "agent_disabled",
            key_op(None, None, Some("o1"), Some("a-off"), None, false),
            "Agent 已停用或被隔离",
        ),
        (
            "agent_kill",
            key_op(None, None, Some("o1"), Some("a-kill"), None, false),
            "Agent 已停用或被隔离",
        ),
        (
            "org_missing",
            key_op(Some("u1"), None, Some("nope"), None, None, false),
            "组织不存在",
        ),
        (
            "org_disabled",
            key_op(Some("u1"), None, Some("o-off"), None, None, false),
            "组织已停用",
        ),
        (
            "org_conflict",
            key_op(Some("u1"), Some("tm1"), Some("o2"), None, None, false),
            "冲突",
        ),
        (
            "org_absent_independent_team",
            key_op(None, Some("tm-free"), None, None, None, false),
            "缺少有效组织",
        ),
        (
            "user_not_org_member",
            key_op(Some("u-free"), None, Some("o1"), None, None, false),
            "还不是组织",
        ),
        (
            "org_membership_disabled",
            key_op(Some("u-off-org"), None, Some("o1"), None, None, false),
            "成员关系已停用",
        ),
        (
            "user_not_team_member",
            key_op(
                Some("u-no-team"),
                Some("tm1"),
                Some("o1"),
                None,
                None,
                false,
            ),
            "还不是团队",
        ),
        (
            "team_membership_disabled",
            key_op(Some("u1"), Some("tm2"), Some("o1"), None, None, false),
            "成员关系已停用",
        ),
        (
            "tenant_mismatch",
            key_op(Some("u-other"), None, Some("o1"), None, None, false),
            "租户不一致",
        ),
    ];
    for (index, (name, op, expected)) in cases.into_iter().enumerate() {
        let change_id = format!("c_own_bad_{index}");
        let report = apply_keys(&registry, &keys, &change(&change_id, vec![op]), display)
            .await
            .unwrap();
        assert!(!report.ok, "{name} 应被拒绝");
        let message = report.errors.join("；");
        assert!(message.contains(expected), "{name}: {message}");
        let count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM virtual_keys")
            .fetch_one(&keys)
            .await
            .unwrap();
        assert_eq!(count, 0, "{name} 不应落库");
    }
}

#[tokio::test]
async fn new_model_key_issue_rejects_service_account_with_agent() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    let report = apply_keys(
        &registry,
        &keys,
        &change(
            "c_own_bad_sa_agent",
            vec![key_op(
                None,
                Some("tm1"),
                Some("o1"),
                Some("a1"),
                None,
                true,
            )],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!report.ok, "服务账号 + Agent 应被拒绝");
    let message = report.errors.join("；");
    assert!(message.contains("agent_id"), "{message}");
    assert!(
        !message.contains("服务账号密钥必须指定 team_id，且 user_id 必须为空"),
        "不应复用带用户/无团队的旧文案：{message}"
    );
    let count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM virtual_keys")
        .fetch_one(&keys)
        .await
        .unwrap();
    assert_eq!(count, 0, "拒绝后不应落库");
}

#[tokio::test]
async fn new_ownership_fields_require_columns_on_old_keys_store() {
    let registry = registry_pool().await;
    let keys = keys_pool(false).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert!(!display.key.ownership_ready());
    let report = apply_keys(
        &registry,
        &keys,
        &change(
            "c_own_old_db",
            vec![key_op(Some("u1"), None, Some("o1"), None, None, false)],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!report.ok);
    let message = report.errors.join("；");
    assert!(message.contains("缺少新归属列"), "{message}");
    assert!(message.contains("admin migrate --keys"), "{message}");
}

#[tokio::test]
async fn key_create_allowed_models_must_stay_within_project_models() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    sqlx::query("ALTER TABLE projects ADD COLUMN models TEXT")
        .execute(&keys)
        .await
        .unwrap();
    sqlx::query("UPDATE projects SET models = '[\"g1\",\"g2\"]' WHERE id = 'p1'")
        .execute(&keys)
        .await
        .unwrap();
    let display = DisplayColumns::detect_keys(&keys).await;

    let make_op = |key_id: &str, allowed: Option<Vec<&str>>| {
        let mut op = key_op(Some("u1"), Some("tm1"), Some("o1"), None, Some("p1"), false);
        if let Op::KeyCreate {
            id, allowed_models, ..
        } = &mut op
        {
            *id = Some(key_id.to_string());
            *allowed_models = allowed.map(|items| items.into_iter().map(String::from).collect());
        }
        op
    };

    let ok = apply_keys(
        &registry,
        &keys,
        &change(
            "c_pm_ok_subset",
            vec![make_op("k-pm-ok", Some(vec!["g1", "g2"]))],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(ok.ok, "{:?}", ok.errors);

    for (change_id, key_id, allowed) in [
        ("c_pm_bad_one", "k-pm-bad1", vec!["g3"]),
        ("c_pm_bad_partial", "k-pm-bad2", vec!["g1", "g3"]),
    ] {
        let report = apply_keys(
            &registry,
            &keys,
            &change(change_id, vec![make_op(key_id, Some(allowed))]),
            display,
        )
        .await
        .unwrap();
        assert!(!report.ok, "{change_id}");
        let text = report.errors.join("；");
        assert!(text.contains("密钥可用模型超出项目模型上限"), "{text}");
        assert!(text.contains("g3"), "缺失项按原文点名：{text}");
        assert!(
            owned_key(&keys, key_id).await.is_none(),
            "{change_id} 零落库"
        );
        assert!(report.changes.iter().all(|change| change.secret.is_none()));
    }

    // 密钥名单为空或含 * 视为不限，放行
    for (change_id, key_id, allowed) in [
        ("c_pm_empty", "k-pm-empty", Some(vec![])),
        ("c_pm_star", "k-pm-star", Some(vec!["*"])),
        ("c_pm_star_mixed", "k-pm-star2", Some(vec!["g3", "*"])),
        ("c_pm_unset", "k-pm-unset", None),
    ] {
        let report = apply_keys(
            &registry,
            &keys,
            &change(change_id, vec![make_op(key_id, allowed)]),
            display,
        )
        .await
        .unwrap();
        assert!(report.ok, "{change_id}: {:?}", report.errors);
    }

    // 项目未配置模型 / 含 * 时不限制密钥名单
    for (change_id, project_models, key_id) in [
        ("c_pm_project_empty", "'[]'", "k-pm-pempty"),
        ("c_pm_project_star", "'[\"*\"]'", "k-pm-pstar"),
        ("c_pm_project_null", "NULL", "k-pm-pnull"),
    ] {
        sqlx::query(sqlx::AssertSqlSafe(format!(
            "UPDATE projects SET models = {project_models} WHERE id = 'p1'"
        )))
        .execute(&keys)
        .await
        .unwrap();
        let report = apply_keys(
            &registry,
            &keys,
            &change(change_id, vec![make_op(key_id, Some(vec!["g3"]))]),
            display,
        )
        .await
        .unwrap();
        assert!(report.ok, "{change_id}: {:?}", report.errors);
    }

    // key.set_allowed_models 不新增项目模型上限校验（保持 #99 口径）
    sqlx::query("UPDATE projects SET models = '[\"g1\"]' WHERE id = 'p1'")
        .execute(&keys)
        .await
        .unwrap();
    let set_report = apply_keys(
        &registry,
        &keys,
        &change(
            "c_pm_set_allowed",
            vec![Op::KeySetAllowedModels {
                id: "k-pm-ok".into(),
                allowed_models: vec!["g2".into()],
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(set_report.ok, "{:?}", set_report.errors);
}
