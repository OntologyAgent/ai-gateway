//! 原生接入点的整条链路透传：入口协议与接入点一致时，请求与响应都原样转发。
mod common;

use common::{chat_client, mock_upstream, read_log, spawn_chat_gateway, spawn_gateway, CHAT_KEY};
use serde_json::{json, Value};
use wiremock::{matchers::method, Mock, ResponseTemplate};

const CHAT_REPLY: &str = r#"{"id":"chatcmpl-1","object":"chat.completion","created":1,"model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"原生 chat 回复"},"finish_reason":"stop"}],"usage":{"prompt_tokens":3,"completion_tokens":4,"total_tokens":7}}"#;
const RESP_REPLY: &str = r#"{"id":"resp_1","object":"response","created_at":1,"status":"completed","model":"m","output":[],"usage":{"input_tokens":3,"output_tokens":4,"total_tokens":7}}"#;

/// 造一个只含一条接入点的登记库。
async fn build_registry(db: &std::path::Path, base: &str, format: &str) {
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
    sqlx::query("INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('p', 'P', 'DEEPSEEK_API_KEY', 1)")
        .execute(&pool)
        .await
        .expect("插入接入方");
    sqlx::query(
        "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) \
         VALUES ('e1', 'p', 'native-test', ?, 'm', ?, 'chat', 0, 1)",
    )
    .bind(format)
    .bind(base)
    .execute(&pool)
    .await
    .expect("插入接入点");
    pool.close().await;
}

/// 起一个配了该登记库的网关。兜底上游故意指向不可用地址：走不到登记就必然失败。
async fn spawn_with_registry(format: &str, base: &str) -> common::TestGateway {
    let dir = std::env::temp_dir().join(format!(
        "ai-gateway-native-{}",
        uuid::Uuid::new_v4().simple()
    ));
    std::fs::create_dir_all(&dir).expect("建临时目录");
    let db = dir.join("registry.db");
    build_registry(&db, base, format).await;
    spawn_gateway(
        "http://127.0.0.1:1",
        &[("GATEWAY_REGISTRY_SQLITE_PATH", db.to_str().expect("路径"))],
    )
    .await
}

