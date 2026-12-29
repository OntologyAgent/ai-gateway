//! L1 入口边界策略的**行为层**（T0 EdgePolicy）。
//!
//! 职责：
//! - 消费 `config.rs` 的边界类型与请求侧谓词（本文件不重复实现）；
//! - 响应侧谓词 `must_forward_response_header`（**白名单**：契约列出的 + `anthropic-*` 前缀）；
//! - `response_headers_to_client`：上游头 → 客户端头，丢弃 `content-length` / hop-by-hop，追加 `x-request-id`；
//! - `router_body_limit`：把 `EdgePolicy::max_request_body` 唯一地映射到 axum `DefaultBodyLimit`。
//!
//! L1 判据：本文件**不认识请求体里的业务字段、不知道上游是谁**（审查时用 `grep -ni` 查三个禁用词，必须为空；本注释刻意不写那三个词）。
//!
//! 为什么放 `edge.rs` 而不是 `config.rs`：`config.rs` 只放数据与纯谓词（WP01 拥有），
//! 本文件放需要 `axum::http` 完整能力的响应侧处理。两者单向依赖：edge → config。

use axum::{
    extract::DefaultBodyLimit,
    http::{HeaderMap, HeaderName},
};

// ─── L1 EdgePolicy / 请求侧剥离谓词 ─────────────────────────────────────────────

/// RFC 7230 §6.1 hop-by-hop 头（小写）。`proxy-*` 族另按前缀匹配。
static HOP_BY_HOP: [HeaderName; 8] = [
    HeaderName::from_static("connection"),
    HeaderName::from_static("keep-alive"),
    HeaderName::from_static("proxy-authenticate"),
    HeaderName::from_static("proxy-authorization"),
    HeaderName::from_static("te"),
    HeaderName::from_static("trailer"),
    HeaderName::from_static("transfer-encoding"),
    HeaderName::from_static("upgrade"),
];

/// 请求侧剥离清单：契约 http.md「删除」列 + `accept-encoding`（对上游强制 identity，C-008）。
///
/// 声明为数组类型的 `static`（取 `&STRIP_REQUEST` 即 `&'static [HeaderName]`）：`http 1.x` 的
/// `HeaderName` 带内部可变性，E0492 不允许 const / 引用型 static 持有其临时值。进程级只读、零分配。
pub static STRIP_REQUEST: [HeaderName; 13] = [
    HeaderName::from_static("authorization"),
    HeaderName::from_static("x-api-key"),
    HeaderName::from_static("host"),
    HeaderName::from_static("content-length"),
    HeaderName::from_static("connection"),
    HeaderName::from_static("keep-alive"),
    HeaderName::from_static("proxy-authenticate"),
    HeaderName::from_static("proxy-authorization"),
    HeaderName::from_static("te"),
    HeaderName::from_static("trailer"),
    HeaderName::from_static("transfer-encoding"),
    HeaderName::from_static("upgrade"),
    HeaderName::from_static("accept-encoding"),
];

/// 契约「必须透传」列的精确名单；`anthropic-*`（含 `anthropic-ratelimit-unified-*`）由 WP02 的前缀谓词补。
pub static MUST_FORWARD_RESPONSE_HEADERS: [HeaderName; 6] = [
    HeaderName::from_static("content-type"),
    HeaderName::from_static("content-encoding"),
    HeaderName::from_static("cache-control"),
    HeaderName::from_static("request-id"),
    HeaderName::from_static("retry-after"),
    HeaderName::from_static("x-should-retry"),
];

/// RFC 7230 §6.1 + `proxy-*` 前缀。纯函数，无 I/O。
pub fn is_hop_by_hop_or_proxy(name: &HeaderName) -> bool {
    HOP_BY_HOP.contains(name) || name.as_str().starts_with("proxy-")
}

/// AiGateway 自有头前缀：三个可选归属覆盖头，以及任何伪造的身份类头。
///
/// **一律前缀剥离**，不只三个已知头——`x-ai-gateway-tenant-id` 这类伪造身份头
/// 同样不得到达上游。归属值只在事件里做 group by，不进上游、不进日志行。
pub const AI_GATEWAY_HEADER_PREFIX: &str = "x-ai-gateway-";

/// WP03 删请求头的唯一入口。精确命中 [`STRIP_REQUEST`]、hop-by-hop/proxy，
/// 或任何 `x-ai-gateway-*` 自有头 → `true`。
pub fn should_strip_request_header(name: &HeaderName) -> bool {
    STRIP_REQUEST.contains(name)
        || is_hop_by_hop_or_proxy(name)
        || name.as_str().starts_with(AI_GATEWAY_HEADER_PREFIX)
}

