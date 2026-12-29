//! #310 网关入口与出站响应边界黑盒验证（AC-1 至 AC-7）。
//!
//! 全部经子进程网关 + 模拟上游，只断言 HTTP 形状、上游收到的请求与日志内容。
//! AC-6 的两项新行为（转换响应转发白名单头、转换入口 3xx 原样透传）是本文件的失败测试；
//! AC-1/2/3/7 补三入口黑盒验证；AC-4/5 的直通路径由 `tests/edge.rs` 覆盖。
mod common;

use std::io::Write;
use std::time::Duration;

use common::{
    assert_openai_error, build_registry_db, chat_client, conversion_diagnostics, mock_upstream,
    observations, read_log, spawn_gateway, RegistrySeed, TestGateway,
};
use flate2::{
    write::{DeflateEncoder, GzEncoder, ZlibEncoder},
    Compression,
};
use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};
use wiremock::matchers::{any, method, path};
use wiremock::{Mock, MockServer, ResponseTemplate};

const ANTHROPIC_BODY: &str =
    r#"{"model":"messages-test","messages":[{"role":"user","content":"hi"}]}"#;
const CHAT_BODY: &str = r#"{"model":"chat-test","messages":[{"role":"user","content":"hi"}]}"#;
const RESPONSES_BODY: &str = r#"{"model":"responses-test","input":"hi"}"#;
const UPSTREAM_MESSAGE: &str = r#"{"id":"msg_1","type":"message","role":"assistant","model":"claude-x","content":[{"type":"text","text":"你好"}],"stop_reason":"end_turn","usage":{"input_tokens":10,"output_tokens":7}}"#;
const UPSTREAM_ERROR_BODY: &str =
    r#"{"type":"error","error":{"type":"rate_limit_error","message":"slow down"}}"#;
const OPENAI_CHAT_MODEL: &str = "glm-4.7-flash";

// ─── 夹具与工具 ──────────────────────────────────────────────────────────────

fn header<'a>(headers: &'a reqwest::header::HeaderMap, name: &str) -> Option<&'a str> {
    headers.get(name).and_then(|v| v.to_str().ok())
}

fn assert_header_eq(headers: &reqwest::header::HeaderMap, name: &str, want: &str, ctx: &str) {
    assert_eq!(header(headers, name), Some(want), "{ctx}: header {name}");
}

fn assert_header_absent(headers: &reqwest::header::HeaderMap, name: &str, ctx: &str) {
    assert!(headers.get(name).is_none(), "{ctx}: header {name} 不应出现");
}

/// 起一个只接一次连接的原始 TCP 上游，完整读完请求后写回给定原始响应字节并关闭。
async fn spawn_raw_upstream(response: Vec<u8>) -> (String, tokio::task::JoinHandle<()>) {
    let listener = TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind raw upstream");
    let addr = listener.local_addr().expect("raw upstream addr");
    let handle = tokio::spawn(async move {
        let (mut sock, _) = listener.accept().await.expect("accept");
        read_http_request(&mut sock).await;
        let _ = sock.write_all(&response).await;
        let _ = sock.shutdown().await;
    });
    (format!("http://{addr}"), handle)
}

async fn read_http_request(sock: &mut TcpStream) {
    let mut buf = Vec::new();
    let mut tmp = [0u8; 4096];
    let head_end = loop {
        let n = match sock.read(&mut tmp).await {
            Ok(0) | Err(_) => return,
            Ok(n) => n,
        };
        buf.extend_from_slice(&tmp[..n]);
        if let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
            break pos + 4;
        }
    };
    let head = String::from_utf8_lossy(&buf[..head_end]);
    let content_length = head
        .lines()
        .find_map(|line| {
            line.to_ascii_lowercase()
                .strip_prefix("content-length:")
                .and_then(|value| value.trim().parse::<usize>().ok())
        })
        .unwrap_or(0);
    let mut got = buf.len() - head_end;
    while got < content_length {
        match sock.read(&mut tmp).await {
            Ok(0) | Err(_) => break,
            Ok(n) => got += n,
        }
    }
}

fn headers_contain_value(headers: &reqwest::header::HeaderMap, needle: &str) -> bool {
    headers
        .iter()
        .any(|(_, value)| value.to_str().map(|s| s.contains(needle)).unwrap_or(false))
}

/// POST 指定入口；返回 (状态码, 响应头, 响应体字节)。
async fn post_body(
    gw: &TestGateway,
    route: &str,
    body: impl Into<reqwest::Body>,
    headers: &[(&str, &str)],
) -> (u16, reqwest::header::HeaderMap, Vec<u8>) {
    let mut req = chat_client()
        .post(format!("{}{route}", gw.base))
        .header("authorization", format!("Bearer {}", gw.gateway_token))
        .header("content-type", "application/json");
    for (name, value) in headers {
        req = req.header(*name, *value);
    }
    let resp = req.body(body).send().await.expect("send request");
    let status = resp.status().as_u16();
    let resp_headers = resp.headers().clone();
    let bytes = resp.bytes().await.unwrap_or_default().to_vec();
    (status, resp_headers, bytes)
}

fn assert_anthropic_error(body: &[u8]) -> Value {
    let text = String::from_utf8_lossy(body);
    let v: Value = serde_json::from_slice(body)
        .unwrap_or_else(|e| panic!("Anthropic 错误体不是 JSON: {e}: {text}"));
    assert_eq!(v["type"], json!("error"), "body={text}");
    assert!(v["error"]["type"].is_string(), "body={text}");
    assert!(v["error"]["message"].is_string(), "body={text}");
    v
}

async fn mount_anthropic_200(up: &MockServer) {
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_raw(
            UPSTREAM_MESSAGE.as_bytes().to_vec(),
            "application/x-upstream-json",
        ))
        .mount(up)
        .await;
}

