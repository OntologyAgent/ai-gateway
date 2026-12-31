//! #349 MCP Streamable HTTP 客户端：握手、工具列表（含 SSE 与分页）与工具调用。
//!
//! 只用现有 `reqwest` + `serde_json` + 既有 SSE 抽取实现，不引入第三方 MCP 客户端依赖。
//! 每请求现连、不复用会话；请求头带 `Accept: application/json, text/event-stream`、
//! 对应服务器自己的 `Authorization: Bearer`（可选）、握手后的 `Mcp-Session-Id` 与
//! `MCP-Protocol-Version`；网关出站客户端不跟随重定向。

use std::time::Duration;

use serde_json::{json, Value};

use crate::secret::SecretString;
use crate::wire::diagnostics::{Diagnostic, DiagnosticLevel};
use crate::wire::framing::{extract_data, SseFramer};

use super::declaration::{ServerDecl, PROTOCOL_VERSION};
use super::error::BridgeErrorKind;

/// 诊断：MCP 工具结果里的非文本项被丢弃。
pub const DIAG_MCP_CONTENT_DROPPED: &str = "mcp_content_dropped";
const MAX_DISCOVERY_PAGES: usize = 1000;

/// 从 `tools/list` 解析出的工具定义。
#[derive(Debug, Clone, PartialEq)]
pub struct McpTool {
    pub name: String,
    pub description: Option<String>,
    pub input_schema: Value,
}

/// 一个已发现工具的 MCP 服务器会话信息。
#[derive(Debug, Clone, PartialEq)]
pub struct DiscoveredServer {
    pub decl: ServerDecl,
    pub session_id: Option<String>,
    pub tools: Vec<McpTool>,
}

/// `tools/call` 成功结果：只保留文本块。
#[derive(Debug, Clone, PartialEq)]
pub struct ToolCallOutput {
    pub text_blocks: Vec<Value>,
    pub text: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Stage {
    Discovery,
    Execution,
}

impl Stage {
    fn failure(self) -> BridgeErrorKind {
        match self {
            Self::Discovery => BridgeErrorKind::DiscoveryFailed,
            Self::Execution => BridgeErrorKind::ExecutionFailed,
        }
    }
}

/// 现连一个 MCP 服务器：`initialize` → `notifications/initialized` → `tools/list` 翻页取全。
#[cfg(test)]
pub async fn discover_server(
    http: &reqwest::Client,
    decl: &ServerDecl,
) -> Result<DiscoveredServer, BridgeErrorKind> {
    let mut next_id = 1_u64;
    let init_body = json!({
        "jsonrpc": "2.0",
        "id": next_id,
        "method": "initialize",
        "params": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {
                "name": "aigateway",
                "version": env!("CARGO_PKG_VERSION")
            }
        }
    });
    let (payload, session_id) =
        post_rpc(http, decl, None, &init_body, true, Stage::Discovery).await?;
    next_id += 1;
    let value = payload.ok_or(BridgeErrorKind::DiscoveryFailed)?;
    if value.get("error").is_some() || value.get("result").is_none() {
        return Err(BridgeErrorKind::DiscoveryFailed);
    }

    let notify_body = json!({"jsonrpc": "2.0", "method": "notifications/initialized"});
    let (_, notify_session) = post_rpc(
        http,
        decl,
        session_id.as_deref(),
        &notify_body,
        false,
        Stage::Discovery,
    )
    .await?;
    let session_id = session_id.or(notify_session);

    let mut tools = Vec::new();
    let mut cursor: Option<String> = None;
    let mut pages = 0_usize;
    loop {
        pages += 1;
        if pages > MAX_DISCOVERY_PAGES {
            return Err(BridgeErrorKind::DiscoveryFailed);
        }
        let params = match &cursor {
            Some(cursor) => json!({"cursor": cursor}),
            None => json!({}),
        };
        let body = json!({
            "jsonrpc": "2.0",
            "id": next_id,
            "method": "tools/list",
            "params": params
        });
        next_id += 1;
        let (payload, _) = post_rpc(
            http,
            decl,
            session_id.as_deref(),
            &body,
            true,
            Stage::Discovery,
        )
        .await?;
        let value = payload.ok_or(BridgeErrorKind::DiscoveryFailed)?;
        if value.get("error").is_some() {
            return Err(BridgeErrorKind::DiscoveryFailed);
        }
        let Some(result) = value.get("result") else {
            return Err(BridgeErrorKind::DiscoveryFailed);
        };
        if let Some(list) = result.get("tools").and_then(Value::as_array) {
            for tool in list {
                if let Some(parsed) = parse_tool(tool) {
                    tools.push(parsed);
                }
            }
        }
        cursor = result
            .get("nextCursor")
            .and_then(Value::as_str)
            .filter(|cursor| !cursor.is_empty())
            .map(str::to_string);
        if cursor.is_none() {
            break;
        }
    }
    Ok(DiscoveredServer {
        decl: decl.clone(),
        session_id,
        tools,
    })
}

