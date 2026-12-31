//! 议题 #70：接入点启停与组内排序的网关黑盒验收。
//!
//! 通过真实网关二进制、`admin apply` 子进程与 SQLite 登记库验证：
//! - AC-1：停用只把 enabled 置 0，不删行、保留整行字段并写审计；启用整行恢复原字段；
//!   重载前 `/admin/routes` 不变，重载后路由与启停状态一致；
//! - AC-2：同组相邻两行交换优先级后重载，网关实际尝试顺序与调整后优先级一致，其他模型组不动；
//!   非法优先级被拒绝且零变化；
//! - AC-1 小缺口：`effort_levels: []`（已登记「不提供档位」）显式写入后保持空数组，不因省略被清成 NULL。
mod common;

use std::path::Path;
use std::process::Stdio;

use common::{
    build_full_registry_db, chat_client, gateway_bin, mock_upstream, random_token, spawn_gateway,
    RegistrySeed, TestGateway,
};
use serde_json::{json, Value};
use tokio::io::AsyncWriteExt;

async fn run_admin(db: &Path, doc: &Value, plan_only: bool) -> (i32, Value, String) {
    let mut command = tokio::process::Command::new(gateway_bin());
    command.arg("admin").arg("apply");
    command.arg("--registry").arg(db.as_os_str());
    if plan_only {
        command.arg("--plan");
    }
    command.stdout(Stdio::piped()).stderr(Stdio::piped());
    command.stdin(Stdio::piped());
    let mut child = command.spawn().expect("spawn admin apply");
    child
        .stdin
        .as_mut()
        .expect("stdin")
        .write_all(doc.to_string().as_bytes())
        .await
        .expect("write change doc");
    let out = child.wait_with_output().await.expect("wait admin apply");
    let stdout = String::from_utf8_lossy(&out.stdout).to_string();
    let report = serde_json::from_str(&stdout).unwrap_or(Value::Null);
    (
        out.status.code().unwrap_or(-1),
        report,
        String::from_utf8_lossy(&out.stderr).to_string(),
    )
}

fn change(change_id: &str, ops: Vec<Value>) -> Value {
    json!({
        "change_id": change_id,
        "actor": "admin",
        "reason": "issue-70 验收",
        "ops": ops,
    })
}

fn endpoint_upsert(id: &str, priority: i64, enabled: bool) -> Value {
    json!({
        "op": "endpoint.upsert",
        "id": id,
        "provider_id": "p1",
        "model_name": "m-alpha",
        "native_format": "anthropic_messages",
        "upstream_model": "m-alpha",
        "base_url": "http://127.0.0.1:9",
        "model_kind": "chat",
        "priority": priority,
        "enabled": enabled,
    })
}

async fn get(gw: &TestGateway, token: &str, path: &str) -> (u16, Value) {
    let resp = chat_client()
        .get(format!("{}{}", gw.base, path))
        .header("authorization", format!("Bearer {token}"))
        .send()
        .await
        .expect("send admin get");
    let status = resp.status().as_u16();
    let body = resp.json().await.expect("admin json body");
    (status, body)
}

async fn post_reload(gw: &TestGateway, token: &str) -> (u16, Value) {
    let resp = chat_client()
        .post(format!("{}/admin/reload", gw.base))
        .header("authorization", format!("Bearer {token}"))
        .send()
        .await
        .expect("send reload");
    let status = resp.status().as_u16();
    let body = resp.json().await.expect("reload body is json");
    (status, body)
}

fn route_ids(body: &Value, model: &str) -> Vec<String> {
    body["groups"]
        .as_array()
        .expect("groups array")
        .iter()
        .find(|group| group["model"] == model)
        .unwrap_or_else(|| panic!("模型组 {model} 不在选路表里：{body}"))["endpoints"]
        .as_array()
        .expect("endpoints array")
        .iter()
        .map(|endpoint| endpoint["id"].as_str().expect("endpoint id").to_string())
        .collect()
}

async fn routes_for(gw: &TestGateway, token: &str, model: &str) -> Vec<String> {
    let (status, body) = get(gw, token, &format!("/admin/routes?model={model}")).await;
    assert_eq!(status, 200, "查询路由表失败：{body}");
    route_ids(&body, model)
}

async fn endpoint_enabled_priority(
    path: &Path,
    id: &str,
) -> Option<(i64, i64, Option<String>, Option<String>)> {
    use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
    use sqlx::Row;
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("open registry");
    let row = sqlx::query(
        "SELECT enabled, priority, effort_levels, effort_default FROM endpoints WHERE id = ?1",
    )
    .bind(id)
    .fetch_optional(&pool)
    .await
    .expect("read endpoint");
    pool.close().await;
    row.map(|row| {
        (
            row.get::<i64, _>("enabled"),
            row.get::<i64, _>("priority"),
            row.get::<Option<String>, _>("effort_levels"),
            row.get::<Option<String>, _>("effort_default"),
        )
    })
}

