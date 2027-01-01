use super::*;

pub(super) const SUBJECTS_DDL: &str = "CREATE TABLE subjects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, org_id TEXT NOT NULL, enabled INTEGER NOT NULL)";
pub(super) const KEYS_DDL: &str = "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL)";

/// 登记库在这组测试里只用来放审计表。
pub(super) async fn registry_pool() -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    for ddl in [
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL)",
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER)",
        ] {
            sqlx::query(ddl).execute(&pool).await.unwrap();
        }
    pool
}

/// 身份库按参数决定有没有展示名列。
async fn keys_pool(with_name: bool) -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    let orgs = if with_name {
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, name TEXT)"
    } else {
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)"
    };
    for ddl in [orgs, SUBJECTS_DDL, KEYS_DDL] {
        sqlx::query(ddl).execute(&pool).await.unwrap();
    }
    pool
}

fn org(id: &str, kind: &str, name: Option<&str>) -> Op {
    Op::OrgUpsert {
        id: id.into(),
        tenant_id: "t1".into(),
        kind: kind.into(),
        enabled: true,
        name: name.map(Into::into),
        cost_center: None,
        contact_name: None,
        contact_email: None,
        models: None,
    }
}

pub(super) fn change(change_id: &str, ops: Vec<Op>) -> ChangeDoc {
    ChangeDoc {
        change_id: change_id.into(),
        actor: "admin".into(),
        reason: "test".into(),
        source_ip: "127.0.0.1".into(),
        ops,
        kind: None,
        affected_orgs: None,
        detail: None,
        outcome: None,
    }
}

/// 组织行的（启用， 展示名）。没有展示名列的库里展示名恒为 None。
async fn org_row(pool: &SqlitePool, id: &str) -> Option<(bool, Option<String>)> {
    let row = sqlx::query("SELECT enabled, name FROM organizations WHERE id = ?1")
        .bind(id)
        .fetch_optional(pool)
        .await
        .unwrap()?;
    Some((
        row.get::<i64, _>("enabled") != 0,
        row.try_get::<Option<String>, _>("name").ok().flatten(),
    ))
}

async fn org_row_core(pool: &SqlitePool, id: &str) -> Option<(bool, String)> {
    let row = sqlx::query("SELECT enabled, kind FROM organizations WHERE id = ?1")
        .bind(id)
        .fetch_optional(pool)
        .await
        .unwrap()?;
    Some((
        row.get::<i64, _>("enabled") != 0,
        row.get::<String, _>("kind"),
    ))
}

pub(super) async fn audit_column(pool: &SqlitePool, change_id: &str, column: &str) -> String {
    let sql = format!("SELECT {column} FROM admin_changes WHERE change_id = ?1");
    let row = sqlx::query(sqlx::AssertSqlSafe(sql))
        .bind(change_id)
        .fetch_one(pool)
        .await
        .unwrap();
    row.get::<String, _>(column)
}

pub(super) async fn audit_rows(pool: &SqlitePool) -> i64 {
    sqlx::query("SELECT COUNT(*) AS n FROM admin_changes")
        .fetch_one(pool)
        .await
        .map(|row| row.get::<i64, _>("n"))
        .unwrap_or(0)
}

#[tokio::test]
async fn org_upsert_lands_renames_and_is_audited_as_permission() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert!(display.org_name);

    let created = apply_keys(
        &registry,
        &keys,
        &change("c_org_1", vec![org("org-fin", "internal", Some("财务部"))]),
        display,
    )
    .await
    .unwrap();
    assert!(created.ok, "{:?}", created.errors);
    assert!(!created.reload_required, "身份库的改动不用重载");
    assert_eq!(
        org_row(&keys, "org-fin").await,
        Some((true, Some("财务部".into())))
    );
    assert_eq!(
        audit_column(&registry, "c_org_1", "category").await,
        "permission"
    );
    let diff = audit_column(&registry, "c_org_1", "changes_json").await;
    assert!(diff.contains("财务部"), "{diff}");

    // 改名：只动展示名，类型与租户不变
    let renamed = apply_keys(
        &registry,
        &keys,
        &change(
            "c_org_2",
            vec![org("org-fin", "internal", Some("财务一部"))],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(renamed.ok, "{:?}", renamed.errors);
    assert_eq!(
        org_row(&keys, "org-fin").await,
        Some((true, Some("财务一部".into())))
    );
    let diff: serde_json::Value =
        serde_json::from_str(&audit_column(&registry, "c_org_2", "changes_json").await).unwrap();
    assert_eq!(
        diff[0]["diff"]["name"],
        serde_json::json!(["财务部", "财务一部"])
    );
}

#[tokio::test]
async fn org_kind_and_tenant_are_immutable() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    apply_keys(
        &registry,
        &keys,
        &change("c_org_3", vec![org("org-x", "internal", None)]),
        display,
    )
    .await
    .unwrap();

    let mut rekind = org("org-x", "external", None);
    if let Op::OrgUpsert { tenant_id, .. } = &mut rekind {
        *tenant_id = "t2".into();
    }
    let report = apply_keys(&registry, &keys, &change("c_org_4", vec![rekind]), display)
        .await
        .unwrap();
    assert!(!report.ok);
    let text = report.errors.join("；");
    assert!(text.contains("组织类型建好后不可修改"), "{text}");
    assert!(text.contains("组织所属租户建好后不可修改"), "{text}");
    assert_eq!(
        org_row_core(&keys, "org-x").await,
        Some((true, "internal".into())),
        "被拒绝的变更不得改动数据"
    );
}

