//! #352 MCP 桥接治理测试夹具：临时登记/用量库迁移、`admin apply` 与 `admin migrate`
//! 子进程调用、可控 HTTPS 假 MCP（Python 标准库 TLS 服务，输出 JSONL 请求记录）、
//! 可控 OpenAI Chat 假上游与只计数/挂起的原始 TCP 对端。
//!
//! 黑盒口径：测试只通过真实网关二进制、`admin` 子命令与 SQLite 文件观察行为，
//! 不引用 `mcp_bridge` 内部模块；#349 未合入时部分用例因缺少桥接分支先失败（RED）。
#![allow(dead_code)]

use std::{
    collections::VecDeque,
    net::SocketAddr,
    path::{Path, PathBuf},
    process::{Child, Stdio},
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc, Mutex,
    },
    time::{Duration, Instant},
};

use crate::common::{chat_client, gateway_bin, random_token, spawn_gateway, TestGateway};
use axum::{
    body::{to_bytes, Body},
    extract::{Request, State},
    http::Response,
    routing::any,
    Router,
};
use serde_json::{json, Value};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};
use tokio::task::JoinHandle;

const TLS_DIR: &str = concat!(
    env!("CARGO_MANIFEST_DIR"),
    "/tests/fixtures/mcp_governance_tls"
);

pub struct TempDir {
    pub path: PathBuf,
}

impl TempDir {
    pub fn new(tag: &str) -> Self {
        let path =
            std::env::temp_dir().join(format!("aigateway-{tag}-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&path).expect("建临时目录");
        Self { path }
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.path);
    }
}

pub async fn exec_sql(path: &Path, sql: &str) {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(path)
                .create_if_missing(true),
        )
        .await
        .expect("打开临时 SQLite");
    // 触发器体内含分号，按分号拆分会被截断；含 CREATE TRIGGER 时交给 SQLite 整体解析。
    if sql.contains("CREATE TRIGGER") {
        sqlx::raw_sql(sqlx::AssertSqlSafe(sql))
            .execute(&pool)
            .await
            .unwrap_or_else(|e| panic!("执行 SQL 失败: {e}\n{sql}"));
    } else {
        for statement in sql.split(';') {
            let statement = statement.trim();
            if statement.is_empty() {
                continue;
            }
            sqlx::query(sqlx::AssertSqlSafe(statement))
                .execute(&pool)
                .await
                .unwrap_or_else(|e| panic!("执行 SQL 失败: {e}\n{statement}"));
        }
    }
    pool.close().await;
}

pub async fn column_names(path: &Path, table: &str) -> Vec<String> {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path).read_only(true))
        .await
        .expect("只读打开库");
    let rows = sqlx::query(sqlx::AssertSqlSafe(format!(
        "PRAGMA table_info(\"{table}\")"
    )))
    .fetch_all(&pool)
    .await
    .unwrap_or_default();
    let names = rows
        .iter()
        .map(|row| sqlx::Row::get::<String, _>(row, "name"))
        .collect();
    pool.close().await;
    names
}

pub async fn table_exists(path: &Path, table: &str) -> bool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path).read_only(true))
        .await
        .expect("只读打开库");
    let row = sqlx::query("SELECT name FROM sqlite_master WHERE type='table' AND name=?1")
        .bind(table)
        .fetch_optional(&pool)
        .await
        .unwrap_or_default();
    pool.close().await;
    row.is_some()
}

pub async fn scalar_i64(path: &Path, sql: &str) -> Option<i64> {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path).read_only(true))
        .await
        .expect("只读打开库");
    let result = sqlx::query_scalar::<_, Option<i64>>(sqlx::AssertSqlSafe(sql))
        .fetch_optional(&pool)
        .await
        .ok()
        .flatten()
        .flatten();
    pool.close().await;
    result
}

pub async fn scalar_string(path: &Path, sql: &str) -> Option<String> {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path).read_only(true))
        .await
        .expect("只读打开库");
    let result = sqlx::query_scalar::<_, Option<String>>(sqlx::AssertSqlSafe(sql))
        .fetch_optional(&pool)
        .await
        .ok()
        .flatten()
        .flatten();
    pool.close().await;
    result
}

pub async fn query_strings(path: &Path, sql: &str) -> Vec<String> {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path).read_only(true))
        .await
        .expect("只读打开库");
    let rows = sqlx::query_scalar::<_, String>(sqlx::AssertSqlSafe(sql))
        .fetch_all(&pool)
        .await
        .unwrap_or_default();
    pool.close().await;
    rows
}