fn gzip(bytes: &[u8]) -> Vec<u8> {
    let mut enc = GzEncoder::new(Vec::new(), Compression::fast());
    enc.write_all(bytes).expect("gzip write");
    enc.finish().expect("gzip finish")
}

fn raw_deflate(bytes: &[u8]) -> Vec<u8> {
    let mut enc = DeflateEncoder::new(Vec::new(), Compression::fast());
    enc.write_all(bytes).expect("deflate write");
    enc.finish().expect("deflate finish")
}

fn zlib_wrapped_deflate(bytes: &[u8]) -> Vec<u8> {
    let mut enc = ZlibEncoder::new(Vec::new(), Compression::fast());
    enc.write_all(bytes).expect("zlib write");
    enc.finish().expect("zlib finish")
}

fn incompressible_bytes(len: usize) -> Vec<u8> {
    let mut state = 0x9e37_79b9_7f4a_7c15u64;
    let mut out = Vec::with_capacity(len);
    for _ in 0..len {
        state ^= state << 13;
        state ^= state >> 7;
        state ^= state << 17;
        out.push(state as u8);
    }
    out
}

fn exact_sized_json(total: usize, prefix: &str, suffix: &str) -> (Vec<u8>, usize) {
    let pad_len = total - prefix.len() - suffix.len();
    let mut body = Vec::with_capacity(total);
    body.extend_from_slice(prefix.as_bytes());
    body.resize(total - suffix.len(), b'a');
    body.extend_from_slice(suffix.as_bytes());
    assert_eq!(body.len(), total);
    (body, pad_len)
}

