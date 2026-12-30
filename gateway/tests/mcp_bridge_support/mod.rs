//! #349 MCP 桥接测试夹具：可控 OpenAI Chat / 原生 Anthropic 假上游、
//! 可控 HTTPS 假 MCP 服务器、只记连接的明文 HTTP 假 MCP 服务器，以及带临时登记库的网关子进程。
//!
//! HTTPS 假 MCP 服务器用仓库内测试证书（`tests/fixtures/mcp_tls/`）：测试根证书经
//! `SSL_CERT_FILE` 交给网关子进程；服务端证书 SAN 含 `IP:127.0.0.1` 与 `localhost`。
#![allow(dead_code)]

use std::{
    collections::{HashMap, VecDeque},
    net::SocketAddr,
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc, Mutex,
    },
    time::{Duration, Instant},
};

use crate::common::{chat_client, random_token, read_log, spawn_gateway, TestGateway};
use axum::{
    body::{to_bytes, Body},
    extract::{Request, State},
    http::Response,
    routing::any,
    Router,
};
use serde_json::{json, Value};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::TcpListener,
    task::JoinHandle,
};
use tokio_rustls::rustls::{
    self,
    pki_types::{CertificateDer, PrivateKeyDer, PrivatePkcs8KeyDer},
};
use tokio_rustls::TlsAcceptor;

// ─── 临时目录与登记库 ────────────────────────────────────────────────────────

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

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum BridgeSchema {
    /// 老库：`endpoints` 没有 `mcp_bridge_enabled` 列（按默认关闭读取）。
    Absent,
    /// 新库：`endpoints` 带 `mcp_bridge_enabled INTEGER NOT NULL DEFAULT 0`。
    Present,
}

#[derive(Clone, Debug)]
pub struct EndpointSeed {
    pub id: &'static str,
    pub provider: &'static str,
    pub model_name: &'static str,
    pub native_format: &'static str,
    pub upstream_model: &'static str,
    pub base_url: String,
    pub priority: i64,
    pub enabled: bool,
    pub mcp_bridge_enabled: bool,
}

impl EndpointSeed {
    pub fn chat(id: &'static str, model_name: &'static str, base_url: String) -> Self {
        Self {
            id,
            provider: "p1",
            model_name,
            native_format: "openai_chat",
            upstream_model: "upstream-model",
            base_url,
            priority: 10,
            enabled: true,
            mcp_bridge_enabled: false,
        }
    }

    pub fn native(id: &'static str, model_name: &'static str, base_url: String) -> Self {
        Self {
            id,
            provider: "p1",
            model_name,
            native_format: "anthropic_messages",
            upstream_model: "upstream-model",
            base_url,
            priority: 10,
            enabled: true,
            mcp_bridge_enabled: false,
        }
    }

    pub fn bridge(mut self) -> Self {
        self.mcp_bridge_enabled = true;
        self
    }

    pub fn priority(mut self, priority: i64) -> Self {
        self.priority = priority;
        self
    }

    pub fn base_url(mut self, base_url: String) -> Self {
        self.base_url = base_url;
        self
    }
}

pub async fn build_registry_db(path: &Path, seeds: &[EndpointSeed], schema: BridgeSchema) {
    use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(path)
                .create_if_missing(true),
        )
        .await
        .expect("打开临时登记库");
    sqlx::query(
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL)",
    )
    .execute(&pool)
    .await
    .expect("建 providers 表");
    let endpoint_ddl = match schema {
        BridgeSchema::Absent => {
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER)"
        }
        BridgeSchema::Present => {
            "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER, mcp_bridge_enabled INTEGER NOT NULL DEFAULT 0)"
        }
    };
    sqlx::query(endpoint_ddl)
        .execute(&pool)
        .await
        .expect("建 endpoints 表");
    sqlx::query("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        .execute(&pool)
        .await
        .expect("建 settings 表");
    sqlx::query(
        "INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('p1', 'Provider One', 'DEEPSEEK_API_KEY', 1)",
    )
    .execute(&pool)
    .await
    .expect("插入接入方");
    for seed in seeds {
        match schema {
            BridgeSchema::Absent => {
                sqlx::query(
                    "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES (?1,?2,?3,?4,?5,?6,'chat',?7,?8)",
                )
                .bind(seed.id)
                .bind(seed.provider)
                .bind(seed.model_name)
                .bind(seed.native_format)
                .bind(seed.upstream_model)
                .bind(&seed.base_url)
                .bind(seed.priority)
                .bind(seed.enabled as i64)
                .execute(&pool)
                .await
                .expect("插入接入点");
            }
            BridgeSchema::Present => {
                sqlx::query(
                    "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled, mcp_bridge_enabled) VALUES (?1,?2,?3,?4,?5,?6,'chat',?7,?8,?9)",
                )
                .bind(seed.id)
                .bind(seed.provider)
                .bind(seed.model_name)
                .bind(seed.native_format)
                .bind(seed.upstream_model)
                .bind(&seed.base_url)
                .bind(seed.priority)
                .bind(seed.enabled as i64)
                .bind(seed.mcp_bridge_enabled as i64)
                .execute(&pool)
                .await
                .expect("插入接入点");
            }
        }
    }
    pool.close().await;
}

