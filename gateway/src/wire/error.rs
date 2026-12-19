//! OpenAI 形状的错误信封：网关自身错误与上游错误的统一出口。
//!
//! 形状（OpenAI 官方）：
//! ```json
//! {"error":{"message":"…","type":"…","param":null,"code":null}}
//! ```
//!
//! 与 `auth.rs` / `upstream.rs` 的 Anthropic 形状错误体**并存**：直通链路一个字都不改，
//! 转换路径（WP03 / WP05）用这里的构造器。
//!
//! 职责边界：
//! - 本模块只产出**状态码 + 错误信封**，不构造 HTTP 响应。`x-request-id` 头由调用方
//!   用既有的 `auth::with_request_id` 追加（那是直通与转换路径共用的唯一入口）。
//! - 上游错误**保留状态码与 `message` 原文**，只换 `error.type` 与信封形状（FR-013）。

use serde::{Deserialize, Serialize};

use super::mapping::{upstream_error_type, OpenAiErrorType};
use crate::wire::anthropic::UpstreamError;

/// OpenAI 错误对象。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ChatError {
    /// 错误描述。上游错误时**保留上游原文**，不改写、不翻译。
    pub message: String,
    /// 错误类别。
    #[serde(rename = "type")]
    pub error_type: String,
    /// 出错字段；没有指向时为 `null`。
    #[serde(default)]
    pub param: Option<String>,
    /// 机器可读的错误码；没有时为 `null`。
    #[serde(default)]
    pub code: Option<String>,
}

impl ChatError {
    /// 按类型 + 消息构造。
    pub fn new(error_type: OpenAiErrorType, message: impl Into<String>) -> Self {
        Self {
            message: message.into(),
            error_type: error_type.as_str().to_string(),
            param: None,
            code: None,
        }
    }

    /// 附上机器可读的错误码。
    pub fn with_code(mut self, code: impl Into<String>) -> Self {
        self.code = Some(code.into());
        self
    }

    /// 附上出错字段。
    pub fn with_param(mut self, param: impl Into<String>) -> Self {
        self.param = Some(param.into());
        self
    }
}

/// OpenAI 错误信封。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ChatErrorEnvelope {
    /// 错误对象。
    pub error: ChatError,
}

impl ChatErrorEnvelope {
    /// 包一个错误对象。
    pub fn new(error: ChatError) -> Self {
        Self { error }
    }

    /// 按类型 + 消息直接构造一个信封。
    pub fn of(error_type: OpenAiErrorType, message: impl Into<String>) -> Self {
        Self::new(ChatError::new(error_type, message))
    }
}

/// 网关自身拒绝的类别。每一类对应一个状态码 + 一个 OpenAI `error.type`。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum GatewayError {
    /// 400：请求语义无法满足（空 `messages` / 未知 `role` / `n != 1` …）。
    InvalidRequest(String),
    /// 401：凭证缺失或无效。
    Authentication(String),
    /// 413：请求体超过上限。
    PayloadTooLarge(String),
    /// 502：上游不可达 / 传输失败 / 响应非法。
    UpstreamUnavailable(String),
    /// 503：熔断打开。
    CircuitOpen(String),
}

impl GatewayError {
    /// HTTP 状态码。
    pub fn status(&self) -> u16 {
        match self {
            Self::InvalidRequest(_) => 400,
            Self::Authentication(_) => 401,
            Self::PayloadTooLarge(_) => 413,
            Self::UpstreamUnavailable(_) => 502,
            Self::CircuitOpen(_) => 503,
        }
    }

    /// OpenAI 形状的错误信封。
    pub fn envelope(&self) -> ChatErrorEnvelope {
        match self {
            Self::InvalidRequest(message) => {
                ChatErrorEnvelope::of(OpenAiErrorType::InvalidRequest, message.clone())
            }
            Self::Authentication(message) => {
                ChatErrorEnvelope::of(OpenAiErrorType::Authentication, message.clone())
            }
            Self::PayloadTooLarge(message) => {
                ChatErrorEnvelope::of(OpenAiErrorType::InvalidRequest, message.clone())
            }
            Self::UpstreamUnavailable(message) => {
                ChatErrorEnvelope::of(OpenAiErrorType::Api, message.clone())
            }
            Self::CircuitOpen(message) => ChatErrorEnvelope::new(
                ChatError::new(OpenAiErrorType::Api, message.clone()).with_code("circuit_open"),
            ),
        }
    }
}

/// 上游错误的转换结果。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UpstreamErrorResponse {
    /// 上游原始状态码，原样返回给客户端。
    pub status: u16,
    /// OpenAI 形状的错误信封。
    pub envelope: ChatErrorEnvelope,
    /// 上游 `error.type` 不在映射表内时的诊断代码；命中映射表时为 `None`。
    pub diagnostic: Option<&'static str>,
}