#[tokio::test]
async fn disabling_an_org_needs_no_reload_and_can_repeat() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    apply_keys(
        &registry,
        &keys,
        &change("c_org_5", vec![org("org-x", "external", None)]),
        display,
    )
    .await
    .unwrap();

    let disabled = apply_keys(
        &registry,
        &keys,
        &change("c_org_6", vec![Op::OrgDisable { id: "org-x".into() }]),
        display,
    )
    .await
    .unwrap();
    assert!(disabled.ok, "{:?}", disabled.errors);
    assert!(!disabled.reload_required);
    assert_eq!(
        org_row_core(&keys, "org-x").await,
        Some((false, "external".into()))
    );
    assert_eq!(
        audit_column(&registry, "c_org_6", "category").await,
        "permission"
    );

    // 停用一个已经停用的：允许，照常记审计
    let again = apply_keys(
        &registry,
        &keys,
        &change("c_org_7", vec![Op::OrgDisable { id: "org-x".into() }]),
        display,
    )
    .await
    .unwrap();
    assert!(again.ok, "{:?}", again.errors);
    assert_eq!(audit_rows(&registry).await, 3);

    // 恢复启用：同样不用重载
    let restored = org("org-x", "external", None);
    apply_keys(
        &registry,
        &keys,
        &change("c_org_8", vec![restored]),
        display,
    )
    .await
    .unwrap();
    assert_eq!(
        org_row_core(&keys, "org-x").await,
        Some((true, "external".into()))
    );

    // 停用不存在的组织：拒绝
    let missing = apply_keys(
        &registry,
        &keys,
        &change("c_org_9", vec![Op::OrgDisable { id: "nope".into() }]),
        display,
    )
    .await
    .unwrap();
    assert!(!missing.ok);
    assert!(missing.errors.iter().any(|e| e.contains("组织不存在")));
}

#[tokio::test]
async fn keys_store_without_the_name_column_allows_the_rest() {
    let registry = registry_pool().await;
    let keys = keys_pool(false).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert!(!display.org_name);

    let fine = apply_keys(
        &registry,
        &keys,
        &change("c_org_10", vec![org("org-plain", "internal", None)]),
        display,
    )
    .await
    .unwrap();
    assert!(fine.ok, "{:?}", fine.errors);
    assert_eq!(
        org_row_core(&keys, "org-plain").await,
        Some((true, "internal".into()))
    );

    let blocked = apply_keys(
        &registry,
        &keys,
        &change("c_org_11", vec![org("org-plain", "internal", Some("改名"))]),
        display,
    )
    .await
    .unwrap();
    assert!(!blocked.ok);
    let text = blocked.errors.join("；");
    assert!(
        text.contains("身份库的展示用列不全") && text.contains("organizations.name"),
        "{text}"
    );
    assert!(text.contains("组织展示名"), "{text}");
}

#[tokio::test]
async fn replay_and_conflict_do_not_touch_the_data() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    let first = change("c_org_12", vec![org("org-r", "internal", Some("原名"))]);
    apply_keys(&registry, &keys, &first, display).await.unwrap();

    // 同一份重放：不新增审计行，数据不变
    let replay = apply_keys(&registry, &keys, &first, display).await.unwrap();
    assert!(replay.replayed);
    assert_eq!(replay.exit_code, EXIT_OK);
    assert_eq!(audit_rows(&registry).await, 1);

    // 同变更号、不同内容：冲突，数据不变
    let conflict = apply_keys(
        &registry,
        &keys,
        &change(
            "c_org_12",
            vec![org("org-r", "internal", Some("另一个名字"))],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!conflict.ok);
    assert_eq!(conflict.exit_code, EXIT_CONFLICT);
    assert_eq!(
        org_row(&keys, "org-r").await,
        Some((true, Some("原名".into())))
    );
    assert_eq!(audit_rows(&registry).await, 1);
}

#[tokio::test]
async fn rejected_org_changes_are_audited_without_touching_data() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;

    let rejected = apply_keys(
        &registry,
        &keys,
        &change("c_org_13", vec![org("Org Bad", "partner", None)]),
        display,
    )
    .await
    .unwrap();
    assert!(!rejected.ok);
    assert_eq!(
        audit_column(&registry, "c_org_13", "result").await,
        "rejected"
    );
    assert!(org_row_core(&keys, "Org Bad").await.is_none());

    // 改好后用同一个变更号重提：覆盖那条被拒绝的记录，数据落地
    let fixed = apply_keys(
        &registry,
        &keys,
        &change("c_org_13", vec![org("org-bad", "external", None)]),
        display,
    )
    .await
    .unwrap();
    assert!(fixed.ok, "{:?}", fixed.errors);
    assert_eq!(
        audit_column(&registry, "c_org_13", "result").await,
        "applied"
    );
    assert_eq!(audit_rows(&registry).await, 1, "同变更号不新增审计行");
    assert!(org_row_core(&keys, "org-bad").await.is_some());
}

#[test]
fn a_document_may_touch_only_one_store() {
    let only_registry = change(
        "c",
        vec![Op::ProviderDisable {
            id: "deepseek".into(),
        }],
    );
    assert_eq!(store_usage(&only_registry), (true, false));
    let only_keys = change("c", vec![Op::OrgDisable { id: "org-x".into() }]);
    assert_eq!(store_usage(&only_keys), (false, true));
    assert_eq!(store_usage(&change("c", Vec::new())), (false, false));
    assert_eq!(
        store_usage(&change(
            "c",
            vec![
                Op::OrgDisable { id: "org-x".into() },
                Op::EndpointDisable { id: "ds-1".into() },
            ],
        )),
        (true, true),
        "同时动两个库的变更要能被认出来"
    );
}

