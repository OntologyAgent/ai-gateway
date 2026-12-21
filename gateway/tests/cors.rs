//! Playground 浏览器直连网关所需的 CORS 白名单黑盒验证。
mod common;

use common::{mock_upstream, spawn_gateway};
use wiremock::{matchers::any, Mock, ResponseTemplate};

const ADMIN_ORIGIN: &str = "http://127.0.0.1:8788";

fn client() -> reqwest::Client {
    reqwest::Client::builder().no_proxy().build().unwrap()
}

#[tokio::test]
async fn allowed_origin_gets_cors_headers_on_success() {
    let (_up, base) = mock_upstream().await;
    let gw = spawn_gateway(&base, &[("GATEWAY_CORS_ORIGINS", ADMIN_ORIGIN)]).await;

    let resp = client()
        .get(format!("{}/healthz", gw.base))
        .header("origin", ADMIN_ORIGIN)
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 200);
    let h = resp.headers();
    assert_eq!(h.get("access-control-allow-origin").unwrap(), ADMIN_ORIGIN);
    assert_eq!(
        h.get("access-control-expose-headers").unwrap(),
        "x-request-id"
    );
    assert!(h.get_all("vary").iter().any(|v| v == "Origin"));
}

#[tokio::test]
async fn allowed_origin_gets_cors_headers_on_error_response() {
    let (_up, base) = mock_upstream().await;
    let gw = spawn_gateway(&base, &[("GATEWAY_CORS_ORIGINS", ADMIN_ORIGIN)]).await;

    let resp = client()
        .post(format!("{}/v1/messages", gw.base))
        .header("origin", ADMIN_ORIGIN)
        .header("content-type", "application/json")
        .body("{}")
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 401);
    assert_eq!(
        resp.headers().get("access-control-allow-origin").unwrap(),
        ADMIN_ORIGIN
    );
}

#[tokio::test]
async fn preflight_from_allowed_origin_returns_204_without_touching_upstream() {
    let (up, base) = mock_upstream().await;
    Mock::given(any())
        .respond_with(ResponseTemplate::new(200))
        .mount(&up)
        .await;
    let gw = spawn_gateway(&base, &[("GATEWAY_CORS_ORIGINS", ADMIN_ORIGIN)]).await;

    let resp = client()
        .request(reqwest::Method::OPTIONS, format!("{}/v1/messages", gw.base))
        .header("origin", ADMIN_ORIGIN)
        .header("access-control-request-method", "POST")
        .header(
            "access-control-request-headers",
            "content-type, x-api-key, anthropic-version",
        )
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 204);
    let h = resp.headers();
    assert_eq!(h.get("access-control-allow-origin").unwrap(), ADMIN_ORIGIN);
    assert_eq!(
        h.get("access-control-allow-methods").unwrap(),
        "GET, POST, OPTIONS"
    );
    assert!(h
        .get("access-control-allow-headers")
        .unwrap()
        .to_str()
        .unwrap()
        .contains("x-api-key"));
    assert_eq!(h.get("access-control-max-age").unwrap(), "600");
    assert!(up.received_requests().await.unwrap().is_empty());
}

#[tokio::test]
async fn non_whitelisted_and_unset_origins_get_no_cors_headers() {
    let (_up, base) = mock_upstream().await;
    let gw = spawn_gateway(&base, &[("GATEWAY_CORS_ORIGINS", ADMIN_ORIGIN)]).await;
    let resp = client()
        .get(format!("{}/healthz", gw.base))
        .header("origin", "http://evil.example.com")
        .send()
        .await
        .unwrap();
    assert!(resp.headers().get("access-control-allow-origin").is_none());

    // 预检也不被拦截，照常走路由，且不带 CORS 头。
    let preflight = client()
        .request(reqwest::Method::OPTIONS, format!("{}/v1/messages", gw.base))
        .header("origin", "http://evil.example.com")
        .header("access-control-request-method", "POST")
        .send()
        .await
        .unwrap();
    assert_ne!(preflight.status(), 204);
    assert!(preflight
        .headers()
        .get("access-control-allow-origin")
        .is_none());

    // 不配白名单 = 关闭。
    let off = spawn_gateway(&base, &[]).await;
    let resp = client()
        .get(format!("{}/healthz", off.base))
        .header("origin", ADMIN_ORIGIN)
        .send()
        .await
        .unwrap();
    assert!(resp.headers().get("access-control-allow-origin").is_none());
}