fn parse_tool(tool: &Value) -> Option<McpTool> {
    let name = tool
        .get("name")
        .and_then(Value::as_str)
        .filter(|name| !name.is_empty())?
        .to_string();
    let description = tool
        .get("description")
        .and_then(Value::as_str)
        .map(str::to_string);
    let input_schema = tool
        .get("inputSchema")
        .filter(|schema| schema.is_object())
        .cloned()
        .unwrap_or_else(|| json!({"type": "object", "properties": {}}));
    Some(McpTool {
        name,
        description,
        input_schema,
    })
}

/// 执行一次 `tools/call`：只保留文本结果；`isError: true`、RPC 错误与 HTTP 失败按类别返回。
#[cfg(test)]
pub async fn call_tool(
    http: &reqwest::Client,
    server: &DiscoveredServer,
    rpc_id: u64,
    tool_name: &str,
    arguments: &Value,
) -> Result<ToolCallOutput, BridgeErrorKind> {
    let body = json!({
        "jsonrpc": "2.0",
        "id": rpc_id,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments}
    });
    let (payload, _) = post_rpc(
        http,
        &server.decl,
        server.session_id.as_deref(),
        &body,
        true,
        Stage::Execution,
    )
    .await?;
    let value = payload.ok_or(BridgeErrorKind::ExecutionFailed)?;
    if let Some(error) = value.get("error") {
        let code = error.get("code").and_then(Value::as_i64);
        return Err(if code == Some(-32602) {
            BridgeErrorKind::ToolNotFound
        } else {
            BridgeErrorKind::ExecutionFailed
        });
    }
    let Some(result) = value.get("result") else {
        return Err(BridgeErrorKind::ExecutionFailed);
    };
    if result.get("isError").and_then(Value::as_bool) == Some(true) {
        return Err(BridgeErrorKind::ExecutionFailed);
    }
    let mut text_blocks = Vec::new();
    if let Some(content) = result.get("content").and_then(Value::as_array) {
        for (index, item) in content.iter().enumerate() {
            if item.get("type").and_then(Value::as_str) == Some("text") {
                if let Some(text) = item.get("text").and_then(Value::as_str) {
                    text_blocks.push(json!({"type": "text", "text": text}));
                    continue;
                }
            }
            crate::wire::diagnostics::emit_with_formats(
                &Diagnostic::new(
                    DIAG_MCP_CONTENT_DROPPED,
                    format!("content[{index}]"),
                    DiagnosticLevel::Warn,
                ),
                crate::anthropic_chat::SOURCE_FORMAT,
                crate::anthropic_chat::TARGET_FORMAT,
                None,
            );
        }
    }
    let text = text_blocks
        .iter()
        .filter_map(|block| block.get("text").and_then(Value::as_str))
        .collect::<Vec<_>>()
        .join("\n");
    Ok(ToolCallOutput { text_blocks, text })
}

/// #352：一次 MCP 逻辑操作的超时与重试参数。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct RpcLimits {
    /// 每次 MCP HTTP 请求的总时限（毫秒）。
    pub timeout_ms: u64,
    /// 每个逻辑操作最多重试次数。
    pub max_retries: u32,
}