/// 把一张表的全部列按 JSON 对象返回（列少、行少，测试内直接用 sqlx Row 动态取类型太绕）。
pub async fn table_rows_json(path: &Path, table: &str) -> Vec<Value> {
    let columns = column_names(path, table).await;
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path).read_only(true))
        .await
        .expect("只读打开库");
    let mut rows = Vec::new();
    for column in &columns {
        // 先记列名，再按列逐行取；SQLite 动态类型用 CAST 成文本即可满足测试断言。
        let _ = column;
    }
    let sql = format!(
        "SELECT {} FROM \"{table}\"",
        columns
            .iter()
            .map(|c| format!("CAST(\"{c}\" AS TEXT) AS \"{c}\""))
            .collect::<Vec<_>>()
            .join(", ")
    );
    let result = sqlx::query(sqlx::AssertSqlSafe(sql))
        .fetch_all(&pool)
        .await
        .ok();
    if let Some(records) = result {
        for record in records {
            let mut object = serde_json::Map::new();
            for (index, column) in columns.iter().enumerate() {
                let value: Option<String> = sqlx::Row::try_get(&record, index).ok();
                object.insert(
                    column.clone(),
                    match value {
                        Some(text) => json!(text),
                        None => Value::Null,
                    },
                );
            }
            rows.push(Value::Object(object));
        }
    }
    pool.close().await;
    rows
}

pub struct CommandOutcome {
    pub code: i32,
    pub report: Value,
    pub stderr: String,
}

pub async fn run_gateway_admin(
    args: &[&str],
    stdin: Option<&str>,
    envs: &[(&str, &str)],
) -> CommandOutcome {
    let mut command = tokio::process::Command::new(gateway_bin());
    command.args(args);
    for (name, value) in envs {
        command.env(name, value);
    }
    command
        .env("NO_PROXY", "127.0.0.1,localhost")
        .env("no_proxy", "127.0.0.1,localhost")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = command.spawn().expect("启动网关二进制 admin 子命令");
    if let Some(text) = stdin {
        if let Some(mut handle) = child.stdin.take() {
            handle
                .write_all(text.as_bytes())
                .await
                .expect("写 admin 变更文档");
            drop(handle);
        }
    }
    let output = child.wait_with_output().await.expect("等待 admin 子命令");
    let report = serde_json::from_slice(&output.stdout).unwrap_or(Value::Null);
    CommandOutcome {
        code: output.status.code().unwrap_or(-1),
        report,
        stderr: String::from_utf8_lossy(&output.stderr).to_string(),
    }
}

pub async fn apply_doc(
    registry: &Path,
    keys: Option<&Path>,
    doc: &Value,
    plan_only: bool,
    kek: Option<&str>,
) -> CommandOutcome {
    let registry_text = registry.to_string_lossy().into_owned();
    let keys_text = keys.map(|p| p.to_string_lossy().into_owned());
    let mut args: Vec<&str> = vec!["admin", "apply", "--registry", registry_text.as_str()];
    if let Some(ref keys_text) = keys_text {
        args.extend(["--keys", keys_text.as_str()]);
    }
    if plan_only {
        args.push("--plan");
    }
    let mut envs: Vec<(&str, &str)> = Vec::new();
    if let Some(kek) = kek {
        envs.push(("AGW_KEK", kek));
    }
    let doc_text = serde_json::to_string(doc).expect("序列化变更文档");
    run_gateway_admin(&args, Some(&doc_text), &envs).await
}

pub fn change_doc(change_id: &str, ops: Vec<Value>) -> Value {
    json!({
        "change_id": change_id,
        "actor": "tester",
        "reason": "测试变更",
        "source_ip": "",
        "ops": ops,
    })
}

pub fn policy_value(allowed_origins: &[&str], overrides: Value) -> String {
    let mut object = json!({ "allowed_origins": allowed_origins });
    if let Value::Object(extra) = overrides {
        for (key, value) in extra {
            object.as_object_mut().expect("对象").insert(key, value);
        }
    }
    serde_json::to_string(&object).expect("策略 JSON")
}

pub struct MigratedStores {
    pub dir: TempDir,
    pub registry: PathBuf,
    pub keys: PathBuf,
    pub usage: PathBuf,
    pub outcome: CommandOutcome,
}

