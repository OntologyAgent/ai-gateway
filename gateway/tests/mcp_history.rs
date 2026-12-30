//! #350 Anthropic MCP 历史内容块兼容与降级：黑盒集成测试。
//!
//! 每个用例起独立网关子进程，按 Anthropic Messages 入口（`POST /v1/messages`）分别选到
//! `openai_chat` 或原生 `anthropic_messages` 接入点；假上游用 wiremock 记录实际收到的
//! 请求体、请求头，并对客户端响应做断言；转换诊断从网关 JSON 日志回读。
//!
//! 断言口径来自已审设计 `docs/design/350-MCP历史内容块兼容与降级.md`：
//! - AC-1：主口径（同一条 assistant 消息内调用与结果）与兼容口径（紧邻下一条 user 消息）
//!   改写为标准 `tool_calls` / `role: "tool"` 消息，顺序、编号、名称、参数、文本结果对应；
//!   图片/非文本结果块按既有规则丢弃并记 `anthropic_block_ignored` 诊断。
//! - AC-2：残缺、孤立、重复、角色不符的 MCP 块、`mcp_tool_listing`、顶层 `mcp_servers`
//!   与 `tools` 中的 `mcp_toolset` 一律丢弃并记带路径不带值的诊断，不补造工具结果，
//!   不泄露块内容或授权令牌。
//! - AC-3：OpenAI Chat 路径沿用最小出站头集合，不转发任何客户端请求标记（含 MCP 与非
//!   MCP beta）；原生路径对照保留 `anthropic-beta`。
//! - AC-4：原生 Anthropic Messages 上游原样收到请求字节与请求头，客户端原样收到响应字节。
mod common;

use std::path::Path;
use std::time::Duration;

use common::{
    chat_client, conversion_diagnostics, mock_upstream, read_log, spawn_gateway, TestGateway,
};
use serde_json::{json, Value};
use wiremock::{
    matchers::{method, path},
    Mock, MockServer, Request, ResponseTemplate,
};

const CHAT_REPLY: &str = r#"{"id":"chatcmpl-mcp","object":"chat.completion","created":1,"model":"mcp-chat","choices":[{"index":0,"message":{"role":"assistant","content":"上游正常回答"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14}}"#;

const NATIVE_REPLY: &str = r#"{"id":"msg_native","type":"message","role":"assistant","model":"mcp-native","content":[{"type":"mcp_tool_use","id":"mcp_reply","name":"forecast","server_name":"weather","input":{"city":"上海"}},{"type":"mcp_tool_result","tool_use_id":"mcp_reply","is_error":false,"content":[{"type":"text","text":"上海 小雨"}]}],"stop_reason":"end_turn","usage":{"input_tokens":5,"output_tokens":3}}"#;

async fn build_registry(db: &Path, upstream_base: &str, format: &str, model: &str) {
    let options = sqlx::sqlite::SqliteConnectOptions::new()
        .filename(db)
        .create_if_missing(true);
    let pool = sqlx::sqlite::SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(options)
        .await
        .expect("打开登记库");
    let schema: String = include_str!("../registry-schema.sql")
        .lines()
        .filter(|line| !line.trim_start().starts_with("--"))
        .collect::<Vec<_>>()
        .join("\n");
    for stmt in schema.split(';') {
        let stmt = stmt.trim();
        if stmt.is_empty() {
            continue;
        }
        sqlx::query(sqlx::AssertSqlSafe(stmt))
            .execute(&pool)
            .await
            .expect("建表语句");
    }
    for table in ["endpoints", "providers"] {
        sqlx::query(sqlx::AssertSqlSafe(format!("DELETE FROM {table}")))
            .execute(&pool)
            .await
            .expect("清空示例数据");
    }
    sqlx::query(
        "INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('p', 'P', 'DEEPSEEK_API_KEY', 1)",
    )
    .execute(&pool)
    .await
    .expect("插入接入方");
    sqlx::query(
        "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) \
         VALUES ('e1', 'p', ?, ?, ?, ?, 'chat', 10, 1)",
    )
    .bind(model)
    .bind(format)
    .bind(model)
    .bind(upstream_base)
    .execute(&pool)
    .await
    .expect("插入接入点");
    pool.close().await;
}

async fn spawn_with_format(format: &str, model: &str, upstream_base: &str) -> TestGateway {
    let dir = std::env::temp_dir().join(format!(
        "ai-gateway-mcp-history-{}",
        uuid::Uuid::new_v4().simple()
    ));
    std::fs::create_dir_all(&dir).expect("建临时目录");
    let db = dir.join("registry.db");
    build_registry(&db, upstream_base, format, model).await;
    spawn_gateway(
        "http://127.0.0.1:1",
        &[(
            "GATEWAY_REGISTRY_SQLITE_PATH",
            db.to_str().expect("临时路径是 UTF-8"),
        )],
    )
    .await
}

