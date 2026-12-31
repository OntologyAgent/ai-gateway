//! #297 Anthropic Messages 直通：原生非流式文本调用与鉴权/非法请求语义。
//!
//! 全部经子进程网关 + 假上游；原生直通路径逐字节透传请求、响应与上游错误体，
//! 不做网关侧字段校验、不改写原生协议错误形状。
mod common;

use common::{
    mock_upstream, observations, read_log, spawn_chat_gateway, spawn_gateway, usage_facts,
    TestGateway,
};
use serde_json::{json, Value};
use wiremock::{
    matchers::{method, path},
    Mock, MockServer, ResponseTemplate,
};

/// 虚拟 key 库里的明文 key（只进请求头，不进日志）。
const KEY: &str = common::CHAT_KEY;
/// 上游原生 Messages 文本响应（完整形状）。
const ANTHROPIC_TEXT: &str = r#"{"id":"msg_native_1","type":"message","role":"assistant","model":"deepseek-chat","content":[{"type":"text","text":"你好，我是原生回答"}],"stop_reason":"end_turn","stop_sequence":null,"usage":{"input_tokens":18,"output_tokens":9}}"#;
/// 网关自身 401 的 Anthropic 错误信封（固定文案）。
const AUTH_ERROR_BODY: &str =
    r#"{"type":"error","error":{"type":"authentication_error","message":"invalid gateway token"}}"#;

// ─── 助手 ────────────────────────────────────────────────────────────────────

fn client() -> reqwest::Client {
    reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .expect("build client")
}

/// 以 Anthropic 客户端方式 POST `/v1/messages`；`token` 为空时不带鉴权头，
/// `header` 决定使用 `x-api-key` 或 `Authorization: Bearer`。
async fn post_messages_with(
    gw: &TestGateway,
    auth: Option<(&str, String)>,
    body: &[u8],
) -> (u16, reqwest::header::HeaderMap, Vec<u8>) {
    let mut req = client()
        .post(format!("{}/v1/messages", gw.base))
        .header("anthropic-version", "2023-06-01")
        .header("content-type", "application/json")
        .body(body.to_vec());
    if let Some((name, value)) = auth {
        req = req.header(name, value);
    }
    let resp = req.send().await.expect("send messages request");
    let status = resp.status().as_u16();
    let headers = resp.headers().clone();
    let bytes = resp.bytes().await.expect("read response body").to_vec();
    (status, headers, bytes)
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

async fn facts_of(gw: &TestGateway) -> Vec<Value> {
    tokio::time::sleep(std::time::Duration::from_millis(300)).await;
    usage_facts(&read_log(gw).await)
}

// ─── AC-1 原生非流式文本调用 ─────────────────────────────────────────────────

/// 原生非流式文本：响应保持完整 Messages 形状与上游字节，上游收到的请求字段与客户端发送一致。
#[tokio::test]
async fn native_non_stream_text_returns_full_native_response_and_forwards_request_unchanged() {
    let (up, base) = mock_upstream().await;
    mount_json(&up, 200, ANTHROPIC_TEXT).await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    // 现成客户端请求：模型、输出上限、系统提示与用户消息；非紧凑格式便于验证不改写。
    let body = r#"{
  "model": "deepseek-flash",
  "max_tokens": 512,
  "system": "你是助手",
  "messages": [{"role": "user", "content": "你好"}]
}"#
    .as_bytes();
    let (status, headers, bytes) =
        post_messages_with(&gw, Some(("x-api-key", KEY.into())), body).await;
    assert_eq!(status, 200, "body={}", String::from_utf8_lossy(&bytes));
    assert_eq!(
        headers.get("content-type").and_then(|v| v.to_str().ok()),
        Some("application/json")
    );
    assert!(headers.get("x-request-id").is_some(), "响应带 x-request-id");
    assert_eq!(
        bytes,
        ANTHROPIC_TEXT.as_bytes(),
        "响应必须与上游原生 Messages 响应逐字节一致"
    );

    // 客户端无需改动即可读取的原生 Messages 响应。
    let v: Value = serde_json::from_slice(&bytes).expect("响应是 JSON");
    assert_eq!(v["id"], json!("msg_native_1"), "消息编号原样");
    assert_eq!(v["type"], json!("message"));
    assert_eq!(v["role"], json!("assistant"));
    assert_eq!(v["model"], json!("deepseek-chat"));
    let content = v["content"].as_array().expect("content 是数组");
    assert_eq!(content.len(), 1);
    assert_eq!(content[0]["type"], json!("text"));
    assert_eq!(content[0]["text"], json!("你好，我是原生回答"));
    assert_eq!(v["stop_reason"], json!("end_turn"));
    assert_eq!(v["usage"]["input_tokens"], json!(18));
    assert_eq!(v["usage"]["output_tokens"], json!(9));

    // 上游收到的请求字段与客户端发送一致，不经过额外协议改写。
    let received = up.received_requests().await.unwrap();
    assert_eq!(received.len(), 1);
    assert_eq!(received[0].url.path(), "/v1/messages");
    assert_eq!(received[0].body, body.to_vec(), "请求体逐字节透传");
    let sent: Value = serde_json::from_slice(&received[0].body).expect("上游请求是 JSON");
    assert_eq!(sent["model"], json!("deepseek-flash"));
    assert_eq!(sent["max_tokens"], json!(512));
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
        "上游凭证为网关自己的 key"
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
        Some("2023-06-01")
    );

    // 用量事件按原生 Anthropic 用量字段记录（回归守护）。
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1);
    assert_eq!(facts[0]["status_code"], json!(200));
    assert_eq!(facts[0]["model"], json!("deepseek-chat"));
    assert_eq!(facts[0]["tokens_in"], json!(18));
    assert_eq!(facts[0]["tokens_out"], json!(9));
    assert_eq!(facts[0]["usage_state"], json!("captured"));
}