/// L1 入口 HTTP 边界策略（T0）。启动时从 `Config` 派生，只读；不认识 `model`、不知道 provider 是谁。
#[derive(Debug)]
pub struct EdgePolicy {
    /// 入口请求体上限，覆盖 axum `Bytes` 默认 2 MiB；超过返回 413。
    pub max_request_body: usize,
    /// 解压后再限一次（压缩比攻击）。
    pub max_decompressed_body: usize,
    /// 解压比上限；取值抄 LiteLLM `decompression.rs`。
    pub max_decompression_ratio: u32,
    /// 对上游强制 `Accept-Encoding: identity`。
    pub force_identity_encoding: bool,
    /// = [`STRIP_REQUEST`]。
    pub strip_request_headers: &'static [HeaderName],
    /// 契约「必须透传」列；`anthropic-*` 由 WP02 的谓词补。
    pub must_forward_response_headers: &'static [HeaderName],
}

impl EdgePolicy {
    /// 本 spike 的直通默认值（data-model「EdgePolicy」）。
    pub fn passthrough_default() -> Self {
        Self {
            max_request_body: 64 << 20,
            max_decompressed_body: 50 << 20,
            max_decompression_ratio: 200,
            force_identity_encoding: true,
            strip_request_headers: &STRIP_REQUEST,
            must_forward_response_headers: &MUST_FORWARD_RESPONSE_HEADERS,
        }
    }
}

/// 响应侧 `anthropic-*` 前缀：覆盖 `anthropic-ratelimit-unified-*` 与未来新增的头。
///
/// hop-by-hop 判定统一走本文件的 `is_hop_by_hop_or_proxy`（单一真相源）；
/// `http 1.x` 的 `HeaderName` 带内部可变性（E0492），所以 `STRIP_REQUEST` 用数组 static。
const ANTHROPIC_PREFIX: &str = "anthropic-";

/// 把 `EdgePolicy::max_request_body` 唯一地映射到 axum `DefaultBodyLimit`。
///
/// 为什么要有这个函数：`DefaultBodyLimit` 与 `body_limit::read_request_body` 的 `Limited`
/// 必须用同一个数字，否则会出现「Router 放行 64 MiB 但 collect 在 2 MiB 处截断」的不一致。
/// 唯一构造入口 = 单一来源。
pub fn router_body_limit(policy: &EdgePolicy) -> DefaultBodyLimit {
    DefaultBodyLimit::max(policy.max_request_body)
}

/// 响应头**白名单**谓词。
///
/// 与请求侧（`should_strip_request_header`，黑名单）相反：响应侧按契约「必须透传清单」白名单。
/// 契约没列的头（`server` / `date` / `via` / `set-cookie`）默认不透传。
/// Claude Code 用 `retry-after` / `x-should-retry` / `anthropic-ratelimit-unified-*` 决定重试
/// （对抗审查 #5），所以 `anthropic-*` 用前缀兜底而不是逐个列。
pub fn must_forward_response_header(name: &HeaderName) -> bool {
    MUST_FORWARD_RESPONSE_HEADERS.contains(name) || name.as_str().starts_with(ANTHROPIC_PREFIX)
}

/// 上游响应头 → 客户端响应头。
///
/// - 只复制 `must_forward_response_header` 为真的头（多值头保留全部值）；
/// - 不复制 `content-length`（流式时长度未知；非流式由 hyper 重算）；
/// - 不复制 hop-by-hop（经 `config::is_hop_by_hop_or_proxy`，含 `proxy-*` 前缀）；
/// - 追加 `x-request-id`。
pub fn response_headers_to_client(upstream: &HeaderMap, request_id: &str) -> HeaderMap {
    let mut out = HeaderMap::with_capacity(upstream.len() + 1);
    for (name, value) in upstream.iter() {
        if name == axum::http::header::CONTENT_LENGTH {
            continue;
        }
        // 用 config.rs 的单一谓词（T010 step 3 原文要求），不内联重写。review round 1 LOW。
        if is_hop_by_hop_or_proxy(name) {
            continue;
        }
        if must_forward_response_header(name) {
            out.append(name, value.clone());
        }
    }
    insert_request_id(&mut out, request_id);
    out
}

/// 转换响应的非流式响应头：入口协议 `content-type: application/json`。
///
/// 响应体由网关重新编码，上游 `content-type` / `content-encoding` 不透传；其余白名单头
/// 按上游原值转发（上游没有 `cache-control` 就不写），并追加网关 `x-request-id`。
pub fn conversion_json_response_headers(upstream: &HeaderMap, request_id: &str) -> HeaderMap {
    conversion_response_headers(upstream, request_id, false)
}

