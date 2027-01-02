//! #349 桥接模块单元测试夹具：本地 HTTP 假上游、假 MCP 服务器与测试用 AppState。
#![allow(dead_code)]

use std::{
    collections::{HashMap, VecDeque},
    net::SocketAddr,
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc, Mutex,
    },
    time::Duration,
};

use axum::{
    body::{to_bytes, Body},
    extract::{Request, State},
    http::Response,
    routing::any,
    Router,
};
use serde_json::{json, Value};
use tokio::{net::TcpListener, task::JoinHandle};
use url::Url;

use crate::{
    app::{AppState, UsageContext},
    balance::BalanceService,
    circuit::CircuitBreakers,
    config::{
        ChatEntryConfig, CircuitBreakerConfig, ClientProfile, Config, UpstreamTiming,
        UsageSinkConfig,
    },
    edge::EdgePolicy,
    governance::QuotaGovernor,
    identity::{KeyType, OrgKind, Organization, ResolvedKey, Subject, SubjectKind, VirtualKey},
    registry::{Endpoint, NativeFormat},
    secret::SecretString,
    usage::{merge_attributions, CallRecord, RequestAttributionInput},
};

pub(crate) fn test_http_client() -> reqwest::Client {
    reqwest::Client::builder()
        .no_proxy()
        .no_gzip()
        .connect_timeout(Duration::from_millis(500))
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .expect("构建测试 HTTP 客户端")
}

pub(crate) fn test_state() -> AppState {
    let client = test_http_client();
    let (usage, _receiver) = crate::usage::sender::ObservationSender::channel(16);
    let config = Config {
        listen_addr: "127.0.0.1:0".parse().expect("监听地址"),
        upstream_base_url: Url::parse("http://127.0.0.1:1").expect("上游地址"),
        upstream_endpoint: "http://127.0.0.1:1/v1/messages".to_string(),
        gateway_token: SecretString::from_str_for_test("gw-test"),
        upstream_api_key: SecretString::from_str_for_test("sk-test"),
        edge: EdgePolicy::passthrough_default(),
        client_profile: ClientProfile::NoRedirect,
        upstream: UpstreamTiming {
            connect_timeout: Duration::from_millis(500),
            headers_timeout: Duration::from_secs(5),
            max_retries: 0,
        },
        keys_store: None,
        usage_queue_capacity: 16,
        usage_sink: UsageSinkConfig::Log,
        circuit: CircuitBreakerConfig::default(),
        registry_path: None,
        admin_token: None,
        chat: ChatEntryConfig {
            default_max_tokens: 4096,
        },
        cors_origins: Vec::new(),
    };
    AppState {
        cfg: Arc::new(config),
        client: client.clone(),
        identity: None,
        key_capabilities: None,
        schema_source: None,
        usage,
        usage_day_offset: Arc::new(std::sync::atomic::AtomicI32::new(0)),
        usage_write: None,
        circuits: Arc::new(CircuitBreakers::new(CircuitBreakerConfig::default())),
        mcp_circuits: Arc::new(CircuitBreakers::new(CircuitBreakerConfig::default())),
        registry: Arc::new(std::sync::RwLock::new(None)),
        quotas: Arc::new(QuotaGovernor::new()),
        registry_pool: None,
        rejected: None,
        timing: Arc::new(std::sync::RwLock::new(UpstreamTiming::default())),
        balance: Arc::new(BalanceService::new(client)),
    }
}

pub(crate) fn test_usage() -> Option<UsageContext> {
    let key = VirtualKey {
        id: "k1".to_string(),
        tenant: "t1".to_string(),
        active: true,
        default_project_ref: None,
        default_application_ref: None,
        default_tool_ref: None,
        model_allowlist: None,
    };
    let resolved = ResolvedKey {
        key,
        subject: Subject {
            id: "u1".to_string(),
            tenant: "t1".to_string(),
            subject_type: SubjectKind::Person,
            organization_ref: "o1".to_string(),
            active: true,
        },
        organization: Organization {
            id: "o1".to_string(),
            tenant: "t1".to_string(),
            org_type: OrgKind::Internal,
            active: true,
        },
        user_ref: Some("u1".to_string()),
        team_ref: None,
        project_ref: None,
        agent_ref: None,
        key_type: KeyType::Personal,
        organization_model_limit: None,
        team_model_limit: None,
        project_model_limit: None,
    };
    let (attributions, discards) =
        merge_attributions(RequestAttributionInput::default(), &resolved.key);
    let record = CallRecord::new(
        "2026-12-29T00:00:00Z".to_string(),
        "req-test".to_string(),
        resolved,
        attributions,
        discards,
    );
    let (sender, _receiver) = crate::usage::sender::ObservationSender::channel(8);
    Some(UsageContext {
        record,
        sender,
        quota: None,
    })
}

