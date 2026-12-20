//! Anthropic Messages 原生直通入口：HTTP 接线（`POST /v1/messages`）。
//!
//! 请求与响应都**逐字节原样**：不解析、不改写 body（唯一的例外是客户端能力后缀
//! `[1m]`，转发前剥掉——见 `model_name`）。执行顺序是契约：
//! `auth → 读 body → 解压 → 读请求模型 → 熔断选路 → 发送 → 分流响应`。
//! 401 的响应体用 Anthropic 形状（转换入口用 OpenAI 形状），由本文件产出。

use axum::{
    body::Bytes,
    extract::{Request, State},
    http::{header, StatusCode},
    response::{IntoResponse, Response},
};

use crate::{
    app::{AppState, RequestContext},
    auth::{with_request_id, AuthError},
    body_limit::{self, decode_body},
    observe, request_ctx,
    upstream::{build_upstream_headers, upstream_url},
};

/// 契约「熔断打开」响应体（独立类别，区别于上游不可达）。
pub const CIRCUIT_OPEN_BODY: &str =
    r#"{"type":"error","error":{"type":"circuit_open","message":"upstream circuit is open"}}"#;

/// 熔断打开时的 503：不读 body、不碰上游。
fn circuit_open_response(request_id: &str) -> Response {
    let resp = (
        StatusCode::SERVICE_UNAVAILABLE,
        [(header::CONTENT_TYPE, "application/json")],
        CIRCUIT_OPEN_BODY,
    )
        .into_response();
    with_request_id(resp, request_id)
}