async fn mount_chat_reply(up: &MockServer) {
    Mock::given(method("POST"))
        .and(path("/chat/completions"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(CHAT_REPLY.as_bytes().to_vec(), "application/json"),
        )
        .mount(up)
        .await;
}

async fn mount_native_reply(up: &MockServer) {
    Mock::given(method("POST"))
        .and(path("/v1/messages"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(NATIVE_REPLY.as_bytes().to_vec(), "application/json"),
        )
        .mount(up)
        .await;
}

async fn post_messages(gw: &TestGateway, body: &[u8], headers: &[(&str, &str)]) -> (u16, Vec<u8>) {
    let mut req = chat_client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("content-type", "application/json");
    for (name, value) in headers {
        req = req.header(*name, *value);
    }
    let resp = req.body(body.to_vec()).send().await.expect("发请求");
    let status = resp.status().as_u16();
    let bytes = resp.bytes().await.expect("读响应体").to_vec();
    (status, bytes)
}

async fn only_request(up: &MockServer) -> Request {
    let received = up.received_requests().await.expect("取请求记录");
    assert_eq!(received.len(), 1, "上游应当恰好收到一次请求");
    received.into_iter().next().expect("一条请求")
}

fn header_values(req: &Request, name: &str) -> Vec<String> {
    req.headers
        .get_all(name)
        .iter()
        .filter_map(|value| value.to_str().ok().map(str::to_string))
        .collect()
}

fn has_header(req: &Request, name: &str) -> bool {
    req.headers.get(name).is_some()
}

fn all_header_text(req: &Request) -> String {
    req.headers
        .iter()
        .flat_map(|(name, value)| {
            [
                name.as_str().to_string(),
                value.to_str().unwrap_or_default().to_string(),
            ]
        })
        .collect::<Vec<_>>()
        .join("\n")
}

/// 等诊断日志落盘后读出 `(完整日志, [(code, path)])`。
async fn diagnostics_after_request(gw: &TestGateway) -> (String, Vec<(String, String)>) {
    tokio::time::sleep(Duration::from_millis(300)).await;
    let log = read_log(gw).await;
    let entries = conversion_diagnostics(&log)
        .into_iter()
        .filter_map(|line| {
            let fields = line.get("fields")?;
            let code = fields.get("code")?.as_str()?.to_string();
            let path = fields.get("path")?.as_str()?.to_string();
            Some((code, path))
        })
        .collect();
    (log, entries)
}

fn assert_diag_path(entries: &[(String, String)], expected: &str) {
    let found = entries
        .iter()
        .any(|(_, p)| p == expected || p.starts_with(&format!("{expected}.")));
    assert!(found, "缺少路径 {expected} 的转换诊断: {entries:?}");
}

fn assert_image_diag(entries: &[(String, String)], expected_path: &str) {
    let found = entries
        .iter()
        .any(|(code, p)| code == "anthropic_block_ignored" && p == expected_path);
    assert!(
        found,
        "非文本结果块应按 anthropic_block_ignored 记诊断 path={expected_path}: {entries:?}"
    );
}

fn assert_no_sentinel(text: &str, where_: &str) {
    assert!(
        !text.contains("SENTINEL"),
        "{where_} 不得包含哨兵值（块内容/授权令牌泄露）"
    );
}

/// 核对每个 assistant `tool_calls[].id` 恰有一条对应 `role: "tool"` 消息，
/// 且每条 `tool` 消息都对应更早出现过的调用，无悬空调用与孤立工具消息。
fn assert_tool_call_pairing(messages: &[Value]) {
    let mut seen_calls: Vec<String> = Vec::new();
    for message in messages {
        match message.get("role").and_then(Value::as_str) {
            Some("assistant") => {
                if let Some(calls) = message.get("tool_calls").and_then(Value::as_array) {
                    for call in calls {
                        let id = call
                            .get("id")
                            .and_then(Value::as_str)
                            .expect("tool_calls 项必须有 id")
                            .to_string();
                        assert!(
                            !seen_calls.contains(&id),
                            "调用编号 {id} 重复出现: {messages:?}"
                        );
                        seen_calls.push(id);
                    }
                }
            }
            Some("tool") => {
                let id = message
                    .get("tool_call_id")
                    .and_then(Value::as_str)
                    .expect("tool 消息必须有 tool_call_id");
                assert!(
                    seen_calls.iter().any(|call| call == id),
                    "tool 消息 {id} 前面没有对应调用: {messages:?}"
                );
            }
            _ => {}
        }
    }
    for id in &seen_calls {
        let count = messages
            .iter()
            .filter(|message| {
                message.get("role").and_then(Value::as_str) == Some("tool")
                    && message.get("tool_call_id").and_then(Value::as_str) == Some(id.as_str())
            })
            .count();
        assert_eq!(count, 1, "调用 {id} 应恰有一条 tool 消息: {messages:?}");
    }
}

// ─── AC-1：完整 MCP 历史块降级 ───────────────────────────────────────────────

#[tokio::test]
async fn ac1_same_assistant_message_mcp_pair_is_rewritten_in_order() {
    let (up, base) = mock_upstream().await;
    mount_chat_reply(&up).await;
    let gw = spawn_with_format("openai_chat", "mcp-chat", &base).await;

    let request = json!({
        "model": "mcp-chat",
        "max_tokens": 64,
        "messages": [
            {"role": "user", "content": "开始查询"},
            {"role": "assistant", "content": [
                {"type": "mcp_tool_listing", "mcp_server_name": "weather-SENTINEL-LISTING",
                 "tools": [{"name": "forecast", "input_schema": {"type": "object"}}]},
                {"type": "text", "text": "查北京和上海天气"},
                {"type": "tool_use", "id": "toolu_time", "name": "get_time",
                 "input": {"tz": "Asia/Shanghai"}},
                {"type": "mcp_tool_use", "id": "mcp_1", "name": "forecast",
                 "server_name": "weather-SENTINEL-SERVER", "input": {"city": "北京", "days": 2}},
                {"type": "mcp_tool_use", "id": "mcp_2", "name": "forecast",
                 "server_name": "weather", "input": {"city": "上海"}},
                {"type": "mcp_tool_result", "tool_use_id": "mcp_1", "is_error": false,
                 "content": [
                    {"type": "text", "text": "北京 晴 12 度"},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                     "data": "SENTINEL-IMAGE-DATA"}},
                    {"type": "text", "text": "风力 2 级"}
                 ]},
                {"type": "mcp_tool_result", "tool_use_id": "mcp_2", "is_error": true,
                 "content": "上海 小雨"},
                {"type": "text", "text": "两个结果都拿到了"}
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_time", "content": "10:00"},
                {"type": "text", "text": "谢谢，简要总结"}
            ]}
        ]
    });
    let body = serde_json::to_vec(&request).expect("请求序列化");
    let (status, resp_body) = post_messages(&gw, &body, &[]).await;
    let resp_text = String::from_utf8_lossy(&resp_body);
    assert_eq!(status, 200, "body={resp_text}");
    let resp: Value = serde_json::from_slice(&resp_body).expect("响应是 JSON");
    assert_eq!(resp["type"], "message");
    assert_eq!(resp["content"][0]["text"], "上游正常回答");

    let req = only_request(&up).await;
    assert_eq!(req.url.path(), "/chat/completions");
    let sent: Value = serde_json::from_slice(&req.body).expect("上游请求体是 JSON");
    let expected_messages = json!([
        {"role": "user", "content": "开始查询"},
        {"role": "assistant", "content": "查北京和上海天气", "tool_calls": [
            {"id": "toolu_time", "type": "function",
             "function": {"name": "get_time", "arguments": "{\"tz\":\"Asia/Shanghai\"}"}},
            {"id": "mcp_1", "type": "function",
             "function": {"name": "forecast", "arguments": "{\"city\":\"北京\",\"days\":2}"}},
            {"id": "mcp_2", "type": "function",
             "function": {"name": "forecast", "arguments": "{\"city\":\"上海\"}"}}
        ]},
        {"role": "tool", "tool_call_id": "mcp_1", "content": "北京 晴 12 度\n风力 2 级"},
        {"role": "tool", "tool_call_id": "mcp_2", "content": "上海 小雨"},
        {"role": "assistant", "content": "两个结果都拿到了"},
        {"role": "tool", "tool_call_id": "toolu_time", "content": "10:00"},
        {"role": "user", "content": "谢谢，简要总结"}
    ]);
    assert_eq!(
        sent["messages"], expected_messages,
        "主口径改写与顺序不符: {sent}"
    );
    let messages = sent["messages"].as_array().expect("messages 数组");
    assert_tool_call_pairing(messages);

    let sent_text = String::from_utf8_lossy(&req.body);
    for banned in [
        "mcp_tool_use",
        "mcp_tool_result",
        "mcp_tool_listing",
        "server_name",
        "image_url",
        "data:image",
        "SENTINEL",
    ] {
        assert!(
            !sent_text.contains(banned),
            "上游请求体不得出现 {banned}: {sent_text}"
        );
    }

    let (log, entries) = diagnostics_after_request(&gw).await;
    assert_diag_path(&entries, "messages[1].content[0]");
    assert_image_diag(&entries, "messages[1].content[5].content[1]");
    assert_no_sentinel(&log, "网关日志");
}

