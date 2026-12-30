//! #349 接入点 MCP 桥接开关的管理写入与迁移（黑盒集成测试）。
//!
//! 通过真实网关二进制的 `admin apply` 与 `admin migrate` 验证：
//! - 开关仅允许 `openai_chat` 接入点显式开启；已有接入点缺省保持，新建缺省关闭；
//! - 老库缺 `mcp_bridge_enabled` 列时写该列被拦下并指明缺列；
//! - 登记库迁移把列补到版本 12，列默认值为 0。
mod common;
mod mcp_bridge_support;

use std::path::Path;
use std::process::Stdio;

use mcp_bridge_support::{build_registry_db, BridgeSchema, EndpointSeed, TempDir};
use serde_json::{json, Value};
use tokio::io::AsyncWriteExt;

async fn run_admin(args: &[&str], stdin: Option<&Value>) -> (i32, Value, String) {
    let mut command = tokio::process::Command::new(common::gateway_bin());
    command.arg("admin").args(args);
    command.stdout(Stdio::piped()).stderr(Stdio::piped());
    if stdin.is_some() {
        command.stdin(Stdio::piped());
    } else {
        command.stdin(Stdio::null());
    }
    let mut child = command.spawn().expect("spawn admin 子命令");
    if let Some(doc) = stdin {
        child
            .stdin
            .as_mut()
            .expect("stdin")
            .write_all(doc.to_string().as_bytes())
            .await
            .expect("写变更文档");
    }
    let out = child.wait_with_output().await.expect("等待 admin 子命令");
    let stdout = String::from_utf8_lossy(&out.stdout).to_string();
    let report = serde_json::from_str(&stdout).unwrap_or(Value::Null);
    (
        out.status.code().unwrap_or(-1),
        report,
        String::from_utf8_lossy(&out.stderr).to_string(),
    )
}

async fn apply_doc(db: &Path, doc: &Value) -> (i32, Value, String) {
    let db_text = db.to_string_lossy().into_owned();
    run_admin(&["apply", "--registry", db_text.as_str()], Some(doc)).await
}

async fn migrate(db: &Path, backup_dir: &Path) -> (i32, Value, String) {
    let db_text = db.to_string_lossy().into_owned();
    let backup_text = backup_dir.to_string_lossy().into_owned();
    run_admin(
        &[
            "migrate",
            "--registry",
            db_text.as_str(),
            "--backup-dir",
            backup_text.as_str(),
        ],
        None,
    )
    .await
}

fn endpoint_upsert(id: &str, native_format: &str, bridge: Option<bool>, priority: i64) -> Value {
    let mut op = json!({
        "op": "endpoint.upsert",
        "id": id,
        "provider_id": "p1",
        "model_name": "m",
        "native_format": native_format,
        "upstream_model": "m",
        "base_url": "https://api.example.com",
        "model_kind": "chat",
        "priority": priority,
        "enabled": true
    });
    if let Some(enabled) = bridge {
        op["mcp_bridge_enabled"] = json!(enabled);
    }
    op
}

fn change(change_id: &str, op: Value) -> Value {
    json!({
        "change_id": change_id,
        "actor": "admin",
        "reason": "test",
        "ops": [op]
    })
}

async fn endpoint_bridge_value(path: &Path, id: &str) -> Option<i64> {
    use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("打开登记库");
    let row = sqlx::query("SELECT mcp_bridge_enabled FROM endpoints WHERE id = ?1")
        .bind(id)
        .fetch_optional(&pool)
        .await
        .expect("读 mcp_bridge_enabled");
    pool.close().await;
    row.map(|row| sqlx::Row::get::<i64, _>(&row, 0))
}

async fn exec_sql(path: &Path, sql: &str) {
    use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(path)
                .create_if_missing(true),
        )
        .await
        .expect("打开登记库");
    for statement in sql.split(';') {
        let statement = statement.trim();
        if statement.is_empty() {
            continue;
        }
        sqlx::query(sqlx::AssertSqlSafe(statement))
            .execute(&pool)
            .await
            .expect("执行 SQL");
    }
    pool.close().await;
}

