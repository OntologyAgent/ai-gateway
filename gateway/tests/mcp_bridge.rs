//! #349 OpenAI Chat 上游承接 Anthropic MCP 工具：网关侧 MCP 桥接与工具循环（黑盒集成测试）。
//!
//! 每个用例起真实网关子进程 + 临时登记库 + 可控假上游 + 可控 HTTPS 假 MCP 服务器
//! （证书在 `tests/fixtures/mcp_tls/`，测试根证书经 `SSL_CERT_FILE` 交给网关子进程）。
//! AC-1 至 AC-7 逐条对应命名；涉及 `blocked by #350` 的历史回放用例单独标注。
mod common;
mod mcp_bridge_support;

use std::collections::BTreeMap;

use mcp_bridge_support::*;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

const MODEL: &str = "mcp-group";
const SERVER: &str = "srv";
const IMAGE_SENTINEL: &str = "SENTINEL-IMAGE-BASE64";
const TOKEN_SENTINEL: &str = "SENTINEL-MCP-TOKEN-349";

fn weather_tool() -> FakeTool {
    FakeTool::new(
        "weather",
        "查询城市天气",
        json!({
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"]
        }),
    )
}

fn search_tool() -> FakeTool {
    FakeTool::new(
        "search",
        "搜索资料",
        json!({
            "type": "object",
            "properties": {"q": {"type": "string"}}
        }),
    )
}

fn clock_tool() -> FakeTool {
    FakeTool::new(
        "clock",
        "查看时间",
        json!({"type": "object", "properties": {}}),
    )
}

fn local_calc_tool() -> Value {
    json!({
        "name": "local_calc",
        "description": "本地计算",
        "input_schema": {
            "type": "object",
            "properties": {"expr": {"type": "string"}},
            "required": ["expr"]
        }
    })
}

fn image_block() -> Value {
    json!({"type": "image", "data": IMAGE_SENTINEL, "mimeType": "image/png"})
}

fn sha8(server: &str, tool: &str) -> String {
    let mut input = Vec::new();
    input.extend_from_slice(server.as_bytes());
    input.push(0);
    input.extend_from_slice(tool.as_bytes());
    Sha256::digest(&input)[..4]
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

/// 设计口径：映射名超过 64 字符或撞名时，截断到 55 字符并追加 `_` + SHA-256(server + "\0" + tool) 前 8 位（上限 64）。
fn hashed_tool_name(base: &str, server: &str, tool: &str) -> String {
    let truncated: String = base.chars().take(55).collect();
    format!("{truncated}_{}", sha8(server, tool))
}

fn only_request(up: &FakeUpstream) -> UpstreamRequestRecord {
    let requests = up.requests();
    assert_eq!(requests.len(), 1, "假上游应当恰好收到一次请求");
    requests.into_iter().next().expect("一条请求")
}

fn upstream_tools_by_name(body: &Value) -> BTreeMap<String, Value> {
    body.get("tools")
        .and_then(Value::as_array)
        .map(|tools| {
            tools
                .iter()
                .filter_map(|tool| {
                    let name = tool.pointer("/function/name")?.as_str()?.to_string();
                    Some((name, tool.clone()))
                })
                .collect()
        })
        .unwrap_or_default()
}

fn assert_upstream_has_no_mcp_fields(body: &Value) {
    let text = serde_json::to_string(body).expect("请求体序列化");
    assert!(
        !text.contains("mcp_servers"),
        "上游请求不得含 mcp_servers: {text}"
    );
    assert!(
        !text.contains("mcp_toolset"),
        "上游请求不得含 mcp_toolset: {text}"
    );
    assert!(!text.contains("mcp__"), "上游请求不得含桥接工具: {text}");
    assert!(
        !text.contains("mcp_tool_use"),
        "上游请求不得含 mcp_tool_use: {text}"
    );
    assert!(
        !text.contains("mcp_tool_result"),
        "上游请求不得含 mcp_tool_result: {text}"
    );
}

fn assert_error_envelope(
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
    let top = value.as_object().expect("错误体是对象");
    let mut top_keys: Vec<&str> = top.keys().map(String::as_str).collect();
    top_keys.sort_unstable();
    assert_eq!(
        top_keys,
        vec!["error", "type"],
        "错误体顶层键只允许 type/error: {raw}"
    );
    assert_eq!(value["type"], "error", "{raw}");
    let error = value["error"].as_object().expect("error 是对象");
    let mut error_keys: Vec<&str> = error.keys().map(String::as_str).collect();
    error_keys.sort_unstable();
    assert_eq!(
        error_keys,
        vec!["message", "type"],
        "error 只允许 type/message: {raw}"
    );
    assert_eq!(value["error"]["type"], expected_type, "{raw}");
    assert_eq!(value["error"]["message"], expected_message, "{raw}");
    raw
}

fn assert_no_sentinels(text: &str, sentinels: &[&str], where_: &str) {
    for sentinel in sentinels {
        assert!(!text.contains(sentinel), "{where_} 不得泄露哨兵 {sentinel}");
    }
}

/// 响应里的工具调用块与结果块按内容拼出最终文本（非流式）。
fn response_text(response: &Value) -> String {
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

/// 一次错误用例的执行结果（服务器句柄已释放，只留可断言的数据）。
struct ErrorCaseOutcome {
    status: u16,
    body: Vec<u8>,
    log: String,
    mcp_connections: usize,
    mcp_calls: Vec<McpRecordedRequest>,
    upstream_requests: usize,
}

async fn run_error_case(
    cfg: FakeMcpConfig,
    url_path: &str,
    upstream_replies: Vec<UpstreamReply>,
) -> ErrorCaseOutcome {
    let mcp = FakeMcp::start(cfg).await;
    let upstream = FakeUpstream::start(upstream_replies).await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let mut body = mcp_request(MODEL, SERVER, &mcp.url_with_path(url_path), json!({}), None);
    body["mcp_servers"][0]["authorization_token"] = json!(TOKEN_SENTINEL);
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    let (log, _diags) = log_and_diagnostics(&harness.gw).await;
    ErrorCaseOutcome {
        status,
        body: bytes,
        log,
        mcp_connections: mcp.connections(),
        mcp_calls: mcp.tool_calls(),
        upstream_requests: upstream.request_count(),
    }
}

// ─── AC-1：分支选择与开关 ────────────────────────────────────────────────────

/// AC-1 历史守卫：原生支持 MCP 的 Anthropic Messages 接入点原样直通，
/// 不改写请求、不降级、不连接 MCP 服务器；DB 里误开开关也按关闭处理。
#[tokio::test]
async fn ac1_native_endpoint_passthrough_unchanged_with_mcp_declaration() {
    let native_reply = r#"{"id":"msg_native","type":"message","role":"assistant","model":"mcp-group","content":[{"type":"mcp_tool_use","id":"mcp_reply_1","name":"weather","server_name":"srv","input":{"city":"上海"}},{"type":"mcp_tool_result","tool_use_id":"mcp_reply_1","is_error":false,"content":[{"type":"text","text":"上海 小雨"}]}],"stop_reason":"end_turn","usage":{"input_tokens":5,"output_tokens":3}}"#;
    let mcp = FakeMcp::start(FakeMcpConfig::with_tools(vec![weather_tool()])).await;
    let upstream = FakeUpstream::start(vec![UpstreamReply::anthropic(native_reply)]).await;
    let harness = spawn_harness(
        &[EndpointSeed::native("e_native", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let body = format!(
        r#"{{
  "model" : "{MODEL}",
  "max_tokens": 32,
  "messages": [{{"role": "user", "content": "查上海天气"}}],
  "mcp_servers": [{{"type": "url", "name": "srv", "url": "{}", "authorization_token": "SENTINEL-NATIVE-TOKEN"}}],
  "tools": [{{"type": "mcp_toolset", "mcp_server_name": "srv"}}, {{
    "name": "local_calc", "description": "本地计算", "input_schema": {{"type": "object"}}
  }}],
  "metadata": {{"user_id": "native-passthrough"}}
}}"#,
        mcp.url()
    );
    let sent = body.as_bytes().to_vec();
    let (status, _headers, response) = post_messages_raw(
        &harness.gw,
        &sent,
        &[
            (
                "anthropic-beta",
                "mcp-client-2025-11-20,prompt-caching-2025-01-01",
            ),
            ("x-client-custom", "SENTINEL-CLIENT-HEADER"),
        ],
    )
    .await;
    assert_eq!(
        status,
        200,
        "原生直通应返回 200: {}",
        String::from_utf8_lossy(&response)
    );
    assert_eq!(response, native_reply.as_bytes(), "原生响应应逐字节直通");
    let requests = upstream.requests();
    assert_eq!(requests.len(), 1, "原生上游应收到一条请求");
    let request = &requests[0];
    assert_eq!(request.path, "/v1/messages");
    assert_eq!(
        request.body, sent,
        "原生请求体应逐字节直通（含 MCP 声明与历史）"
    );
    assert_eq!(
        request.header("anthropic-beta"),
        Some("mcp-client-2025-11-20,prompt-caching-2025-01-01"),
        "原生路径应保留 anthropic-beta"
    );
    assert_eq!(
        request.header("x-client-custom"),
        Some("SENTINEL-CLIENT-HEADER"),
        "原生路径应保留客户端头"
    );
    assert_eq!(
        request.header("x-api-key"),
        Some(harness.gw.upstream_key.as_str()),
        "原生路径上游凭证应为上游密钥"
    );
    assert_eq!(mcp.connections(), 0, "原生直通不得连接 MCP 服务器");
}

/// AC-1 历史守卫：关闭桥接（显式 0 或老库缺列）按历史兼容降级，不连接任何 MCP 服务器。
#[tokio::test]
async fn ac1_bridge_disabled_and_missing_column_degrade_without_mcp_connection() {
    for (schema, label) in [
        (BridgeSchema::Absent, "老库缺列"),
        (BridgeSchema::Present, "显式关闭"),
    ] {
        let mcp = FakeMcp::start(FakeMcpConfig::with_tools(vec![weather_tool()])).await;
        let upstream = FakeUpstream::start(vec![UpstreamReply::chat_text("降级回答")]).await;
        let harness = spawn_harness(
            &[EndpointSeed::chat("e_chat", MODEL, upstream.base())],
            schema,
        )
        .await;
        let body = mcp_request(MODEL, SERVER, &mcp.url(), json!({}), Some(true));
        let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
        assert_eq!(
            status,
            200,
            "{label} 降级应返回 200: {}",
            String::from_utf8_lossy(&bytes)
        );
        let response = json_of(&bytes);
        assert_eq!(response_text(&response), "降级回答", "{label}");
        assert_eq!(mcp.connections(), 0, "{label}: 不得连接 MCP 服务器");
        let request = only_request(&upstream);
        let sent = request.body_json();
        assert_upstream_has_no_mcp_fields(&sent);
        assert!(
            upstream_tools_by_name(&sent).is_empty(),
            "{label}: 关闭桥接不得映射 MCP 工具: {sent}"
        );
    }
}

/// AC-1：显式开启桥接的 OpenAI Chat 接入点由网关执行 MCP 桥接（发现+映射+最终回答）。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac1_bridge_enabled_routes_mcp_request_to_bridge() {
    let mcp = FakeMcp::start(FakeMcpConfig::with_tools(vec![weather_tool()])).await;
    let upstream = FakeUpstream::start(vec![UpstreamReply::chat_text("桥接完成")]).await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let body = mcp_request(MODEL, SERVER, &mcp.url(), json!({}), None);
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    assert_eq!(
        status,
        200,
        "桥接请求应返回 200: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(response_text(&json_of(&bytes)), "桥接完成");
    assert_eq!(
        mcp.methods(),
        vec!["initialize", "notifications/initialized", "tools/list"],
        "桥接分支应先发现工具再请求上游"
    );
    let request = only_request(&upstream);
    let sent = request.body_json();
    let tools = upstream_tools_by_name(&sent);
    assert!(
        tools.contains_key("mcp__srv__weather"),
        "上游应收到映射后的 MCP 工具: {sent}"
    );
}

/// AC-1：切换开关并重载后，下一次请求立即按新模式处理，无残留桥接行为。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac1_toggling_bridge_switch_via_reload_takes_effect_next_request() {
    let mcp = FakeMcp::start(FakeMcpConfig::with_tools(vec![weather_tool()])).await;
    let upstream = FakeUpstream::start(vec![
        UpstreamReply::chat_text("开启桥接"),
        UpstreamReply::chat_text("关闭降级"),
        UpstreamReply::chat_text("再次开启"),
    ])
    .await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let body = mcp_request(MODEL, SERVER, &mcp.url(), json!({}), None);

    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    assert_eq!(
        status,
        200,
        "开启时桥接应成功: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert!(
        upstream_tools_by_name(&upstream.requests()[0].body_json())
            .contains_key("mcp__srv__weather"),
        "开启时上游应收到映射工具"
    );
    let mcp_requests_after_enabled = mcp.requests().len();
    assert!(mcp_requests_after_enabled >= 3, "开启时应完成工具发现");

    set_bridge_enabled(&harness.db_path, "e_chat", false).await;
    reload_gateway(&harness.gw, &harness.admin_token).await;
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    assert_eq!(
        status,
        200,
        "关闭后降级应成功: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(response_text(&json_of(&bytes)), "关闭降级");
    let sent = upstream.requests()[1].body_json();
    assert_upstream_has_no_mcp_fields(&sent);
    assert!(
        upstream_tools_by_name(&sent).is_empty(),
        "关闭后下一次请求应立即退回降级: {sent}"
    );
    assert_eq!(
        mcp.requests().len(),
        mcp_requests_after_enabled,
        "关闭后下一次请求不得再连接 MCP 服务器"
    );

    set_bridge_enabled(&harness.db_path, "e_chat", true).await;
    reload_gateway(&harness.gw, &harness.admin_token).await;
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    assert_eq!(
        status,
        200,
        "再次开启应成功: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(response_text(&json_of(&bytes)), "再次开启");
    assert!(
        upstream_tools_by_name(&upstream.requests()[2].body_json())
            .contains_key("mcp__srv__weather"),
        "再次开启后下一次请求应恢复桥接"
    );
    assert!(
        mcp.requests().len() > mcp_requests_after_enabled,
        "再次开启后应重新连接 MCP 服务器发现工具"
    );
}

/// AC-1：故障转移开启时，桥接分支首候选失败只在同分支候选内换家，不跨到降级候选。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac1_mixed_candidates_bridge_failover_stays_in_bridge_branch() {
    let mcp = FakeMcp::start(FakeMcpConfig::with_tools(vec![weather_tool()])).await;
    let live_bridge = FakeUpstream::start(vec![UpstreamReply::chat_text("同分支换家")]).await;
    let degraded = FakeUpstream::start(vec![]).await;
    let harness = spawn_harness(
        &[
            EndpointSeed::chat("e_dead_bridge", MODEL, "http://127.0.0.1:1".to_string())
                .bridge()
                .priority(30),
            EndpointSeed::chat("e_live_bridge", MODEL, live_bridge.base())
                .bridge()
                .priority(20),
            EndpointSeed::chat("e_degraded", MODEL, degraded.base()).priority(10),
        ],
        BridgeSchema::Present,
    )
    .await;
    let body = mcp_request(MODEL, SERVER, &mcp.url(), json!({}), None);
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    assert_eq!(
        status,
        200,
        "同分支后续候选应接住: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(response_text(&json_of(&bytes)), "同分支换家");
    let live_requests = live_bridge.requests();
    assert_eq!(live_requests.len(), 1, "同分支第二候选应收到一次请求");
    assert!(
        upstream_tools_by_name(&live_requests[0].body_json()).contains_key("mcp__srv__weather"),
        "桥接分支上游应收到映射工具"
    );
    assert_eq!(degraded.request_count(), 0, "不得跨分支换到降级候选");
    assert!(mcp.methods().contains(&"tools/list".to_string()));
}

/// AC-1：分支由首个可用候选固定；降级首候选失败不得换到后面的桥接候选，也不连 MCP。
#[tokio::test]
async fn ac1_degraded_first_candidate_failure_does_not_fall_back_to_bridge() {
    let mcp = FakeMcp::start(FakeMcpConfig::with_tools(vec![weather_tool()])).await;
    let bridge_upstream = FakeUpstream::start(vec![UpstreamReply::chat_text("不应被调用")]).await;
    let harness = spawn_harness(
        &[
            EndpointSeed::chat("e_dead_degraded", MODEL, "http://127.0.0.1:1".to_string())
                .priority(30),
            EndpointSeed::chat("e_live_bridge", MODEL, bridge_upstream.base())
                .bridge()
                .priority(20),
        ],
        BridgeSchema::Present,
    )
    .await;
    let body = mcp_request(MODEL, SERVER, &mcp.url(), json!({}), None);
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    assert_eq!(
        status,
        502,
        "降级首候选失败应返回 502，不得换到桥接候选: {}",
        String::from_utf8_lossy(&bytes)
    );
    let raw = String::from_utf8_lossy(&bytes);
    assert!(
        raw.contains("upstream unreachable"),
        "错误体应沿用上游不可达文案: {raw}"
    );
    assert_eq!(bridge_upstream.request_count(), 0, "不得跨分支换到桥接候选");
    assert_eq!(mcp.connections(), 0, "降级分支不得连接 MCP 服务器");
}

// ─── AC-2：工具发现与映射 ────────────────────────────────────────────────────

/// AC-2：连接声明的 MCP 服务器、完成握手与工具列表、只映射启用范围内的工具，
/// 保留描述与参数；普通工具照常转换；授权令牌只发给对应 MCP 服务器。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac2_tool_discovery_maps_only_enabled_tools_to_chat_functions() {
    let mcp = FakeMcp::start(FakeMcpConfig::with_tools(vec![
        weather_tool(),
        search_tool(),
        clock_tool(),
    ]))
    .await;
    let upstream = FakeUpstream::start(vec![UpstreamReply::chat_text("查到了")]).await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let body = json!({
        "model": MODEL,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "查天气"}],
        "mcp_servers": [{
            "type": "url",
            "name": SERVER,
            "url": mcp.url(),
            "authorization_token": TOKEN_SENTINEL
        }],
        "tools": [
            {
                "type": "mcp_toolset",
                "mcp_server_name": SERVER,
                "default_config": {"enabled": false},
                "configs": {
                    "weather": {"enabled": true},
                    "search": {"enabled": false},
                    "ghost": {"enabled": true}
                }
            },
            local_calc_tool()
        ]
    });
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    assert_eq!(
        status,
        200,
        "工具发现与映射应成功: {}",
        String::from_utf8_lossy(&bytes)
    );

    let mcp_requests = mcp.requests();
    assert_eq!(
        mcp.methods(),
        vec!["initialize", "notifications/initialized", "tools/list"],
        "应按协议顺序发起握手与工具发现"
    );
    assert_eq!(
        mcp_requests[0]
            .params
            .as_ref()
            .and_then(|p| p.get("protocolVersion")),
        Some(&json!("2025-06-18")),
        "initialize 应声明协议版本 2025-06-18"
    );
    for request in &mcp_requests {
        assert_eq!(
            request.header("authorization"),
            Some("Bearer SENTINEL-MCP-TOKEN-349"),
            "应只向对应服务器发送 Bearer 授权令牌"
        );
        let accept = request.header("accept").unwrap_or_default();
        assert!(
            accept.contains("application/json") && accept.contains("text/event-stream"),
            "Accept 应同时接受 JSON 与 SSE: {accept}"
        );
    }
    if let Some(value) = mcp_requests[0].header("mcp-protocol-version") {
        assert_eq!(
            value, "2025-06-18",
            "initialize 若携带 MCP-Protocol-Version 应是协商版本"
        );
    }
    // 设计只写“带 Mcp-Session-Id 与 MCP-Protocol-Version 头”；按 MCP Streamable HTTP 规范，
    // 协议版本头在握手后的后续请求上是必需的，initialize 本身不强制携带。
    for request in mcp_requests.iter().skip(1) {
        assert_eq!(
            request.header("mcp-session-id"),
            Some("fake-session-1"),
            "握手后的 MCP 请求应携带服务端会话编号"
        );
        assert_eq!(
            request.header("mcp-protocol-version"),
            Some("2025-06-18"),
            "握手后的 MCP 请求应携带 MCP-Protocol-Version"
        );
    }

    let upstream_request = only_request(&upstream);
    let sent = upstream_request.body_json();
    let tools = upstream_tools_by_name(&sent);
    assert_eq!(
        tools.keys().cloned().collect::<Vec<_>>(),
        vec!["local_calc".to_string(), "mcp__srv__weather".to_string()],
        "只应上送启用的桥接工具与普通工具: {sent}"
    );
    let weather = &tools["mcp__srv__weather"];
    assert_eq!(weather["type"], "function");
    assert_eq!(weather["function"]["description"], "查询城市天气");
    assert_eq!(
        weather["function"]["parameters"],
        weather_tool().input_schema,
        "parameters 应保留 MCP inputSchema"
    );
    let calc = &tools["local_calc"];
    assert_eq!(calc["function"]["description"], "本地计算");
    assert_eq!(
        calc["function"]["parameters"],
        local_calc_tool()["input_schema"]
    );

    let (log, _diags) = log_and_diagnostics(&harness.gw).await;
    assert_no_sentinels(
        &String::from_utf8_lossy(&bytes),
        &[TOKEN_SENTINEL],
        "客户端响应",
    );
    assert_no_sentinels(&upstream_request.raw_text(), &[TOKEN_SENTINEL], "上游请求");
    assert_no_sentinels(&log, &[TOKEN_SENTINEL], "网关日志");
}

/// AC-2：`nextCursor` 翻页取全工具，并能解析 SSE 形式的 `tools/list` 响应。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac2_discovery_paginates_and_accepts_sse_responses() {
    let mut cfg = FakeMcpConfig::with_tools(vec![weather_tool(), search_tool(), clock_tool()]);
    cfg.page_size = 2;
    cfg.sse_methods = vec!["tools/list"];
    let mcp = FakeMcp::start(cfg).await;
    let upstream = FakeUpstream::start(vec![UpstreamReply::chat_text("分页完成")]).await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let body = mcp_request(MODEL, SERVER, &mcp.url(), json!({}), None);
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    assert_eq!(
        status,
        200,
        "分页与 SSE 发现应成功: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(
        mcp.methods(),
        vec![
            "initialize",
            "notifications/initialized",
            "tools/list",
            "tools/list"
        ],
        "应按 nextCursor 拉取第二页"
    );
    let list_requests: Vec<McpRecordedRequest> = mcp
        .requests()
        .into_iter()
        .filter(|request| request.method.as_deref() == Some("tools/list"))
        .collect();
    assert_eq!(
        list_requests[1]
            .params
            .as_ref()
            .and_then(|params| params.get("cursor")),
        Some(&json!("2")),
        "第二页应带上第一页返回的 nextCursor"
    );
    let request = only_request(&upstream);
    let sent = request.body_json();
    let tools = upstream_tools_by_name(&sent);
    for expected in ["mcp__srv__weather", "mcp__srv__search", "mcp__srv__clock"] {
        assert!(
            tools.contains_key(expected),
            "翻页后工具应齐全，缺少 {expected}: {sent}"
        );
    }
}

