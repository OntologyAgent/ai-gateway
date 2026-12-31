//! OpenAI Chat 上游适配的黑盒用例：`openai_chat` 接入点接住 Anthropic Messages
//! 与 OpenAI Responses 两条转换入口（非流式 + 流式），并核对请求转换、响应形状、
//! 官方事件名、错误信封与用量。
mod common;

use common::{
    assert_openai_error, chat_client, mock_upstream, read_log, spawn_gateway, TestGateway,
};
use serde_json::{json, Value};
use wiremock::{
    matchers::{body_string_contains, method, path},
    Mock, MockServer, ResponseTemplate,
};

const MODEL: &str = "glm-4.7-flash";

const CHAT_JSON: &str = r#"{
  "id":"chatcmpl-1","model":"glm-4.7-flash",
  "choices":[{"index":0,"message":{"role":"assistant","content":"你好"},"finish_reason":"stop"}],
  "usage":{"prompt_tokens":10,"completion_tokens":4,"prompt_tokens_details":{"cached_tokens":3}}
}"#;

const CHAT_JSON_LENGTH: &str = r#"{
  "id":"chatcmpl-len","model":"glm-4.7-flash",
  "choices":[{"index":0,"message":{"role":"assistant","content":"截断"},"finish_reason":"length"}],
  "usage":{"prompt_tokens":5,"completion_tokens":9}
}"#;

const CHAT_SSE: &str = "data: {\"id\":\"chatcmpl-1\",\"model\":\"glm-4.7-flash\",\"choices\":[{\"delta\":{\"role\":\"assistant\",\"content\":\"你\"}}]}\n\n\
data: {\"id\":\"chatcmpl-1\",\"model\":\"glm-4.7-flash\",\"choices\":[{\"delta\":{\"content\":\"好\"},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":10,\"completion_tokens\":4,\"prompt_tokens_details\":{\"cached_tokens\":3}}}\n\n\
data: [DONE]\n\n";

const CHAT_SSE_LENGTH: &str = "data: {\"id\":\"chatcmpl-len\",\"model\":\"glm-4.7-flash\",\"choices\":[{\"delta\":{\"role\":\"assistant\",\"content\":\"截断\"}}]}\n\n\
data: {\"id\":\"chatcmpl-len\",\"model\":\"glm-4.7-flash\",\"choices\":[{\"delta\":{},\"finish_reason\":\"length\"}],\"usage\":{\"prompt_tokens\":5,\"completion_tokens\":9}}\n\n\
data: [DONE]\n\n";

/// 上游在 `finish_reason` / `[DONE]` 之前断流：只有一段文本增量。
const CHAT_SSE_TRUNCATED: &str =
    "data: {\"id\":\"chatcmpl-1\",\"model\":\"glm-4.7-flash\",\"choices\":[{\"delta\":{\"role\":\"assistant\",\"content\":\"半句\"}}]}\n\n";

/// 上游先发一段文本，再发 OpenAI Chat 流中错误对象。
const CHAT_SSE_ERROR: &str = "data: {\"id\":\"chatcmpl-1\",\"model\":\"glm-4.7-flash\",\"choices\":[{\"delta\":{\"role\":\"assistant\",\"content\":\"半句\"}}]}\n\n\
data: {\"error\":{\"type\":\"server_error\",\"message\":\"boom at https://upstream.internal/x\"}}\n\n";

/// 上游首帧就是流中错误对象。
const CHAT_SSE_ERROR_ONLY: &str =
    "data: {\"error\":{\"type\":\"server_error\",\"message\":\"boom\"}}\n\n";

const OPENAI_ERROR: &str =
    r#"{"error":{"message":"slow down","type":"rate_limit_error","param":null,"code":null}}"#;

async fn build_registry(db: &std::path::Path, upstream_base: &str) {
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
        if !stmt.is_empty() {
            sqlx::query(sqlx::AssertSqlSafe(stmt))
                .execute(&pool)
                .await
                .expect("建表语句");
        }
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
         VALUES ('e1', 'p', ?, 'openai_chat', ?, ?, 'chat', 10, 1)",
    )
    .bind(MODEL)
    .bind(MODEL)
    .bind(upstream_base)
    .execute(&pool)
    .await
    .expect("插入部署");
    pool.close().await;
}

async fn start(upstream_base: &str) -> TestGateway {
    let dir = std::env::temp_dir().join(format!(
        "ai-gateway-openai-chat-{}",
        uuid::Uuid::new_v4().simple()
    ));
    std::fs::create_dir_all(&dir).expect("建临时目录");
    let db = dir.join("registry.db");
    build_registry(&db, upstream_base).await;
    spawn_gateway(
        upstream_base,
        &[(
            "GATEWAY_REGISTRY_SQLITE_PATH",
            db.to_str().expect("临时路径是 UTF-8"),
        )],
    )
    .await
}

async fn mount_json(up: &MockServer) {
    mount_raw(up, 200, "application/json", CHAT_JSON).await;
}

async fn mount_sse(up: &MockServer) {
    mount_raw(up, 200, "text/event-stream", CHAT_SSE).await;
}