/// 转换响应的流式响应头：入口协议 `content-type: text/event-stream`，`cache-control: no-store`
/// 固定不被上游覆盖；其余白名单头按上游原值转发，并追加网关 `x-request-id`。
pub fn conversion_stream_response_headers(upstream: &HeaderMap, request_id: &str) -> HeaderMap {
    conversion_response_headers(upstream, request_id, true)
}

fn conversion_response_headers(upstream: &HeaderMap, request_id: &str, stream: bool) -> HeaderMap {
    // 白名单、逐跳与 `content-length` 过滤复用直通规则；转换响应体重编码后只改写
    // `content-type` / `content-encoding`，流式再固定 `cache-control: no-store`。
    let mut out = response_headers_to_client(upstream, request_id);
    out.remove(axum::http::header::CONTENT_ENCODING);
    if stream {
        out.remove(axum::http::header::CACHE_CONTROL);
        out.insert(
            axum::http::header::CACHE_CONTROL,
            axum::http::HeaderValue::from_static("no-store"),
        );
    }
    out.insert(
        axum::http::header::CONTENT_TYPE,
        axum::http::HeaderValue::from_static(if stream {
            "text/event-stream"
        } else {
            "application/json"
        }),
    );
    out
}

/// 3xx 原样透传响应头：白名单规则 + 逐值复制上游 `Location` + 追加网关 `x-request-id`。
///
/// 与直通入口 `forward::relay` 共用同一份构造；网关自身不跟随重定向。
pub fn redirect_response_headers_to_client(upstream: &HeaderMap, request_id: &str) -> HeaderMap {
    let mut out = response_headers_to_client(upstream, request_id);
    for value in upstream.get_all(axum::http::header::LOCATION) {
        if let Ok(value) = axum::http::HeaderValue::from_bytes(value.as_bytes()) {
            out.append(axum::http::header::LOCATION, value);
        }
    }
    out
}

fn insert_request_id(out: &mut HeaderMap, request_id: &str) {
    out.insert(
        axum::http::header::HeaderName::from_static("x-request-id"),
        axum::http::HeaderValue::from_str(request_id).expect("request_id is a valid header value"),
    );
}

#[cfg(test)]
mod tests {
    use super::STRIP_REQUEST;
    use super::*;
    use axum::http::HeaderValue;

    fn h(name: &'static str) -> HeaderName {
        HeaderName::from_static(name)
    }

    /// 契约 `http.md`「删除」列 + `accept-encoding`，逐个断言（T011）。
    #[test]
    fn strip_request_headers_contains_every_contract_header() {
        let strip = STRIP_REQUEST.iter().map(|n| n.as_str()).collect::<Vec<_>>();
        for required in [
            "authorization",
            "x-api-key",
            "host",
            "content-length",
            "connection",
            "transfer-encoding",
            "keep-alive",
            "te",
            "trailer",
            "upgrade",
            "accept-encoding",
        ] {
            assert!(
                strip.contains(&required),
                "{required} missing from STRIP_REQUEST"
            );
        }
    }

    #[test]
    fn should_strip_request_header_predicate() {
        for name in ["proxy-authorization", "proxy-connection"] {
            assert!(
                should_strip_request_header(&h(name)),
                "{name} must be stripped"
            );
        }
        for name in [
            "anthropic-version",
            "anthropic-beta",
            "content-type",
            "accept",
            "user-agent",
            "x-app",
        ] {
            assert!(
                !should_strip_request_header(&h(name)),
                "{name} must be forwarded"
            );
        }
    }

    #[test]
    fn must_forward_response_header_is_whitelist() {
        for name in [
            "content-type",
            "content-encoding",
            "cache-control",
            "request-id",
            "retry-after",
            "x-should-retry",
            "anthropic-ratelimit-unified-status",
            "anthropic-ratelimit-unified-reset",
            "anthropic-anything-new",
        ] {
            assert!(
                must_forward_response_header(&h(name)),
                "{name} must be forwarded"
            );
        }
        for name in [
            "server",
            "date",
            "via",
            "content-length",
            "connection",
            "set-cookie",
        ] {
            assert!(
                !must_forward_response_header(&h(name)),
                "{name} must NOT be forwarded"
            );
        }
    }

