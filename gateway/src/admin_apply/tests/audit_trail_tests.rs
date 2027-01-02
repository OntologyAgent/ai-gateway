use super::*;
use serde_json::Value;

async fn pool() -> SqlitePool {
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
    sqlx::query("INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1)")
        .execute(&pool)
        .await
        .unwrap();
    pool
}

fn upsert(id: &str, priority: i64, context_window: Option<i64>) -> Op {
    Op::EndpointUpsert {
        id: id.into(),
        provider_id: "deepseek".into(),
        model_name: "m".into(),
        native_format: "anthropic_messages".into(),
        upstream_model: "m".into(),
        base_url: "https://api.example.com".into(),
        model_kind: "chat".into(),
        priority,
        enabled: true,
        model_version: None,
        context_window,
        max_output_tokens: None,
        input_modalities: None,
        effort_levels: None,
        effort_default: None,
        mcp_bridge_enabled: None,
    }
}

fn doc(change_id: &str, ops: Vec<Op>) -> ChangeDoc {
    ChangeDoc {
        change_id: change_id.into(),
        actor: "admin".into(),
        reason: "test".into(),
        source_ip: "10.0.0.9".into(),
        ops,
        kind: None,
        affected_orgs: None,
        detail: None,
        outcome: None,
    }
}

/// 读一行审计：(分类, 数据范围, 结果摘要, 关键字段差异, 结果, 操作内容)
async fn row(
    pool: &SqlitePool,
    id: &str,
) -> (String, Option<String>, String, Value, String, String) {
    let row = sqlx::query(
            "SELECT category, scope, detail, changes_json, result, ops_json FROM admin_changes WHERE change_id = ?1",
        )
        .bind(id)
        .fetch_one(pool)
        .await
        .expect("audit row");
    (
        row.get("category"),
        row.get("scope"),
        row.get("detail"),
        serde_json::from_str(&row.get::<String, _>("changes_json")).unwrap(),
        row.get("result"),
        row.get("ops_json"),
    )
}

async fn endpoint_count(pool: &SqlitePool) -> i64 {
    sqlx::query_scalar::<_, i64>("SELECT count(*) FROM endpoints")
        .fetch_one(pool)
        .await
        .unwrap()
}

#[test]
fn category_comes_from_kind_or_defaults_to_config() {
    let mut reload = doc("c", vec![]);
    assert!(
        category_of(&reload).is_err(),
        "没有操作又没给分类，没法归类"
    );
    reload.kind = Some("reload".into());
    assert_eq!(category_of(&reload).unwrap(), "reload");
    reload.kind = Some("banana".into());
    assert!(category_of(&reload).unwrap_err().contains("banana"));

    let config = doc("c", vec![upsert("x", 1, None)]);
    assert_eq!(
        category_of(&config).unwrap(),
        "config",
        "接入点与接入方的改动都是配置"
    );
}

#[test]
fn quota_ops_cannot_mix_with_non_quota_ops() {
    let quota = Op::QuotaUpsert {
        scope_kind: "org".into(),
        scope_id: "org-a".into(),
        period: "month".into(),
        max_amount_micros: None,
        max_tokens: None,
        max_requests: Some(10),
        rpm: None,
        tpm: None,
        concurrency: None,
        limit_mode: "hard".into(),
        overage_action: "reject".into(),
        reason: None,
    };
    let pure = doc("c_quota", vec![quota.clone()]);
    assert_eq!(category_of(&pure).unwrap(), "quota");
    let mixed = doc("c_mixed", vec![quota, upsert("x", 1, None)]);
    let err = category_of(&mixed).unwrap_err();
    assert!(
        err.contains("配额类变更不能和非配额类变更写在同一份文档里"),
        "{err}"
    );
}

#[test]
fn outcome_only_accepts_ok_or_failed() {
    let mut d = doc("c", vec![]);
    assert_eq!(result_of(&d).unwrap(), "applied", "没给按成功");
    d.outcome = Some("failed".into());
    assert_eq!(result_of(&d).unwrap(), "failed");
    d.outcome = Some("maybe".into());
    assert!(result_of(&d).is_err());
}

/// 只记审计的行（重载）：不碰数据，分类是 reload，结果与摘要照实记。
#[tokio::test]
async fn audit_only_rows_record_reloads_without_touching_data() {
    let pool = pool().await;
    let mut failed = doc("r_reload_1", vec![]);
    failed.kind = Some("reload".into());
    failed.outcome = Some("failed".into());
    failed.detail = Some("网关不可达（ConnectError）".into());
    let report = apply(&pool, &failed).await.unwrap();
    assert!(report.ok);
    assert!(!report.reload_required, "只记审计的行不需要再重载");
    let (category, scope, detail, changes, result, ops) = row(&pool, "r_reload_1").await;
    assert_eq!(category, "reload");
    assert_eq!(scope, None, "重载不针对某些组织，数据范围是未知");
    assert_eq!(detail, "网关不可达（ConnectError）");
    assert_eq!(changes, serde_json::json!([]));
    assert_eq!(result, "failed", "重载失败不能记成被拒绝");
    assert_eq!(ops, "[]");
    assert_eq!(endpoint_count(&pool).await, 0, "只记审计，不写数据");

    let mut ok = doc("r_reload_2", vec![]);
    ok.kind = Some("reload".into());
    ok.detail = Some("已加载 12 个接入点".into());
    apply(&pool, &ok).await.unwrap();
    assert_eq!(row(&pool, "r_reload_2").await.4, "applied");
}