pub(crate) fn test_endpoint(base_url: String) -> Endpoint {
    Endpoint {
        id: "e_chat".to_string(),
        provider: "p1".to_string(),
        native_format: NativeFormat::OpenAiChat,
        upstream_model: "upstream-model".to_string(),
        base_url,
        api_key: SecretString::from_str_for_test("sk-upstream"),
        priority: 10,
        model_version: None,
        context_window: None,
        max_output_tokens: None,
        mcp_bridge_enabled: true,
    }
}

// ─── 假 MCP HTTP 服务器 ───────────────────────────────────────────────────────

#[derive(Clone)]
pub(crate) enum MockToolReply {
    Content(Vec<Value>),
    IsError(Vec<Value>),
    RpcError { code: i64, message: String },
    HttpStatus { status: u16, body: String },
}

#[derive(Clone)]
pub(crate) struct MockMcpConfig {
    pub tools: Vec<Value>,
    pub page_size: usize,
    pub sse_methods: Vec<&'static str>,
    pub auth_status: Option<u16>,
    pub initialize_status: Option<u16>,
    pub initialize_raw: Option<String>,
    pub tools_list_status: Option<u16>,
    pub tools_list_rpc_error: Option<(i64, String)>,
    pub notify_status: Option<u16>,
    pub invalid_json_methods: Vec<&'static str>,
    pub missing_result_methods: Vec<&'static str>,
    pub tool_replies: HashMap<String, MockToolReply>,
    pub session_id: String,
}

impl Default for MockMcpConfig {
    fn default() -> Self {
        Self {
            tools: Vec::new(),
            page_size: 0,
            sse_methods: Vec::new(),
            auth_status: None,
            initialize_status: None,
            initialize_raw: None,
            tools_list_status: None,
            tools_list_rpc_error: None,
            notify_status: None,
            invalid_json_methods: Vec::new(),
            missing_result_methods: Vec::new(),
            tool_replies: HashMap::new(),
            session_id: "mock-session".to_string(),
        }
    }
}

impl MockMcpConfig {
    pub(crate) fn with_tools(mut self, tools: Vec<Value>) -> Self {
        self.tools = tools;
        self
    }

    pub(crate) fn with_reply(mut self, tool: &str, reply: MockToolReply) -> Self {
        self.tool_replies.insert(tool.to_string(), reply);
        self
    }
}

#[derive(Clone, Debug)]
pub(crate) struct MockMcpRequest {
    pub method: Option<String>,
    pub params: Option<Value>,
    pub headers: HashMap<String, String>,
    pub path: String,
    pub body: String,
}

impl MockMcpRequest {
    pub(crate) fn header(&self, name: &str) -> Option<&str> {
        self.headers
            .get(&name.to_ascii_lowercase())
            .map(String::as_str)
    }
}

struct MockMcpState {
    cfg: MockMcpConfig,
    requests: Mutex<Vec<MockMcpRequest>>,
    connections: AtomicUsize,
}

pub(crate) struct MockMcp {
    pub addr: SocketAddr,
    state: Arc<MockMcpState>,
    handle: JoinHandle<()>,
}

impl Drop for MockMcp {
    fn drop(&mut self) {
        self.handle.abort();
    }
}

