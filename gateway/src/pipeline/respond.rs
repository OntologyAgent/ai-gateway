//! 转换入口共用的响应壳：响应侧上下文、非流式收尾与流式响应构造。
//!
//! 协议差异（怎么转换、怎么出错误信封、怎么构造转换器）由入口自己提供；这里保证共用部分
//! 一致：流式与非流式分流、非流式在原始字节上提取 usage、收尾与名额归还顺序、流式响应头。
//! 诊断仍由调用方的转换回调在返回前落盘，保持既有「诊断 → 序列化 / 收尾」顺序。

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
    observe::Outcome,
    usage::extract,
    wire::error::{ChatErrorEnvelope, GatewayError},
};

use super::{
    error_response, settle,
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

impl ResponseSide {
    /// 非流式响应壳：读完整 body → 原始字节提取 usage → 调转换回调 → 收尾并归还名额。
    pub(crate) async fn non_stream<F>(
        self,
        resp: reqwest::Response,
        status: u16,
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

        // 用量：在**上游原始字节**上提取（不是在重编码后的响应上）。
        if let Some(u) = usage.as_mut() {
            let extracted = match upstream_format {
                crate::registry::NativeFormat::AnthropicMessages => {
                    extract::extract_non_stream(&bytes)
                }
                crate::registry::NativeFormat::OpenAiChat => extract::extract_openai_chat(&bytes),
                crate::registry::NativeFormat::OpenAiResponses => {
                    extract::extract_openai_responses(&bytes)
                }
            };
            u.record.served_model = extracted.model;
            u.record.usage = extracted.usage;
        }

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
                let resp = (
                    StatusCode::OK,
                    [(header::CONTENT_TYPE, "application/json")],
                    body,
                )
                    .into_response();
                with_request_id(resp, &request_id)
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
                error_response(error_status, &envelope, &request_id)
            }
        }
    }

    /// 流式响应壳：转换器装进共用 `StreamBody`，响应头最小化为
    /// content-type + cache-control + x-request-id（不转发上游响应头）。
    pub(crate) fn stream<C>(self, resp: reqwest::Response, converter: C) -> Response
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
        let resp = Response::builder()
            .status(StatusCode::OK)
            .header(header::CONTENT_TYPE, "text/event-stream")
            .header(header::CACHE_CONTROL, "no-store")
            .body(Body::from_stream(body))
            .expect("valid status and headers");
        with_request_id(resp, &request_id)
    }
}