pub struct GatewayHarness {
    pub gw: TestGateway,
    pub dir: TempDir,
    pub admin_token: String,
    pub db_path: PathBuf,
}

impl Drop for GatewayHarness {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.gw.log_path);
    }
}

/// #352：测试进程内已启动的假 MCP 来源，供 #349 回归夹具配置 `mcp.policy` 白名单。
static TEST_ORIGINS: Mutex<Option<Vec<String>>> = Mutex::new(None);

/// #352：把来源登记到测试白名单（假 MCP 启动时与原始 TCP 假服务器显式登记）。
pub fn allow_test_origin(origin: &str) {
    let mut guard = TEST_ORIGINS.lock().expect("测试来源白名单锁");
    let list = guard.get_or_insert_with(Vec::new);
    if !list.iter().any(|item| item == origin) {
        list.push(origin.to_string());
    }
}

fn test_allowed_origins() -> Vec<String> {
    TEST_ORIGINS
        .lock()
        .expect("测试来源白名单锁")
        .clone()
        .unwrap_or_default()
}

pub async fn spawn_harness(seeds: &[EndpointSeed], schema: BridgeSchema) -> GatewayHarness {
    let dir = TempDir::new("mcp-bridge-349");
    let db_path = dir.path.join("registry.db");
    build_registry_db(&db_path, seeds, schema).await;
    // #352：缺省策略失败关闭；#349 回归把本进程已启动的假 MCP 来源写入允许列表。
    let policy = serde_json::json!({"allowed_origins": test_allowed_origins()}).to_string();
    set_setting(&db_path, "mcp.policy", &policy).await;
    let admin_token = random_token();
    let ca_path = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/mcp_tls/ca.crt");
    let db_text = db_path.to_string_lossy().into_owned();
    let ca_text = ca_path.to_string_lossy().into_owned();
    let env = [
        ("GATEWAY_REGISTRY_SQLITE_PATH", db_text.as_str()),
        ("GATEWAY_ADMIN_TOKEN", admin_token.as_str()),
        // 测试根证书：HTTPS 假 MCP 服务器由它签发（Linux 由 rustls-native-certs 读取，
        // macOS 平台验证器不读该变量，MCP 客户端需在设置时把该文件作为额外信任根）。
        ("SSL_CERT_FILE", ca_text.as_str()),
    ];
    let gw = spawn_gateway("http://127.0.0.1:1", &env).await;
    GatewayHarness {
        gw,
        dir,
        admin_token,
        db_path,
    }
}

pub async fn set_bridge_enabled(db_path: &Path, endpoint_id: &str, enabled: bool) {
    use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(db_path))
        .await
        .expect("打开登记库写开关");
    sqlx::query("UPDATE endpoints SET mcp_bridge_enabled = ?1 WHERE id = ?2")
        .bind(i64::from(enabled))
        .bind(endpoint_id)
        .execute(&pool)
        .await
        .expect("更新 mcp_bridge_enabled");
    pool.close().await;
}

pub async fn set_setting(db_path: &Path, key: &str, value: &str) {
    use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(db_path))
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

pub async fn get_snapshot(gw: &TestGateway, admin_token: &str) -> Value {
    let resp = chat_client()
        .get(format!("{}/admin/snapshot", gw.base))
        .header("authorization", format!("Bearer {admin_token}"))
        .send()
        .await
        .expect("发送 snapshot 请求");
    let status = resp.status().as_u16();
    let body: Value = resp.json().await.expect("snapshot 响应是 JSON");
    assert_eq!(status, 200, "snapshot 应成功: {body}");
    body
}

pub async fn reload_gateway(gw: &TestGateway, admin_token: &str) -> Value {
    let resp = chat_client()
        .post(format!("{}/admin/reload", gw.base))
        .header("authorization", format!("Bearer {admin_token}"))
        .send()
        .await
        .expect("发送 reload 请求");
    let status = resp.status().as_u16();
    let body: Value = resp.json().await.expect("reload 响应是 JSON");
    assert_eq!(status, 200, "reload 应成功: {body}");
    body
}

// ─── 客户端请求辅助 ──────────────────────────────────────────────────────────

pub async fn post_messages(
    gw: &TestGateway,
    body: &Value,
) -> (u16, reqwest::header::HeaderMap, Vec<u8>) {
    post_messages_raw(gw, &serde_json::to_vec(body).expect("请求体序列化"), &[]).await
}

