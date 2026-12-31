//! #296 OpenAI Responses 入口：既有两条链路零回归基线。
//!
//! 在新增 Responses 入口后固定 Anthropic Messages 直通与 OpenAI Chat 两个既有入口的
//! 代表性强基线：非流式文本、流式文本、工具调用往返、上游错误、网关拒绝与用量事件，
//! 以及 `/v1/messages` 非流式 `tool_use`/`tool_result` 整包字节对照。
mod common;

use std::time::Duration;

use common::{
    chat_client, mock_upstream, observations, post_chat, read_log, spawn_chat_gateway, usage_facts,
    TestGateway,
};
use serde_json::{json, Value};
use wiremock::{
    matchers::{body_string_contains, method},
    Mock, MockServer, ResponseTemplate,
};

/// 虚拟 key 库里的明文 key（只进请求头，不进日志）。
const KEY: &str = common::CHAT_KEY;

/// 上游原生 Anthropic 文本响应。
const ANTHROPIC_TEXT: &str = r#"{"id":"msg_base","type":"message","role":"assistant","model":"claude-x","content":[{"type":"text","text":"你好"}],"stop_reason":"end_turn","usage":{"input_tokens":10,"output_tokens":7}}"#;
/// 上游原生 Anthropic 工具调用响应（非流式）。
const ANTHROPIC_TOOL: &str = r#"{"id":"msg_tool","type":"message","role":"assistant","model":"claude-x","content":[{"type":"tool_use","id":"toolu_1","name":"get_weather","input":{"city":"北京"}}],"stop_reason":"tool_use","usage":{"input_tokens":5,"output_tokens":3}}"#;
/// 上游原生 Anthropic 工具结果往返后的最终文本。
const ANTHROPIC_FINAL: &str = r#"{"id":"msg_final","type":"message","role":"assistant","model":"claude-x","content":[{"type":"text","text":"北京晴 25 度"}],"stop_reason":"end_turn","usage":{"input_tokens":12,"output_tokens":6}}"#;

// ─── 助手 ────────────────────────────────────────────────────────────────────

/// 以 Anthropic 客户端方式（`x-api-key` + `anthropic-version`）POST `/v1/messages`。
async fn post_messages(
    gw: &TestGateway,
    key: &str,
    body: &[u8],
) -> (u16, reqwest::header::HeaderMap, Vec<u8>) {
    let resp = chat_client()
        .post(format!("{}/v1/messages", gw.base))
        .header("x-api-key", key)
        .header("anthropic-version", "2023-06-01")
        .header("content-type", "application/json")
        .body(body.to_vec())
        .send()
        .await
        .expect("send messages request");
    let status = resp.status().as_u16();
    let headers = resp.headers().clone();
    let bytes = resp.bytes().await.expect("read response body").to_vec();
    (status, headers, bytes)
}

/// 等待旁路队列落盘后取 UsageFact。
async fn facts_of(gw: &TestGateway) -> Vec<Value> {
    tokio::time::sleep(Duration::from_millis(300)).await;
    usage_facts(&read_log(gw).await)
}

/// 挂一个固定 JSON 响应的假上游。
async fn mount_json(up: &MockServer, status: u16, body: &str) {
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(status)
                .set_body_raw(body.as_bytes().to_vec(), "application/json"),
        )
        .mount(up)
        .await;
}

/// 生成一条 Anthropic Messages SSE 事件。
fn sse(event: &str, data: &str) -> String {
    format!("event: {event}\ndata: {data}\n\n")
}

// ─── AC-1 Anthropic Messages 直通基线 ────────────────────────────────────────