impl MockMcp {
    pub(crate) async fn start(cfg: MockMcpConfig) -> Self {
        let state = Arc::new(MockMcpState {
            cfg,
            requests: Mutex::new(Vec::new()),
            connections: AtomicUsize::new(0),
        });
        let app = Router::new()
            .fallback(any(mock_mcp_handler))
            .with_state(state.clone());
        let listener = TcpListener::bind("127.0.0.1:0").await.expect("绑定假 MCP");
        let addr = listener.local_addr().expect("假 MCP 地址");
        let handle = tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });
        Self {
            addr,
            state,
            handle,
        }
    }

    pub(crate) fn url(&self) -> String {
        format!("http://{}/mcp", self.addr)
    }

    pub(crate) fn requests(&self) -> Vec<MockMcpRequest> {
        self.state.requests.lock().expect("记录锁").clone()
    }

    pub(crate) fn methods(&self) -> Vec<String> {
        self.requests()
            .into_iter()
            .filter_map(|request| request.method)
            .collect()
    }

    pub(crate) fn tool_calls(&self) -> Vec<MockMcpRequest> {
        self.requests()
            .into_iter()
            .filter(|request| request.method.as_deref() == Some("tools/call"))
            .collect()
    }

    pub(crate) fn connections(&self) -> usize {
        self.state.connections.load(Ordering::SeqCst)
    }
}

async fn mock_mcp_handler(State(state): State<Arc<MockMcpState>>, req: Request) -> Response<Body> {
    let path = req.uri().path().to_string();
    let headers: HashMap<String, String> = req
        .headers()
        .iter()
        .map(|(name, value)| {
            (
                name.as_str().to_ascii_lowercase(),
                value.to_str().unwrap_or_default().to_string(),
            )
        })
        .collect();
    let body = to_bytes(req.into_body(), usize::MAX)
        .await
        .unwrap_or_default()
        .to_vec();
    let body_text = String::from_utf8_lossy(&body).to_string();
    let payload: Value = serde_json::from_slice(&body).unwrap_or(Value::Null);
    let method = payload
        .get("method")
        .and_then(Value::as_str)
        .map(str::to_string);
    let rpc_id = payload.get("id").cloned();
    let params = payload.get("params").cloned();
    state.connections.fetch_add(1, Ordering::SeqCst);
    state.requests.lock().expect("记录锁").push(MockMcpRequest {
        method: method.clone(),
        params: params.clone(),
        headers,
        path,
        body: body_text,
    });
    let method_name = method.as_deref().unwrap_or("");
    let cfg = &state.cfg;
    if let Some(status) = cfg.auth_status {
        return reply(status, "application/json", &[], b"{\"error\":\"raw-auth\"}");
    }
    if method_name == "notifications/initialized" {
        if let Some(status) = cfg.notify_status {
            return reply(
                status,
                "application/json",
                &[],
                b"{\"error\":\"raw-notify\"}",
            );
        }
        return reply(
            202,
            "application/json",
            &[("mcp-session-id", cfg.session_id.as_str())],
            b"",
        );
    }
    if cfg.invalid_json_methods.contains(&method_name) {
        return reply(200, "application/json", &[], b"not json");
    }
    if cfg.missing_result_methods.contains(&method_name) {
        return reply(
            200,
            "application/json",
            &[],
            b"{\"jsonrpc\":\"2.0\",\"id\":1}",
        );
    }
    let respond = |result: Value, extra: &[(&str, &str)]| -> Response<Body> {
        let jsonrpc = json!({"jsonrpc": "2.0", "id": rpc_id.clone(), "result": result});
        let raw = serde_json::to_string(&jsonrpc).expect("MCP JSON");
        if cfg.sse_methods.contains(&method_name) {
            let body = format!("event: message\ndata: {raw}\n\n");
            reply(200, "text/event-stream", extra, body.as_bytes())
        } else {
            reply(200, "application/json", extra, raw.as_bytes())
        }
    };
    let respond_error = |code: i64, message: &str| -> Response<Body> {
        let jsonrpc = json!({"jsonrpc": "2.0", "id": rpc_id.clone(), "error": {"code": code, "message": message}});
        let raw = serde_json::to_string(&jsonrpc).expect("MCP error JSON");
        reply(200, "application/json", &[], raw.as_bytes())
    };
    match method_name {
        "initialize" => {
            if let Some(status) = cfg.initialize_status {
                return reply(status, "application/json", &[], b"{\"error\":\"raw-init\"}");
            }
            if let Some(raw) = &cfg.initialize_raw {
                return reply(200, "application/json", &[], raw.as_bytes());
            }
            let result = json!({
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mock-mcp", "version": "1.0.0"}
            });
            respond(result, &[("mcp-session-id", cfg.session_id.as_str())])
        }
        "tools/list" => {
            if let Some(status) = cfg.tools_list_status {
                return reply(status, "application/json", &[], b"{\"error\":\"raw-list\"}");
            }
            if let Some((code, message)) = &cfg.tools_list_rpc_error {
                return respond_error(*code, message);
            }
            let cursor = params
                .as_ref()
                .and_then(|value| value.get("cursor"))
                .and_then(Value::as_str);
            let page_size = if cfg.page_size == 0 {
                cfg.tools.len().max(1)
            } else {
                cfg.page_size
            };
            let offset: usize = cursor.and_then(|value| value.parse().ok()).unwrap_or(0);
            let start = offset.min(cfg.tools.len());
            let end = (start + page_size).min(cfg.tools.len());
            let tools = cfg.tools[start..end].to_vec();
            let mut result = json!({"tools": tools});
            if end < cfg.tools.len() {
                result["nextCursor"] = json!(end.to_string());
            }
            respond(result, &[])
        }
        "tools/call" => {
            let tool = params
                .as_ref()
                .and_then(|value| value.get("name"))
                .and_then(Value::as_str)
                .unwrap_or("");
            let tool_reply = cfg.tool_replies.get(tool).cloned().unwrap_or_else(|| {
                MockToolReply::Content(vec![json!({"type": "text", "text": format!("ok:{tool}")})])
            });
            match tool_reply {
                MockToolReply::Content(content) => {
                    respond(json!({"content": content, "isError": false}), &[])
                }
                MockToolReply::IsError(content) => {
                    respond(json!({"content": content, "isError": true}), &[])
                }
                MockToolReply::RpcError { code, message } => respond_error(code, &message),
                MockToolReply::HttpStatus { status, body } => {
                    reply(status, "application/json", &[], body.as_bytes())
                }
            }
        }
        _ => respond_error(-32601, "method not found"),
    }
}

