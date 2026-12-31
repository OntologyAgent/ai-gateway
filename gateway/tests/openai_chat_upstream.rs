//! OpenAI Chat 上游适配的黑盒用例：`openai_chat` 接入点接住 Anthropic Messages
//! 与 OpenAI Responses 两条转换入口（非流式 + 流式）。
mod common;

use common::{chat_client, mock_upstream, spawn_gateway, TestGateway};
use serde_json::{json, Value};
use wiremock::{
    matchers::{method, path},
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