/// 造三个「只有核心列」的老库并跑一次 `admin migrate`，返回最新结构的三库路径。
pub async fn migrate_legacy_stores(tag: &str) -> MigratedStores {
    let dir = TempDir::new(tag);
    let registry = dir.path.join("registry.db");
    let keys = dir.path.join("keys.db");
    let usage = dir.path.join("usage.db");
    exec_sql(
        &registry,
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL);
         CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER);
         INSERT INTO providers VALUES ('legacy', 'Legacy', 'DEEPSEEK_API_KEY', 1);
         INSERT INTO endpoints VALUES ('legacy-e1', 'legacy', 'legacy-model', 'anthropic_messages', 'legacy-model', 'https://api.example.com', 'chat', 1, 1, NULL, NULL, NULL);",
    )
    .await;
    exec_sql(
        &keys,
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL);
         CREATE TABLE subjects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, org_id TEXT NOT NULL, enabled INTEGER NOT NULL);
         CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL);
         INSERT INTO organizations VALUES ('o1', 't1', 'internal', 1);
         INSERT INTO subjects VALUES ('u1', 't1', 'person', 'o1', 1);",
    )
    .await;
    std::fs::File::create(&usage).expect("建空用量库");
    let backups = dir.path.join("backups");
    let registry_text = registry.to_string_lossy().into_owned();
    let keys_text = keys.to_string_lossy().into_owned();
    let usage_text = usage.to_string_lossy().into_owned();
    let backups_text = backups.to_string_lossy().into_owned();
    let outcome = run_gateway_admin(
        &[
            "admin",
            "migrate",
            "--registry",
            &registry_text,
            "--keys",
            &keys_text,
            "--usage",
            &usage_text,
            "--backup-dir",
            &backups_text,
        ],
        None,
        &[],
    )
    .await;
    MigratedStores {
        dir,
        registry,
        keys,
        usage,
        outcome,
    }
}

pub fn store_version(report: &Value, store: &str) -> Option<i64> {
    report
        .get("stores")?
        .as_array()?
        .iter()
        .find(|item| item.get("store") == Some(&json!(store)))
        .and_then(|item| item.get("after_version"))
        .and_then(Value::as_i64)
}

/// 在迁移后的登记库里登记接入方与一个对话接入点；返回库里的 `endpoints` 是否有
/// `mcp_bridge_enabled` 列（#349 的版本 12 引入）。
pub async fn seed_endpoint(
    registry: &Path,
    endpoint_id: &str,
    model: &str,
    upstream_base: &str,
    bridge_enabled: bool,
) -> bool {
    let has_bridge_column = column_names(registry, "endpoints")
        .await
        .iter()
        .any(|name| name == "mcp_bridge_enabled");
    exec_sql(
        registry,
        "DELETE FROM endpoints; DELETE FROM providers;
         INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('p1', 'Provider One', 'DEEPSEEK_API_KEY', 1);",
    )
    .await;
    if has_bridge_column {
        exec_sql(
            registry,
            &format!(
                "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled, mcp_bridge_enabled) \
                 VALUES ('{endpoint_id}', 'p1', '{model}', 'openai_chat', 'upstream-model', '{upstream_base}', 'chat', 10, 1, {})",
                i64::from(bridge_enabled)
            ),
        )
        .await;
    } else {
        exec_sql(
            registry,
            &format!(
                "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) \
                 VALUES ('{endpoint_id}', 'p1', '{model}', 'openai_chat', 'upstream-model', '{upstream_base}', 'chat', 10, 1)"
            ),
        )
        .await;
    }
    has_bridge_column
}

pub async fn set_setting(registry: &Path, key: &str, value: &str) {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(registry))
        .await
        .expect("打开登记库写 settings");
    sqlx::query(
        "INSERT INTO settings (key, value) VALUES (?1, ?2) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
    )
    .bind(key)
    .bind(value)
    .execute(&pool)
    .await
    .expect("写 settings");
    pool.close().await;
}

pub const KEK_FOR_TEST: &str = "abababababababababababababababababababababababababababababababab";

pub struct HarnessOptions {
    pub upstream_base: String,
    pub policy: Option<String>,
    pub kek: Option<String>,
    /// 虚拟 Key 明文；给定时网关走 key 库与用量事件。
    pub virtual_key: Option<String>,
    pub usage_sqlite: bool,
    pub extra_env: Vec<(String, String)>,
}

impl HarnessOptions {
    pub fn new(upstream_base: String) -> Self {
        Self {
            upstream_base,
            policy: None,
            kek: None,
            virtual_key: None,
            usage_sqlite: false,
            extra_env: Vec::new(),
        }
    }
}

pub struct Harness {
    pub gw: TestGateway,
    pub dir: TempDir,
    pub admin_token: String,
    pub registry: PathBuf,
    pub keys: PathBuf,
    pub usage: PathBuf,
    pub bridge_column_present: bool,
    pub virtual_key: Option<String>,
    pub key_db: Option<crate::common::TempDb>,
}

impl Drop for Harness {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.gw.log_path);
    }
}

