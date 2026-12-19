//! WP02 边界纯函数的集成测试：从**外部二进制**调用 `pub` API，证明它真的对外可用
//! （`#[cfg(test)]` 单测只证明 crate 内部可用）。关键断言与 `edge.rs` 单测一致，只挑 5 条。
//!
//! 注：`ai-gateway-passthrough` 是 bin crate，没有 lib target；集成测试通过 `#[path]` 直接引入源文件。
//! `main.rs` 已在 WP02 加了 `mod edge; mod body_limit;`，但 bin 的 mod 对外不可见，所以这里仍需 `#[path]`。

#[path = "../src/body_limit.rs"]
#[allow(dead_code)]
// `read_request_body` 的 5 条单测见 `body_limit.rs` `#[cfg(test)]`；本文件只测 `decode_if_needed`
mod body_limit;
#[path = "../src/config.rs"]
#[allow(dead_code)] // `Config::try_from_env` 由 `skeleton.rs` 黑盒覆盖；本文件只测纯函数
mod config;
#[path = "../src/edge.rs"]
#[allow(dead_code)] // bin crate 无 lib target，`#[path]` 引入的 mod 大部分项本文件用不到
mod edge;
#[path = "../src/secret.rs"]
#[allow(dead_code)]
mod secret;

use axum::http::{HeaderMap, HeaderName, HeaderValue};
use edge::{
    must_forward_response_header, response_headers_to_client, router_body_limit,
    should_strip_request_header,
};

fn h(name: &'static str) -> HeaderName {
    HeaderName::from_static(name)
}

/// 1. 请求侧剥离谓词：契约头删，协议头留。
#[test]
fn strip_predicate_via_pub_api() {
    for name in [
        "authorization",
        "x-api-key",
        "host",
        "content-length",
        "accept-encoding",
        "proxy-authorization",
    ] {
        assert!(should_strip_request_header(&h(name)), "{name}");
    }
    for name in [
        "anthropic-version",
        "anthropic-beta",
        "content-type",
        "x-app",
    ] {
        assert!(!should_strip_request_header(&h(name)), "{name}");
    }
}

/// 2. 响应侧白名单：契约头 + `anthropic-*` 透传，其它不透传。
#[test]
fn must_forward_whitelist_via_pub_api() {
    for name in [
        "content-type",
        "retry-after",
        "x-should-retry",
        "anthropic-ratelimit-unified-reset",
    ] {
        assert!(must_forward_response_header(&h(name)), "{name}");
    }
    for name in ["server", "date", "content-length", "set-cookie"] {
        assert!(!must_forward_response_header(&h(name)), "{name}");
    }
}

/// 3. 响应头转换：丢 `content-length` 与 hop-by-hop，加 `x-request-id`。
#[test]
fn response_headers_conversion_via_pub_api() {
    let mut upstream = HeaderMap::new();
    upstream.insert(
        h("content-type"),
        HeaderValue::from_static("application/json"),
    );
    upstream.insert(h("content-length"), HeaderValue::from_static("999"));
    upstream.insert(h("connection"), HeaderValue::from_static("close"));
    upstream.insert(h("retry-after"), HeaderValue::from_static("30"));
    let out = response_headers_to_client(&upstream, "rid-1");
    assert_eq!(out.get("retry-after").unwrap(), "30");
    assert_eq!(out.get("x-request-id").unwrap(), "rid-1");
    assert!(out.get("content-length").is_none());
    assert!(out.get("connection").is_none());
}

/// 4. `router_body_limit` 从 policy 取值，不硬编码。
#[test]
fn router_body_limit_reflects_policy_via_pub_api() {
    let mut p = edge::EdgePolicy::passthrough_default();
    assert!(format!("{:?}", router_body_limit(&p)).contains(&format!("{}", 64 << 20)));
    p.max_request_body = 7;
    assert!(format!("{:?}", router_body_limit(&p)).contains("7"));
}

/// 5. 解压：gzip 在限额内解压、`br` 415。`read_request_body` 的测试见 `body_limit.rs`。
#[test]
fn decode_guard_via_pub_api() {
    use std::io::Write;
    let mut p = edge::EdgePolicy::passthrough_default();
    p.max_decompressed_body = 4096;
    p.max_decompression_ratio = 4;

    // 不可压缩字节：压缩比 ≈ 1，不触发 ratio=4 的守卫
    let plain: Vec<u8> = (0..2000u64)
        .map(|i| (i.wrapping_mul(2654435761) >> 13) as u8)
        .collect();
    let mut enc = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::default());
    enc.write_all(&plain).unwrap();
    let gz = enc.finish().unwrap();

    let mut hdrs = HeaderMap::new();
    hdrs.insert(h("content-encoding"), HeaderValue::from_static("gzip"));
    assert_eq!(
        body_limit::decode_if_needed(&p, &hdrs, bytes::Bytes::from(gz.clone()))
            .unwrap()
            .len(),
        2000
    );

    hdrs.insert(h("content-encoding"), HeaderValue::from_static("br"));
    assert!(matches!(
        body_limit::decode_if_needed(&p, &hdrs, bytes::Bytes::from_static(b"x")),
        Err(body_limit::BodyError::UnsupportedEncoding(_))
    ));
}
