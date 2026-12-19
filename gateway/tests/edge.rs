//! WP06：分层边界黑盒验证——真实 HTTP、真实子进程、真实字节。
//!
//! 证伪四条主张：
//! - FR-011：请求体上限是 64 MiB（不是框架默认 2 MiB），且超限请求**不接触上游**；
//! - C-009：307 不跟随，上游密钥不到第二个 host；
//! - C-008：上游 gzip 响应不被网关解压，压缩字节与头一起透传；
//! - 对照：未压缩响应不带 content-encoding。
mod common;

use std::time::Duration;

use common::{mock_upstream, read_log, spawn_gateway, TestGateway};
use wiremock::{
    matchers::{any, method},
    Mock, ResponseTemplate,
};

fn client() -> reqwest::Client {
    reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .unwrap()
}

async fn post_body(gw: &TestGateway, body: Vec<u8>) -> reqwest::Result<reqwest::Response> {
    client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("content-type", "application/json")
        .header("anthropic-version", "2023-06-01")
        .body(body)
        .send()
        .await
}

// ─── T027：64 MiB 上限 ─────────────────────────────────────────────────────────

/// 3 MiB 真实 body 通过，且上游收到的字节与发出的一致（证明不是 2 MiB 默认上限）。
#[tokio::test]
async fn three_mib_body_passes_through_byte_exact() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(200).set_body_raw(br#"{"ok":true}"#.to_vec(), "application/json"),
        )
        .mount(&up)
        .await;
    let gw = spawn_gateway(&base, &[]).await;

    let body = vec![b'a'; 3 << 20];
    let resp = post_body(&gw, body.clone()).await.unwrap();
    assert_eq!(resp.status(), 200);

    let received = up.received_requests().await.unwrap();
    assert_eq!(received.len(), 1);
    assert_eq!(received[0].body.len(), 3 << 20);
    assert_eq!(received[0].body, body);
}

/// 恰好 64 MiB：通过（边界精确性——不是 413）。
#[tokio::test]
async fn body_exactly_64_mib_passes() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(200).set_body_raw(br#"{"ok":true}"#.to_vec(), "application/json"),
        )
        .mount(&up)
        .await;
    let gw = spawn_gateway(&base, &[]).await;

    let body = vec![b'b'; 64 << 20];
    let resp = post_body(&gw, body.clone()).await.unwrap();
    assert_eq!(resp.status(), 200, "恰好 64 MiB 不应被拒");

    let received = up.received_requests().await.unwrap();
    assert_eq!(received.len(), 1);
    assert_eq!(received[0].body.len(), 64 << 20);
    assert_eq!(received[0].body, body);
}

/// 64 MiB + 1：413（或客户端被断连），且**上游零请求**。
#[tokio::test]
async fn body_64_mib_plus_one_returns_413_and_never_reaches_upstream() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(200).set_body_raw(br#"{"ok":true}"#.to_vec(), "application/json"),
        )
        .mount(&up)
        .await;
    let gw = spawn_gateway(&base, &[]).await;

    let body = vec![b'c'; (64 << 20) + 1];
    match post_body(&gw, body).await {
        Ok(resp) => {
            assert_eq!(resp.status(), 413);
            assert!(
                resp.headers().get("x-request-id").is_some(),
                "413 应带 x-request-id"
            );
            let b = resp.bytes().await.unwrap();
            let s = String::from_utf8_lossy(&b);
            assert!(s.contains("request_too_large"), "契约错误体不符: {s}");
        }
        // 网关按 Content-Length 预检直接拒，客户端可能还没发完就被断连。
        Err(e) => {
            assert!(
                e.is_connect() || e.is_body() || e.is_request(),
                "意外的错误类型: {e:?}"
            );
        }
    }

    let received = up.received_requests().await.unwrap();
    assert!(
        received.is_empty(),
        "超限请求不得接触上游，实际收到 {} 个",
        received.len()
    );

    // 拒绝也要留痕，且不含密钥。
    tokio::time::sleep(Duration::from_millis(200)).await;
    let log = read_log(&gw).await;
    assert!(log.contains("\"status\":413"), "日志应记录 413 拒绝");
    assert!(!log.contains(&gw.gateway_token));
    assert!(!log.contains(&gw.upstream_key));
}