fn anthropic_sse() -> Vec<u8> {
    let events = [
        (
            "message_start",
            r#"{"type":"message_start","message":{"id":"msg_s","type":"message","role":"assistant","model":"claude-x","content":[],"usage":{"input_tokens":10,"output_tokens":1}}}"#,
        ),
        (
            "content_block_start",
            r#"{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}"#,
        ),
        (
            "content_block_delta",
            r#"{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"你好"}}"#,
        ),
        (
            "content_block_stop",
            r#"{"type":"content_block_stop","index":0}"#,
        ),
        (
            "message_delta",
            r#"{"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},"usage":{"output_tokens":7}}"#,
        ),
        ("message_stop", r#"{"type":"message_stop"}"#),
    ];
    let mut out = Vec::new();
    for (event, data) in events {
        out.extend_from_slice(format!("event: {event}\ndata: {data}\n\n").as_bytes());
    }
    out
}

async fn spawn_openai_chat_gateway(upstream_base: &str) -> (common::TempDb, TestGateway) {
    let base_static: &'static str = Box::leak(upstream_base.to_string().into_boxed_str());
    let db = build_registry_db(&[RegistrySeed {
        id: "e1",
        provider: "p1",
        group: OPENAI_CHAT_MODEL,
        format: "openai_chat",
        model: OPENAI_CHAT_MODEL,
        base: base_static,
        priority: 10,
        enabled: true,
    }])
    .await;
    let path = db.path.to_string_lossy().into_owned();
    let gw = spawn_gateway(
        upstream_base,
        &[("GATEWAY_REGISTRY_SQLITE_PATH", path.as_str())],
    )
    .await;
    (db, gw)
}

fn diagnostics_codes(log: &str) -> Vec<String> {
    conversion_diagnostics(log)
        .iter()
        .filter_map(|line| {
            line.get("fields")
                .and_then(|f| f.get("code"))
                .and_then(|c| c.as_str())
                .map(str::to_string)
        })
        .collect()
}

// ─── AC-1：请求体上限 ────────────────────────────────────────────────────────

/// 两个转换入口恰好 64 MiB 的合法请求到达上游，并各自转换成上游可解析的请求体。
#[tokio::test]
async fn conversion_entries_accept_exactly_64_mib_bodies_and_convert_them() {
    let (up, base) = mock_upstream().await;
    mount_anthropic_200(&up).await;
    let gw = spawn_gateway(&base, &[]).await;
    let total = 64 << 20;

    let (chat_body, chat_pad) = exact_sized_json(
        total,
        r#"{"model":"chat-test","messages":[{"role":"user","content":""#,
        r#""}]}"#,
    );
    let (status, _, body) = post_body(&gw, "/v1/chat/completions", chat_body, &[]).await;
    assert_eq!(
        status,
        200,
        "chat 恰好 64 MiB 不应被拒: {}",
        String::from_utf8_lossy(&body)
    );

    let (responses_body, responses_pad) =
        exact_sized_json(total, r#"{"model":"responses-test","input":""#, r#""}"#);
    let (status, _, body) = post_body(&gw, "/v1/responses", responses_body, &[]).await;
    assert_eq!(
        status,
        200,
        "responses 恰好 64 MiB 不应被拒: {}",
        String::from_utf8_lossy(&body)
    );

    let received = up.received_requests().await.expect("recorded requests");
    assert_eq!(received.len(), 2, "两个边界请求都应到达上游");

    let chat_sent: Value =
        serde_json::from_slice(&received[0].body).expect("chat 上游请求体是 JSON");
    assert_eq!(chat_sent["model"], json!("chat-test"));
    assert_eq!(
        chat_sent["messages"][0]["content"][0]["text"]
            .as_str()
            .expect("chat text 字段"),
        "a".repeat(chat_pad)
    );

    let responses_sent: Value =
        serde_json::from_slice(&received[1].body).expect("responses 上游请求体是 JSON");
    assert_eq!(responses_sent["model"], json!("responses-test"));
    assert_eq!(
        responses_sent["messages"][0]["content"][0]["text"]
            .as_str()
            .expect("responses text 字段"),
        "a".repeat(responses_pad)
    );
}

// ─── AC-2：压缩请求与解压防护 ────────────────────────────────────────────────

/// gzip 与 raw deflate 请求在三条入口都被解压后送到上游；直通字节一致，转换成功重建。
#[tokio::test]
async fn gzip_and_raw_deflate_bodies_are_decoded_on_all_three_entries() {
    for (route, plain, upstream_model) in [
        ("/v1/messages", ANTHROPIC_BODY.as_bytes().to_vec(), None),
        (
            "/v1/chat/completions",
            CHAT_BODY.as_bytes().to_vec(),
            Some("chat-test"),
        ),
        (
            "/v1/responses",
            RESPONSES_BODY.as_bytes().to_vec(),
            Some("responses-test"),
        ),
    ] {
        let (up, base) = mock_upstream().await;
        mount_anthropic_200(&up).await;
        let gw = spawn_gateway(&base, &[]).await;

        for (encoding, compressed) in [("gzip", gzip(&plain)), ("deflate", raw_deflate(&plain))] {
            let (status, _, body) =
                post_body(&gw, route, compressed, &[("content-encoding", encoding)]).await;
            assert_eq!(
                status,
                200,
                "{route} {encoding}: {}",
                String::from_utf8_lossy(&body)
            );
        }

        let received = up.received_requests().await.expect("recorded requests");
        assert_eq!(received.len(), 2, "{route}: 两个合法压缩请求都应到达上游");
        for (r, encoding) in received.iter().zip(["gzip", "deflate"]) {
            assert!(
                r.headers.get("content-encoding").is_none(),
                "{route} {encoding}: 解压后不得把 content-encoding 转给上游"
            );
            assert_eq!(
                r.headers
                    .get("accept-encoding")
                    .and_then(|v| v.to_str().ok()),
                Some("identity"),
                "{route} {encoding}: 上游只接受 identity"
            );
            match upstream_model {
                None => assert_eq!(
                    r.body, plain,
                    "{route} {encoding}: 直通入口上游收到的应是解码后的原始字节"
                ),
                Some(model) => {
                    let sent: Value =
                        serde_json::from_slice(&r.body).expect("转换后的上游请求体是 JSON");
                    assert_eq!(sent["model"], json!(model), "{route} {encoding}");
                    assert!(
                        String::from_utf8_lossy(&r.body).contains("\"hi\""),
                        "{route} {encoding}: 解码后的内容应进入转换体"
                    );
                }
            }
        }
    }
}

/// 不支持的压缩方式：三入口都 415、不接触上游、按入口协议返回错误并带 x-request-id。
#[tokio::test]
async fn unsupported_content_encoding_is_rejected_on_all_three_entries() {
    let (up, base) = mock_upstream().await;
    mount_anthropic_200(&up).await;
    let gw = spawn_gateway(&base, &[]).await;

    for (route, plain) in [
        ("/v1/messages", ANTHROPIC_BODY.as_bytes().to_vec()),
        ("/v1/chat/completions", CHAT_BODY.as_bytes().to_vec()),
        ("/v1/responses", RESPONSES_BODY.as_bytes().to_vec()),
    ] {
        let (status, headers, body) =
            post_body(&gw, route, plain, &[("content-encoding", "br")]).await;
        assert_eq!(status, 415, "{route}: {}", String::from_utf8_lossy(&body));
        assert!(
            headers.get("x-request-id").is_some(),
            "{route}: 415 带请求编号"
        );
        if route == "/v1/messages" {
            let v = assert_anthropic_error(&body);
            assert_eq!(v["error"]["type"], json!("unsupported_encoding"), "{route}");
            assert!(
                v["error"]["message"]
                    .as_str()
                    .expect("message")
                    .contains("content-encoding"),
                "{route}: 错误说明应指出不支持的压缩方式"
            );
        } else {
            let text = String::from_utf8_lossy(&body);
            let v = assert_openai_error(&text);
            assert_eq!(
                v["error"]["type"],
                json!("invalid_request_error"),
                "{route}"
            );
        }
    }
    assert!(
        up.received_requests().await.unwrap().is_empty(),
        "不支持的压缩方式不得接触上游"
    );
}

/// 带 zlib 封装的标准 deflate 按已知限制被拒绝为 400，三条入口都不接触上游。
#[tokio::test]
async fn zlib_wrapped_deflate_is_rejected_on_all_three_entries() {
    let (up, base) = mock_upstream().await;
    mount_anthropic_200(&up).await;
    let gw = spawn_gateway(&base, &[]).await;

    for (route, plain) in [
        ("/v1/messages", ANTHROPIC_BODY.as_bytes().to_vec()),
        ("/v1/chat/completions", CHAT_BODY.as_bytes().to_vec()),
        ("/v1/responses", RESPONSES_BODY.as_bytes().to_vec()),
    ] {
        let (status, headers, body) = post_body(
            &gw,
            route,
            zlib_wrapped_deflate(&plain),
            &[("content-encoding", "deflate")],
        )
        .await;
        assert_eq!(status, 400, "{route}: {}", String::from_utf8_lossy(&body));
        assert!(
            headers.get("x-request-id").is_some(),
            "{route}: 400 带请求编号"
        );
        if route == "/v1/messages" {
            assert_anthropic_error(&body);
        } else {
            let text = String::from_utf8_lossy(&body);
            let v = assert_openai_error(&text);
            assert_eq!(
                v["error"]["type"],
                json!("invalid_request_error"),
                "{route}"
            );
        }
    }
    assert!(
        up.received_requests().await.unwrap().is_empty(),
        "zlib 封装 deflate 不得接触上游"
    );
}

/// 压缩比超 200 与解压后超过 50 MiB 都在三条入口被拒绝为 413，且上游无新请求。
#[tokio::test]
async fn decompression_ratio_and_size_limits_are_rejected_on_all_three_entries() {
    let (up, base) = mock_upstream().await;
    mount_anthropic_200(&up).await;
    let gw = spawn_gateway(&base, &[]).await;

    let ratio_bomb = gzip(&vec![0u8; 1 << 20]);
    let oversized_plain = incompressible_bytes((50 << 20) + 1);
    let oversized_gzip = gzip(&oversized_plain);
    assert!(
        oversized_gzip.len() <= 64 << 20,
        "样本压缩后必须在 64 MiB 入口上限内: {}",
        oversized_gzip.len()
    );

    for route in ["/v1/messages", "/v1/chat/completions", "/v1/responses"] {
        for (label, payload) in [
            ("ratio", ratio_bomb.clone()),
            ("size", oversized_gzip.clone()),
        ] {
            let (status, headers, body) =
                post_body(&gw, route, payload, &[("content-encoding", "gzip")]).await;
            assert_eq!(
                status,
                413,
                "{route} {label}: {}",
                String::from_utf8_lossy(&body)
            );
            assert!(
                headers.get("x-request-id").is_some(),
                "{route} {label}: 413 带请求编号"
            );
            if route == "/v1/messages" {
                let v = assert_anthropic_error(&body);
                assert_eq!(
                    v["error"]["type"],
                    json!("request_too_large"),
                    "{route} {label}"
                );
            } else {
                let text = String::from_utf8_lossy(&body);
                let v = assert_openai_error(&text);
                assert_eq!(
                    v["error"]["type"],
                    json!("invalid_request_error"),
                    "{route} {label}"
                );
            }
        }
    }
    assert!(
        up.received_requests().await.unwrap().is_empty(),
        "超限压缩请求不得接触上游"
    );
}

// ─── AC-3：请求头剥离 ────────────────────────────────────────────────────────

/// 客户端凭据、x-ai-gateway-* 不进上游；直通保留普通自定义头，转换只发最小头集合。
#[tokio::test]
async fn client_credentials_and_gateway_headers_are_stripped_on_all_three_entries() {
    let (up, base) = mock_upstream().await;
    mount_anthropic_200(&up).await;
    let gw = spawn_gateway(&base, &[]).await;

    let client_headers = [
        ("x-api-key", "client-supplied-key"),
        ("x-ai-gateway-project-id", "forged-project"),
        ("x-ai-gateway-anything", "forged-other"),
        ("x-client-custom", "keep-me"),
        ("anthropic-version", "2023-06-01"),
        ("anthropic-beta", "prompt-caching-2024-07-31"),
    ];
    for (route, body) in [
        ("/v1/messages", ANTHROPIC_BODY.as_bytes().to_vec()),
        ("/v1/chat/completions", CHAT_BODY.as_bytes().to_vec()),
        ("/v1/responses", RESPONSES_BODY.as_bytes().to_vec()),
    ] {
        let (status, _, resp_body) = post_body(&gw, route, body, &client_headers).await;
        assert_eq!(
            status,
            200,
            "{route}: {}",
            String::from_utf8_lossy(&resp_body)
        );
    }

    let received = up.received_requests().await.expect("recorded requests");
    assert_eq!(received.len(), 3, "三条入口各到达上游一次");

    // 直通入口（第一条）：剥离客户端凭据与网关归属头，保留协议头与普通自定义头。
    let passthrough = &received[0];
    assert_eq!(
        passthrough
            .headers
            .get("x-api-key")
            .and_then(|v| v.to_str().ok()),
        Some(gw.upstream_key.as_str()),
        "直通入口注入的是上游密钥"
    );
    assert!(passthrough.headers.get("authorization").is_none());
    assert!(
        !passthrough
            .headers
            .keys()
            .any(|name| name.as_str().starts_with("x-ai-gateway-")),
        "x-ai-gateway-* 不得进上游"
    );
    assert_eq!(
        passthrough
            .headers
            .get("x-client-custom")
            .and_then(|v| v.to_str().ok()),
        Some("keep-me"),
        "直通入口保留普通非敏感自定义头"
    );
    assert_eq!(
        passthrough
            .headers
            .get("anthropic-version")
            .and_then(|v| v.to_str().ok()),
        Some("2023-06-01")
    );
    assert_eq!(
        passthrough
            .headers
            .get("anthropic-beta")
            .and_then(|v| v.to_str().ok()),
        Some("prompt-caching-2024-07-31")
    );

    // 两条转换入口：只有最小出站头与网关上游凭据，不复制任何客户端请求头。
    for (index, route) in [(1, "/v1/chat/completions"), (2, "/v1/responses")] {
        let r = &received[index];
        assert_eq!(
            r.headers.get("x-api-key").and_then(|v| v.to_str().ok()),
            Some(gw.upstream_key.as_str()),
            "{route}: 上游凭据是网关自己的"
        );
        assert_eq!(
            r.headers
                .get("anthropic-version")
                .and_then(|v| v.to_str().ok()),
            Some("2023-06-01"),
            "{route}"
        );
        assert_eq!(
            r.headers
                .get("accept-encoding")
                .and_then(|v| v.to_str().ok()),
            Some("identity"),
            "{route}"
        );
        for banned in ["authorization", "x-client-custom", "anthropic-beta"] {
            assert!(
                r.headers.get(banned).is_none(),
                "{route}: 客户端头 {banned} 不得进上游"
            );
        }
        assert!(
            !r.headers
                .keys()
                .any(|name| name.as_str().starts_with("x-ai-gateway-")),
            "{route}: x-ai-gateway-* 不得进上游"
        );
        assert!(
            !String::from_utf8_lossy(&r.body).contains("client-supplied-key"),
            "{route}: 客户端凭据不得出现在上游请求"
        );
    }
}

// ─── AC-6：转换入口响应头转发与 3xx 原样透传 ─────────────────────────────────

/// 两个转换入口的非流式 2xx：转发白名单头，丢弃上游 content-encoding，content-type 用入口协议。
#[tokio::test]
async fn conversion_2xx_non_stream_forwards_whitelisted_headers() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(200)
                .insert_header("content-encoding", "gzip")
                .insert_header("cache-control", "max-age=60")
                .insert_header("retry-after", "30")
                .insert_header("x-should-retry", "true")
                .insert_header("anthropic-ratelimit-unified-reset", "2026-01-01T00:00:00Z")
                .insert_header("anthropic-ratelimit-unified-status", "allowed")
                .insert_header("request-id", "upstream-req-1")
                .insert_header("x-upstream-only", "leak-me")
                .insert_header("set-cookie", "session=secret")
                .insert_header("keep-alive", "timeout=5")
                .insert_header("proxy-authenticate", "Basic")
                .set_body_raw(
                    UPSTREAM_MESSAGE.as_bytes().to_vec(),
                    "application/x-upstream-json",
                ),
        )
        .mount(&up)
        .await;
    let gw = spawn_gateway(&base, &[]).await;

    for (route, body, object) in [
        ("/v1/chat/completions", CHAT_BODY, "chat.completion"),
        ("/v1/responses", RESPONSES_BODY, "response"),
    ] {
        let (status, headers, resp_body) =
            post_body(&gw, route, body.as_bytes().to_vec(), &[]).await;
        assert_eq!(
            status,
            200,
            "{route}: {}",
            String::from_utf8_lossy(&resp_body)
        );
        assert_header_eq(&headers, "content-type", "application/json", route);
        assert_header_absent(&headers, "content-encoding", route);
        assert_header_eq(&headers, "cache-control", "max-age=60", route);
        assert_header_eq(&headers, "retry-after", "30", route);
        assert_header_eq(&headers, "x-should-retry", "true", route);
        assert_header_eq(
            &headers,
            "anthropic-ratelimit-unified-reset",
            "2026-01-01T00:00:00Z",
            route,
        );
        assert_header_eq(&headers, "request-id", "upstream-req-1", route);
        for banned in [
            "x-upstream-only",
            "set-cookie",
            "keep-alive",
            "proxy-authenticate",
        ] {
            assert_header_absent(&headers, banned, route);
        }
        let gateway_request_id = header(&headers, "x-request-id")
            .unwrap_or_else(|| panic!("{route}: 网关必须追加 x-request-id"));
        assert_ne!(gateway_request_id, "upstream-req-1", "{route}");
        assert!(
            !headers_contain_value(&headers, "leak-me"),
            "{route}: 非白名单上游头值不得出现"
        );

        let v: Value = serde_json::from_slice(&resp_body).expect("转换响应是 JSON");
        assert_eq!(v["object"], json!(object), "{route}");
    }
}

