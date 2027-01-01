use super::*;

fn change_doc(change_id: &str, ops: Vec<Op>) -> ChangeDoc {
    ChangeDoc {
        change_id: change_id.into(),
        actor: "admin".into(),
        reason: "test-145".into(),
        source_ip: "127.0.0.1".into(),
        ops,
        kind: None,
        affected_orgs: None,
        detail: None,
        outcome: None,
    }
}

fn quota_upsert(scope_kind: &str, scope_id: &str, max_requests: i64) -> Op {
    Op::QuotaUpsert {
        scope_kind: scope_kind.into(),
        scope_id: scope_id.into(),
        period: "month".into(),
        max_amount_micros: Some(1_000_000),
        max_tokens: None,
        max_requests: Some(max_requests),
        rpm: None,
        tpm: None,
        concurrency: None,
        limit_mode: "hard".into(),
        overage_action: "reject".into(),
        reason: Some("AGW-KEY-QUOTA-REASON-145".into()),
    }
}

fn quota_remove(scope_kind: &str, scope_id: &str) -> Op {
    Op::QuotaRemove {
        scope_kind: scope_kind.into(),
        scope_id: scope_id.into(),
    }
}

async fn quota_pool(with_quota_table: bool) -> SqlitePool {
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
    if with_quota_table {
        sqlx::query(
            "CREATE TABLE quota_policies (scope_kind TEXT NOT NULL, scope_id TEXT NOT NULL, \
             period TEXT NOT NULL DEFAULT 'month', max_amount_micros INTEGER, max_tokens INTEGER, \
             max_requests INTEGER, rpm INTEGER, tpm INTEGER, concurrency INTEGER, \
             limit_mode TEXT NOT NULL DEFAULT 'soft', overage_action TEXT NOT NULL DEFAULT 'alert', \
             reason TEXT NOT NULL DEFAULT '', updated_by TEXT NOT NULL DEFAULT '', \
             updated_at TEXT NOT NULL DEFAULT '', PRIMARY KEY (scope_kind, scope_id))",
        )
        .execute(&pool)
        .await
        .unwrap();
    }
    pool
}

async fn keys_pool() -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    for ddl in [
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, name TEXT, cost_center TEXT, contact_name TEXT, contact_email TEXT, models TEXT)",
        "CREATE TABLE subjects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, org_id TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL)",
    ] {
        sqlx::query(ddl).execute(&pool).await.unwrap();
    }
    pool
}

fn org_op(id: &str, name: &str) -> Op {
    Op::OrgUpsert {
        id: id.into(),
        tenant_id: "t1".into(),
        kind: "internal".into(),
        enabled: true,
        name: Some(name.into()),
        cost_center: None,
        contact_name: None,
        contact_email: None,
        models: None,
    }
}