#[test]
fn org_values_are_shape_checked() {
    let errors = |op: &Op| validate_org(op).join("；");
    assert!(errors(&org("org-1", "internal", Some("名字"))).is_empty());
    assert!(errors(&org("org-1", "external", None)).is_empty());
    assert!(errors(&org("Org 1", "internal", None)).contains("组织 id 非法"));
    assert!(errors(&org("org-1", "partner", None)).contains("组织类型非法"));
    assert!(errors(&org("org-1", "internal", Some("  "))).contains("不能是空白"));
    let long = "长".repeat(MAX_NAME_CHARS + 1);
    assert!(errors(&org("org-1", "internal", Some(&long))).contains("组织展示名最长"));
    assert!(errors(&org("org-1", "internal", Some("名字\n换行"))).contains("控制字符"));
    let mut bad_tenant = org("org-1", "internal", None);
    if let Op::OrgUpsert { tenant_id, .. } = &mut bad_tenant {
        *tenant_id = "has space".into();
    }
    assert!(errors(&bad_tenant).contains("tenant_id 非法"));
}

/// 身份库里故意让写入失败：占位的那一行要如实变成「失败」，绝不能留下「已应用」。
/// 这条守的是写入顺序——先数据、后记成功。
#[tokio::test]
async fn a_failed_keys_write_never_leaves_an_applied_audit_row() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    sqlx::query(
            "CREATE TRIGGER block_org BEFORE INSERT ON organizations BEGIN SELECT RAISE(ABORT, 'blocked'); END",
        )
        .execute(&keys)
        .await
        .unwrap();

    let doc = change("c_org_14", vec![org("org-t", "internal", None)]);
    assert!(
        apply_keys(&registry, &keys, &doc, display).await.is_err(),
        "数据没写进去，整体要报失败"
    );
    assert_eq!(
        audit_column(&registry, "c_org_14", "result").await,
        "failed"
    );
    assert!(org_row_core(&keys, "org-t").await.is_none());

    // 障碍移除后用同一个变更号重提：补上数据，审计改成已应用，不新增行
    sqlx::query("DROP TRIGGER block_org")
        .execute(&keys)
        .await
        .unwrap();
    let retried = apply_keys(&registry, &keys, &doc, display).await.unwrap();
    assert!(retried.ok, "{:?}", retried.errors);
    assert_eq!(
        audit_column(&registry, "c_org_14", "result").await,
        "applied"
    );
    assert_eq!(audit_rows(&registry).await, 1);
    assert!(org_row_core(&keys, "org-t").await.is_some());
}

/// 上次占位后没写完（进程挂了）：同一份内容重放会接着写；换成别的内容则冲突、不写数据。
#[tokio::test]
async fn an_interrupted_change_resumes_only_with_the_same_content() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    let doc = change("c_org_15", vec![org("org-i", "internal", Some("中断前"))]);
    // 手工造出「占位后挂了」的现场（审计表平时由第一次写入建出来，这里先建）
    ensure_audit(&registry).await.unwrap();
    let mut conn = registry.acquire().await.unwrap();
    Audit::new(
        &doc,
        &payload_hash(&doc),
        "permission",
        "[]",
        RESULT_PENDING,
    )
    .insert(&mut conn, true)
    .await
    .unwrap();
    drop(conn);

    let other = apply_keys(
        &registry,
        &keys,
        &change("c_org_15", vec![org("org-i", "external", None)]),
        display,
    )
    .await
    .unwrap();
    assert_eq!(other.exit_code, EXIT_CONFLICT, "{other:?}");
    assert!(
        org_row_core(&keys, "org-i").await.is_none(),
        "冲突的一方可不能写数据"
    );

    let resumed = apply_keys(&registry, &keys, &doc, display).await.unwrap();
    assert!(resumed.ok, "{:?}", resumed.errors);
    assert_eq!(
        org_row(&keys, "org-i").await,
        Some((true, Some("中断前".into())))
    );
    assert_eq!(
        audit_column(&registry, "c_org_15", "result").await,
        "applied"
    );
}

/// 事务里的最后一道关：绕过预览的校验直接走事务写入，撞上类型不同的同名组织必须被拒。
#[tokio::test]
async fn a_racing_org_upsert_with_another_kind_is_rejected_in_the_transaction() {
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    sqlx::query("INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('org-race', 't1', 'internal', 1)")
            .execute(&keys)
            .await
            .unwrap();
    let doc = change("c_org_16", vec![org("org-race", "external", None)]);
    match write_keys(&keys, &doc, display, &[]).await {
        KeysWrite::Rejected(message) => {
            assert!(message.contains("组织类型或所属租户"), "{message}")
        }
        other => panic!("应当被拒，实际是 {other:?}"),
    }
    assert_eq!(
        org_row_core(&keys, "org-race").await,
        Some((true, "internal".into()))
    );
}

#[test]
fn org_changes_are_never_filed_as_config() {
    let mut doc = change("c", vec![Op::OrgDisable { id: "org-x".into() }]);
    assert_eq!(category_of(&doc).unwrap(), "permission");
    doc.kind = Some("config".into());
    assert!(category_of(&doc).is_err());
    doc.kind = Some("key".into());
    assert!(category_of(&doc).is_err());
    doc.kind = Some("permission".into());
    assert_eq!(category_of(&doc).unwrap(), "permission");
}

async fn file_pool(path: &std::path::Path) -> SqlitePool {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(path)
                .create_if_missing(true),
        )
        .await
        .expect("open file db")
}