/// #352 发现：带超时、有限重试与显式令牌的 `initialize` → `notifications/initialized` → `tools/list`。
pub async fn discover_server_managed(
    http: &reqwest::Client,
    decl: &ServerDecl,
    token: Option<&SecretString>,
    limits: RpcLimits,
) -> Result<DiscoveredServer, BridgeErrorKind> {
    let mut next_id = 1_u64;
    let init_body = json!({
        "jsonrpc": "2.0",
        "id": next_id,
        "method": "initialize",
        "params": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {
                "name": "aigateway",
                "version": env!("CARGO_PKG_VERSION")
            }
        }
    });
    let (payload, session_id) = post_rpc_managed(
        http,
        &decl.url,
        token,
        None,
        &init_body,
        true,
        Stage::Discovery,
        limits,
    )
    .await?;
    next_id += 1;
    let value = payload.ok_or(BridgeErrorKind::DiscoveryFailed)?;
    if value.get("error").is_some() || value.get("result").is_none() {
        return Err(BridgeErrorKind::DiscoveryFailed);
    }

    let notify_body = json!({"jsonrpc": "2.0", "method": "notifications/initialized"});
    let (_, notify_session) = post_rpc_managed(
        http,
        &decl.url,
        token,
        session_id.as_deref(),
        &notify_body,
        false,
        Stage::Discovery,
        limits,
    )
    .await?;
    let session_id = session_id.or(notify_session);

    let mut tools = Vec::new();
    let mut cursor: Option<String> = None;
    let mut pages = 0_usize;
    loop {
        pages += 1;
        if pages > MAX_DISCOVERY_PAGES {
            return Err(BridgeErrorKind::DiscoveryFailed);
        }
        let params = match &cursor {
            Some(cursor) => json!({"cursor": cursor}),
            None => json!({}),
        };
        let body = json!({
            "jsonrpc": "2.0",
            "id": next_id,
            "method": "tools/list",
            "params": params
        });
        next_id += 1;
        let (payload, _) = post_rpc_managed(
            http,
            &decl.url,
            token,
            session_id.as_deref(),
            &body,
            true,
            Stage::Discovery,
            limits,
        )
        .await?;
        let value = payload.ok_or(BridgeErrorKind::DiscoveryFailed)?;
        if value.get("error").is_some() {
            return Err(BridgeErrorKind::DiscoveryFailed);
        }
        let Some(result) = value.get("result") else {
            return Err(BridgeErrorKind::DiscoveryFailed);
        };
        if let Some(list) = result.get("tools").and_then(Value::as_array) {
            for tool in list {
                if let Some(parsed) = parse_tool(tool) {
                    tools.push(parsed);
                }
            }
        }
        cursor = result
            .get("nextCursor")
            .and_then(Value::as_str)
            .filter(|cursor| !cursor.is_empty())
            .map(str::to_string);
        if cursor.is_none() {
            break;
        }
    }
    Ok(DiscoveredServer {
        decl: decl.clone(),
        session_id,
        tools,
    })
}

/// #352 工具调用：带总超时、有限重试与显式令牌的 `tools/call`。
pub async fn call_tool_managed(
    http: &reqwest::Client,
    server: &DiscoveredServer,
    token: Option<&SecretString>,
    rpc_id: u64,
    tool_name: &str,
    arguments: &Value,
    limits: RpcLimits,
) -> Result<ToolCallOutput, BridgeErrorKind> {
    let body = json!({
        "jsonrpc": "2.0",
        "id": rpc_id,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments}
    });
    let (payload, _) = post_rpc_managed(
        http,
        &server.decl.url,
        token,
        server.session_id.as_deref(),
        &body,
        true,
        Stage::Execution,
        limits,
    )
    .await?;
    let value = payload.ok_or(BridgeErrorKind::ExecutionFailed)?;
    if let Some(error) = value.get("error") {
        let code = error.get("code").and_then(Value::as_i64);
        return Err(if code == Some(-32602) {
            BridgeErrorKind::ToolNotFound
        } else {
            BridgeErrorKind::ExecutionFailed
        });
    }
    let Some(result) = value.get("result") else {
        return Err(BridgeErrorKind::ExecutionFailed);
    };
    if result.get("isError").and_then(Value::as_bool) == Some(true) {
        return Err(BridgeErrorKind::ExecutionFailed);
    }
    let mut text_blocks = Vec::new();
    if let Some(content) = result.get("content").and_then(Value::as_array) {
        for (index, item) in content.iter().enumerate() {
            if item.get("type").and_then(Value::as_str) == Some("text") {
                if let Some(text) = item.get("text").and_then(Value::as_str) {
                    text_blocks.push(json!({"type": "text", "text": text}));
                    continue;
                }
            }
            crate::wire::diagnostics::emit_with_formats(
                &Diagnostic::new(
                    DIAG_MCP_CONTENT_DROPPED,
                    format!("content[{index}]"),
                    DiagnosticLevel::Warn,
                ),
                crate::anthropic_chat::SOURCE_FORMAT,
                crate::anthropic_chat::TARGET_FORMAT,
                None,
            );
        }
    }
    let text = text_blocks
        .iter()
        .filter_map(|block| block.get("text").and_then(Value::as_str))
        .collect::<Vec<_>>()
        .join("\n");
    Ok(ToolCallOutput { text_blocks, text })
}