async fn endpoint_full_row(path: &Path, id: &str) -> Option<Value> {
    use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
    use sqlx::Row;
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("open registry");
    let row = sqlx::query(
        "SELECT provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled, \
         model_version, context_window, max_output_tokens, effort_levels, effort_default \
         FROM endpoints WHERE id = ?1",
    )
    .bind(id)
    .fetch_optional(&pool)
    .await
    .expect("read endpoint row");
    pool.close().await;
    row.map(|row| {
        json!({
            "provider_id": row.get::<String, _>("provider_id"),
            "model_name": row.get::<String, _>("model_name"),
            "native_format": row.get::<String, _>("native_format"),
            "upstream_model": row.get::<String, _>("upstream_model"),
            "base_url": row.get::<String, _>("base_url"),
            "model_kind": row.get::<String, _>("model_kind"),
            "priority": row.get::<i64, _>("priority"),
            "enabled": row.get::<i64, _>("enabled"),
            "model_version": row.get::<Option<String>, _>("model_version"),
            "context_window": row.get::<Option<i64>, _>("context_window"),
            "max_output_tokens": row.get::<Option<i64>, _>("max_output_tokens"),
            "effort_levels": row.get::<Option<String>, _>("effort_levels"),
            "effort_default": row.get::<Option<String>, _>("effort_default"),
        })
    })
}

async fn audit_changes_json(path: &Path, change_id: &str) -> Value {
    use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
    use sqlx::Row;
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("open registry");
    let row = sqlx::query("SELECT result, changes_json FROM admin_changes WHERE change_id = ?1")
        .bind(change_id)
        .fetch_optional(&pool)
        .await
        .expect("read audit row")
        .unwrap_or_else(|| panic!("缺少审计记录 {change_id}"));
    pool.close().await;
    assert_eq!(row.get::<String, _>("result"), "applied");
    serde_json::from_str(&row.get::<String, _>("changes_json")).expect("changes_json 是 JSON")
}

async fn audit_table_exists(path: &Path) -> bool {
    use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("open registry");
    let count: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'admin_changes'",
    )
    .fetch_one(&pool)
    .await
    .expect("query sqlite_master");
    pool.close().await;
    count > 0
}

async fn endpoint_row_count(path: &Path) -> i64 {
    use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("open registry");
    let count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM endpoints")
        .fetch_one(&pool)
        .await
        .expect("count endpoints");
    pool.close().await;
    count
}

fn three_endpoint_seeds() -> Vec<RegistrySeed> {
    vec![
        RegistrySeed::chat("ep-a", "m-alpha", 10),
        RegistrySeed::chat("ep-b", "m-alpha", 20),
        RegistrySeed::chat("ep-x", "m-beta", 50),
    ]
}

