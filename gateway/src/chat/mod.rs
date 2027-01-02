//! OpenAI Chat Completions 入口：HTTP 接线（WP05）。
//!
//! 本文件只做**接线**：鉴权 → 归属 → 读 body（上限 / 解压）→ 解析校验（400）→
//! 熔断（503）→ 转换 → 发送 → 分流响应。协议语义全在同目录的纯函数模块里
//! （`request` / `convert` / `response` / `stream`），本文件不重复实现任何映射。
//!
//! 与直通链路（`upstream::handle_messages`）的关系：
//! - **共用**：`request_ctx`（鉴权 + 归属 + 用量上下文）、`upstream::send`（发送与重试）、
//!   `circuit`（熔断）、`usage`（用量事件）、`auth::with_request_id`（请求 id 头）；
//! - **不共用**：`forward::relay`——直通链路是「字节原样」，转换路径必须重新编码响应。
//!
//! **不补造**（spec 第 27 条）：任何失败都只写**一帧** OpenAI 错误信封然后关流——
//! 不补终止 chunk、不补 `[DONE]`。
//!
//! 子模块（WP01–WP04 已批准）在这里被真正消费，所以 `pub mod` 上不再挂
//! `#[allow(dead_code)]`。

pub mod convert;
pub mod request;
pub mod response;
pub mod stream;
pub mod types;

use std::time::Instant;

use axum::{
    body::Bytes,
    extract::{Request, State},
    response::Response,
};

use crate::{
    app::AppState,
    body_limit,
    chat::{
        request::parse,
        response::{convert_non_stream, ConvertedResponse},
        stream::ChatStreamConverter,
    },
    forward,
    observe::Outcome,
    pipeline::{self, Entry},
    request_ctx::{self, AuthOutcome},
    wire::{
        diagnostics,
        error::{ChatError, ChatErrorEnvelope, GatewayError},
        framing::{StreamError, StreamFeed, StreamOutcome},
        headers::{build_conversion_headers, build_openai_headers},
        mapping,
    },
};

/// 客户端 query 被丢弃（spec 第 11 条）：转换路径自己构造上游 URL，客户端 query 无意义。
pub const DIAG_CLIENT_QUERY_DROPPED: &str = "client_query_dropped";

// ─── 入口处理器 ──────────────────────────────────────────────────────────────