#[tokio::test]
async fn ac1_adjacent_user_mcp_result_and_mixed_blocks_are_rewritten() {
    let (up, base) = mock_upstream().await;
    mount_chat_reply(&up).await;
    let gw = spawn_with_format("openai_chat", "mcp-chat", &base).await;

    let request = json!({
        "model": "mcp-chat",
        "max_tokens": 64,
        "messages": [
            {"role": "user", "content": "开始"},
            {"role": "assistant", "content": [
                {"type": "text", "text": "先看时间"},
                {"type": "tool_use", "id": "toolu_1", "name": "clock", "input": {"zone": "UTC"}},
                {"type": "mcp_tool_use", "id": "mcp_compat", "name": "lookup",
                 "server_name": "srv", "input": {"k": "v"}}
            ]},
            {"role": "user", "content": [
                {"type": "text", "text": "用户补充"},
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": "12:00"},
                {"type": "mcp_tool_result", "tool_use_id": "mcp_compat", "is_error": false,
                 "content": [
                    {"type": "text", "text": "第一行"},
                    {"type": "image", "source": {"type": "url",
                     "url": "https://example.invalid/SENTINEL-IMG-2"}},
                    {"type": "text", "text": "第二行"}
                 ]},
                {"type": "text", "text": "用户结尾"}
            ]}
        ]
    });
    let body = serde_json::to_vec(&request).expect("请求序列化");
    let (status, resp_body) = post_messages(&gw, &body, &[]).await;
    let resp_text = String::from_utf8_lossy(&resp_body);
    assert_eq!(status, 200, "body={resp_text}");
    let resp: Value = serde_json::from_slice(&resp_body).expect("响应是 JSON");
    assert_eq!(resp["type"], "message");
    assert_eq!(resp["content"][0]["text"], "上游正常回答");

    let req = only_request(&up).await;
    let sent: Value = serde_json::from_slice(&req.body).expect("上游请求体是 JSON");
    let expected_messages = json!([
        {"role": "user", "content": "开始"},
        {"role": "assistant", "content": "先看时间", "tool_calls": [
            {"id": "toolu_1", "type": "function",
             "function": {"name": "clock", "arguments": "{\"zone\":\"UTC\"}"}},
            {"id": "mcp_compat", "type": "function",
             "function": {"name": "lookup", "arguments": "{\"k\":\"v\"}"}}
        ]},
        {"role": "user", "content": "用户补充"},
        {"role": "tool", "tool_call_id": "toolu_1", "content": "12:00"},
        {"role": "tool", "tool_call_id": "mcp_compat", "content": "第一行\n第二行"},
        {"role": "user", "content": "用户结尾"}
    ]);
    assert_eq!(
        sent["messages"], expected_messages,
        "兼容口径改写与顺序不符: {sent}"
    );
    assert_tool_call_pairing(sent["messages"].as_array().expect("messages 数组"));

    let sent_text = String::from_utf8_lossy(&req.body);
    for banned in ["mcp_tool_use", "mcp_tool_result", "image_url", "SENTINEL"] {
        assert!(
            !sent_text.contains(banned),
            "上游请求体不得出现 {banned}: {sent_text}"
        );
    }

    let (log, entries) = diagnostics_after_request(&gw).await;
    assert_image_diag(&entries, "messages[2].content[2].content[1]");
    assert_no_sentinel(&log, "网关日志");
}