async fn mount_raw(up: &MockServer, status: u16, content_type: &str, body: &str) {
    Mock::given(method("POST"))
        .and(path("/chat/completions"))
        .respond_with(
            ResponseTemplate::new(status).set_body_raw(body.as_bytes().to_vec(), content_type),
        )
        .mount(up)
        .await;
}

async fn post(
    gw: &TestGateway,
    route: &str,
    body: Value,
) -> (u16, String, reqwest::header::HeaderMap) {
    let resp = chat_client()
        .post(format!("{}{route}", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("content-type", "application/json")
        .body(body.to_string())
        .send()
        .await
        .expect("发请求");
    let status = resp.status().as_u16();
    let headers = resp.headers().clone();
    let text = resp.text().await.unwrap_or_default();
    (status, text, headers)
}

async fn received_chat_request(up: &MockServer, gw: &TestGateway) -> Value {
    let received = up.received_requests().await.expect("取请求记录");
    assert_eq!(received.len(), 1, "上游应当恰好收到一次请求");
    let req = &received[0];
    assert_eq!(req.url.path(), "/chat/completions");
    let auth = req
        .headers
        .get("authorization")
        .expect("应有 Authorization");
    assert_eq!(
        auth.to_str().unwrap(),
        format!("Bearer {}", gw.upstream_key)
    );
    serde_json::from_slice(&req.body).expect("上游请求体是 JSON")
}

// ─── SSE 解析与事件名断言 ────────────────────────────────────────────────────

#[derive(Debug)]
struct SseFrame {
    event: Option<String>,
    data: String,
}

fn parse_frames(text: &str) -> Vec<SseFrame> {
    text.split("\n\n")
        .filter(|block| !block.trim().is_empty())
        .map(|block| {
            let mut event = None;
            let mut data = String::new();
            for line in block.lines() {
                if let Some(rest) = line.strip_prefix("event: ") {
                    event = Some(rest.to_string());
                } else if let Some(rest) = line.strip_prefix("data: ") {
                    data.push_str(rest);
                }
            }
            SseFrame { event, data }
        })
        .collect()
}

fn event_names(frames: &[SseFrame]) -> Vec<&str> {
    frames
        .iter()
        .filter_map(|frame| frame.event.as_deref())
        .collect()
}

fn payload_of(frames: &[SseFrame], event: &str) -> Value {
    let frame = frames
        .iter()
        .find(|frame| frame.event.as_deref() == Some(event))
        .unwrap_or_else(|| panic!("缺少事件 {event}: {frames:?}"));
    serde_json::from_str(&frame.data).expect("事件载荷是 JSON")
}

fn sequence_numbers(frames: &[SseFrame]) -> Vec<u64> {
    frames
        .iter()
        .filter(|frame| frame.event.is_some())
        .map(|frame| {
            let payload: Value = serde_json::from_str(&frame.data).expect("data 是 JSON");
            payload["sequence_number"]
                .as_u64()
                .expect("每个事件都带 sequence_number")
        })
        .collect()
}

/// Anthropic Messages 流：每帧必须带官方 `event:` 行且与 `data.type` 一致。
fn assert_anthropic_official_frames(frames: &[SseFrame]) {
    const OFFICIAL: [&str; 8] = [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
        "ping",
        "error",
    ];
    assert!(!frames.is_empty(), "至少应有一帧");
    for frame in frames {
        let Some(event) = frame.event.as_deref() else {
            panic!("Anthropic 流不应出现没有 event 行的帧：{frame:?}");
        };
        assert!(
            OFFICIAL.contains(&event),
            "非官方 Anthropic 事件名：{event}"
        );
        let payload: Value = serde_json::from_str(&frame.data).expect("data 是 JSON");
        assert_eq!(
            payload["type"],
            json!(event),
            "data.type 必须与 event: 行一致：{event}"
        );
    }
}

/// Responses 流：下游事件名必须全部是官方 `response.*` 前缀，且 `data.type` 一致，
/// 不得出现 #294 前的短名。
fn assert_official_response_frames(frames: &[SseFrame]) {
    const SHORT: [&str; 12] = [
        "output_item.added",
        "output_item.done",
        "content_part.added",
        "content_part.done",
        "output_text.delta",
        "output_text.done",
        "function_call_arguments.delta",
        "function_call_arguments.done",
        "reasoning_summary_part.added",
        "reasoning_summary_part.done",
        "reasoning_summary_text.delta",
        "reasoning_summary_text.done",
    ];
    let mut events = 0usize;
    for frame in frames {
        let Some(event) = frame.event.as_deref() else {
            continue;
        };
        events += 1;
        assert!(
            event.starts_with("response."),
            "事件名必须带官方 response. 前缀：{event}（frames={frames:?}）"
        );
        assert!(
            !SHORT.contains(&event),
            "不得输出短名事件：{event}（frames={frames:?}）"
        );
        let payload: Value = serde_json::from_str(&frame.data).expect("data 是 JSON");
        assert_eq!(
            payload["type"],
            json!(event),
            "data.type 必须与 event: 行一致：{event}"
        );
    }
    assert!(events > 0, "至少应有一帧 Responses 事件");
}

// ─── AC-1：Anthropic Messages 经 OpenAI Chat 上游 ────────────────────────────

#[tokio::test]
async fn messages_non_stream_converts_to_openai_chat_upstream() {
    let (up, base) = mock_upstream().await;
    let gw = start(&base).await;
    mount_json(&up).await;

    let (status, text, headers) = post(
        &gw,
        "/v1/messages",
        json!({
            "model": MODEL,
            "max_tokens": 16,
            "system": "你是助手",
            "messages": [{"role": "user", "content": "你好"}]
        }),
    )
    .await;
    assert_eq!(status, 200, "body={text}");
    assert!(headers.get("x-request-id").is_some());
    assert_eq!(
        headers.get("content-type").and_then(|v| v.to_str().ok()),
        Some("application/json")
    );

    let v: Value = serde_json::from_str(&text).expect("响应是 JSON");
    assert_eq!(v["id"], json!("chatcmpl-1"));
    assert_eq!(v["type"], json!("message"));
    assert_eq!(v["role"], json!("assistant"));
    assert_eq!(v["model"], json!(MODEL));
    assert_eq!(v["content"], json!([{"type": "text", "text": "你好"}]));
    assert_eq!(v["stop_reason"], json!("end_turn"));
    assert!(v["stop_sequence"].is_null());
    assert_eq!(
        v["usage"],
        json!({
            "input_tokens": 7,
            "output_tokens": 4,
            "cache_read_input_tokens": 3
        })
    );

    let sent = received_chat_request(&up, &gw).await;
    assert_eq!(sent["model"], json!(MODEL));
    assert_eq!(sent["max_tokens"], json!(16));
    assert_eq!(
        sent["messages"],
        json!([
            {"role": "system", "content": "你是助手"},
            {"role": "user", "content": "你好"}
        ])
    );
    assert!(
        sent.get("stream").is_none(),
        "非流式请求不应带 stream: {sent}"
    );
    assert!(
        sent.get("stream_options").is_none(),
        "非流式请求不应带 stream_options: {sent}"
    );
}

#[tokio::test]
async fn messages_stream_converts_to_anthropic_events() {
    let (up, base) = mock_upstream().await;
    let gw = start(&base).await;
    mount_sse(&up).await;

    let (status, text, headers) = post(
        &gw,
        "/v1/messages",
        json!({
            "model": MODEL,
            "max_tokens": 16,
            "stream": true,
            "messages": [{"role": "user", "content": "你好"}]
        }),
    )
    .await;
    assert_eq!(status, 200, "body={text}");
    assert!(headers.get("x-request-id").is_some());
    assert_eq!(
        headers.get("content-type").and_then(|v| v.to_str().ok()),
        Some("text/event-stream")
    );
    assert!(!text.contains("[DONE]"), "Anthropic 流不带 [DONE]: {text}");

    let frames = parse_frames(&text);
    assert_anthropic_official_frames(&frames);
    assert_eq!(
        event_names(&frames),
        vec![
            "message_start",
            "content_block_start",
            "content_block_delta",
            "content_block_delta",
            "content_block_stop",
            "message_delta",
            "message_stop"
        ]
    );

    let start = payload_of(&frames, "message_start");
    assert_eq!(start["message"]["id"], json!("chatcmpl-1"));
    assert_eq!(start["message"]["type"], json!("message"));
    assert_eq!(start["message"]["role"], json!("assistant"));
    assert_eq!(start["message"]["model"], json!(MODEL));

    let block_start = payload_of(&frames, "content_block_start");
    assert_eq!(block_start["index"], json!(0));
    assert_eq!(
        block_start["content_block"],
        json!({"type": "text", "text": ""})
    );

    let streamed_text: String = frames
        .iter()
        .filter(|frame| frame.event.as_deref() == Some("content_block_delta"))
        .map(|frame| {
            let payload: Value = serde_json::from_str(&frame.data).expect("data 是 JSON");
            payload["delta"]["text"]
                .as_str()
                .expect("文本增量是字符串")
                .to_string()
        })
        .collect();
    assert_eq!(streamed_text, "你好");

    let block_stop = payload_of(&frames, "content_block_stop");
    assert_eq!(block_stop["index"], json!(0));

    let delta = payload_of(&frames, "message_delta");
    assert_eq!(delta["delta"]["stop_reason"], json!("end_turn"));
    assert_eq!(
        delta["usage"],
        json!({
            "input_tokens": 7,
            "output_tokens": 4,
            "cache_read_input_tokens": 3
        })
    );
    assert_eq!(
        payload_of(&frames, "message_stop"),
        json!({"type": "message_stop"})
    );

    let sent = received_chat_request(&up, &gw).await;
    assert_eq!(sent["model"], json!(MODEL));
    assert_eq!(sent["max_tokens"], json!(16));
    assert_eq!(
        sent["messages"],
        json!([{"role": "user", "content": "你好"}])
    );
    assert_eq!(sent["stream"], json!(true));
    assert_eq!(sent["stream_options"], json!({"include_usage": true}));
}

#[tokio::test]
async fn ac1_messages_upstream_error_returns_anthropic_envelope_and_status() {
    let (up, base) = mock_upstream().await;
    let gw = start(&base).await;
    mount_raw(&up, 429, "application/json", OPENAI_ERROR).await;

    let (status, text, headers) = post(
        &gw,
        "/v1/messages",
        json!({
            "model": MODEL,
            "max_tokens": 16,
            "messages": [{"role": "user", "content": "hi"}]
        }),
    )
    .await;
    assert_eq!(status, 429, "上游状态码应保留：{text}");
    assert!(headers.get("x-request-id").is_some());
    assert_eq!(
        headers.get("content-type").and_then(|v| v.to_str().ok()),
        Some("application/json")
    );

    let v: Value = serde_json::from_str(&text).expect("错误体是 JSON");
    assert_eq!(v["type"], json!("error"));
    assert_eq!(v["error"]["type"], json!("rate_limit_error"));
    assert_eq!(v["error"]["message"], json!("slow down"));

    let sent = received_chat_request(&up, &gw).await;
    assert_eq!(sent["model"], json!(MODEL));
    assert_eq!(sent["max_tokens"], json!(16));
    assert_eq!(sent["messages"], json!([{"role": "user", "content": "hi"}]));
    assert!(sent.get("stream").is_none());
}

#[tokio::test]
async fn ac1_messages_stream_upstream_error_emits_error_event_without_message_stop() {
    let (up, base) = mock_upstream().await;
    let gw = start(&base).await;
    mount_raw(&up, 200, "text/event-stream", CHAT_SSE_ERROR).await;

    let (status, text, headers) = post(
        &gw,
        "/v1/messages",
        json!({
            "model": MODEL,
            "max_tokens": 16,
            "stream": true,
            "messages": [{"role": "user", "content": "你好"}]
        }),
    )
    .await;
    assert_eq!(status, 200, "响应头已发出，状态码仍是 200：{text}");
    assert_eq!(
        headers.get("content-type").and_then(|v| v.to_str().ok()),
        Some("text/event-stream")
    );
    assert!(!text.contains("[DONE]"), "Anthropic 流不带 [DONE]: {text}");

    let frames = parse_frames(&text);
    assert_anthropic_official_frames(&frames);
    assert_eq!(
        event_names(&frames),
        vec![
            "message_start",
            "content_block_start",
            "content_block_delta",
            "error"
        ],
        "上游 error 后只补一帧 error，不补 message_delta/message_stop: {frames:?}"
    );
    assert_eq!(
        event_names(&frames)
            .iter()
            .filter(|event| **event == "error")
            .count(),
        1,
        "失败帧只有一帧：{frames:?}"
    );

    let error = payload_of(&frames, "error");
    assert_eq!(error["type"], json!("error"));
    assert_eq!(error["error"]["type"], json!("api_error"));
    assert_eq!(error["error"]["message"], json!("boom at [redacted-url]"));

    let sent = received_chat_request(&up, &gw).await;
    assert_eq!(sent["stream"], json!(true));
    assert_eq!(sent["stream_options"], json!({"include_usage": true}));
}

// ─── AC-2：OpenAI Responses 经 OpenAI Chat 上游 ──────────────────────────────

#[tokio::test]
async fn responses_non_stream_converts_via_anthropic_axis() {
    let (up, base) = mock_upstream().await;
    let gw = start(&base).await;
    mount_json(&up).await;

    let (status, text, headers) = post(
        &gw,
        "/v1/responses",
        json!({
            "model": MODEL,
            "input": "你好",
            "max_output_tokens": 16
        }),
    )
    .await;
    assert_eq!(status, 200, "body={text}");
    assert!(headers.get("x-request-id").is_some());
    assert_eq!(
        headers.get("content-type").and_then(|v| v.to_str().ok()),
        Some("application/json")
    );

    let v: Value = serde_json::from_str(&text).expect("响应是 JSON");
    assert_eq!(v["object"], json!("response"));
    assert_eq!(v["id"], json!("chatcmpl-1"), "id 用上游 id 原样");
    assert_eq!(v["model"], json!(MODEL));
    assert_eq!(v["status"], json!("completed"));
    assert!(v["error"].is_null());
    assert_eq!(v["output"].as_array().expect("output 是数组").len(), 1);
    assert_eq!(v["output"][0]["type"], json!("message"));
    assert_eq!(v["output"][0]["role"], json!("assistant"));
    assert_eq!(v["output"][0]["status"], json!("completed"));
    assert_eq!(v["output"][0]["content"][0]["type"], json!("output_text"));
    assert_eq!(v["output"][0]["content"][0]["text"], json!("你好"));
    assert_eq!(v["usage"]["input_tokens"], json!(10));
    assert_eq!(v["usage"]["output_tokens"], json!(4));
    assert_eq!(v["usage"]["total_tokens"], json!(14));
    assert_eq!(
        v["usage"]["input_tokens_details"]["cached_tokens"],
        json!(3)
    );

    let sent = received_chat_request(&up, &gw).await;
    assert_eq!(sent["model"], json!(MODEL));
    assert_eq!(sent["max_tokens"], json!(16));
    assert_eq!(
        sent["messages"],
        json!([{"role": "user", "content": "你好"}])
    );
    assert!(
        sent.get("stream").is_none(),
        "非流式请求不应带 stream: {sent}"
    );
    assert!(
        sent.get("stream_options").is_none(),
        "非流式请求不应带 stream_options: {sent}"
    );
}

#[tokio::test]
async fn responses_stream_converts_via_anthropic_axis() {
    let (up, base) = mock_upstream().await;
    let gw = start(&base).await;
    mount_sse(&up).await;

    let (status, text, headers) = post(
        &gw,
        "/v1/responses",
        json!({
            "model": MODEL,
            "input": "你好",
            "stream": true,
            "max_output_tokens": 16
        }),
    )
    .await;
    assert_eq!(status, 200, "body={text}");
    assert!(headers.get("x-request-id").is_some());
    assert_eq!(
        headers.get("content-type").and_then(|v| v.to_str().ok()),
        Some("text/event-stream")
    );

    let frames = parse_frames(&text);
    assert_official_response_frames(&frames);
    assert_eq!(
        event_names(&frames),
        vec![
            "response.created",
            "response.in_progress",
            "response.output_item.added",
            "response.content_part.added",
            "response.output_text.delta",
            "response.output_text.delta",
            "response.output_text.done",
            "response.content_part.done",
            "response.output_item.done",
            "response.completed"
        ]
    );
    let numbers = sequence_numbers(&frames);
    assert_eq!(
        numbers,
        (1..=numbers.len() as u64).collect::<Vec<_>>(),
        "sequence_number 必须从 1 起连续"
    );
    let last = frames.last().expect("有帧");
    assert!(last.event.is_none(), "结束标记不带 event 行");
    assert_eq!(last.data, "[DONE]");

    let streamed_text: String = frames
        .iter()
        .filter(|frame| frame.event.as_deref() == Some("response.output_text.delta"))
        .map(|frame| {
            let payload: Value = serde_json::from_str(&frame.data).expect("data 是 JSON");
            payload["delta"]
                .as_str()
                .expect("文本增量是字符串")
                .to_string()
        })
        .collect();
    assert_eq!(streamed_text, "你好");

    let completed = payload_of(&frames, "response.completed");
    assert_eq!(completed["response"]["id"], json!("chatcmpl-1"));
    assert_eq!(completed["response"]["object"], json!("response"));
    assert_eq!(completed["response"]["status"], json!("completed"));
    assert_eq!(
        completed["response"]["output"][0]["content"][0]["text"],
        json!("你好")
    );
    assert_eq!(completed["response"]["usage"]["input_tokens"], json!(10));
    assert_eq!(completed["response"]["usage"]["output_tokens"], json!(4));
    assert_eq!(completed["response"]["usage"]["total_tokens"], json!(14));
    assert_eq!(
        completed["response"]["usage"]["input_tokens_details"]["cached_tokens"],
        json!(3)
    );
    // #294 覆盖意图：所有事件名带 response. 前缀，且不出现短名或失败事件。
    let event_lines: Vec<&str> = text
        .lines()
        .filter_map(|line| line.strip_prefix("event: "))
        .collect();
    assert!(
        !event_lines.is_empty()
            && event_lines
                .iter()
                .all(|event| event.starts_with("response.")),
        "Responses 经 Chat 上游流事件名必须带 response. 前缀：{event_lines:?}"
    );
    assert!(
        !text.contains("event: output_text.delta")
            && !text.contains("\"type\":\"output_text.delta\""),
        "不得出现短名事件：body={text}"
    );
    assert!(!text.contains("response.failed"), "body={text}");

    let sent = received_chat_request(&up, &gw).await;
    assert_eq!(sent["model"], json!(MODEL));
    assert_eq!(sent["max_tokens"], json!(16));
    assert_eq!(
        sent["messages"],
        json!([{"role": "user", "content": "你好"}])
    );
    assert_eq!(sent["stream"], json!(true));
    assert_eq!(sent["stream_options"], json!({"include_usage": true}));
}

#[tokio::test]
async fn ac2_responses_upstream_error_returns_openai_envelope_and_status() {
    let (up, base) = mock_upstream().await;
    let gw = start(&base).await;
    mount_raw(&up, 429, "application/json", OPENAI_ERROR).await;

    let (status, text, headers) = post(
        &gw,
        "/v1/responses",
        json!({
            "model": MODEL,
            "input": "hi",
            "max_output_tokens": 16
        }),
    )
    .await;
    assert_eq!(status, 429, "上游状态码应保留：{text}");
    assert!(headers.get("x-request-id").is_some());
    assert_eq!(
        headers.get("content-type").and_then(|v| v.to_str().ok()),
        Some("application/json")
    );

    let v = assert_openai_error(&text);
    assert_eq!(v["error"]["type"], json!("rate_limit_error"));
    assert_eq!(v["error"]["message"], json!("slow down"));

    let sent = received_chat_request(&up, &gw).await;
    assert_eq!(sent["model"], json!(MODEL));
    assert_eq!(sent["max_tokens"], json!(16));
    assert_eq!(sent["messages"], json!([{"role": "user", "content": "hi"}]));
    assert!(sent.get("stream").is_none());
}

#[tokio::test]
async fn ac2_responses_non_stream_max_tokens_maps_to_incomplete() {
    let (up, base) = mock_upstream().await;
    let gw = start(&base).await;
    mount_raw(&up, 200, "application/json", CHAT_JSON_LENGTH).await;

    let (status, text, _) = post(
        &gw,
        "/v1/responses",
        json!({
            "model": MODEL,
            "input": "你好",
            "max_output_tokens": 5
        }),
    )
    .await;
    assert_eq!(status, 200, "body={text}");

    let v: Value = serde_json::from_str(&text).expect("响应是 JSON");
    assert_eq!(v["object"], json!("response"));
    assert_eq!(v["status"], json!("incomplete"));
    assert_eq!(
        v["incomplete_details"]["reason"],
        json!("max_output_tokens")
    );
    assert_eq!(v["output"][0]["content"][0]["text"], json!("截断"));
    assert_eq!(v["usage"]["input_tokens"], json!(5));
    assert_eq!(v["usage"]["output_tokens"], json!(9));
    assert_eq!(v["usage"]["total_tokens"], json!(14));

    let sent = received_chat_request(&up, &gw).await;
    assert_eq!(sent["max_tokens"], json!(5));
    assert_eq!(sent["messages"][0]["content"], json!("你好"));
    assert!(sent.get("stream").is_none());
}

#[tokio::test]
async fn ac2_responses_stream_upstream_error_emits_official_failed_without_done() {
    let (up, base) = mock_upstream().await;
    let gw = start(&base).await;
    mount_raw(&up, 200, "text/event-stream", CHAT_SSE_ERROR_ONLY).await;

    let (status, text, headers) = post(
        &gw,
        "/v1/responses",
        json!({
            "model": MODEL,
            "input": "你好",
            "stream": true,
            "max_output_tokens": 16
        }),
    )
    .await;
    assert_eq!(status, 200, "响应头已发出，状态码仍是 200：{text}");
    assert_eq!(
        headers.get("content-type").and_then(|v| v.to_str().ok()),
        Some("text/event-stream")
    );

    let frames = parse_frames(&text);
    assert_official_response_frames(&frames);
    assert_eq!(event_names(&frames), vec!["response.failed"]);
    assert!(!text.contains("[DONE]"), "失败路径不补 [DONE]: {text}");
    assert!(
        !event_names(&frames).contains(&"response.completed"),
        "失败路径不补成功事件：{text}"
    );

    let failed = payload_of(&frames, "response.failed");
    assert_eq!(failed["response"]["status"], json!("failed"));
    assert_eq!(failed["response"]["error"]["code"], json!("api_error"));
    assert_eq!(failed["response"]["error"]["message"], json!("boom"));

    let sent = received_chat_request(&up, &gw).await;
    assert_eq!(sent["model"], json!(MODEL));
    assert_eq!(sent["max_tokens"], json!(16));
    assert_eq!(
        sent["messages"],
        json!([{"role": "user", "content": "你好"}])
    );
    assert_eq!(sent["stream"], json!(true));
    assert_eq!(sent["stream_options"], json!({"include_usage": true}));
}

#[tokio::test]
async fn ac2_responses_stream_early_eof_emits_official_failed_without_done() {
    let (up, base) = mock_upstream().await;
    let gw = start(&base).await;
    mount_raw(&up, 200, "text/event-stream", CHAT_SSE_TRUNCATED).await;

    let (status, text, _) = post(
        &gw,
        "/v1/responses",
        json!({
            "model": MODEL,
            "input": "你好",
            "stream": true,
            "max_output_tokens": 16
        }),
    )
    .await;
    assert_eq!(status, 200, "响应头已发出，状态码仍是 200：{text}");

    let frames = parse_frames(&text);
    assert_official_response_frames(&frames);
    let names = event_names(&frames);
    assert_eq!(
        names.last().copied(),
        Some("response.failed"),
        "截断必须以 response.failed 收尾：{names:?}"
    );
    assert_eq!(
        names
            .iter()
            .filter(|name| **name == "response.failed")
            .count(),
        1,
        "失败帧只有一帧：{names:?}"
    );
    assert!(
        !names.contains(&"response.completed") && !names.contains(&"response.incomplete"),
        "失败路径不补造终止事件：{names:?}"
    );
    assert!(!text.contains("[DONE]"), "失败路径不补 [DONE]: {text}");

    let failed = payload_of(&frames, "response.failed");
    assert_eq!(failed["response"]["status"], json!("failed"));
    assert_eq!(failed["response"]["error"]["code"], json!("api_error"));
    assert_eq!(
        failed["response"]["error"]["message"],
        json!("upstream stream ended before completion")
    );
}

#[tokio::test]
async fn ac2_responses_stream_max_tokens_emits_official_incomplete_with_done() {
    let (up, base) = mock_upstream().await;
    let gw = start(&base).await;
    mount_raw(&up, 200, "text/event-stream", CHAT_SSE_LENGTH).await;

    let (status, text, _) = post(
        &gw,
        "/v1/responses",
        json!({
            "model": MODEL,
            "input": "你好",
            "stream": true,
            "max_output_tokens": 5
        }),
    )
    .await;
    assert_eq!(status, 200, "body={text}");

    let frames = parse_frames(&text);
    assert_official_response_frames(&frames);
    let names = event_names(&frames);
    assert_eq!(
        names.last().copied(),
        Some("response.incomplete"),
        "撞输出上限必须以 response.incomplete 收尾：{names:?}"
    );
    assert!(
        !names.contains(&"response.completed") && !names.contains(&"response.failed"),
        "不完整终止只发 response.incomplete：{names:?}"
    );
    let numbers = sequence_numbers(&frames);
    assert_eq!(
        numbers,
        (1..=numbers.len() as u64).collect::<Vec<_>>(),
        "sequence_number 必须从 1 起连续"
    );
    let last = frames.last().expect("有帧");
    assert!(last.event.is_none(), "结束标记不带 event 行");
    assert_eq!(last.data, "[DONE]");

    let incomplete = payload_of(&frames, "response.incomplete");
    assert_eq!(incomplete["response"]["status"], json!("incomplete"));
    assert_eq!(
        incomplete["response"]["incomplete_details"]["reason"],
        json!("max_output_tokens")
    );
    assert_eq!(
        incomplete["response"]["output"][0]["content"][0]["text"],
        json!("截断")
    );
    assert_eq!(incomplete["response"]["usage"]["input_tokens"], json!(5));
    assert_eq!(incomplete["response"]["usage"]["output_tokens"], json!(9));
    assert_eq!(incomplete["response"]["usage"]["total_tokens"], json!(14));

    let sent = received_chat_request(&up, &gw).await;
    assert_eq!(sent["max_tokens"], json!(5));
    assert_eq!(sent["messages"][0]["content"], json!("你好"));
    assert_eq!(sent["stream"], json!(true));
    assert_eq!(sent["stream_options"], json!({"include_usage": true}));
}

// ─── 上游错误：转换分支遮蔽 URL 且不泄露密钥 ─────────────────────────────────

/// AC-1 / 查看点 2：`/v1/messages` 经 OpenAI Chat 格式上游的转换分支，上游错误含 URL 与密钥哨兵。
/// 状态码保留、转换为 Anthropic 错误信封（type 走映射）、message 原文保留且 URL 替换为
/// `[redacted-url]`；响应与网关日志无上游 URL、密钥哨兵或上游密钥泄露。
#[tokio::test]
async fn messages_non_stream_openai_chat_upstream_error_masks_url_and_secret() {
    let (up, base) = mock_upstream().await;
    let gw = start(&base).await;
    let cases = [
        (
            "case-ns-400",
            400u16,
            "invalid_request_error",
            "invalid_request_error",
            "bad request at",
        ),
        (
            "case-ns-401",
            401,
            "authentication_error",
            "authentication_error",
            "invalid key at",
        ),
        (
            "case-ns-429",
            429,
            "rate_limit_error",
            "rate_limit_error",
            "slow down at",
        ),
        ("case-ns-500", 500, "server_error", "api_error", "boom at"),
    ];
    let mut sentinels = Vec::new();
    for (marker, status, upstream_type, _expected_type, prefix) in cases {
        let sentinel = format!("SENTINEL-OPENAI-CHAT-{}", uuid::Uuid::new_v4().simple());
        sentinels.push(sentinel.clone());
        let message =
            format!("{prefix} https://upstream.internal/v1/chat/completions?key={sentinel}");
        let body = format!(
            r#"{{"error":{{"type":"{upstream_type}","message":"{message}","code":"upstream_code"}}}}"#
        );
        Mock::given(method("POST"))
            .and(path("/chat/completions"))
            .and(body_string_contains(marker))
            .respond_with(
                ResponseTemplate::new(status).set_body_raw(body.into_bytes(), "application/json"),
            )
            .mount(&up)
            .await;
    }

    for (marker, status, _upstream_type, expected_type, prefix) in cases {
        let (got_status, text, headers) = post(
            &gw,
            "/v1/messages",
            json!({
                "model": MODEL,
                "max_tokens": 16,
                "messages": [{"role": "user", "content": marker}]
            }),
        )
        .await;
        assert_eq!(got_status, status, "上游状态码必须保留: case={marker}");
        assert_eq!(
            headers.get("content-type").and_then(|v| v.to_str().ok()),
            Some("application/json"),
            "转换分支错误响应是 Anthropic JSON 信封: case={marker}"
        );
        let request_id = headers
            .get("x-request-id")
            .expect("错误响应必须带 x-request-id")
            .to_str()
            .unwrap();
        assert!(!request_id.is_empty(), "x-request-id 不得为空");
        let v: Value = serde_json::from_str(&text).expect("Anthropic 错误信封是 JSON");
        assert_eq!(v["type"], "error", "case={marker}");
        assert_eq!(
            v["error"]["type"], expected_type,
            "错误类型走映射表: case={marker}"
        );
        let expected_message = format!("{prefix} [redacted-url]");
        assert_eq!(
            v["error"]["message"], expected_message,
            "message 原文保留且 URL 被替换为 [redacted-url]: case={marker}"
        );
        assert!(
            !text.contains("upstream.internal"),
            "响应不得泄露上游 URL: {text}"
        );
        assert!(
            !text.contains("SENTINEL-OPENAI-CHAT-"),
            "响应不得泄露密钥哨兵: {text}"
        );
        assert!(!text.contains(&gw.upstream_key), "响应不得泄露上游密钥");
    }

    tokio::time::sleep(std::time::Duration::from_millis(300)).await;
    let log = read_log(&gw).await;
    assert!(log.contains("\"message\":\"request\""), "缺少请求观测日志");
    for sentinel in &sentinels {
        assert!(!log.contains(sentinel), "网关日志泄露哨兵: {sentinel}");
    }
    assert!(!log.contains("upstream.internal"), "网关日志泄露上游 URL");
    assert!(!log.contains(&gw.upstream_key), "网关日志泄露上游密钥");
    assert!(!log.contains(&gw.gateway_token), "网关日志泄露网关令牌");
    assert!(!log.contains("authorization"), "日志不得记录敏感头");
    assert!(!log.contains("x-api-key"), "日志不得记录敏感头");
}

/// AC-1 / 查看点 2：`/v1/messages` 经 OpenAI Chat 格式上游，流中 error chunk 含 URL 与密钥哨兵。
/// 只产出恰好一帧 Anthropic `event: error`（type 映射、message 保留且 URL 遮蔽），
/// 不补 message_stop；响应带 x-request-id，响应与网关日志无泄露。
#[tokio::test]
async fn messages_stream_openai_chat_upstream_error_masks_url_and_secret() {
    let (up, base) = mock_upstream().await;
    let gw = start(&base).await;
    let sentinel = format!(
        "SENTINEL-OPENAI-CHAT-STREAM-{}",
        uuid::Uuid::new_v4().simple()
    );
    let stream = format!(
        "data: {{\"id\":\"chatcmpl-1\",\"model\":\"{MODEL}\",\"choices\":[{{\"delta\":{{\"role\":\"assistant\",\"content\":\"partial\"}}}}]}}\n\n\
data: {{\"error\":{{\"type\":\"overloaded_error\",\"message\":\"boom at https://upstream.internal/v1/chat/completions?key={sentinel}\"}}}}\n\n"
    );
    Mock::given(method("POST"))
        .and(path("/chat/completions"))
        .respond_with(
            ResponseTemplate::new(200).set_body_raw(stream.into_bytes(), "text/event-stream"),
        )
        .mount(&up)
        .await;

    let (status, text, headers) = post(
        &gw,
        "/v1/messages",
        json!({
            "model": MODEL,
            "max_tokens": 16,
            "stream": true,
            "messages": [{"role": "user", "content": "你好"}]
        }),
    )
    .await;
    assert_eq!(status, 200, "响应头已发出，流错误仍以 200 SSE 呈现: {text}");
    assert_eq!(
        headers.get("content-type").and_then(|v| v.to_str().ok()),
        Some("text/event-stream")
    );
    assert!(
        headers
            .get("x-request-id")
            .and_then(|v| v.to_str().ok())
            .is_some_and(|v| !v.is_empty()),
        "SSE 响应必须带 x-request-id"
    );
    assert_eq!(
        text.matches("event: error\n").count(),
        1,
        "流中错误必须恰好一帧 Anthropic error 事件: {text}"
    );
    assert!(
        !text.contains("event: message_stop"),
        "失败流不得补 message_stop: {text}"
    );
    assert!(
        text.contains("event: message_start"),
        "失败前已产出的帧应照常到达: {text}"
    );
    let data = text
        .lines()
        .skip_while(|line| *line != "event: error")
        .nth(1)
        .and_then(|line| line.strip_prefix("data: "))
        .expect("error 事件应有 data 行");
    let envelope: Value = serde_json::from_str(data).expect("错误事件是 JSON");
    assert_eq!(envelope["type"], "error");
    assert_eq!(envelope["error"]["type"], "overloaded_error");
    assert_eq!(envelope["error"]["message"], "boom at [redacted-url]");
    assert!(
        !text.contains("upstream.internal"),
        "响应泄露上游 URL: {text}"
    );
    assert!(!text.contains(&sentinel), "响应泄露哨兵: {text}");
    assert!(!text.contains(&gw.upstream_key), "响应泄露上游密钥");

    tokio::time::sleep(std::time::Duration::from_millis(300)).await;
    let log = read_log(&gw).await;
    assert!(!log.contains(&sentinel), "网关日志泄露哨兵");
    assert!(!log.contains("upstream.internal"), "网关日志泄露上游 URL");
    assert!(!log.contains(&gw.upstream_key), "网关日志泄露上游密钥");
    assert!(!log.contains(&gw.gateway_token), "网关日志泄露网关令牌");
}