pub async fn post_messages_raw(
    gw: &TestGateway,
    body: &[u8],
    headers: &[(&str, &str)],
) -> (u16, reqwest::header::HeaderMap, Vec<u8>) {
    let mut req = chat_client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("content-type", "application/json");
    for (name, value) in headers {
        req = req.header(*name, *value);
    }
    let resp = req
        .body(body.to_vec())
        .send()
        .await
        .expect("发送 /v1/messages");
    let status = resp.status().as_u16();
    let resp_headers = resp.headers().clone();
    let bytes = resp.bytes().await.expect("读取响应体").to_vec();
    (status, resp_headers, bytes)
}

pub fn json_of(bytes: &[u8]) -> Value {
    serde_json::from_slice(bytes).unwrap_or_else(|e| {
        panic!(
            "响应/请求体不是 JSON: {e}: {}",
            String::from_utf8_lossy(bytes)
        )
    })
}

/// 一次请求带上 MCP 服务器声明与工具集（最小形态，默认全启用）。
pub fn mcp_request(
    model: &str,
    server_name: &str,
    url: &str,
    toolset_configs: Value,
    default_enabled: Option<bool>,
) -> Value {
    let mut toolset = json!({
        "type": "mcp_toolset",
        "mcp_server_name": server_name,
        "configs": toolset_configs,
    });
    if let Some(enabled) = default_enabled {
        toolset["default_config"] = json!({"enabled": enabled});
    }
    json!({
        "model": model,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "帮我处理一下"}],
        "mcp_servers": [{"type": "url", "name": server_name, "url": url}],
        "tools": [toolset],
    })
}

// ─── 日志诊断 ────────────────────────────────────────────────────────────────

#[derive(Clone, Debug)]
pub struct DiagnosticEntry {
    pub code: String,
    pub path: String,
}

/// 等日志落盘后读出完整日志与全部带 `code`/`path` 的诊断行（不绑定具体 `message` 名字）。
pub async fn log_and_diagnostics(gw: &TestGateway) -> (String, Vec<DiagnosticEntry>) {
    tokio::time::sleep(Duration::from_millis(300)).await;
    let log = read_log(gw).await;
    let entries = log
        .lines()
        .filter_map(|line| serde_json::from_str::<Value>(line).ok())
        .filter_map(|value| {
            let fields = value.get("fields")?;
            let code = fields.get("code")?.as_str()?.to_string();
            let path = fields.get("path")?.as_str()?.to_string();
            Some(DiagnosticEntry { code, path })
        })
        .collect();
    (log, entries)
}

pub fn has_nontext_content_diagnostic(entries: &[DiagnosticEntry], content_index: usize) -> bool {
    let needle = format!("content[{content_index}]");
    entries.iter().any(|entry| {
        entry.path.contains(&needle)
            || (entry.path.contains("content")
                && entry.path.contains(&format!("[{content_index}]"))
                && (entry.code.contains("ignored") || entry.code.contains("dropped")))
    })
}

// ─── 假上游（OpenAI Chat 与原生 Anthropic 共用）─────────────────────────────

#[derive(Clone, Debug)]
pub struct UpstreamReply {
    pub status: u16,
    pub content_type: String,
    pub headers: Vec<(String, String)>,
    pub body: Vec<u8>,
}

impl UpstreamReply {
    pub fn raw_json(status: u16, body: impl Into<String>) -> Self {
        Self {
            status,
            content_type: "application/json".to_string(),
            headers: Vec::new(),
            body: body.into().into_bytes(),
        }
    }

    pub fn chat_text(text: &str) -> Self {
        Self::json(chat_completion_content(text))
    }

    pub fn chat_tool_calls(calls: &[(&str, &str, &str)]) -> Self {
        Self::json(chat_completion_tool_calls(calls))
    }

    pub fn json(value: Value) -> Self {
        Self {
            status: 200,
            content_type: "application/json".to_string(),
            headers: Vec::new(),
            body: serde_json::to_vec(&value).expect("reply json"),
        }
    }

    pub fn sse(body: impl Into<String>) -> Self {
        Self {
            status: 200,
            content_type: "text/event-stream".to_string(),
            headers: Vec::new(),
            body: body.into().into_bytes(),
        }
    }

    pub fn anthropic(body: &str) -> Self {
        Self {
            status: 200,
            content_type: "application/json".to_string(),
            headers: Vec::new(),
            body: body.as_bytes().to_vec(),
        }
    }

    pub fn with_header(mut self, name: &str, value: &str) -> Self {
        self.headers.push((name.to_string(), value.to_string()));
        self
    }
}