// ─── T028：307 不跟随，密钥不到第二个 host ─────────────────────────────────────

#[tokio::test]
async fn redirect_307_is_passed_through_and_key_never_reaches_second_host() {
    let (a, a_base) = mock_upstream().await;
    let (b, _b_base) = mock_upstream().await;
    let stolen = format!("{}/stolen", b.uri());

    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(307).insert_header("location", stolen.clone()))
        .mount(&a)
        .await;
    // B 挂一个兜底 mock，只为让 received_requests 能录制。
    Mock::given(any())
        .respond_with(ResponseTemplate::new(200).set_body_raw(b"{}".to_vec(), "application/json"))
        .mount(&b)
        .await;

    let gw = spawn_gateway(&a_base, &[]).await;
    let body = br#"{"model":"x"}"#.to_vec();
    let resp = post_body(&gw, body.clone()).await.unwrap();

    // 断言 status 307 是必须的：只断言「B 零请求」在客户端自己跟随时会假阳性。
    assert_eq!(resp.status(), 307);
    assert_eq!(
        resp.headers()
            .get("location")
            .map(|v| v.to_str().unwrap_or("")),
        Some(stolen.as_str())
    );

    let b_received = b.received_requests().await.unwrap();
    assert!(b_received.is_empty(), "第二个 host 不应收到任何请求");

    let a_received = a.received_requests().await.unwrap();
    assert_eq!(a_received.len(), 1);
    assert_eq!(
        a_received[0]
            .headers
            .get("x-api-key")
            .map(|v| v.to_str().unwrap_or("")),
        Some(gw.upstream_key.as_str()),
        "上游收到的应是网关注入的上游密钥"
    );
    assert!(
        a_received[0].headers.get("authorization").is_none(),
        "网关 token 不得透给上游"
    );
    assert_eq!(a_received[0].body, body);

    tokio::time::sleep(Duration::from_millis(200)).await;
    let log = read_log(&gw).await;
    assert!(log.contains("\"status\":307"));
    assert!(!log.contains(&gw.upstream_key));
}

// ─── T030：上游 gzip 响应不被网关解压 ──────────────────────────────────────────

#[tokio::test]
async fn upstream_gzip_bytes_and_header_pass_through_unchanged() {
    use flate2::{write::GzEncoder, Compression};
    use std::io::Write;

    let mut enc = GzEncoder::new(Vec::new(), Compression::fast());
    let plain = format!(r#"{{"ok":true,"pad":"{}"}}"#, "x".repeat(1024));
    enc.write_all(plain.as_bytes()).unwrap();
    let gz = enc.finish().unwrap();

    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(gz.clone(), "application/json")
                .insert_header("content-encoding", "gzip"),
        )
        .mount(&up)
        .await;
    let gw = spawn_gateway(&base, &[]).await;

    // no_gzip()：即使哪天 dev-dependency 开了 gzip feature，也不让客户端自己解压。
    let c = reqwest::Client::builder()
        .no_proxy()
        .no_gzip()
        .build()
        .unwrap();
    let resp = c
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("content-type", "application/json")
        .body("{}")
        .send()
        .await
        .unwrap();

    assert_eq!(resp.status(), 200);
    assert_eq!(
        resp.headers()
            .get("content-encoding")
            .map(|v| v.to_str().unwrap_or("")),
        Some("gzip")
    );
    assert_eq!(
        resp.headers()
            .get("content-type")
            .map(|v| v.to_str().unwrap_or("")),
        Some("application/json")
    );
    let got = resp.bytes().await.unwrap();
    assert_eq!(got.as_ref(), gz.as_slice(), "压缩字节必须原样到达");
}

/// 对照：未压缩响应不带 content-encoding。
#[tokio::test]
async fn upstream_uncompressed_json_has_no_content_encoding() {
    let (up, base) = mock_upstream().await;
    let body = br#"{"ok":true}"#.to_vec();
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_raw(body.clone(), "application/json"))
        .mount(&up)
        .await;
    let gw = spawn_gateway(&base, &[]).await;

    let resp = post_body(&gw, b"{}".to_vec()).await.unwrap();
    assert_eq!(resp.status(), 200);
    assert!(resp.headers().get("content-encoding").is_none());
    assert_eq!(resp.bytes().await.unwrap().as_ref(), body.as_slice());
}