/// 改前改后只存关键字段的差异：新增记全部非空字段，修改只记变了的，停用只有启用标志。
#[tokio::test]
async fn key_changes_keep_only_what_changed() {
    let pool = pool().await;

    apply(&pool, &doc("c_create", vec![upsert("x", 100, None)]))
        .await
        .unwrap();
    let created = row(&pool, "c_create").await.3;
    assert_eq!(created[0]["id"], "x");
    assert_eq!(
        created[0]["diff"]["priority"],
        serde_json::json!([null, 100])
    );
    assert!(
        created[0]["diff"].get("context_window").is_none(),
        "空字段不算关键字段"
    );

    // 只改优先级：diff 里只能有 priority 一项；「没写」与「写了 null」算相同
    apply(&pool, &doc("c_edit", vec![upsert("x", 90, None)]))
        .await
        .unwrap();
    let edited = row(&pool, "c_edit").await.3;
    assert_eq!(
        edited[0]["diff"],
        serde_json::json!({ "priority": [100, 90] })
    );

    apply(&pool, &doc("c_ctx", vec![upsert("x", 90, Some(2000))]))
        .await
        .unwrap();
    let with_ctx = row(&pool, "c_ctx").await.3;
    assert_eq!(
        with_ctx[0]["diff"],
        serde_json::json!({ "context_window": [null, 2000] })
    );

    apply(
        &pool,
        &doc("c_off", vec![Op::EndpointDisable { id: "x".into() }]),
    )
    .await
    .unwrap();
    let disabled = row(&pool, "c_off").await.3;
    assert_eq!(
        disabled[0]["diff"],
        serde_json::json!({ "enabled": [true, false] })
    );
}

/// 数据范围：「未知」（没接用量库）和「估过了、没有人用」是两回事，不能混。
#[tokio::test]
async fn scope_tells_unknown_apart_from_nobody() {
    let pool = pool().await;
    let op = || upsert("x", 100, None);

    let mut unknown = doc("c_unknown", vec![op()]);
    unknown.affected_orgs = None;
    apply(&pool, &unknown).await.unwrap();
    assert_eq!(row(&pool, "c_unknown").await.1, None);

    let mut nobody = doc("c_nobody", vec![op()]);
    nobody.affected_orgs = Some(vec![]);
    apply(&pool, &nobody).await.unwrap();
    assert_eq!(row(&pool, "c_nobody").await.1, Some(String::new()));

    let mut some = doc("c_some", vec![op()]);
    some.affected_orgs = Some(vec!["org-a".into(), "org-b".into()]);
    apply(&pool, &some).await.unwrap();
    assert_eq!(
        row(&pool, "c_some").await.1,
        Some("org-a,org-b".to_string())
    );
}

/// 被拒绝的变更也留痕：没有改前改后，结果是 rejected。
#[tokio::test]
async fn rejected_changes_are_audited_without_a_diff() {
    let pool = pool().await;
    let mut bad = upsert("y", 1, None);
    if let Op::EndpointUpsert { base_url, .. } = &mut bad {
        *base_url = "http://api.example.com".into();
    }
    let report = apply(&pool, &doc("c_bad", vec![bad])).await.unwrap();
    assert!(!report.ok);
    let (_, _, detail, changes, result, _) = row(&pool, "c_bad").await;
    assert!(
        category_of(&doc("c_bad", vec![])).is_err(),
        "没有操作又没给分类的记录没法归类"
    );
    assert_eq!(changes, serde_json::json!([]));
    assert_eq!(result, "rejected");
    assert!(
        !detail.trim().is_empty(),
        "#481 起所有应用阶段被拒变更的 detail 写明可读拒绝原因，不再为空"
    );
    assert!(
        detail.contains("base_url") && detail.contains('y'),
        "被拒原因应包含校验失败的具体字段与目标：{detail}"
    );
    assert!(
        detail.chars().count() <= 500,
        "被拒原因最多 500 字：{}",
        detail.chars().count()
    );
}

/// 老库自动补列：这一版之前的两种表结构都能继续写。
#[tokio::test]
async fn older_audit_tables_gain_the_new_columns() {
    for ddl in [
            "CREATE TABLE admin_changes (change_id TEXT PRIMARY KEY, ts TEXT NOT NULL, actor TEXT, reason TEXT, ops_json TEXT NOT NULL, result TEXT NOT NULL)",
            "CREATE TABLE admin_changes (change_id TEXT PRIMARY KEY, payload_sha256 TEXT NOT NULL DEFAULT '', ts TEXT NOT NULL, actor TEXT, source_ip TEXT NOT NULL DEFAULT '', reason TEXT, ops_json TEXT NOT NULL, result TEXT NOT NULL)",
        ] {
            let pool = SqlitePoolOptions::new()
                .max_connections(1)
                .connect("sqlite::memory:")
                .await
                .unwrap();
            sqlx::query(ddl).execute(&pool).await.unwrap();
            sqlx::query("INSERT INTO admin_changes (change_id, ts, actor, reason, ops_json, result) VALUES ('c_old','2026-01-01T00:00:00Z','admin','老记录','[]','applied')")
                .execute(&pool)
                .await
                .unwrap();

            ensure_audit(&pool).await.unwrap();

            // 老行拿到的是默认值：分类按配置算，数据范围未知
            let old = row(&pool, "c_old").await;
            assert_eq!(old.0, "config");
            assert_eq!(old.1, None);
            assert_eq!(old.3, serde_json::json!([]));

            // 新行照常写
            let mut reload = doc("r_new", vec![]);
            reload.kind = Some("reload".into());
            apply(&pool, &reload).await.unwrap();
            assert_eq!(row(&pool, "r_new").await.0, "reload");
            pool.close().await;
        }
}