pub fn usage_json() -> Value {
    json!({
        "prompt_tokens": 10,
        "completion_tokens": 4,
        "total_tokens": 14,
        "prompt_tokens_details": {"cached_tokens": 2}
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

pub fn sse_chat_text(deltas: &[&str]) -> String {
    let mut out = String::new();
    for (index, delta) in deltas.iter().enumerate() {
        let mut d = json!({"content": delta});
        if index == 0 {
            d["role"] = json!("assistant");
        }
        out.push_str(&format!(
            "data: {}\n\n",
            json!({
                "id": "chatcmpl-1",
                "model": "upstream-model",
                "choices": [{"index": 0, "delta": d}]
            })
        ));
    }
    out.push_str(&format!(
        "data: {}\n\n",
        json!({
            "id": "chatcmpl-1",
            "model": "upstream-model",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": usage_json()
        })
    ));
    out.push_str("data: [DONE]\n\n");
    out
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

#[derive(Clone, Debug)]
pub struct UpstreamRequestRecord {
    pub method: String,
    pub path: String,
    pub headers: Vec<(String, String)>,
    pub body: Vec<u8>,
}

impl UpstreamRequestRecord {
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

    pub fn header_names(&self) -> Vec<&str> {
        self.headers.iter().map(|(key, _)| key.as_str()).collect()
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
    replies: Mutex<VecDeque<UpstreamReply>>,
    requests: Mutex<Vec<UpstreamRequestRecord>>,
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
    pub async fn start(replies: Vec<UpstreamReply>) -> Self {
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

    pub fn requests(&self) -> Vec<UpstreamRequestRecord> {
        self.state.requests.lock().expect("请求记录锁").clone()
    }

    pub fn request_count(&self) -> usize {
        self.state.requests.lock().expect("请求记录锁").len()
    }

    pub fn push_reply(&self, reply: UpstreamReply) {
        self.state
            .replies
            .lock()
            .expect("响应脚本锁")
            .push_back(reply);
    }
}

async fn upstream_handler(State(state): State<Arc<UpstreamState>>, req: Request) -> Response<Body> {
    let method = req.method().to_string();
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
        .push(UpstreamRequestRecord {
            method,
            path,
            headers,
            body,
        });
    let reply = state
        .replies
        .lock()
        .expect("响应脚本锁")
        .pop_front()
        .unwrap_or_else(|| {
            UpstreamReply::raw_json(
                500,
                r#"{"error":{"message":"upstream script exhausted","type":"api_error","param":null,"code":null}}"#,
            )
        });
    let mut builder = Response::builder()
        .status(reply.status)
        .header("content-type", reply.content_type.as_str());
    for (name, value) in &reply.headers {
        builder = builder.header(name.as_str(), value.as_str());
    }
    builder
        .body(Body::from(reply.body))
        .expect("构造假上游响应")
}

// ─── 可控 HTTPS 假 MCP 服务器 ────────────────────────────────────────────────

#[derive(Clone, Debug)]
pub struct FakeTool {
    pub name: String,
    pub description: String,
    pub input_schema: Value,
}

impl FakeTool {
    pub fn new(
        name: impl Into<String>,
        description: impl Into<String>,
        input_schema: Value,
    ) -> Self {
        Self {
            name: name.into(),
            description: description.into(),
            input_schema,
        }
    }
}

#[derive(Clone, Debug)]
pub enum ToolCallReply {
    Content(Vec<Value>),
    IsError(Vec<Value>),
    RpcError { code: i64, message: String },
    HttpStatus { status: u16, body: String },
}

#[derive(Clone)]
pub struct FakeMcpConfig {
    pub tools: Vec<FakeTool>,
    /// 0 表示不分页。
    pub page_size: usize,
    /// 这些方法的 JSON-RPC 响应以 SSE（`text/event-stream`）返回。
    pub sse_methods: Vec<&'static str>,
    /// 所有请求直接返回该 HTTP 状态（模拟授权失败）。
    pub auth_status: Option<u16>,
    pub initialize_status: Option<u16>,
    pub tools_list_status: Option<u16>,
    pub tools_list_rpc_error: Option<(i64, String)>,
    pub tool_replies: HashMap<String, ToolCallReply>,
    pub session_id: String,
}

impl Default for FakeMcpConfig {
    fn default() -> Self {
        Self {
            tools: Vec::new(),
            page_size: 0,
            sse_methods: Vec::new(),
            auth_status: None,
            initialize_status: None,
            tools_list_status: None,
            tools_list_rpc_error: None,
            tool_replies: HashMap::new(),
            session_id: "fake-session-1".to_string(),
        }
    }
}

impl FakeMcpConfig {
    pub fn with_tools(tools: Vec<FakeTool>) -> Self {
        Self {
            tools,
            ..Self::default()
        }
    }

    pub fn tool_reply(mut self, tool: &str, reply: ToolCallReply) -> Self {
        self.tool_replies.insert(tool.to_string(), reply);
        self
    }
}

#[derive(Clone, Debug)]
pub struct McpRecordedRequest {
    pub method: Option<String>,
    pub rpc_id: Option<Value>,
    pub params: Option<Value>,
    pub headers: HashMap<String, String>,
    pub path: String,
    pub body: String,
    /// 请求到达相对时间，用于核对多服务器的声明顺序发现。
    pub received_at: Instant,
}

impl McpRecordedRequest {
    pub fn header(&self, name: &str) -> Option<&str> {
        self.headers
            .get(&name.to_ascii_lowercase())
            .map(String::as_str)
    }

    pub fn tool_name(&self) -> Option<&str> {
        self.params.as_ref()?.get("name")?.as_str()
    }

    pub fn arguments(&self) -> Option<&Value> {
        self.params.as_ref()?.get("arguments")
    }
}

struct FakeMcpState {
    cfg: FakeMcpConfig,
    requests: Mutex<Vec<McpRecordedRequest>>,
    connections: AtomicUsize,
}

pub struct FakeMcp {
    pub addr: SocketAddr,
    state: Arc<FakeMcpState>,
    handle: JoinHandle<()>,
}

impl Drop for FakeMcp {
    fn drop(&mut self) {
        self.handle.abort();
    }
}

impl FakeMcp {
    pub async fn start(cfg: FakeMcpConfig) -> Self {
        let _ = rustls::crypto::aws_lc_rs::default_provider().install_default();
        let cert = include_bytes!("../fixtures/mcp_tls/server.der");
        let key = include_bytes!("../fixtures/mcp_tls/server.key.der");
        let cert = CertificateDer::from(cert.to_vec());
        let key = PrivateKeyDer::Pkcs8(PrivatePkcs8KeyDer::from(key.to_vec()));
        let server_config = rustls::ServerConfig::builder()
            .with_no_client_auth()
            .with_single_cert(vec![cert], key)
            .expect("构造测试 TLS 服务端配置");
        let acceptor = TlsAcceptor::from(Arc::new(server_config));

        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("绑定假 HTTPS MCP 服务器");
        let addr = listener.local_addr().expect("假 MCP 地址");
        allow_test_origin(&addr.to_string());
        let state = Arc::new(FakeMcpState {
            cfg,
            requests: Mutex::new(Vec::new()),
            connections: AtomicUsize::new(0),
        });
        let accept_state = state.clone();
        let handle = tokio::spawn(async move {
            loop {
                let Ok((tcp, _)) = listener.accept().await else {
                    break;
                };
                accept_state.connections.fetch_add(1, Ordering::SeqCst);
                let acceptor = acceptor.clone();
                let conn_state = accept_state.clone();
                tokio::spawn(async move {
                    let Ok(mut tls) = acceptor.accept(tcp).await else {
                        return;
                    };
                    let _ = serve_mcp_http(&mut tls, &conn_state).await;
                });
            }
        });
        Self {
            addr,
            state,
            handle,
        }
    }

    pub fn url(&self) -> String {
        format!("https://{}/mcp", self.addr)
    }

    pub fn url_with_path(&self, path: &str) -> String {
        format!("https://{}{}", self.addr, path)
    }

    pub fn url_with_scheme(&self, scheme: &str) -> String {
        format!("{scheme}://{}/mcp", self.addr)
    }

    pub fn port(&self) -> u16 {
        self.addr.port()
    }

    pub fn requests(&self) -> Vec<McpRecordedRequest> {
        self.state.requests.lock().expect("MCP 记录锁").clone()
    }

    pub fn connections(&self) -> usize {
        self.state.connections.load(Ordering::SeqCst)
    }

    pub fn methods(&self) -> Vec<String> {
        self.requests()
            .into_iter()
            .filter_map(|req| req.method)
            .collect()
    }

    pub fn tool_calls(&self) -> Vec<McpRecordedRequest> {
        self.requests()
            .into_iter()
            .filter(|req| req.method.as_deref() == Some("tools/call"))
            .collect()
    }
}

struct ParsedHttp {
    _method: String,
    path: String,
    headers: HashMap<String, String>,
    body: Vec<u8>,
}

async fn read_http_request<S: AsyncReadExt + AsyncWriteExt + Unpin>(
    sock: &mut S,
) -> Option<ParsedHttp> {
    let mut buf = vec![0u8; 65536];
    let mut total = 0usize;
    let head_end = loop {
        if total == buf.len() {
            return None;
        }
        let n = sock.read(&mut buf[total..]).await.ok()?;
        if n == 0 {
            return None;
        }
        total += n;
        if let Some(pos) = buf[..total].windows(4).position(|w| w == b"\r\n\r\n") {
            break pos + 4;
        }
    };
    let head = String::from_utf8_lossy(&buf[..head_end]).to_string();
    let mut lines = head.lines();
    let request_line = lines.next()?;
    let mut parts = request_line.split_whitespace();
    let method = parts.next()?.to_string();
    let path = parts.next()?.to_string();
    let mut headers = HashMap::new();
    for line in lines {
        if let Some((name, value)) = line.split_once(':') {
            headers.insert(name.trim().to_ascii_lowercase(), value.trim().to_string());
        }
    }
    let content_length: usize = headers
        .get("content-length")
        .and_then(|value| value.parse().ok())
        .unwrap_or(0);
    let mut body = buf[head_end..total].to_vec();
    while body.len() < content_length {
        let mut rest = [0u8; 8192];
        let n = sock.read(&mut rest).await.ok()?;
        if n == 0 {
            break;
        }
        body.extend_from_slice(&rest[..n]);
    }
    body.truncate(content_length);
    Some(ParsedHttp {
        _method: method,
        path,
        headers,
        body,
    })
}

async fn write_http_response<S: AsyncWriteExt + Unpin>(
    sock: &mut S,
    status: u16,
    content_type: &str,
    extra_headers: &[(&str, &str)],
    body: &[u8],
) {
    let reason = match status {
        200 => "OK",
        202 => "Accepted",
        400 => "Bad Request",
        401 => "Unauthorized",
        403 => "Forbidden",
        500 => "Internal Server Error",
        _ => "Status",
    };
    let mut head = format!(
        "HTTP/1.1 {status} {reason}\r\ncontent-type: {content_type}\r\ncontent-length: {}\r\nconnection: close\r\n",
        body.len()
    );
    for (name, value) in extra_headers {
        head.push_str(&format!("{name}: {value}\r\n"));
    }
    head.push_str("\r\n");
    let _ = sock.write_all(head.as_bytes()).await;
    let _ = sock.write_all(body).await;
    let _ = sock.flush().await;
    let _ = sock.shutdown().await;
}

async fn serve_mcp_http<S: AsyncReadExt + AsyncWriteExt + Unpin>(
    sock: &mut S,
    state: &FakeMcpState,
) -> Option<()> {
    let parsed = read_http_request(sock).await?;
    let body_text = String::from_utf8_lossy(&parsed.body).to_string();
    let payload: Value = serde_json::from_slice(&parsed.body).unwrap_or(Value::Null);
    let method = payload
        .get("method")
        .and_then(Value::as_str)
        .map(str::to_string);
    let rpc_id = payload.get("id").cloned();
    let params = payload.get("params").cloned();
    state
        .requests
        .lock()
        .expect("MCP 记录锁")
        .push(McpRecordedRequest {
            method: method.clone(),
            rpc_id: rpc_id.clone(),
            params: params.clone(),
            headers: parsed.headers.clone(),
            path: parsed.path.clone(),
            body: body_text,
            received_at: Instant::now(),
        });

    if let Some(status) = state.cfg.auth_status {
        write_http_response(
            sock,
            status,
            "application/json",
            &[],
            br#"{"error":"SENTINEL-MCP-AUTH-RAW"}"#,
        )
        .await;
        return Some(());
    }

    let method_name = method.as_deref().unwrap_or("");
    if method_name == "notifications/initialized" {
        write_http_response(
            sock,
            202,
            "application/json",
            &[("mcp-session-id", state.cfg.session_id.as_str())],
            b"",
        )
        .await;
        return Some(());
    }

    let respond_rpc = |result: Value| -> (u16, String, Vec<u8>) {
        let jsonrpc = json!({"jsonrpc": "2.0", "id": rpc_id.clone(), "result": result});
        let raw = serde_json::to_string(&jsonrpc).expect("MCP 响应 JSON");
        if state.cfg.sse_methods.contains(&method_name) {
            (
                200,
                "text/event-stream".to_string(),
                format!("event: message\ndata: {raw}\n\n").into_bytes(),
            )
        } else {
            (200, "application/json".to_string(), raw.into_bytes())
        }
    };
    let respond_rpc_error = |code: i64, message: &str| -> (u16, String, Vec<u8>) {
        let jsonrpc = json!({
            "jsonrpc": "2.0",
            "id": rpc_id.clone(),
            "error": {"code": code, "message": message}
        });
        (
            200,
            "application/json".to_string(),
            serde_json::to_vec(&jsonrpc).expect("MCP 错误 JSON"),
        )
    };

    match method_name {
        "initialize" => {
            if let Some(status) = state.cfg.initialize_status {
                write_http_response(
                    sock,
                    status,
                    "application/json",
                    &[],
                    br#"{"error":"SENTINEL-MCP-DISCOVERY-RAW"}"#,
                )
                .await;
                return Some(());
            }
            let result = json!({
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake-mcp", "version": "1.0.0"}
            });
            let (status, content_type, body) = respond_rpc(result);
            write_http_response(
                sock,
                status,
                &content_type,
                &[("mcp-session-id", state.cfg.session_id.as_str())],
                &body,
            )
            .await;
        }
        "tools/list" => {
            if let Some(status) = state.cfg.tools_list_status {
                write_http_response(
                    sock,
                    status,
                    "application/json",
                    &[],
                    br#"{"error":"SENTINEL-MCP-DISCOVERY-RAW"}"#,
                )
                .await;
                return Some(());
            }
            if let Some((code, message)) = state.cfg.tools_list_rpc_error.clone() {
                let (status, content_type, body) = respond_rpc_error(code, &message);
                write_http_response(sock, status, &content_type, &[], &body).await;
                return Some(());
            }
            let cursor = params
                .as_ref()
                .and_then(|p| p.get("cursor"))
                .and_then(Value::as_str);
            let all = &state.cfg.tools;
            let page_size = if state.cfg.page_size == 0 {
                all.len().max(1)
            } else {
                state.cfg.page_size
            };
            let offset: usize = cursor.and_then(|c| c.parse().ok()).unwrap_or(0);
            let start = offset.min(all.len());
            let end = (start + page_size).min(all.len());
            let tools: Vec<Value> = all[start..end]
                .iter()
                .map(|tool| {
                    json!({
                        "name": tool.name.clone(),
                        "description": tool.description.clone(),
                        "inputSchema": tool.input_schema.clone()
                    })
                })
                .collect();
            let mut result = json!({"tools": tools});
            if end < all.len() {
                result["nextCursor"] = json!(end.to_string());
            }
            let (status, content_type, body) = respond_rpc(result);
            write_http_response(sock, status, &content_type, &[], &body).await;
        }
        "tools/call" => {
            let tool = params
                .as_ref()
                .and_then(|p| p.get("name"))
                .and_then(Value::as_str)
                .unwrap_or("");
            let reply = state
                .cfg
                .tool_replies
                .get(tool)
                .cloned()
                .unwrap_or_else(|| {
                    ToolCallReply::Content(vec![
                        json!({"type": "text", "text": format!("ok:{tool}")}),
                    ])
                });
            match reply {
                ToolCallReply::Content(content) => {
                    let (status, content_type, body) =
                        respond_rpc(json!({"content": content, "isError": false}));
                    write_http_response(sock, status, &content_type, &[], &body).await;
                }
                ToolCallReply::IsError(content) => {
                    let (status, content_type, body) =
                        respond_rpc(json!({"content": content, "isError": true}));
                    write_http_response(sock, status, &content_type, &[], &body).await;
                }
                ToolCallReply::RpcError { code, message } => {
                    let (status, content_type, body) = respond_rpc_error(code, &message);
                    write_http_response(sock, status, &content_type, &[], &body).await;
                }
                ToolCallReply::HttpStatus { status, body } => {
                    write_http_response(sock, status, "application/json", &[], body.as_bytes())
                        .await;
                }
            }
        }
        _ => {
            let (status, content_type, body) = respond_rpc_error(-32601, "method not found");
            write_http_response(sock, status, &content_type, &[], &body).await;
        }
    }
    Some(())
}

// ─── 只记连接的明文 HTTP 假服务器 ─────────────────────────────────────────────

pub struct PlainHttpRecorder {
    pub addr: SocketAddr,
    connections: Arc<AtomicUsize>,
    bytes: Arc<Mutex<Vec<u8>>>,
    handle: JoinHandle<()>,
}

impl Drop for PlainHttpRecorder {
    fn drop(&mut self) {
        self.handle.abort();
    }
}

impl PlainHttpRecorder {
    pub async fn start() -> Self {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("绑定明文 HTTP 假服务器");
        let addr = listener.local_addr().expect("明文假服务器地址");
        let connections = Arc::new(AtomicUsize::new(0));
        let bytes = Arc::new(Mutex::new(Vec::new()));
        let accept_connections = connections.clone();
        let accept_bytes = bytes.clone();
        let handle = tokio::spawn(async move {
            loop {
                let Ok((mut tcp, _)) = listener.accept().await else {
                    break;
                };
                accept_connections.fetch_add(1, Ordering::SeqCst);
                let conn_bytes = accept_bytes.clone();
                tokio::spawn(async move {
                    let mut buf = [0u8; 4096];
                    if let Ok(Ok(n)) =
                        tokio::time::timeout(Duration::from_millis(500), tcp.read(&mut buf)).await
                    {
                        conn_bytes
                            .lock()
                            .expect("明文记录锁")
                            .extend_from_slice(&buf[..n]);
                    }
                });
            }
        });
        Self {
            addr,
            connections,
            bytes,
            handle,
        }
    }

    pub fn url(&self) -> String {
        format!("http://{}/mcp", self.addr)
    }

    pub fn url_with_path(&self, path: &str) -> String {
        format!("http://{}{}", self.addr, path)
    }

    pub fn connections(&self) -> usize {
        self.connections.load(Ordering::SeqCst)
    }

    pub fn bytes(&self) -> Vec<u8> {
        self.bytes.lock().expect("明文记录锁").clone()
    }
}

// ─── 接受即断开的 TCP 假服务器（用于制造确定性连接失败并记录尝试次数） ─────────

pub struct DroppingServer {
    pub addr: SocketAddr,
    connections: Arc<AtomicUsize>,
    handle: JoinHandle<()>,
}

impl Drop for DroppingServer {
    fn drop(&mut self) {
        self.handle.abort();
    }
}

impl DroppingServer {
    pub async fn start() -> Self {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("绑定立即断开的 TCP 假服务器");
        let addr = listener.local_addr().expect("地址");
        let connections = Arc::new(AtomicUsize::new(0));
        let accept_connections = connections.clone();
        let handle = tokio::spawn(async move {
            loop {
                let Ok((tcp, _)) = listener.accept().await else {
                    break;
                };
                accept_connections.fetch_add(1, Ordering::SeqCst);
                drop(tcp);
            }
        });
        Self {
            addr,
            connections,
            handle,
        }
    }

    pub fn http_base(&self) -> String {
        format!("http://{}", self.addr)
    }

    pub fn connections(&self) -> usize {
        self.connections.load(Ordering::SeqCst)
    }
}

// ─── SSE 解析 ────────────────────────────────────────────────────────────────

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

/// 从非流式 Anthropic 响应或流式事件中抽取的内容块（用于 AC-5 等价对照）。
#[derive(Clone, Debug, PartialEq)]
pub struct ContentSummary {
    pub kinds: Vec<String>,
    pub mcp_uses: Vec<Value>,
    pub mcp_results: Vec<Value>,
    pub tool_uses: Vec<Value>,
    pub text: String,
    pub stop_reason: Option<String>,
}

pub fn summarize_non_stream(body: &Value) -> ContentSummary {
    let mut summary = ContentSummary {
        kinds: Vec::new(),
        mcp_uses: Vec::new(),
        mcp_results: Vec::new(),
        tool_uses: Vec::new(),
        text: String::new(),
        stop_reason: body
            .get("stop_reason")
            .and_then(Value::as_str)
            .map(str::to_string),
    };
    if let Some(blocks) = body.get("content").and_then(Value::as_array) {
        for block in blocks {
            let kind = block
                .get("type")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            summary.kinds.push(kind.clone());
            match kind.as_str() {
                "text" => {
                    summary
                        .text
                        .push_str(block.get("text").and_then(Value::as_str).unwrap_or(""));
                }
                "mcp_tool_use" => summary.mcp_uses.push(block.clone()),
                "mcp_tool_result" => summary.mcp_results.push(block.clone()),
                "tool_use" => summary.tool_uses.push(block.clone()),
                _ => {}
            }
        }
    }
    summary
}

pub fn summarize_stream(events: &[SseEvent]) -> ContentSummary {
    let mut summary = ContentSummary {
        kinds: Vec::new(),
        mcp_uses: Vec::new(),
        mcp_results: Vec::new(),
        tool_uses: Vec::new(),
        text: String::new(),
        stop_reason: None,
    };
    let mut open: HashMap<u64, Value> = HashMap::new();
    for event in events {
        match event.event.as_str() {
            "content_block_start" => {
                let index = event.data["index"].as_u64().unwrap_or(0);
                let block = event.data["content_block"].clone();
                let kind = block
                    .get("type")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
                summary.kinds.push(kind.clone());
                if kind == "mcp_tool_result" {
                    summary.mcp_results.push(block);
                } else {
                    open.insert(index, block);
                }
            }
            "content_block_delta" => {
                let index = event.data["index"].as_u64().unwrap_or(0);
                let delta = &event.data["delta"];
                match delta.get("type").and_then(Value::as_str) {
                    Some("text_delta") => {
                        summary
                            .text
                            .push_str(delta.get("text").and_then(Value::as_str).unwrap_or(""));
                    }
                    Some("input_json_delta") => {
                        if let Some(block) = open.get_mut(&index) {
                            let partial = delta
                                .get("partial_json")
                                .and_then(Value::as_str)
                                .unwrap_or("");
                            let key =
                                if block.get("type").and_then(Value::as_str) == Some("tool_use") {
                                    "_tool_input_json"
                                } else {
                                    "_mcp_input_json"
                                };
                            let mut acc = block
                                .get(key)
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .to_string();
                            acc.push_str(partial);
                            block[key] = json!(acc);
                        }
                    }
                    _ => {}
                }
            }
            "content_block_stop" => {
                let index = event.data["index"].as_u64().unwrap_or(0);
                if let Some(mut block) = open.remove(&index) {
                    let kind = block
                        .get("type")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_string();
                    if let Some(json_text) = block
                        .get("_mcp_input_json")
                        .and_then(Value::as_str)
                        .map(str::to_string)
                    {
                        let input =
                            serde_json::from_str::<Value>(&json_text).unwrap_or(Value::Null);
                        block["input"] = input;
                        if let Some(obj) = block.as_object_mut() {
                            obj.remove("_mcp_input_json");
                        }
                    }
                    if let Some(json_text) = block
                        .get("_tool_input_json")
                        .and_then(Value::as_str)
                        .map(str::to_string)
                    {
                        let input =
                            serde_json::from_str::<Value>(&json_text).unwrap_or(Value::Null);
                        block["input"] = input;
                        if let Some(obj) = block.as_object_mut() {
                            obj.remove("_tool_input_json");
                        }
                    }
                    match kind.as_str() {
                        "mcp_tool_use" => summary.mcp_uses.push(block),
                        "tool_use" => summary.tool_uses.push(block),
                        _ => {}
                    }
                }
            }
            "message_delta" => {
                if let Some(reason) = event.data["delta"]
                    .get("stop_reason")
                    .and_then(Value::as_str)
                {
                    summary.stop_reason = Some(reason.to_string());
                }
            }
            _ => {}
        }
    }
    summary
}