pub const MODEL: &str = "mcp-governance-group";
pub const SERVER: &str = "srv";

pub async fn spawn_harness(options: HarnessOptions, bridge_enabled: bool) -> Harness {
    let stores = migrate_legacy_stores("mcp-gov").await;
    assert_eq!(
        stores.outcome.code, 0,
        "admin migrate 应成功: code={} stderr={} report={}",
        stores.outcome.code, stores.outcome.stderr, stores.outcome.report
    );
    spawn_harness_from(stores, options, bridge_enabled).await
}

/// 用已经准备好的迁移库起网关；测试可在调用前补列/改结构以构造历史守卫场景。
pub async fn spawn_harness_from(
    stores: MigratedStores,
    options: HarnessOptions,
    bridge_enabled: bool,
) -> Harness {
    if let Some(policy) = &options.policy {
        set_setting(&stores.registry, "mcp.policy", policy).await;
    }
    let bridge_column_present = seed_endpoint(
        &stores.registry,
        "e1",
        MODEL,
        &options.upstream_base,
        bridge_enabled,
    )
    .await;
    let admin_token = random_token();
    let ca_path = Path::new(TLS_DIR).join("ca.crt");
    let registry_text = stores.registry.to_string_lossy().into_owned();
    let ca_text = ca_path.to_string_lossy().into_owned();
    let usage_text = stores.usage.to_string_lossy().into_owned();
    let mut env: Vec<(String, String)> = vec![
        ("GATEWAY_REGISTRY_SQLITE_PATH".into(), registry_text),
        ("GATEWAY_ADMIN_TOKEN".into(), admin_token.clone()),
        ("SSL_CERT_FILE".into(), ca_text),
    ];
    if let Some(kek) = &options.kek {
        env.push(("AGW_KEK".into(), kek.clone()));
    }
    let mut key_db = None;
    if let Some(key) = &options.virtual_key {
        let db = crate::common::build_key_db(
            key,
            &[
                "default_project_id",
                "default_application_id",
                "default_tool_id",
            ],
            None,
        )
        .await;
        env.push(("GATEWAY_KEYS_STORE".into(), "sqlite".into()));
        env.push((
            "GATEWAY_KEYS_SQLITE_PATH".into(),
            db.path.to_string_lossy().into_owned(),
        ));
        key_db = Some(db);
    }
    if options.usage_sqlite {
        env.push(("GATEWAY_USAGE_SINK".into(), "sqlite".into()));
        env.push(("GATEWAY_USAGE_SQLITE_PATH".into(), usage_text));
    }
    env.extend(options.extra_env);
    let env_refs: Vec<(&str, &str)> = env.iter().map(|(k, v)| (k.as_str(), v.as_str())).collect();
    let gw = spawn_gateway("http://127.0.0.1:1", &env_refs).await;
    Harness {
        gw,
        dir: stores.dir,
        admin_token,
        registry: stores.registry,
        keys: stores.keys,
        usage: stores.usage,
        bridge_column_present,
        virtual_key: options.virtual_key,
        key_db,
    }
}

pub fn mcp_request(model: &str, server_name: &str, url: &str, token: Option<&str>) -> Value {
    let mut server = json!({"type": "url", "name": server_name, "url": url});
    if let Some(token) = token {
        server["authorization_token"] = json!(token);
    }
    json!({
        "model": model,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "帮我处理一下"}],
        "mcp_servers": [server],
        "tools": [{"type": "mcp_toolset", "mcp_server_name": server_name}],
    })
}

pub async fn post_messages(
    gw: &TestGateway,
    token: &str,
    body: &Value,
) -> (u16, reqwest::header::HeaderMap, Vec<u8>) {
    post_messages_raw(
        gw,
        token,
        &serde_json::to_vec(body).expect("序列化请求"),
        &[],
    )
    .await
}

pub async fn post_messages_raw(
    gw: &TestGateway,
    token: &str,
    body: &[u8],
    headers: &[(&str, &str)],
) -> (u16, reqwest::header::HeaderMap, Vec<u8>) {
    let mut request = chat_client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {token}"))
        .header("content-type", "application/json");
    for (name, value) in headers {
        request = request.header(*name, *value);
    }
    let response = request
        .body(body.to_vec())
        .send()
        .await
        .expect("发送 /v1/messages");
    let status = response.status().as_u16();
    let response_headers = response.headers().clone();
    let bytes = response.bytes().await.expect("读取响应体").to_vec();
    (status, response_headers, bytes)
}

pub fn json_of(bytes: &[u8]) -> Value {
    serde_json::from_slice(bytes)
        .unwrap_or_else(|e| panic!("不是 JSON: {e}: {}", String::from_utf8_lossy(bytes)))
}

