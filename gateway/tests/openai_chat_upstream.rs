//! OpenAI Chat 上游适配的黑盒用例：`openai_chat` 接入点接住 Anthropic Messages
//! 与 OpenAI Responses 两条转换入口（非流式 + 流式）。
mod common;

use common::{chat_client, mock_upstream, read_log, spawn_gateway, TestGateway};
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

const CHAT_SSE: &str = "data: {\"id\":\"chatcmpl-1\",\"model\":\"glm-4.7-flash\",\"choices\":[{\"delta\":{\"role\":\"assistant\",\"content\":\"你\"}}]}\n\n\
data: {\"id\":\"chatcmpl-1\",\"model\":\"glm-4.7-flash\",\"choices\":[{\"delta\":{\"content\":\"好\"},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":10,\"completion_tokens\":4,\"prompt_tokens_details\":{\"cached_tokens\":3}}}\n\n\
data: [DONE]\n\n";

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
    Mock::given(method("POST"))
        .and(path("/chat/completions"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(CHAT_JSON.as_bytes().to_vec(), "application/json"),
        )
        .mount(up)
        .await;
}

async fn mount_sse(up: &MockServer) {
    Mock::given(method("POST"))
        .and(path("/chat/completions"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(CHAT_SSE.as_bytes().to_vec(), "text/event-stream"),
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

    let v: Value = serde_json::from_str(&text).expect("响应是 JSON");
    assert_eq!(v["type"], "message");
    assert_eq!(v["content"][0]["text"], "你好");
    assert_eq!(v["stop_reason"], "end_turn");
    assert_eq!(v["usage"]["input_tokens"], 7);
    assert_eq!(v["usage"]["output_tokens"], 4);
    assert_eq!(v["usage"]["cache_read_input_tokens"], 3);

    let sent = received_chat_request(&up, &gw).await;
    assert_eq!(sent["model"], MODEL);
    assert_eq!(sent["max_tokens"], 16);
    assert_eq!(sent["messages"][0]["role"], "system");
    assert_eq!(sent["messages"][0]["content"], "你是助手");
    assert_eq!(sent["messages"][1]["role"], "user");
    assert_eq!(sent["messages"][1]["content"], "你好");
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
    assert_eq!(
        headers.get("content-type").and_then(|v| v.to_str().ok()),
        Some("text/event-stream")
    );
    assert!(text.contains("event: message_start"), "body={text}");
    assert!(text.contains("event: content_block_delta"), "body={text}");
    assert!(text.contains("\"text\":\"你\""), "body={text}");
    assert!(text.contains("\"text\":\"好\""), "body={text}");
    assert!(text.contains("event: message_delta"), "body={text}");
    assert!(text.contains("\"stop_reason\":\"end_turn\""), "body={text}");
    assert!(text.contains("event: message_stop"), "body={text}");

    let sent = received_chat_request(&up, &gw).await;
    assert_eq!(sent["stream"], true);
    assert_eq!(sent["stream_options"]["include_usage"], true);
}

#[tokio::test]
async fn responses_non_stream_converts_via_anthropic_axis() {
    let (up, base) = mock_upstream().await;
    let gw = start(&base).await;
    mount_json(&up).await;

    let (status, text, _) = post(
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

    let v: Value = serde_json::from_str(&text).expect("响应是 JSON");
    assert_eq!(v["object"], "response");
    assert_eq!(v["status"], "completed");
    assert_eq!(v["output"][0]["type"], "message");
    assert_eq!(v["output"][0]["content"][0]["text"], "你好");

    let sent = received_chat_request(&up, &gw).await;
    assert_eq!(sent["model"], MODEL);
    assert_eq!(sent["max_tokens"], 16);
    assert_eq!(sent["messages"][0]["role"], "user");
    assert_eq!(sent["messages"][0]["content"], "你好");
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
            "stream": true
        }),
    )
    .await;
    assert_eq!(status, 200, "body={text}");
    assert_eq!(
        headers.get("content-type").and_then(|v| v.to_str().ok()),
        Some("text/event-stream")
    );
    assert!(text.contains("event: response.created"), "body={text}");
    assert!(
        text.contains("event: response.output_text.delta"),
        "body={text}"
    );
    assert!(
        !text.contains("event: output_text.delta")
            && !text.contains("\"type\":\"output_text.delta\""),
        "不得出现短名事件：body={text}"
    );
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
    assert!(text.contains("\"delta\":\"你\""), "body={text}");
    assert!(text.contains("\"delta\":\"好\""), "body={text}");
    assert!(text.contains("event: response.completed"), "body={text}");
    assert!(text.contains("data: [DONE]"), "body={text}");
    assert!(!text.contains("response.failed"), "body={text}");

    let sent = received_chat_request(&up, &gw).await;
    assert_eq!(sent["stream"], true);
    assert_eq!(sent["stream_options"]["include_usage"], true);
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