/// AC-1：停用只翻 enabled、不删行、保留整行字段并写审计；重载前路由不变，重载后一致；
/// 启用会以整行带回原字段恢复原优先级，历史行仍然只有一条。
#[tokio::test]
async fn ac1_disable_and_enable_keep_row_audit_and_reload_routes() {
    let (_up, base) = mock_upstream().await;
    let db = build_full_registry_db(&three_endpoint_seeds()).await;
    let registry_path = db.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;

    assert_eq!(routes_for(&gw, &admin, "m-alpha").await, ["ep-b", "ep-a"]);
    assert_eq!(routes_for(&gw, &admin, "m-beta").await, ["ep-x"]);

    // 预览（未确认）：只 dry-run，不改库、不写审计。
    let plan_doc = change(
        "c70-disable-plan",
        vec![json!({"op": "endpoint.disable", "id": "ep-b"})],
    );
    let (code, report, stderr) = run_admin(&db.path, &plan_doc, true).await;
    assert_eq!(code, 0, "预览停用应成功：{report} {stderr}");
    assert_eq!(report["mode"], "plan");
    assert_eq!(report["ok"], true);
    assert_eq!(report["reload_required"], true, "停用启用中的接入点需重载");
    assert_eq!(
        endpoint_enabled_priority(&db.path, "ep-b").await.unwrap().0,
        1
    );
    assert!(!audit_table_exists(&db.path).await, "预览不写审计");

    // 停用落库：只翻 enabled，整行保留并写审计。
    let disable_doc = change(
        "c70-disable-apply",
        vec![json!({"op": "endpoint.disable", "id": "ep-b"})],
    );
    let (code, report, stderr) = run_admin(&db.path, &disable_doc, false).await;
    assert_eq!(code, 0, "停用落库应成功：{report} {stderr}");
    assert_eq!(report["ok"], true);
    assert_eq!(report["reload_required"], true);
    assert_eq!(endpoint_row_count(&db.path).await, 3, "停用不删行");
    let row = endpoint_full_row(&db.path, "ep-b")
        .await
        .expect("停用后线路行仍在");
    assert_eq!(row["enabled"], 0);
    assert_eq!(row["priority"], 20);
    assert_eq!(row["provider_id"], "p1");
    assert_eq!(row["model_name"], "m-alpha");
    assert_eq!(row["native_format"], "anthropic_messages");
    assert_eq!(row["upstream_model"], "m-alpha");
    assert_eq!(row["base_url"], "http://127.0.0.1:9");
    let audit = audit_changes_json(&db.path, "c70-disable-apply").await;
    assert_eq!(audit[0]["op"], "endpoint.disable");
    assert_eq!(audit[0]["id"], "ep-b");
    assert_eq!(
        audit[0]["diff"]["enabled"],
        json!([true, false]),
        "审计记录启停差异"
    );

    // 重载前：库已改、网关仍加载旧快照；重载后才与启停状态一致。
    assert_eq!(
        routes_for(&gw, &admin, "m-alpha").await,
        ["ep-b", "ep-a"],
        "重载前网关实际尝试顺序不变"
    );
    let (_, snapshot) = get(&gw, &admin, "/admin/snapshot").await;
    assert_eq!(snapshot["in_sync"], false, "停用后应标出待重载");
    let (status, reloaded) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{reloaded}");
    assert_eq!(routes_for(&gw, &admin, "m-alpha").await, ["ep-a"]);
    assert_eq!(
        routes_for(&gw, &admin, "m-beta").await,
        ["ep-x"],
        "其他模型组不受影响"
    );

    // 启用：整行 upsert 带回原字段与原优先级，恢复原线路。
    let restore_doc = change("c70-enable-apply", vec![endpoint_upsert("ep-b", 20, true)]);
    let (code, report, stderr) = run_admin(&db.path, &restore_doc, false).await;
    assert_eq!(code, 0, "启用落库应成功：{report} {stderr}");
    assert_eq!(report["ok"], true);
    assert_eq!(report["reload_required"], true);
    assert_eq!(
        endpoint_row_count(&db.path).await,
        3,
        "重新启用不新增重复线路行"
    );
    let restored = endpoint_full_row(&db.path, "ep-b").await.unwrap();
    assert_eq!(restored["enabled"], 1);
    assert_eq!(restored["priority"], 20);
    assert_eq!(restored["model_name"], "m-alpha");
    let enable_audit = audit_changes_json(&db.path, "c70-enable-apply").await;
    assert_eq!(enable_audit[0]["op"], "endpoint.upsert");
    assert_eq!(enable_audit[0]["diff"]["enabled"], json!([false, true]));

    let (status, reloaded) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{reloaded}");
    assert_eq!(routes_for(&gw, &admin, "m-alpha").await, ["ep-b", "ep-a"]);
}

