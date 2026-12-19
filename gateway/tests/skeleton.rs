//! WP01 骨架冒烟（黑盒）：合法 env 能起、`/healthz` 200、`/v1/messages` 501 占位、日志不泄露密钥；
//! 以及 `GATEWAY_TOKEN == DEEPSEEK_API_KEY` 时以退出码 2 拒绝启动。也是夹具的用法示例。
mod common;

use std::time::{Duration, Instant};

use common::{mock_upstream, random_token, read_log, spawn_gateway, start_gateway};
use reqwest::StatusCode;

/// 探活 / 断言用客户端：不走代理，避免开发机 HTTP_PROXY 干扰 loopback 请求。
fn probe_client() -> reqwest::Client {
    reqwest::Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(5))
        .build()
        .expect("build probe client")
}

#[tokio::test]
async fn healthy_gateway_serves_healthz_and_placeholder() {
    let (_upstream, upstream_base) = mock_upstream().await;
    let gw = spawn_gateway(&upstream_base, &[]).await;
    let client = probe_client();

    let health = client
        .get(format!("{}/healthz", gw.base))
        .send()
        .await
        .expect("GET /healthz");
    assert_eq!(health.status(), StatusCode::OK);
    assert_eq!(health.text().await.expect("healthz body"), "ok");

    // WP03 接线后 /v1/messages 真的转发了：没有 token → 401（契约体 + x-request-id）。
    // 鉴权 / 透传的完整黑盒见 tests/auth.rs 与 tests/passthrough.rs；这里只证明路由不再是 501 占位。
    let messages = client
        .post(format!("{}/v1/messages", gw.base))
        .send()
        .await
        .expect("POST /v1/messages");
    assert_eq!(messages.status(), StatusCode::UNAUTHORIZED);
    assert!(
        messages.headers().get("x-request-id").is_some(),
        "gateway error must carry x-request-id"
    );
    let body: serde_json::Value = messages.json().await.expect("contract json body");
    assert_eq!(body["type"], "error");
    assert_eq!(body["error"]["type"], "authentication_error");

    let log = read_log(&gw).await;
    assert!(
        log.contains("listening"),
        "startup log missing 'listening': {log}"
    );
    assert!(
        !log.contains(&gw.gateway_token),
        "log leaks GATEWAY_TOKEN: {log}"
    );
    assert!(
        !log.contains(&gw.upstream_key),
        "log leaks DEEPSEEK_API_KEY: {log}"
    );
}

#[tokio::test]
async fn startup_is_refused_when_tokens_are_equal() {
    let token = random_token();
    let mut gw = start_gateway(
        "https://api.deepseek.com/anthropic",
        &[
            ("GATEWAY_TOKEN", token.as_str()),
            ("DEEPSEEK_API_KEY", token.as_str()),
        ],
    );
    // Child::wait 是阻塞调用；在 async 测试里用 try_wait 轮询，不卡住 runtime。
    let deadline = Instant::now() + Duration::from_secs(10);
    let status = loop {
        if let Some(status) = gw.child.try_wait().expect("try_wait gateway") {
            break status;
        }
        assert!(Instant::now() < deadline, "gateway did not exit within 10s");
        tokio::time::sleep(Duration::from_millis(50)).await;
    };
    assert_eq!(status.code(), Some(2), "expected exit code 2");

    let log = read_log(&gw).await;
    assert!(
        log.contains("GATEWAY_TOKEN") && log.contains("DEEPSEEK_API_KEY"),
        "stderr must name both variables: {log}"
    );
    assert!(!log.contains(&token), "stderr leaks the token value: {log}");
}
