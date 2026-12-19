//! L5 出站 + L6 传输：上游请求构造、ClientProfile、发送、/v1/messages 接线。
//!
//! 四件事（T013/T014/T015）：
//! 1. **URL**：endpoint 已由 Config 拼好，这里只追加客户端原始 query。禁止 Url::join。
//! 2. **头**：剥 hop-by-hop / 凭证 / 压缩相关，注入 x-api-key，强制 Accept-Encoding: identity。
//!    解压过的 body 必须同时剥 Content-Encoding（WP02 review 的 CROSS-WP 发现）。
//! 3. **客户端**：base_builder（关解压是底座）+ ClientProfile（只管重定向），对齐 cc-switch。
//! 4. **接线**：auth → 读 body → 解压 → 构造 → 发送。顺序是契约：401 不读 body，413 不碰上游。
//!
//! 不解析、不改写 body。拿到上游响应头之后的事（分流、流式）归 WP04 forward.rs。

use std::time::Duration;

use axum::{
    body::Bytes,
    http::{header, HeaderMap, HeaderName, HeaderValue, StatusCode},
    response::{IntoResponse, Response},
};

use crate::secret::SecretString;
use crate::{
    auth::with_request_id,
    config::{ClientProfile, UpstreamTiming},
    edge,
};

/// 契约「网关无法连接上游」响应体。
pub const UPSTREAM_UNREACHABLE_BODY: &str =
    r#"{"type":"error","error":{"type":"api_error","message":"upstream unreachable"}}"#;

// ─── T013: URL ────────────────────────────────────────────────────────────────

/// 上游完整 URL = Config 拼好的 endpoint + 客户端原始 query。
///
/// 只做字符串拼接。**禁止** Url::join / set_path——基址无尾斜杠时 join 会丢掉 anthropic 段
/// （对抗审查 #4）。query 原样追加，不解析不重排。
pub fn upstream_url(endpoint: &str, client_query: &str) -> String {
    if client_query.is_empty() {
        endpoint.to_string()
    } else {
        format!("{endpoint}?{client_query}")
    }
}

// ─── T013: Headers ────────────────────────────────────────────────────────────

/// 客户端头 → 上游头。
///
/// - 复制所有 **不在** STRIP_REQUEST / hop-by-hop 清单里的头（保留多值与原始字节）。
/// - **若 body 已被解压**，跳过 Content-Encoding：否则上游收到「标着 gzip 的明文」→ 400。
///   STRIP_REQUEST（WP01 冻结）不含它，因为只有解压发生时才该剥——所以在调用点决定。
/// - 注入 x-api-key（上游凭证）；注入 Accept-Encoding: identity（C-008）。
/// - 不设 Host（reqwest 按 URL 生成）；不设 Content-Length（reqwest 按 body 重算）。
pub fn build_upstream_headers(
    client_headers: &HeaderMap,
    api_key: &SecretString,
    body_was_decoded: bool,
) -> HeaderMap {
    let mut out = HeaderMap::with_capacity(client_headers.len() + 2);
    for (name, value) in client_headers.iter() {
        if edge::should_strip_request_header(name) {
            continue;
        }
        if body_was_decoded && name == header::CONTENT_ENCODING {
            continue;
        }
        // from_bytes 保留原始字节，不经 to_str（避免 UTF-8 校验失败）。
        if let Ok(v) = HeaderValue::from_bytes(value.as_bytes()) {
            out.append(name, v);
        }
    }
    out.insert(
        HeaderName::from_static("x-api-key"),
        HeaderValue::from_str(api_key.expose()).expect("api key is a valid header value"),
    );
    out.insert(
        header::ACCEPT_ENCODING,
        HeaderValue::from_static("identity"),
    );
    out
}

// ─── T014: ClientProfile + build_client ───────────────────────────────────────

/// 所有出站客户端共用的底座。解压**永远**关闭：
/// - 透传场景下网关不碰内容，zip 原样过去由客户端自己拆；
/// - reqwest 自动解压会悄悄改写 body 并删掉 content-encoding，破坏「字节原样」。
///
/// 即使 default-features = false 也显式写出：防有人日后开了 gzip feature。
/// 依据：cc-switch http_client.rs:259-270 base_builder()；LiteLLM pool.rs ClientVariant::Undecoded。
fn base_builder(connect_timeout: Duration) -> reqwest::ClientBuilder {
    reqwest::Client::builder()
        .no_gzip()
        .no_brotli()
        .no_deflate()
        .no_zstd()
        // 连接建立超时也是底座：所有出站客户端都需要，不归 ClientProfile 管（FR-001）。
        .connect_timeout(connect_timeout)
}