struct SendResponse {
    status: u16,
    content_type: Option<String>,
    session_id: Option<String>,
    bytes: Vec<u8>,
}

enum SendError {
    Reqwest(reqwest::Error),
    Body,
}

async fn send_once(
    http: &reqwest::Client,
    url: &str,
    token: Option<&SecretString>,
    session_id: Option<&str>,
    body: &[u8],
) -> Result<SendResponse, SendError> {
    let mut request = http
        .post(url)
        .header("content-type", "application/json")
        .header("accept", "application/json, text/event-stream");
    if let Some(token) = token {
        let token = token.expose();
        if !token.is_empty() {
            request = request.header("authorization", format!("Bearer {token}"));
        }
    }
    if let Some(session_id) = session_id {
        request = request
            .header("mcp-session-id", session_id)
            .header("mcp-protocol-version", PROTOCOL_VERSION);
    }
    let response = request
        .body(body.to_vec())
        .send()
        .await
        .map_err(SendError::Reqwest)?;
    let status = response.status().as_u16();
    let content_type = response
        .headers()
        .get("content-type")
        .and_then(|value| value.to_str().ok())
        .map(str::to_string);
    let session_id = response
        .headers()
        .get("mcp-session-id")
        .and_then(|value| value.to_str().ok())
        .map(str::to_string);
    let bytes = response
        .bytes()
        .await
        .map_err(|_| SendError::Body)?
        .to_vec();
    Ok(SendResponse {
        status,
        content_type,
        session_id,
        bytes,
    })
}

/// #352 受治理的 JSON-RPC 请求：每次尝试单独计时；按阶段决定可重试类别。
#[allow(clippy::too_many_arguments)]
async fn post_rpc_managed(
    http: &reqwest::Client,
    url: &str,
    token: Option<&SecretString>,
    session_id: Option<&str>,
    payload: &Value,
    expect_body: bool,
    stage: Stage,
    limits: RpcLimits,
) -> Result<(Option<Value>, Option<String>), BridgeErrorKind> {
    let body = serde_json::to_vec(payload).map_err(|_| stage.failure())?;
    let attempts = 1 + limits.max_retries as usize;
    let timeout = Duration::from_millis(limits.timeout_ms.max(1));
    let mut last = stage.failure();
    for attempt in 0..attempts {
        let result =
            tokio::time::timeout(timeout, send_once(http, url, token, session_id, &body)).await;
        let (kind, retryable) = match result {
            Err(_) => (
                BridgeErrorKind::RequestTimedOut,
                matches!(stage, Stage::Discovery),
            ),
            Ok(Err(SendError::Reqwest(error))) => {
                let retryable = match stage {
                    Stage::Discovery => true,
                    Stage::Execution => error.is_connect(),
                };
                let kind = if error.is_timeout() {
                    BridgeErrorKind::RequestTimedOut
                } else {
                    BridgeErrorKind::ConnectionFailed
                };
                (kind, retryable)
            }
            Ok(Err(SendError::Body)) => (
                BridgeErrorKind::ConnectionFailed,
                matches!(stage, Stage::Discovery),
            ),
            Ok(Ok(response)) => {
                if response.status == 401 || response.status == 403 {
                    return Err(BridgeErrorKind::AuthFailed);
                }
                if response.status >= 500 {
                    let kind = match stage {
                        Stage::Discovery => BridgeErrorKind::DiscoveryFailed,
                        Stage::Execution => BridgeErrorKind::ExecutionFailed,
                    };
                    (kind, matches!(stage, Stage::Discovery))
                } else if !(200..300).contains(&response.status) {
                    return Err(stage.failure());
                } else if !expect_body {
                    return Ok((None, response.session_id));
                } else {
                    let Some(value) =
                        parse_rpc_payload(response.content_type.as_deref(), &response.bytes)
                    else {
                        return Err(stage.failure());
                    };
                    return Ok((Some(value), response.session_id));
                }
            }
        };
        last = kind;
        if !retryable || attempt + 1 >= attempts {
            break;
        }
    }
    Err(last)
}