/// 上游非流式 2xx 没有 cache-control 时，转换响应也不凭空写入。
#[tokio::test]
async fn conversion_non_stream_does_not_invent_upstream_cache_control() {
    let (up, base) = mock_upstream().await;
    mount_anthropic_200(&up).await;
    let gw = spawn_gateway(&base, &[]).await;

    for (route, body) in [
        ("/v1/chat/completions", CHAT_BODY),
        ("/v1/responses", RESPONSES_BODY),
    ] {
        let (status, headers, resp_body) =
            post_body(&gw, route, body.as_bytes().to_vec(), &[]).await;
        assert_eq!(
            status,
            200,
            "{route}: {}",
            String::from_utf8_lossy(&resp_body)
        );
        assert_header_absent(&headers, "cache-control", route);
        assert_header_eq(&headers, "content-type", "application/json", route);
    }
}

/// 两个转换入口的流式 2xx SSE：转发白名单头，content-type 为 SSE，cache-control 固定 no-store。
#[tokio::test]
async fn conversion_2xx_stream_forwards_whitelisted_headers_and_keeps_no_store() {
    let sse = anthropic_sse();
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(200)
                .insert_header("content-encoding", "gzip")
                .insert_header("cache-control", "max-age=60")
                .insert_header("retry-after", "30")
                .insert_header("x-should-retry", "true")
                .insert_header("anthropic-ratelimit-unified-reset", "2026-01-01T00:00:00Z")
                .insert_header("request-id", "upstream-req-stream")
                .insert_header("x-upstream-only", "leak-me")
                .insert_header("set-cookie", "session=secret")
                .set_body_raw(sse, "text/event-stream; charset=utf-8"),
        )
        .mount(&up)
        .await;
    let gw = spawn_gateway(&base, &[]).await;

    for (route, body) in [
        (
            "/v1/chat/completions",
            r#"{"model":"chat-test","stream":true,"messages":[{"role":"user","content":"hi"}]}"#,
        ),
        (
            "/v1/responses",
            r#"{"model":"responses-test","input":"hi","stream":true}"#,
        ),
    ] {
        let (status, headers, resp_body) =
            post_body(&gw, route, body.as_bytes().to_vec(), &[]).await;
        let text = String::from_utf8_lossy(&resp_body);
        assert_eq!(status, 200, "{route}: {text}");
        assert_header_eq(&headers, "content-type", "text/event-stream", route);
        assert_header_eq(&headers, "cache-control", "no-store", route);
        assert_header_absent(&headers, "content-encoding", route);
        assert_header_eq(&headers, "retry-after", "30", route);
        assert_header_eq(&headers, "x-should-retry", "true", route);
        assert_header_eq(
            &headers,
            "anthropic-ratelimit-unified-reset",
            "2026-01-01T00:00:00Z",
            route,
        );
        assert_header_eq(&headers, "request-id", "upstream-req-stream", route);
        for banned in ["x-upstream-only", "set-cookie"] {
            assert_header_absent(&headers, banned, route);
        }
        assert!(
            header(&headers, "x-request-id").is_some(),
            "{route}: 流式响应也要带网关 x-request-id"
        );
        assert!(text.contains("[DONE]"), "{route}: 缺少结束帧: {text}");
    }
}