/// 顺序的硬证明：身份库被别人占着写锁时，审计行停在「未完成」；放行之后才变成「已应用」。
/// 只看失败之后的结果不够——失败分支自己会把那一行改成失败，恰好盖住「先记成功」的顺序错误。
#[tokio::test]
async fn the_audit_row_stays_pending_until_the_data_is_in() {
    let dir =
        std::env::temp_dir().join(format!("aigateway-order-{}", uuid::Uuid::new_v4().simple()));
    std::fs::create_dir_all(&dir).unwrap();
    let registry = file_pool(&dir.join("registry.db")).await;
    // 旁观者另开一个连接：写入任务全程占着登记库连接池里唯一的那一个
    let watcher = file_pool(&dir.join("registry.db")).await;
    let keys = file_pool(&dir.join("keys.db")).await;
    for ddl in [
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, name TEXT)",
                KEYS_DDL,
        ] {
            sqlx::query(ddl).execute(&keys).await.unwrap();
        }
    let display = DisplayColumns::detect_keys(&keys).await;

    // 另一个连接占住身份库的写锁；查数据有没有落地也用旁观的连接，别去等写入任务占着的那个
    let blocker = file_pool(&dir.join("keys.db")).await;
    let keys_watcher = file_pool(&dir.join("keys.db")).await;
    let mut guard = blocker.acquire().await.unwrap();
    let mut held = sqlx::Connection::begin(&mut *guard).await.unwrap();
    sqlx::query("INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES ('org-lock', 't1', 'internal', 1, '占位')")
            .execute(&mut *held)
            .await
            .unwrap();

    let doc = change("c_org_17", vec![org("org-u", "internal", None)]);
    let task = tokio::spawn({
        let registry = registry.clone();
        let keys = keys.clone();
        async move { apply_keys(&registry, &keys, &doc, display).await }
    });

    // 等占位那一行出现——此时写锁还占着，数据一定还没进去
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
    let seen = loop {
        let row = sqlx::query("SELECT result FROM admin_changes WHERE change_id = 'c_org_17'")
            .fetch_optional(&watcher)
            .await;
        if let Ok(Some(row)) = row {
            break row.get::<String, _>("result");
        }
        assert!(std::time::Instant::now() < deadline, "5 秒内没看到占位行");
        tokio::time::sleep(std::time::Duration::from_millis(20)).await;
    };
    assert_eq!(seen, RESULT_PENDING, "数据没写进去之前，审计行只能是未完成");
    assert!(
        org_row_core(&keys_watcher, "org-u").await.is_none(),
        "写锁还占着，数据不可能已经落地"
    );

    held.rollback().await.unwrap();
    let report = task.await.unwrap().unwrap();
    assert!(report.ok, "{:?}", report.errors);
    assert_eq!(
        audit_column(&registry, "c_org_17", "result").await,
        "applied"
    );
    assert!(org_row_core(&keys, "org-u").await.is_some());
    let _ = std::fs::remove_dir_all(&dir);
}

async fn full_keys_pool() -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    for ddl in [
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, name TEXT, cost_center TEXT)",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'internal', login_name TEXT, display_name TEXT, enabled INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'active')",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL DEFAULT 'org_member', enabled INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user', enabled INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (team_id, user_id))",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL DEFAULT 1, kill_switch INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT)",
        "CREATE TABLE dictionary_entries (kind TEXT NOT NULL CHECK(kind IN ('application','tool')), id TEXT NOT NULL, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, PRIMARY KEY (kind, id))",
    ] {
        sqlx::query(ddl).execute(&pool).await.unwrap();
    }
    pool
}

fn dict_upsert(kind: &str, id: &str, tenant: &str, enabled: bool, name: Option<&str>) -> Op {
    Op::DictionaryUpsert {
        kind: kind.into(),
        id: id.into(),
        tenant_id: tenant.into(),
        enabled,
        name: name.map(Into::into),
    }
}

async fn dictionary_row(
    pool: &SqlitePool,
    kind: &str,
    id: &str,
) -> Option<(String, Option<String>, bool)> {
    let row = sqlx::query(
        "SELECT tenant_id, name, enabled FROM dictionary_entries WHERE kind = ?1 AND id = ?2",
    )
    .bind(kind)
    .bind(id)
    .fetch_optional(pool)
    .await
    .unwrap()?;
    Some((
        row.get::<String, _>("tenant_id"),
        row.try_get::<Option<String>, _>("name").ok().flatten(),
        row.get::<i64, _>("enabled") != 0,
    ))
}

async fn cost_center_row(pool: &SqlitePool, id: &str) -> Option<Option<String>> {
    let row = sqlx::query("SELECT cost_center FROM organizations WHERE id = ?1")
        .bind(id)
        .fetch_optional(pool)
        .await
        .unwrap()?;
    Some(
        row.try_get::<Option<String>, _>("cost_center")
            .ok()
            .flatten(),
    )
}

fn key_create_with_refs(id: &str, application: Option<&str>, tool: Option<&str>) -> Op {
    Op::KeyCreate {
        user_id: Some("sub-x".into()),
        team_id: None,
        organization_id: Some("org-x".into()),
        agent_id: None,
        service_account: false,
        id: Some(id.into()),
        project_id: None,
        application_id: application.map(Into::into),
        tool_id: tool.map(Into::into),
        expires_at: None,
        note: None,
        allowed_models: None,
        key_alias: None,
    }
}

async fn seed_org_and_subject(pool: &SqlitePool) {
    for stmt in [
        "INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES ('org-x', 't1', 'internal', 1, '财务部')",
        "INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('sub-x', 't1', 'internal', 1, 'active')",
        "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('sub-x', 'org-x', 'org_member', 1)",
    ] {
        sqlx::query(stmt).execute(pool).await.unwrap();
    }
}