/// `POST /v1/chat/completions` 处理器。
///
/// **执行顺序是契约**：
/// `auth → 归属 → 读 body → 解析校验 → 熔断 → 转换 → 发送 → 响应`。
/// - auth 在读 body 之前：401 请求不应消耗 64 MiB 内存；
/// - body 上限在发送之前：413 请求不应接触上游；
/// - 解析校验在熔断之前：400 请求不应占用熔断名额；
/// - 熔断在发送之前：503 请求不应接触上游。
///
/// **每条退出路径恰好收尾一次**：用量事件（或缺失计数）+ 熔断名额。
pub async fn handle_chat_completions(State(state): State<AppState>, req: Request) -> Response {
    // 0. 收尾凭据：请求 id、路径（不含 query）、起点、档案袋。
    //    每条退出路径都必须消费它一次——`reject` / `settle` 取 `self`，编译器把关。
    let mut entry = Entry::new(req.uri().path().to_string());
    let source_ip = crate::governance::peer_ip(&req);
    let client = crate::governance::client_id(&req);
    let key_prefix = crate::governance::masked_bearer_prefix(&req);

    // 1. auth → 归属 → 用量上下文（与直通入口共用 request_ctx）。
    //    401 不读 body、不碰上游；响应体用 OpenAI 形状（直通链路用 Anthropic 形状）。
    let usage = match request_ctx::authenticate(&state, req.headers(), &entry.request_id).await {
        AuthOutcome::Unauthorized(reason) => {
            crate::governance::record_rejection(
                &state,
                &entry.request_id,
                &entry.path,
                401,
                reason,
                source_ip.as_deref(),
                client.as_deref(),
                key_prefix.as_deref(),
                None,
                Some("authentication failed"),
            )
            .await;
            return entry.reject(
                401,
                None,
                Outcome::Completed,
                &GatewayError::Authentication("invalid gateway token".to_string()).envelope(),
            );
        }
        AuthOutcome::Authorized(identity) => {
            let request_ctx::IdentityContext { usage } = *identity;
            usage
        }
    };
    entry.usage = usage;

    // 2. 读 body（64 MiB 上限；Content-Length 预检 + Limited 双保险）。
    let (parts, body) = req.into_parts();
    let mut req_for_body = Request::from_parts(parts, body);
    let raw = match body_limit::read_request_body(&mut req_for_body, &state.cfg.edge).await {
        Ok(b) => b,
        // 模型不可得 → 收尾只累加缺失计数（不编造模型）。
        Err(e) => {
            let status = e.status().as_u16();
            if matches!(status, 413 | 415) {
                let (reason, detail) = crate::governance::body_error_reason(&e);
                let organization_id = entry
                    .usage
                    .as_ref()
                    .map(|u| u.record.resolved.organization.id.clone());
                crate::governance::record_rejection(
                    &state,
                    &entry.request_id,
                    &entry.path,
                    status,
                    reason,
                    source_ip.as_deref(),
                    client.as_deref(),
                    key_prefix.as_deref(),
                    organization_id.as_deref(),
                    Some(&detail),
                )
                .await;
            }
            return entry.reject(
                status,
                None,
                Outcome::Completed,
                &pipeline::body_error_envelope(&e),
            );
        }
    };
    let parts = req_for_body.into_parts().0;

    // 2b. spec 第 11 条：客户端 query 丢弃并留痕。诊断只带字段路径 `query`，不带值。
    if parts.uri.query().is_some_and(|query| !query.is_empty()) {
        diagnostics::emit_for_request(
            &diagnostics::Diagnostic::new(
                DIAG_CLIENT_QUERY_DROPPED,
                "query",
                diagnostics::DiagnosticLevel::Warn,
            ),
            &entry.request_id,
        );
    }

    // 3. 解压（可选）。转换路径自己构造上游请求体，所以这里解压只是为了**解析**客户端请求。
    let (decoded, _was_decoded) =
        match body_limit::decode_body(&state.cfg.edge, &parts.headers, raw) {
            Ok(t) => t,
            Err(e) => {
                let status = e.status().as_u16();
                if matches!(status, 413 | 415) {
                    let (reason, detail) = crate::governance::body_error_reason(&e);
                    let organization_id = entry
                        .usage
                        .as_ref()
                        .map(|u| u.record.resolved.organization.id.clone());
                    crate::governance::record_rejection(
                        &state,
                        &entry.request_id,
                        &entry.path,
                        status,
                        reason,
                        source_ip.as_deref(),
                        client.as_deref(),
                        key_prefix.as_deref(),
                        organization_id.as_deref(),
                        Some(&detail),
                    )
                    .await;
                }
                return entry.reject(
                    status,
                    None,
                    Outcome::Completed,
                    &pipeline::body_error_envelope(&e),
                );
            }
        };

    // 4. 解析 + 校验（400）。请求体不是合法 JSON / 缺 model / 语义无法满足都在这里拒绝。
    let parsed = match parse(&decoded) {
        Ok(p) => p,
        Err(e) => {
            diagnostics::emit_for_request(
                &diagnostics::Diagnostic::new(
                    diagnostics::DIAG_REQUEST_REJECTED,
                    rejected_request_path(&e),
                    diagnostics::DiagnosticLevel::Error,
                ),
                &entry.request_id,
            );
            return entry.reject(400, None, Outcome::Completed, &invalid_request_envelope(&e));
        }
    };
    diagnostics::emit_all_for_request(&parsed.diagnostics, &entry.request_id);

    // 4b. 请求模型已知 → 写进档案袋（熔断拒绝也能落 UsageFact）。
    let request_model = parsed.request.model.clone();
    if let Some(u) = entry.usage.as_mut() {
        u.record.requested_model = request_model.clone();
    }

    // 4c. V1.2 治理：模型可见性（M3.3 / M4.7）与配额限流（M4.5 / M6）。
    if let Some(raw_model) = request_model.as_deref() {
        let model = crate::model_name::strip_one_m_suffix(raw_model).unwrap_or(raw_model);
        if !crate::governance::model_visible(&state, entry.usage.as_ref(), model) {
            return entry.reject(
                404,
                None,
                Outcome::Completed,
                &ChatErrorEnvelope::of(mapping::OpenAiErrorType::NotFound, "model not found"),
            );
        }
        let identity = entry.usage.as_ref().map(|u| {
            let resolved = &u.record.resolved;
            (
                resolved.organization.id.clone(),
                resolved.team_ref.clone(),
                resolved.user_ref.clone(),
                resolved.project_ref.clone(),
                u.record.attributions.project.value.clone(),
                resolved.key.id.clone(),
                resolved.agent_ref.clone(),
            )
        });
        if let (
            Some((org_id, team_id, user_id, owner_project_id, attr_project_id, key_id, agent_id)),
            Some(registry),
        ) = (identity, state.registry_snapshot())
        {
            let scopes = crate::governance::QuotaScopes {
                org_id: &org_id,
                team_id: team_id.as_deref(),
                user_id: user_id.as_deref(),
                owner_project_id: owner_project_id.as_deref(),
                attr_project_id: attr_project_id.as_deref(),
                key_id: &key_id,
                agent_id: agent_id.as_deref(),
            };
            match state
                .quotas
                .check_and_acquire(&registry, state.registry_pool.as_ref(), &scopes)
                .await
            {
                Ok(lease) => crate::governance::attach_lease(&mut entry.usage, Some(lease)),
                Err(reject) => {
                    crate::governance::record_rejection(
                        &state,
                        &entry.request_id,
                        &entry.path,
                        429,
                        reject.reason(),
                        source_ip.as_deref(),
                        client.as_deref(),
                        key_prefix.as_deref(),
                        Some(org_id.as_str()),
                        Some(reject.message()),
                    )
                    .await;
                    let error =
                        ChatError::new(mapping::OpenAiErrorType::RateLimit, reject.message())
                            .with_code(reject.reason());
                    return entry.reject(
                        429,
                        None,
                        Outcome::Completed,
                        &ChatErrorEnvelope::new(error),
                    );
                }
            }
        }
    }

    // 5. 转换请求（400）。语义无法满足的请求（例如强制 tool_choice 但没有工具）在这里拒绝。
    let upstream_request =
        match convert::to_upstream_request(&parsed.request, state.cfg.chat.default_max_tokens) {
            Ok(u) => u,
            Err(e) => {
                diagnostics::emit_all_for_request(&e.diagnostics, &entry.request_id);
                return entry.reject(
                    400,
                    None,
                    Outcome::Completed,
                    &invalid_request_envelope(&e.error),
                );
            }
        };
    diagnostics::emit_all_for_request(&upstream_request.diagnostics, &entry.request_id);

    // 6. 选路 + 发送：熔断、重试、失败换家都在 router 里，三条链路同一套语义。
    let group = upstream_request
        .body
        .get("model")
        .and_then(|m| m.as_str())
        .map(str::to_string);
    let body = serde_json::to_vec(&upstream_request.body).expect("上游请求体一定序列化成 JSON");
    let send_started = Instant::now();
    let converted = Bytes::from(body);
    // 原生面原样转发客户端 body（只剥 [1m]）；转换面发转成 Anthropic 形状的那份。
    let native = crate::model_name::strip_model_suffix_from_body(decoded.clone());
    let routed = crate::router::send(
        &state,
        &entry.request_id,
        group.as_deref(),
        crate::registry::NativeFormat::OpenAiChat,
        &|base, key, format| match format {
            crate::registry::NativeFormat::AnthropicMessages => (
                crate::router::endpoint_of(base, format),
                build_conversion_headers(key),
                converted.clone(),
            ),
            _ => (
                crate::router::endpoint_of(base, format),
                build_openai_headers(key),
                native.clone(),
            ),
        },
    )
    .await;
    let crate::router::Routed {
        outcome,
        attempts,
        upstream_attempts,
        circuit_probe,
        endpoint_id,
        upstream_host,
    } = routed;
    // 一次客户端请求只记录一次结果（send 内部重试不重复计数）。
    if let Some(u) = entry.usage.as_mut() {
        u.record.served = attempts.iter().any(|a| a.outcome == "served");
        u.record.attempts = attempts;
        u.record.upstream_attempts = upstream_attempts;
        u.record.circuit_probe = circuit_probe;
        u.record.endpoint_id = endpoint_id;
        u.record.upstream_host = upstream_host;
    }
    let (outcome, permit, format) = match outcome {
        crate::router::Outcome::Unavailable => {
            return entry.reject(
                503,
                None,
                Outcome::Completed,
                &GatewayError::CircuitOpen("upstream circuit is open".to_string()).envelope(),
            );
        }
        crate::router::Outcome::Failed(error) => (Err(error), None, None),
        crate::router::Outcome::Served {
            format,
            permit,
            response,
        } => (Ok(response), Some(permit), Some(format)),
    };
    match outcome {
        Ok(resp) => {
            let Entry {
                request_id,
                path,
                started,
                usage,
            } = entry;
            let permit = permit.expect("Served 分支一定有 permit");
            // upstream_ms = 发出请求 → 收到上游响应头。
            let upstream_ms = send_started.elapsed().as_millis() as u64;
            // 入口协议与接入点一致：响应原样透传，不走转换。
            if format == Some(crate::registry::NativeFormat::OpenAiChat) {
                return crate::forward::relay(
                    resp,
                    request_id,
                    path,
                    started,
                    upstream_ms,
                    crate::registry::NativeFormat::OpenAiChat,
                    crate::app::RequestContext { usage, permit },
                )
                .await;
            }
            respond(
                resp,
                ResponseSide {
                    common: pipeline::respond::ResponseSide {
                        request_id,
                        path,
                        started,
                        upstream_ms,
                        usage,
                        permit,
                        upstream_format: crate::registry::NativeFormat::AnthropicMessages,
                    },
                    request_model,
                    include_usage: parsed
                        .request
                        .stream_options
                        .as_ref()
                        .and_then(|o| o.include_usage)
                        .unwrap_or(false),
                },
            )
            .await
        }
        Err(_) => {
            // 没拿到响应头 → 客户端收到网关 502。
            // 没有 Served attempt → provider 为 null；请求模型已知，落一条 502 事件。
            drop(permit);
            entry.reject(
                502,
                None,
                Outcome::UpstreamError,
                &GatewayError::UpstreamUnavailable("upstream unreachable".to_string()).envelope(),
            )
        }
    }
}