#[cfg(test)]
async fn post_rpc(
    http: &reqwest::Client,
    decl: &ServerDecl,
    session_id: Option<&str>,
    payload: &Value,
    expect_body: bool,
    stage: Stage,
) -> Result<(Option<Value>, Option<String>), BridgeErrorKind> {
    let body = serde_json::to_vec(payload).map_err(|_| stage.failure())?;
    let mut request = http
        .post(&decl.url)
        .header("content-type", "application/json")
        .header("accept", "application/json, text/event-stream");
    if let Some(token) = decl
        .authorization_token
        .as_deref()
        .filter(|token| !token.is_empty())
    {
        request = request.header("authorization", format!("Bearer {token}"));
    }
    if let Some(session_id) = session_id {
        request = request
            .header("mcp-session-id", session_id)
            .header("mcp-protocol-version", PROTOCOL_VERSION);
    }
    let response = request
        .body(body)
        .send()
        .await
        .map_err(|_| BridgeErrorKind::ConnectionFailed)?;
    let status = response.status().as_u16();
    let content_type = response
        .headers()
        .get("content-type")
        .and_then(|value| value.to_str().ok())
        .map(str::to_string);
    let response_session = response
        .headers()
        .get("mcp-session-id")
        .and_then(|value| value.to_str().ok())
        .map(str::to_string);
    if status == 401 || status == 403 {
        return Err(BridgeErrorKind::AuthFailed);
    }
    if !(200..300).contains(&status) {
        return Err(stage.failure());
    }
    if !expect_body {
        return Ok((None, response_session));
    }
    let bytes = response
        .bytes()
        .await
        .map_err(|_| BridgeErrorKind::ConnectionFailed)?;
    let Some(value) = parse_rpc_payload(content_type.as_deref(), &bytes) else {
        return Err(stage.failure());
    };
    Ok((Some(value), response_session))
}

/// 解析 JSON-RPC 响应体：支持 JSON 与 `text/event-stream`（取第一条带 result/error 的 data）。
fn parse_rpc_payload(content_type: Option<&str>, bytes: &[u8]) -> Option<Value> {
    if content_type.is_some_and(|value| value.to_ascii_lowercase().contains("text/event-stream")) {
        return parse_sse_payload(bytes);
    }
    serde_json::from_slice(bytes).ok()
}

fn parse_sse_payload(bytes: &[u8]) -> Option<Value> {
    let text = String::from_utf8_lossy(bytes).replace("\r\n", "\n");
    for block in text.split("\n\n") {
        let mut data_lines = Vec::new();
        for line in block.lines() {
            if let Some(rest) = line.strip_prefix("data:") {
                data_lines.push(rest.trim_start());
            }
        }
        if data_lines.is_empty() {
            continue;
        }
        let joined = data_lines.join("\n");
        let trimmed = joined.trim();
        if trimmed.is_empty() || trimmed == "[DONE]" {
            continue;
        }
        if let Ok(value) = serde_json::from_str::<Value>(trimmed) {
            if value.get("result").is_some() || value.get("error").is_some() {
                return Some(value);
            }
        }
    }
    None
}

/// 把上游 SSE 字节切成块并取每块的 `data:` 文本（供流式轮次解析复用）。
pub(crate) fn sse_blocks(bytes: &[u8]) -> Result<Vec<String>, ()> {
    let mut framer = SseFramer::new();
    framer.push(bytes);
    let mut blocks = Vec::new();
    loop {
        match framer.next_block() {
            Ok(Some(block)) => blocks.push(block),
            Ok(None) => break,
            Err(_) => return Err(()),
        }
    }
    if let Some(tail) = framer.take_tail() {
        blocks.push(tail);
    }
    Ok(blocks)
}