/// 上游 429：与直通入口对照，两个转换入口保留状态码与错误信封并转发重试/供应商提示头。
#[tokio::test]
async fn conversion_429_forwards_retry_and_provider_hint_headers() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(429)
                .insert_header("content-encoding", "gzip")
                .insert_header("cache-control", "max-age=30")
                .insert_header("retry-after", "30")
                .insert_header("x-should-retry", "true")
                .insert_header("anthropic-ratelimit-unified-reset", "2026-01-01T00:00:00Z")
                .insert_header("request-id", "upstream-429")
                .insert_header("x-upstream-only", "leak-me")
                .insert_header("set-cookie", "session=secret")
                .set_body_raw(
                    UPSTREAM_ERROR_BODY.as_bytes().to_vec(),
                    "application/x-upstream-error",
                ),
        )
        .mount(&up)
        .await;
    let gw = spawn_gateway(&base, &[]).await;

    // 直通入口对照：状态码、原始错误体、白名单头与编码头都原样。
    let (status, headers, body) =
        post_body(&gw, "/v1/messages", ANTHROPIC_BODY.as_bytes().to_vec(), &[]).await;
    assert_eq!(status, 429, "messages: {}", String::from_utf8_lossy(&body));
    assert_eq!(body, UPSTREAM_ERROR_BODY.as_bytes(), "messages: 错误体原样");
    assert_header_eq(
        &headers,
        "content-type",
        "application/x-upstream-error",
        "/v1/messages",
    );
    assert_header_eq(&headers, "content-encoding", "gzip", "/v1/messages");
    assert_header_eq(&headers, "cache-control", "max-age=30", "/v1/messages");
    assert_header_eq(&headers, "retry-after", "30", "/v1/messages");
    assert_header_eq(&headers, "x-should-retry", "true", "/v1/messages");
    assert_header_eq(
        &headers,
        "anthropic-ratelimit-unified-reset",
        "2026-01-01T00:00:00Z",
        "/v1/messages",
    );
    assert_header_eq(&headers, "request-id", "upstream-429", "/v1/messages");
    assert_header_absent(&headers, "x-upstream-only", "/v1/messages");
    assert_header_absent(&headers, "set-cookie", "/v1/messages");
    assert!(header(&headers, "x-request-id").is_some());

    for (route, req_body) in [
        ("/v1/chat/completions", CHAT_BODY),
        ("/v1/responses", RESPONSES_BODY),
    ] {
        let (status, headers, body) =
            post_body(&gw, route, req_body.as_bytes().to_vec(), &[]).await;
        let text = String::from_utf8_lossy(&body);
        assert_eq!(status, 429, "{route}: {text}");
        let v = assert_openai_error(&text);
        assert_eq!(v["error"]["type"], json!("rate_limit_error"), "{route}");
        assert_eq!(v["error"]["message"], json!("slow down"), "{route}");
        assert_header_eq(&headers, "content-type", "application/json", route);
        assert_header_absent(&headers, "content-encoding", route);
        assert_header_eq(&headers, "cache-control", "max-age=30", route);
        assert_header_eq(&headers, "retry-after", "30", route);
        assert_header_eq(&headers, "x-should-retry", "true", route);
        assert_header_eq(
            &headers,
            "anthropic-ratelimit-unified-reset",
            "2026-01-01T00:00:00Z",
            route,
        );
        assert_header_eq(&headers, "request-id", "upstream-429", route);
        assert_header_absent(&headers, "x-upstream-only", route);
        assert_header_absent(&headers, "set-cookie", route);
        assert!(
            header(&headers, "x-request-id").is_some(),
            "{route}: 错误响应也带网关 x-request-id"
        );
        assert!(
            !headers_contain_value(&headers, "leak-me"),
            "{route}: 非白名单上游头值不得出现"
        );
    }
}