/// /v1/messages 处理器（请求侧）。
///
/// **执行顺序是契约**：auth → 读 body → 解压 → 构造 → 发送。
/// - auth 在读 body 之前：401 请求不应消耗 64 MiB 内存。
/// - body 上限在发送之前：413 请求不应接触上游。
pub async fn handle_messages(State(state): State<AppState>, req: Request) -> Response {
    let request_id = observe::new_request_id();
    let started = std::time::Instant::now();
    // path 只取路径，不含 query（FR-007：query 不入日志）。
    let path = req.uri().path().to_string();
    let source_ip = crate::governance::peer_ip(&req);
    let client = crate::governance::client_id(&req);
    let key_prefix = crate::governance::masked_bearer_prefix(&req);

    // 1. auth → 归属头 → 用量上下文。WP05 T018 抽到 `request_ctx`：两条入口共用，
    //    与原实现逐字等价（顺序、失败语义、日志一行都不变）。
    //    401 的响应体仍由本函数决定（Anthropic 形状），转换入口用 OpenAI 形状。
    let mut usage = match request_ctx::authenticate(&state, req.headers(), &request_id).await {
        request_ctx::AuthOutcome::Unauthorized(reason) => {
            crate::governance::record_rejection(
                &state,
                &request_id,
                &path,
                401,
                reason,
                source_ip.as_deref(),
                client.as_deref(),
                key_prefix.as_deref(),
                Some("authentication failed"),
            )
            .await;
            observe::emit(&observe::gateway_rejection(
                &request_id,
                &path,
                401,
                observe::Outcome::Completed,
                started.elapsed().as_millis() as u64,
            ));
            return AuthError.into_response_with_id(&request_id);
        }
        request_ctx::AuthOutcome::Authorized(identity) => {
            let request_ctx::IdentityContext { usage } = *identity;
            usage
        }
    };

    // 2. 读 body（64 MiB 上限）
    let (parts, body) = req.into_parts();
    let mut req_for_body = Request::from_parts(parts, body);
    let raw = match body_limit::read_request_body(&mut req_for_body, &state.cfg.edge).await {
        Ok(b) => b,
        Err(e) => {
            let status = e.status().as_u16();
            if matches!(status, 413 | 415) {
                let (reason, detail) = crate::governance::body_error_reason(&e);
                crate::governance::record_rejection(
                    &state,
                    &request_id,
                    &path,
                    status,
                    reason,
                    source_ip.as_deref(),
                    client.as_deref(),
                    key_prefix.as_deref(),
                    Some(&detail),
                )
                .await;
            }
            observe::emit(&observe::gateway_rejection(
                &request_id,
                &path,
                status,
                observe::Outcome::Completed,
                started.elapsed().as_millis() as u64,
            ));
            // 主题2：身份已解析但 body 没读到 → 模型不可得，收尾只累加缺失计数（不编造模型）。
            if let Some(u) = usage {
                u.finish(started, None, e.status().as_u16());
            }
            return e.into_response_with_id(&request_id);
        }
    };
    let parts = req_for_body.into_parts().0;

    // 3. 解压（可选）
    let (decoded, was_decoded) = match decode_body(&state.cfg.edge, &parts.headers, raw) {
        Ok(t) => t,
        Err(e) => {
            let status = e.status().as_u16();
            if matches!(status, 413 | 415) {
                let (reason, detail) = crate::governance::body_error_reason(&e);
                crate::governance::record_rejection(
                    &state,
                    &request_id,
                    &path,
                    status,
                    reason,
                    source_ip.as_deref(),
                    client.as_deref(),
                    key_prefix.as_deref(),
                    Some(&detail),
                )
                .await;
            }
            observe::emit(&observe::gateway_rejection(
                &request_id,
                &path,
                status,
                observe::Outcome::Completed,
                started.elapsed().as_millis() as u64,
            ));
            if let Some(u) = usage {
                u.finish(started, None, status);
            }
            return e.into_response_with_id(&request_id);
        }
    };

    // 3b. 主题2：请求模型（只读解析，失败不影响转发；取不到时由响应侧模型兜底）。
    if let Some(u) = usage.as_mut() {
        u.record.requested_model = requested_model(&decoded);
    }

    // 3b-2. 客户端能力后缀（`[1m]`）：上游不认，转发前剥掉。
    //       只在**真的带标记**时才解析并重写 body——其余请求保持逐字节原样，
    //       不为了一个罕见后缀把整条直通链路改成「解析-重发」。
    let decoded = crate::model_name::strip_model_suffix_from_body(decoded);

    // 3c. 选路 + 熔断 + 发送。三条入口共用 router::send：
    //     熔断按部署分键，失败按全局默认顺序换下一家。
    let group = requested_model(&decoded);
    if let Some(model) = group.as_deref() {
        if !crate::governance::model_visible(&state, usage.as_ref(), model) {
            observe::emit(&observe::gateway_rejection(
                &request_id,
                &path,
                404,
                observe::Outcome::Completed,
                started.elapsed().as_millis() as u64,
            ));
            if let Some(u) = usage {
                u.finish(started, None, 404);
            }
            return crate::governance::anthropic_error(
                &request_id,
                404,
                "not_found_error",
                "model not found",
            );
        }
        let identity = usage.as_ref().map(|u| {
            let resolved = &u.record.resolved;
            (
                resolved.organization.id.clone(),
                resolved.team_id.clone(),
                resolved.user_id.clone(),
                resolved.project_id.clone(),
                u.record.attributions.project.value.clone(),
                resolved.key.id.clone(),
                resolved.agent_id.clone(),
                u.record.customer_id.clone(),
            )
        });
        if let (
            Some((
                org_id,
                team_id,
                user_id,
                owner_project_id,
                attr_project_id,
                key_id,
                agent_id,
                customer_id,
            )),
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
                customer_id: customer_id.as_deref(),
            };
            match state.quotas.check_and_acquire(&registry, &scopes) {
                Ok(lease) => crate::governance::attach_lease(&mut usage, Some(lease)),
                Err(reject) => {
                    crate::governance::record_rejection(
                        &state,
                        &request_id,
                        &path,
                        429,
                        reject.reason(),
                        source_ip.as_deref(),
                        client.as_deref(),
                        key_prefix.as_deref(),
                        Some(reject.message()),
                    )
                    .await;
                    observe::emit(&observe::gateway_rejection(
                        &request_id,
                        &path,
                        429,
                        observe::Outcome::Completed,
                        started.elapsed().as_millis() as u64,
                    ));
                    if let Some(u) = usage {
                        u.finish(started, None, 429);
                    }
                    return crate::governance::anthropic_error(
                        &request_id,
                        429,
                        "rate_limit_error",
                        reject.message(),
                    );
                }
            }
        }
    }
    let send_started = std::time::Instant::now();
    let routed = crate::router::send(
        &state,
        &request_id,
        group.as_deref(),
        crate::registry::NativeFormat::AnthropicMessages,
        &|base, key, format| {
            (
                upstream_url(
                    &crate::router::endpoint_of(base, format),
                    parts.uri.query().unwrap_or(""),
                ),
                build_upstream_headers(&parts.headers, key, was_decoded),
                decoded.clone(),
            )
        },
    )
    .await;
    let crate::router::Routed {
        outcome,
        attempts,
        endpoint_id,
        upstream_host,
    } = routed;
    // 主题3：一次客户端请求只记录一次结果（send 内部重试不重复计数）。
    // 拿到响应头即算存活（含 4xx/5xx）；拿不到才算失败。
    if let Some(u) = usage.as_mut() {
        u.record.served = attempts.iter().any(|a| a.outcome == "served");
        u.record.attempts = attempts;
        u.record.endpoint_id = endpoint_id;
        u.record.upstream_host = upstream_host;
    }
    let outcome = match outcome {
        crate::router::Outcome::Unavailable => {
            observe::emit(&observe::gateway_rejection(
                &request_id,
                &path,
                503,
                observe::Outcome::Completed,
                started.elapsed().as_millis() as u64,
            ));
            if let Some(u) = usage {
                u.finish(started, None, 503);
            }
            return circuit_open_response(&request_id);
        }
        crate::router::Outcome::Failed(error) => Err(error),
        crate::router::Outcome::Served {
            permit, response, ..
        } => Ok((response, permit)),
    };
    match outcome {
        Ok((resp, permit)) => {
            // upstream_ms = 发出请求 → 收到上游响应头。
            let upstream_ms = send_started.elapsed().as_millis() as u64;
            crate::forward::relay(
                resp,
                request_id,
                path,
                started,
                upstream_ms,
                crate::registry::NativeFormat::AnthropicMessages,
                RequestContext { usage, permit },
            )
            .await
        }
        Err(e) => {
            // 没拿到响应头 → 没有 upstream_ms，客户端收到网关 502。
            observe::emit(&observe::gateway_rejection(
                &request_id,
                &path,
                502,
                observe::Outcome::UpstreamError,
                started.elapsed().as_millis() as u64,
            ));
            // 主题2：没有 Served attempt → provider 为 null；请求模型已知，落一条 502 事件。
            if let Some(u) = usage {
                u.finish(started, None, 502);
            }
            e.into_response_with_id(&request_id)
        }
    }
}

fn requested_model(body: &Bytes) -> Option<String> {
    serde_json::from_slice::<serde_json::Value>(body)
        .ok()?
        .get("model")?
        .as_str()
        .map(str::to_string)
}
