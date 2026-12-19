//! T016：FR-002「缺失或错误 token → 401 且**不接触上游**」。
//!
//! 关键断言不是状态码，是上游零请求——证明 401 在读 body / 发送之前就返回了。
mod common;

use common::{mock_upstream, random_token, spawn_gateway};
use reqwest::StatusCode;

fn probe() -> reqwest::Client {
    reqwest::Client::builder().no_proxy().build().unwrap()
}

async fn assert_401_and_upstream_untouched(
    gw: &common::TestGateway,
    upstream: &wiremock::MockServer,
    auth: Option<(&str, String)>,
) {
    let mut req = probe().post(format!("{}/v1/messages", gw.base)).body("{}");
    if let Some((k, v)) = auth {
        req = req.header(k, v);
    }
    let resp = req.send().await.expect("send");
    assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
    assert!(
        resp.headers().get("x-request-id").is_some(),
        "401 must carry x-request-id"
    );
    let body: serde_json::Value = resp.json().await.expect("json");
    assert_eq!(body["type"], "error");
    assert_eq!(body["error"]["type"], "authentication_error");
    let body_str = body.to_string();
    assert!(
        !body_str.contains(&gw.gateway_token),
        "401 body must not echo the token"
    );
    assert_eq!(
        upstream.received_requests().await.expect("recorded").len(),
        0,
        "upstream must NOT be touched"
    );
}

#[tokio::test]
async fn missing_authorization_header_returns_401() {
    let (up, base) = mock_upstream().await;
    let gw = spawn_gateway(&base, &[]).await;
    assert_401_and_upstream_untouched(&gw, &up, None).await;
}

#[tokio::test]
async fn wrong_token_returns_401() {
    let (up, base) = mock_upstream().await;
    let gw = spawn_gateway(&base, &[]).await;
    let wrong = random_token();
    assert_401_and_upstream_untouched(&gw, &up, Some(("authorization", format!("Bearer {wrong}"))))
        .await;
}

#[tokio::test]
async fn non_bearer_scheme_returns_401() {
    let (up, base) = mock_upstream().await;
    let gw = spawn_gateway(&base, &[]).await;
    assert_401_and_upstream_untouched(
        &gw,
        &up,
        Some(("authorization", format!("Basic {}", gw.gateway_token))),
    )
    .await;
}

#[tokio::test]
async fn empty_bearer_returns_401() {
    let (up, base) = mock_upstream().await;
    let gw = spawn_gateway(&base, &[]).await;
    assert_401_and_upstream_untouched(&gw, &up, Some(("authorization", "Bearer ".into()))).await;
}

/// `x-api-key` 与 `Authorization: Bearer` 等价：正确 token 走这个头也能进。
///
/// 这条断言在改动前是**反向**的（曾经要求 401）——契约从「只认 Authorization」
/// 变成「两种头等价」，测试跟着翻过来。
#[tokio::test]
async fn x_api_key_header_is_accepted() {
    use wiremock::{matchers::method, Mock, ResponseTemplate};
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok":true})))
        .expect(1)
        .mount(&up)
        .await;
    let gw = spawn_gateway(&base, &[]).await;
    let resp = probe()
        .post(format!("{}/v1/messages", gw.base))
        .header("x-api-key", gw.gateway_token.clone())
        .body("{}")
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 200, "x-api-key 应当被当作凭据");
    up.verify().await;
}

#[tokio::test]
async fn wrong_x_api_key_returns_401() {
    let (up, base) = mock_upstream().await;
    let gw = spawn_gateway(&base, &[]).await;
    let wrong = random_token();
    assert_401_and_upstream_untouched(&gw, &up, Some(("x-api-key", wrong))).await;
}

/// 两个头都给且值不同：`Authorization` 优先，Bearer 正确时请求照常到达上游。
///
/// 这条曾经按「冲突即 401」实现，结果把 chat / responses 那两个
/// `outbound_request_headers_exclude_client_headers` 用例打红——它们本来就同时带
/// 一个故意不同的 `x-api-key`。真实场景里工具无差别注入该头很常见，所以改成优先级。
#[tokio::test]
async fn authorization_takes_precedence_over_conflicting_api_key() {
    use wiremock::{matchers::method, Mock, ResponseTemplate};
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok":true})))
        .expect(1)
        .mount(&up)
        .await;
    let gw = spawn_gateway(&base, &[]).await;
    let stale = random_token();
    let resp = probe()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("x-api-key", stale)
        .body("{}")
        .send()
        .await
        .expect("send");
    assert_eq!(resp.status(), 200, "Bearer 正确时不应被别的头打回");
    up.verify().await;
}

/// 反向：Bearer 错、`x-api-key` 对 → 401，且不接触上游（优先不等于退让）。
#[tokio::test]
async fn wrong_authorization_is_not_rescued_by_valid_api_key() {
    let (up, base) = mock_upstream().await;
    let gw = spawn_gateway(&base, &[]).await;
    let resp = probe()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", random_token()))
        .header("x-api-key", gw.gateway_token.clone())
        .body("{}")
        .send()
        .await
        .expect("send");
    assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
    assert_eq!(
        up.received_requests().await.expect("recorded").len(),
        0,
        "凭据不成立时不得接触上游"
    );
}

/// 阳性对照：正确 token 时上游**确实**收到请求。证明上面的「零请求」不是因为上游根本没挂上。
#[tokio::test]
async fn valid_token_reaches_upstream() {
    use wiremock::{matchers::method, Mock, ResponseTemplate};
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok":true})))
        .expect(1)
        .mount(&up)
        .await;
    let gw = spawn_gateway(&base, &[]).await;
    let resp = probe()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .body("{}")
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 200);
    up.verify().await;
}