/// ClientProfile 只决定重定向策略（A2 处置：解压关闭是底座，不归枚举管）。
///
/// NoRedirect = Policy::none()。为什么必须是独立 variant：reqwest 0.13.5 跨域重定向的清敏
/// 列表只有 Authorization / Cookie，**不含 x-api-key**（对抗审查 #1，cc-switch http_client.rs:339
/// 注释原文）。Provider / Undecoded 在本 spike 不使用，走 base_builder（跟随有限次重定向）。
pub fn build_client(
    profile: ClientProfile,
    connect_timeout: Duration,
) -> reqwest::Result<reqwest::Client> {
    let builder = match profile {
        ClientProfile::NoRedirect | ClientProfile::Direct => {
            base_builder(connect_timeout).redirect(reqwest::redirect::Policy::none())
        }
        ClientProfile::Provider | ClientProfile::Undecoded => base_builder(connect_timeout),
    };
    builder.build()
}

// ─── T013: send + UpstreamError ───────────────────────────────────────────────

/// 没拿到上游响应头（DNS / TCP / TLS / 连接超时）。
///
/// **不保留 e.to_string()**——它可能含 URL / DNS 名。只保留一个类别标签供日志。
#[derive(Debug, PartialEq, Eq)]
pub struct UpstreamError {
    pub kind: &'static str,
}

impl UpstreamError {
    /// reqwest 错误 → 类别标签。顺序有讲究：先判更具体的。
    pub fn from_reqwest(e: &reqwest::Error) -> Self {
        let kind = if e.is_connect() {
            "connect"
        } else if e.is_timeout() {
            "timeout"
        } else if e.is_request() {
            "request"
        } else if e.is_body() {
            "body"
        } else if e.is_decode() {
            "decode"
        } else if e.is_redirect() {
            "redirect"
        } else {
            "other"
        };
        Self { kind }
    }

    pub fn into_response_with_id(self, request_id: &str) -> Response {
        let resp = (
            StatusCode::BAD_GATEWAY,
            [(header::CONTENT_TYPE, "application/json")],
            UPSTREAM_UNREACHABLE_BODY,
        )
            .into_response();
        with_request_id(resp, request_id)
    }
}

/// 发送，带响应头超时与有限重试。Err 只在「没拿到响应头」时发生（T015 第 6 条）。
///
/// 两条硬约束（FR-002 / FR-004）：
/// - 超时用 `tokio::time::timeout` **只包到拿到响应头**，绝不用 reqwest 的 `.timeout()`——
///   后者连 body 一起限，会误杀长流式响应与长非流式响应。body / SSE 流阶段不设超时。
/// - **拿到 `Ok(Ok(resp))` 立即返回**：此后（含 4xx/5xx、流式中断、body 读取失败）绝不重试，
///   否则客户端可能收到两段不同的回答。
///
/// 请求体已被完整收集为 `Bytes`，克隆即可重发，不涉及流式请求体重放。
pub async fn send(
    client: &reqwest::Client,
    url: &str,
    headers: HeaderMap,
    body: Bytes,
    timing: &UpstreamTiming,
    attempts: &mut Vec<crate::usage::AttemptRecord>,
) -> Result<reqwest::Response, UpstreamError> {
    let mut last_err = UpstreamError { kind: "connect" };
    for attempt in 0..=timing.max_retries {
        if attempt > 0 {
            // 固定间隔（v1 不做指数退避与抖动）。
            tokio::time::sleep(Duration::from_millis(200)).await;
        }
        let outcome = tokio::time::timeout(
            timing.headers_timeout,
            client
                .post(url)
                .headers(headers.clone())
                .body(body.clone())
                .send(),
        )
        .await;
        match outcome {
            Ok(Ok(resp)) => {
                attempts.push(crate::usage::AttemptRecord {
                    index: attempt,
                    outcome: "served".to_string(),
                });
                return Ok(resp);
            }
            Ok(Err(e)) => last_err = UpstreamError::from_reqwest(&e),
            Err(_elapsed) => {
                last_err = UpstreamError { kind: "timeout" };
            }
        }
        // 每次失败都记一张小票；attempts 不单独生成 UsageFact。
        attempts.push(crate::usage::AttemptRecord {
            index: attempt,
            outcome: last_err.kind.to_string(),
        });
    }
    Err(last_err)
}

#[cfg(test)]
mod tests {
    use super::*;

    // ─── T013: URL ───
    #[test]
    fn url_appends_query_verbatim() {
        let ep = "https://api.deepseek.com/anthropic/v1/messages";
        assert_eq!(upstream_url(ep, ""), ep);
        assert_eq!(
            upstream_url(ep, "beta=true&x=1"),
            format!("{ep}?beta=true&x=1")
        );
        // query 不被重排或编码
        assert_eq!(upstream_url(ep, "b=2&a=1"), format!("{ep}?b=2&a=1"));
    }

