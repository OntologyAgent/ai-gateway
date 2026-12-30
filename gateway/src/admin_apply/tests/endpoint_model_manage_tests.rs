use super::*;
use serde_json::json;

/// 建完整登记表：核心列加展示用列，用于核对停用不丢字段、历史归属仍可按行反查。
async fn full_pool() -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    for ddl in [
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL, logo TEXT, logo_color TEXT, type TEXT DEFAULT 'custom', website TEXT, api_key_url TEXT, sort_order INTEGER, credential_mode TEXT DEFAULT 'stored', credential_ciphertext TEXT, credential_fingerprint TEXT, credential_hint TEXT)",
        "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER, input_modalities TEXT, effort_levels TEXT, effort_default TEXT)",
    ] {
        sqlx::query(ddl).execute(&pool).await.unwrap();
    }
    sqlx::query("INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1)")
        .execute(&pool)
        .await
        .unwrap();
    pool
}

fn endpoint_upsert(id: &str, enabled: bool) -> Op {
    Op::EndpointUpsert {
        id: id.into(),
        provider_id: "deepseek".into(),
        model_name: "deepseek-flash".into(),
        native_format: "anthropic_messages".into(),
        upstream_model: "deepseek-flash".into(),
        base_url: "https://api.deepseek.com/anthropic".into(),
        model_kind: "chat".into(),
        priority: 100,
        enabled,
        model_version: Some("2026-01".into()),
        context_window: Some(1048576),
        max_output_tokens: Some(393216),
        input_modalities: Some(vec!["text".into(), "image".into()]),
        effort_levels: Some(vec!["low".into(), "high".into()]),
        effort_default: Some("high".into()),
        mcp_bridge_enabled: None,
    }
}

