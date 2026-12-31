//! 议题 #204：接入点基础字段（上下文窗口/输出上限）、新增与修改编号语义、
//! 不存在接入点的停用拒绝的网关黑盒验收。
//!
//! 契约要点：
//! - 上下文窗口与输出上限按既有正整数校验：0、负数、非数字/非法协议面被拒且零变化；
//!   现状没有自定义上限，i64 范围内的整数照常通过并落库；超出 i64 的可解析整数范围在变更文档
//!   解析阶段被拒（退出码 2、零变化、不建审计表）；
//! - 不存在的编号走 endpoint.disable 被拒（「接入点不存在」）且零变化，只写 rejected 审计；
//!   不存在的编号走 endpoint.upsert 按新增语义创建，已存在编号按修改整行更新、不新增行；
//! - 停用/启停/排序规则与重载后顺序归 #70（gateway/tests/endpoint_control.rs），不在此重复。

use serde_json::{json, Value};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::{Row, SqlitePool};
use std::path::{Path, PathBuf};
use std::process::Stdio;
use tokio::io::AsyncWriteExt;

struct TempRegistry {
    path: PathBuf,
}

impl Drop for TempRegistry {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.path);
        let wal = format!("{}-wal", self.path.display());
        let shm = format!("{}-shm", self.path.display());
        let _ = std::fs::remove_file(wal);
        let _ = std::fs::remove_file(shm);
    }
}

async fn new_registry() -> TempRegistry {
    let path = std::env::temp_dir().join(format!(
        "aigateway-204-{}.db",
        uuid::Uuid::new_v4().simple()
    ));
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(&path)
                .create_if_missing(true),
        )
        .await
        .expect("open registry");
    for ddl in [
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL, logo TEXT, logo_color TEXT, type TEXT DEFAULT 'custom', website TEXT, api_key_url TEXT, sort_order INTEGER, credential_mode TEXT DEFAULT 'stored', credential_ciphertext TEXT, credential_fingerprint TEXT, credential_hint TEXT)",
        "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER, input_modalities TEXT, effort_levels TEXT, effort_default TEXT)",
    ] {
        sqlx::query(ddl).execute(&pool).await.expect("create table");
    }
    sqlx::query("INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('p1','Provider One','DEEPSEEK_API_KEY',1)")
        .execute(&pool)
        .await
        .expect("seed provider");
    pool.close().await;
    TempRegistry { path }
}

async fn open_pool(path: &Path) -> SqlitePool {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("open db")
}

fn change(change_id: &str, ops: Vec<Value>) -> Value {
    json!({
        "change_id": change_id,
        "actor": "admin",
        "reason": "test",
        "source_ip": "127.0.0.1",
        "ops": ops,
    })
}

fn endpoint_upsert(id: &str, context_window: Option<i64>, max_output_tokens: Option<i64>) -> Value {
    let mut op = json!({
        "op": "endpoint.upsert",
        "id": id,
        "provider_id": "p1",
        "model_name": "m-204",
        "native_format": "anthropic_messages",
        "upstream_model": "m-204",
        "base_url": "https://api.example.com/anthropic",
        "model_kind": "chat",
        "priority": 100,
        "enabled": true,
    });
    if let Some(value) = context_window {
        op["context_window"] = json!(value);
    }
    if let Some(value) = max_output_tokens {
        op["max_output_tokens"] = json!(value);
    }
    op
}