/// 非流式文本：线上请求/响应逐字节透传、字段完整、用量事件与观测行口径不变。
#[tokio::test]
async fn anthropic_messages_non_stream_text_baseline_is_byte_identical_and_records_usage() {
    let (up, base) = mock_upstream().await;
    mount_json(&up, 200, ANTHROPIC_TEXT).await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    // 非紧凑格式：任何重新序列化都会破坏逐字节对照。
    let body = r#"{
  "model": "deepseek-flash",
  "max_tokens": 256,
  "system": "你是助手",
  "messages": [{"role": "user", "content": "你好"}]
}"#
    .as_bytes();
    let (status, headers, bytes) = post_messages(&gw, KEY, body).await;
    assert_eq!(
        status,
        200,
        "本机响应体: {}",
        String::from_utf8_lossy(&bytes)
    );
    assert_eq!(bytes, ANTHROPIC_TEXT.as_bytes(), "原生响应字节必须原样透传");
    assert_eq!(
        headers.get("content-type").and_then(|v| v.to_str().ok()),
        Some("application/json")
    );
    assert!(headers.get("x-request-id").is_some(), "响应带 x-request-id");

    // 客户端可直接读取的原生 Messages 形状。
    let v: Value = serde_json::from_slice(&bytes).expect("响应是 JSON");
    assert_eq!(v["id"], json!("msg_base"));
    assert_eq!(v["type"], json!("message"));
    assert_eq!(v["role"], json!("assistant"));
    assert_eq!(v["content"].as_array().expect("content 是数组").len(), 1);
    assert_eq!(v["content"][0]["type"], json!("text"));
    assert_eq!(v["content"][0]["text"], json!("你好"));
    assert_eq!(v["stop_reason"], json!("end_turn"));
    assert_eq!(v["usage"]["input_tokens"], json!(10));
    assert_eq!(v["usage"]["output_tokens"], json!(7));

    // 上游收到的请求字段与客户端发送一致，字节级不改写。
    let received = up.received_requests().await.unwrap();
    assert_eq!(received.len(), 1);
    assert_eq!(received[0].url.path(), "/v1/messages");
    assert_eq!(received[0].body, body.to_vec(), "请求体逐字节透传");
    let sent: Value = serde_json::from_slice(&received[0].body).expect("上游请求是 JSON");
    assert_eq!(sent["model"], json!("deepseek-flash"));
    assert_eq!(sent["max_tokens"], json!(256));
    assert_eq!(sent["system"], json!("你是助手"));
    assert_eq!(
        sent["messages"],
        json!([{"role": "user", "content": "你好"}])
    );
    assert_eq!(
        received[0]
            .headers
            .get("x-api-key")
            .and_then(|v| v.to_str().ok()),
        Some(gw.upstream_key.as_str()),
        "上游凭证替换为网关自己的 key"
    );
    assert!(
        received[0].headers.get("authorization").is_none(),
        "客户端凭据不得透传"
    );
    assert_eq!(
        received[0]
            .headers
            .get("anthropic-version")
            .and_then(|v| v.to_str().ok()),
        Some("2023-06-01"),
        "协议头原样保留"
    );

    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1, "一次请求一条 UsageFact");
    assert_eq!(facts[0]["status_code"], json!(200));
    assert_eq!(facts[0]["model"], json!("claude-x"));
    assert_eq!(facts[0]["provider"], json!("127.0.0.1"));
    assert_eq!(facts[0]["tokens_in"], json!(10));
    assert_eq!(facts[0]["tokens_out"], json!(7));
    assert_eq!(facts[0]["usage_state"], json!("captured"));
    let log = read_log(&gw).await;
    let obs = observations(&log);
    assert_eq!(obs.len(), 1);
    assert_eq!(obs[0]["fields"]["path"], json!("/v1/messages"));
    assert_eq!(obs[0]["fields"]["stream"], json!(false));
    assert_eq!(obs[0]["fields"]["status"], json!(200));
    assert!(!log.contains(KEY), "虚拟 key 不得进日志");
    assert!(!log.contains(&gw.upstream_key), "上游密钥不得进日志");
    assert!(!log.contains("你好"), "请求正文不得进日志");
}