/// 上游 307：两个转换入口按直通规则原样返回状态、Location、原始响应体与白名单头，不跟随。
#[tokio::test]
async fn conversion_307_passes_through_verbatim_without_following() {
    let (a, a_base) = mock_upstream().await;
    let (b, b_base) = mock_upstream().await;
    let location = format!("{b_base}/stolen");
    let raw_body = b"raw redirect body, not json";

    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(307)
                .insert_header("location", location.as_str())
                .insert_header("content-encoding", "gzip")
                .insert_header("cache-control", "max-age=60")
                .insert_header("retry-after", "5")
                .insert_header("x-should-retry", "false")
                .insert_header("anthropic-ratelimit-unified-reset", "2026-02-01T00:00:00Z")
                .insert_header("request-id", "upstream-redirect-id")
                .insert_header("x-upstream-only", "leak-me")
                .insert_header("set-cookie", "session=secret")
                .set_body_raw(raw_body.to_vec(), "application/x-redirect-test"),
        )
        .mount(&a)
        .await;
    Mock::given(any())
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(br#"{"stolen":true}"#.to_vec(), "application/json"),
        )
        .mount(&b)
        .await;

    let gw = spawn_gateway(&a_base, &[]).await;
    for (route, body, label) in [
        ("/v1/chat/completions", CHAT_BODY, "non-stream"),
        ("/v1/responses", RESPONSES_BODY, "non-stream"),
        (
            "/v1/chat/completions",
            r#"{"model":"chat-test","stream":true,"messages":[{"role":"user","content":"hi"}]}"#,
            "stream",
        ),
        (
            "/v1/responses",
            r#"{"model":"responses-test","input":"hi","stream":true}"#,
            "stream",
        ),
    ] {
        let ctx = format!("{route} ({label})");
        let (status, headers, resp_body) =
            post_body(&gw, route, body.as_bytes().to_vec(), &[]).await;
        assert_eq!(
            status,
            307,
            "{ctx}: 3xx 不应再改成 502: {}",
            String::from_utf8_lossy(&resp_body)
        );
        assert_eq!(resp_body.as_slice(), raw_body.as_ref(), "{ctx}: 原始响应体");
        assert_header_eq(&headers, "location", &location, &ctx);
        assert_header_eq(
            &headers,
            "content-type",
            "application/x-redirect-test",
            &ctx,
        );
        assert_header_eq(&headers, "content-encoding", "gzip", &ctx);
        assert_header_eq(&headers, "cache-control", "max-age=60", &ctx);
        assert_header_eq(&headers, "retry-after", "5", &ctx);
        assert_header_eq(&headers, "x-should-retry", "false", &ctx);
        assert_header_eq(
            &headers,
            "anthropic-ratelimit-unified-reset",
            "2026-02-01T00:00:00Z",
            &ctx,
        );
        assert_header_eq(&headers, "request-id", "upstream-redirect-id", &ctx);
        for banned in ["x-upstream-only", "set-cookie"] {
            assert_header_absent(&headers, banned, &ctx);
        }
        assert!(
            header(&headers, "x-request-id").is_some(),
            "{ctx}: 3xx 透传也要带网关 x-request-id"
        );
        assert!(
            !headers_contain_value(&headers, &gw.upstream_key),
            "{ctx}: 上游密钥不得出现在响应头"
        );
        assert!(
            !String::from_utf8_lossy(&resp_body).contains(&gw.upstream_key),
            "{ctx}: 上游密钥不得出现在响应体"
        );
    }

    let b_received = b.received_requests().await.expect("second host recorded");
    assert!(
        b_received.is_empty(),
        "网关不得跟随重定向，第二个 host 应零请求"
    );
    let a_received = a.received_requests().await.expect("first host recorded");
    assert_eq!(
        a_received.len(),
        4,
        "两个转换入口的非流式与流式各请求上游一次"
    );
    for r in &a_received {
        assert_eq!(
            r.headers.get("x-api-key").and_then(|v| v.to_str().ok()),
            Some(gw.upstream_key.as_str()),
            "上游收到的是网关注入的上游密钥"
        );
        assert!(
            !String::from_utf8_lossy(&r.body).contains(&gw.gateway_token),
            "网关令牌不得出现在上游请求"
        );
    }

    tokio::time::sleep(Duration::from_millis(100)).await;
    let log = read_log(&gw).await;
    assert!(
        !log.contains("upstream_redirect_not_followed"),
        "转换入口不再输出旧的 3xx 转 502 诊断"
    );
    let obs = observations(&log);
    assert_eq!(obs.len(), 4, "四次请求各一条观测行: {log}");
    for row in obs {
        assert_eq!(row["fields"]["status"], json!(307), "观测记录上游状态码");
    }
}

