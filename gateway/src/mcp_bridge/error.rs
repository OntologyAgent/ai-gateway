//! #349 桥接分支的统一错误分类：只携带稳定类别，不带地址、令牌、原始错误或正文。
//!
//! 状态码、`error.type` 与固定英文文案集中在 `BridgeErrorKind` 上，响应与流式错误帧共用
//! `anthropic_chat::response::error_body` 产出的同一 Anthropic 错误信封。

use crate::anthropic_chat::response::error_body;

/// 桥接失败的固定分类（设计「错误分类」表）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BridgeErrorKind {
    /// MCP 声明不合法：400 / invalid_request_error。
    InvalidDeclaration,
    /// MCP 服务器地址不是 HTTPS：400 / invalid_request_error。
    NonHttpsUrl,
    /// MCP 服务器连接失败（DNS、TCP、TLS、连接中断）：502 / api_error。
    ConnectionFailed,
    /// MCP 服务器授权失败（HTTP 401/403）：401 / authentication_error。
    AuthFailed,
    /// 工具发现失败（initialize / tools/list 阶段其余失败）：502 / api_error。
    DiscoveryFailed,
    /// 工具不存在（未提供、未启用或 MCP 返回 -32602）：400 / invalid_request_error。
    ToolNotFound,
    /// 工具执行失败（tools/call 阶段其余失败、isError: true）：502 / api_error。
    ExecutionFailed,
    /// 地址不在允许范围或解析到受限地址：400 / invalid_request_error。
    AddressNotAllowed,
    /// 已保存凭证不可用（总钥匙缺失或解不开）：502 / api_error。
    CredentialUnavailable,
    /// MCP 请求超时：504 / api_error。
    RequestTimedOut,
    /// MCP 熔断打开：503 / overloaded_error。
    CircuitOpen,
    /// 超过工具调用轮数上限：502 / api_error。
    RoundLimitExceeded,
}

impl BridgeErrorKind {
    pub fn status(self) -> u16 {
        match self {
            Self::InvalidDeclaration
            | Self::NonHttpsUrl
            | Self::ToolNotFound
            | Self::AddressNotAllowed => 400,
            Self::AuthFailed => 401,
            Self::ConnectionFailed
            | Self::DiscoveryFailed
            | Self::ExecutionFailed
            | Self::CredentialUnavailable
            | Self::RoundLimitExceeded => 502,
            Self::CircuitOpen => 503,
            Self::RequestTimedOut => 504,
        }
    }

    pub fn error_type(self) -> &'static str {
        match self {
            Self::InvalidDeclaration
            | Self::NonHttpsUrl
            | Self::ToolNotFound
            | Self::AddressNotAllowed => "invalid_request_error",
            Self::AuthFailed => "authentication_error",
            Self::CircuitOpen => "overloaded_error",
            Self::ConnectionFailed
            | Self::DiscoveryFailed
            | Self::ExecutionFailed
            | Self::CredentialUnavailable
            | Self::RequestTimedOut
            | Self::RoundLimitExceeded => "api_error",
        }
    }

    pub fn message(self) -> &'static str {
        match self {
            Self::InvalidDeclaration => "invalid MCP server or toolset declaration",
            Self::NonHttpsUrl => "MCP server URL must use https",
            Self::ConnectionFailed => "MCP server connection failed",
            Self::AuthFailed => "MCP server authorization failed",
            Self::DiscoveryFailed => "MCP tool discovery failed",
            Self::ToolNotFound => "MCP tool not found",
            Self::ExecutionFailed => "MCP tool execution failed",
            Self::AddressNotAllowed => "MCP server address is not allowed",
            Self::CredentialUnavailable => "MCP server credential unavailable",
            Self::RequestTimedOut => "MCP server request timed out",
            Self::CircuitOpen => "MCP server circuit is open",
            Self::RoundLimitExceeded => "MCP tool call round limit exceeded",
        }
    }

    /// 统一 Anthropic 错误信封字节。
    pub fn body(self) -> Vec<u8> {
        error_body(self.error_type(), self.message())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::Value;

    #[test]
    fn classification_matches_design_table() {
        let cases = [
            (
                BridgeErrorKind::InvalidDeclaration,
                400,
                "invalid_request_error",
                "invalid MCP server or toolset declaration",
            ),
            (
                BridgeErrorKind::NonHttpsUrl,
                400,
                "invalid_request_error",
                "MCP server URL must use https",
            ),
            (
                BridgeErrorKind::ConnectionFailed,
                502,
                "api_error",
                "MCP server connection failed",
            ),
            (
                BridgeErrorKind::AuthFailed,
                401,
                "authentication_error",
                "MCP server authorization failed",
            ),
            (
                BridgeErrorKind::DiscoveryFailed,
                502,
                "api_error",
                "MCP tool discovery failed",
            ),
            (
                BridgeErrorKind::ToolNotFound,
                400,
                "invalid_request_error",
                "MCP tool not found",
            ),
            (
                BridgeErrorKind::ExecutionFailed,
                502,
                "api_error",
                "MCP tool execution failed",
            ),
        ];
        for (kind, status, error_type, message) in cases {
            assert_eq!(kind.status(), status);
            assert_eq!(kind.error_type(), error_type);
            assert_eq!(kind.message(), message);
            let value: Value = serde_json::from_slice(&kind.body()).expect("envelope JSON");
            assert_eq!(value["type"], "error");
            assert_eq!(value["error"]["type"], error_type);
            assert_eq!(value["error"]["message"], message);
        }
    }
}