#[tokio::test]
async fn native_chat_passes_request_and_response_through() {
    let (upstream, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_raw(CHAT_REPLY, "application/json"))
        .mount(&upstream)
        .await;
    let gw = spawn_with_registry("openai_chat", &base).await;

    let body =
        r#"{"model":"native-test","messages":[{"role":"user","content":"hi"}],"temperature":0.25}"#;
    let response = chat_client()
        .post(format!("{}/v1/chat/completions", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("content-type", "application/json")
        .body(body)
        .send()
        .await
        .expect("发请求");
    assert_eq!(response.status(), 200);
    let got: Value = response.json().await.expect("响应是 JSON");
    assert_eq!(
        got["choices"][0]["message"]["content"],
        json!("原生 chat 回复"),
        "原生面响应应原样透传: {got}"
    );

    let received = upstream.received_requests().await.expect("取请求记录");
    assert_eq!(received.len(), 1);
    assert_eq!(received[0].url.path(), "/chat/completions", "应打原生路径");
    let sent: Value = serde_json::from_slice(&received[0].body).expect("上游请求是 JSON");
    assert_eq!(
        sent["temperature"],
        json!(0.25),
        "客户端原始 body 应原样发出: {sent}"
    );
}

#[tokio::test]
async fn native_responses_passes_request_and_response_through() {
    let (upstream, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_raw(RESP_REPLY, "application/json"))
        .mount(&upstream)
        .await;
    let gw = spawn_with_registry("openai_responses", &base).await;

    let body = r#"{"model":"native-test","input":"hi","temperature":0.5}"#;
    let response = chat_client()
        .post(format!("{}/v1/responses", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("content-type", "application/json")
        .body(body)
        .send()
        .await
        .expect("发请求");
    assert_eq!(response.status(), 200);
    let got: Value = response.json().await.expect("响应是 JSON");
    assert_eq!(got["id"], json!("resp_1"), "原生面响应应原样透传: {got}");

    let received = upstream.received_requests().await.expect("取请求记录");
    assert_eq!(received.len(), 1);
    assert_eq!(received[0].url.path(), "/responses", "应打原生路径");
    let sent: Value = serde_json::from_slice(&received[0].body).expect("上游请求是 JSON");
    assert_eq!(
        sent["temperature"],
        json!(0.5),
        "客户端原始 body 应原样发出: {sent}"
    );
}

/// 造一个只含一条接入点的登记库，返回库路径。
async fn db_for(format: &str, base: &str) -> std::path::PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "ai-gateway-native-usage-{}",
        uuid::Uuid::new_v4().simple()
    ));
    std::fs::create_dir_all(&dir).expect("建临时目录");
    let db = dir.join("registry.db");
    build_registry(&db, base, format).await;
    db
}

/// 从日志里取出最后一条 UsageFact（内层字段是转义过的 JSON 字符串）。
fn last_fact(log: &str) -> Value {
    let outer = log
        .lines()
        .filter_map(|line| serde_json::from_str::<Value>(line).ok())
        .find_map(|v| v.get("fields").and_then(|f| f.get("usage_fact")).cloned())
        .expect("应有 usage_fact");
    serde_json::from_str(outer.as_str().expect("usage_fact 是字符串")).expect("内层是 JSON")
}

/// 等旁路队列落盘后取日志。
async fn log_after_flush(gw: &common::TestGateway) -> String {
    tokio::time::sleep(std::time::Duration::from_millis(300)).await;
    read_log(gw).await
}

/// 原生 chat 非流式：UsageFact 里的 token 应来自 OpenAI 的 prompt/completion_tokens。
#[tokio::test]
async fn native_chat_usage_is_recorded_in_fact() {
    let (upstream, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_raw(CHAT_REPLY, "application/json"))
        .mount(&upstream)
        .await;
    let db = db_for("openai_chat", &base).await;
    let (_tmp, gw) = spawn_chat_gateway(
        "http://127.0.0.1:1",
        &[(
            "GATEWAY_REGISTRY_SQLITE_PATH",
            db.to_str().expect("临时路径是 UTF-8"),
        )],
    )
    .await;

    let body = r#"{"model":"native-test","messages":[{"role":"user","content":"hi"}]}"#;
    let (status, resp_body, _) = common::post_chat(&gw, CHAT_KEY, body).await;
    assert_eq!(status, 200, "body={resp_body}");

    let log = log_after_flush(&gw).await;
    let fact = last_fact(&log);
    assert_eq!(
        fact["tokens_in"],
        json!(3),
        "输入 token 应取自 prompt_tokens: {fact}"
    );
    assert_eq!(
        fact["tokens_out"],
        json!(4),
        "输出 token 应取自 completion_tokens: {fact}"
    );
}

/// 原生 responses 非流式：UsageFact 里的 token 应来自 input/output_tokens。
#[tokio::test]
async fn native_responses_usage_is_recorded_in_fact() {
    let (upstream, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_raw(RESP_REPLY, "application/json"))
        .mount(&upstream)
        .await;
    let db = db_for("openai_responses", &base).await;
    let (_tmp, gw) = spawn_chat_gateway(
        "http://127.0.0.1:1",
        &[(
            "GATEWAY_REGISTRY_SQLITE_PATH",
            db.to_str().expect("临时路径是 UTF-8"),
        )],
    )
    .await;

    let body = r#"{"model":"native-test","input":"hi"}"#;
    let response = chat_client()
        .post(format!("{}/v1/responses", gw.base))
        .header("authorization", format!("Bearer {CHAT_KEY}"))
        .header("content-type", "application/json")
        .body(body)
        .send()
        .await
        .expect("发请求");
    assert_eq!(response.status(), 200);

    let log = log_after_flush(&gw).await;
    let fact = last_fact(&log);
    assert_eq!(
        fact["tokens_in"],
        json!(3),
        "输入 token 应取自 input_tokens: {fact}"
    );
    assert_eq!(
        fact["tokens_out"],
        json!(4),
        "输出 token 应取自 output_tokens: {fact}"
    );
}

/// chat 流式：末 chunk 带 usage，应进 UsageFact。
const CHAT_SSE: &str = "data: {\"choices\":[{\"delta\":{\"content\":\"hi\"}}]}\n\ndata: {\"choices\":[],\"usage\":{\"prompt_tokens\":3,\"completion_tokens\":4}}\n\ndata: [DONE]\n\n";

/// responses 流式：用量在 response.completed 里。
const RESP_SSE: &str = "event: response.created\ndata: {\"type\":\"response.created\"}\n\nevent: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"usage\":{\"input_tokens\":3,\"output_tokens\":4}}}\n\n";

/// 原生 chat 流式：末 chunk 的 usage 应被滚动汇总器读到。
#[tokio::test]
async fn native_chat_stream_usage_is_recorded_in_fact() {
    let (upstream, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_raw(CHAT_SSE, "text/event-stream"))
        .mount(&upstream)
        .await;
    let db = db_for("openai_chat", &base).await;
    let (_tmp, gw) = spawn_chat_gateway(
        "http://127.0.0.1:1",
        &[(
            "GATEWAY_REGISTRY_SQLITE_PATH",
            db.to_str().expect("临时路径是 UTF-8"),
        )],
    )
    .await;

    let body =
        r#"{"model":"native-test","stream":true,"messages":[{"role":"user","content":"hi"}]}"#;
    let response = chat_client()
        .post(format!("{}/v1/chat/completions", gw.base))
        .header("authorization", format!("Bearer {CHAT_KEY}"))
        .header("content-type", "application/json")
        .body(body)
        .send()
        .await
        .expect("发请求");
    assert_eq!(response.status(), 200);
    let sse = response.text().await.expect("读完整个流");
    assert!(sse.contains("prompt_tokens"), "客户端应收到原始 SSE: {sse}");

    let log = log_after_flush(&gw).await;
    let fact = last_fact(&log);
    assert_eq!(
        fact["tokens_in"],
        json!(3),
        "输入 token 应取自末 chunk: {fact}"
    );
    assert_eq!(
        fact["tokens_out"],
        json!(4),
        "输出 token 应取自末 chunk: {fact}"
    );
}

/// 原生 responses 流式：response.completed 里的用量应被读到。
#[tokio::test]
async fn native_responses_stream_usage_is_recorded_in_fact() {
    let (upstream, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_raw(RESP_SSE, "text/event-stream"))
        .mount(&upstream)
        .await;
    let db = db_for("openai_responses", &base).await;
    let (_tmp, gw) = spawn_chat_gateway(
        "http://127.0.0.1:1",
        &[(
            "GATEWAY_REGISTRY_SQLITE_PATH",
            db.to_str().expect("临时路径是 UTF-8"),
        )],
    )
    .await;

    let body = r#"{"model":"native-test","stream":true,"input":"hi"}"#;
    let response = chat_client()
        .post(format!("{}/v1/responses", gw.base))
        .header("authorization", format!("Bearer {CHAT_KEY}"))
        .header("content-type", "application/json")
        .body(body)
        .send()
        .await
        .expect("发请求");
    assert_eq!(response.status(), 200);
    let sse = response.text().await.expect("读完整个流");
    assert!(
        sse.contains("response.completed"),
        "客户端应收到原始 SSE: {sse}"
    );

    let log = log_after_flush(&gw).await;
    let fact = last_fact(&log);
    assert_eq!(
        fact["tokens_in"],
        json!(3),
        "输入 token 应取自 completed: {fact}"
    );
    assert_eq!(
        fact["tokens_out"],
        json!(4),
        "输出 token 应取自 completed: {fact}"
    );
}