/// #145：密钥/组织配额与身份库操作的幂等重放保留计划算出的 reload_required=false；
/// 其他作用域（团队）配额重放仍要求重载。
#[tokio::test]
async fn key_and_org_quota_and_identity_replay_keep_reload_flag_other_ops_unchanged_145() {
    let pool = quota_pool(true).await;
    for (kind, scope_id) in [("key", "k-145"), ("org", "o-145")] {
        let doc = change_doc(
            &format!("c_145_up_{kind}"),
            vec![quota_upsert(kind, scope_id, 10)],
        );
        let planned = plan(&pool, &doc).await.unwrap();
        assert!(planned.ok, "{kind} upsert plan: {:?}", planned.errors);
        assert!(!planned.reload_required, "{kind} 配额 upsert 应免重载");

        let first = apply(&pool, &doc).await.unwrap();
        assert!(first.ok, "{kind} upsert apply: {:?}", first.errors);
        assert!(!first.replayed);
        assert!(!first.reload_required, "{kind} 配额 apply 应免重载");

        let replay = apply(&pool, &doc).await.unwrap();
        assert!(replay.ok, "{kind} upsert replay: {:?}", replay.errors);
        assert!(replay.replayed, "{kind} 配额第二次应用应识别为幂等重放");
        assert!(
            !replay.reload_required,
            "{kind} 配额重放应保留计划算出的 reload_required=false"
        );
    }

    let remove = change_doc("c_145_rm_key", vec![quota_remove("key", "k-145")]);
    let planned_remove = plan(&pool, &remove).await.unwrap();
    assert!(planned_remove.ok, "{:?}", planned_remove.errors);
    assert!(!planned_remove.reload_required, "密钥配额 remove 应免重载");
    let first_remove = apply(&pool, &remove).await.unwrap();
    assert!(first_remove.ok && !first_remove.replayed);
    assert!(!first_remove.reload_required);
    let replay_remove = apply(&pool, &remove).await.unwrap();
    assert!(
        replay_remove.ok && replay_remove.replayed,
        "{:?}",
        replay_remove.errors
    );
    assert!(
        !replay_remove.reload_required,
        "密钥配额 remove 重放应保留免重载结果"
    );

    // 其他作用域配额（团队）仍要求重载，重放也保持 true
    let team = change_doc("c_145_team", vec![quota_upsert("team", "tm-145", 5)]);
    let planned_team = plan(&pool, &team).await.unwrap();
    assert!(planned_team.ok && planned_team.reload_required);
    let first_team = apply(&pool, &team).await.unwrap();
    assert!(first_team.ok && !first_team.replayed && first_team.reload_required);
    let replay_team = apply(&pool, &team).await.unwrap();
    assert!(replay_team.ok && replay_team.replayed);
    assert!(
        replay_team.reload_required,
        "其他作用域配额重放仍要求重载，不受幂等重放修正影响"
    );

    // 身份库操作（组织改名）重放保持免重载
    let registry = quota_pool(false).await;
    let keys = keys_pool().await;
    let display = DisplayColumns::detect_keys(&keys).await;
    let org = change_doc("c_145_org", vec![org_op("org-145", "原名")]);
    let (planned_org, _) = plan_keys(&keys, &org, display, false).await.unwrap();
    assert!(planned_org.ok, "{:?}", planned_org.errors);
    assert!(!planned_org.reload_required, "身份库写操作应免重载");
    let first_org = apply_keys(&registry, &keys, &org, display).await.unwrap();
    assert!(first_org.ok && !first_org.replayed && !first_org.reload_required);
    let replay_org = apply_keys(&registry, &keys, &org, display).await.unwrap();
    assert!(
        replay_org.ok && replay_org.replayed,
        "{:?}",
        replay_org.errors
    );
    assert!(!replay_org.reload_required, "身份库操作重放应保持免重载");
}

/// #145：旧登记库缺配额表时密钥配额写入仍失败关闭，提示 quota_policies 与 migrate 命令。
#[tokio::test]
async fn key_quota_write_rejected_when_registry_lacks_quota_table_145() {
    let pool = quota_pool(false).await;
    for op in [
        quota_upsert("key", "k-145", 10),
        quota_remove("key", "k-145"),
    ] {
        let label = format!("{:?}", op);
        let planned = plan(&pool, &change_doc("c_145_no_table_plan", vec![op]))
            .await
            .unwrap();
        assert!(!planned.ok, "{label} 缺配额表时预览应拒绝");
        let text = planned.errors.join("；");
        assert!(text.contains("quota_policies"), "{label}: {text}");
        assert!(text.contains("admin migrate --registry"), "{label}: {text}");
    }
    let applied = apply(
        &pool,
        &change_doc(
            "c_145_no_table_apply",
            vec![quota_upsert("key", "k-145", 10)],
        ),
    )
    .await
    .unwrap();
    assert!(!applied.ok, "缺配额表时应用应拒绝");
    assert!(applied.errors.join("；").contains("quota_policies"));
}