pub async fn get_admin_json(gw: &TestGateway, admin_token: &str, path: &str) -> (u16, Value) {
    let response = chat_client()
        .get(format!("{}{path}", gw.base))
        .header("authorization", format!("Bearer {admin_token}"))
        .send()
        .await
        .expect("发送管理接口请求");
    let status = response.status().as_u16();
    let body = response.json().await.unwrap_or(Value::Null);
    (status, body)
}

pub async fn post_admin_json(gw: &TestGateway, admin_token: &str, path: &str) -> (u16, Value) {
    let response = chat_client()
        .post(format!("{}{path}", gw.base))
        .header("authorization", format!("Bearer {admin_token}"))
        .send()
        .await
        .expect("发送管理接口 POST");
    let status = response.status().as_u16();
    let body = response.json().await.unwrap_or(Value::Null);
    (status, body)
}

pub async fn reload_gateway(gw: &TestGateway, admin_token: &str) -> (u16, Value) {
    post_admin_json(gw, admin_token, "/admin/reload").await
}

pub fn assert_error_envelope(
    status: u16,
    bytes: &[u8],
    expected_status: u16,
    expected_type: &str,
    expected_message: &str,
) -> String {
    let raw = String::from_utf8_lossy(bytes).to_string();
    assert_eq!(
        status, expected_status,
        "状态码应为 {expected_status}，实际 {status}，body={raw}"
    );
    let value: Value =
        serde_json::from_str(&raw).unwrap_or_else(|e| panic!("错误体不是 JSON: {e}: {raw}"));
    assert_eq!(value["type"], "error", "{raw}");
    assert_eq!(value["error"]["type"], expected_type, "{raw}");
    assert_eq!(value["error"]["message"], expected_message, "{raw}");
    assert_eq!(
        value.as_object().map(|o| o.len()),
        Some(2),
        "错误体顶层只允许 type/error: {raw}"
    );
    assert_eq!(
        value["error"].as_object().map(|o| o.len()),
        Some(2),
        "error 只允许 type/message: {raw}"
    );
    raw
}

pub fn assert_no_sentinels(text: &str, sentinels: &[&str], where_: &str) {
    for sentinel in sentinels {
        assert!(!text.contains(sentinel), "{where_} 不得泄露哨兵 {sentinel}");
    }
}

pub fn response_text(response: &Value) -> String {
    response
        .get("content")
        .and_then(Value::as_array)
        .map(|blocks| {
            blocks
                .iter()
                .filter(|block| block.get("type") == Some(&json!("text")))
                .filter_map(|block| block.get("text").and_then(Value::as_str))
                .collect::<Vec<_>>()
                .join("")
        })
        .unwrap_or_default()
}

#[derive(Clone, Debug)]
pub struct SseEvent {
    pub event: String,
    pub data: Value,
}

pub fn parse_anthropic_sse(body: &str) -> Vec<SseEvent> {
    body.split("\n\n")
        .filter_map(|block| {
            let mut event = None;
            let mut data_lines = Vec::new();
            for line in block.lines() {
                if let Some(value) = line.strip_prefix("event:") {
                    event = Some(value.trim().to_string());
                } else if let Some(value) = line.strip_prefix("data:") {
                    data_lines.push(value.trim_start().to_string());
                }
            }
            if event.is_none() && data_lines.is_empty() {
                return None;
            }
            let data = serde_json::from_str::<Value>(&data_lines.join("\n")).unwrap_or(Value::Null);
            Some(SseEvent {
                event: event.unwrap_or_default(),
                data,
            })
        })
        .collect()
}

// ─── 假 OpenAI Chat 上游 ─────────────────────────────────────────────────────

#[derive(Clone, Debug)]
pub struct FakeReply {
    pub status: u16,
    pub content_type: String,
    pub body: Vec<u8>,
}

impl FakeReply {
    pub fn json(value: Value) -> Self {
        Self {
            status: 200,
            content_type: "application/json".to_string(),
            body: serde_json::to_vec(&value).expect("reply json"),
        }
    }

    pub fn chat_text(text: &str) -> Self {
        Self::json(chat_completion_content(text))
    }

    pub fn chat_tool_calls(calls: &[(&str, &str, &str)]) -> Self {
        Self::json(chat_completion_tool_calls(calls))
    }

    pub fn sse(body: impl Into<String>) -> Self {
        Self {
            status: 200,
            content_type: "text/event-stream".to_string(),
            body: body.into().into_bytes(),
        }
    }
}

fn usage_json() -> Value {
    json!({
        "prompt_tokens": 10,
        "completion_tokens": 4,
        "total_tokens": 14
    })
}