/// AC-1：`endpoint.upsert` 校验开关只允许 `openai_chat`，缺省保持/默认关闭，
/// 老库缺列时写该列被拦下并指明缺列。
#[tokio::test]
async fn ac1_admin_apply_validates_bridge_switch_and_preserves_default() {
    let dir = TempDir::new("mcp-bridge-switch");
    let db = dir.path.join("registry.db");
    build_registry_db(
        &db,
        &[EndpointSeed::chat(
            "e_openai",
            "m",
            "https://api.example.com".to_string(),
        )],
        BridgeSchema::Present,
    )
    .await;

    let (code, report, stderr) = apply_doc(
        &db,
        &change(
            "c_native_on",
            endpoint_upsert("e_nat", "anthropic_messages", Some(true), 1),
        ),
    )
    .await;
    assert_ne!(
        code, 0,
        "非 openai_chat 接入点开启 MCP 桥接必须被拒绝: {report} {stderr}"
    );
    assert_eq!(report["ok"], false, "{report}");
    let errors = serde_json::to_string(&report["errors"]).unwrap_or_default();
    assert!(
        errors.contains("openai_chat")
            || errors.to_lowercase().contains("openai chat")
            || errors.contains("mcp_bridge_enabled"),
        "错误应说明开关只允许 openai_chat 或指明字段: {report}"
    );
    assert_eq!(
        endpoint_bridge_value(&db, "e_nat").await,
        None,
        "被拒绝的接入点不得落库"
    );

    let (code, report, stderr) = apply_doc(
        &db,
        &change(
            "c_openai_on",
            endpoint_upsert("e_openai", "openai_chat", Some(true), 10),
        ),
    )
    .await;
    assert_eq!(code, 0, "openai_chat 显式开启应成功: {report} {stderr}");
    assert_eq!(
        endpoint_bridge_value(&db, "e_openai").await,
        Some(1),
        "显式开启应写入 1"
    );

    let (code, report, stderr) = apply_doc(
        &db,
        &change(
            "c_openai_keep",
            endpoint_upsert("e_openai", "openai_chat", None, 20),
        ),
    )
    .await;
    assert_eq!(code, 0, "已有接入点缺省更新应成功: {report} {stderr}");
    assert_eq!(
        endpoint_bridge_value(&db, "e_openai").await,
        Some(1),
        "已有接入点不传开关时应保持原值"
    );

    let (code, report, stderr) = apply_doc(
        &db,
        &change(
            "c_new_default",
            endpoint_upsert("e_new", "openai_chat", None, 5),
        ),
    )
    .await;
    assert_eq!(code, 0, "新建接入点应成功: {report} {stderr}");
    assert_eq!(
        endpoint_bridge_value(&db, "e_new").await,
        Some(0),
        "新建接入点桥接开关默认关闭"
    );

    let old_dir = TempDir::new("mcp-bridge-switch-old");
    let old_db = old_dir.path.join("registry.db");
    build_registry_db(
        &old_db,
        &[EndpointSeed::chat(
            "e_old",
            "m",
            "https://api.example.com".to_string(),
        )],
        BridgeSchema::Absent,
    )
    .await;
    let (code, report, stderr) = apply_doc(
        &old_db,
        &change(
            "c_old_on",
            endpoint_upsert("e_old", "openai_chat", Some(true), 1),
        ),
    )
    .await;
    assert_ne!(
        code, 0,
        "老库缺 mcp_bridge_enabled 列时写开关必须被拦下: {report} {stderr}"
    );
    let report_text = serde_json::to_string(&report).unwrap_or_default();
    assert!(
        report_text.contains("mcp_bridge_enabled"),
        "缺列拒绝应指明 mcp_bridge_enabled: {report}"
    );
}

/// AC-1：登记库迁移把 `mcp_bridge_enabled` 补到版本 12（默认 0），
/// 老库缺列也能补齐。
#[tokio::test]
async fn ac1_registry_migration_adds_bridge_column_default_off() {
    let dir = TempDir::new("mcp-bridge-migrate");
    let backup_dir = dir.path.join("backups");
    std::fs::create_dir_all(&backup_dir).expect("建备份目录");

    let legacy = dir.path.join("legacy-registry.db");
    exec_sql(
        &legacy,
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL);
         CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER);
         INSERT INTO providers VALUES ('p1', 'Provider One', 'DEEPSEEK_API_KEY', 1);
         INSERT INTO endpoints VALUES ('e1', 'p1', 'm', 'openai_chat', 'm', 'https://api.example.com', 'chat', 1, 1, NULL, NULL, NULL);",
    )
    .await;
    let (code, report, stderr) = migrate(&legacy, &backup_dir).await;
    assert_eq!(code, 0, "老库迁移应成功: {report} {stderr}");
    assert_eq!(report["ok"], true, "{report}");
    let stores = report["stores"].as_array().expect("stores 数组");
    let registry = stores
        .iter()
        .find(|store| store["store"] == "registry")
        .expect("registry 报告");
    assert_eq!(
        registry["after_version"], 12,
        "登记库迁移版本应为 12: {registry}"
    );
    assert_eq!(
        endpoint_bridge_value(&legacy, "e1").await,
        Some(0),
        "老库补齐的列默认关闭"
    );

    let fresh = dir.path.join("fresh-registry.db");
    std::fs::File::create(&fresh).expect("建空库文件");
    let (code, report, stderr) = migrate(&fresh, &backup_dir).await;
    assert_eq!(code, 0, "全新库迁移应成功: {report} {stderr}");
    assert_eq!(report["ok"], true, "{report}");
    let stores = report["stores"].as_array().expect("stores 数组");
    let registry = stores
        .iter()
        .find(|store| store["store"] == "registry")
        .expect("registry 报告");
    assert_eq!(
        registry["after_version"], 12,
        "全新库迁移版本应为 12: {registry}"
    );
    exec_sql(
        &fresh,
        "INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('p1', 'Provider One', 'DEEPSEEK_API_KEY', 1);
         INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('e1', 'p1', 'm', 'openai_chat', 'm', 'https://api.example.com', 'chat', 1, 1);",
    )
    .await;
    assert_eq!(
        endpoint_bridge_value(&fresh, "e1").await,
        Some(0),
        "全新库默认关闭"
    );
}