// ─── 响应侧 ──────────────────────────────────────────────────────────────────

/// 响应侧上下文：共用观测/用量/熔断上下文 + Chat 转换需要的模型名与 include_usage。
struct ResponseSide {
    common: pipeline::respond::ResponseSide,
    /// 客户端请求的模型名：上游响应没给模型时兜底。
    request_model: Option<String>,
    /// 客户端要不要 `stream_options.include_usage`。
    include_usage: bool,
}

/// 上游响应 → 客户端响应。
///
/// **上游 3xx 原样透传**：不进入转换，按直通规则返回上游状态码、`Location`、原始响应体与
/// 白名单响应头。其余分流只看上游 `Content-Type`（与直通链路同一口径）：
/// - SSE → 走 WP04 的流式状态机；
/// - 非 SSE（含流式请求但上游回了 JSON）→ 收集后走 WP03 的 `convert_non_stream`。
///
/// **上游状态码非 2xx 时一律走非流式**：错误响应体是 JSON，
/// 客户端拿到的是保留上游状态码的 OpenAI 错误信封，**不开始 chunk 流**。
async fn respond(resp: reqwest::Response, side: ResponseSide) -> Response {
    let status = resp.status().as_u16();
    if (300..400).contains(&status) {
        return side.common.redirect(resp).await;
    }
    let is_sse = forward::is_sse(resp.headers());
    if is_sse && (200..300).contains(&status) {
        return respond_stream(resp, side).await;
    }
    respond_non_stream(resp, side, status).await
}