// ─── AC-2：残缺块、重复结果、清单块与声明的安全降级 ─────────────────────────

#[tokio::test]
async fn ac2_orphan_and_malformed_mcp_blocks_are_dropped_with_diagnostic_paths() {
    let (up, base) = mock_upstream().await;
    mount_chat_reply(&up).await;
    let gw = spawn_with_format("openai_chat", "mcp-chat", &base).await;

    let request = json!({
        "model": "mcp-chat",
        "max_tokens": 64,
        "messages": [
            {"role": "user", "content": "保留的用户文本"},
            {"role": "assistant", "content": [
                {"type": "text", "text": "前置说明"},
                {"type": "mcp_tool_use", "id": "mcp_good", "name": "search",
                 "input": {"q": "weather"}},
                {"type": "mcp_tool_result", "tool_use_id": "mcp_good", "content": "有效结果"},
                {"type": "mcp_tool_use", "id": "mcp_no_result", "name": "search",
                 "input": {"q": "SENTINEL-ORPHAN-CALL"}},
                {"type": "mcp_tool_result", "tool_use_id": "mcp_unknown",
                 "content": "SENTINEL-ORPHAN-RESULT"},
                {"type": "mcp_tool_result", "tool_use_id": "mcp_late",
                 "content": "SENTINEL-BEFORE-CALL"},
                {"type": "mcp_tool_use", "id": "mcp_late", "name": "search", "input": {"q": "late"}},
                {"type": "mcp_tool_use", "id": "", "name": "search", "input": {}},
                {"type": "mcp_tool_use", "id": "mcp_noname", "input": {}},
                {"type": "mcp_tool_use", "id": "mcp_badinput", "name": "search",
                 "input": "SENTINEL-NONOBJECT"},
                {"type": "mcp_tool_result", "content": "SENTINEL-MISSING-ID"},
                {"type": "mcp_tool_result", "tool_use_id": "mcp_no_content"},
                {"type": "text", "text": "收尾说明"}
            ]},
            {"role": "user", "content": [
                {"type": "text", "text": "继续"},
                {"type": "mcp_tool_use", "id": "user_bad", "name": "search",
                 "input": {"x": "SENTINEL-USER-ROLE"}},
                {"type": "mcp_tool_result", "tool_use_id": "mcp_cross",
                 "content": "SENTINEL-USER-ORPHAN"}
            ]},
            {"role": "assistant", "content": [
                {"type": "text", "text": "另一个助手"},
                {"type": "mcp_tool_use", "id": "mcp_far", "name": "search", "input": {"q": "far"}}
            ]},
            {"role": "user", "content": "间隔用户"},
            {"role": "user", "content": [
                {"type": "mcp_tool_result", "tool_use_id": "mcp_far",
                 "content": "SENTINEL-NON-ADJACENT"}
            ]}
        ]
    });
    let body = serde_json::to_vec(&request).expect("请求序列化");
    let (status, resp_body) = post_messages(&gw, &body, &[]).await;
    let resp_text = String::from_utf8_lossy(&resp_body);
    assert_eq!(status, 200, "body={resp_text}");
    let resp: Value = serde_json::from_slice(&resp_body).expect("响应是 JSON");
    assert_eq!(resp["type"], "message");
    assert_eq!(resp["content"][0]["text"], "上游正常回答");

    let req = only_request(&up).await;
    let sent: Value = serde_json::from_slice(&req.body).expect("上游请求体是 JSON");
    let expected_messages = json!([
        {"role": "user", "content": "保留的用户文本"},
        {"role": "assistant", "content": "前置说明", "tool_calls": [
            {"id": "mcp_good", "type": "function",
             "function": {"name": "search", "arguments": "{\"q\":\"weather\"}"}}
        ]},
        {"role": "tool", "tool_call_id": "mcp_good", "content": "有效结果"},
        {"role": "assistant", "content": "收尾说明"},
        {"role": "user", "content": "继续"},
        {"role": "assistant", "content": "另一个助手"},
        {"role": "user", "content": "间隔用户"}
    ]);
    assert_eq!(
        sent["messages"], expected_messages,
        "残缺块降级结果不符: {sent}"
    );
    assert_tool_call_pairing(sent["messages"].as_array().expect("messages 数组"));

    let sent_text = String::from_utf8_lossy(&req.body);
    assert_no_sentinel(&sent_text, "上游请求体");

    let (log, entries) = diagnostics_after_request(&gw).await;
    for dropped in [
        "messages[1].content[3]",
        "messages[1].content[4]",
        "messages[1].content[5]",
        "messages[1].content[6]",
        "messages[1].content[7]",
        "messages[1].content[8]",
        "messages[1].content[9]",
        "messages[1].content[10]",
        "messages[1].content[11]",
        "messages[2].content[1]",
        "messages[2].content[2]",
        "messages[3].content[1]",
        "messages[5].content[0]",
    ] {
        assert_diag_path(&entries, dropped);
    }
    assert_no_sentinel(&log, "网关日志");
    assert_no_sentinel(&resp_text, "客户端响应");
}