/// 上游 Anthropic 错误 → OpenAI 形状。
///
/// **保留上游状态码与 `message` 原文**，只换 `error.type` 与信封形状；
/// 上游的 `code` 也原样带过去。
pub fn from_upstream(status: u16, upstream: &UpstreamError) -> UpstreamErrorResponse {
    let mapped = upstream_error_type(&upstream.error_type);
    let mut error = ChatError::new(mapped.value, upstream.message.clone());
    error.code = upstream.code.clone();
    UpstreamErrorResponse {
        status,
        envelope: ChatErrorEnvelope::new(error),
        diagnostic: mapped.diagnostic,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// 网关自身拒绝：状态码与 OpenAI 错误类型一一对应。
    #[test]
    fn gateway_errors_carry_status_and_openai_type() {
        let e = GatewayError::InvalidRequest("empty messages".to_string());
        assert_eq!(e.status(), 400);
        assert_eq!(e.envelope().error.error_type, "invalid_request_error");

        let e = GatewayError::Authentication("bad token".to_string());
        assert_eq!(e.status(), 401);
        assert_eq!(e.envelope().error.error_type, "authentication_error");

        let e = GatewayError::PayloadTooLarge("too big".to_string());
        assert_eq!(e.status(), 413);
        assert_eq!(e.envelope().error.error_type, "invalid_request_error");

        let e = GatewayError::UpstreamUnavailable("no route".to_string());
        assert_eq!(e.status(), 502);
        assert_eq!(e.envelope().error.error_type, "api_error");

        let e = GatewayError::CircuitOpen("circuit open".to_string());
        assert_eq!(e.status(), 503);
        assert_eq!(e.envelope().error.error_type, "api_error");
        assert_eq!(e.envelope().error.code.as_deref(), Some("circuit_open"));
    }

    /// 信封形状：OpenAI 的 `{"error":{"message","type","param","code"}}`。
    #[test]
    fn envelope_shape_matches_openai() {
        let env = GatewayError::InvalidRequest("bad".to_string()).envelope();
        let v = serde_json::to_value(&env).unwrap();
        assert_eq!(
            v,
            json!({"error": {
                "message": "bad",
                "type": "invalid_request_error",
                "param": null,
                "code": null
            }})
        );
    }

    /// 上游错误：状态码、message 原文、code 都保留，只换 type 与信封形状。
    #[test]
    fn upstream_error_keeps_status_message_and_code() {
        let upstream = UpstreamError {
            error_type: "rate_limit_error".to_string(),
            message: "slow down".to_string(),
            code: Some("429".to_string()),
            unknown: serde_json::Map::new(),
        };
        let out = from_upstream(429, &upstream);
        assert_eq!(out.status, 429);
        assert_eq!(out.envelope.error.message, "slow down");
        assert_eq!(out.envelope.error.error_type, "rate_limit_error");
        assert_eq!(out.envelope.error.code.as_deref(), Some("429"));
        assert_eq!(out.diagnostic, None);
    }

    /// 上游错误类型不在映射表内：回退 `api_error` + 诊断，message 原文仍保留。
    #[test]
    fn unmapped_upstream_error_type_falls_back_with_diagnostic() {
        let upstream = UpstreamError {
            error_type: "brand_new_error".to_string(),
            message: "原文保留".to_string(),
            code: None,
            unknown: serde_json::Map::new(),
        };
        let out = from_upstream(500, &upstream);
        assert_eq!(out.status, 500);
        assert_eq!(out.envelope.error.error_type, "api_error");
        assert_eq!(out.envelope.error.message, "原文保留");
        assert_eq!(
            out.diagnostic,
            Some(super::super::mapping::DIAG_UNMAPPED_ERROR_TYPE)
        );
    }

    /// 错误信封接到 HTTP 响应上时带 `x-request-id`。
    ///
    /// 转换路径与直通路径共用 `auth::with_request_id`——那是加请求 id 头的唯一入口。
    #[test]
    fn error_response_carries_request_id() {
        use axum::http::{header, StatusCode};
        use axum::response::IntoResponse;

        let envelope = GatewayError::Authentication("bad token".to_string()).envelope();
        let body = serde_json::to_string(&envelope).unwrap();
        let resp = (
            StatusCode::UNAUTHORIZED,
            [(header::CONTENT_TYPE, "application/json")],
            body,
        )
            .into_response();
        let resp = crate::auth::with_request_id(resp, "rid-1");
        assert_eq!(resp.status(), 401);
        assert_eq!(resp.headers().get("x-request-id").unwrap(), "rid-1");
        assert_eq!(
            resp.headers().get(header::CONTENT_TYPE).unwrap(),
            "application/json"
        );
    }

    /// `param` 与 `code` 可以带上，缺省时是 null。
    #[test]
    fn chat_error_supports_param_and_code() {
        let e = ChatError::new(OpenAiErrorType::InvalidRequest, "bad")
            .with_param("model")
            .with_code("invalid_model");
        assert_eq!(e.param.as_deref(), Some("model"));
        assert_eq!(e.code.as_deref(), Some("invalid_model"));
        let v = serde_json::to_value(ChatErrorEnvelope::new(e)).unwrap();
        assert_eq!(v["error"]["param"], json!("model"));
        assert_eq!(v["error"]["code"], json!("invalid_model"));
    }
}
