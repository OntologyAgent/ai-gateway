//! 转换入口共用的响应壳：响应侧上下文、非流式收尾与流式响应构造。
//!
//! 协议差异（怎么转换、怎么出错误信封、怎么构造转换器）由入口自己提供；这里保证共用部分
//! 一致：流式与非流式分流、非流式在原始字节上提取 usage、收尾与名额归还顺序、流式响应头。
//! 诊断仍由调用方的转换回调在返回前落盘，保持既有「诊断 → 序列化 / 收尾」顺序。
//!
//! 响应头有两种策略：纳入本次的两个转换入口对 Anthropic 上游的转换响应使用白名单转发
//! （经 `edge.rs` 同一份白名单，响应体重编码后改写 `content-type` / `content-encoding`）；
//! 范围外的 `openai_chat` 组合（`responses/mod.rs::respond_from_chat`）保持既有最小头。

use std::time::Instant;

use axum::{
    body::{Body, Bytes},
    http::{header, StatusCode},
    response::{IntoResponse, Response},
};

use crate::{
    app::UsageContext,
    auth::with_request_id,
    circuit::Permit,
    edge,
    observe::Outcome,
    usage::extract,
    wire::error::{ChatErrorEnvelope, GatewayError},
};

use super::{
    error_envelope_body, error_response, settle,
    stream::{ConverterDrive, StreamBody, StreamSide},
};

/// 响应侧共用上下文：请求标识、计时、用量与熔断名额。
pub(crate) struct ResponseSide {
    pub(crate) request_id: String,
    pub(crate) path: String,
    pub(crate) started: Instant,
    pub(crate) upstream_ms: u64,
    pub(crate) usage: Option<UsageContext>,
    pub(crate) permit: Permit,
    /// 上游接入点的协议面：决定在原始响应字节上用哪套字段名提取用量。
    pub(crate) upstream_format: crate::registry::NativeFormat,
}

/// 转换响应的响应头策略。
#[derive(Clone, Copy)]
pub(crate) enum ResponseHeaders {
    /// 转发上游白名单响应头（两个转换入口对 Anthropic 上游的转换响应）。
    UpstreamWhitelist,
    /// 既有最小头：只写入口 `content-type`、流式 `cache-control: no-store` 与网关 `x-request-id`。
    Minimal,
}

/// 非流式转换的协议中立结果：成功响应体已序列化；错误给状态码与错误信封。
pub(crate) enum ConvertedBody {
    Success {
        body: Vec<u8>,
    },
    Error {
        status: u16,
        envelope: ChatErrorEnvelope,
    },
}

/// 在上游原始字节上提取用量（不是在重编码后的响应上）。
fn record_usage(
    usage: &mut Option<UsageContext>,
    upstream_format: crate::registry::NativeFormat,
    bytes: &Bytes,
) {
    if let Some(u) = usage.as_mut() {
        let extracted = match upstream_format {
            crate::registry::NativeFormat::AnthropicMessages => extract::extract_non_stream(bytes),
            crate::registry::NativeFormat::OpenAiChat => extract::extract_openai_chat(bytes),
            crate::registry::NativeFormat::OpenAiResponses => {
                extract::extract_openai_responses(bytes)
            }
        };
        u.record.served_model = extracted.model;
        u.record.usage = extracted.usage;
    }
}