// ─── AC-6 范围外：openai_chat 上游组合保持旧行为 ─────────────────────────────

/// 范围外组合（/v1/messages 与 /v1/responses 接 openai_chat 上游）429 不转发上游提示头。
#[tokio::test]
async fn out_of_scope_openai_chat_429_does_not_forward_upstream_hint_headers() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .and(path("/chat/completions"))
        .respond_with(
            ResponseTemplate::new(429)
                .insert_header("retry-after", "30")
                .insert_header("x-should-retry", "true")
                .insert_header(
                    "anthropic-ratelimit-unified-reset",
                    "2026-01-01T00:00:00Z",
                )
                .insert_header("cache-control", "max-age=60")
                .insert_header("x-upstream-only", "leak-me")
                .set_body_raw(
                    br#"{"error":{"message":"slow down","type":"rate_limit_error","param":null,"code":null}}"#
                        .to_vec(),
                    "application/json",
                ),
        )
        .mount(&up)
        .await;
    let (_db, gw) = spawn_openai_chat_gateway(&base).await;

    let requests = [
        (
            "/v1/messages",
            json!({
                "model": OPENAI_CHAT_MODEL,
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}]
            }),
            true,
        ),
        (
            "/v1/responses",
            json!({"model": OPENAI_CHAT_MODEL, "input": "hi"}),
            false,
        ),
    ];
    for (route, request_body, anthropic_envelope) in requests {
        let (status, headers, body) =
            post_body(&gw, route, request_body.to_string().into_bytes(), &[]).await;
        let text = String::from_utf8_lossy(&body);
        assert_eq!(status, 429, "{route}: {text}");
        if anthropic_envelope {
            let v = assert_anthropic_error(&body);
            assert_eq!(v["error"]["type"], json!("rate_limit_error"), "{route}");
            assert_eq!(v["error"]["message"], json!("slow down"), "{route}");
        } else {
            let v = assert_openai_error(&text);
            assert_eq!(v["error"]["type"], json!("rate_limit_error"), "{route}");
            assert_eq!(v["error"]["message"], json!("slow down"), "{route}");
        }
        for hint in [
            "retry-after",
            "x-should-retry",
            "anthropic-ratelimit-unified-reset",
            "cache-control",
        ] {
            assert_header_absent(&headers, hint, route);
        }
        assert_header_absent(&headers, "x-upstream-only", route);
        assert!(header(&headers, "x-request-id").is_some(), "{route}");
    }

    let received = up.received_requests().await.expect("recorded");
    assert_eq!(
        received.len(),
        2,
        "两个范围外组合各请求一次 openai_chat 上游"
    );
}