async fn run_admin_raw(path: &Path, body: &str, plan_only: bool) -> (i32, Value, String) {
    let mut args = vec![
        "admin".to_string(),
        "apply".to_string(),
        "--registry".to_string(),
        path.to_string_lossy().into_owned(),
    ];
    if plan_only {
        args.push("--plan".to_string());
    }
    let mut child = tokio::process::Command::new(env!("CARGO_BIN_EXE_ai-gateway-passthrough"))
        .args(&args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn admin apply");
    child
        .stdin
        .as_mut()
        .expect("stdin")
        .write_all(body.as_bytes())
        .await
        .expect("write change doc");
    let out = child.wait_with_output().await.expect("admin apply exits");
    let stdout = String::from_utf8_lossy(&out.stdout).to_string();
    let report = serde_json::from_str(&stdout).unwrap_or(Value::Null);
    (
        out.status.code().unwrap_or(-1),
        report,
        String::from_utf8_lossy(&out.stderr).to_string(),
    )
}

async fn run_admin(path: &Path, doc: &Value, plan_only: bool) -> (i32, Value, String) {
    run_admin_raw(path, &doc.to_string(), plan_only).await
}

async fn endpoint_count(path: &Path) -> i64 {
    let pool = open_pool(path).await;
    let count = sqlx::query_scalar::<_, i64>("SELECT COUNT(*) FROM endpoints")
        .fetch_one(&pool)
        .await
        .expect("count endpoints");
    pool.close().await;
    count
}

struct EndpointRow {
    model_name: String,
    native_format: String,
    base_url: String,
    priority: i64,
    enabled: i64,
    context_window: Option<i64>,
    max_output_tokens: Option<i64>,
}

async fn read_endpoint(path: &Path, id: &str) -> Option<EndpointRow> {
    let pool = open_pool(path).await;
    let row = sqlx::query(
        "SELECT model_name, native_format, base_url, priority, enabled, context_window, max_output_tokens \
         FROM endpoints WHERE id = ?1",
    )
    .bind(id)
    .fetch_optional(&pool)
    .await
    .expect("read endpoint");
    pool.close().await;
    row.map(|row| EndpointRow {
        model_name: row.get("model_name"),
        native_format: row.get("native_format"),
        base_url: row.get("base_url"),
        priority: row.get("priority"),
        enabled: row.get("enabled"),
        context_window: row.get("context_window"),
        max_output_tokens: row.get("max_output_tokens"),
    })
}

async fn audit_table_exists(path: &Path) -> bool {
    let pool = open_pool(path).await;
    let count = sqlx::query_scalar::<_, i64>(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='admin_changes'",
    )
    .fetch_one(&pool)
    .await
    .expect("inspect sqlite_master");
    pool.close().await;
    count > 0
}

async fn audit_rows(path: &Path) -> Vec<(String, String, String)> {
    if !audit_table_exists(path).await {
        return Vec::new();
    }
    let pool = open_pool(path).await;
    let rows =
        sqlx::query("SELECT change_id, result, changes_json FROM admin_changes ORDER BY rowid")
            .fetch_all(&pool)
            .await
            .expect("read audit");
    pool.close().await;
    rows.into_iter()
        .map(|row| {
            (
                row.get::<String, _>("change_id"),
                row.get::<String, _>("result"),
                row.get::<String, _>("changes_json"),
            )
        })
        .collect()
}

#[tokio::test]
async fn ac1_bounds_positive_integer_no_custom_cap_and_invalid_rejected_zero_change() {
    let registry = new_registry().await;

    // 现状无自定义上限：1 与 i64::MAX 都通过，落库并写审计差异。
    let ok_doc = change(
        "c204-bounds-ok",
        vec![endpoint_upsert("ep-204", Some(i64::MAX), Some(1))],
    );
    let (code, report, stderr) = run_admin(&registry.path, &ok_doc, false).await;
    assert_eq!(code, 0, "stderr: {stderr}");
    assert_eq!(report["ok"], true);
    assert_eq!(report["reload_required"], true);
    assert_eq!(report["changes"][0]["before"], Value::Null);
    assert_eq!(
        report["changes"][0]["after"]["context_window"],
        json!(i64::MAX)
    );
    assert_eq!(report["changes"][0]["after"]["max_output_tokens"], json!(1));
    let created = read_endpoint(&registry.path, "ep-204")
        .await
        .expect("endpoint created");
    assert_eq!(created.model_name, "m-204");
    assert_eq!(created.native_format, "anthropic_messages");
    assert_eq!(created.base_url, "https://api.example.com/anthropic");
    assert_eq!(created.priority, 100);
    assert_eq!(created.enabled, 1);
    assert_eq!(created.context_window, Some(i64::MAX));
    assert_eq!(created.max_output_tokens, Some(1));
    let audits = audit_rows(&registry.path).await;
    assert_eq!(audits.len(), 1);
    assert_eq!(audits[0].0, "c204-bounds-ok");
    assert_eq!(audits[0].1, "applied");
    let diff: Value = serde_json::from_str(&audits[0].2).expect("audit changes json");
    assert_eq!(diff[0]["diff"]["context_window"], json!([null, i64::MAX]));
    assert_eq!(diff[0]["diff"]["max_output_tokens"], json!([null, 1]));

    // 0、负数、非法协议面被拒且零变化：预览不写审计，应用只写 rejected 审计。
    let bad_ops = vec![json!({
        "op": "endpoint.upsert",
        "id": "ep-204",
        "provider_id": "p1",
        "model_name": "m-bad",
        "native_format": "grpc",
        "upstream_model": "m-bad",
        "base_url": "https://api.example.com/anthropic",
        "model_kind": "chat",
        "priority": 100,
        "enabled": true,
        "context_window": 0,
        "max_output_tokens": -5,
    })];
    let (code, plan_report, stderr) = run_admin(
        &registry.path,
        &change("c204-bad-plan", bad_ops.clone()),
        true,
    )
    .await;
    assert_eq!(code, 2, "stderr: {stderr}");
    assert_eq!(plan_report["ok"], false);
    assert_eq!(plan_report["reload_required"], false);
    let errors: Vec<&str> = plan_report["errors"]
        .as_array()
        .expect("errors list")
        .iter()
        .filter_map(Value::as_str)
        .collect();
    for needle in [
        "context_window 必须为正整数：0",
        "max_output_tokens 必须为正整数：-5",
        "native_format 非法：grpc",
    ] {
        assert!(
            errors.iter().any(|item| item.contains(needle)),
            "{needle} not in {errors:?}"
        );
    }
    assert_eq!(endpoint_count(&registry.path).await, 1);
    let unchanged = read_endpoint(&registry.path, "ep-204").await.unwrap();
    assert_eq!(unchanged.model_name, "m-204");
    assert_eq!(unchanged.context_window, Some(i64::MAX));
    assert_eq!(audit_rows(&registry.path).await.len(), 1, "预览不写审计");

    let (code, apply_report, stderr) =
        run_admin(&registry.path, &change("c204-bad-apply", bad_ops), false).await;
    assert_eq!(code, 2, "stderr: {stderr}");
    assert_eq!(apply_report["ok"], false);
    assert_eq!(apply_report["reload_required"], false);
    assert_eq!(endpoint_count(&registry.path).await, 1, "被拒不写库");
    let still = read_endpoint(&registry.path, "ep-204").await.unwrap();
    assert_eq!(still.context_window, Some(i64::MAX));
    assert_eq!(still.max_output_tokens, Some(1));
    let audits = audit_rows(&registry.path).await;
    assert_eq!(audits.len(), 2);
    let rejected = audits
        .iter()
        .find(|row| row.0 == "c204-bad-apply")
        .expect("rejected audit row");
    assert_eq!(rejected.1, "rejected");
    assert_eq!(rejected.2, "[]");
}

#[tokio::test]
async fn ac1_out_of_i64_bounds_rejected_at_document_parse_with_zero_change() {
    for (field, raw) in [
        ("context_window", "9223372036854775808"),
        ("context_window", "-9223372036854775809"),
        ("max_output_tokens", "9223372036854775808"),
    ] {
        let registry = new_registry().await;
        let raw_doc = format!(
            r#"{{"change_id":"c204-oor","actor":"admin","reason":"test","source_ip":"127.0.0.1","ops":[{{"op":"endpoint.upsert","id":"ep-204","provider_id":"p1","model_name":"m-204","native_format":"anthropic_messages","upstream_model":"m-204","base_url":"https://api.example.com/anthropic","model_kind":"chat","priority":100,"enabled":true,"{field}":{raw}}}]}}"#
        );
        for plan_only in [true, false] {
            let (code, report, stderr) = run_admin_raw(&registry.path, &raw_doc, plan_only).await;
            assert_eq!(code, 2, "{field}={raw}: stderr {stderr}");
            assert_eq!(report, Value::Null, "解析失败没有报告");
            assert!(
                stderr.contains("invalid change document"),
                "stderr: {stderr}"
            );
            assert_eq!(
                endpoint_count(&registry.path).await,
                0,
                "解析阶段拒绝零变化"
            );
            assert!(
                !audit_table_exists(&registry.path).await,
                "解析阶段拒绝不建审计表"
            );
        }
    }
}

#[tokio::test]
async fn ac3_missing_endpoint_disable_rejected_zero_change_and_missing_upsert_creates_new() {
    let registry = new_registry().await;

    // 不存在接入点在停用入口被拒：预览不写审计，应用只写 rejected 审计，线路表零变化。
    let disable_doc = change(
        "c204-disable-ghost",
        vec![json!({"op": "endpoint.disable", "id": "ghost-204"})],
    );
    let (code, plan_report, stderr) = run_admin(&registry.path, &disable_doc, true).await;
    assert_eq!(code, 2, "stderr: {stderr}");
    assert_eq!(plan_report["ok"], false);
    let errors: Vec<&str> = plan_report["errors"]
        .as_array()
        .expect("errors list")
        .iter()
        .filter_map(Value::as_str)
        .collect();
    assert!(
        errors
            .iter()
            .any(|item| item.contains("接入点不存在：ghost-204")),
        "{errors:?}"
    );
    assert_eq!(endpoint_count(&registry.path).await, 0);
    assert!(!audit_table_exists(&registry.path).await, "预览不写审计");

    let (code, apply_report, stderr) = run_admin(&registry.path, &disable_doc, false).await;
    assert_eq!(code, 2, "stderr: {stderr}");
    assert_eq!(apply_report["ok"], false);
    assert_eq!(apply_report["reload_required"], false);
    assert_eq!(endpoint_count(&registry.path).await, 0);
    let audits = audit_rows(&registry.path).await;
    assert_eq!(audits.len(), 1);
    assert_eq!(audits[0].0, "c204-disable-ghost");
    assert_eq!(audits[0].1, "rejected");
    assert_eq!(audits[0].2, "[]");

    // 不存在的编号走 endpoint.upsert 按新增语义创建，而不是拒绝。
    let create_doc = change(
        "c204-upsert-ghost",
        vec![endpoint_upsert("ghost-204", Some(1024), Some(256))],
    );
    let (code, create_report, stderr) = run_admin(&registry.path, &create_doc, false).await;
    assert_eq!(code, 0, "stderr: {stderr}");
    assert_eq!(create_report["ok"], true);
    assert_eq!(create_report["reload_required"], true);
    assert_eq!(create_report["changes"][0]["before"], Value::Null);
    assert_eq!(endpoint_count(&registry.path).await, 1);
    let created = read_endpoint(&registry.path, "ghost-204").await.unwrap();
    assert_eq!(created.priority, 100);
    assert_eq!(created.enabled, 1);
    assert_eq!(created.context_window, Some(1024));
    assert_eq!(created.max_output_tokens, Some(256));

    // 修改仅针对已存在编号：同编号再提交是整行更新，不新增重复行。
    let update_doc = change(
        "c204-upsert-ghost-2",
        vec![json!({
            "op": "endpoint.upsert",
            "id": "ghost-204",
            "provider_id": "p1",
            "model_name": "m-204-updated",
            "native_format": "openai_chat",
            "upstream_model": "m-204-updated",
            "base_url": "https://api.example.com/v1",
            "model_kind": "chat",
            "priority": 50,
            "enabled": true,
            "context_window": 2048,
            "max_output_tokens": 512,
        })],
    );
    let (code, update_report, stderr) = run_admin(&registry.path, &update_doc, false).await;
    assert_eq!(code, 0, "stderr: {stderr}");
    assert_eq!(update_report["ok"], true);
    assert_eq!(update_report["changes"][0]["before"]["id"], "ghost-204");
    assert_eq!(update_report["changes"][0]["after"]["priority"], 50);
    assert_eq!(endpoint_count(&registry.path).await, 1);
    let updated = read_endpoint(&registry.path, "ghost-204").await.unwrap();
    assert_eq!(updated.model_name, "m-204-updated");
    assert_eq!(updated.native_format, "openai_chat");
    assert_eq!(updated.priority, 50);
    assert_eq!(updated.context_window, Some(2048));
    assert_eq!(updated.max_output_tokens, Some(512));
    let audits = audit_rows(&registry.path).await;
    let applied = audits
        .iter()
        .find(|row| row.0 == "c204-upsert-ghost-2")
        .expect("update audit row");
    assert_eq!(applied.1, "applied");
    let diff: Value = serde_json::from_str(&applied.2).expect("audit changes json");
    assert_eq!(diff[0]["diff"]["priority"], json!([100, 50]));
    assert_eq!(diff[0]["diff"]["context_window"], json!([1024, 2048]));
    assert_eq!(diff[0]["diff"]["max_output_tokens"], json!([256, 512]));
}