// ─── AC-2 鉴权与非法请求保持原生协议形状 ─────────────────────────────────────

/// 缺必填字段的非法请求原样转发给上游，上游 Anthropic 错误体与状态码原样透传，
/// 不要求网关改写原生上游错误体，也不泄露内部配置、凭证或请求哨兵。
#[tokio::test]
async fn native_missing_required_field_forwards_unchanged_and_passes_upstream_error_through() {
    let (up, base) = mock_upstream().await;
    let sentinel = format!("SENTINEL-297-{}", uuid::Uuid::new_v4().simple());
    let upstream_error = json!({
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "message": "messages: Field required"
        }
    })
    .to_string();
    Mock::given(method("POST"))
        .and(path("/v1/messages"))
        .respond_with(
            ResponseTemplate::new(400)
                .set_body_raw(upstream_error.clone().into_bytes(), "application/json"),
        )
        .mount(&up)
        .await;
    let (_db, gw) = spawn_chat_gateway(&base, &[]).await;

    // 缺少必填字段 messages（以及 max_tokens）：网关不做本地校验，原样转发。
    let body = json!({
        "model": "deepseek-flash",
        "client_sentinel": sentinel,
    })
    .to_string();
    let (status, headers, bytes) = post_messages_with(
        &gw,
        Some(("authorization", format!("Bearer {KEY}"))),
        body.as_bytes(),
    )
    .await;
    assert_eq!(status, 400, "body={}", String::from_utf8_lossy(&bytes));
    assert_eq!(
        headers.get("content-type").and_then(|v| v.to_str().ok()),
        Some("application/json")
    );
    assert!(headers.get("x-request-id").is_some());

    // 上游原生 Anthropic 错误体逐字节原样透传（不改写、不套 OpenAI 信封）。
    assert_eq!(
        bytes,
        upstream_error.as_bytes(),
        "原生上游错误体必须原样透传，不要求改写"
    );
    let v: Value = serde_json::from_slice(&bytes).expect("错误体是 JSON");
    assert_eq!(v["type"], json!("error"));
    assert_eq!(v["error"]["type"], json!("invalid_request_error"));
    assert_eq!(v["error"]["message"], json!("messages: Field required"));
    assert!(
        v["error"].get("param").is_none(),
        "不得追加原生错误体之外的字段: {v}"
    );
    let body_text = String::from_utf8_lossy(&bytes);
    assert!(!body_text.contains(KEY), "响应不得回显访问令牌");
    assert!(
        !body_text.contains(&gw.upstream_key),
        "响应不得泄露上游凭证"
    );
    assert!(!body_text.contains(&sentinel), "响应不得回显请求内容");

    // 上游收到的就是客户端原始非法请求（证明网关没有预拒绝或改写）。
    let received = up.received_requests().await.unwrap();
    assert_eq!(received.len(), 1);
    assert_eq!(received[0].url.path(), "/v1/messages");
    assert_eq!(received[0].body, body.as_bytes(), "非法请求体原样转发");

    // 脱敏日志摘要：观测记录请求路径与状态，不含令牌、上游凭证、请求哨兵。
    let log = read_log(&gw).await;
    let obs = observations(&log);
    assert_eq!(obs.len(), 1);
    assert_eq!(obs[0]["fields"]["path"], json!("/v1/messages"));
    assert_eq!(obs[0]["fields"]["status"], json!(400));
    assert!(!log.contains(KEY), "虚拟 key 不得进日志");
    assert!(!log.contains(&gw.upstream_key), "上游密钥不得进日志");
    assert!(!log.contains(&sentinel), "请求内容不得进日志");
}