/// 非流式工具调用往返：`tools` 定义、上游 `tool_use` 响应、回传的 `tool_use`/`tool_result`
/// 块整包字节对照，调用编号、参数、结果内容与错误标记均不被改写。
#[tokio::test]
async fn anthropic_messages_non_stream_tool_use_and_tool_result_round_trip_is_byte_identical() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .and(body_string_contains("round-two-marker"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(ANTHROPIC_FINAL.as_bytes().to_vec(), "application/json"),
        )
        .mount(&up)
        .await;
    Mock::given(method("POST"))
        .and(body_string_contains("round-one-marker"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(ANTHROPIC_TOOL.as_bytes().to_vec(), "application/json"),
        )
        .mount(&up)
        .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    // 第一轮：客户端定义工具并提问，上游返回 tool_use 块。
    let tools = json!([{
        "name": "get_weather",
        "description": "查天气",
        "input_schema": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"]
        }
    }]);
    let round_one = serde_json::to_vec(&json!({
        "model": "deepseek-flash",
        "max_tokens": 256,
        "client_marker": "round-one-marker",
        "tools": tools,
        "messages": [{"role": "user", "content": "北京天气"}]
    }))
    .unwrap();
    let (status, _, bytes) = post_messages(&gw, KEY, &round_one).await;
    assert_eq!(status, 200, "body={}", String::from_utf8_lossy(&bytes));
    assert_eq!(bytes, ANTHROPIC_TOOL.as_bytes(), "工具调用响应字节原样透传");
    let tool_response: Value = serde_json::from_slice(&bytes).expect("响应是 JSON");
    assert_eq!(tool_response["id"], json!("msg_tool"));
    assert_eq!(tool_response["type"], json!("message"));
    assert_eq!(tool_response["role"], json!("assistant"));
    let block = &tool_response["content"][0];
    assert_eq!(block["type"], json!("tool_use"));
    assert_eq!(block["id"], json!("toolu_1"));
    assert_eq!(block["name"], json!("get_weather"));
    assert_eq!(block["input"], json!({"city": "北京"}));
    assert_eq!(tool_response["stop_reason"], json!("tool_use"));
    assert_eq!(tool_response["usage"]["input_tokens"], json!(5));
    assert_eq!(tool_response["usage"]["output_tokens"], json!(3));

    // 第二轮：回传 assistant tool_use 块与 user tool_result 块，继续对话。
    let round_two = serde_json::to_vec(&json!({
        "model": "deepseek-flash",
        "max_tokens": 256,
        "client_marker": "round-two-marker",
        "tools": tools,
        "messages": [
            {"role": "user", "content": "北京天气"},
            {"role": "assistant", "content": [block]},
            {"role": "user", "content": [{
                "type": "tool_result",
                "tool_use_id": "toolu_1",
                "content": [{"type": "text", "text": "晴 25 度"}],
                "is_error": false
            }]}
        ]
    }))
    .unwrap();
    let (status, _, bytes) = post_messages(&gw, KEY, &round_two).await;
    assert_eq!(status, 200, "body={}", String::from_utf8_lossy(&bytes));
    assert_eq!(bytes, ANTHROPIC_FINAL.as_bytes(), "最终回答字节原样透传");
    let final_response: Value = serde_json::from_slice(&bytes).expect("响应是 JSON");
    assert_eq!(final_response["id"], json!("msg_final"));
    assert_eq!(final_response["content"][0]["type"], json!("text"));
    assert_eq!(final_response["content"][0]["text"], json!("北京晴 25 度"));
    assert_eq!(final_response["stop_reason"], json!("end_turn"));
    assert_eq!(final_response["usage"]["input_tokens"], json!(12));
    assert_eq!(final_response["usage"]["output_tokens"], json!(6));

    // 上游两次收到的请求体都与客户端发送逐字节一致（含 tools 与工具块）。
    let received = up.received_requests().await.unwrap();
    assert_eq!(received.len(), 2);
    assert_eq!(received[0].body, round_one, "第一轮请求体逐字节一致");
    assert_eq!(received[1].body, round_two, "第二轮请求体逐字节一致");
    let forwarded: Value = serde_json::from_slice(&received[1].body).expect("上游请求是 JSON");
    assert_eq!(forwarded["tools"], tools, "工具定义原样透传");
    assert_eq!(
        forwarded["messages"][1]["content"][0],
        json!({
            "type": "tool_use",
            "id": "toolu_1",
            "name": "get_weather",
            "input": {"city": "北京"}
        }),
        "回传的 tool_use 块字段不被改写"
    );
    assert_eq!(
        forwarded["messages"][2]["content"][0],
        json!({
            "type": "tool_result",
            "tool_use_id": "toolu_1",
            "content": [{"type": "text", "text": "晴 25 度"}],
            "is_error": false
        }),
        "回传的 tool_result 块字段不被改写"
    );

    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 2, "两轮各一条用量事件");
    assert_eq!(facts[0]["tokens_in"], json!(5));
    assert_eq!(facts[0]["tokens_out"], json!(3));
    assert_eq!(facts[1]["tokens_in"], json!(12));
    assert_eq!(facts[1]["tokens_out"], json!(6));
    assert_eq!(facts[1]["status_code"], json!(200));
}