/// 非流式：共用壳做字节收集、用量提取、收尾与名额归还；这里只提供 Chat 转换。
async fn respond_non_stream(resp: reqwest::Response, side: ResponseSide, status: u16) -> Response {
    let ResponseSide {
        common,
        request_model,
        ..
    } = side;
    let request_id = common.request_id.clone();
    common
        .non_stream(
            resp,
            status,
            pipeline::respond::ResponseHeaders::UpstreamWhitelist,
            |status, bytes| match convert_non_stream(status, bytes, request_model.as_deref()) {
                ConvertedResponse::Completion(result) => {
                    diagnostics::emit_all_for_request(&result.diagnostics, &request_id);
                    let body = serde_json::to_vec(&result.completion)
                        .expect("chat.completion 一定序列化成 JSON");
                    pipeline::respond::ConvertedBody::Success { body }
                }
                ConvertedResponse::Error {
                    status,
                    envelope,
                    diagnostics: conversion_diagnostics,
                } => {
                    diagnostics::emit_all_for_request(&conversion_diagnostics, &request_id);
                    pipeline::respond::ConvertedBody::Error { status, envelope }
                }
            },
        )
        .await
}

/// 流式：上游 SSE 字节 → 下游 `chat.completion.chunk` 帧。
///
/// 收尾全在 `StreamBody` 的 Drop（经共享 `StreamFinish`，RAII，原则 16）：客户端断连也会收尾。
async fn respond_stream(resp: reqwest::Response, side: ResponseSide) -> Response {
    let ResponseSide {
        common,
        request_model,
        include_usage,
    } = side;
    let converter = ChatStreamConverter::new(request_model.as_deref(), include_usage);
    common.stream(
        resp,
        converter,
        pipeline::respond::ResponseHeaders::UpstreamWhitelist,
    )
}