/// AC-2/AC-6：上游调用未启用（不在本次桥接映射表）的工具名返回统一“工具不存在”错误，不执行工具。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac2_unknown_or_disabled_tool_call_returns_tool_not_found() {
    let mcp = FakeMcp::start(FakeMcpConfig::with_tools(vec![
        weather_tool(),
        search_tool(),
    ]))
    .await;
    let upstream = FakeUpstream::start(vec![UpstreamReply::chat_tool_calls(&[(
        "call_1",
        "mcp__srv__search",
        r#"{"q":"x"}"#,
    )])])
    .await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let body = mcp_request(
        MODEL,
        SERVER,
        &mcp.url(),
        json!({"weather": {"enabled": true}, "search": {"enabled": false}}),
        Some(false),
    );
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    assert_error_envelope(
        status,
        &bytes,
        400,
        "invalid_request_error",
        "MCP tool not found",
    );
    assert!(
        mcp.tool_calls().is_empty(),
        "未启用工具不得触发 MCP tools/call"
    );
    assert_eq!(upstream.request_count(), 1, "上游只应有发起调用的那一轮");
}

/// AC-2 历史守卫：普通非 MCP 工具与普通请求的转换行为不变；开关开着也不连 MCP 服务器。
#[tokio::test]
async fn ac2_normal_tools_and_non_mcp_request_unchanged() {
    let mcp = FakeMcp::start(FakeMcpConfig::with_tools(vec![weather_tool()])).await;
    let upstream = FakeUpstream::start(vec![
        UpstreamReply::chat_text("正常工具"),
        UpstreamReply::chat_text("普通请求"),
    ])
    .await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;

    let with_tools = json!({
        "model": MODEL,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "算一下"}],
        "tools": [local_calc_tool()]
    });
    let (status, _headers, bytes) = post_messages(&harness.gw, &with_tools).await;
    assert_eq!(
        status,
        200,
        "普通工具请求应成功: {}",
        String::from_utf8_lossy(&bytes)
    );
    let request = &upstream.requests()[0];
    let sent = request.body_json();
    assert_eq!(
        sent["tools"],
        json!([{
            "type": "function",
            "function": {
                "name": "local_calc",
                "description": "本地计算",
                "parameters": {
                    "type": "object",
                    "properties": {"expr": {"type": "string"}},
                    "required": ["expr"]
                }
            }
        }]),
        "普通工具定义转换规则应保持不变: {sent}"
    );
    assert_upstream_has_no_mcp_fields(&sent);

    let plain = json!({
        "model": MODEL,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "你好"}]
    });
    let (status, _headers, _bytes) = post_messages(&harness.gw, &plain).await;
    assert_eq!(status, 200);
    let sent = upstream.requests()[1].body_json();
    assert_eq!(
        sent["messages"],
        json!([{"role": "user", "content": "你好"}])
    );
    assert!(sent.get("tools").is_none(), "普通请求不应带 tools: {sent}");
    assert_upstream_has_no_mcp_fields(&sent);
    assert_eq!(mcp.connections(), 0, "无 MCP 声明的请求不得连接 MCP 服务器");
}

// ─── AC-3：工具调用循环 ──────────────────────────────────────────────────────