/// 从一块 SSE 事件里取 `data:` 文本。
pub(crate) fn block_data(block: &str) -> Option<String> {
    extract_data(block)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::mcp_bridge::declaration::Toolset;
    use crate::mcp_bridge::test_support::{
        test_http_client, MockMcp, MockMcpConfig, MockMcpRequest, MockToolReply,
    };

    fn decl(url: String, token: Option<&str>) -> ServerDecl {
        ServerDecl {
            name: "srv".to_string(),
            url,
            authorization_token: token.map(str::to_string),
            toolset: Toolset::default(),
        }
    }

    fn tool_json(name: &str, description: &str) -> Value {
        json!({"name": name, "description": description, "inputSchema": {"type": "object", "properties": {}}})
    }

    #[tokio::test]
    async fn discovers_tools_with_pagination_sse_and_session_headers() {
        let cfg = MockMcpConfig {
            page_size: 2,
            sse_methods: vec!["tools/list"],
            session_id: "sess-1".to_string(),
            ..MockMcpConfig::default()
        }
        .with_tools(vec![
            tool_json("weather", "天气"),
            tool_json("search", "搜索"),
            tool_json("clock", "时间"),
        ]);
        let mcp = MockMcp::start(cfg).await;
        let client = test_http_client();
        let discovered = discover_server(&client, &decl(mcp.url(), Some("tok")))
            .await
            .expect("发现应成功");
        assert_eq!(discovered.session_id.as_deref(), Some("sess-1"));
        assert_eq!(discovered.tools.len(), 3);
        assert_eq!(discovered.tools[0].name, "weather");
        assert_eq!(discovered.tools[0].description.as_deref(), Some("天气"));
        let requests = mcp.requests();
        assert_eq!(
            mcp.methods(),
            vec![
                "initialize",
                "notifications/initialized",
                "tools/list",
                "tools/list"
            ]
        );
        assert_eq!(
            requests[0]
                .params
                .as_ref()
                .and_then(|params| params.get("protocolVersion")),
            Some(&json!("2025-06-18"))
        );
        for request in &requests {
            assert_eq!(request.header("authorization"), Some("Bearer tok"));
            let accept = request.header("accept").unwrap_or_default();
            assert!(accept.contains("application/json"));
            assert!(accept.contains("text/event-stream"));
        }
        for request in requests.iter().skip(1) {
            assert_eq!(request.header("mcp-session-id"), Some("sess-1"));
            assert_eq!(request.header("mcp-protocol-version"), Some("2025-06-18"));
            assert_eq!(request.path, "/mcp");
        }
        let list_requests: Vec<&MockMcpRequest> = requests
            .iter()
            .filter(|request| request.method.as_deref() == Some("tools/list"))
            .collect();
        assert_eq!(
            list_requests[1]
                .params
                .as_ref()
                .and_then(|params| params.get("cursor")),
            Some(&json!("2"))
        );
    }

    #[tokio::test]
    async fn discovery_failure_categories_are_distinct() {
        let client = test_http_client();
        // 授权失败（401 / 403）
        for status in [401_u16, 403] {
            let mcp = MockMcp::start(MockMcpConfig {
                auth_status: Some(status),
                ..MockMcpConfig::default()
            })
            .await;
            assert_eq!(
                discover_server(&client, &decl(mcp.url(), None)).await,
                Err(BridgeErrorKind::AuthFailed)
            );
        }
        // initialize HTTP 错误、原始 JSON-RPC 错误、缺少 result
        let mcp = MockMcp::start(MockMcpConfig {
            initialize_status: Some(500),
            ..MockMcpConfig::default()
        })
        .await;
        assert_eq!(
            discover_server(&client, &decl(mcp.url(), None)).await,
            Err(BridgeErrorKind::DiscoveryFailed)
        );
        for raw in [
            r#"{"jsonrpc":"2.0","id":1,"error":{"code":-32603,"message":"x"}}"#,
            r#"{"jsonrpc":"2.0","id":1}"#,
            "not-json",
        ] {
            let mcp = MockMcp::start(MockMcpConfig {
                initialize_raw: Some(raw.to_string()),
                ..MockMcpConfig::default()
            })
            .await;
            assert_eq!(
                discover_server(&client, &decl(mcp.url(), None)).await,
                Err(BridgeErrorKind::DiscoveryFailed)
            );
        }
        // notifications/initialized 失败
        let mcp = MockMcp::start(MockMcpConfig {
            notify_status: Some(500),
            ..MockMcpConfig::default()
        })
        .await;
        assert_eq!(
            discover_server(&client, &decl(mcp.url(), None)).await,
            Err(BridgeErrorKind::DiscoveryFailed)
        );
        // tools/list 失败：HTTP 502、JSON-RPC 错误、非法 JSON、缺 result
        for cfg in [
            MockMcpConfig {
                tools_list_status: Some(502),
                ..MockMcpConfig::default()
            },
            MockMcpConfig {
                tools_list_rpc_error: Some((-32603, "boom".to_string())),
                ..MockMcpConfig::default()
            },
            MockMcpConfig {
                invalid_json_methods: vec!["tools/list"],
                ..MockMcpConfig::default()
            },
            MockMcpConfig {
                missing_result_methods: vec!["tools/list"],
                ..MockMcpConfig::default()
            },
        ] {
            let mcp = MockMcp::start(cfg).await;
            assert_eq!(
                discover_server(&client, &decl(mcp.url(), None)).await,
                Err(BridgeErrorKind::DiscoveryFailed)
            );
        }
        // 连接失败：未监听端口
        assert_eq!(
            discover_server(&client, &decl("http://127.0.0.1:1/mcp".to_string(), None)).await,
            Err(BridgeErrorKind::ConnectionFailed)
        );
    }

    #[tokio::test]
    async fn call_tool_maps_results_and_failures() {
        let cfg = MockMcpConfig::default()
            .with_tools(vec![tool_json("weather", "天气")])
            .with_reply(
                "weather",
                MockToolReply::Content(vec![
                    json!({"type": "text", "text": "第一行"}),
                    json!({"type": "image", "data": "ignored"}),
                    json!({"type": "text", "text": "第二行"}),
                ]),
            );
        let mcp = MockMcp::start(cfg).await;
        let server = DiscoveredServer {
            decl: decl(mcp.url(), Some("tok")),
            session_id: Some("sess-1".to_string()),
            tools: Vec::new(),
        };
        let client = test_http_client();
        let output = call_tool(&client, &server, 7, "weather", &json!({"city": "北京"}))
            .await
            .expect("调用成功");
        assert_eq!(
            output.text_blocks,
            vec![
                json!({"type": "text", "text": "第一行"}),
                json!({"type": "text", "text": "第二行"})
            ]
        );
        assert_eq!(output.text, "第一行\n第二行");
        let call = mcp.tool_calls().pop().expect("一次 tools/call");
        assert_eq!(call.header("authorization"), Some("Bearer tok"));
        assert_eq!(call.header("mcp-session-id"), Some("sess-1"));
        assert_eq!(call.header("mcp-protocol-version"), Some("2025-06-18"));
        let params = call.params.expect("params");
        assert_eq!(params["name"], "weather");
        assert_eq!(params["arguments"], json!({"city": "北京"}));

        // 默认回复与空/非数组 content
        let output = call_tool(&client, &server, 8, "other", &json!({}))
            .await
            .expect("默认回复");
        assert_eq!(output.text, "ok:other");
    }

    #[tokio::test]
    async fn call_tool_classifies_each_failure() {
        let client = test_http_client();
        let cases = [
            (
                MockToolReply::IsError(vec![json!({"type": "text", "text": "raw"})]),
                BridgeErrorKind::ExecutionFailed,
            ),
            (
                MockToolReply::RpcError {
                    code: -32602,
                    message: "not found".to_string(),
                },
                BridgeErrorKind::ToolNotFound,
            ),
            (
                MockToolReply::RpcError {
                    code: -32603,
                    message: "boom".to_string(),
                },
                BridgeErrorKind::ExecutionFailed,
            ),
            (
                MockToolReply::HttpStatus {
                    status: 500,
                    body: "raw".to_string(),
                },
                BridgeErrorKind::ExecutionFailed,
            ),
        ];
        for (reply, expected) in cases {
            let mcp = MockMcp::start(MockMcpConfig::default().with_reply("weather", reply)).await;
            let server = DiscoveredServer {
                decl: decl(mcp.url(), None),
                session_id: None,
                tools: Vec::new(),
            };
            assert_eq!(
                call_tool(&client, &server, 1, "weather", &json!({})).await,
                Err(expected)
            );
        }
        // 授权失败
        let mcp = MockMcp::start(MockMcpConfig {
            auth_status: Some(403),
            ..MockMcpConfig::default()
        })
        .await;
        let server = DiscoveredServer {
            decl: decl(mcp.url(), None),
            session_id: None,
            tools: Vec::new(),
        };
        assert_eq!(
            call_tool(&client, &server, 1, "weather", &json!({})).await,
            Err(BridgeErrorKind::AuthFailed)
        );
        // 非法 JSON / 缺 result / 连接失败
        for cfg in [
            MockMcpConfig {
                invalid_json_methods: vec!["tools/call"],
                ..MockMcpConfig::default()
            },
            MockMcpConfig {
                missing_result_methods: vec!["tools/call"],
                ..MockMcpConfig::default()
            },
        ] {
            let mcp = MockMcp::start(cfg).await;
            let server = DiscoveredServer {
                decl: decl(mcp.url(), None),
                session_id: None,
                tools: Vec::new(),
            };
            assert_eq!(
                call_tool(&client, &server, 1, "weather", &json!({})).await,
                Err(BridgeErrorKind::ExecutionFailed)
            );
        }
        let server = DiscoveredServer {
            decl: decl("http://127.0.0.1:1/mcp".to_string(), None),
            session_id: None,
            tools: Vec::new(),
        };
        assert_eq!(
            call_tool(&client, &server, 1, "weather", &json!({})).await,
            Err(BridgeErrorKind::ConnectionFailed)
        );
    }

    #[test]
    fn parses_json_and_sse_rpc_payloads() {
        let json_body = br#"{"jsonrpc":"2.0","id":1,"result":{"tools":[]}}"#;
        let value = parse_rpc_payload(Some("application/json"), json_body).expect("JSON 响应");
        assert!(value.get("result").is_some());

        let sse =
            b"event: message\ndata: {\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{\"tools\":[]}}\n\n";
        let value = parse_rpc_payload(Some("text/event-stream"), sse).expect("SSE 响应");
        assert_eq!(value["id"], 1);
        assert!(parse_rpc_payload(Some("text/event-stream"), b"data: not json\n\n").is_none());
        assert!(parse_rpc_payload(Some("text/event-stream"), b"data: [DONE]\n\n").is_none());
        let multi =
            b"event: message\ndata: {\"jsonrpc\":\"2.0\",\ndata: \"id\":1,\"result\":{}}\n\n";
        let value = parse_rpc_payload(Some("text/event-stream"), multi).expect("多行 data");
        assert!(value.get("result").is_some());
    }

    #[test]
    fn parses_tool_definition_with_defaults() {
        let tool =
            parse_tool(&json!({"name": "weather", "description": "天气"})).expect("合法工具");
        assert_eq!(tool.name, "weather");
        assert_eq!(tool.description.as_deref(), Some("天气"));
        assert_eq!(
            tool.input_schema,
            json!({"type": "object", "properties": {}})
        );
        assert!(parse_tool(&json!({"name": ""})).is_none());
        assert!(parse_tool(&json!({})).is_none());
        let schema = json!({"type": "object", "properties": {"city": {"type": "string"}}});
        let tool = parse_tool(&json!({"name": "x", "inputSchema": schema})).expect("带参数");
        assert_eq!(tool.input_schema, schema);
    }

    #[test]
    fn sse_blocks_extracts_events_and_tail() {
        let blocks =
            sse_blocks(b"data: {\"a\":1}\n\ndata: {\"a\":2}\n\ndata: {\"a\":3}").expect("分块");
        assert_eq!(blocks.len(), 3);
        assert_eq!(
            block_data(&blocks[0]).as_deref().map(str::trim),
            Some("{\"a\":1}")
        );
        assert_eq!(
            block_data(&blocks[2]).as_deref().map(str::trim),
            Some("{\"a\":3}")
        );
    }
}