#[tokio::test]
async fn ac2_duplicate_mcp_results_keep_first_and_drop_later_ones() {
    let (up, base) = mock_upstream().await;
    mount_chat_reply(&up).await;
    let gw = spawn_with_format("openai_chat", "mcp-chat", &base).await;

    let request = json!({
        "model": "mcp-chat",
        "max_tokens": 64,
        "messages": [
            {"role": "user", "content": "开始"},
            {"role": "assistant", "content": [
                {"type": "mcp_tool_use", "id": "mcp_dup", "name": "lookup", "input": {"k": 1}},
                {"type": "mcp_tool_result", "tool_use_id": "mcp_dup", "content": "同消息第一条"},
                {"type": "mcp_tool_result", "tool_use_id": "mcp_dup",
                 "content": "SENTINEL-DUP-SECOND"},
                {"type": "mcp_tool_use", "id": "mcp_next", "name": "lookup", "input": {"k": 2}}
            ]},
            {"role": "user", "content": [
                {"type": "mcp_tool_result", "tool_use_id": "mcp_next",
                 "content": "下一条用户第一条"},
                {"type": "mcp_tool_result", "tool_use_id": "mcp_next",
                 "content": "SENTINEL-DUP-USER-SECOND"},
                {"type": "text", "text": "收尾"}
            ]},
            {"role": "user", "content": "结束"}
        ]
    });
    let body = serde_json::to_vec(&request).expect("请求序列化");
    let (status, resp_body) = post_messages(&gw, &body, &[]).await;
    let resp_text = String::from_utf8_lossy(&resp_body);
    assert_eq!(status, 200, "body={resp_text}");

    let req = only_request(&up).await;
    let sent: Value = serde_json::from_slice(&req.body).expect("上游请求体是 JSON");
    let expected_messages = json!([
        {"role": "user", "content": "开始"},
        {"role": "assistant", "content": null, "tool_calls": [
            {"id": "mcp_dup", "type": "function",
             "function": {"name": "lookup", "arguments": "{\"k\":1}"}}
        ]},
        {"role": "tool", "tool_call_id": "mcp_dup", "content": "同消息第一条"},
        {"role": "assistant", "content": null, "tool_calls": [
            {"id": "mcp_next", "type": "function",
             "function": {"name": "lookup", "arguments": "{\"k\":2}"}}
        ]},
        {"role": "tool", "tool_call_id": "mcp_next", "content": "下一条用户第一条"},
        {"role": "user", "content": "收尾"},
        {"role": "user", "content": "结束"}
    ]);
    assert_eq!(
        sent["messages"], expected_messages,
        "重复结果应只保留第一条: {sent}"
    );
    assert_tool_call_pairing(sent["messages"].as_array().expect("messages 数组"));

    let sent_text = String::from_utf8_lossy(&req.body);
    assert_no_sentinel(&sent_text, "上游请求体");

    let (log, entries) = diagnostics_after_request(&gw).await;
    assert_diag_path(&entries, "messages[1].content[2]");
    assert_diag_path(&entries, "messages[2].content[1]");
    assert_no_sentinel(&log, "网关日志");
}