/// AC-3：单个 MCP 工具调用按原名与参数执行一次，文本结果回传上游，图片丢弃并记诊断。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac3_single_tool_call_executes_mcp_once_and_sends_text_result() {
    let cfg = FakeMcpConfig::with_tools(vec![weather_tool()]).tool_reply(
        "weather",
        ToolCallReply::Content(vec![
            json!({"type": "text", "text": "北京 晴 12 度"}),
            image_block(),
        ]),
    );
    let mcp = FakeMcp::start(cfg).await;
    let upstream = FakeUpstream::start(vec![
        UpstreamReply::chat_tool_calls(&[("call_1", "mcp__srv__weather", r#"{"city":"北京"}"#)]),
        UpstreamReply::chat_text("北京今天晴"),
    ])
    .await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let body = mcp_request(MODEL, SERVER, &mcp.url(), json!({}), None);
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    assert_eq!(
        status,
        200,
        "单调用循环应成功: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(response_text(&json_of(&bytes)), "北京今天晴");

    let calls = mcp.tool_calls();
    assert_eq!(calls.len(), 1, "同一调用只能执行一次");
    assert_eq!(calls[0].tool_name(), Some("weather"));
    assert_eq!(calls[0].arguments(), Some(&json!({"city": "北京"})));

    let requests = upstream.requests();
    assert_eq!(requests.len(), 2, "应上游一轮调用、一轮最终回答");
    assert!(
        upstream_tools_by_name(&requests[0].body_json()).contains_key("mcp__srv__weather"),
        "第一轮上游应收到映射工具"
    );
    let second = requests[1].body_json();
    let messages = second["messages"].as_array().expect("messages 是数组");
    let assistant_index = messages
        .iter()
        .position(|message| message.get("tool_calls").is_some())
        .expect("第二轮回传应含 assistant tool_calls");
    let tool_calls = messages[assistant_index]["tool_calls"]
        .as_array()
        .expect("tool_calls 是数组");
    assert_eq!(tool_calls.len(), 1, "只应回传一个工具调用: {second}");
    assert_eq!(tool_calls[0]["id"], "call_1");
    assert_eq!(tool_calls[0]["function"]["name"], "mcp__srv__weather");
    let arguments: Value = serde_json::from_str(
        tool_calls[0]["function"]["arguments"]
            .as_str()
            .expect("arguments 是 JSON 字符串"),
    )
    .expect("arguments 可解析");
    assert_eq!(arguments, json!({"city": "北京"}));
    let tool_message = messages
        .iter()
        .find(|message| message["role"] == "tool" && message["tool_call_id"] == "call_1")
        .expect("应追加对应 role:tool 消息");
    assert_eq!(
        tool_message["content"], "北京 晴 12 度",
        "文本结果应回传上游且图片不得原样发送"
    );
    assert!(
        messages
            .iter()
            .position(|message| message == tool_message)
            .expect("位置")
            > assistant_index,
        "tool 消息应在 assistant tool_calls 之后"
    );

    let (log, diags) = log_and_diagnostics(&harness.gw).await;
    assert_no_sentinels(&requests[1].raw_text(), &[IMAGE_SENTINEL], "第二轮上游请求");
    assert_no_sentinels(
        &String::from_utf8_lossy(&bytes),
        &[IMAGE_SENTINEL],
        "客户端响应",
    );
    assert_no_sentinels(&log, &[IMAGE_SENTINEL], "网关日志");
    assert!(
        has_nontext_content_diagnostic(&diags, 1),
        "图片结果块丢弃应记诊断（content[1]）: {diags:?}"
    );
    assert_eq!(mcp.tool_calls().len(), 1, "最终回答后不得再次调用工具");
}

/// AC-3：一轮多调用与连续多轮循环；空结果回传空串；每个调用恰执行一次；
/// 最终回答后不再请求上游或工具。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac3_multi_round_multiple_calls_no_repeat_and_empty_result() {
    let cfg = FakeMcpConfig::with_tools(vec![weather_tool(), search_tool(), clock_tool()])
        .tool_reply(
            "weather",
            ToolCallReply::Content(vec![json!({"type": "text", "text": "晴"})]),
        )
        .tool_reply("search", ToolCallReply::Content(vec![]))
        .tool_reply(
            "clock",
            ToolCallReply::Content(vec![json!({"type": "text", "text": "12:00"})]),
        );
    let mcp = FakeMcp::start(cfg).await;
    let upstream = FakeUpstream::start(vec![
        UpstreamReply::chat_tool_calls(&[
            ("call_a", "mcp__srv__weather", r#"{"city":"北京"}"#),
            ("call_b", "mcp__srv__search", r#"{"q":"天气"}"#),
        ]),
        UpstreamReply::chat_tool_calls(&[("call_c", "mcp__srv__clock", "{}")]),
        UpstreamReply::chat_text("全部完成"),
    ])
    .await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let body = mcp_request(MODEL, SERVER, &mcp.url(), json!({}), None);
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    assert_eq!(
        status,
        200,
        "多轮循环应成功: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(response_text(&json_of(&bytes)), "全部完成");

    let calls = mcp.tool_calls();
    assert_eq!(calls.len(), 3, "三个调用各执行一次: {calls:?}");
    assert_eq!(
        calls
            .iter()
            .map(|call| call.tool_name().unwrap_or_default())
            .collect::<Vec<_>>(),
        vec!["weather", "search", "clock"]
    );
    assert_eq!(calls[0].arguments(), Some(&json!({"city": "北京"})));
    assert_eq!(calls[1].arguments(), Some(&json!({"q": "天气"})));
    assert_eq!(calls[2].arguments(), Some(&json!({})));

    let requests = upstream.requests();
    assert_eq!(requests.len(), 3, "应三轮上游请求后结束");

    let second = requests[1].body_json();
    let messages = second["messages"].as_array().expect("messages");
    let assistant_index = messages
        .iter()
        .position(|message| message.get("tool_calls").is_some())
        .expect("第二轮应含 tool_calls");
    let tool_calls = messages[assistant_index]["tool_calls"]
        .as_array()
        .expect("tool_calls");
    assert_eq!(
        tool_calls
            .iter()
            .map(|call| call["id"].as_str().unwrap_or_default())
            .collect::<Vec<_>>(),
        vec!["call_a", "call_b"]
    );
    let first_tool_index = messages
        .iter()
        .position(|message| message["role"] == "tool" && message["tool_call_id"] == "call_a")
        .expect("call_a 的结果消息");
    let second_tool_index = messages
        .iter()
        .position(|message| message["role"] == "tool" && message["tool_call_id"] == "call_b")
        .expect("call_b 的结果消息");
    assert_eq!(messages[first_tool_index]["content"], "晴");
    assert_eq!(
        messages[second_tool_index]["content"], "",
        "空结果应回传空串"
    );
    assert!(first_tool_index > assistant_index && second_tool_index > first_tool_index);
    assert_eq!(
        messages
            .iter()
            .filter(|message| message["role"] == "tool" && message["tool_call_id"] == "call_a")
            .count(),
        1,
        "已返回结果的调用不得重复追加"
    );

    let third = requests[2].body_json();
    let third_messages = third["messages"].as_array().expect("messages");
    assert!(
        third_messages
            .iter()
            .any(|message| message["role"] == "tool"
                && message["tool_call_id"] == "call_c"
                && message["content"] == "12:00"),
        "第三轮应带上第三轮结果: {third}"
    );
    assert_eq!(mcp.tool_calls().len(), 3, "最终回答后不得再调用工具");
    assert_eq!(upstream.request_count(), 3, "最终回答后不得再请求上游");
}

// ─── AC-4：响应形状与历史回放 ────────────────────────────────────────────────

/// AC-4/AC-3：一轮混有普通工具调用时，MCP 调用仍执行一次，但整轮按响应形状返回
/// （mcp_tool_use → mcp_tool_result → 普通 tool_use），stop_reason=tool_use，不进入下一轮。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac4_mixed_ordinary_tool_returns_tool_use_without_next_round() {
    let cfg = FakeMcpConfig::with_tools(vec![weather_tool()]).tool_reply(
        "weather",
        ToolCallReply::Content(vec![json!({"type": "text", "text": "晴"})]),
    );
    let mcp = FakeMcp::start(cfg).await;
    let upstream = FakeUpstream::start(vec![UpstreamReply::chat_tool_calls(&[
        ("call_m", "mcp__srv__weather", r#"{"city":"上海"}"#),
        ("call_n", "local_calc", r#"{"expr":"1+1"}"#),
    ])])
    .await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let mut body = mcp_request(MODEL, SERVER, &mcp.url(), json!({}), None);
    body["tools"]
        .as_array_mut()
        .expect("tools")
        .push(local_calc_tool());
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    assert_eq!(
        status,
        200,
        "混合工具调用应返回 200: {}",
        String::from_utf8_lossy(&bytes)
    );
    let response = json_of(&bytes);
    assert_eq!(response["stop_reason"], "tool_use");
    let blocks = response["content"].as_array().expect("content 是数组");
    let kinds: Vec<&str> = blocks
        .iter()
        .map(|block| block["type"].as_str().unwrap_or_default())
        .collect();
    assert_eq!(
        kinds,
        vec!["mcp_tool_use", "mcp_tool_result", "tool_use"],
        "顺序应为桥接调用、对应结果、普通调用: {response}"
    );
    assert_eq!(blocks[0]["name"], "weather");
    assert_eq!(blocks[0]["server_name"], SERVER);
    assert_eq!(blocks[0]["input"], json!({"city": "上海"}));
    assert_eq!(blocks[1]["tool_use_id"], blocks[0]["id"]);
    assert_eq!(
        blocks[1]["content"],
        json!([{"type": "text", "text": "晴"}])
    );
    assert_eq!(blocks[2]["name"], "local_calc");
    assert_eq!(blocks[2]["input"], json!({"expr": "1+1"}));
    assert_eq!(blocks[2]["id"], "call_n");
    assert_eq!(mcp.tool_calls().len(), 1);
    assert_eq!(upstream.request_count(), 1, "混入普通调用时不得进入下一轮");
}

/// AC-4：非流式响应按 Anthropic 形状返回全部调用再对应结果，最后是最终回答；
/// 图片结果丢弃并记诊断；usage 各轮累加。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac4_response_contains_ordered_mcp_blocks_and_accumulated_usage() {
    let cfg = FakeMcpConfig::with_tools(vec![weather_tool(), clock_tool()])
        .tool_reply(
            "weather",
            ToolCallReply::Content(vec![
                json!({"type": "text", "text": "第一行"}),
                json!({"type": "text", "text": "第二行"}),
                image_block(),
            ]),
        )
        .tool_reply(
            "clock",
            ToolCallReply::Content(vec![json!({"type": "text", "text": "12:00"})]),
        );
    let mcp = FakeMcp::start(cfg).await;
    let upstream = FakeUpstream::start(vec![
        UpstreamReply::chat_tool_calls(&[
            ("call_1", "mcp__srv__weather", r#"{"city":"北京"}"#),
            ("call_2", "mcp__srv__clock", "{}"),
        ]),
        UpstreamReply::chat_text("最终回答"),
    ])
    .await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let body = mcp_request(MODEL, SERVER, &mcp.url(), json!({}), None);
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    assert_eq!(
        status,
        200,
        "响应拼装应成功: {}",
        String::from_utf8_lossy(&bytes)
    );
    let response = json_of(&bytes);
    assert_eq!(response["type"], "message");
    assert_eq!(response["stop_reason"], "end_turn");
    assert_eq!(response["usage"]["input_tokens"], 16);
    assert_eq!(response["usage"]["output_tokens"], 8);
    assert_eq!(response["usage"]["cache_read_input_tokens"], 4);

    let blocks = response["content"].as_array().expect("content 是数组");
    let kinds: Vec<&str> = blocks
        .iter()
        .map(|block| block["type"].as_str().unwrap_or_default())
        .collect();
    assert_eq!(
        kinds,
        vec![
            "mcp_tool_use",
            "mcp_tool_use",
            "mcp_tool_result",
            "mcp_tool_result",
            "text"
        ],
        "应为全部调用后跟对应结果，最后是最终回答: {response}"
    );
    let use_weather = &blocks[0];
    let use_clock = &blocks[1];
    assert_eq!(use_weather["name"], "weather");
    assert_eq!(use_weather["server_name"], SERVER);
    assert_eq!(use_weather["input"], json!({"city": "北京"}));
    assert_eq!(use_clock["name"], "clock");
    assert_eq!(use_clock["server_name"], SERVER);
    assert_eq!(use_clock["input"], json!({}));
    let id_weather = use_weather["id"].as_str().expect("id");
    let id_clock = use_clock["id"].as_str().expect("id");
    assert!(id_weather.starts_with("mcptoolu_"), "{id_weather}");
    assert!(id_clock.starts_with("mcptoolu_"), "{id_clock}");
    assert_ne!(id_weather, id_clock, "mcp_tool_use.id 整条响应不得重复");

    let result_weather = &blocks[2];
    let result_clock = &blocks[3];
    assert_eq!(result_weather["tool_use_id"], id_weather);
    assert_eq!(result_weather["is_error"], false);
    assert_eq!(
        result_weather["content"],
        json!([
            {"type": "text", "text": "第一行"},
            {"type": "text", "text": "第二行"}
        ]),
        "结果只保留文本块且按 MCP 返回顺序"
    );
    assert_eq!(result_clock["tool_use_id"], id_clock);
    assert_eq!(result_clock["is_error"], false);
    assert_eq!(
        result_clock["content"],
        json!([{"type": "text", "text": "12:00"}])
    );
    assert_eq!(blocks[4]["text"], "最终回答");

    let requests = upstream.requests();
    let messages = requests[1].body_json()["messages"]
        .as_array()
        .expect("messages")
        .clone();
    let weather_tool_msg = messages
        .iter()
        .find(|message| message["role"] == "tool" && message["tool_call_id"] == "call_1")
        .expect("weather tool 消息");
    assert_eq!(
        weather_tool_msg["content"], "第一行\n第二行",
        "多段文本以换行拼接到上游"
    );
    let clock_tool_msg = messages
        .iter()
        .find(|message| message["role"] == "tool" && message["tool_call_id"] == "call_2")
        .expect("clock tool 消息");
    assert_eq!(clock_tool_msg["content"], "12:00");

    let (log, diags) = log_and_diagnostics(&harness.gw).await;
    assert_no_sentinels(
        &String::from_utf8_lossy(&bytes),
        &[IMAGE_SENTINEL],
        "客户端响应",
    );
    assert_no_sentinels(&log, &[IMAGE_SENTINEL], "网关日志");
    assert!(
        has_nontext_content_diagnostic(&diags, 2),
        "图片结果块丢弃应记诊断（content[2]）: {diags:?}"
    );
}

/// AC-4（blocked by #350）：把上一轮响应内容原样作为下一轮历史经桥接回放，
/// 应以同消息主口径配对并映射为上游函数名，继续得到回答。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac4_history_replay_same_assistant_message_roundtrip() {
    let cfg = FakeMcpConfig::with_tools(vec![weather_tool()]).tool_reply(
        "weather",
        ToolCallReply::Content(vec![json!({"type": "text", "text": "北京 晴 12 度"})]),
    );
    let mcp = FakeMcp::start(cfg).await;
    let upstream = FakeUpstream::start(vec![
        UpstreamReply::chat_tool_calls(&[("call_1", "mcp__srv__weather", r#"{"city":"北京"}"#)]),
        UpstreamReply::chat_text("第一轮结束"),
        UpstreamReply::chat_text("继续回答"),
    ])
    .await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let first_request = mcp_request(MODEL, SERVER, &mcp.url(), json!({}), None);
    let (status, _headers, bytes) = post_messages(&harness.gw, &first_request).await;
    assert_eq!(
        status,
        200,
        "第一轮应成功: {}",
        String::from_utf8_lossy(&bytes)
    );
    let first_response = json_of(&bytes);
    let blocks = first_response["content"].as_array().expect("content");
    let mcp_use = blocks
        .iter()
        .find(|block| block["type"] == "mcp_tool_use")
        .expect("第一轮响应应含 mcp_tool_use");
    let mcp_use_id = mcp_use["id"].as_str().expect("id").to_string();

    let replay = json!({
        "model": MODEL,
        "max_tokens": 64,
        "messages": [
            {"role": "user", "content": "查北京天气"},
            {"role": "assistant", "content": first_response["content"].clone()},
            {"role": "user", "content": "再说一次"}
        ],
        "mcp_servers": [{"type": "url", "name": SERVER, "url": mcp.url()}],
        "tools": [{"type": "mcp_toolset", "mcp_server_name": SERVER}]
    });
    let (status, _headers, bytes) = post_messages(&harness.gw, &replay).await;
    assert_eq!(
        status,
        200,
        "历史回放应成功: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(response_text(&json_of(&bytes)), "继续回答");

    let requests = upstream.requests();
    assert_eq!(requests.len(), 3, "回放应产生第二轮上游请求");
    let replay_body = requests[2].body_json();
    let replay_raw = requests[2].raw_text();
    assert!(
        !replay_raw.contains("\"type\":\"mcp_tool_use\"")
            && !replay_raw.contains("\"type\":\"mcp_tool_result\""),
        "回放请求不得再带原始 MCP 内容块: {replay_body}"
    );
    let messages = replay_body["messages"].as_array().expect("messages");
    let assistant_index = messages
        .iter()
        .position(|message| message.get("tool_calls").is_some())
        .expect("回放应生成 assistant tool_calls");
    let calls = messages[assistant_index]["tool_calls"]
        .as_array()
        .expect("tool_calls");
    assert_eq!(calls.len(), 1, "回放调用应一对一映射: {replay_body}");
    assert_eq!(calls[0]["id"], mcp_use_id);
    assert_eq!(calls[0]["function"]["name"], "mcp__srv__weather");
    let arguments: Value = serde_json::from_str(
        calls[0]["function"]["arguments"]
            .as_str()
            .expect("arguments"),
    )
    .expect("arguments 可解析");
    assert_eq!(arguments, json!({"city": "北京"}));
    let tool_index = messages
        .iter()
        .position(|message| {
            message["role"] == "tool" && message["tool_call_id"] == mcp_use_id.as_str()
        })
        .expect("回放应生成对应 role:tool 消息");
    assert_eq!(messages[tool_index]["content"], "北京 晴 12 度");
    assert!(tool_index > assistant_index, "tool 消息应在调用之后");
    let final_text_index = messages
        .iter()
        .position(|message| message["role"] == "assistant" && message["content"] == "第一轮结束")
        .expect("结果后的文本应作为后续 assistant 消息");
    assert!(
        final_text_index > tool_index,
        "结果后的文本不得提前到工具消息之前: {replay_body}"
    );
    let followup_index = messages
        .iter()
        .position(|message| message["role"] == "user" && message["content"] == "再说一次")
        .expect("后续用户消息应保留");
    assert!(followup_index > final_text_index);

    assert_eq!(
        mcp.methods()
            .iter()
            .filter(|method| method.as_str() == "initialize")
            .count(),
        2,
        "每请求现连、不跨请求复用会话"
    );
}

/// AC-4（blocked by #350）：兼容口径（结果在紧邻下一条 user 消息）回放，且未启用工具的调用
/// 与配对结果一起丢弃并记诊断，不生成悬空调用或 tool 消息。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac4_history_replay_compat_user_result_and_unmapped_drop() {
    let mcp = FakeMcp::start(FakeMcpConfig::with_tools(vec![
        weather_tool(),
        search_tool(),
    ]))
    .await;
    let upstream = FakeUpstream::start(vec![UpstreamReply::chat_text("历史继续")]).await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let body = json!({
        "model": MODEL,
        "max_tokens": 64,
        "messages": [
            {"role": "user", "content": "查上海天气"},
            {
                "role": "assistant",
                "content": [
                    {"type": "mcp_tool_use", "id": "mcp_ok", "name": "weather", "server_name": SERVER, "input": {"city": "上海"}},
                    {"type": "mcp_tool_use", "id": "mcp_drop", "name": "search", "server_name": SERVER, "input": {"q": "SENTINEL-DROPPED-ARGS"}}
                ]
            },
            {
                "role": "user",
                "content": [
                    {"type": "mcp_tool_result", "tool_use_id": "mcp_ok", "is_error": false, "content": [{"type": "text", "text": "上海 小雨"}]},
                    {"type": "mcp_tool_result", "tool_use_id": "mcp_drop", "is_error": false, "content": [{"type": "text", "text": "SENTINEL-DROPPED-RESULT"}]},
                    {"type": "text", "text": "补充说明"}
                ]
            }
        ],
        "mcp_servers": [{"type": "url", "name": SERVER, "url": mcp.url()}],
        "tools": [{
            "type": "mcp_toolset",
            "mcp_server_name": SERVER,
            "default_config": {"enabled": false},
            "configs": {"weather": {"enabled": true}}
        }]
    });
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    assert_eq!(
        status,
        200,
        "兼容口径历史回放应成功: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(response_text(&json_of(&bytes)), "历史继续");

    let request = only_request(&upstream);
    let sent = request.body_json();
    let raw = request.raw_text();
    assert!(!raw.contains("mcp_drop"), "未启用工具调用不得上送: {sent}");
    assert!(
        !raw.contains("SENTINEL-DROPPED-ARGS") && !raw.contains("SENTINEL-DROPPED-RESULT"),
        "被丢弃块内容不得泄露到上游: {raw}"
    );
    let messages = sent["messages"].as_array().expect("messages");
    let assistant_index = messages
        .iter()
        .position(|message| message.get("tool_calls").is_some())
        .expect("应生成 assistant tool_calls");
    let calls = messages[assistant_index]["tool_calls"]
        .as_array()
        .expect("tool_calls");
    assert_eq!(calls.len(), 1, "只剩启用的 weather 调用: {sent}");
    assert_eq!(calls[0]["id"], "mcp_ok");
    assert_eq!(calls[0]["function"]["name"], "mcp__srv__weather");
    let arguments: Value = serde_json::from_str(
        calls[0]["function"]["arguments"]
            .as_str()
            .expect("arguments"),
    )
    .expect("arguments 可解析");
    assert_eq!(arguments, json!({"city": "上海"}));
    let tool_index = messages
        .iter()
        .position(|message| message["role"] == "tool" && message["tool_call_id"] == "mcp_ok")
        .expect("兼容口径结果应转成 role:tool");
    assert_eq!(messages[tool_index]["content"], "上海 小雨");
    assert!(tool_index > assistant_index);
    let user_text_index = messages
        .iter()
        .position(|message| message["role"] == "user" && message["content"] == "补充说明")
        .expect("结果块之后的用户文本应保留");
    assert!(
        user_text_index > tool_index,
        "结果块之后的文本不得提前到 tool 消息之前: {sent}"
    );
    assert!(mcp.tool_calls().is_empty(), "历史回放不执行 MCP 工具");
    assert!(mcp.methods().contains(&"tools/list".to_string()));

    let (log, diags) = log_and_diagnostics(&harness.gw).await;
    assert_no_sentinels(
        &format!("{raw}\n{}", String::from_utf8_lossy(&bytes)),
        &["SENTINEL-DROPPED-ARGS", "SENTINEL-DROPPED-RESULT"],
        "上游请求与客户端响应",
    );
    assert_no_sentinels(
        &log,
        &["SENTINEL-DROPPED-ARGS", "SENTINEL-DROPPED-RESULT"],
        "网关日志",
    );
    assert!(
        diags.iter().any(|entry| {
            entry.path.starts_with("messages[1].content[1]")
                || entry.path.starts_with("messages[2].content[1]")
        }),
        "未启用工具的调用与结果丢弃应记诊断: {diags:?}"
    );
}

// ─── AC-5：流式一致性 ────────────────────────────────────────────────────────

struct EquivResult {
    summary: ContentSummary,
    events: Vec<SseEvent>,
    raw_body: String,
    log: String,
    diags: Vec<DiagnosticEntry>,
    mcp_calls: Vec<McpRecordedRequest>,
    mcp_methods: Vec<String>,
    upstream_requests: usize,
}

async fn run_equiv_scenario(stream: bool) -> EquivResult {
    let cfg = FakeMcpConfig::with_tools(vec![weather_tool()]).tool_reply(
        "weather",
        ToolCallReply::Content(vec![
            json!({"type": "text", "text": "北京 晴 12 度"}),
            image_block(),
        ]),
    );
    let mcp = FakeMcp::start(cfg).await;
    let calls = [("call_1", "mcp__srv__weather", r#"{"city":"北京"}"#)];
    let replies = if stream {
        vec![
            UpstreamReply::sse(sse_chat_tool_calls(&calls)),
            UpstreamReply::sse(sse_chat_text(&["北京", "今天晴"])),
        ]
    } else {
        vec![
            UpstreamReply::chat_tool_calls(&calls),
            UpstreamReply::chat_text("北京今天晴"),
        ]
    };
    let upstream = FakeUpstream::start(replies).await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let mut body = mcp_request(MODEL, SERVER, &mcp.url(), json!({}), None);
    if stream {
        body["stream"] = json!(true);
    }
    let (status, headers, bytes) = post_messages(&harness.gw, &body).await;
    assert_eq!(
        status,
        200,
        "流式/非流式请求应成功 (stream={stream}): {}",
        String::from_utf8_lossy(&bytes)
    );
    if stream {
        let content_type = headers
            .get("content-type")
            .and_then(|value| value.to_str().ok())
            .unwrap_or_default();
        assert!(
            content_type.starts_with("text/event-stream"),
            "流式响应 content-type 应为 text/event-stream: {content_type}"
        );
    }
    let raw_body = String::from_utf8_lossy(&bytes).to_string();
    let events = if stream {
        parse_anthropic_sse(&raw_body)
    } else {
        Vec::new()
    };
    let summary = if stream {
        summarize_stream(&events)
    } else {
        summarize_non_stream(&json_of(&bytes))
    };
    let (log, diags) = log_and_diagnostics(&harness.gw).await;
    EquivResult {
        summary,
        events,
        raw_body,
        log,
        diags,
        mcp_calls: mcp.tool_calls(),
        mcp_methods: mcp.methods(),
        upstream_requests: upstream.request_count(),
    }
}

fn normalized_uses(uses: &[Value]) -> Vec<Value> {
    uses.iter()
        .map(|block| {
            json!({
                "name": block["name"],
                "server_name": block["server_name"],
                "input": block["input"]
            })
        })
        .collect()
}

fn normalized_results(results: &[Value]) -> Vec<Value> {
    results
        .iter()
        .map(|block| {
            json!({
                "is_error": block["is_error"],
                "content": block["content"]
            })
        })
        .collect()
}

/// AC-5：同一场景流式与非流式语义等价；事件顺序、块序号、无缺失/重复/提前结束；
/// 非文本结果丢弃并记诊断。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac5_stream_events_match_non_stream_semantics() {
    let plain = run_equiv_scenario(false).await;
    let streamed = run_equiv_scenario(true).await;

    assert_eq!(
        plain.summary.kinds,
        vec!["mcp_tool_use", "mcp_tool_result", "text"],
        "非流式块顺序应为调用、结果、最终文本"
    );
    assert_eq!(
        streamed.summary.kinds, plain.summary.kinds,
        "流式块顺序应与非流式等价"
    );
    assert_eq!(plain.summary.text, "北京今天晴");
    assert_eq!(
        streamed.summary.text, plain.summary.text,
        "最终回答应完整重组"
    );
    assert_eq!(streamed.summary.stop_reason, plain.summary.stop_reason);
    assert_eq!(plain.summary.stop_reason.as_deref(), Some("end_turn"));
    assert_eq!(
        normalized_uses(&streamed.summary.mcp_uses),
        normalized_uses(&plain.summary.mcp_uses),
        "流式 mcp_tool_use 的名称/服务器/参数应同非流式"
    );
    assert_eq!(
        normalized_results(&streamed.summary.mcp_results),
        normalized_results(&plain.summary.mcp_results),
        "流式 mcp_tool_result 内容应同非流式"
    );
    assert!(streamed.summary.tool_uses.is_empty());

    let events = &streamed.events;
    assert_eq!(
        events
            .iter()
            .filter(|event| event.event == "message_start")
            .count(),
        1,
        "message_start 全请求只发一次"
    );
    assert_eq!(
        events
            .iter()
            .filter(|event| event.event == "message_stop")
            .count(),
        1,
        "message_stop 应恰好一次"
    );
    assert_eq!(
        events
            .iter()
            .filter(|event| event.event == "message_delta")
            .count(),
        1
    );
    let starts: Vec<u64> = events
        .iter()
        .filter(|event| event.event == "content_block_start")
        .map(|event| event.data["index"].as_u64().expect("index"))
        .collect();
    assert_eq!(
        starts,
        vec![0, 1, 2],
        "内容块序号应跨轮严格递增: {starts:?}"
    );
    let stops: Vec<u64> = events
        .iter()
        .filter(|event| event.event == "content_block_stop")
        .map(|event| event.data["index"].as_u64().expect("index"))
        .collect();
    assert_eq!(stops, vec![0, 1, 2], "每个内容块都应有对应 stop: {stops:?}");
    assert!(
        events.iter().any(|event| {
            event.event == "content_block_delta"
                && event.data["index"] == 0
                && event.data["delta"]["type"] == "input_json_delta"
        }),
        "mcp_tool_use 参数应以 input_json_delta 流出"
    );
    assert!(
        events.iter().any(|event| {
            event.event == "content_block_delta"
                && event.data["index"] == 2
                && event.data["delta"]["type"] == "text_delta"
        }),
        "最终回答应以 text_delta 流出"
    );
    assert_eq!(
        events.last().map(|event| event.event.as_str()),
        Some("message_stop"),
        "message_stop 必须是最后一帧"
    );
    assert!(
        !events.iter().any(|event| event.event == "error"),
        "正常流式不应出现 error 帧"
    );

    for scenario in [&plain, &streamed] {
        assert_eq!(
            scenario.mcp_calls.len(),
            1,
            "流式/非流式工具调用都应执行一次"
        );
        assert_eq!(scenario.upstream_requests, 2);
        assert!(scenario.mcp_methods.contains(&"tools/list".to_string()));
        assert_no_sentinels(&scenario.raw_body, &[IMAGE_SENTINEL], "客户端响应");
        assert_no_sentinels(&scenario.log, &[IMAGE_SENTINEL], "网关日志");
        assert!(
            has_nontext_content_diagnostic(&scenario.diags, 1),
            "非文本结果丢弃应记诊断: {:?}",
            scenario.diags
        );
    }
}

/// AC-5/AC-6：流式循环中 MCP 工具执行失败只发一帧 `event: error` 后关流，不补 message_stop。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac5_stream_mid_loop_mcp_failure_emits_single_error_frame() {
    let cfg = FakeMcpConfig::with_tools(vec![weather_tool()]).tool_reply(
        "weather",
        ToolCallReply::IsError(vec![json!({"type": "text", "text": "SENTINEL-RAW-ERROR"})]),
    );
    let mcp = FakeMcp::start(cfg).await;
    let upstream = FakeUpstream::start(vec![UpstreamReply::sse(sse_chat_tool_calls(&[(
        "call_1",
        "mcp__srv__weather",
        r#"{"city":"北京"}"#,
    )]))])
    .await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let mut body = mcp_request(MODEL, SERVER, &mcp.url(), json!({}), None);
    body["stream"] = json!(true);
    let (status, headers, bytes) = post_messages(&harness.gw, &body).await;
    assert_eq!(
        status,
        200,
        "流已开始后失败应仍在 SSE 流内报错: {}",
        String::from_utf8_lossy(&bytes)
    );
    let content_type = headers
        .get("content-type")
        .and_then(|value| value.to_str().ok())
        .unwrap_or_default();
    assert!(
        content_type.starts_with("text/event-stream"),
        "{content_type}"
    );
    let raw = String::from_utf8_lossy(&bytes).to_string();
    let events = parse_anthropic_sse(&raw);
    let error_events: Vec<&SseEvent> = events
        .iter()
        .filter(|event| event.event == "error")
        .collect();
    assert_eq!(error_events.len(), 1, "失败只发一帧 event: error: {raw}");
    let envelope = &error_events[0].data;
    assert_eq!(envelope["type"], "error", "{envelope}");
    assert_eq!(envelope["error"]["type"], "api_error", "{envelope}");
    assert_eq!(
        envelope["error"]["message"], "MCP tool execution failed",
        "{envelope}"
    );
    assert!(
        !events.iter().any(|event| event.event == "message_stop"),
        "失败后不得补 message_stop: {raw}"
    );
    assert_eq!(
        events.iter().filter(|event| event.event == "error").count(),
        1,
        "error 帧不得重复"
    );
    let (log, _diags) = log_and_diagnostics(&harness.gw).await;
    assert_no_sentinels(&raw, &["SENTINEL-RAW-ERROR"], "流式响应");
    assert_no_sentinels(&log, &["SENTINEL-RAW-ERROR"], "网关日志");
}

// ─── AC-6：错误信封与零泄露 ──────────────────────────────────────────────────

/// AC-6：MCP 服务器连接失败返回 502 统一信封、不泄露地址/令牌，且不影响其他正常请求。
#[tokio::test]
async fn ac6_connection_failure_classified_without_leaks_and_isolated() {
    // 接受连接后立即关闭（TLS 握手未完成即断开），确定性制造“MCP 服务器连接失败”，
    // 避免临时端口竞态。
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("绑定立即断开的假服务器");
    let addr = listener.local_addr().expect("地址");
    mcp_bridge_support::allow_test_origin(&addr.to_string());
    let drop_handle = tokio::spawn(async move {
        loop {
            let Ok((tcp, _)) = listener.accept().await else {
                break;
            };
            drop(tcp);
        }
    });
    let mcp_url = format!("https://{addr}/SENTINEL-MCP-URL-PATH");
    let upstream = FakeUpstream::start(vec![UpstreamReply::chat_text("正常回答")]).await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let mut body = mcp_request(MODEL, SERVER, &mcp_url, json!({}), None);
    body["mcp_servers"][0]["authorization_token"] = json!(TOKEN_SENTINEL);
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    let raw = assert_error_envelope(
        status,
        &bytes,
        502,
        "api_error",
        "MCP server connection failed",
    );
    assert_no_sentinels(&raw, &["SENTINEL-MCP-URL-PATH", TOKEN_SENTINEL], "错误响应");
    assert_eq!(upstream.request_count(), 0, "连接失败不得请求上游");
    let (log, _diags) = log_and_diagnostics(&harness.gw).await;
    assert_no_sentinels(&log, &["SENTINEL-MCP-URL-PATH", TOKEN_SENTINEL], "网关日志");

    // 失败后其他正常请求不受影响。
    let normal = json!({
        "model": MODEL,
        "max_tokens": 32,
        "messages": [{"role": "user", "content": "你好"}]
    });
    let (status, _headers, bytes) = post_messages(&harness.gw, &normal).await;
    assert_eq!(
        status,
        200,
        "失败后正常请求应不受影响: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(response_text(&json_of(&bytes)), "正常回答");
    assert_eq!(upstream.request_count(), 1, "只有正常请求到达上游");
    assert_upstream_has_no_mcp_fields(&upstream.requests()[0].body_json());
    drop_handle.abort();
}

/// AC-6：授权失败（401/403）与工具发现失败（HTTP 500 / JSON-RPC 错误）分类明确且零泄露。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac6_auth_and_discovery_failures_classified_without_leaks() {
    let cases: Vec<(&str, FakeMcpConfig, u16, &str, &str)> = vec![
        (
            "授权 401",
            FakeMcpConfig {
                auth_status: Some(401),
                ..FakeMcpConfig::with_tools(vec![weather_tool()])
            },
            401,
            "authentication_error",
            "MCP server authorization failed",
        ),
        (
            "授权 403",
            FakeMcpConfig {
                auth_status: Some(403),
                ..FakeMcpConfig::with_tools(vec![weather_tool()])
            },
            401,
            "authentication_error",
            "MCP server authorization failed",
        ),
        (
            "发现 HTTP 500",
            FakeMcpConfig {
                initialize_status: Some(500),
                ..FakeMcpConfig::with_tools(vec![weather_tool()])
            },
            502,
            "api_error",
            "MCP tool discovery failed",
        ),
        (
            "发现 tools/list 失败",
            FakeMcpConfig {
                tools_list_status: Some(502),
                ..FakeMcpConfig::with_tools(vec![weather_tool()])
            },
            502,
            "api_error",
            "MCP tool discovery failed",
        ),
        (
            "发现 JSON-RPC 错误",
            FakeMcpConfig {
                tools_list_rpc_error: Some((-32603, "SENTINEL-MCP-DISCOVERY-RPC".to_string())),
                ..FakeMcpConfig::with_tools(vec![weather_tool()])
            },
            502,
            "api_error",
            "MCP tool discovery failed",
        ),
    ];
    for (label, cfg, expected_status, expected_type, expected_message) in cases {
        let outcome = run_error_case(cfg, "/SENTINEL-MCP-URL-PATH", Vec::new()).await;
        let raw = assert_error_envelope(
            outcome.status,
            &outcome.body,
            expected_status,
            expected_type,
            expected_message,
        );
        assert_eq!(
            outcome.upstream_requests, 0,
            "{label}: 发现阶段失败不得请求上游"
        );
        assert!(
            outcome.mcp_connections >= 1,
            "{label}: 应实际尝试连接过 MCP 服务器"
        );
        let sentinels = [
            "SENTINEL-MCP-URL-PATH",
            TOKEN_SENTINEL,
            "SENTINEL-MCP-AUTH-RAW",
            "SENTINEL-MCP-DISCOVERY-RAW",
            "SENTINEL-MCP-DISCOVERY-RPC",
        ];
        assert_no_sentinels(&raw, &sentinels, label);
        assert_no_sentinels(&outcome.log, &sentinels, label);
    }
}

struct ToolErrorCase {
    label: &'static str,
    cfg: FakeMcpConfig,
    replies: Vec<UpstreamReply>,
    expected_status: u16,
    expected_type: &'static str,
    expected_message: &'static str,
    expected_calls: usize,
}

/// AC-6：工具不存在（MCP -32602 / 未提供工具名）与工具执行失败（isError / HTTP 5xx）
/// 分类明确，不泄露原始错误、参数或结果内容；同一调用不重复。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac6_tool_failures_and_unknown_tool_classified_without_leaks() {
    let tool_call = [("call_1", "mcp__srv__weather", r#"{"city":"SENTINEL-ARGS"}"#)];
    let cases = vec![
        ToolErrorCase {
            label: "MCP -32602 工具不存在",
            cfg: FakeMcpConfig::with_tools(vec![weather_tool()]).tool_reply(
                "weather",
                ToolCallReply::RpcError {
                    code: -32602,
                    message: "SENTINEL-RAW-ERROR".to_string(),
                },
            ),
            replies: vec![UpstreamReply::chat_tool_calls(&tool_call)],
            expected_status: 400,
            expected_type: "invalid_request_error",
            expected_message: "MCP tool not found",
            expected_calls: 1,
        },
        ToolErrorCase {
            label: "MCP isError:true",
            cfg: FakeMcpConfig::with_tools(vec![weather_tool()]).tool_reply(
                "weather",
                ToolCallReply::IsError(vec![json!({"type": "text", "text": "SENTINEL-RAW-ERROR"})]),
            ),
            replies: vec![UpstreamReply::chat_tool_calls(&tool_call)],
            expected_status: 502,
            expected_type: "api_error",
            expected_message: "MCP tool execution failed",
            expected_calls: 1,
        },
        ToolErrorCase {
            label: "MCP tools/call HTTP 500",
            cfg: FakeMcpConfig::with_tools(vec![weather_tool()]).tool_reply(
                "weather",
                ToolCallReply::HttpStatus {
                    status: 500,
                    body: r#"{"error":"SENTINEL-RAW-ERROR"}"#.to_string(),
                },
            ),
            replies: vec![UpstreamReply::chat_tool_calls(&tool_call)],
            expected_status: 502,
            expected_type: "api_error",
            expected_message: "MCP tool execution failed",
            expected_calls: 1,
        },
        ToolErrorCase {
            label: "上游调用未提供的工具名",
            cfg: FakeMcpConfig::with_tools(vec![weather_tool()]),
            replies: vec![UpstreamReply::chat_tool_calls(&[(
                "call_1",
                "mcp__srv__ghost",
                r#"{"city":"SENTINEL-ARGS"}"#,
            )])],
            expected_status: 400,
            expected_type: "invalid_request_error",
            expected_message: "MCP tool not found",
            expected_calls: 0,
        },
    ];
    for case in cases {
        let label = case.label;
        let outcome = run_error_case(case.cfg, "/mcp", case.replies).await;
        let raw = assert_error_envelope(
            outcome.status,
            &outcome.body,
            case.expected_status,
            case.expected_type,
            case.expected_message,
        );
        assert_eq!(
            outcome.mcp_calls.len(),
            case.expected_calls,
            "{label}: MCP tools/call 次数不符"
        );
        assert_eq!(outcome.upstream_requests, 1, "{label}: 应只请求上游一轮");
        let sentinels = [TOKEN_SENTINEL, "SENTINEL-RAW-ERROR", "SENTINEL-ARGS"];
        assert_no_sentinels(&raw, &sentinels, label);
        assert_no_sentinels(&outcome.log, &sentinels, label);
    }
}

/// AC-6：循环内上游错误沿用既有映射（3xx 转 502 并遮蔽上游 URL），失败后其他请求不受影响。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac6_upstream_error_in_loop_and_isolation() {
    let mcp = FakeMcp::start(FakeMcpConfig::with_tools(vec![weather_tool()])).await;
    let upstream = FakeUpstream::start(vec![
        UpstreamReply {
            status: 302,
            content_type: "application/json".to_string(),
            headers: vec![(
                "location".to_string(),
                "https://SENTINEL-UPSTREAM-URL/secret".to_string(),
            )],
            body: Vec::new(),
        },
        UpstreamReply::chat_text("恢复正常"),
    ])
    .await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let body = mcp_request(MODEL, SERVER, &mcp.url(), json!({}), None);
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    let raw = assert_error_envelope(
        status,
        &bytes,
        502,
        "api_error",
        "upstream returned a redirect response",
    );
    assert_no_sentinels(&raw, &["SENTINEL-UPSTREAM-URL"], "错误响应");
    let methods_after_error = mcp.methods().len();
    let (log, _diags) = log_and_diagnostics(&harness.gw).await;
    assert_no_sentinels(&log, &["SENTINEL-UPSTREAM-URL"], "网关日志");

    let normal = json!({
        "model": MODEL,
        "max_tokens": 32,
        "messages": [{"role": "user", "content": "你好"}]
    });
    let (status, _headers, bytes) = post_messages(&harness.gw, &normal).await;
    assert_eq!(
        status,
        200,
        "上游错误后正常请求应不受影响: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(response_text(&json_of(&bytes)), "恢复正常");
    assert_eq!(upstream.request_count(), 2);
    assert_eq!(
        mcp.methods().len(),
        methods_after_error,
        "无 MCP 声明的正常请求不得连接 MCP 服务器"
    );
}

// ─── AC-7：仅 HTTPS 与声明校验 ───────────────────────────────────────────────

/// AC-7：明文 HTTP 与其他非 https 地址在发起任何连接前被拒（400 固定文案），
/// 明文假服务器未收到连接或请求；混合声明整体拒绝，HTTPS 服务器也不得收到连接。
#[tokio::test]
async fn ac7_plaintext_http_urls_rejected_before_connection() {
    let recorder = PlainHttpRecorder::start().await;
    let mcp = FakeMcp::start(FakeMcpConfig::with_tools(vec![weather_tool()])).await;
    let upstream = FakeUpstream::start(Vec::new()).await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let urls = vec![
        recorder.url_with_path("/SENTINEL-PLAIN-PATH"),
        "HTTP://MCP.EXAMPLE.TEST/mcp".to_string(),
        "http://mcp.example.test:443/mcp".to_string(),
        "http://[::1]:8080/mcp".to_string(),
        "http://127.0.0.1:443/mcp".to_string(),
        "ftp://mcp.example.test/mcp".to_string(),
        "mcp.example.test/mcp".to_string(),
    ];
    let mut responses = Vec::new();
    for url in &urls {
        let mut body = mcp_request(MODEL, SERVER, url, json!({}), None);
        body["mcp_servers"][0]["authorization_token"] = json!(TOKEN_SENTINEL);
        let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
        responses.push(assert_error_envelope(
            status,
            &bytes,
            400,
            "invalid_request_error",
            "MCP server URL must use https",
        ));
    }
    assert_eq!(recorder.connections(), 0, "明文 HTTP 假服务器不得收到连接");
    assert!(
        recorder.bytes().is_empty(),
        "明文 HTTP 假服务器不得收到请求字节"
    );
    assert_eq!(mcp.connections(), 0, "被拒绝的请求不得连接任何 MCP 服务器");
    assert_eq!(upstream.request_count(), 0, "URL 校验失败不得请求上游");

    let mixed = json!({
        "model": MODEL,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "混合声明"}],
        "mcp_servers": [
            {"type": "url", "name": SERVER, "url": mcp.url()},
            {"type": "url", "name": "plain", "url": recorder.url_with_path("/SENTINEL-PLAIN-MIXED")}
        ],
        "tools": [
            {"type": "mcp_toolset", "mcp_server_name": SERVER},
            {"type": "mcp_toolset", "mcp_server_name": "plain"}
        ]
    });
    let (status, _headers, bytes) = post_messages(&harness.gw, &mixed).await;
    let raw = assert_error_envelope(
        status,
        &bytes,
        400,
        "invalid_request_error",
        "MCP server URL must use https",
    );
    assert_no_sentinels(
        &raw,
        &[TOKEN_SENTINEL, "SENTINEL-PLAIN-MIXED"],
        "混合声明响应",
    );
    assert_eq!(
        mcp.connections(),
        0,
        "混合声明整体拒绝，HTTPS 服务器也不得收到连接"
    );
    assert_eq!(recorder.connections(), 0, "混合声明不得连接明文服务器");
    assert_eq!(upstream.request_count(), 0);

    let (log, _diags) = log_and_diagnostics(&harness.gw).await;
    for raw in &responses {
        assert_no_sentinels(
            raw,
            &[
                TOKEN_SENTINEL,
                "SENTINEL-PLAIN-PATH",
                "mcp.example.test",
                "MCP.EXAMPLE.TEST",
            ],
            "错误响应",
        );
    }
    assert_no_sentinels(
        &log,
        &[
            TOKEN_SENTINEL,
            "SENTINEL-PLAIN-PATH",
            "mcp.example.test",
            "MCP.EXAMPLE.TEST",
        ],
        "网关日志",
    );
}

/// AC-7：HTTPS 地址可进入桥接连接与工具发现流程（含协议大小写不敏感），上游收到映射工具。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac7_https_url_enters_discovery_and_tools_reach_upstream() {
    let mcp = FakeMcp::start(FakeMcpConfig::with_tools(vec![weather_tool()])).await;
    let upstream = FakeUpstream::start(vec![
        UpstreamReply::chat_text("查到了"),
        UpstreamReply::chat_text("大写协议也查到了"),
    ])
    .await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let first = mcp_request(MODEL, SERVER, &mcp.url(), json!({}), None);
    let (status, _headers, bytes) = post_messages(&harness.gw, &first).await;
    assert_eq!(
        status,
        200,
        "HTTPS 地址应进入发现流程: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(response_text(&json_of(&bytes)), "查到了");
    assert_eq!(
        mcp.methods(),
        vec!["initialize", "notifications/initialized", "tools/list"],
        "HTTPS 假 MCP 应收到握手与列表请求"
    );
    assert!(upstream_tools_by_name(&upstream.requests()[0].body_json())
        .contains_key("mcp__srv__weather"));

    let uppercase = mcp_request(
        MODEL,
        SERVER,
        &mcp.url_with_scheme("HTTPS"),
        json!({}),
        None,
    );
    let (status, _headers, bytes) = post_messages(&harness.gw, &uppercase).await;
    assert_eq!(
        status,
        200,
        "HTTPS 协议大小写不敏感: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(response_text(&json_of(&bytes)), "大写协议也查到了");
    assert_eq!(mcp.methods().len(), 6, "第二次请求应再次发现工具");
    assert!(upstream_tools_by_name(&upstream.requests()[1].body_json())
        .contains_key("mcp__srv__weather"));
}

/// AC-7/AC-6：不合法的 MCP 声明返回 400 固定文案，且在连接任何服务器前结束。
#[tokio::test]
async fn ac7_invalid_mcp_declaration_rejected_before_connection() {
    let mcp = FakeMcp::start(FakeMcpConfig::with_tools(vec![weather_tool()])).await;
    let upstream = FakeUpstream::start(Vec::new()).await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let url = mcp.url();
    let cases = vec![
        (
            "服务器缺少 toolset",
            json!({
                "mcp_servers": [{"type": "url", "name": SERVER, "url": url}],
                "tools": []
            }),
        ),
        (
            "toolset 引用未声明服务器",
            json!({
                "mcp_servers": [{"type": "url", "name": SERVER, "url": url}],
                "tools": [{"type": "mcp_toolset", "mcp_server_name": "other"}]
            }),
        ),
        (
            "服务器被两个 toolset 引用",
            json!({
                "mcp_servers": [{"type": "url", "name": SERVER, "url": url}],
                "tools": [
                    {"type": "mcp_toolset", "mcp_server_name": SERVER},
                    {"type": "mcp_toolset", "mcp_server_name": SERVER}
                ]
            }),
        ),
        (
            "服务器名称重复",
            json!({
                "mcp_servers": [
                    {"type": "url", "name": SERVER, "url": url},
                    {"type": "url", "name": SERVER, "url": url}
                ],
                "tools": [{"type": "mcp_toolset", "mcp_server_name": SERVER}]
            }),
        ),
        (
            "服务器类型不是 url",
            json!({
                "mcp_servers": [{"type": "sse", "name": SERVER, "url": url}],
                "tools": [{"type": "mcp_toolset", "mcp_server_name": SERVER}]
            }),
        ),
        (
            "服务器 URL 为空",
            json!({
                "mcp_servers": [{"type": "url", "name": SERVER, "url": ""}],
                "tools": [{"type": "mcp_toolset", "mcp_server_name": SERVER}]
            }),
        ),
    ];
    for (label, extra) in cases {
        let mut body = json!({
            "model": MODEL,
            "max_tokens": 64,
            "messages": [{"role": "user", "content": label}]
        });
        if let Some(object) = body.as_object_mut() {
            if let Some(map) = extra.as_object() {
                for (key, value) in map {
                    object.insert(key.clone(), value.clone());
                }
            }
        }
        let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
        assert_error_envelope(
            status,
            &bytes,
            400,
            "invalid_request_error",
            "invalid MCP server or toolset declaration",
        );
    }
    assert_eq!(mcp.connections(), 0, "声明校验失败不得连接 MCP 服务器");
    assert_eq!(upstream.request_count(), 0, "声明校验失败不得请求上游");
}

// ─── 覆盖审核补齐：AC-1 故障转移策略与待重载指纹 ───────────────────────────────

/// AC-1：`failover_enabled=false` 只试排序第一候选；首候选失败不换家，
/// 熔断打开直接 503 且不跳过首候选换次选、不连接 MCP。
#[tokio::test]
async fn ac1_failover_disabled_only_first_candidate_and_circuit_open_returns_503() {
    let mcp = FakeMcp::start(FakeMcpConfig::with_tools(vec![weather_tool()])).await;
    let live = FakeUpstream::start(vec![UpstreamReply::chat_text("不应被调用")]).await;
    let harness = spawn_harness(
        &[
            EndpointSeed::chat("e_dead", MODEL, "http://127.0.0.1:1".to_string()).priority(30),
            EndpointSeed::chat("e_next_bridge", MODEL, live.base())
                .bridge()
                .priority(20),
        ],
        BridgeSchema::Present,
    )
    .await;
    set_setting(
        &harness.db_path,
        "routing.policy",
        r#"{"failover_enabled":false}"#,
    )
    .await;
    set_setting(
        &harness.db_path,
        "circuit.policy",
        r#"{"failure_threshold":1,"open_cooldown_ms":60000,"half_open_successes":1,"half_open_permits":1}"#,
    )
    .await;
    reload_gateway(&harness.gw, &harness.admin_token).await;

    let body = mcp_request(MODEL, SERVER, &mcp.url(), json!({}), None);
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    let raw = String::from_utf8_lossy(&bytes).to_string();
    assert_eq!(
        status, 502,
        "failover_enabled=false 首候选失败不得换家: {raw}"
    );
    assert!(raw.contains("upstream unreachable"), "{raw}");
    assert_eq!(live.request_count(), 0, "不得尝试后续候选");
    assert_eq!(mcp.connections(), 0, "降级分支不得连接 MCP 服务器");

    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    let raw = String::from_utf8_lossy(&bytes).to_string();
    assert_eq!(status, 503, "首候选熔断打开应直接 503: {raw}");
    let value = json_of(&bytes);
    assert_eq!(value["type"], "error", "{value}");
    assert_eq!(value["error"]["type"], "circuit_open", "{value}");
    assert_eq!(
        value["error"]["message"], "upstream circuit is open",
        "{value}"
    );
    assert_eq!(live.request_count(), 0, "熔断打开不得跳过首候选换次选");
    assert_eq!(mcp.connections(), 0);
}

/// AC-1：`failover_enabled=true` 时首候选熔断打开，由下一未熔断候选决定分支（降级），
/// 不连接 MCP、不请求桥接候选。
#[tokio::test]
async fn ac1_failover_enabled_circuit_open_next_candidate_decides_branch() {
    let mcp = FakeMcp::start(FakeMcpConfig::with_tools(vec![weather_tool()])).await;
    let native_drop = DroppingServer::start().await;
    let live = FakeUpstream::start(vec![
        UpstreamReply::chat_text("第一次换家"),
        UpstreamReply::chat_text("第二次降级分支"),
    ])
    .await;
    let bridge_live = FakeUpstream::start(Vec::new()).await;
    let harness = spawn_harness(
        &[
            EndpointSeed::native("e_native_dead", MODEL, native_drop.http_base()).priority(30),
            EndpointSeed::chat("e_chat_degraded", MODEL, live.base()).priority(20),
            EndpointSeed::chat("e_chat_bridge", MODEL, bridge_live.base())
                .bridge()
                .priority(10),
        ],
        BridgeSchema::Present,
    )
    .await;
    set_setting(
        &harness.db_path,
        "routing.policy",
        r#"{"failover_enabled":true}"#,
    )
    .await;
    set_setting(
        &harness.db_path,
        "circuit.policy",
        r#"{"failure_threshold":1,"open_cooldown_ms":60000,"half_open_successes":1,"half_open_permits":1}"#,
    )
    .await;
    set_setting(
        &harness.db_path,
        "upstream.timing",
        r#"{"connect_timeout_ms":500,"headers_timeout_ms":5000,"max_retries":0}"#,
    )
    .await;
    reload_gateway(&harness.gw, &harness.admin_token).await;

    let warmup = json!({
        "model": MODEL,
        "max_tokens": 16,
        "messages": [{"role": "user", "content": "预热"}]
    });
    let (status, _headers, bytes) = post_messages(&harness.gw, &warmup).await;
    assert_eq!(
        status,
        200,
        "首次请求应换家成功: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(response_text(&json_of(&bytes)), "第一次换家");

    let second = mcp_request(MODEL, SERVER, &mcp.url(), json!({}), None);
    let (status, _headers, bytes) = post_messages(&harness.gw, &second).await;
    assert_eq!(
        status,
        200,
        "首候选熔断后应由下一未熔断候选接住: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(response_text(&json_of(&bytes)), "第二次降级分支");
    let requests = live.requests();
    assert_eq!(requests.len(), 2, "两个请求都应由降级候选接住");
    assert_upstream_has_no_mcp_fields(&requests[0].body_json());
    assert_upstream_has_no_mcp_fields(&requests[1].body_json());
    assert!(
        upstream_tools_by_name(&requests[1].body_json()).is_empty(),
        "下一候选决定降级分支，不得映射 MCP 工具"
    );
    assert_eq!(bridge_live.request_count(), 0, "不得换到桥接候选");
    assert_eq!(mcp.connections(), 0, "下一候选定降级分支，不得连接 MCP");
    assert_eq!(
        native_drop.connections(),
        1,
        "首候选熔断打开后第二次请求不得再尝试它（连接次数应保持 1）"
    );
}

/// AC-1：修改 `mcp_bridge_enabled` 后 `/admin/snapshot` 指纹变化并显示待重载，
/// 重载后恢复同步。
#[tokio::test]
async fn ac1_bridge_switch_change_marks_pending_reload() {
    let harness = spawn_harness(
        &[EndpointSeed::chat(
            "e_chat",
            MODEL,
            "https://api.example.com".to_string(),
        )],
        BridgeSchema::Present,
    )
    .await;
    let before = get_snapshot(&harness.gw, &harness.admin_token).await;
    assert_eq!(before["in_sync"], true, "{before}");
    assert_eq!(before["changed_categories"], json!([]), "{before}");

    set_bridge_enabled(&harness.db_path, "e_chat", true).await;
    let pending = get_snapshot(&harness.gw, &harness.admin_token).await;
    assert_eq!(pending["in_sync"], false, "改开关后应显示待重载: {pending}");
    assert_ne!(
        pending["content_hash"], pending["db_content_hash"],
        "{pending}"
    );
    assert_eq!(
        pending["changed_categories"],
        json!(["endpoints"]),
        "{pending}"
    );

    reload_gateway(&harness.gw, &harness.admin_token).await;
    let after = get_snapshot(&harness.gw, &harness.admin_token).await;
    assert_eq!(after["in_sync"], true, "{after}");
    assert_eq!(after["content_hash"], after["db_content_hash"], "{after}");
}

// ─── 覆盖审核补齐：AC-2 多服务器、令牌隔离、超长与撞名映射 ───────────────────

fn assert_mcp_only_uses_token(mcp: &FakeMcp, expected: &str, forbidden: &str, label: &str) {
    let requests = mcp.requests();
    assert!(!requests.is_empty(), "{label}: 应实际连接过该 MCP 服务器");
    let expected_auth = format!("Bearer {expected}");
    for request in &requests {
        assert_eq!(
            request.header("authorization"),
            Some(expected_auth.as_str()),
            "{label}: 授权头应只带本服务器令牌"
        );
        let headers_text = request
            .headers
            .iter()
            .map(|(name, value)| format!("{name}: {value}"))
            .collect::<Vec<_>>()
            .join("\n");
        assert!(
            !headers_text.contains(forbidden),
            "{label}: 请求头不得出现其他服务器令牌: {headers_text}"
        );
        assert!(
            !request.body.contains(forbidden),
            "{label}: 请求体不得出现其他服务器令牌"
        );
    }
}

/// AC-2：多 MCP 服务器按声明顺序发现；每个服务器只收到自己的 `authorization_token`；
/// 工具映射互不串、未启用工具不提供且不执行；上游调用按映射路由到对应服务器。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac2_multi_server_discovery_order_tokens_and_call_routing() {
    let s1 = FakeMcp::start(FakeMcpConfig::with_tools(vec![weather_tool()])).await;
    let s2 = FakeMcp::start(FakeMcpConfig::with_tools(vec![search_tool(), clock_tool()])).await;
    let upstream = FakeUpstream::start(vec![
        UpstreamReply::chat_tool_calls(&[
            ("call_a", "mcp__s1__weather", r#"{"city":"北京"}"#),
            ("call_b", "mcp__s2__search", r#"{"q":"天气"}"#),
        ]),
        UpstreamReply::chat_text("多服务器完成"),
    ])
    .await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let body = json!({
        "model": MODEL,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "多服务器"}],
        "mcp_servers": [
            {"type": "url", "name": "s1", "url": s1.url(), "authorization_token": "TOKEN-A-349"},
            {"type": "url", "name": "s2", "url": s2.url(), "authorization_token": "TOKEN-B-349"}
        ],
        "tools": [
            {"type": "mcp_toolset", "mcp_server_name": "s1"},
            {
                "type": "mcp_toolset",
                "mcp_server_name": "s2",
                "default_config": {"enabled": false},
                "configs": {"search": {"enabled": true}, "clock": {"enabled": false}}
            }
        ]
    });
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    assert_eq!(
        status,
        200,
        "多服务器桥接应成功: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(response_text(&json_of(&bytes)), "多服务器完成");

    let s1_requests = s1.requests();
    let s2_requests = s2.requests();
    // methods() 含全部请求方法（后续工具调用会再追加 tools/call），这里只核对发现阶段方法顺序。
    let discovery_methods = |methods: Vec<String>| -> Vec<String> {
        methods
            .into_iter()
            .filter(|method| method != "tools/call")
            .collect()
    };
    assert_eq!(
        discovery_methods(s1.methods()),
        vec!["initialize", "notifications/initialized", "tools/list"]
    );
    assert_eq!(
        discovery_methods(s2.methods()),
        vec!["initialize", "notifications/initialized", "tools/list"]
    );
    assert!(
        s1_requests[0].received_at <= s2_requests[0].received_at,
        "服务器应按声明顺序发现（s1 先于 s2）"
    );
    assert_mcp_only_uses_token(&s1, "TOKEN-A-349", "TOKEN-B-349", "s1");
    assert_mcp_only_uses_token(&s2, "TOKEN-B-349", "TOKEN-A-349", "s2");

    // 工具循环会发两次上游请求：首轮带映射工具并返回 tool_calls，次轮带回工具结果并返回最终文本。
    let upstream_requests = upstream.requests();
    assert_eq!(
        upstream_requests.len(),
        2,
        "多服务器工具循环应恰好发两次上游请求（首轮工具、次轮工具结果）"
    );
    let upstream_request = &upstream_requests[0];
    let sent = upstream_request.body_json();
    let tools = upstream_tools_by_name(&sent);
    assert_eq!(
        tools.keys().cloned().collect::<Vec<_>>(),
        vec![
            "mcp__s1__weather".to_string(),
            "mcp__s2__search".to_string()
        ],
        "只应映射各服务器启用工具，未启用的 clock 不上送: {sent}"
    );
    let calls_s1 = s1.tool_calls();
    let calls_s2 = s2.tool_calls();
    assert_eq!(calls_s1.len(), 1, "s1 只应执行 weather 一次");
    assert_eq!(calls_s1[0].tool_name(), Some("weather"));
    assert_eq!(calls_s1[0].arguments(), Some(&json!({"city": "北京"})));
    assert_eq!(calls_s2.len(), 1, "s2 只应执行 search 一次");
    assert_eq!(calls_s2[0].tool_name(), Some("search"));
    assert_eq!(calls_s2[0].arguments(), Some(&json!({"q": "天气"})));

    let response = json_of(&bytes);
    let blocks = response["content"].as_array().expect("content");
    let server_names: Vec<&str> = blocks
        .iter()
        .filter(|block| block["type"] == "mcp_tool_use")
        .filter_map(|block| block["server_name"].as_str())
        .collect();
    assert_eq!(server_names, vec!["s1", "s2"], "响应块应标明各自服务器");

    let (log, _diags) = log_and_diagnostics(&harness.gw).await;
    for token in ["TOKEN-A-349", "TOKEN-B-349"] {
        for (index, request) in upstream_requests.iter().enumerate() {
            assert_no_sentinels(&request.raw_text(), &[token], &format!("上游请求 #{index}"));
        }
        assert_no_sentinels(&String::from_utf8_lossy(&bytes), &[token], "客户端响应");
        assert_no_sentinels(&log, &[token], "网关日志");
    }
}

/// AC-2/AC-6：多服务器中某服务器失败时按统一类别返回错误，各服务器令牌不串；
/// 不影响已正常发现的其他服务器令牌隔离（请求整体失败、不上游）。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac2_multi_server_failure_classified_and_tokens_isolated() {
    let cases = vec![
        (
            "第二服务器授权失败",
            FakeMcpConfig {
                auth_status: Some(403),
                ..FakeMcpConfig::with_tools(vec![search_tool()])
            },
            401u16,
            "authentication_error",
            "MCP server authorization failed",
        ),
        (
            "第二服务器发现失败",
            FakeMcpConfig {
                tools_list_rpc_error: Some((-32603, "SENTINEL-MCP-DISCOVERY-RPC".to_string())),
                ..FakeMcpConfig::with_tools(vec![search_tool()])
            },
            502u16,
            "api_error",
            "MCP tool discovery failed",
        ),
    ];
    for (label, s2_cfg, expected_status, expected_type, expected_message) in cases {
        let s1 = FakeMcp::start(FakeMcpConfig::with_tools(vec![weather_tool()])).await;
        let s2 = FakeMcp::start(s2_cfg).await;
        let upstream = FakeUpstream::start(Vec::new()).await;
        let harness = spawn_harness(
            &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
            BridgeSchema::Present,
        )
        .await;
        let body = json!({
            "model": MODEL,
            "max_tokens": 64,
            "messages": [{"role": "user", "content": label}],
            "mcp_servers": [
                {"type": "url", "name": "s1", "url": s1.url(), "authorization_token": "TOKEN-A-349"},
                {"type": "url", "name": "s2", "url": s2.url(), "authorization_token": "TOKEN-B-349"}
            ],
            "tools": [
                {"type": "mcp_toolset", "mcp_server_name": "s1"},
                {"type": "mcp_toolset", "mcp_server_name": "s2"}
            ]
        });
        let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
        let raw = assert_error_envelope(
            status,
            &bytes,
            expected_status,
            expected_type,
            expected_message,
        );
        assert_eq!(upstream.request_count(), 0, "{label}: 发现失败不得请求上游");
        assert_mcp_only_uses_token(&s1, "TOKEN-A-349", "TOKEN-B-349", label);
        assert_mcp_only_uses_token(&s2, "TOKEN-B-349", "TOKEN-A-349", label);
        assert_no_sentinels(
            &raw,
            &["TOKEN-A-349", "TOKEN-B-349", "SENTINEL-MCP-DISCOVERY-RPC"],
            label,
        );
        let (log, _diags) = log_and_diagnostics(&harness.gw).await;
        assert_no_sentinels(
            &log,
            &["TOKEN-A-349", "TOKEN-B-349", "SENTINEL-MCP-DISCOVERY-RPC"],
            label,
        );
    }
}

/// AC-2：非法字符替换为 `_`；超过 64 字符或与普通工具/本次其它启用桥接工具撞名时，
/// 截断到 55 字符并追加 `_` + SHA-256(`server_name + "\0" + tool`) 前 8 位，上限 64 字符。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac2_tool_name_mapping_truncates_long_names_and_resolves_collisions() {
    let long_tool = "x".repeat(70);
    let srv = FakeMcp::start(FakeMcpConfig::with_tools(vec![
        FakeTool::new(
            "plain-tool",
            "普通桥接工具",
            json!({"type": "object", "properties": {}}),
        ),
        FakeTool::new(
            "get-weather.v2",
            "撞名工具",
            json!({"type": "object", "properties": {"city": {"type": "string"}}}),
        ),
        FakeTool::new(
            long_tool.clone(),
            "超长工具",
            json!({"type": "object", "properties": {}}),
        ),
    ]))
    .await;
    let server_a = FakeMcp::start(FakeMcpConfig::with_tools(vec![FakeTool::new(
        "b__c",
        "桥接撞名一",
        json!({"type": "object"}),
    )]))
    .await;
    let server_a_b = FakeMcp::start(FakeMcpConfig::with_tools(vec![FakeTool::new(
        "c",
        "桥接撞名二",
        json!({"type": "object"}),
    )]))
    .await;
    let upstream = FakeUpstream::start(vec![UpstreamReply::chat_text("映射完成")]).await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let ordinary_name = "mcp__srv__get_weather_v2";
    let body = json!({
        "model": MODEL,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "映射"}],
        "mcp_servers": [
            {"type": "url", "name": "srv", "url": srv.url()},
            {"type": "url", "name": "a", "url": server_a.url()},
            {"type": "url", "name": "a__b", "url": server_a_b.url()}
        ],
        "tools": [
            {"type": "mcp_toolset", "mcp_server_name": "srv"},
            {"type": "mcp_toolset", "mcp_server_name": "a"},
            {"type": "mcp_toolset", "mcp_server_name": "a__b"},
            {
                "name": ordinary_name,
                "description": "普通同名工具",
                "input_schema": {"type": "object", "properties": {"expr": {"type": "string"}}}
            }
        ]
    });
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    assert_eq!(
        status,
        200,
        "映射请求应成功: {}",
        String::from_utf8_lossy(&bytes)
    );
    let request = only_request(&upstream);
    let sent = request.body_json();
    let tools = upstream_tools_by_name(&sent);
    let long_base = format!("mcp__srv__{long_tool}");
    let expected_collided = hashed_tool_name(ordinary_name, "srv", "get-weather.v2");
    let expected_long = hashed_tool_name(&long_base, "srv", &long_tool);
    // 两个桥接工具基础名相同即互相撞名：按设计两者都截断并追加各自哈希。
    let expected_bridge_collision_a = hashed_tool_name("mcp__a__b__c", "a", "b__c");
    let expected_bridge_collision_ab = hashed_tool_name("mcp__a__b__c", "a__b", "c");
    let expected = [
        ordinary_name.to_string(),
        "mcp__srv__plain_tool".to_string(),
        expected_collided.clone(),
        expected_long.clone(),
        expected_bridge_collision_a.clone(),
        expected_bridge_collision_ab.clone(),
    ];
    for name in &expected {
        assert!(tools.contains_key(name), "映射结果缺少 {name}: {sent}");
    }
    assert_eq!(tools.len(), expected.len(), "不应多出未预期工具名: {sent}");
    for name in tools.keys() {
        assert!(
            name.chars().count() <= 64,
            "函数名不得超过 64 字符: {name} ({})",
            name.chars().count()
        );
    }
    assert_eq!(
        expected_long.chars().count(),
        64,
        "超长名称截断后应恰为 64 字符: {expected_long}"
    );
    assert_eq!(
        tools[ordinary_name]["function"]["description"], "普通同名工具",
        "普通工具名称不得被改写"
    );
    assert_eq!(
        tools[&expected_collided]["function"]["description"],
        "撞名工具"
    );
    assert_eq!(tools[&expected_long]["function"]["description"], "超长工具");
    assert_eq!(
        tools[&expected_bridge_collision_a]["function"]["description"],
        "桥接撞名一"
    );
    assert_eq!(
        tools[&expected_bridge_collision_ab]["function"]["description"],
        "桥接撞名二"
    );
    assert_eq!(
        tools["mcp__srv__plain_tool"]["function"]["description"],
        "普通桥接工具"
    );
    assert!(srv.tool_calls().is_empty());
}

// ─── 覆盖审核补齐：AC-3 非法工具参数 ─────────────────────────────────────────

/// AC-3：上游工具调用参数不是合法 JSON 时按 `{}` 调用 MCP 并记诊断，不因此失败。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac3_invalid_tool_arguments_use_empty_object_and_diagnostic() {
    let cfg = FakeMcpConfig::with_tools(vec![weather_tool()]).tool_reply(
        "weather",
        ToolCallReply::Content(vec![json!({"type": "text", "text": "已调用"})]),
    );
    let mcp = FakeMcp::start(cfg).await;
    let upstream = FakeUpstream::start(vec![
        UpstreamReply::chat_tool_calls(&[(
            "call_1",
            "mcp__srv__weather",
            r#"{"city": "SENTINEL-INVALID-ARGS""#,
        )]),
        UpstreamReply::chat_text("完成"),
    ])
    .await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let body = mcp_request(MODEL, SERVER, &mcp.url(), json!({}), None);
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    assert_eq!(
        status,
        200,
        "非法参数不应使请求失败: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(response_text(&json_of(&bytes)), "完成");
    let calls = mcp.tool_calls();
    assert_eq!(calls.len(), 1, "应按调用执行一次");
    assert_eq!(calls[0].tool_name(), Some("weather"));
    assert_eq!(
        calls[0].arguments(),
        Some(&json!({})),
        "非法 JSON 参数应按空对象 {{}} 调用"
    );
    let requests = upstream.requests();
    assert_eq!(requests.len(), 2);
    let messages = requests[1].body_json()["messages"]
        .as_array()
        .expect("messages")
        .clone();
    let tool_message = messages
        .iter()
        .find(|message| message["role"] == "tool" && message["tool_call_id"] == "call_1")
        .expect("应回传工具结果");
    assert_eq!(tool_message["content"], "已调用");

    let (log, diags) = log_and_diagnostics(&harness.gw).await;
    assert!(
        diags.iter().any(|entry| {
            entry.code.contains("argument")
                || entry.path.contains("argument")
                || entry.path.contains("tool_calls")
        }),
        "非法参数应记诊断: {diags:?}"
    );
    assert_no_sentinels(&log, &["SENTINEL-INVALID-ARGS"], "网关日志");
    assert_no_sentinels(
        &String::from_utf8_lossy(&bytes),
        &["SENTINEL-INVALID-ARGS"],
        "客户端响应",
    );
}

// ─── 覆盖审核补齐：AC-4 历史回放重复、残缺、混合块顺序与无声明降级 ───────────

/// AC-4（blocked by #350）：重复 `mcp_tool_use.id` 与同一调用多条结果只保留历史顺序第一条有效项，
/// 后续重复调用/结果丢弃并记诊断。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac4_history_replay_duplicate_ids_and_results_keep_first_with_diagnostic() {
    let mcp = FakeMcp::start(FakeMcpConfig::with_tools(vec![weather_tool()])).await;
    let upstream = FakeUpstream::start(vec![UpstreamReply::chat_text("重复处理完成")]).await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let body = json!({
        "model": MODEL,
        "max_tokens": 64,
        "messages": [
            {"role": "user", "content": "查天气"},
            {
                "role": "assistant",
                "content": [
                    {"type": "mcp_tool_use", "id": "dup_1", "name": "weather", "server_name": SERVER, "input": {"city": "北京"}},
                    {"type": "mcp_tool_use", "id": "dup_1", "name": "weather", "server_name": SERVER, "input": {"city": "SENTINEL-SECOND-INPUT"}},
                    {"type": "mcp_tool_result", "tool_use_id": "dup_1", "is_error": false, "content": [{"type": "text", "text": "第一条"}]},
                    {"type": "mcp_tool_result", "tool_use_id": "dup_1", "is_error": false, "content": [{"type": "text", "text": "SENTINEL-DUP-SECOND-RESULT"}]}
                ]
            },
            {
                "role": "user",
                "content": [
                    {"type": "mcp_tool_result", "tool_use_id": "dup_1", "is_error": false, "content": [{"type": "text", "text": "SENTINEL-DUP-THIRD-RESULT"}]},
                    {"type": "text", "text": "继续"}
                ]
            }
        ],
        "mcp_servers": [{"type": "url", "name": SERVER, "url": mcp.url()}],
        "tools": [{"type": "mcp_toolset", "mcp_server_name": SERVER}]
    });
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    assert_eq!(
        status,
        200,
        "重复历史回放应成功: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(response_text(&json_of(&bytes)), "重复处理完成");
    let request = only_request(&upstream);
    let sent = request.body_json();
    let raw = request.raw_text();
    let messages = sent["messages"].as_array().expect("messages");
    let assistant_index = messages
        .iter()
        .position(|message| message.get("tool_calls").is_some())
        .expect("应生成 assistant tool_calls");
    let calls = messages[assistant_index]["tool_calls"]
        .as_array()
        .expect("tool_calls");
    assert_eq!(calls.len(), 1, "重复 id 只保留第一条调用: {sent}");
    assert_eq!(calls[0]["id"], "dup_1");
    assert_eq!(calls[0]["function"]["name"], "mcp__srv__weather");
    let arguments: Value = serde_json::from_str(
        calls[0]["function"]["arguments"]
            .as_str()
            .expect("arguments"),
    )
    .expect("arguments 可解析");
    assert_eq!(
        arguments,
        json!({"city": "北京"}),
        "应保留第一条有效调用的参数"
    );
    let tool_messages: Vec<&Value> = messages
        .iter()
        .filter(|message| message["role"] == "tool" && message["tool_call_id"] == "dup_1")
        .collect();
    assert_eq!(tool_messages.len(), 1, "同一调用只保留第一条结果: {sent}");
    assert_eq!(tool_messages[0]["content"], "第一条");
    assert!(
        messages
            .iter()
            .any(|message| message["role"] == "user" && message["content"] == "继续"),
        "后续用户文本应保留: {sent}"
    );
    for sentinel in [
        "SENTINEL-SECOND-INPUT",
        "SENTINEL-DUP-SECOND-RESULT",
        "SENTINEL-DUP-THIRD-RESULT",
    ] {
        assert!(
            !raw.contains(sentinel),
            "重复项内容不得泄露到上游: {sentinel}"
        );
    }
    let (log, diags) = log_and_diagnostics(&harness.gw).await;
    assert_no_sentinels(
        &format!("{raw}\n{}", String::from_utf8_lossy(&bytes)),
        &[
            "SENTINEL-SECOND-INPUT",
            "SENTINEL-DUP-SECOND-RESULT",
            "SENTINEL-DUP-THIRD-RESULT",
        ],
        "上游请求与客户端响应",
    );
    assert_no_sentinels(
        &log,
        &[
            "SENTINEL-SECOND-INPUT",
            "SENTINEL-DUP-SECOND-RESULT",
            "SENTINEL-DUP-THIRD-RESULT",
        ],
        "网关日志",
    );
    let duplicate_diags = diags
        .iter()
        .filter(|entry| {
            entry.path.starts_with("messages[1].content")
                || entry.path.starts_with("messages[2].content")
        })
        .count();
    assert!(
        duplicate_diags >= 2,
        "重复调用与重复结果丢弃应记诊断: {diags:?}"
    );
    assert!(mcp.tool_calls().is_empty());
}

/// AC-4（blocked by #350）：缺 `server_name`、服务器未声明、工具未启用（或不在本次 tools/list）
/// 的调用与配对结果成对丢弃并记诊断，其余有效调用保留。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac4_history_replay_drops_missing_server_undeclared_and_disabled_pair_with_diagnostics() {
    let mcp = FakeMcp::start(FakeMcpConfig::with_tools(vec![
        weather_tool(),
        search_tool(),
    ]))
    .await;
    let upstream = FakeUpstream::start(vec![UpstreamReply::chat_text("完成")]).await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let body = json!({
        "model": MODEL,
        "max_tokens": 64,
        "messages": [
            {"role": "user", "content": "查天气"},
            {
                "role": "assistant",
                "content": [
                    {"type": "mcp_tool_use", "id": "ok", "name": "weather", "server_name": SERVER, "input": {"city": "北京"}},
                    {"type": "mcp_tool_use", "id": "no_server", "name": "weather", "input": {"city": "SENTINEL-NO-SERVER"}},
                    {"type": "mcp_tool_use", "id": "undeclared", "name": "weather", "server_name": "ghost", "input": {"city": "SENTINEL-UNDECLARED"}},
                    {"type": "mcp_tool_use", "id": "disabled", "name": "search", "server_name": SERVER, "input": {"q": "SENTINEL-DISABLED"}},
                    {"type": "mcp_tool_result", "tool_use_id": "ok", "is_error": false, "content": [{"type": "text", "text": "保留结果"}]},
                    {"type": "mcp_tool_result", "tool_use_id": "no_server", "is_error": false, "content": [{"type": "text", "text": "SENTINEL-NO-SERVER-RESULT"}]},
                    {"type": "mcp_tool_result", "tool_use_id": "undeclared", "is_error": false, "content": [{"type": "text", "text": "SENTINEL-UNDECLARED-RESULT"}]},
                    {"type": "mcp_tool_result", "tool_use_id": "disabled", "is_error": false, "content": [{"type": "text", "text": "SENTINEL-DISABLED-RESULT"}]}
                ]
            },
            {"role": "user", "content": "继续"}
        ],
        "mcp_servers": [{"type": "url", "name": SERVER, "url": mcp.url()}],
        "tools": [{
            "type": "mcp_toolset",
            "mcp_server_name": SERVER,
            "default_config": {"enabled": false},
            "configs": {"weather": {"enabled": true}, "search": {"enabled": false}}
        }]
    });
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    assert_eq!(
        status,
        200,
        "残缺历史回放应成功: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(response_text(&json_of(&bytes)), "完成");
    let request = only_request(&upstream);
    let sent = request.body_json();
    let raw = request.raw_text();
    let messages = sent["messages"].as_array().expect("messages");
    let assistant_index = messages
        .iter()
        .position(|message| message.get("tool_calls").is_some())
        .expect("应生成 assistant tool_calls");
    let calls = messages[assistant_index]["tool_calls"]
        .as_array()
        .expect("tool_calls");
    assert_eq!(calls.len(), 1, "只应保留有效 weather 调用: {sent}");
    assert_eq!(calls[0]["id"], "ok");
    assert_eq!(calls[0]["function"]["name"], "mcp__srv__weather");
    let tool_message = messages
        .iter()
        .find(|message| message["role"] == "tool" && message["tool_call_id"] == "ok")
        .expect("有效结果应保留");
    assert_eq!(tool_message["content"], "保留结果");
    for dropped in ["no_server", "undeclared", "disabled"] {
        assert!(!raw.contains(dropped), "被丢弃调用 id 不得上送: {dropped}");
    }
    let sentinels = [
        "SENTINEL-NO-SERVER",
        "SENTINEL-NO-SERVER-RESULT",
        "SENTINEL-UNDECLARED",
        "SENTINEL-UNDECLARED-RESULT",
        "SENTINEL-DISABLED",
        "SENTINEL-DISABLED-RESULT",
    ];
    assert_no_sentinels(&raw, &sentinels, "上游请求");
    assert_no_sentinels(&String::from_utf8_lossy(&bytes), &sentinels, "客户端响应");
    let (log, diags) = log_and_diagnostics(&harness.gw).await;
    assert_no_sentinels(&log, &sentinels, "网关日志");
    for pair in [([1usize, 5usize]), ([2, 6]), ([3, 7])] {
        let found = diags.iter().any(|entry| {
            pair.iter().any(|index| {
                entry
                    .path
                    .starts_with(&format!("messages[1].content[{index}]"))
            })
        });
        assert!(
            found,
            "丢弃调用/结果应记诊断 paths indices={pair:?}: {diags:?}"
        );
    }
    assert!(mcp.tool_calls().is_empty());
}

/// AC-4（blocked by #350）：混合普通 `tool_use` 与 `mcp_tool_use`/`mcp_tool_result` 历史按原块相对顺序
/// 合并进同一 `tool_calls`，MCP 结果成 `role:tool`，结果后的文本不提前。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac4_history_replay_mixed_ordinary_and_mcp_block_order() {
    let mcp = FakeMcp::start(FakeMcpConfig::with_tools(vec![weather_tool()])).await;
    let upstream = FakeUpstream::start(vec![UpstreamReply::chat_text("继续回答")]).await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let body = json!({
        "model": MODEL,
        "max_tokens": 64,
        "messages": [
            {"role": "user", "content": "混合历史"},
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "说明"},
                    {"type": "mcp_tool_use", "id": "m_1", "name": "weather", "server_name": SERVER, "input": {"city": "北京"}},
                    {"type": "tool_use", "id": "t_1", "name": "local_calc", "input": {"expr": "1+1"}},
                    {"type": "mcp_tool_result", "tool_use_id": "m_1", "is_error": false, "content": [{"type": "text", "text": "结果一"}]},
                    {"type": "text", "text": "最终说明"}
                ]
            },
            {"role": "user", "content": "继续"}
        ],
        "mcp_servers": [{"type": "url", "name": SERVER, "url": mcp.url()}],
        "tools": [
            {"type": "mcp_toolset", "mcp_server_name": SERVER},
            local_calc_tool()
        ]
    });
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    assert_eq!(
        status,
        200,
        "混合历史回放应成功: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(response_text(&json_of(&bytes)), "继续回答");
    let request = only_request(&upstream);
    let sent = request.body_json();
    let messages = sent["messages"].as_array().expect("messages");
    let assistant_index = messages
        .iter()
        .position(|message| message.get("tool_calls").is_some())
        .expect("应生成 assistant tool_calls");
    assert_eq!(
        messages[assistant_index]["content"], "说明",
        "调用前的文本应与 tool_calls 同一条 assistant 消息: {sent}"
    );
    let calls = messages[assistant_index]["tool_calls"]
        .as_array()
        .expect("tool_calls");
    assert_eq!(calls.len(), 2, "普通调用与 MCP 调用应合并: {sent}");
    assert_eq!(calls[0]["id"], "m_1");
    assert_eq!(calls[0]["function"]["name"], "mcp__srv__weather");
    assert_eq!(calls[1]["id"], "t_1");
    assert_eq!(calls[1]["function"]["name"], "local_calc");
    let tool_index = messages
        .iter()
        .position(|message| message["role"] == "tool" && message["tool_call_id"] == "m_1")
        .expect("MCP 结果应输出为 role:tool");
    assert_eq!(messages[tool_index]["content"], "结果一");
    assert!(tool_index > assistant_index);
    let final_text_index = messages
        .iter()
        .position(|message| message["role"] == "assistant" && message["content"] == "最终说明")
        .expect("结果后的文本应作为后续 assistant 消息");
    assert!(
        final_text_index > tool_index,
        "结果后的文本不得提前到工具消息之前: {sent}"
    );
    let followup_index = messages
        .iter()
        .position(|message| message["role"] == "user" && message["content"] == "继续")
        .expect("后续用户消息应保留");
    assert!(followup_index > final_text_index);
    assert!(mcp.tool_calls().is_empty());
    assert!(mcp.methods().contains(&"tools/list".to_string()));
}

/// AC-4（blocked by #350）：回放请求不带 MCP 声明时走既有历史降级路径改写，
/// 不进入桥接、不连接 MCP 服务器。
#[tokio::test]
async fn ac4_replay_without_mcp_declaration_uses_degraded_path_without_mcp_connection() {
    let mcp = FakeMcp::start(FakeMcpConfig::with_tools(vec![weather_tool()])).await;
    let upstream = FakeUpstream::start(vec![UpstreamReply::chat_text("降级完成")]).await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let body = json!({
        "model": MODEL,
        "max_tokens": 64,
        "messages": [
            {"role": "user", "content": "查天气"},
            {
                "role": "assistant",
                "content": [
                    {"type": "mcp_tool_use", "id": "h_1", "name": "weather", "server_name": SERVER, "input": {"city": "上海"}},
                    {"type": "mcp_tool_result", "tool_use_id": "h_1", "is_error": false, "content": [{"type": "text", "text": "上海 小雨"}]}
                ]
            },
            {"role": "user", "content": "继续"}
        ]
    });
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    assert_eq!(
        status,
        200,
        "无 MCP 声明回放应走既有历史路径: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(response_text(&json_of(&bytes)), "降级完成");
    assert_eq!(mcp.connections(), 0, "无 MCP 声明不得连接 MCP 服务器");
    let request = only_request(&upstream);
    let sent = request.body_json();
    assert!(
        !request.raw_text().contains("\"type\":\"mcp_tool_use\"")
            && !request.raw_text().contains("\"type\":\"mcp_tool_result\""),
        "降级路径应改写掉 MCP 原始内容块: {sent}"
    );
    let messages = sent["messages"].as_array().expect("messages");
    let assistant_index = messages
        .iter()
        .position(|message| message.get("tool_calls").is_some())
        .expect("既有历史降级应改写为 assistant tool_calls: {sent}");
    let calls = messages[assistant_index]["tool_calls"]
        .as_array()
        .expect("tool_calls");
    assert_eq!(calls.len(), 1);
    assert_eq!(calls[0]["id"], "h_1");
    assert_eq!(
        calls[0]["function"]["name"], "weather",
        "非桥接降级不应用服务器映射名"
    );
    let tool_message = messages
        .iter()
        .find(|message| message["role"] == "tool" && message["tool_call_id"] == "h_1")
        .expect("应生成 role:tool 结果");
    assert_eq!(tool_message["content"], "上海 小雨");
}

// ─── 覆盖审核补齐：AC-5 流式混普通工具调用 ──────────────────────────────────

fn normalized_tool_uses(uses: &[Value]) -> Vec<Value> {
    uses.iter()
        .map(|block| {
            json!({
                "id": block["id"],
                "name": block["name"],
                "input": block["input"]
            })
        })
        .collect()
}

async fn run_mixed_ordinary_scenario(
    stream: bool,
) -> (ContentSummary, Vec<SseEvent>, usize, usize) {
    let cfg = FakeMcpConfig::with_tools(vec![weather_tool()]).tool_reply(
        "weather",
        ToolCallReply::Content(vec![json!({"type": "text", "text": "晴"})]),
    );
    let mcp = FakeMcp::start(cfg).await;
    let calls = [
        ("call_m", "mcp__srv__weather", r#"{"city":"上海"}"#),
        ("call_n", "local_calc", r#"{"expr":"1+1"}"#),
    ];
    let replies = if stream {
        vec![UpstreamReply::sse(sse_chat_tool_calls(&calls))]
    } else {
        vec![UpstreamReply::chat_tool_calls(&calls)]
    };
    let upstream = FakeUpstream::start(replies).await;
    let harness = spawn_harness(
        &[EndpointSeed::chat("e_chat", MODEL, upstream.base()).bridge()],
        BridgeSchema::Present,
    )
    .await;
    let mut body = mcp_request(MODEL, SERVER, &mcp.url(), json!({}), None);
    body["tools"]
        .as_array_mut()
        .expect("tools")
        .push(local_calc_tool());
    if stream {
        body["stream"] = json!(true);
    }
    let (status, _headers, bytes) = post_messages(&harness.gw, &body).await;
    assert_eq!(
        status,
        200,
        "混合普通工具场景应成功 (stream={stream}): {}",
        String::from_utf8_lossy(&bytes)
    );
    let raw = String::from_utf8_lossy(&bytes).to_string();
    let events = if stream {
        parse_anthropic_sse(&raw)
    } else {
        Vec::new()
    };
    let summary = if stream {
        summarize_stream(&events)
    } else {
        summarize_non_stream(&json_of(&bytes))
    };
    (
        summary,
        events,
        mcp.tool_calls().len(),
        upstream.request_count(),
    )
}

/// AC-5：流式混普通工具调用时普通 `tool_use` 块位于 MCP 结果块之后发出，
/// 顺序与语义同非流式等价，不进入下一轮。
#[cfg_attr(
    target_os = "macos",
    ignore = "HTTPS 自签假 MCP 依赖 Linux rustls-native-certs 读取 SSL_CERT_FILE，由 Linux CI 覆盖"
)]
#[tokio::test]
async fn ac5_stream_mixed_ordinary_tool_places_tool_use_after_mcp_result() {
    let (plain, _plain_events, plain_mcp_calls, plain_upstream) =
        run_mixed_ordinary_scenario(false).await;
    let (streamed, events, stream_mcp_calls, stream_upstream) =
        run_mixed_ordinary_scenario(true).await;
    assert_eq!(
        plain.kinds,
        vec!["mcp_tool_use", "mcp_tool_result", "tool_use"],
        "非流式顺序应为桥接调用、结果、普通工具调用"
    );
    assert_eq!(plain.stop_reason.as_deref(), Some("tool_use"));
    assert_eq!(streamed.kinds, plain.kinds, "流式块顺序应与非流式等价");
    assert_eq!(streamed.stop_reason, plain.stop_reason);
    assert_eq!(
        normalized_uses(&streamed.mcp_uses),
        normalized_uses(&plain.mcp_uses)
    );
    assert_eq!(
        normalized_results(&streamed.mcp_results),
        normalized_results(&plain.mcp_results)
    );
    assert_eq!(
        normalized_tool_uses(&streamed.tool_uses),
        normalized_tool_uses(&plain.tool_uses),
        "流式普通 tool_use 的 id/name/input 应同非流式"
    );
    assert_eq!(plain_mcp_calls, 1);
    assert_eq!(stream_mcp_calls, 1);
    assert_eq!(plain_upstream, 1, "混普通调用不得进入下一轮");
    assert_eq!(stream_upstream, 1, "流式混普通调用不得进入下一轮");

    assert_eq!(
        events
            .iter()
            .filter(|event| event.event == "message_start")
            .count(),
        1
    );
    assert_eq!(
        events
            .iter()
            .filter(|event| event.event == "message_stop")
            .count(),
        1,
        "message_stop 应恰好一次"
    );
    assert_eq!(
        events.last().map(|event| event.event.as_str()),
        Some("message_stop")
    );
    let starts: Vec<(u64, String)> = events
        .iter()
        .filter(|event| event.event == "content_block_start")
        .map(|event| {
            (
                event.data["index"].as_u64().expect("index"),
                event.data["content_block"]["type"]
                    .as_str()
                    .unwrap_or_default()
                    .to_string(),
            )
        })
        .collect();
    assert_eq!(
        starts,
        vec![
            (0, "mcp_tool_use".to_string()),
            (1, "mcp_tool_result".to_string()),
            (2, "tool_use".to_string())
        ],
        "普通 tool_use 必须位于 mcp_tool_result 块之后且块序号递增: {starts:?}"
    );
    let stops: Vec<u64> = events
        .iter()
        .filter(|event| event.event == "content_block_stop")
        .map(|event| event.data["index"].as_u64().expect("index"))
        .collect();
    assert_eq!(stops, vec![0, 1, 2], "每个内容块应有对应 stop: {stops:?}");
    assert!(events.iter().any(|event| {
        event.event == "content_block_delta"
            && event.data["index"] == 0
            && event.data["delta"]["type"] == "input_json_delta"
    }));
    let result_start_pos = events
        .iter()
        .position(|event| {
            event.event == "content_block_start"
                && event.data["index"] == 1
                && event.data["content_block"]["type"] == "mcp_tool_result"
        })
        .expect("应发出 mcp_tool_result 块");
    let tool_start_pos = events
        .iter()
        .position(|event| {
            event.event == "content_block_start"
                && event.data["index"] == 2
                && event.data["content_block"]["type"] == "tool_use"
        })
        .expect("应发出普通 tool_use 块");
    assert!(
        tool_start_pos > result_start_pos,
        "普通 tool_use 块应在 mcp_tool_result 之后发出"
    );
    assert!(!events.iter().any(|event| event.event == "error"));
}