    #[test]
    fn response_headers_to_client_drops_length_and_hop_by_hop_adds_request_id() {
        let mut upstream = HeaderMap::new();
        upstream.insert(
            h("content-type"),
            HeaderValue::from_static("text/event-stream"),
        );
        upstream.insert(h("content-length"), HeaderValue::from_static("123"));
        upstream.insert(h("connection"), HeaderValue::from_static("keep-alive"));
        upstream.insert(h("retry-after"), HeaderValue::from_static("30"));
        upstream.insert(h("x-should-retry"), HeaderValue::from_static("true"));
        upstream.insert(
            h("anthropic-ratelimit-unified-status"),
            HeaderValue::from_static("allowed"),
        );
        upstream.insert(h("server"), HeaderValue::from_static("nginx"));

        let out = response_headers_to_client(&upstream, "req-123");
        assert_eq!(out.get("content-type").unwrap(), "text/event-stream");
        assert_eq!(out.get("retry-after").unwrap(), "30");
        assert_eq!(out.get("x-should-retry").unwrap(), "true");
        assert_eq!(
            out.get("anthropic-ratelimit-unified-status").unwrap(),
            "allowed"
        );
        assert_eq!(out.get("x-request-id").unwrap(), "req-123");
        assert!(
            out.get("content-length").is_none(),
            "content-length must be dropped"
        );
        assert!(
            out.get("connection").is_none(),
            "hop-by-hop must be dropped"
        );
        assert!(
            out.get("server").is_none(),
            "non-whitelisted header must be dropped"
        );
    }

    #[test]
    fn response_headers_to_client_keeps_multi_valued_headers() {
        let mut upstream = HeaderMap::new();
        upstream.append(
            h("anthropic-ratelimit-unified-status"),
            HeaderValue::from_static("allowed"),
        );
        upstream.append(
            h("anthropic-ratelimit-unified-status"),
            HeaderValue::from_static("allowed"),
        );
        let out = response_headers_to_client(&upstream, "r");
        assert_eq!(
            out.get_all("anthropic-ratelimit-unified-status")
                .iter()
                .count(),
            2
        );
    }

    #[test]
    fn response_headers_to_client_with_empty_upstream_only_has_request_id() {
        let out = response_headers_to_client(&HeaderMap::new(), "only");
        assert_eq!(out.len(), 1);
        assert_eq!(out.get("x-request-id").unwrap(), "only");
    }

    #[test]
    fn router_body_limit_uses_policy_value() {
        let mut policy = EdgePolicy::passthrough_default();
        policy.max_request_body = 1024;
        // DefaultBodyLimit 不暴露数值；用 Debug 输出核对
        let dbg = format!("{:?}", router_body_limit(&policy));
        assert!(dbg.contains("1024"), "{dbg}");
    }

    // 自检说明：真正会在「从 STRIP_REQUEST 删掉 accept-encoding」时失败的是
    // `strip_request_headers_contains_every_contract_header`（上面），不是指针相等。
    // 指针相等由 WP01 的 `edge_policy_passthrough_defaults` 断言，这里不再重复。

    #[test]
    fn all_ai_gateway_headers_are_stripped() {
        for name in [
            "x-ai-gateway-project-id",
            "x-ai-gateway-application-id",
            "x-ai-gateway-tool-id",
            "x-ai-gateway-tenant-id",
            "x-ai-gateway-org-id",
            "x-ai-gateway-anything-else",
        ] {
            assert!(
                should_strip_request_header(&HeaderName::from_static(name)),
                "{name} 必须被剥离"
            );
        }
    }
    #[test]
    fn protocol_headers_still_forward() {
        for name in [
            "anthropic-version",
            "anthropic-beta",
            "content-type",
            "user-agent",
        ] {
            assert!(
                !should_strip_request_header(&HeaderName::from_static(name)),
                "{name} 不得被误剥离"
            );
        }
    }
    /// WP03 删请求头行为的契约测试（T004）。
    #[test]
    fn should_strip_request_header_contract() {
        for name in [
            "authorization",
            "x-api-key",
            "proxy-authorization",
            "connection",
            "host",
            "content-length",
            "accept-encoding",
            "transfer-encoding",
            "keep-alive",
            "te",
            "trailer",
            "upgrade",
            "proxy-connection",
        ] {
            assert!(
                should_strip_request_header(&HeaderName::from_static(name)),
                "{name} must be stripped"
            );
        }
        for name in [
            "anthropic-version",
            "anthropic-beta",
            "content-type",
            "x-client-custom",
            "accept",
            "user-agent",
        ] {
            assert!(
                !should_strip_request_header(&HeaderName::from_static(name)),
                "{name} must be forwarded"
            );
        }
        assert!(is_hop_by_hop_or_proxy(&HeaderName::from_static(
            "proxy-custom"
        )));
        assert!(!is_hop_by_hop_or_proxy(&HeaderName::from_static("proxy")));
    }