pub fn chat_completion_content(content: &str) -> Value {
    json!({
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 1,
        "model": "upstream-model",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": content},
            "finish_reason": "stop"
        }],
        "usage": usage_json()
    })
}

pub fn chat_completion_tool_calls(calls: &[(&str, &str, &str)]) -> Value {
    let tool_calls: Vec<Value> = calls
        .iter()
        .map(|(id, name, arguments)| {
            json!({
                "id": id,
                "type": "function",
                "function": {"name": name, "arguments": arguments}
            })
        })
        .collect();
    json!({
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 1,
        "model": "upstream-model",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": null, "tool_calls": tool_calls},
            "finish_reason": "tool_calls"
        }],
        "usage": usage_json()
    })
}

pub fn sse_chat_tool_calls(calls: &[(&str, &str, &str)]) -> String {
    let mut out = String::new();
    for (index, (id, name, arguments)) in calls.iter().enumerate() {
        let tool_call = json!({
            "index": index,
            "id": id,
            "type": "function",
            "function": {"name": name, "arguments": arguments}
        });
        let delta = if index == 0 {
            json!({"role": "assistant", "tool_calls": [tool_call]})
        } else {
            json!({"tool_calls": [tool_call]})
        };
        out.push_str(&format!(
            "data: {}\n\n",
            json!({
                "id": "chatcmpl-1",
                "model": "upstream-model",
                "choices": [{"index": 0, "delta": delta}]
            })
        ));
    }
    out.push_str(&format!(
        "data: {}\n\n",
        json!({
            "id": "chatcmpl-1",
            "model": "upstream-model",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
            "usage": usage_json()
        })
    ));
    out.push_str("data: [DONE]\n\n");
    out
}

#[derive(Clone)]
pub struct UpstreamRecord {
    pub path: String,
    pub headers: Vec<(String, String)>,
    pub body: Vec<u8>,
}

impl UpstreamRecord {
    pub fn body_json(&self) -> Value {
        json_of(&self.body)
    }

    pub fn header(&self, name: &str) -> Option<&str> {
        let needle = name.to_ascii_lowercase();
        self.headers
            .iter()
            .find(|(key, _)| *key == needle)
            .map(|(_, value)| value.as_str())
    }

    pub fn raw_text(&self) -> String {
        format!(
            "{}\n{}",
            self.headers
                .iter()
                .map(|(k, v)| format!("{k}: {v}"))
                .collect::<Vec<_>>()
                .join("\n"),
            String::from_utf8_lossy(&self.body)
        )
    }
}

struct UpstreamState {
    replies: Mutex<VecDeque<FakeReply>>,
    requests: Mutex<Vec<UpstreamRecord>>,
}

pub struct FakeUpstream {
    pub addr: SocketAddr,
    state: Arc<UpstreamState>,
    handle: JoinHandle<()>,
}

impl Drop for FakeUpstream {
    fn drop(&mut self) {
        self.handle.abort();
    }
}

impl FakeUpstream {
    pub async fn start(replies: Vec<FakeReply>) -> Self {
        let state = Arc::new(UpstreamState {
            replies: Mutex::new(replies.into()),
            requests: Mutex::new(Vec::new()),
        });
        let app = Router::new()
            .fallback(any(upstream_handler))
            .with_state(state.clone());
        let listener = TcpListener::bind("127.0.0.1:0").await.expect("绑定假上游");
        let addr = listener.local_addr().expect("假上游地址");
        let handle = tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });
        Self {
            addr,
            state,
            handle,
        }
    }

    pub fn base(&self) -> String {
        format!("http://{}", self.addr)
    }

    pub fn port(&self) -> u16 {
        self.addr.port()
    }

    pub fn requests(&self) -> Vec<UpstreamRecord> {
        self.state.requests.lock().expect("请求记录锁").clone()
    }

    pub fn request_count(&self) -> usize {
        self.state.requests.lock().expect("请求记录锁").len()
    }
}

async fn upstream_handler(State(state): State<Arc<UpstreamState>>, req: Request) -> Response<Body> {
    let path = req.uri().path().to_string();
    let headers: Vec<(String, String)> = req
        .headers()
        .iter()
        .map(|(name, value)| {
            (
                name.as_str().to_string(),
                value.to_str().unwrap_or_default().to_string(),
            )
        })
        .collect();
    let body = to_bytes(req.into_body(), usize::MAX)
        .await
        .unwrap_or_default()
        .to_vec();
    state
        .requests
        .lock()
        .expect("请求记录锁")
        .push(UpstreamRecord {
            path,
            headers,
            body,
        });
    let reply = state
        .replies
        .lock()
        .expect("响应脚本锁")
        .pop_front()
        .unwrap_or_else(|| FakeReply {
            status: 500,
            content_type: "application/json".to_string(),
            body: br#"{"error":{"message":"upstream script exhausted","type":"api_error"}}"#
                .to_vec(),
        });
    Response::builder()
        .status(reply.status)
        .header("content-type", reply.content_type.as_str())
        .body(Body::from(reply.body))
        .expect("构造假上游响应")
}