#[tokio::test]
async fn dictionary_entries_are_versioned_disabled_and_audited_as_permission() {
    let registry = registry_pool().await;
    let keys = full_keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert!(display.dictionary && display.org_cost_center);

    let created = apply_keys(
        &registry,
        &keys,
        &change(
            "c_dict_1",
            vec![dict_upsert(
                "application",
                "payment-gateway",
                "t1",
                true,
                Some("支付网关"),
            )],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(created.ok, "{:?}", created.errors);
    assert!(!created.reload_required);
    assert_eq!(
        dictionary_row(&keys, "application", "payment-gateway").await,
        Some(("t1".into(), Some("支付网关".into()), true))
    );
    assert_eq!(
        audit_column(&registry, "c_dict_1", "category").await,
        "permission"
    );
    let diff = audit_column(&registry, "c_dict_1", "changes_json").await;
    assert!(diff.contains("支付网关"), "{diff}");

    let renamed = apply_keys(
        &registry,
        &keys,
        &change(
            "c_dict_2",
            vec![dict_upsert(
                "application",
                "payment-gateway",
                "t1",
                true,
                Some("支付网关二期"),
            )],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(renamed.ok, "{:?}", renamed.errors);
    assert_eq!(
        dictionary_row(&keys, "application", "payment-gateway")
            .await
            .map(|row| row.1),
        Some(Some("支付网关二期".into()))
    );
    let diff: serde_json::Value =
        serde_json::from_str(&audit_column(&registry, "c_dict_2", "changes_json").await).unwrap();
    assert_eq!(
        diff[0]["diff"]["name"],
        serde_json::json!(["支付网关", "支付网关二期"])
    );

    for (change_id, id, kind) in [
        ("c_dict_3", "payment-gateway", "application"),
        ("c_dict_4", "payment-gateway", "application"),
    ] {
        let report = apply_keys(
            &registry,
            &keys,
            &change(
                change_id,
                vec![Op::DictionaryDisable {
                    kind: kind.into(),
                    id: id.into(),
                }],
            ),
            display,
        )
        .await
        .unwrap();
        assert!(report.ok, "{:?}", report.errors);
    }
    assert_eq!(
        dictionary_row(&keys, "application", "payment-gateway").await,
        Some(("t1".into(), Some("支付网关二期".into()), false))
    );
    assert_eq!(
        audit_column(&registry, "c_dict_3", "category").await,
        "permission"
    );

    let retenant = apply_keys(
        &registry,
        &keys,
        &change(
            "c_dict_5",
            vec![dict_upsert(
                "application",
                "payment-gateway",
                "t2",
                true,
                Some("支付网关"),
            )],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!retenant.ok);
    let text = retenant.errors.join("；");
    assert!(text.contains("字典条目所属租户建好后不可修改"), "{text}");
    assert_eq!(
        dictionary_row(&keys, "application", "payment-gateway")
            .await
            .map(|row| row.0),
        Some("t1".into())
    );

    let missing = apply_keys(
        &registry,
        &keys,
        &change(
            "c_dict_6",
            vec![Op::DictionaryDisable {
                kind: "application".into(),
                id: "nope".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!missing.ok);
    assert!(missing.errors.join("；").contains("字典条目不存在"));
}

#[tokio::test]
async fn dictionary_ops_fail_clearly_when_table_is_missing() {
    let registry = registry_pool().await;
    let keys = keys_pool(true).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert!(!display.dictionary);
    let report = apply_keys(
        &registry,
        &keys,
        &change(
            "c_dict_missing",
            vec![dict_upsert("project", "p1", "t1", true, Some("项目"))],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!report.ok);
    let text = report.errors.join("；");
    assert!(text.contains("身份库缺少归属字典表"), "{text}");
    assert!(text.contains("dictionary_entries"), "{text}");
}

#[tokio::test]
async fn key_create_checks_application_and_tool_references_against_dictionary_entries() {
    let registry = registry_pool().await;
    let keys = full_keys_pool().await;
    seed_org_and_subject(&keys).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    for (index, op) in [
        dict_upsert("application", "app-ok", "t1", true, None),
        dict_upsert("application", "app-off", "t1", false, None),
        dict_upsert("application", "app-t2", "t2", true, None),
        dict_upsert("tool", "tool-ok", "t1", true, None),
        dict_upsert("tool", "tool-off", "t1", false, None),
        dict_upsert("tool", "tool-t2", "t2", true, None),
    ]
    .into_iter()
    .enumerate()
    {
        let report = apply_keys(
            &registry,
            &keys,
            &change(&format!("seed-dict-app-{index}"), vec![op]),
            display,
        )
        .await
        .unwrap();
        assert!(report.ok, "{:?}", report.errors);
    }

    let make = |id: &str, application: Option<&str>, tool: Option<&str>| Op::KeyCreate {
        user_id: Some("sub-x".into()),
        team_id: None,
        organization_id: Some("org-x".into()),
        agent_id: None,
        service_account: false,
        id: Some(id.into()),
        project_id: None,
        application_id: application.map(Into::into),
        tool_id: tool.map(Into::into),
        expires_at: None,
        note: None,
        allowed_models: None,
        key_alias: None,
    };
    let ok = apply_keys(
        &registry,
        &keys,
        &change(
            "c_key_app_tool_ok",
            vec![make("k-app-tool", Some("app-ok"), Some("tool-ok"))],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(ok.ok, "{:?}", ok.errors);
    let row = sqlx::query(
        "SELECT default_application_id, default_tool_id FROM virtual_keys WHERE id = 'k-app-tool'",
    )
    .fetch_one(&keys)
    .await
    .unwrap();
    assert_eq!(
        row.get::<Option<String>, _>("default_application_id")
            .as_deref(),
        Some("app-ok")
    );
    assert_eq!(
        row.get::<Option<String>, _>("default_tool_id").as_deref(),
        Some("tool-ok")
    );

    for (change_id, id, application, tool, needle) in [
        (
            "c_key_app_off",
            "k-app-off",
            Some("app-off"),
            None,
            "应用已停用",
        ),
        (
            "c_key_app_missing",
            "k-app-missing",
            Some("app-none"),
            None,
            "应用不在归属字典",
        ),
        (
            "c_key_app_cross",
            "k-app-cross",
            Some("app-t2"),
            None,
            "应用 app-t2 属于租户 t2，与主体租户 t1 不一致",
        ),
        (
            "c_key_tool_off",
            "k-tool-off",
            None,
            Some("tool-off"),
            "工具已停用",
        ),
        (
            "c_key_tool_missing",
            "k-tool-missing",
            None,
            Some("tool-none"),
            "工具不在归属字典",
        ),
        (
            "c_key_tool_cross",
            "k-tool-cross",
            None,
            Some("tool-t2"),
            "工具 tool-t2 属于租户 t2，与主体租户 t1 不一致",
        ),
    ] {
        let report = apply_keys(
            &registry,
            &keys,
            &change(change_id, vec![make(id, application, tool)]),
            display,
        )
        .await
        .unwrap();
        assert!(!report.ok, "{change_id}");
        let text = report.errors.join("；");
        assert!(text.contains(needle), "{text}");
        let count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM virtual_keys WHERE id = ?1")
            .bind(id)
            .fetch_one(&keys)
            .await
            .unwrap();
        assert_eq!(count, 0, "{change_id} 被拒绝却写了库");
    }

    // 应用与工具同时无效：两条原因分别指明种类，整份拒绝、零落库
    let both_bad = apply_keys(
        &registry,
        &keys,
        &change(
            "c_key_both_bad",
            vec![make("k-both-bad", Some("app-t2"), Some("tool-off"))],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!both_bad.ok, "应用与工具同时无效也应被拒");
    let text = both_bad.errors.join("；");
    assert!(
        text.contains("应用 app-t2 属于租户 t2，与主体租户 t1 不一致"),
        "{text}"
    );
    assert!(text.contains("工具已停用"), "{text}");
    let count: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM virtual_keys WHERE id = 'k-both-bad'")
            .fetch_one(&keys)
            .await
            .unwrap();
    assert_eq!(count, 0, "两条引用都无效时不得落库");

    // 编号形状非法先被拒：错误只报形状，不进入字典存在性 / 启停 / 租户校验
    let bad_shape = apply_keys(
        &registry,
        &keys,
        &change(
            "c_key_bad_shape",
            vec![make("k-bad-shape", Some("bad app"), Some("bad tool"))],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(!bad_shape.ok, "非法形状应被拒");
    let text = bad_shape.errors.join("；");
    assert!(text.contains("application_id 非法"), "{text}");
    assert!(text.contains("tool_id 非法"), "{text}");
    assert!(
        !text.contains("归属字典"),
        "形状非法不应进入字典查询：{text}"
    );
    assert!(!text.contains("已停用"), "形状非法不应进入字典查询：{text}");
    assert!(!text.contains("不一致"), "形状非法不应进入字典查询：{text}");
    let count: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM virtual_keys WHERE id = 'k-bad-shape'")
            .fetch_one(&keys)
            .await
            .unwrap();
    assert_eq!(count, 0, "形状非法不得落库");
}

#[tokio::test]
async fn key_create_rechecks_dictionary_reference_after_preview_on_disable_and_tenant_change() {
    let registry = registry_pool().await;
    let keys = full_keys_pool().await;
    seed_org_and_subject(&keys).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    for (change_id, op) in [
        (
            "seed-ref-app",
            dict_upsert("application", "app-ok", "t1", true, None),
        ),
        (
            "seed-ref-tool",
            dict_upsert("tool", "tool-ok", "t1", true, None),
        ),
    ] {
        let report = apply_keys(&registry, &keys, &change(change_id, vec![op]), display)
            .await
            .unwrap();
        assert!(report.ok, "{:?}", report.errors);
    }

    // 预览通过：不生成明文、不写密钥
    let disable_doc = change(
        "c_preview_then_disable",
        vec![key_create_with_refs(
            "k-after-disable",
            Some("app-ok"),
            Some("tool-ok"),
        )],
    );
    let (preview, _) = plan_keys(&keys, &disable_doc, display, false)
        .await
        .unwrap();
    assert!(preview.ok, "{:?}", preview.errors);
    assert!(
        preview.changes.iter().all(|change| change.secret.is_none()),
        "预览不生成明文"
    );
    let count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM virtual_keys")
        .fetch_one(&keys)
        .await
        .unwrap();
    assert_eq!(count, 0, "预览不得写库");

    // 预览之后、应用之前停用应用：应用整单拒绝、零落库、无明文、审计记 rejected
    let disabled = apply_keys(
        &registry,
        &keys,
        &change(
            "c_disable_after_preview",
            vec![Op::DictionaryDisable {
                kind: "application".into(),
                id: "app-ok".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(disabled.ok, "{:?}", disabled.errors);
    let report = apply_keys(&registry, &keys, &disable_doc, display)
        .await
        .unwrap();
    assert!(!report.ok, "预览后条目停用，应用应整单拒绝");
    let text = report.errors.join("；");
    assert!(text.contains("应用已停用"), "{text}");
    assert!(
        report.changes.iter().all(|change| change.secret.is_none()),
        "拒绝路径不得返回明文"
    );
    let count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM virtual_keys")
        .fetch_one(&keys)
        .await
        .unwrap();
    assert_eq!(count, 0, "被拒绝的签发不得落库");
    assert_eq!(
        audit_column(&registry, "c_preview_then_disable", "result").await,
        "rejected"
    );

    // 预览之后、应用之前条目归属租户被改：事务内/计划重读拒绝、零落库、无明文
    let tenant_doc = change(
        "c_preview_then_tenant_change",
        vec![key_create_with_refs(
            "k-after-tenant",
            None,
            Some("tool-ok"),
        )],
    );
    let (preview, _) = plan_keys(&keys, &tenant_doc, display, false).await.unwrap();
    assert!(preview.ok, "{:?}", preview.errors);
    sqlx::query(
        "UPDATE dictionary_entries SET tenant_id = 't2' WHERE kind = 'tool' AND id = 'tool-ok'",
    )
    .execute(&keys)
    .await
    .unwrap();
    let report = apply_keys(&registry, &keys, &tenant_doc, display)
        .await
        .unwrap();
    assert!(!report.ok, "预览后条目租户变更，应用应整单拒绝");
    let text = report.errors.join("；");
    assert!(
        text.contains("工具 tool-ok 属于租户 t2，与主体租户 t1 不一致"),
        "{text}"
    );
    assert!(
        report.changes.iter().all(|change| change.secret.is_none()),
        "拒绝路径不得返回明文"
    );
    let count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM virtual_keys")
        .fetch_one(&keys)
        .await
        .unwrap();
    assert_eq!(count, 0, "被拒绝的签发不得落库");
    assert_eq!(
        audit_column(&registry, "c_preview_then_tenant_change", "result").await,
        "rejected"
    );
}

#[tokio::test]
async fn key_create_keeps_legacy_behaviour_when_dictionary_table_is_absent() {
    let registry = registry_pool().await;
    let keys = full_keys_pool().await;
    sqlx::query("DROP TABLE dictionary_entries")
        .execute(&keys)
        .await
        .unwrap();
    seed_org_and_subject(&keys).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert!(!display.dictionary);
    let report = apply_keys(
        &registry,
        &keys,
        &change(
            "c_key_legacy",
            vec![key_create_with_refs(
                "k-legacy",
                Some("legacy-app"),
                Some("legacy-tool"),
            )],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(report.ok, "{:?}", report.errors);
    let row = sqlx::query(
        "SELECT user_id, default_application_id, default_tool_id FROM virtual_keys WHERE id = 'k-legacy'",
    )
    .fetch_one(&keys)
    .await
    .unwrap();
    assert_eq!(
        row.get::<Option<String>, _>("user_id").as_deref(),
        Some("sub-x")
    );
    assert_eq!(
        row.get::<Option<String>, _>("default_application_id")
            .as_deref(),
        Some("legacy-app"),
        "旧库带默认应用签发仍应写默认列"
    );
    assert_eq!(
        row.get::<Option<String>, _>("default_tool_id").as_deref(),
        Some("legacy-tool"),
        "旧库带默认工具签发仍应写默认列"
    );
    assert_eq!(
        audit_column(&registry, "c_key_legacy", "result").await,
        "applied"
    );
    assert_eq!(
        audit_column(&registry, "c_key_legacy", "category").await,
        "key"
    );
    let diff = audit_column(&registry, "c_key_legacy", "changes_json").await;
    assert!(diff.contains("legacy-app"), "审计差异应有默认应用：{diff}");
    assert!(diff.contains("legacy-tool"), "审计差异应有默认工具：{diff}");
}

#[tokio::test]
async fn key_create_keeps_legacy_behaviour_when_dictionary_columns_are_incomplete() {
    let registry = registry_pool().await;
    let keys = full_keys_pool().await;
    sqlx::query("DROP TABLE dictionary_entries")
        .execute(&keys)
        .await
        .unwrap();
    sqlx::query(
        "CREATE TABLE dictionary_entries (kind TEXT NOT NULL, id TEXT NOT NULL, tenant_id TEXT NOT NULL, name TEXT)",
    )
    .execute(&keys)
    .await
    .unwrap();
    seed_org_and_subject(&keys).await;
    let display = DisplayColumns::detect_keys(&keys).await;
    assert!(!display.dictionary, "字典表缺启用列时按不具备字典能力处理");
    let report = apply_keys(
        &registry,
        &keys,
        &change(
            "c_key_legacy_partial",
            vec![key_create_with_refs(
                "k-legacy-partial",
                Some("legacy-app"),
                Some("legacy-tool"),
            )],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(report.ok, "{:?}", report.errors);
    let row = sqlx::query(
        "SELECT default_application_id, default_tool_id FROM virtual_keys WHERE id = 'k-legacy-partial'",
    )
    .fetch_one(&keys)
    .await
    .unwrap();
    assert_eq!(
        row.get::<Option<String>, _>("default_application_id")
            .as_deref(),
        Some("legacy-app")
    );
    assert_eq!(
        row.get::<Option<String>, _>("default_tool_id").as_deref(),
        Some("legacy-tool")
    );
    assert_eq!(
        audit_column(&registry, "c_key_legacy_partial", "result").await,
        "applied"
    );
}

#[tokio::test]
async fn org_cost_center_is_set_cleared_and_guarded_by_column() {
    let registry = registry_pool().await;
    let keys = full_keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;
    let mut first = org("org-fin", "internal", Some("财务部"));
    if let Op::OrgUpsert { cost_center, .. } = &mut first {
        *cost_center = Some("CC-1001".into());
    }
    let created = apply_keys(&registry, &keys, &change("c_cc_1", vec![first]), display)
        .await
        .unwrap();
    assert!(created.ok, "{:?}", created.errors);
    assert_eq!(
        cost_center_row(&keys, "org-fin").await,
        Some(Some("CC-1001".into()))
    );
    let diff = audit_column(&registry, "c_cc_1", "changes_json").await;
    assert!(diff.contains("CC-1001"), "{diff}");

    let cleared = apply_keys(
        &registry,
        &keys,
        &change("c_cc_2", vec![org("org-fin", "internal", Some("财务部"))]),
        display,
    )
    .await
    .unwrap();
    assert!(cleared.ok, "{:?}", cleared.errors);
    assert_eq!(cost_center_row(&keys, "org-fin").await, Some(None));
    let diff: serde_json::Value =
        serde_json::from_str(&audit_column(&registry, "c_cc_2", "changes_json").await).unwrap();
    assert_eq!(
        diff[0]["diff"]["cost_center"],
        serde_json::json!(["CC-1001", null])
    );

    let legacy = keys_pool(true).await;
    let legacy_display = DisplayColumns::detect_keys(&legacy).await;
    let mut wants_cc = org("org-legacy", "internal", Some("老组织"));
    if let Op::OrgUpsert { cost_center, .. } = &mut wants_cc {
        *cost_center = Some("CC-2".into());
    }
    let report = apply_keys(
        &registry,
        &legacy,
        &change("c_cc_3", vec![wants_cc]),
        legacy_display,
    )
    .await
    .unwrap();
    assert!(!report.ok);
    let text = report.errors.join("；");
    assert!(text.contains("organizations.cost_center"), "{text}");
    let plain = apply_keys(
        &registry,
        &legacy,
        &change(
            "c_cc_4",
            vec![org("org-legacy", "internal", Some("老组织"))],
        ),
        legacy_display,
    )
    .await
    .unwrap();
    assert!(plain.ok, "{:?}", plain.errors);
}

// ─── #90 应用 / 工具归属字典：类型标签、校验、停用不删行与老库预览拒绝 ─────────

#[test]
fn dictionary_kind_label_no_longer_treats_project_as_dictionary_kind() {
    assert_eq!(super::store::dictionary_kind_label("application"), "应用");
    assert_eq!(super::store::dictionary_kind_label("tool"), "工具");
    assert_ne!(
        super::store::dictionary_kind_label("project"),
        "项目",
        "project 已不再是归属字典类型，不应再显示为项目"
    );
}

#[tokio::test]
async fn dictionary_validation_rejects_project_unknown_kind_bad_id_and_long_name() {
    let registry = registry_pool().await;
    let keys = full_keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;
    let long_id = "a".repeat(65);
    let long_name = "长".repeat(65);
    let cases: Vec<(Op, &str)> = vec![
        (
            dict_upsert("project", "p1", "t1", true, Some("项目")),
            "只能是 application / tool",
        ),
        (
            dict_upsert("bogus", "x1", "t1", true, None),
            "只能是 application / tool",
        ),
        (
            dict_upsert("application", "bad id", "t1", true, None),
            "归属字典 id 非法",
        ),
        (
            dict_upsert("application", &long_id, "t1", true, None),
            "归属字典 id 非法",
        ),
        (
            dict_upsert("application", "app-long", "t1", true, Some(&long_name)),
            "字典条目名称最长 64 字",
        ),
        (
            Op::DictionaryDisable {
                kind: "project".into(),
                id: "p1".into(),
            },
            "只能是 application / tool",
        ),
        (
            Op::DictionaryDisable {
                kind: "tool".into(),
                id: "bad id".into(),
            },
            "归属字典 id 非法",
        ),
    ];
    for (index, (op, needle)) in cases.into_iter().enumerate() {
        let change_id = format!("c_dict_bad_{index}");
        let report = apply_keys(&registry, &keys, &change(&change_id, vec![op]), display)
            .await
            .unwrap();
        assert!(!report.ok, "{change_id} 应被拒绝");
        let text = report.errors.join("；");
        assert!(text.contains(needle), "{change_id}: {text}");
    }
    let count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM dictionary_entries")
        .fetch_one(&keys)
        .await
        .unwrap();
    assert_eq!(count, 0, "非法字典写入不得落库");
}

#[tokio::test]
async fn dictionary_entry_supports_reenable_and_keeps_row_through_disable_and_rename() {
    let registry = registry_pool().await;
    let keys = full_keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;

    let created = apply_keys(
        &registry,
        &keys,
        &change(
            "c_dict_re_1",
            vec![dict_upsert(
                "tool",
                "codex-cli",
                "t1",
                true,
                Some("命令行工具"),
            )],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(created.ok, "{:?}", created.errors);
    assert_eq!(
        dictionary_row(&keys, "tool", "codex-cli").await,
        Some(("t1".into(), Some("命令行工具".into()), true))
    );

    let disabled = apply_keys(
        &registry,
        &keys,
        &change(
            "c_dict_re_2",
            vec![Op::DictionaryDisable {
                kind: "tool".into(),
                id: "codex-cli".into(),
            }],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(disabled.ok, "{:?}", disabled.errors);
    assert_eq!(
        dictionary_row(&keys, "tool", "codex-cli").await,
        Some(("t1".into(), Some("命令行工具".into()), false)),
        "停用只置 enabled=0，不删行"
    );

    let reenabled = apply_keys(
        &registry,
        &keys,
        &change(
            "c_dict_re_3",
            vec![dict_upsert(
                "tool",
                "codex-cli",
                "t1",
                true,
                Some("命令行工具二期"),
            )],
        ),
        display,
    )
    .await
    .unwrap();
    assert!(reenabled.ok, "{:?}", reenabled.errors);
    assert_eq!(
        dictionary_row(&keys, "tool", "codex-cli").await,
        Some(("t1".into(), Some("命令行工具二期".into()), true)),
        "同类型同编号重新启用按修改处理，租户保持不变"
    );
    let count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM dictionary_entries")
        .fetch_one(&keys)
        .await
        .unwrap();
    assert_eq!(count, 1, "归属字典只有停用 / 启用，不存在物理删除");
}

#[tokio::test]
async fn legacy_dictionary_preview_rejects_and_leaves_no_table_or_rows() {
    let keys = full_keys_pool().await;
    sqlx::query("DROP TABLE dictionary_entries")
        .execute(&keys)
        .await
        .unwrap();
    let display = DisplayColumns::detect_keys(&keys).await;
    assert!(!display.dictionary);
    let doc = change(
        "c_dict_legacy_1",
        vec![dict_upsert(
            "application",
            "app-x",
            "t1",
            true,
            Some("新应用"),
        )],
    );
    let (preview, _) = plan_keys(&keys, &doc, display, false).await.unwrap();
    assert!(!preview.ok, "未迁移老库写预览应被拒绝");
    let text = preview.errors.join("；");
    assert!(text.contains("身份库缺少归属字典表"), "{text}");
    assert!(text.contains("dictionary_entries"), "{text}");
    let leftovers: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='dictionary_entries'",
    )
    .fetch_one(&keys)
    .await
    .unwrap();
    assert_eq!(leftovers, 0, "预览被拒后不得建表或写库");
}