/// 流式文本：客户端收到的完整 SSE 原文与上游逐字节一致，事件顺序与结束原因不变，
/// 用量事件按末帧 token 记录。
#[tokio::test]
async fn anthropic_messages_stream_text_baseline_is_byte_identical_and_records_usage() {
    let (up, base) = mock_upstream().await;
    let upstream_sse = [
        sse(
            "message_start",
            r#"{"type":"message_start","message":{"id":"msg_s","type":"message","role":"assistant","model":"claude-x","usage":{"input_tokens":10,"output_tokens":1}}}"#,
        ),
        sse(
            "content_block_start",
            r#"{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}"#,
        ),
        sse(
            "content_block_delta",
            r#"{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"你"}}"#,
        ),
        sse("ping", r#"{"type":"ping"}"#),
        sse(
            "content_block_delta",
            r#"{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"好"}}"#,
        ),
        sse(
            "content_block_stop",
            r#"{"type":"content_block_stop","index":0}"#,
        ),
        sse(
            "message_delta",
            r#"{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":7}}"#,
        ),
        sse("message_stop", r#"{"type":"message_stop"}"#),
    ]
    .concat();
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(upstream_sse.clone().into_bytes(), "text/event-stream"),
        )
        .mount(&up)
        .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let body = br#"{"model":"deepseek-flash","max_tokens":64,"stream":true,"messages":[{"role":"user","content":"hi"}]}"#;
    let (status, headers, bytes) = post_messages(&gw, KEY, body).await;
    assert_eq!(status, 200, "body={}", String::from_utf8_lossy(&bytes));
    assert_eq!(
        headers.get("content-type").and_then(|v| v.to_str().ok()),
        Some("text/event-stream")
    );
    assert!(headers.get("x-request-id").is_some());
    assert_eq!(
        bytes,
        upstream_sse.as_bytes(),
        "流式响应字节必须与上游完全一致"
    );

    let text = String::from_utf8(bytes).expect("SSE 是 UTF-8");
    let mut events = Vec::new();
    let mut text_delta = String::new();
    let mut stop_reason = None;
    for frame in text.split("\n\n").filter(|f| !f.trim().is_empty()) {
        let event = frame
            .lines()
            .find_map(|line| line.strip_prefix("event: "))
            .expect("每帧有 event 行");
        let data: Value = frame
            .lines()
            .find_map(|line| line.strip_prefix("data: "))
            .map(|data| serde_json::from_str(data).expect("data 是 JSON"))
            .expect("每帧有 data 行");
        assert_eq!(data["type"], event, "事件名与 data.type 一致");
        events.push(event.to_string());
        if event == "content_block_delta" {
            text_delta.push_str(data["delta"]["text"].as_str().unwrap_or(""));
        }
        if event == "message_delta" {
            stop_reason = data["delta"]["stop_reason"].as_str().map(str::to_string);
        }
    }
    assert_eq!(
        events,
        vec![
            "message_start",
            "content_block_start",
            "content_block_delta",
            "ping",
            "content_block_delta",
            "content_block_stop",
            "message_delta",
            "message_stop",
        ],
        "事件类型与顺序保持不变"
    );
    assert_eq!(text_delta, "你好");
    assert_eq!(stop_reason.as_deref(), Some("end_turn"));
    assert_eq!(up.received_requests().await.unwrap()[0].body, body.to_vec());

    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1);
    assert_eq!(facts[0]["status_code"], json!(200));
    assert_eq!(facts[0]["model"], json!("claude-x"));
    assert_eq!(facts[0]["tokens_in"], json!(10));
    assert_eq!(facts[0]["tokens_out"], json!(7));
    assert_eq!(facts[0]["usage_state"], json!("captured"));
    let log = read_log(&gw).await;
    let obs = observations(&log);
    assert_eq!(obs.len(), 1);
    assert_eq!(obs[0]["fields"]["path"], json!("/v1/messages"));
    assert_eq!(obs[0]["fields"]["stream"], json!(true));
    assert_eq!(obs[0]["fields"]["status"], json!(200));
}