    #[test]
    fn conversion_json_headers_forward_whitelist_and_rewrite_content_headers() {
        let mut upstream = HeaderMap::new();
        upstream.insert(h("content-type"), HeaderValue::from_static("text/plain"));
        upstream.insert(h("content-encoding"), HeaderValue::from_static("gzip"));
        upstream.insert(h("cache-control"), HeaderValue::from_static("max-age=60"));
        upstream.insert(h("retry-after"), HeaderValue::from_static("30"));
        upstream.insert(h("x-should-retry"), HeaderValue::from_static("true"));
        upstream.insert(
            h("anthropic-ratelimit-unified-status"),
            HeaderValue::from_static("allowed"),
        );
        upstream.insert(h("request-id"), HeaderValue::from_static("upstream-1"));
        upstream.insert(h("x-upstream-only"), HeaderValue::from_static("leak-me"));
        upstream.insert(h("set-cookie"), HeaderValue::from_static("session=secret"));
        upstream.insert(h("content-length"), HeaderValue::from_static("999"));

        let out = conversion_json_response_headers(&upstream, "req-1");
        assert_eq!(out.get("content-type").unwrap(), "application/json");
        assert_eq!(out.get("cache-control").unwrap(), "max-age=60");
        assert_eq!(out.get("retry-after").unwrap(), "30");
        assert_eq!(out.get("x-should-retry").unwrap(), "true");
        assert_eq!(
            out.get("anthropic-ratelimit-unified-status").unwrap(),
            "allowed"
        );
        assert_eq!(out.get("request-id").unwrap(), "upstream-1");
        assert_eq!(out.get("x-request-id").unwrap(), "req-1");
        assert!(out.get("content-encoding").is_none());
        assert!(out.get("x-upstream-only").is_none());
        assert!(out.get("set-cookie").is_none());
        assert!(out.get("content-length").is_none());
    }

    #[test]
    fn conversion_json_headers_do_not_invent_cache_control() {
        let out = conversion_json_response_headers(&HeaderMap::new(), "req-1");
        assert_eq!(out.get("content-type").unwrap(), "application/json");
        assert!(out.get("cache-control").is_none());
        assert_eq!(out.get("x-request-id").unwrap(), "req-1");
    }

    #[test]
    fn conversion_stream_headers_force_no_store_and_event_stream() {
        let mut upstream = HeaderMap::new();
        upstream.insert(
            h("content-type"),
            HeaderValue::from_static("text/event-stream; charset=utf-8"),
        );
        upstream.insert(h("content-encoding"), HeaderValue::from_static("gzip"));
        upstream.insert(h("cache-control"), HeaderValue::from_static("max-age=60"));
        upstream.insert(h("retry-after"), HeaderValue::from_static("30"));
        upstream.insert(h("x-upstream-only"), HeaderValue::from_static("leak-me"));

        let out = conversion_stream_response_headers(&upstream, "req-1");
        assert_eq!(out.get("content-type").unwrap(), "text/event-stream");
        assert_eq!(out.get("cache-control").unwrap(), "no-store");
        assert_eq!(out.get("retry-after").unwrap(), "30");
        assert_eq!(out.get("x-request-id").unwrap(), "req-1");
        assert!(out.get("content-encoding").is_none());
        assert!(out.get("x-upstream-only").is_none());
    }

    #[test]
    fn redirect_headers_forward_whitelist_and_copy_all_locations() {
        let mut upstream = HeaderMap::new();
        upstream.append(h("location"), HeaderValue::from_static("http://a/one"));
        upstream.append(h("location"), HeaderValue::from_static("http://a/two"));
        upstream.insert(h("content-type"), HeaderValue::from_static("text/plain"));
        upstream.insert(h("content-encoding"), HeaderValue::from_static("gzip"));
        upstream.insert(h("retry-after"), HeaderValue::from_static("5"));
        upstream.insert(h("x-upstream-only"), HeaderValue::from_static("leak-me"));

        let out = redirect_response_headers_to_client(&upstream, "req-1");
        let locations: Vec<_> = out.get_all("location").iter().collect();
        assert_eq!(locations, vec!["http://a/one", "http://a/two"]);
        assert_eq!(out.get("content-type").unwrap(), "text/plain");
        assert_eq!(out.get("content-encoding").unwrap(), "gzip");
        assert_eq!(out.get("retry-after").unwrap(), "5");
        assert_eq!(out.get("x-request-id").unwrap(), "req-1");
        assert!(out.get("x-upstream-only").is_none());
    }
}
