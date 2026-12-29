//! 三条入口共用的 HTTP 接线骨架：请求 id、计时、收尾、错误响应构造。
//!
//! 为什么要有这一层：三条入口的协议语义不同，但「每条退出路径恰好收尾一次」这条纪律
//! 必须一模一样。写三遍就会漂移——所以只写这一遍。
//!
//! 边界：不认识协议、不解析请求体、不认识模型名。只回答一件事：这次请求什么时候收尾，
//! 收尾时该写哪一行观测、哪一条用量事件、哪个错误信封。

pub(crate) mod respond;
pub mod stream;

use std::time::Instant;

use axum::{
    http::{header, StatusCode},
    response::{IntoResponse, Response},
};

use crate::{
    app::UsageContext,
    auth::with_request_id,
    body_limit,
    observe::{self, Outcome, RequestObservation},
    wire::error::{ChatErrorEnvelope, GatewayError},
};

/// OpenAI 错误信封 → HTTP 响应（带 `x-request-id`）。
///
/// Chat Completions 与 Responses 共用同一个 OpenAI 错误信封形状，
/// `x-request-id` 走既有的 `auth::with_request_id`。
pub fn error_response(status: u16, envelope: &ChatErrorEnvelope, request_id: &str) -> Response {
    let body = error_envelope_body(envelope);
    let resp = (
        StatusCode::from_u16(status).unwrap_or(StatusCode::BAD_GATEWAY),
        [(header::CONTENT_TYPE, "application/json")],
        body,
    )
        .into_response();
    with_request_id(resp, request_id)
}

/// OpenAI 错误信封的 JSON 文本（转换响应需要并入自定义响应头时单独取用）。
pub(crate) fn error_envelope_body(envelope: &ChatErrorEnvelope) -> String {
    serde_json::to_string(envelope).expect("OpenAI 错误信封一定序列化成 JSON")
}

/// 请求体读取 / 解压失败的 OpenAI 错误信封。
///
/// 状态码沿用 `body_limit::BodyError::status()`（413 / 415 / 400），
/// 错误类型统一是 `invalid_request_error`（`GatewayError` 没有 415 变体）。
pub fn body_error_envelope(error: &body_limit::BodyError) -> ChatErrorEnvelope {
    match error.status().as_u16() {
        413 => GatewayError::PayloadTooLarge("request body exceeds the gateway limit".to_string())
            .envelope(),
        _ => GatewayError::InvalidRequest("request body could not be read".to_string()).envelope(),
    }
}

/// 非流式收尾的旁路部分：一条观测行 + 一条用量事件（有身份时）。
///
/// 响应体怎么构造不归这里管——那是入口自己的协议形状。
pub fn settle(
    request_id: &str,
    path: &str,
    started: Instant,
    status: u16,
    upstream_ms: Option<u64>,
    outcome: Outcome,
    usage: Option<UsageContext>,
) {
    observe::emit(&RequestObservation {
        request_id: request_id.to_string(),
        path: path.to_string(),
        stream: false,
        status,
        upstream_ms,
        total_ms: started.elapsed().as_millis() as u64,
        first_byte_ms: None,
        outcome,
    });
    if let Some(u) = usage {
        u.finish(started, None, status);
    }
}

/// 一次请求的收尾凭据：请求 id、路径、起点、档案袋。
///
/// `reject` / `settle` 都取 `self`，所以编译器保证一条退出路径只能收尾一次——
/// 用过之后手上就没有对象了。要交给流式 body 或直通 `relay` 收尾时，直接解构字段。
pub struct Entry {
    pub request_id: String,
    /// **仅路径**，不含 query。
    pub path: String,
    pub started: Instant,
    /// 档案袋。静态 token 模式下恒为 `None`。
    pub usage: Option<UsageContext>,
}

impl Entry {
    /// 新一次请求的凭据。
    pub fn new(path: String) -> Self {
        Self {
            request_id: observe::new_request_id(),
            path,
            started: Instant::now(),
            usage: None,
        }
    }

    /// 网关自身拒绝或非流式失败：收尾 + 错误响应，一次调用做完。
    pub fn reject(
        self,
        status: u16,
        upstream_ms: Option<u64>,
        outcome: Outcome,
        envelope: &ChatErrorEnvelope,
    ) -> Response {
        let request_id = self.settle(status, upstream_ms, outcome);
        error_response(status, envelope, &request_id)
    }

    /// 非流式收尾。返回 `request_id` 供构造成功响应。
    pub fn settle(self, status: u16, upstream_ms: Option<u64>, outcome: Outcome) -> String {
        settle(
            &self.request_id,
            &self.path,
            self.started,
            status,
            upstream_ms,
            outcome,
            self.usage,
        );
        self.request_id
    }
}