/// 上游错误原样透传（状态、重试头、错误体），401 保持 Anthropic 信封且不碰上游。
#[tokio::test]
async fn anthropic_messages_error_and_auth_baseline_preserve_native_shape() {
    let (up, base) = mock_upstream().await;
    let error_body =
        r#"{"type":"error","error":{"type":"rate_limit_error","message":"slow down"}}"#;
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(429)
                .insert_header("retry-after", "30")
                .insert_header("x-should-retry", "true")
                .set_body_raw(error_body.as_bytes().to_vec(), "application/json"),
        )
        .mount(&up)
        .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let body = br#"{"model":"deepseek-flash","max_tokens":64,"messages":[{"role":"user","content":"hi"}]}"#;
    let (status, headers, bytes) = post_messages(&gw, KEY, body).await;
    assert_eq!(status, 429, "保留上游状态码");
    assert_eq!(bytes, error_body.as_bytes(), "上游错误体字节原样透传");
    assert_eq!(
        headers.get("retry-after").and_then(|v| v.to_str().ok()),
        Some("30")
    );
    assert_eq!(
        headers.get("x-should-retry").and_then(|v| v.to_str().ok()),
        Some("true")
    );
    assert!(headers.get("x-request-id").is_some());
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1);
    assert_eq!(facts[0]["status_code"], json!(429));
    assert_eq!(facts[0]["provider"], json!("127.0.0.1"));
    assert_eq!(facts[0]["usage_state"], json!("not_captured"));
    assert_eq!(facts[0]["tokens_in"], Value::Null);

    // 未授权：Anthropic 错误信封、x-request-id、不接触上游、不增加用量事件。
    let (status, headers, bytes) = post_messages(&gw, "wrong-token", body).await;
    assert_eq!(status, 401);
    assert!(headers.get("x-request-id").is_some());
    let unauthorized: Value = serde_json::from_slice(&bytes).expect("401 是 JSON");
    assert_eq!(unauthorized["type"], json!("error"));
    assert_eq!(unauthorized["error"]["type"], json!("authentication_error"));
    assert_eq!(
        unauthorized["error"]["message"],
        json!("invalid gateway token")
    );
    assert!(!String::from_utf8_lossy(&bytes).contains("wrong-token"));
    assert_eq!(
        up.received_requests().await.unwrap().len(),
        1,
        "401 不得接触上游"
    );
    assert_eq!(facts_of(&gw).await.len(), 1, "401 不增加用量事件");
}

// ─── AC-2 OpenAI Chat 入口基线 ───────────────────────────────────────────────