/// 缺失/无效访问令牌返回 401 并保持 Anthropic 错误信封，不读 body、不接触上游；
/// 合法请求不受影响。
#[tokio::test]
async fn native_unauthorized_requests_keep_anthropic_envelope_and_do_not_touch_upstream() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .and(path("/v1/messages"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(ANTHROPIC_TEXT.as_bytes().to_vec(), "application/json"),
        )
        .mount(&up)
        .await;
    // 静态访问令牌模式：覆盖现成客户端的静态令牌鉴权路径。
    let gw = spawn_gateway(&base, &[]).await;
    let body_sentinel = format!("SENTINEL-297-BODY-{}", uuid::Uuid::new_v4().simple());
    let body = json!({
        "model": "deepseek-flash",
        "max_tokens": 64,
        "messages": [{"role": "user", "content": body_sentinel}],
    })
    .to_string();

    // 缺失令牌。
    let (status, headers, bytes) = post_messages_with(&gw, None, body.as_bytes()).await;
    assert_eq!(status, 401);
    assert_eq!(
        headers.get("content-type").and_then(|v| v.to_str().ok()),
        Some("application/json")
    );
    assert!(headers.get("x-request-id").is_some(), "401 带 x-request-id");
    assert_eq!(
        String::from_utf8_lossy(&bytes),
        AUTH_ERROR_BODY,
        "缺失令牌返回固定 Anthropic 错误信封"
    );

    // 无效令牌：响应不回显令牌，不接触上游。
    let bad_token = format!("SENTINEL-297-BADTOKEN-{}", uuid::Uuid::new_v4().simple());
    let (status, headers, bytes) =
        post_messages_with(&gw, Some(("x-api-key", bad_token.clone())), body.as_bytes()).await;
    assert_eq!(status, 401);
    assert!(headers.get("x-request-id").is_some());
    assert_eq!(String::from_utf8_lossy(&bytes), AUTH_ERROR_BODY);
    assert!(!String::from_utf8_lossy(&bytes).contains(&bad_token));
    assert_eq!(
        up.received_requests().await.unwrap().len(),
        0,
        "未授权请求不得接触上游"
    );

    // 合法请求不受影响。
    let (status, headers, bytes) = post_messages_with(
        &gw,
        Some(("authorization", format!("Bearer {}", gw.gateway_token))),
        body.as_bytes(),
    )
    .await;
    assert_eq!(status, 200, "body={}", String::from_utf8_lossy(&bytes));
    assert!(headers.get("x-request-id").is_some());
    assert_eq!(bytes, ANTHROPIC_TEXT.as_bytes());
    assert_eq!(up.received_requests().await.unwrap().len(), 1);

    // 脱敏日志摘要：不含网关令牌、上游密钥、无效令牌与请求正文。
    let log = read_log(&gw).await;
    assert!(!log.contains(&gw.gateway_token), "网关令牌不得进日志");
    assert!(!log.contains(&gw.upstream_key), "上游密钥不得进日志");
    assert!(!log.contains(&bad_token), "无效令牌不得进日志");
    assert!(!log.contains(&body_sentinel), "请求正文不得进日志");
    let statuses: Vec<u64> = observations(&log)
        .iter()
        .filter_map(|line| line["fields"]["status"].as_u64())
        .collect();
    assert_eq!(statuses, vec![401, 401, 200], "每次请求各一条观测行");
}