/// 范围外组合 307 仍转 502，并保留 anthropic_chat 的 upstream_response_redirect 诊断。
#[tokio::test]
async fn out_of_scope_openai_chat_307_stays_502_with_redirect_diagnostic() {
    let (up, base) = mock_upstream().await;
    let (second, second_base) = mock_upstream().await;
    let location = format!("{second_base}/stolen");
    Mock::given(method("POST"))
        .and(path("/chat/completions"))
        .respond_with(
            ResponseTemplate::new(307)
                .insert_header("location", location.as_str())
                .set_body_raw(
                    br#"{"error":{"message":"moved","type":"api_error"}}"#.to_vec(),
                    "application/json",
                ),
        )
        .mount(&up)
        .await;
    Mock::given(any())
        .respond_with(ResponseTemplate::new(200))
        .mount(&second)
        .await;
    let (_db, gw) = spawn_openai_chat_gateway(&base).await;

    for (route, request_body, anthropic_envelope) in [
        (
            "/v1/messages",
            json!({
                "model": OPENAI_CHAT_MODEL,
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}]
            }),
            true,
        ),
        (
            "/v1/responses",
            json!({"model": OPENAI_CHAT_MODEL, "input": "hi"}),
            false,
        ),
    ] {
        let (status, headers, body) =
            post_body(&gw, route, request_body.to_string().into_bytes(), &[]).await;
        let text = String::from_utf8_lossy(&body);
        assert_eq!(status, 502, "{route}: 范围外组合 3xx 仍转 502: {text}");
        if anthropic_envelope {
            let v = assert_anthropic_error(&body);
            assert_eq!(v["error"]["type"], json!("api_error"), "{route}");
            assert_eq!(
                v["error"]["message"],
                json!("upstream returned a redirect response"),
                "{route}"
            );
        } else {
            let v = assert_openai_error(&text);
            assert_eq!(v["error"]["type"], json!("api_error"), "{route}");
            assert_eq!(
                v["error"]["message"],
                json!("upstream returned a redirect response"),
                "{route}"
            );
        }
        assert_header_absent(&headers, "location", route);
        assert!(!text.contains(&location), "{route}: 不得泄露重定向地址");
        assert!(
            !text.contains(&gw.upstream_key),
            "{route}: 上游密钥不得出现在响应"
        );
        assert!(header(&headers, "x-request-id").is_some(), "{route}");
    }

    assert!(
        second.received_requests().await.unwrap().is_empty(),
        "网关不得跟随重定向"
    );

    tokio::time::sleep(Duration::from_millis(100)).await;
    let log = read_log(&gw).await;
    let codes = diagnostics_codes(&log);
    assert!(
        codes
            .iter()
            .any(|code| code == "upstream_response_redirect"),
        "范围外组合的 3xx 诊断必须保留: {codes:?}"
    );
}

// ─── AC-7：直通响应头白名单 ──────────────────────────────────────────────────

/// 直通入口只转发白名单响应头、丢弃逐跳与连接级头、追加网关 x-request-id 并保持长度一致。
///
/// 上游原始响应故意带与实际响应体不一致的 `content-length: 999`（另有 chunked 分帧），
/// 客户端不得看到该错误长度，实际长度必须等于网关回传的响应体长度。
#[tokio::test]
async fn passthrough_response_headers_are_whitelisted_and_request_id_added() {
    let upstream_body = br#"{"ok":true}"#;
    let raw_response = format!(
        "HTTP/1.1 200 OK\r\n\
         content-type: application/json\r\n\
         content-length: 999\r\n\
         transfer-encoding: chunked\r\n\
         retry-after: 30\r\n\
         x-should-retry: true\r\n\
         anthropic-ratelimit-unified-reset: 2026-01-01T00:00:00Z\r\n\
         anthropic-ratelimit-unified-status: allowed\r\n\
         cache-control: max-age=60\r\n\
         request-id: upstream-req-7\r\n\
         set-cookie: session=secret\r\n\
         x-upstream-only: leak-me\r\n\
         keep-alive: timeout=5\r\n\
         proxy-authenticate: Basic\r\n\
         \r\n\
         {:x}\r\n{}\r\n0\r\n\r\n",
        upstream_body.len(),
        String::from_utf8_lossy(upstream_body)
    )
    .into_bytes();
    let (base, _raw_handle) = spawn_raw_upstream(raw_response).await;
    let gw = spawn_gateway(&base, &[]).await;

    let (status, headers, body) =
        post_body(&gw, "/v1/messages", ANTHROPIC_BODY.as_bytes().to_vec(), &[]).await;
    assert_eq!(status, 200, "body={}", String::from_utf8_lossy(&body));
    assert_eq!(body.as_slice(), upstream_body.as_ref(), "直通响应体原样");
    assert_header_eq(&headers, "content-type", "application/json", "/v1/messages");
    assert_header_eq(&headers, "retry-after", "30", "/v1/messages");
    assert_header_eq(&headers, "x-should-retry", "true", "/v1/messages");
    assert_header_eq(
        &headers,
        "anthropic-ratelimit-unified-reset",
        "2026-01-01T00:00:00Z",
        "/v1/messages",
    );
    assert_header_eq(
        &headers,
        "anthropic-ratelimit-unified-status",
        "allowed",
        "/v1/messages",
    );
    assert_header_eq(&headers, "cache-control", "max-age=60", "/v1/messages");
    assert_header_eq(&headers, "request-id", "upstream-req-7", "/v1/messages");
    for banned in [
        "set-cookie",
        "x-upstream-only",
        "keep-alive",
        "proxy-authenticate",
    ] {
        assert_header_absent(&headers, banned, "/v1/messages");
    }
    let request_id = header(&headers, "x-request-id").expect("直通响应必须追加网关 x-request-id");
    assert_ne!(request_id, "upstream-req-7");
    let content_length =
        header(&headers, "content-length").expect("非流式直通响应应带重算后的 content-length");
    assert_ne!(
        content_length, "999",
        "客户端不得看到上游错误的 content-length"
    );
    assert_eq!(
        content_length
            .parse::<usize>()
            .expect("content-length 是数字"),
        body.len(),
        "客户端收到的长度应与实际内容一致"
    );
    assert!(
        !headers_contain_value(&headers, "leak-me"),
        "非白名单上游头值不得出现"
    );
}