#[tokio::test]
async fn ac2_image_only_mcp_result_becomes_empty_tool_content_with_diagnostic() {
    let (up, base) = mock_upstream().await;
    mount_chat_reply(&up).await;
    let gw = spawn_with_format("openai_chat", "mcp-chat", &base).await;

    let request = json!({
        "model": "mcp-chat",
        "max_tokens": 64,
        "messages": [
            {"role": "user", "content": "看图"},
            {"role": "assistant", "content": [
                {"type": "mcp_tool_use", "id": "mcp_img", "name": "view_image",
                 "input": {"url": "https://example.invalid/img.png"}},
                {"type": "mcp_tool_result", "tool_use_id": "mcp_img", "is_error": false,
                 "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                     "data": "SENTINEL-IMAGE-ONLY"}}
                 ]}
            ]},
            {"role": "user", "content": "继续"}
        ]
    });
    let body = serde_json::to_vec(&request).expect("请求序列化");
    let (status, resp_body) = post_messages(&gw, &body, &[]).await;
    let resp_text = String::from_utf8_lossy(&resp_body);
    assert_eq!(status, 200, "body={resp_text}");

    let req = only_request(&up).await;
    let sent: Value = serde_json::from_slice(&req.body).expect("上游请求体是 JSON");
    let expected_messages = json!([
        {"role": "user", "content": "看图"},
        {"role": "assistant", "content": null, "tool_calls": [
            {"id": "mcp_img", "type": "function",
             "function": {"name": "view_image",
              "arguments": "{\"url\":\"https://example.invalid/img.png\"}"}}
        ]},
        {"role": "tool", "tool_call_id": "mcp_img", "content": ""},
        {"role": "user", "content": "继续"}
    ]);
    assert_eq!(
        sent["messages"], expected_messages,
        "仅图片结果应转成空文本结果: {sent}"
    );
    assert_tool_call_pairing(sent["messages"].as_array().expect("messages 数组"));

    let sent_text = String::from_utf8_lossy(&req.body);
    for banned in ["image_url", "data:image", "SENTINEL"] {
        assert!(
            !sent_text.contains(banned),
            "上游请求体不得出现 {banned}: {sent_text}"
        );
    }

    let (log, entries) = diagnostics_after_request(&gw).await;
    assert_image_diag(&entries, "messages[1].content[1].content[0]");
    assert_no_sentinel(&log, "网关日志");
}

#[tokio::test]
async fn ac2_mcp_listing_and_server_declarations_are_dropped_without_leaking_tokens() {
    let (up, base) = mock_upstream().await;
    mount_chat_reply(&up).await;
    let gw = spawn_with_format("openai_chat", "mcp-chat", &base).await;

    let request = json!({
        "model": "mcp-chat",
        "max_tokens": 32,
        "mcp_servers": [{
            "type": "url",
            "url": "https://mcp.example.invalid/mcp?token=SENTINEL-URL",
            "name": "weather",
            "authorization_token": "SENTINEL-AUTH-TOKEN"
        }],
        "tools": [
            {"name": "keep_tool", "description": "普通工具",
             "input_schema": {"type": "object", "properties": {"x": {"type": "string"}}}},
            {"type": "mcp_toolset", "mcp_server_name": "weather",
             "configs": [{"name": "forecast"}],
             "tools": [{"name": "SENTINEL-TOOLSET-LIST"}]}
        ],
        "messages": [
            {"role": "user", "content": "开始"},
            {"role": "assistant", "content": [
                {"type": "text", "text": "查询工具"},
                {"type": "mcp_tool_listing", "mcp_server_name": "weather-SENTINEL-LISTING",
                 "tools": [{"name": "forecast", "description": "SENTINEL-LISTING-DESC"}]}
            ]},
            {"role": "user", "content": "继续"}
        ]
    });
    let body = serde_json::to_vec(&request).expect("请求序列化");
    let (status, resp_body) = post_messages(&gw, &body, &[]).await;
    let resp_text = String::from_utf8_lossy(&resp_body);
    assert_eq!(status, 200, "body={resp_text}");
    let resp: Value = serde_json::from_slice(&resp_body).expect("响应是 JSON");
    assert_eq!(resp["type"], "message");
    assert_eq!(resp["content"][0]["text"], "上游正常回答");

    let req = only_request(&up).await;
    let sent: Value = serde_json::from_slice(&req.body).expect("上游请求体是 JSON");
    let expected_messages = json!([
        {"role": "user", "content": "开始"},
        {"role": "assistant", "content": "查询工具"},
        {"role": "user", "content": "继续"}
    ]);
    assert_eq!(
        sent["messages"], expected_messages,
        "清单块丢弃不得影响有效文本: {sent}"
    );
    assert_eq!(
        sent["tools"],
        json!([{
            "type": "function",
            "function": {
                "name": "keep_tool",
                "description": "普通工具",
                "parameters": {"type": "object", "properties": {"x": {"type": "string"}}}
            }
        }]),
        "只保留普通工具定义，mcp_toolset 不得转发: {sent}"
    );
    assert!(
        sent.get("mcp_servers").is_none(),
        "顶层 mcp_servers 不得转发: {sent}"
    );

    let sent_text = String::from_utf8_lossy(&req.body);
    for banned in [
        "mcp_servers",
        "mcp_toolset",
        "mcp_tool_listing",
        "authorization_token",
        "SENTINEL",
    ] {
        assert!(
            !sent_text.contains(banned),
            "上游请求体不得出现 {banned}: {sent_text}"
        );
    }

    let (log, entries) = diagnostics_after_request(&gw).await;
    assert_diag_path(&entries, "mcp_servers");
    assert_diag_path(&entries, "tools[1]");
    assert_diag_path(&entries, "messages[1].content[1]");
    assert_no_sentinel(&log, "网关日志");
    assert_no_sentinel(&resp_text, "客户端响应");
}