fn reply(status: u16, content_type: &str, extra: &[(&str, &str)], body: &[u8]) -> Response<Body> {
    let mut builder = Response::builder()
        .status(status)
        .header("content-type", content_type);
    for (name, value) in extra {
        builder = builder.header(*name, *value);
    }
    builder
        .body(Body::from(body.to_vec()))
        .expect("构造假 MCP 响应")
}

// ─── 假 OpenAI Chat 上游 ──────────────────────────────────────────────────────

#[derive(Clone)]
pub(crate) struct MockUpstreamReply {
    pub status: u16,
    pub content_type: String,
    pub headers: Vec<(String, String)>,
    pub body: Vec<u8>,
}

impl MockUpstreamReply {
    pub(crate) fn json(value: Value) -> Self {
        Self {
            status: 200,
            content_type: "application/json".to_string(),
            headers: Vec::new(),
            body: serde_json::to_vec(&value).expect("reply json"),
        }
    }

    pub(crate) fn chat_text(text: &str) -> Self {
        Self::json(json!({
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "created": 1,
            "model": "upstream-model",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": usage_json()
        }))
    }

    pub(crate) fn chat_tool_calls(calls: &[(&str, &str, &str)]) -> Self {
        let tool_calls: Vec<Value> = calls
            .iter()
            .map(|(id, name, arguments)| {
                json!({"id": id, "type": "function", "function": {"name": name, "arguments": arguments}})
            })
            .collect();
        Self::json(json!({
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "created": 1,
            "model": "upstream-model",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": null, "tool_calls": tool_calls}, "finish_reason": "tool_calls"}],
            "usage": usage_json()
        }))
    }

    pub(crate) fn sse(body: String) -> Self {
        Self {
            status: 200,
            content_type: "text/event-stream".to_string(),
            headers: Vec::new(),
            body: body.into_bytes(),
        }
    }