impl ResponseSide {
    /// 非流式响应壳：读完整 body → 原始字节提取 usage → 调转换回调 → 收尾并归还名额。
    pub(crate) async fn non_stream<F>(
        self,
        resp: reqwest::Response,
        status: u16,
        headers_policy: ResponseHeaders,
        convert: F,
    ) -> Response
    where
        F: FnOnce(u16, &Bytes) -> ConvertedBody,
    {
        let ResponseSide {
            request_id,
            path,
            started,
            upstream_ms,
            mut usage,
            permit,
            upstream_format,
        } = self;

        // 消费响应体前取上游响应头：转换后响应体重新编码，头由响应壳按策略重建。
        let conversion_headers = match headers_policy {
            ResponseHeaders::UpstreamWhitelist => Some(edge::conversion_json_response_headers(
                resp.headers(),
                &request_id,
            )),
            ResponseHeaders::Minimal => None,
        };

        let bytes = match resp.bytes().await {
            Ok(bytes) => bytes,
            Err(_) => {
                // 拿到响应头之后的 body 错误：客户端还没收到任何字节，可以安全返回 502。
                settle(
                    &request_id,
                    &path,
                    started,
                    502,
                    Some(upstream_ms),
                    Outcome::UpstreamError,
                    usage,
                );
                drop(permit);
                return error_response(
                    502,
                    &GatewayError::UpstreamUnavailable(
                        "upstream response body could not be read".to_string(),
                    )
                    .envelope(),
                    &request_id,
                );
            }
        };

        record_usage(&mut usage, upstream_format, &bytes);

        // 转换：必须走吃原始字节的入口——否则「上游 200 但非法 JSON → 502」这条就没了。
        match convert(status, &bytes) {
            ConvertedBody::Success { body } => {
                settle(
                    &request_id,
                    &path,
                    started,
                    200,
                    Some(upstream_ms),
                    Outcome::Completed,
                    usage,
                );
                drop(permit);
                match conversion_headers {
                    Some(headers) => (StatusCode::OK, headers, Body::from(body)).into_response(),
                    None => {
                        let resp = (
                            StatusCode::OK,
                            [(header::CONTENT_TYPE, "application/json")],
                            body,
                        )
                            .into_response();
                        with_request_id(resp, &request_id)
                    }
                }
            }
            ConvertedBody::Error {
                status: error_status,
                envelope,
            } => {
                settle(
                    &request_id,
                    &path,
                    started,
                    error_status,
                    Some(upstream_ms),
                    Outcome::Completed,
                    usage,
                );
                drop(permit);
                match conversion_headers {
                    Some(headers) => {
                        let body = error_envelope_body(&envelope);
                        let status =
                            StatusCode::from_u16(error_status).unwrap_or(StatusCode::BAD_GATEWAY);
                        (status, headers, Body::from(body)).into_response()
                    }
                    None => error_response(error_status, &envelope, &request_id),
                }
            }
        }
    }

    /// 流式响应壳：转换器装进共用 `StreamBody`。
    ///
    /// 白名单策略在消费响应体前取上游头并按入口 SSE 协议重建；最小头策略只写
    /// `content-type: text/event-stream`、`cache-control: no-store` 与 `x-request-id`。
    pub(crate) fn stream<C>(
        self,
        resp: reqwest::Response,
        converter: C,
        headers_policy: ResponseHeaders,
    ) -> Response
    where
        C: ConverterDrive + Unpin + 'static,
    {
        let ResponseSide {
            request_id,
            path,
            started,
            upstream_ms,
            usage,
            permit,
            ..
        } = self;
        let conversion_headers = match headers_policy {
            ResponseHeaders::UpstreamWhitelist => Some(edge::conversion_stream_response_headers(
                resp.headers(),
                &request_id,
            )),
            ResponseHeaders::Minimal => None,
        };
        let status = resp.status().as_u16();
        let body = StreamBody::new(
            resp.bytes_stream(),
            converter,
            StreamSide {
                request_id: request_id.clone(),
                path,
                started,
                upstream_ms,
                usage,
                permit: Some(permit),
            },
            status,
        );
        match conversion_headers {
            Some(headers) => (StatusCode::OK, headers, Body::from_stream(body)).into_response(),
            None => {
                let resp = Response::builder()
                    .status(StatusCode::OK)
                    .header(header::CONTENT_TYPE, "text/event-stream")
                    .header(header::CACHE_CONTROL, "no-store")
                    .body(Body::from_stream(body))
                    .expect("valid status and headers");
                with_request_id(resp, &request_id)
            }
        }
    }

    /// 3xx 原样透传：按直通响应头规则返回上游状态、`Location`、原始响应体，
    /// 按非流式路径收尾并归还熔断名额。
    pub(crate) async fn redirect(self, resp: reqwest::Response) -> Response {
        let ResponseSide {
            request_id,
            path,
            started,
            upstream_ms,
            mut usage,
            permit,
            upstream_format,
        } = self;
        let status =
            StatusCode::from_u16(resp.status().as_u16()).unwrap_or(StatusCode::BAD_GATEWAY);
        let headers = edge::redirect_response_headers_to_client(resp.headers(), &request_id);
        let bytes = match resp.bytes().await {
            Ok(bytes) => bytes,
            Err(_) => {
                settle(
                    &request_id,
                    &path,
                    started,
                    502,
                    Some(upstream_ms),
                    Outcome::UpstreamError,
                    usage,
                );
                drop(permit);
                return error_response(
                    502,
                    &GatewayError::UpstreamUnavailable(
                        "upstream response body could not be read".to_string(),
                    )
                    .envelope(),
                    &request_id,
                );
            }
        };
        record_usage(&mut usage, upstream_format, &bytes);
        settle(
            &request_id,
            &path,
            started,
            status.as_u16(),
            Some(upstream_ms),
            Outcome::Completed,
            usage,
        );
        drop(permit);
        (status, headers, Body::from(bytes)).into_response()
    }
}
