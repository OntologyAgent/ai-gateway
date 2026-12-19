//! 转换面出站请求头的唯一构造点：OpenAI 原生面用 Bearer，Anthropic 转换面用 x-api-key。
//!
//! **不复制任何客户端请求头**（FR-005）：客户端的鉴权头与 OpenAI 专有头一律不进上游。
//! 两条转换入口都从这里拿头集合，口径不可能漂移。

use axum::http::{HeaderMap, HeaderName, HeaderValue};

use crate::secret::SecretString;

/// 出站最小头集合：只有四个头。
///
/// **不复制任何客户端请求头**（FR-005）：客户端的 `authorization` / `x-api-key` /
/// OpenAI 专有头一律不进上游。上游凭证由调用方传入，这里不读全局状态。
/// OpenAI 侧出站头：原生 chat / responses 接入点用 Bearer，不用 x-api-key。
pub fn build_openai_headers(api_key: &SecretString) -> HeaderMap {
    let mut headers = HeaderMap::with_capacity(3);
    headers.insert(
        HeaderName::from_static("content-type"),
        HeaderValue::from_static("application/json"),
    );
    headers.insert(
        HeaderName::from_static("accept-encoding"),
        HeaderValue::from_static("identity"),
    );
    headers.insert(
        HeaderName::from_static("authorization"),
        HeaderValue::from_str(&format!("Bearer {}", api_key.expose()))
            .expect("upstream api key is a valid header value"),
    );
    headers
}

pub fn build_conversion_headers(api_key: &SecretString) -> HeaderMap {
    let mut headers = HeaderMap::with_capacity(4);
    headers.insert(
        HeaderName::from_static("content-type"),
        HeaderValue::from_static("application/json"),
    );
    headers.insert(
        HeaderName::from_static("accept-encoding"),
        HeaderValue::from_static("identity"),
    );
    headers.insert(
        HeaderName::from_static("x-api-key"),
        HeaderValue::from_str(api_key.expose()).expect("upstream api key is a valid header value"),
    );
    headers.insert(
        HeaderName::from_static("anthropic-version"),
        HeaderValue::from_static("2023-06-01"),
    );
    headers
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 出站头：只有四个，且**不含任何客户端头**。
    #[test]
    fn outbound_headers_are_exactly_the_minimal_set() {
        let headers = build_conversion_headers(&SecretString::from_str_for_test(
            "sk-upstream-0123456789abcdef",
        ));
        assert_eq!(headers.len(), 4);
        let names: Vec<&str> = headers.keys().map(|name| name.as_str()).collect();
        for required in [
            "content-type",
            "accept-encoding",
            "x-api-key",
            "anthropic-version",
        ] {
            assert!(names.contains(&required), "缺少 {required}: {names:?}");
        }
        // 客户端可能带来的头，一个都不许出现
        for forbidden in [
            "authorization",
            "user-agent",
            "accept",
            "host",
            "content-length",
            "x-client-custom",
            "openai-organization",
            "x-stainless-lang",
        ] {
            assert!(!names.contains(&forbidden), "多出 {forbidden}: {names:?}");
        }
        assert_eq!(headers.get("content-type").unwrap(), "application/json");
        assert_eq!(headers.get("accept-encoding").unwrap(), "identity");
        assert_eq!(headers.get("anthropic-version").unwrap(), "2023-06-01");
        assert_eq!(
            headers.get("x-api-key").unwrap(),
            "sk-upstream-0123456789abcdef"
        );
    }
}