/// AC-2：同组相邻两行交换优先级，一份变更落库并审计；重载后网关实际尝试顺序一致，其他模型组不动；
/// 非法优先级被拒且零变化。
#[tokio::test]
async fn ac2_priority_swap_reloads_order_and_rejects_invalid_priority() {
    let (_up, base) = mock_upstream().await;
    let db = build_full_registry_db(&three_endpoint_seeds()).await;
    let registry_path = db.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;

    assert_eq!(routes_for(&gw, &admin, "m-alpha").await, ["ep-b", "ep-a"]);
    let swap_ops = vec![
        endpoint_upsert("ep-a", 20, true),
        endpoint_upsert("ep-b", 10, true),
    ];
    let plan_doc = change("c70-swap-plan", swap_ops.clone());
    let (code, report, stderr) = run_admin(&db.path, &plan_doc, true).await;
    assert_eq!(code, 0, "预览交换优先级应成功：{report} {stderr}");
    assert_eq!(report["reload_required"], true);
    assert_eq!(
        endpoint_enabled_priority(&db.path, "ep-a").await.unwrap().1,
        10,
        "预览不写库"
    );

    let apply_doc = change("c70-swap-apply", swap_ops);
    let (code, report, stderr) = run_admin(&db.path, &apply_doc, false).await;
    assert_eq!(code, 0, "应用交换优先级应成功：{report} {stderr}");
    assert_eq!(
        endpoint_enabled_priority(&db.path, "ep-a").await.unwrap().1,
        20
    );
    assert_eq!(
        endpoint_enabled_priority(&db.path, "ep-b").await.unwrap().1,
        10
    );
    assert_eq!(
        endpoint_enabled_priority(&db.path, "ep-x").await.unwrap().1,
        50,
        "其他模型组优先级不动"
    );
    let audit = audit_changes_json(&db.path, "c70-swap-apply").await;
    let entries = audit.as_array().expect("audit changes array");
    assert_eq!(entries.len(), 2, "一次变更记录相邻两行");
    let entry_a = entries
        .iter()
        .find(|entry| entry["id"] == "ep-a")
        .expect("ep-a 审计");
    let entry_b = entries
        .iter()
        .find(|entry| entry["id"] == "ep-b")
        .expect("ep-b 审计");
    assert_eq!(entry_a["diff"]["priority"], json!([10, 20]));
    assert_eq!(entry_b["diff"]["priority"], json!([20, 10]));
    assert!(
        entries.iter().all(|entry| entry["id"] != "ep-x"),
        "审计不误记其他组"
    );

    let (status, reloaded) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{reloaded}");
    assert_eq!(routes_for(&gw, &admin, "m-alpha").await, ["ep-a", "ep-b"]);
    assert_eq!(routes_for(&gw, &admin, "m-beta").await, ["ep-x"]);

    // 非法优先级被网关校验拒绝，数据零变化。
    let bad_doc = change(
        "c70-bad-priority",
        vec![endpoint_upsert("ep-a", 10001, true)],
    );
    let (code, report, stderr) = run_admin(&db.path, &bad_doc, false).await;
    assert_eq!(code, 2, "越界优先级应被拒绝：{report} {stderr}");
    assert_eq!(report["ok"], false);
    assert!(
        report["errors"]
            .as_array()
            .map(|errors| !errors.is_empty())
            .unwrap_or(false),
        "拒绝报告应给出原因：{report}"
    );
    assert_eq!(
        endpoint_enabled_priority(&db.path, "ep-a").await.unwrap().1,
        20,
        "被拒绝的非法优先级不得落库"
    );
}

/// AC-1 小缺口：ChatUI 启用 / 改优先级时保留 `effort_levels: []` 登记；
/// 显式空数组写回 `[]`，真正省略才清成未登记（NULL）。
#[tokio::test]
async fn ac1_endpoint_upsert_preserves_registered_empty_effort_levels() {
    let db = build_full_registry_db(&[RegistrySeed::chat("ep-eff", "m-eff", 10)]).await;
    let mut op = endpoint_upsert("ep-eff", 10, true);
    op["model_name"] = json!("m-eff");
    op["upstream_model"] = json!("m-eff");
    op["effort_levels"] = json!([]);

    let (code, report, stderr) =
        run_admin(&db.path, &change("c70-eff-empty", vec![op.clone()]), false).await;
    assert_eq!(code, 0, "写入已登记空档位应成功：{report} {stderr}");
    let (_, _, levels, default_level) =
        endpoint_enabled_priority(&db.path, "ep-eff").await.unwrap();
    assert_eq!(
        levels.as_deref(),
        Some("[]"),
        "显式空数组必须保持已登记的空档位"
    );
    assert_eq!(default_level, None, "空档位不能带默认档位");
    let audit = audit_changes_json(&db.path, "c70-eff-empty").await;
    assert_eq!(audit[0]["diff"]["effort_levels"], json!([null, []]));

    let mut with_levels = op.clone();
    with_levels["priority"] = json!(15);
    with_levels["effort_levels"] = json!(["low", "high"]);
    with_levels["effort_default"] = json!("high");
    let (code, report, stderr) = run_admin(
        &db.path,
        &change("c70-eff-levels", vec![with_levels]),
        false,
    )
    .await;
    assert_eq!(code, 0, "写入档位应成功：{report} {stderr}");
    let (_, priority, levels, default_level) =
        endpoint_enabled_priority(&db.path, "ep-eff").await.unwrap();
    assert_eq!(priority, 15);
    assert_eq!(levels.as_deref(), Some("[\"low\",\"high\"]"));
    assert_eq!(default_level.as_deref(), Some("high"));

    // 契约守卫：漏带 effort_levels/effort_default 的整行替换会清成未登记（NULL）。
    let mut cleared = endpoint_upsert("ep-eff", 10, true);
    cleared["model_name"] = json!("m-eff");
    cleared["upstream_model"] = json!("m-eff");
    let (code, report, stderr) =
        run_admin(&db.path, &change("c70-eff-cleared", vec![cleared]), false).await;
    assert_eq!(code, 0, "省略档位的整行替换应成功：{report} {stderr}");
    let (_, _, levels, default_level) =
        endpoint_enabled_priority(&db.path, "ep-eff").await.unwrap();
    assert_eq!(levels, None, "省略 effort_levels 按未传清成 NULL");
    assert_eq!(default_level, None);
}