// ─── 可控 HTTPS 假 MCP（Python 标准库 TLS 服务）──────────────────────────────

pub struct FakeMcp {
    pub dir: TempDir,
    pub port: u16,
    child: Child,
    log_path: PathBuf,
    stderr_path: PathBuf,
}

impl Drop for FakeMcp {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

impl FakeMcp {
    pub async fn start(config: Value) -> Self {
        if !std::path::Path::new(TLS_DIR).join("fake_mcp.py").exists() {
            panic!("缺少假 MCP 脚本 {TLS_DIR}/fake_mcp.py");
        }
        let dir = TempDir::new("mcp-fake");
        let config_path = dir.path.join("config.json");
        let log_path = dir.path.join("mcp.log");
        let port_path = dir.path.join("port");
        let stderr_path = dir.path.join("stderr.log");
        std::fs::write(
            &config_path,
            serde_json::to_vec(&config).expect("配置 JSON"),
        )
        .expect("写假 MCP 配置");
        let stderr = std::fs::File::create(&stderr_path).expect("假 MCP stderr");
        let child = std::process::Command::new("python3")
            .arg(Path::new(TLS_DIR).join("fake_mcp.py"))
            .args([
                "--cert",
                &Path::new(TLS_DIR).join("server.crt").to_string_lossy(),
                "--key",
                &Path::new(TLS_DIR).join("server.key.b64").to_string_lossy(),
                "--config",
                &config_path.to_string_lossy(),
                "--log",
                &log_path.to_string_lossy(),
                "--port-file",
                &port_path.to_string_lossy(),
            ])
            .stdout(Stdio::null())
            .stderr(Stdio::from(stderr))
            .spawn()
            .expect("启动假 MCP 服务器");
        let mut fake = Self {
            dir,
            port: 0,
            child,
            log_path,
            stderr_path,
        };
        let deadline = Instant::now() + Duration::from_secs(10);
        loop {
            if let Ok(text) = std::fs::read_to_string(&port_path) {
                if let Ok(port) = text.trim().parse::<u16>() {
                    fake.port = port;
                    return fake;
                }
            }
            if let Ok(Some(status)) = fake.child.try_wait() {
                let err = std::fs::read_to_string(&fake.stderr_path).unwrap_or_default();
                panic!("假 MCP 提前退出 {status}: {err}");
            }
            if Instant::now() > deadline {
                let err = std::fs::read_to_string(&fake.stderr_path).unwrap_or_default();
                panic!("假 MCP 未在超时内就绪: {err}");
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
    }

    pub fn url(&self) -> String {
        format!("https://127.0.0.1:{}/mcp", self.port)
    }

    pub fn origin(&self) -> String {
        format!("127.0.0.1:{}", self.port)
    }

    pub fn entries(&self) -> Vec<Value> {
        std::fs::read_to_string(&self.log_path)
            .unwrap_or_default()
            .lines()
            .filter_map(|line| serde_json::from_str::<Value>(line).ok())
            .collect()
    }

    pub fn connections(&self) -> usize {
        self.entries()
            .iter()
            .filter(|entry| entry.get("event") == Some(&json!("connect")))
            .count()
    }

    pub fn requests(&self) -> Vec<Value> {
        self.entries()
            .into_iter()
            .filter(|entry| entry.get("event") == Some(&json!("request")))
            .collect()
    }

    pub fn methods(&self) -> Vec<String> {
        self.requests()
            .into_iter()
            .filter_map(|entry| {
                entry
                    .get("method")
                    .and_then(Value::as_str)
                    .map(str::to_string)
            })
            .collect()
    }

    pub fn tool_calls(&self) -> Vec<Value> {
        self.requests()
            .into_iter()
            .filter(|entry| entry.get("method") == Some(&json!("tools/call")))
            .collect()
    }
}

// ─── 只计数/挂起的原始 TCP 对端 ──────────────────────────────────────────────

pub struct TcpPeer {
    pub addr: SocketAddr,
    connections: Arc<AtomicUsize>,
    sockets: Arc<Mutex<Vec<TcpStream>>>,
    handle: JoinHandle<()>,
}

impl Drop for TcpPeer {
    fn drop(&mut self) {
        self.handle.abort();
        self.sockets.lock().expect("挂起套接字锁").clear();
    }
}

impl TcpPeer {
    pub fn origin(&self) -> String {
        format!("127.0.0.1:{}", self.addr.port())
    }

    pub fn url(&self) -> String {
        format!("https://127.0.0.1:{}/mcp", self.addr.port())
    }

    pub fn connections(&self) -> usize {
        self.connections.load(Ordering::SeqCst)
    }

    async fn start_with(hold: bool) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("绑定原始 TCP 对端");
        let addr = listener.local_addr().expect("地址");
        let connections = Arc::new(AtomicUsize::new(0));
        let sockets = Arc::new(Mutex::new(Vec::new()));
        let accept_connections = connections.clone();
        let accept_sockets = sockets.clone();
        let handle = tokio::spawn(async move {
            loop {
                let Ok((mut tcp, _)) = listener.accept().await else {
                    break;
                };
                accept_connections.fetch_add(1, Ordering::SeqCst);
                if hold {
                    accept_sockets.lock().expect("挂起套接字锁").push(tcp);
                } else {
                    let _ = tcp.shutdown().await;
                }
            }
        });
        Self {
            addr,
            connections,
            sockets,
            handle,
        }
    }

    /// 接受后立即关闭：制造确定的连接/TLS 握手失败，不依赖证书信任。
    pub async fn dropping() -> Self {
        Self::start_with(false).await
    }

    /// 接受后保持连接不响应：制造 TLS 握手挂起，用于验证总超时。
    pub async fn hanging() -> Self {
        Self::start_with(true).await
    }

    /// 代理记录器：有连接进来就计数并关掉，用于验证环境代理未被使用。
    pub async fn proxy_recorder() -> Self {
        Self::start_with(false).await
    }
}

/// 确保用量库有 #352 新列与明细表（历史守卫用例在当前分支上也能构造基线）。
pub async fn ensure_usage_mcp_schema(usage: &Path) {
    let columns = column_names(usage, "usage_events").await;
    if !columns.iter().any(|name| name == "mcp_tool_calls") {
        exec_sql(
            usage,
            "ALTER TABLE usage_events ADD COLUMN mcp_tool_calls INTEGER",
        )
        .await;
    }
    if !columns.iter().any(|name| name == "mcp_rounds") {
        exec_sql(
            usage,
            "ALTER TABLE usage_events ADD COLUMN mcp_rounds INTEGER",
        )
        .await;
    }
    exec_sql(
        usage,
        "CREATE TABLE IF NOT EXISTS mcp_tool_calls (
           request_id TEXT NOT NULL,
           call_index INTEGER NOT NULL,
           round INTEGER NOT NULL,
           server_name TEXT NOT NULL,
           tool_name TEXT NOT NULL,
           outcome TEXT NOT NULL,
           duration_ms INTEGER NOT NULL,
           PRIMARY KEY (request_id, call_index)
         )",
    )
    .await;
}

/// 等用量事件落库（旁路异步队列）；返回当前全部事件行。
pub async fn wait_usage_events(usage: &Path, min_rows: usize) -> Vec<Value> {
    let deadline = Instant::now() + Duration::from_secs(8);
    loop {
        let rows = table_rows_json(usage, "usage_events").await;
        if rows.len() >= min_rows || Instant::now() > deadline {
            return rows;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
}

pub async fn wait_usage_request_row(usage: &Path, request_id: &str) -> bool {
    let safe = request_id.replace('\'', "");
    let deadline = Instant::now() + Duration::from_secs(8);
    loop {
        let count = scalar_i64(
            usage,
            &format!("SELECT COUNT(*) FROM usage_events WHERE request_id = '{safe}'"),
        )
        .await
        .unwrap_or(0);
        if count > 0 {
            return true;
        }
        if Instant::now() > deadline {
            return false;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
}

pub async fn wait_for_condition<F>(timeout: Duration, mut check: F) -> bool
where
    F: FnMut() -> bool,
{
    let deadline = Instant::now() + timeout;
    loop {
        if check() {
            return true;
        }
        if Instant::now() > deadline {
            return false;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
}

/// 读一个原始 HTTP 连接上收到的字节（代理记录用，目前只需计数）。
pub async fn drain_bytes(stream: &mut TcpStream) -> Vec<u8> {
    let mut buf = [0_u8; 1024];
    let n = tokio::time::timeout(Duration::from_millis(200), stream.read(&mut buf))
        .await
        .ok()
        .and_then(|r| r.ok())
        .unwrap_or(0);
    buf[..n].to_vec()
}