    pub(crate) fn status(status: u16, headers: Vec<(String, String)>, body: &str) -> Self {
        Self {
            status,
            content_type: "application/json".to_string(),
            headers,
            body: body.as_bytes().to_vec(),
        }
    }
}

pub(crate) fn usage_json() -> Value {
    json!({
        "prompt_tokens": 10,
        "completion_tokens": 4,
        "total_tokens": 14,
        "prompt_tokens_details": {"cached_tokens": 2}
    })
}

pub(crate) fn sse_chat_tool_calls(calls: &[(&str, &str, &str)]) -> String {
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
            json!({"id": "chatcmpl-1", "model": "upstream-model", "choices": [{"index": 0, "delta": delta}]})
        ));
    }
    out.push_str(&format!(
        "data: {}\n\n",
        json!({"id": "chatcmpl-1", "model": "upstream-model", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}], "usage": usage_json()})
    ));
    out.push_str("data: [DONE]\n\n");
    out
}

pub(crate) fn sse_chat_text(deltas: &[&str]) -> String {
    let mut out = String::new();
    for (index, delta) in deltas.iter().enumerate() {
        let mut d = json!({"content": delta});
        if index == 0 {
            d["role"] = json!("assistant");
        }
        out.push_str(&format!(
            "data: {}\n\n",
            json!({"id": "chatcmpl-1", "model": "upstream-model", "choices": [{"index": 0, "delta": d}]})
        ));
    }
    out.push_str(&format!(
        "data: {}\n\n",
        json!({"id": "chatcmpl-1", "model": "upstream-model", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": usage_json()})
    ));
    out.push_str("data: [DONE]\n\n");
    out
}

#[derive(Clone, Debug)]
pub(crate) struct MockUpstreamRequest {
    pub path: String,
    pub headers: HashMap<String, String>,
    pub body: Vec<u8>,
}

impl MockUpstreamRequest {
    pub(crate) fn body_json(&self) -> Value {
        serde_json::from_slice(&self.body).expect("上游请求 JSON")
    }
}

struct MockUpstreamState {
    replies: Mutex<VecDeque<MockUpstreamReply>>,
    requests: Mutex<Vec<MockUpstreamRequest>>,
}

pub(crate) struct MockUpstream {
    pub addr: SocketAddr,
    state: Arc<MockUpstreamState>,
    handle: JoinHandle<()>,
}

impl Drop for MockUpstream {
    fn drop(&mut self) {
        self.handle.abort();
    }
}

impl MockUpstream {
    pub(crate) async fn start(replies: Vec<MockUpstreamReply>) -> Self {
        let state = Arc::new(MockUpstreamState {
            replies: Mutex::new(replies.into()),
            requests: Mutex::new(Vec::new()),
        });
        let app = Router::new()
            .fallback(any(mock_upstream_handler))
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

    pub(crate) fn base(&self) -> String {
        format!("http://{}", self.addr)
    }

    pub(crate) fn requests(&self) -> Vec<MockUpstreamRequest> {
        self.state.requests.lock().expect("请求锁").clone()
    }

    pub(crate) fn request_count(&self) -> usize {
        self.state.requests.lock().expect("请求锁").len()
    }
}

async fn mock_upstream_handler(
    State(state): State<Arc<MockUpstreamState>>,
    req: Request,
) -> Response<Body> {
    let path = req.uri().path().to_string();
    let headers: HashMap<String, String> = req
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
        .expect("请求锁")
        .push(MockUpstreamRequest {
            path,
            headers,
            body,
        });
    let reply = state
        .replies
        .lock()
        .expect("响应锁")
        .pop_front()
        .unwrap_or_else(|| {
            MockUpstreamReply::json(
                json!({"error": {"message": "upstream script exhausted", "type": "api_error"}}),
            )
        });
    let mut builder = Response::builder()
        .status(reply.status)
        .header("content-type", reply.content_type);
    for (name, value) in &reply.headers {
        builder = builder.header(name.as_str(), value.as_str());
    }
    builder
        .body(Body::from(reply.body))
        .expect("构造假上游响应")
}