    // ─── T013: headers ───
    fn key() -> SecretString {
        SecretString::from_str_for_test("sk-upstream-key")
    }

    fn client_headers(pairs: &[(&'static str, &str)]) -> HeaderMap {
        let mut h = HeaderMap::new();
        for (k, v) in pairs {
            h.append(
                HeaderName::from_static(k),
                HeaderValue::from_str(v).unwrap(),
            );
        }
        h
    }

    #[test]
    fn headers_strip_credentials_and_hop_by_hop() {
        let h = client_headers(&[
            ("authorization", "Bearer client-secret"),
            ("x-api-key", "client-key"),
            ("host", "127.0.0.1:8080"),
            ("content-length", "123"),
            ("connection", "keep-alive"),
            ("anthropic-version", "2023-06-01"),
        ]);
        let out = build_upstream_headers(&h, &key(), false);
        assert!(out.get("authorization").is_none());
        assert!(out.get("x-api-key").unwrap() == "sk-upstream-key"); // 注入的是上游 key，不是客户端的
        assert!(out.get("host").is_none());
        assert!(out.get("content-length").is_none());
        assert!(out.get("connection").is_none());
        assert_eq!(out.get("anthropic-version").unwrap(), "2023-06-01");
    }

    #[test]
    fn headers_force_identity_encoding() {
        let h = client_headers(&[("accept-encoding", "gzip, br")]);
        let out = build_upstream_headers(&h, &key(), false);
        assert_eq!(out.get("accept-encoding").unwrap(), "identity");
        // 只有一个 accept-encoding（客户端的被剥，注入的在）
        assert_eq!(out.get_all("accept-encoding").iter().count(), 1);
    }

    #[test]
    fn headers_keep_content_encoding_when_not_decoded() {
        let h = client_headers(&[("content-encoding", "identity")]);
        let out = build_upstream_headers(&h, &key(), false);
        assert_eq!(out.get("content-encoding").unwrap(), "identity");
    }

    /// CROSS-WP（WP02 review）：解压后必须剥 content-encoding。
    #[test]
    fn headers_strip_content_encoding_when_body_was_decoded() {
        let h = client_headers(&[("content-encoding", "gzip")]);
        let out = build_upstream_headers(&h, &key(), true);
        assert!(out.get("content-encoding").is_none());
    }

    #[test]
    fn headers_preserve_unknown_headers_and_multi_values() {
        let mut h = client_headers(&[("x-client-custom", "keep-me")]);
        h.append("anthropic-beta", HeaderValue::from_static("a"));
        h.append("anthropic-beta", HeaderValue::from_static("b"));
        let out = build_upstream_headers(&h, &key(), false);
        assert_eq!(out.get("x-client-custom").unwrap(), "keep-me");
        assert_eq!(out.get_all("anthropic-beta").iter().count(), 2);
    }

    // ─── T014: build_client ───
    #[test]
    fn build_client_succeeds_for_every_profile() {
        for p in [
            ClientProfile::NoRedirect,
            ClientProfile::Provider,
            ClientProfile::Undecoded,
            ClientProfile::Direct,
        ] {
            assert!(
                build_client(p, Duration::from_millis(5000)).is_ok(),
                "{p:?}"
            );
        }
    }

    /// 结构断言：no_gzip 出现在 base_builder，不出现在 build_client。
    #[test]
    fn no_decompress_lives_in_base_builder_only() {
        let src = include_str!("upstream.rs");
        let base_start = src.find("fn base_builder").unwrap();
        let base_end = src.find("pub fn build_client").unwrap();
        let build_end = src.find("pub struct UpstreamError").unwrap();
        let base = &src[base_start..base_end];
        let build = &src[base_end..build_end];
        assert_eq!(base.matches(".no_gzip()").count(), 1);
        assert_eq!(base.matches(".no_brotli()").count(), 1);
        assert_eq!(base.matches(".no_deflate()").count(), 1);
        assert_eq!(base.matches(".no_zstd()").count(), 1);
        assert_eq!(
            build.matches(".no_").count(),
            0,
            "build_client must not contain no_*()"
        );
    }

    // ─── UpstreamError ───
    #[test]
    fn upstream_error_response_is_502_with_request_id() {
        let resp = UpstreamError { kind: "connect" }.into_response_with_id("rid");
        assert_eq!(resp.status(), 502);
        assert_eq!(resp.headers().get("x-request-id").unwrap(), "rid");
    }
}