fn doc(change_id: &str, ops: Vec<Op>) -> ChangeDoc {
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

async fn read_row(pool: &SqlitePool, id: &str) -> sqlx::sqlite::SqliteRow {
    sqlx::query(
        "SELECT provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled, \
         model_version, context_window, max_output_tokens, input_modalities, effort_levels, effort_default \
         FROM endpoints WHERE id = ?1",
    )
    .bind(id)
    .fetch_one(pool)
    .await
    .expect("endpoint row must be kept")
}

fn assert_full_row(row: &sqlx::sqlite::SqliteRow, enabled: i64) {
    assert_eq!(row.get::<String, _>("provider_id"), "deepseek");
    assert_eq!(row.get::<String, _>("model_name"), "deepseek-flash");
    assert_eq!(row.get::<String, _>("native_format"), "anthropic_messages");
    assert_eq!(row.get::<String, _>("upstream_model"), "deepseek-flash");
    assert_eq!(
        row.get::<String, _>("base_url"),
        "https://api.deepseek.com/anthropic"
    );
    assert_eq!(row.get::<String, _>("model_kind"), "chat");
    assert_eq!(row.get::<i64, _>("priority"), 100);
    assert_eq!(row.get::<i64, _>("enabled"), enabled);
    assert_eq!(
        row.get::<Option<String>, _>("model_version").as_deref(),
        Some("2026-01")
    );
    assert_eq!(row.get::<Option<i64>, _>("context_window"), Some(1048576));
    assert_eq!(row.get::<Option<i64>, _>("max_output_tokens"), Some(393216));
    let modalities = row
        .get::<Option<String>, _>("input_modalities")
        .and_then(|text| serde_json::from_str::<serde_json::Value>(&text).ok())
        .unwrap_or(serde_json::Value::Null);
    assert_eq!(modalities, json!(["text", "image"]));
    let levels = row
        .get::<Option<String>, _>("effort_levels")
        .and_then(|text| serde_json::from_str::<serde_json::Value>(&text).ok())
        .unwrap_or(serde_json::Value::Null);
    assert_eq!(levels, json!(["low", "high"]));
    assert_eq!(
        row.get::<Option<String>, _>("effort_default").as_deref(),
        Some("high")
    );
}

/// AC-4：线路移除就是停用，只把 enabled 置 0，整行与全部字段保留，历史用量/绑定仍能反查原接入方。
#[tokio::test]
async fn endpoint_disable_only_flips_enabled_and_keeps_full_row() {
    let pool = full_pool().await;
    let created = apply(
        &pool,
        &doc("c_353_create", vec![endpoint_upsert("ds-353", true)]),
    )
    .await
    .unwrap();
    assert!(created.ok, "{:?}", created.errors);
    assert!(created.reload_required, "新建启用线路需要重载");

    let planned = plan(
        &pool,
        &doc(
            "c_353_plan_disable",
            vec![Op::EndpointDisable {
                id: "ds-353".into(),
            }],
        ),
    )
    .await
    .unwrap();
    assert!(planned.ok, "{:?}", planned.errors);
    assert!(
        planned.reload_required,
        "停用启用线路的变更计划须报告 reload_required=true"
    );

    let disabled = apply(
        &pool,
        &doc(
            "c_353_disable",
            vec![Op::EndpointDisable {
                id: "ds-353".into(),
            }],
        ),
    )
    .await
    .unwrap();
    assert!(disabled.ok, "{:?}", disabled.errors);
    assert!(disabled.reload_required, "落库后仍需重载才生效");

    let count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM endpoints WHERE id = 'ds-353'")
        .fetch_one(&pool)
        .await
        .unwrap();
    assert_eq!(count, 1, "停用只改 enabled，不删除线路行");
    assert_full_row(&read_row(&pool, "ds-353").await, 0);

    let delete_op: Result<Op, _> =
        serde_json::from_value(json!({"op": "endpoint.delete", "id": "ds-353"}));
    assert!(
        delete_op.is_err(),
        "不存在物理删除线路的 endpoint.delete 操作"
    );

    // 重新启用沿用原线路编号，整行带回原字段。
    let restore_plan = plan(
        &pool,
        &doc("c_353_plan_restore", vec![endpoint_upsert("ds-353", true)]),
    )
    .await
    .unwrap();
    assert!(restore_plan.ok, "{:?}", restore_plan.errors);
    assert!(
        restore_plan.reload_required,
        "启用已有停用线路的变更计划须报告 reload_required=true"
    );
    let restored = apply(
        &pool,
        &doc("c_353_restore", vec![endpoint_upsert("ds-353", true)]),
    )
    .await
    .unwrap();
    assert!(restored.ok, "{:?}", restored.errors);
    assert!(restored.reload_required);
    let count_after: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM endpoints WHERE id = 'ds-353'")
        .fetch_one(&pool)
        .await
        .unwrap();
    assert_eq!(count_after, 1, "重新启用不新增重复线路行");
    assert_full_row(&read_row(&pool, "ds-353").await, 1);
}

/// AC-5：启用线路集合发生变化时，网关变更计划报告 reload_required=true。
#[tokio::test]
async fn endpoint_enable_or_disable_plan_reports_reload_required() {
    let pool = full_pool().await;
    let created = apply(
        &pool,
        &doc("c_353_off", vec![endpoint_upsert("ds-off", false)]),
    )
    .await
    .unwrap();
    assert!(created.ok, "{:?}", created.errors);

    let enable_plan = plan(
        &pool,
        &doc("c_353_enable_plan", vec![endpoint_upsert("ds-off", true)]),
    )
    .await
    .unwrap();
    assert!(enable_plan.ok, "{:?}", enable_plan.errors);
    assert!(
        enable_plan.reload_required,
        "把全部停用的模型重新勾选启用时，变更计划须报告 reload_required=true"
    );

    let enabled = apply(
        &pool,
        &doc("c_353_enable", vec![endpoint_upsert("ds-off", true)]),
    )
    .await
    .unwrap();
    assert!(enabled.ok, "{:?}", enabled.errors);
    assert!(enabled.reload_required, "应用后仍需重载才生效");

    let disable_plan = plan(
        &pool,
        &doc(
            "c_353_disable_plan",
            vec![Op::EndpointDisable {
                id: "ds-off".into(),
            }],
        ),
    )
    .await
    .unwrap();
    assert!(disable_plan.ok, "{:?}", disable_plan.errors);
    assert!(
        disable_plan.reload_required,
        "取消勾选停用启用线路时，变更计划须报告 reload_required=true"
    );
}