/// 非流式文本：`chat.completion` 形状、字段映射与用量事件不变。
#[tokio::test]
async fn openai_chat_non_stream_text_baseline_matches_contract() {
    let (up, base) = mock_upstream().await;
    mount_json(&up, 200, ANTHROPIC_TEXT).await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let body = r#"{"model":"deepseek-flash","max_tokens":128,"messages":[{"role":"system","content":"你是助手"},{"role":"user","content":"你好"}]}"#;
    let (status, resp_body, request_id) = post_chat(&gw, KEY, body).await;
    assert_eq!(status, 200, "body={resp_body}");
    assert!(request_id.is_some(), "响应带 x-request-id");
    let v: Value = serde_json::from_str(&resp_body).expect("响应是 JSON");
    assert_eq!(v["id"], json!("msg_base"));
    assert_eq!(v["object"], json!("chat.completion"));
    assert!(v["created"].as_u64().expect("created 是整数") > 1_700_000_000);
    assert_eq!(v["model"], json!("claude-x"));
    let choices = v["choices"].as_array().expect("choices 是数组");
    assert_eq!(choices.len(), 1);
    assert_eq!(choices[0]["index"], json!(0));
    assert_eq!(choices[0]["message"]["role"], json!("assistant"));
    assert_eq!(choices[0]["message"]["content"], json!("你好"));
    assert_eq!(choices[0]["finish_reason"], json!("stop"));
    assert!(choices[0]["message"].get("tool_calls").is_none());
    assert_eq!(v["usage"]["prompt_tokens"], json!(10));
    assert_eq!(v["usage"]["completion_tokens"], json!(7));
    assert_eq!(v["usage"]["total_tokens"], json!(17));

    let received = up.received_requests().await.unwrap();
    assert_eq!(received.len(), 1);
    let sent: Value = serde_json::from_slice(&received[0].body).expect("上游请求是 JSON");
    assert_eq!(received[0].url.path(), "/v1/messages");
    assert_eq!(sent["model"], json!("deepseek-flash"));
    assert_eq!(sent["max_tokens"], json!(128));
    assert_eq!(sent["system"], json!("你是助手"));
    assert_eq!(
        sent["messages"],
        json!([{"role": "user", "content": [{"type": "text", "text": "你好"}]}])
    );

    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1);
    assert_eq!(facts[0]["status_code"], json!(200));
    assert_eq!(facts[0]["model"], json!("claude-x"));
    assert_eq!(facts[0]["provider"], json!("127.0.0.1"));
    assert_eq!(facts[0]["tokens_in"], json!(10));
    assert_eq!(facts[0]["tokens_out"], json!(7));
    assert_eq!(facts[0]["usage_state"], json!("captured"));
    let log = read_log(&gw).await;
    let obs = observations(&log);
    assert_eq!(obs.len(), 1);
    assert_eq!(obs[0]["fields"]["path"], json!("/v1/chat/completions"));
    assert_eq!(obs[0]["fields"]["stream"], json!(false));
    assert_eq!(obs[0]["fields"]["status"], json!(200));
}

/// 流式文本：增量 chunk 顺序、终止 chunk、`[DONE]` 与用量事件不变。
#[tokio::test]
async fn openai_chat_stream_text_baseline_matches_contract() {
    let (up, base) = mock_upstream().await;
    let upstream_sse = [
        sse(
            "message_start",
            r#"{"type":"message_start","message":{"id":"msg_c","type":"message","role":"assistant","model":"claude-x","usage":{"input_tokens":10,"output_tokens":1}}}"#,
        ),
        sse(
            "content_block_start",
            r#"{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}"#,
        ),
        sse(
            "content_block_delta",
            r#"{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"你"}}"#,
        ),
        sse(
            "content_block_delta",
            r#"{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"好"}}"#,
        ),
        sse(
            "content_block_stop",
            r#"{"type":"content_block_stop","index":0}"#,
        ),
        sse(
            "message_delta",
            r#"{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":7}}"#,
        ),
        sse("message_stop", r#"{"type":"message_stop"}"#),
    ]
    .concat();
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(200).set_body_raw(upstream_sse.into_bytes(), "text/event-stream"),
        )
        .mount(&up)
        .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let body =
        r#"{"model":"deepseek-flash","stream":true,"messages":[{"role":"user","content":"hi"}]}"#;
    let (status, resp_body, request_id) = post_chat(&gw, KEY, body).await;
    assert_eq!(status, 200, "body={resp_body}");
    assert!(request_id.is_some());
    let frames: Vec<&str> = resp_body
        .split("\n\n")
        .map(str::trim)
        .filter(|f| !f.is_empty())
        .collect();
    assert_eq!(
        frames.last().copied(),
        Some("data: [DONE]"),
        "以 [DONE] 收尾"
    );
    let mut text = String::new();
    let mut finish_reason = None;
    let mut roles = Vec::new();
    for frame in &frames {
        let Some(data) = frame.strip_prefix("data: ") else {
            continue;
        };
        if data == "[DONE]" {
            continue;
        }
        let chunk: Value = serde_json::from_str(data).expect("chunk 是 JSON");
        assert_eq!(chunk["object"], json!("chat.completion.chunk"));
        assert_eq!(chunk["model"], json!("claude-x"));
        if let Some(role) = chunk["choices"][0]["delta"]["role"].as_str() {
            roles.push(role.to_string());
        }
        if let Some(content) = chunk["choices"][0]["delta"]["content"].as_str() {
            text.push_str(content);
        }
        if let Some(reason) = chunk["choices"][0]["finish_reason"].as_str() {
            finish_reason = Some(reason.to_string());
        }
    }
    assert_eq!(roles, vec!["assistant".to_string()]);
    assert_eq!(text, "你好");
    assert_eq!(finish_reason.as_deref(), Some("stop"));

    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1);
    assert_eq!(facts[0]["status_code"], json!(200));
    assert_eq!(facts[0]["model"], json!("claude-x"));
    assert_eq!(facts[0]["tokens_in"], json!(10));
    assert_eq!(facts[0]["tokens_out"], json!(7));
    assert_eq!(facts[0]["usage_state"], json!("captured"));
    let log = read_log(&gw).await;
    let obs = observations(&log);
    assert_eq!(obs.len(), 1);
    assert_eq!(obs[0]["fields"]["path"], json!("/v1/chat/completions"));
    assert_eq!(obs[0]["fields"]["stream"], json!(true));
    assert_eq!(obs[0]["fields"]["status"], json!(200));
}