// ─── AC-3：OpenAI Chat 路径不转发客户端请求标记 ──────────────────────────────

#[tokio::test]
async fn ac3_openai_chat_upstream_receives_no_client_request_headers_or_beta_markers() {
    let (up, base) = mock_upstream().await;
    mount_chat_reply(&up).await;
    let gw = spawn_with_format("openai_chat", "mcp-chat", &base).await;

    let request = json!({
        "model": "mcp-chat",
        "max_tokens": 16,
        "messages": [{"role": "user", "content": "你好"}]
    });
    let body = serde_json::to_vec(&request).expect("请求序列化");
    let (status, resp_body) = post_messages(
        &gw,
        &body,
        &[
            (
                "anthropic-beta",
                "mcp-client-2025-11-20, prompt-caching-2025-01-01",
            ),
            ("anthropic-beta", "mcp-client-2026-09-15"),
            ("anthropic-version", "2023-06-01"),
            ("x-client-custom", "SENTINEL-CLIENT-HEADER"),
            ("openai-organization", "org-sentinel"),
        ],
    )
    .await;
    let resp_text = String::from_utf8_lossy(&resp_body);
    assert_eq!(status, 200, "body={resp_text}");
    let resp: Value = serde_json::from_slice(&resp_body).expect("响应是 JSON");
    assert_eq!(resp["type"], "message");
    assert_eq!(resp["content"][0]["text"], "上游正常回答");

    let req = only_request(&up).await;
    assert_eq!(req.url.path(), "/chat/completions");
    let sent: Value = serde_json::from_slice(&req.body).expect("上游请求体是 JSON");
    assert_eq!(
        sent,
        json!({
            "model": "mcp-chat",
            "messages": [{"role": "user", "content": "你好"}],
            "max_tokens": 16
        }),
        "非 MCP 内容转换应与既有规则一致: {sent}"
    );

    // 最小出站头集合：网关自行构造的三个头 + HTTP 传输层自动加的
    // accept（reqwest 默认 `*/*`）、host / content-length。
    assert_eq!(
        header_values(&req, "content-type"),
        vec!["application/json"]
    );
    assert_eq!(header_values(&req, "accept-encoding"), vec!["identity"]);
    assert_eq!(
        header_values(&req, "authorization"),
        vec![format!("Bearer {}", gw.upstream_key)]
    );
    assert_eq!(
        header_values(&req, "accept"),
        vec!["*/*"],
        "accept 只能是传输层默认值，不得来自客户端"
    );
    let names: Vec<String> = req
        .headers
        .keys()
        .map(|name| name.as_str().to_string())
        .collect();
    for name in &names {
        assert!(
            [
                "content-type",
                "accept-encoding",
                "authorization",
                "accept",
                "host",
                "content-length"
            ]
            .contains(&name.as_str()),
            "出站头只允许最小集合，多出 {name}: {names:?}"
        );
    }
    for forbidden in [
        "anthropic-beta",
        "anthropic-version",
        "x-client-custom",
        "openai-organization",
        "x-api-key",
    ] {
        assert!(
            !has_header(&req, forbidden),
            "客户端请求头 {forbidden} 不得到达 OpenAI Chat 上游: {names:?}"
        );
    }
    let headers_text = all_header_text(&req);
    for banned in [
        "mcp-client-",
        "prompt-caching-2025-01-01",
        "SENTINEL-CLIENT-HEADER",
        "org-sentinel",
    ] {
        assert!(
            !headers_text.contains(banned),
            "上游请求头不得出现 {banned}: {headers_text}"
        );
    }
}