// ─── 流式转换器驱动 ──────────────────────────────────────────────────────────

/// 把转换器的产出映射成骨架要的形状：事件照发，错误信封折成失败帧。
fn map_feed(feed: StreamFeed) -> pipeline::stream::FeedOutcome {
    match feed {
        StreamFeed::Events(events) => pipeline::stream::FeedOutcome {
            events,
            failure_frame: None,
        },
        StreamFeed::Failed { events, error } => pipeline::stream::FeedOutcome {
            events,
            failure_frame: Some(error.error_frame()),
        },
    }
}

/// 骨架通过这个接口驱动 chat 转换器——协议差异只在这十几行。
impl pipeline::stream::ConverterDrive for ChatStreamConverter {
    fn feed(&mut self, bytes: &[u8]) -> pipeline::stream::FeedOutcome {
        map_feed(ChatStreamConverter::feed(self, bytes))
    }
    fn finish(&mut self) -> pipeline::stream::FeedOutcome {
        map_feed(ChatStreamConverter::finish(self))
    }
    fn on_transport_error(&mut self) -> pipeline::stream::FeedOutcome {
        // 不动转换器：传输错误下缓冲区里的残尾不再转换（行为与泛化前一致），
        // 直接给一帧截断错误信封。
        pipeline::stream::FeedOutcome {
            events: Vec::new(),
            failure_frame: Some(StreamError::Truncated.error_frame()),
        }
    }
    fn outcome(&self) -> StreamOutcome {
        ChatStreamConverter::outcome(self)
    }
    fn is_finished(&self) -> bool {
        ChatStreamConverter::is_finished(self)
    }
    fn is_failed(&self) -> bool {
        ChatStreamConverter::is_failed(self)
    }
    fn take_diagnostics(&mut self) -> Vec<diagnostics::DiagnosticBatch> {
        let diagnostics = ChatStreamConverter::take_diagnostics(self);
        if diagnostics.is_empty() {
            Vec::new()
        } else {
            vec![diagnostics::DiagnosticBatch {
                source_format: diagnostics::SOURCE_FORMAT,
                target_format: diagnostics::TARGET_FORMAT,
                diagnostics,
            }]
        }
    }
    fn diagnostics_carry_request_id(&self) -> bool {
        true
    }
}

// ─── 错误响应 ────────────────────────────────────────────────────────────────

/// 400（请求语义无法满足）的 OpenAI 错误信封。
///
/// `param` 指向出错的请求字段；认不出来就是 `null`（OpenAI 允许 `param` 为空）。
/// **这里只「点名」不「校验」**——真正的拒绝由 WP02 的 `parse` / `to_upstream_request` 完成。
fn invalid_request_envelope(error: &GatewayError) -> ChatErrorEnvelope {
    match error {
        GatewayError::InvalidRequest(message) => {
            let mut chat_error =
                ChatError::new(mapping::OpenAiErrorType::InvalidRequest, message.clone());
            if let Some(param) = invalid_request_param(message) {
                chat_error = chat_error.with_param(param);
            }
            ChatErrorEnvelope::new(chat_error)
        }
        other => other.envelope(),
    }
}

/// 400 的 `param`：请求体里的字段名。
///
/// 表按 WP02 的固定文案建的；**认不出来就返回 `None`**（`param: null`）——
/// 不猜、不编造，也不做第二次校验。
fn invalid_request_param(message: &str) -> Option<&'static str> {
    match message {
        "model is required" | "model must be a string" => Some("model"),
        "messages must not be empty" => Some("messages"),
        "n must be 1" => Some("n"),
        "unsupported tool_choice" => Some("tool_choice"),
        _ => None,
    }
}

/// 校验拒绝诊断的 `path`：能点名字段的用字段名；角色与内容块属 `messages`；
/// 其余整体非法或结构不符用 `body`。不写字段值、错误文案或请求正文。
fn rejected_request_path(error: &GatewayError) -> &'static str {
    match error {
        GatewayError::InvalidRequest(message) => match message.as_str() {
            "unsupported message role" | "multimodal content blocks are not supported" => {
                "messages"
            }
            _ => invalid_request_param(message).unwrap_or("body"),
        },
        _ => "body",
    }
}