/// 非流式工具调用往返：`tools` → 上游 `input_schema`；上游 `tool_use` → `tool_calls`；
/// 客户端回传 `role:"tool"` → 上游 `tool_result`，最终文本回答不变。
#[tokio::test]
async fn openai_chat_tool_call_round_trip_baseline_converts_both_directions() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .and(body_string_contains("tool_result"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(ANTHROPIC_FINAL.as_bytes().to_vec(), "application/json"),
        )
        .mount(&up)
        .await;
    Mock::given(method("POST"))
        .and(body_string_contains("input_schema"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(ANTHROPIC_TOOL.as_bytes().to_vec(), "application/json"),
        )
        .mount(&up)
        .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let with_tools = r#"{"model":"deepseek-flash","messages":[{"role":"user","content":"北京天气"}],"tools":[{"type":"function","function":{"name":"get_weather","description":"查天气","parameters":{"type":"object","properties":{"city":{"type":"string"}}}}}]}"#;
    let (status, resp_body, _) = post_chat(&gw, KEY, with_tools).await;
    assert_eq!(status, 200, "body={resp_body}");
    let v: Value = serde_json::from_str(&resp_body).expect("响应是 JSON");
    assert_eq!(v["choices"][0]["finish_reason"], json!("tool_calls"));
    let call = &v["choices"][0]["message"]["tool_calls"][0];
    assert_eq!(call["id"], json!("toolu_1"));
    assert_eq!(call["type"], json!("function"));
    assert_eq!(call["function"]["name"], json!("get_weather"));
    assert_eq!(call["function"]["arguments"], json!("{\"city\":\"北京\"}"));
    assert_eq!(v["usage"]["prompt_tokens"], json!(5));
    assert_eq!(v["usage"]["completion_tokens"], json!(3));

    let received = up.received_requests().await.unwrap();
    let sent: Value = serde_json::from_slice(&received[0].body).expect("上游请求是 JSON");
    assert_eq!(sent["tools"][0]["name"], json!("get_weather"));
    assert_eq!(sent["tools"][0]["input_schema"]["type"], json!("object"));
    assert_eq!(
        sent["tools"][0]["input_schema"]["properties"]["city"]["type"],
        json!("string")
    );

    let with_result = r#"{"model":"deepseek-flash","messages":[{"role":"user","content":"北京天气"},{"role":"assistant","content":null,"tool_calls":[{"id":"toolu_1","type":"function","function":{"name":"get_weather","arguments":"{\"city\":\"北京\"}"}}]},{"role":"tool","tool_call_id":"toolu_1","content":"晴 25 度"}]}"#;
    let (status, resp_body, _) = post_chat(&gw, KEY, with_result).await;
    assert_eq!(status, 200, "body={resp_body}");
    let v: Value = serde_json::from_str(&resp_body).expect("响应是 JSON");
    assert_eq!(v["choices"][0]["message"]["role"], json!("assistant"));
    assert_eq!(v["choices"][0]["message"]["content"], json!("北京晴 25 度"));
    assert_eq!(v["choices"][0]["finish_reason"], json!("stop"));
    assert_eq!(v["usage"]["prompt_tokens"], json!(12));
    assert_eq!(v["usage"]["completion_tokens"], json!(6));

    let received = up.received_requests().await.unwrap();
    assert_eq!(received.len(), 2);
    let sent: Value = serde_json::from_slice(&received[1].body).expect("上游请求是 JSON");
    let messages = sent["messages"].as_array().expect("messages 是数组");
    assert_eq!(messages.len(), 3);
    assert_eq!(messages[1]["content"][0]["type"], json!("tool_use"));
    assert_eq!(messages[1]["content"][0]["id"], json!("toolu_1"));
    assert_eq!(messages[1]["content"][0]["name"], json!("get_weather"));
    assert_eq!(messages[1]["content"][0]["input"], json!({"city": "北京"}));
    assert_eq!(messages[2]["role"], json!("user"));
    assert_eq!(messages[2]["content"][0]["type"], json!("tool_result"));
    assert_eq!(messages[2]["content"][0]["tool_use_id"], json!("toolu_1"));
    assert_eq!(messages[2]["content"][0]["content"], json!("晴 25 度"));
}

/// 上游错误与网关拒绝基线：OpenAI 错误信封、URL 遮蔽、401 不碰上游与零泄露。
#[tokio::test]
async fn openai_chat_error_and_gateway_rejection_baseline_match_contract() {
    let (up, base) = mock_upstream().await;
    let error_body = json!({
        "type": "error",
        "error": {
            "type": "rate_limit_error",
            "message": "slow down at https://upstream.internal/v1/messages"
        }
    })
    .to_string();
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(429).set_body_raw(error_body.into_bytes(), "application/json"),
        )
        .mount(&up)
        .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    let (status, body, request_id) = post_chat(
        &gw,
        KEY,
        r#"{"model":"deepseek-flash","messages":[{"role":"user","content":"hi"}]}"#,
    )
    .await;
    assert_eq!(status, 429, "保留上游状态码；body={body}");
    assert!(request_id.is_some());
    common::assert_openai_error(&body);
    let v: Value = serde_json::from_str(&body).expect("错误体是 JSON");
    assert_eq!(v["error"]["type"], json!("rate_limit_error"));
    assert_eq!(v["error"]["param"], Value::Null);
    assert_eq!(v["error"]["code"], Value::Null);
    let message = v["error"]["message"].as_str().expect("message 是字符串");
    assert!(message.contains("slow down at"), "{message}");
    assert!(
        !message.contains("upstream.internal"),
        "URL 必须遮蔽: {message}"
    );
    assert!(!body.contains("upstream.internal"));

    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1);
    assert_eq!(facts[0]["status_code"], json!(429));
    assert_eq!(facts[0]["provider"], json!("127.0.0.1"));
    assert_eq!(facts[0]["usage_state"], json!("not_captured"));

    // 网关 401：OpenAI 信封、不接触上游、不增加用量事件。
    let (status, body, request_id) = post_chat(
        &gw,
        "wrong-token",
        r#"{"model":"deepseek-flash","messages":[{"role":"user","content":"hi"}]}"#,
    )
    .await;
    assert_eq!(status, 401);
    assert!(request_id.is_some());
    let v = common::assert_openai_error(&body);
    assert_eq!(v["error"]["type"], json!("authentication_error"));
    assert_eq!(v["error"]["message"], json!("invalid gateway token"));
    assert_eq!(up.received_requests().await.unwrap().len(), 1);

    // 网关 400：非法 JSON 在入口拒绝，不接触上游，param 为 null。
    let (status, body, _) = post_chat(&gw, KEY, "not json at all").await;
    assert_eq!(status, 400);
    let v = common::assert_openai_error(&body);
    assert_eq!(v["error"]["type"], json!("invalid_request_error"));
    assert_eq!(v["error"]["param"], Value::Null);
    assert_eq!(up.received_requests().await.unwrap().len(), 1);
    assert_eq!(facts_of(&gw).await.len(), 1, "401 / 400 不增加用量事件");

    let log = read_log(&gw).await;
    assert!(!log.contains(KEY), "虚拟 key 不得进日志");
    assert!(!log.contains(&gw.upstream_key), "上游密钥不得进日志");
    assert!(!log.contains("upstream.internal"), "上游地址不得进日志");
}