#[tokio::test]
async fn ac3_native_anthropic_control_receives_beta_markers_unchanged() {
    let (up, base) = mock_upstream().await;
    mount_native_reply(&up).await;
    let gw = spawn_with_format("anthropic_messages", "mcp-native-control", &base).await;

    let request = json!({
        "model": "mcp-native-control",
        "max_tokens": 16,
        "messages": [{"role": "user", "content": "hello"}]
    });
    let body = serde_json::to_vec(&request).expect("请求序列化");
    let (status, resp_body) = post_messages(
        &gw,
        &body,
        &[
            (
                "anthropic-beta",
                "mcp-client-2025-11-20, prompt-caching-2025-01-01",
            ),
            ("anthropic-beta", "mcp-client-2026-09-15"),
            ("x-client-custom", "keep-me"),
        ],
    )
    .await;
    assert_eq!(status, 200, "body={}", String::from_utf8_lossy(&resp_body));

    let req = only_request(&up).await;
    assert_eq!(req.url.path(), "/v1/messages");
    let beta = header_values(&req, "anthropic-beta");
    assert!(
        beta.contains(&"mcp-client-2025-11-20, prompt-caching-2025-01-01".to_string()),
        "原生路径必须原样保留第一条 anthropic-beta，含 MCP 与非 MCP 标记: {beta:?}"
    );
    assert!(
        beta.contains(&"mcp-client-2026-09-15".to_string()),
        "原生路径必须原样保留多行 anthropic-beta: {beta:?}"
    );
    assert_eq!(header_values(&req, "x-client-custom"), vec!["keep-me"]);
    assert_eq!(
        header_values(&req, "x-api-key"),
        vec![gw.upstream_key.clone()]
    );
    assert!(
        !has_header(&req, "authorization"),
        "客户端 authorization 必须被剥离"
    );
}

// ─── AC-4：原生 Anthropic Messages 上游原样直通 ──────────────────────────────

#[tokio::test]
async fn ac4_native_anthropic_passthrough_preserves_mcp_history_and_beta_bytes() {
    let (up, base) = mock_upstream().await;
    mount_native_reply(&up).await;
    let gw = spawn_with_format("anthropic_messages", "mcp-native", &base).await;

    // 故意保留非紧凑空格与键顺序：断言传输字节完全一致，不是 JSON 等价。
    let body = r#"{
  "model": "mcp-native",
  "max_tokens": 64,
  "mcp_servers": [
    {"type": "url", "url": "https://mcp.example.invalid/mcp", "name": "weather",
     "authorization_token": "SENTINEL-AUTH-TOKEN"}
  ],
  "tools": [
    {"type": "mcp_toolset", "mcp_server_name": "weather",
     "configs": [{"name": "forecast"}]}
  ],
  "messages": [
    {"role": "user", "content": [{"type": "text", "text": "查天气"}]},
    {"role": "assistant", "content": [
      {"type": "mcp_tool_listing", "mcp_server_name": "weather",
       "tools": [{"name": "forecast"}]},
      {"type": "text", "text": "我查一下"},
      {"type": "mcp_tool_use", "id": "mcp_1", "name": "forecast",
       "server_name": "weather", "input": {"city": "北京"}},
      {"type": "mcp_tool_result", "tool_use_id": "mcp_1", "is_error": false,
       "content": [{"type": "text", "text": "晴"}]},
      {"type": "text", "text": "北京晴"}
    ]},
    {"role": "user", "content": "谢谢"}
  ]
}"#;
    let (status, resp_body) = post_messages(
        &gw,
        body.as_bytes(),
        &[
            (
                "anthropic-beta",
                "mcp-client-2025-11-20, prompt-caching-2025-01-01",
            ),
            ("anthropic-beta", "mcp-client-2026-09-15"),
            ("x-client-custom", "keep-me-native"),
        ],
    )
    .await;
    assert_eq!(status, 200, "body={}", String::from_utf8_lossy(&resp_body));
    assert_eq!(
        resp_body,
        NATIVE_REPLY.as_bytes(),
        "原生路径客户端响应必须与上游响应逐字节一致"
    );

    let req = only_request(&up).await;
    assert_eq!(req.url.path(), "/v1/messages");
    assert_eq!(
        req.body,
        body.as_bytes(),
        "原生路径上游请求体必须与客户端发送字节逐字节一致（MCP 历史块、清单块与声明不得改写或丢弃）"
    );
    let beta = header_values(&req, "anthropic-beta");
    assert!(
        beta.contains(&"mcp-client-2025-11-20, prompt-caching-2025-01-01".to_string()),
        "原生路径必须原样保留 MCP 与非 MCP beta 标记: {beta:?}"
    );
    assert!(
        beta.contains(&"mcp-client-2026-09-15".to_string()),
        "原生路径必须原样保留多行 anthropic-beta: {beta:?}"
    );
    assert_eq!(
        header_values(&req, "x-client-custom"),
        vec!["keep-me-native"]
    );
    assert_eq!(
        header_values(&req, "x-api-key"),
        vec![gw.upstream_key.clone()]
    );
    assert!(
        !has_header(&req, "authorization"),
        "客户端 authorization 必须被剥离"
    );
}