/// #145：密钥配额写入只动 quota_policies，不修改 virtual_keys 的任何其他字段。
#[tokio::test]
async fn key_quota_apply_only_touches_quota_policies_145() {
    let pool = quota_pool(true).await;
    sqlx::query(
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL, \
         enabled INTEGER NOT NULL, key_alias TEXT, note TEXT, expires_at TEXT, allowed_models TEXT, \
         default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, \
         user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, \
         is_service_account INTEGER NOT NULL DEFAULT 0)",
    )
    .execute(&pool)
    .await
    .unwrap();
    sqlx::query(
        "INSERT INTO virtual_keys VALUES ('k-145','t1','AGW-KEY-HASH-SENTINEL-145',1,'生产密钥-145',\
         '备注-哨兵-145','2030-01-01T00:00:00Z','[\"m-alpha\"]','p-a','app1','tool1',\
         'u1','org-a','tm-a','p-a','agent-a',0)",
    )
    .execute(&pool)
    .await
    .unwrap();
    let before = sqlx::query("SELECT quote(id) AS id, quote(tenant_id) AS tenant_id, quote(key_hash) AS key_hash, \
        quote(enabled) AS enabled, quote(key_alias) AS key_alias, quote(note) AS note, quote(expires_at) AS expires_at, \
        quote(allowed_models) AS allowed_models, quote(default_project_id) AS default_project_id, \
        quote(default_application_id) AS default_application_id, quote(default_tool_id) AS default_tool_id, \
        quote(user_id) AS user_id, quote(organization_id) AS organization_id, quote(team_id) AS team_id, \
        quote(project_id) AS project_id, quote(agent_id) AS agent_id, \
        quote(is_service_account) AS is_service_account FROM virtual_keys WHERE id='k-145'")
        .fetch_one(&pool)
        .await
        .unwrap();

    let doc = change_doc("c_145_only_quota", vec![quota_upsert("key", "k-145", 10)]);
    let applied = apply(&pool, &doc).await.unwrap();
    assert!(applied.ok, "{:?}", applied.errors);
    assert!(!applied.reload_required);

    let after = sqlx::query("SELECT quote(id) AS id, quote(tenant_id) AS tenant_id, quote(key_hash) AS key_hash, \
        quote(enabled) AS enabled, quote(key_alias) AS key_alias, quote(note) AS note, quote(expires_at) AS expires_at, \
        quote(allowed_models) AS allowed_models, quote(default_project_id) AS default_project_id, \
        quote(default_application_id) AS default_application_id, quote(default_tool_id) AS default_tool_id, \
        quote(user_id) AS user_id, quote(organization_id) AS organization_id, quote(team_id) AS team_id, \
        quote(project_id) AS project_id, quote(agent_id) AS agent_id, \
        quote(is_service_account) AS is_service_account FROM virtual_keys WHERE id='k-145'")
        .fetch_one(&pool)
        .await
        .unwrap();
    for column in [
        "id",
        "tenant_id",
        "key_hash",
        "enabled",
        "key_alias",
        "note",
        "expires_at",
        "allowed_models",
        "default_project_id",
        "default_application_id",
        "default_tool_id",
        "user_id",
        "organization_id",
        "team_id",
        "project_id",
        "agent_id",
        "is_service_account",
    ] {
        assert_eq!(
            before.get::<String, _>(column),
            after.get::<String, _>(column),
            "密钥配额写入不得改动 virtual_keys.{column}"
        );
    }
    let policy = sqlx::query("SELECT scope_kind, scope_id, max_requests FROM quota_policies WHERE scope_kind='key' AND scope_id='k-145'")
        .fetch_one(&pool)
        .await
        .unwrap();
    assert_eq!(policy.get::<String, _>("scope_kind"), "key");
    assert_eq!(policy.get::<String, _>("scope_id"), "k-145");
    assert_eq!(policy.get::<i64, _>("max_requests"), 10);
}
