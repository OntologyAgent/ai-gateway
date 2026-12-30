//! #349 OpenAI Chat 上游承接 Anthropic MCP 工具：网关侧 MCP 桥接与工具循环。
//!
//! 只在入口检测到 MCP connector 声明且选路分支固定为桥接时进入：校验声明与仅 HTTPS 地址、
//! 按声明顺序发现工具、按启用范围映射成普通函数工具、执行上游发起的桥接工具调用循环，
//! 以 Anthropic `mcp_tool_use` / `mcp_tool_result` 块形状（含 SSE）返回，一次客户端请求
//! 只记一条观测与一条用量事件（各轮用量累加）。

pub mod client;
pub mod declaration;
pub mod error;
pub mod governance;
pub mod mapping;
pub mod policy;
pub mod protocol;

#[cfg(test)]
mod test_support;

use std::collections::{HashMap, HashSet};
use std::time::Instant;

use axum::{
    body::{Body, Bytes},
    http::{header, HeaderValue, StatusCode},
    response::{IntoResponse, Response},
};
use serde_json::{json, Map, Value};
use tokio::sync::mpsc;

use crate::anthropic_chat::request::to_chat_request_with_bridge;
use crate::anthropic_chat::response::{convert_non_stream, error_body, ConvertedAnthropic};
use crate::app::{AppState, UsageContext};
use crate::auth::with_request_id;
use crate::circuit::Permit;
use crate::observe::{self, Outcome, RequestObservation};
use crate::pipeline;
use crate::registry::{Endpoint, NativeFormat};
use crate::router::{self, Outcome as RouterOutcome, Routed};
use crate::secret::SecretString;
use crate::usage::{AttemptRecord, CircuitProbe, McpToolCallRecord, TokenUsage};
use crate::wire::diagnostics::emit_all;
use crate::wire::headers::build_openai_headers;

use client::{DiscoveredServer, McpTool, ToolCallOutput};
use error::BridgeErrorKind;
use mapping::{MappedTool, ToolMapping};
use protocol::{
    from_converted_message, parse_stream_round, RoundResult, RoundToolCall, UsageDelta, UsageTotals,
};

/// 请求是否带 MCP connector 声明（`mcp_servers` 非空数组，或 `tools` 含 `mcp_toolset`）。
pub fn has_mcp_declaration(request: &Value) -> bool {
    declaration::has_mcp_declaration(request)
}

/// 入口交给桥接分支的一次请求。
pub struct BridgeInput {
    pub state: AppState,
    pub request_id: String,
    pub path: String,
    pub started: Instant,
    pub send_started: Instant,
    pub request_model: Option<String>,
    pub request: Value,
    pub candidates: Vec<Endpoint>,
    pub usage: Option<UsageContext>,
}

/// 桥接分支入口：校验 → 发现 → 转换 → 非流式循环或流式驱动。
pub async fn handle_bridge(input: BridgeInput) -> Response {
    let BridgeInput {
        state,
        request_id,
        path,
        started,
        send_started,
        request_model,
        request,
        candidates,
        mut usage,
    } = input;
    // #352：进入桥接分支的请求一律记桥接计数（连接前失败记 0，非桥接才是空值）。
    if let Some(record) = usage.as_mut() {
        record.record.mcp_rounds = Some(0);
        record.record.mcp_tool_calls = Some(0);
    }
    let stream = request
        .get("stream")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let decls = match declaration::parse_declaration(&request) {
        Ok(decls) => decls,
        Err(kind) => {
            return fail_json(
                &request_id,
                &path,
                started,
                kind.status(),
                kind.body(),
                usage,
            );
        }
    };
    let (policy, mut runtimes) = match governance::prepare_servers(&state, &decls).await {
        Ok(prepared) => prepared,
        Err(kind) => {
            return fail_bridge_error(&request_id, &path, started, kind, stream, usage, None);
        }
    };
    let mut discovered = Vec::with_capacity(decls.len());
    for (index, decl) in decls.iter().enumerate() {
        let runtime = &mut runtimes[index];
        let breaker = runtime.circuits.for_key(&runtime.origin);
        let permit = runtime.permit.take();
        match client::discover_server_managed(
            &runtime.client,
            decl,
            runtime.token.as_ref(),
            runtime.limits,
        )
        .await
        {
            Ok(server) => {
                breaker.record_success();
                drop(permit);
                discovered.push(server);
            }
            Err(kind) => {
                breaker.record_failure();
                drop(permit);
                return fail_bridge_error(&request_id, &path, started, kind, stream, usage, None);
            }
        }
    }
    let ordinary_tools = mapping::ordinary_tool_names(&request);
    let tools_by_server: Vec<Vec<McpTool>> = discovered
        .iter()
        .map(|server| server.tools.clone())
        .collect();
    let tool_mapping = mapping::build_mapping(&decls, &tools_by_server, &ordinary_tools);
    let bridge_context = tool_mapping.context();
    let base_body = match to_chat_request_with_bridge(&request, Some(&bridge_context)) {
        Ok(converted) => {
            crate::anthropic_chat::emit_all(&converted.diagnostics);
            converted.body
        }
        Err(error) => {
            crate::anthropic_chat::emit_all(&error.diagnostics);
            return fail_json(
                &request_id,
                &path,
                started,
                400,
                error_body("invalid_request_error", error.message),
                usage,
            );
        }
    };
    let request_model = request_model
        .filter(|model| !model.is_empty())
        .or_else(|| {
            base_body
                .get("model")
                .and_then(Value::as_str)
                .map(str::to_string)
        })
        .unwrap_or_default();
    let session = BridgeSession {
        state,
        request_id,
        path,
        started,
        send_started,
        request_model,
        base_body,
        candidates,
        discovered,
        runtimes,
        max_tool_rounds: policy.max_tool_rounds,
        mapping: tool_mapping,
        ordinary_tools,
        next_rpc_id: 0,
        executed: HashMap::new(),
        accounting: Accounting {
            mcp_rounds: Some(0),
            ..Accounting::default()
        },
        first_byte_at: None,
        usage,
    };
    if stream {
        session.start_stream()
    } else {
        session.run_non_stream().await
    }
}

/// 多轮累计：用量、尝试小票、接入点信息与首个上游响应头时刻。
#[derive(Default)]
struct Accounting {
    totals: UsageTotals,
    attempts: Vec<AttemptRecord>,
    /// #279：多轮实际向上游发出的尝试总数与半开探测归一结果。
    upstream_attempts: u64,
    circuit_probe: Option<CircuitProbe>,
    endpoint_id: Option<String>,
    upstream_host: Option<String>,
    served: bool,
    served_model: Option<String>,
    first_headers_ms: Option<u64>,
    /// #352：桥接请求的实际上游轮数（含最终回答轮）。
    mcp_rounds: Option<u64>,
    /// #352：实际执行/尝试的 MCP 工具调用明细。
    mcp_calls: Vec<McpToolCallRecord>,
}

impl Accounting {
    fn merge_round(
        &mut self,
        attempts: &[AttemptRecord],
        upstream_attempts: u64,
        circuit_probe: Option<CircuitProbe>,
    ) {
        for attempt in attempts {
            let index = self.attempts.len() as u32;
            self.attempts.push(AttemptRecord {
                index,
                outcome: attempt.outcome.clone(),
            });
        }
        self.upstream_attempts += upstream_attempts;
        if let Some(probe) = circuit_probe {
            self.circuit_probe = Some(
                self.circuit_probe
                    .map_or(probe, |existing| existing.merge(probe)),
            );
        }
    }

    fn add_usage(&mut self, delta: UsageDelta) {
        self.totals.add(delta);
    }

    fn apply(&self, usage: &mut Option<UsageContext>) {
        let Some(record) = usage.as_mut() else {
            return;
        };
        record.record.served = self.served;
        record.record.attempts = self.attempts.clone();
        record.record.upstream_attempts = self.upstream_attempts;
        record.record.circuit_probe = self.circuit_probe;
        record.record.endpoint_id = self.endpoint_id.clone();
        record.record.upstream_host = self.upstream_host.clone();
        if let Some(model) = &self.served_model {
            record.record.served_model = Some(model.clone());
        }
        if self.totals.seen {
            record.record.usage = TokenUsage {
                tokens_in: Some(self.totals.input),
                tokens_out: Some(self.totals.output),
                cached_tokens: if self.totals.seen_cache {
                    Some(self.totals.cache)
                } else {
                    None
                },
            };
        }
        record.record.mcp_rounds = self.mcp_rounds;
        record.record.mcp_tool_calls = self.mcp_rounds.map(|_| self.mcp_calls.len() as u64);
        record.record.mcp_tool_calls_detail = self.mcp_calls.clone();
    }
}

struct ClassifiedCall {
    call: RoundToolCall,
    mapped: Option<MappedTool>,
}

enum RoundFailure {
    Unavailable,
    Unreachable,
    BodyRead,
    Internal,
    ConvertedError { status: u16, body: Vec<u8> },
    StreamError { error_type: String, message: String },
}

impl RoundFailure {
    fn non_stream_response(self) -> (u16, Vec<u8>, Outcome) {
        match self {
            Self::Unavailable => (
                503,
                error_body("circuit_open", "upstream circuit is open"),
                Outcome::UpstreamError,
            ),
            Self::Unreachable => (
                502,
                error_body("api_error", "upstream unreachable"),
                Outcome::UpstreamError,
            ),
            Self::BodyRead => (
                502,
                error_body("api_error", "upstream response body could not be read"),
                Outcome::UpstreamError,
            ),
            Self::Internal => (
                502,
                error_body("api_error", "upstream request failed"),
                Outcome::UpstreamError,
            ),
            Self::ConvertedError { status, body } => (status, body, Outcome::Completed),
            Self::StreamError {
                error_type,
                message,
            } => (
                502,
                error_body(&error_type, &message),
                Outcome::UpstreamError,
            ),
        }
    }

    fn stream_message(self) -> (String, String) {
        match self {
            Self::Unavailable => (
                "circuit_open".to_string(),
                "upstream circuit is open".to_string(),
            ),
            Self::Unreachable => ("api_error".to_string(), "upstream unreachable".to_string()),
            Self::BodyRead => (
                "api_error".to_string(),
                "upstream response body could not be read".to_string(),
            ),
            Self::Internal => (
                "api_error".to_string(),
                "upstream request failed".to_string(),
            ),
            Self::ConvertedError { body, .. } => envelope_error(&body),
            Self::StreamError {
                error_type,
                message,
            } => (error_type, message),
        }
    }
}

struct BridgeSession {
    state: AppState,
    request_id: String,
    path: String,
    started: Instant,
    send_started: Instant,
    request_model: String,
    base_body: Value,
    candidates: Vec<Endpoint>,
    discovered: Vec<DiscoveredServer>,
    /// #352：与 discovered 同序的受治理服务器运行时（固定解析客户端、令牌、熔断、时限）。
    runtimes: Vec<governance::ServerRuntime>,
    /// #352：本次请求允许的最大上游轮数。
    max_tool_rounds: u32,
    mapping: ToolMapping,
    ordinary_tools: HashSet<String>,
    next_rpc_id: u64,
    executed: HashMap<String, ToolCallOutput>,
    accounting: Accounting,
    first_byte_at: Option<Instant>,
    usage: Option<UsageContext>,
}

impl BridgeSession {
    fn round_body(&self, tail: &[Value]) -> Option<Bytes> {
        let mut body = self.base_body.clone();
        if !tail.is_empty() {
            let mut messages = body
                .get("messages")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default();
            messages.extend(tail.iter().cloned());
            body["messages"] = Value::Array(messages);
        }
        serde_json::to_vec(&body).ok().map(Bytes::from)
    }

    async fn route_round(
        &mut self,
        payload: Bytes,
    ) -> Result<(reqwest::Response, Permit), RoundFailure> {
        let routed = {
            let state = &self.state;
            let request_id = self.request_id.as_str();
            let list: Vec<&Endpoint> = self.candidates().collect();
            let build = |base: &str, key: &SecretString, format: NativeFormat| {
                (
                    router::endpoint_of(base, format),
                    build_openai_headers(key),
                    payload.clone(),
                )
            };
            router::send_selected(state, request_id, &list, &build).await
        };
        let Routed {
            outcome,
            attempts,
            upstream_attempts,
            circuit_probe,
            endpoint_id,
            upstream_host,
        } = routed;
        self.accounting
            .merge_round(&attempts, upstream_attempts, circuit_probe);
        match outcome {
            RouterOutcome::Unavailable => Err(RoundFailure::Unavailable),
            RouterOutcome::Failed(_) => Err(RoundFailure::Unreachable),
            RouterOutcome::Served {
                format: _,
                permit,
                response,
            } => {
                self.accounting.served = true;
                self.accounting.endpoint_id = endpoint_id;
                self.accounting.upstream_host = upstream_host;
                if self.accounting.first_headers_ms.is_none() {
                    self.accounting.first_headers_ms =
                        Some(self.send_started.elapsed().as_millis() as u64);
                }
                Ok((response, permit))
            }
        }
    }

    fn candidates(&self) -> impl Iterator<Item = &Endpoint> {
        self.candidates.iter()
    }

    async fn send_non_stream_round(&mut self, tail: &[Value]) -> Result<RoundResult, RoundFailure> {
        let payload = self.round_body(tail).ok_or(RoundFailure::Internal)?;
        let (response, permit) = self.route_round(payload).await?;
        let status = response.status().as_u16();
        let bytes = response.bytes().await.map_err(|_| RoundFailure::BodyRead)?;
        drop(permit);
        match convert_non_stream(status, &bytes, Some(&self.request_model)) {
            ConvertedAnthropic::Message { body, diagnostics } => {
                emit_all(&diagnostics);
                let value: Value =
                    serde_json::from_slice(&body).map_err(|_| RoundFailure::Internal)?;
                Ok(from_converted_message(&value))
            }
            ConvertedAnthropic::Error {
                status,
                body,
                diagnostics,
            } => {
                emit_all(&diagnostics);
                Err(RoundFailure::ConvertedError { status, body })
            }
        }
    }

    async fn send_stream_round(&mut self, tail: &[Value]) -> Result<RoundResult, RoundFailure> {
        let payload = self.round_body(tail).ok_or(RoundFailure::Internal)?;
        let (response, permit) = self.route_round(payload).await?;
        let status = response.status().as_u16();
        let content_type = response
            .headers()
            .get("content-type")
            .and_then(|value| value.to_str().ok())
            .map(str::to_string);
        let bytes = response.bytes().await.map_err(|_| RoundFailure::BodyRead)?;
        drop(permit);
        if !(200..300).contains(&status) {
            return Err(converted_upstream_failure(
                status,
                &bytes,
                &self.request_model,
            ));
        }
        if content_type
            .as_deref()
            .is_some_and(|value| value.to_ascii_lowercase().contains("text/event-stream"))
        {
            parse_stream_round(&bytes).map_err(|error| RoundFailure::StreamError {
                error_type: error.error_type,
                message: error.message,
            })
        } else {
            match convert_non_stream(status, &bytes, Some(&self.request_model)) {
                ConvertedAnthropic::Message { body, diagnostics } => {
                    emit_all(&diagnostics);
                    let value: Value =
                        serde_json::from_slice(&body).map_err(|_| RoundFailure::Internal)?;
                    Ok(from_converted_message(&value))
                }
                ConvertedAnthropic::Error { body, .. } => {
                    let (error_type, message) = envelope_error(&body);
                    Err(RoundFailure::StreamError {
                        error_type,
                        message,
                    })
                }
            }
        }
    }

    fn classify_calls(
        &self,
        tool_calls: Vec<RoundToolCall>,
    ) -> Result<Vec<ClassifiedCall>, BridgeErrorKind> {
        let mut calls = Vec::with_capacity(tool_calls.len());
        for call in tool_calls {
            let mapped = self.mapping.lookup(&call.name).cloned();
            if mapped.is_some() {
                calls.push(ClassifiedCall { call, mapped });
            } else if self.ordinary_tools.contains(&call.name) {
                calls.push(ClassifiedCall { call, mapped: None });
            } else {
                return Err(BridgeErrorKind::ToolNotFound);
            }
        }
        Ok(calls)
    }

    async fn execute_bridge_calls(
        &mut self,
        calls: &[ClassifiedCall],
    ) -> Result<Vec<Option<ToolCallOutput>>, BridgeErrorKind> {
        let mut outputs = Vec::with_capacity(calls.len());
        for classified in calls {
            if let Some(mapped) = &classified.mapped {
                let output = self
                    .execute_tool_call(&classified.call.id, mapped, &classified.call.input)
                    .await?;
                outputs.push(Some(output));
            } else {
                outputs.push(None);
            }
        }
        Ok(outputs)
    }

    async fn execute_tool_call(
        &mut self,
        upstream_call_id: &str,
        mapped: &MappedTool,
        input: &Value,
    ) -> Result<ToolCallOutput, BridgeErrorKind> {
        let round = self.accounting.mcp_rounds.unwrap_or(0);
        let cache_key = format!("{round}:{upstream_call_id}");
        if let Some(cached) = self.executed.get(&cache_key) {
            return Ok(cached.clone());
        }
        let server = self
            .discovered
            .get(mapped.server_index)
            .cloned()
            .ok_or(BridgeErrorKind::ExecutionFailed)?;
        let (client, token, limits, circuits, origin) = {
            let runtime = self
                .runtimes
                .get(mapped.server_index)
                .ok_or(BridgeErrorKind::ExecutionFailed)?;
            (
                runtime.client.clone(),
                runtime.token.clone(),
                runtime.limits,
                runtime.circuits.clone(),
                runtime.origin.clone(),
            )
        };
        let breaker = circuits.for_key(&origin);
        let permit = breaker.allow();
        if !permit.allowed {
            return Err(BridgeErrorKind::CircuitOpen);
        }
        self.next_rpc_id += 1;
        let rpc_id = self.next_rpc_id;
        let started = Instant::now();
        let result = client::call_tool_managed(
            &client,
            &server,
            token.as_ref(),
            rpc_id,
            &mapped.tool_name,
            input,
            limits,
        )
        .await;
        let duration_ms = started.elapsed().as_millis() as u64;
        let outcome = match &result {
            Ok(_) => "ok".to_string(),
            Err(kind) => mcp_outcome_code(*kind).to_string(),
        };
        let call_index = self.accounting.mcp_calls.len() as u32;
        self.accounting.mcp_calls.push(McpToolCallRecord {
            call_index,
            round: round as u32,
            server_name: mapped.server_name.clone(),
            tool_name: mapped.tool_name.clone(),
            outcome,
            duration_ms,
        });
        match result {
            Ok(output) => {
                breaker.record_success();
                drop(permit);
                self.executed.insert(cache_key, output.clone());
                Ok(output)
            }
            Err(kind) => {
                breaker.record_failure();
                drop(permit);
                Err(kind)
            }
        }
    }

    async fn run_non_stream(mut self) -> Response {
        let mut content: Vec<Value> = Vec::new();
        let mut tail: Vec<Value> = Vec::new();
        let mut first_id: Option<String> = None;
        let mut first_model: Option<String> = None;
        let stop_reason = loop {
            let round = match self.send_non_stream_round(&tail).await {
                Ok(round) => round,
                Err(failure) => return self.finish_round_failure(failure),
            };
            self.accounting.mcp_rounds =
                Some(self.accounting.mcp_rounds.unwrap_or(0).saturating_add(1));
            self.accounting.add_usage(round.usage);
            if let Some(model) = &round.model {
                self.accounting.served_model = Some(model.clone());
            }
            if first_id.is_none() {
                first_id = round.id.clone();
            }
            if first_model.is_none() {
                first_model = round.model.clone();
            }
            if round.tool_calls.is_empty() {
                if !round.text.is_empty() {
                    content.push(json!({"type": "text", "text": round.text}));
                }
                break round.stop_reason.clone();
            }
            let calls = match self.classify_calls(round.tool_calls.clone()) {
                Ok(calls) => calls,
                Err(kind) => return self.finish_bridge_failure(kind),
            };
            let has_ordinary = calls.iter().any(|classified| classified.mapped.is_none());
            let outputs = match self.execute_bridge_calls(&calls).await {
                Ok(outputs) => outputs,
                Err(kind) => return self.finish_bridge_failure(kind),
            };
            if !round.text.is_empty() {
                content.push(json!({"type": "text", "text": round.text}));
            }
            let mut use_ids: Vec<Option<String>> = vec![None; calls.len()];
            for (index, classified) in calls.iter().enumerate() {
                if let Some(mapped) = &classified.mapped {
                    let id = new_mcp_tool_id();
                    use_ids[index] = Some(id.clone());
                    content.push(json!({
                        "type": "mcp_tool_use",
                        "id": id,
                        "name": mapped.tool_name,
                        "server_name": mapped.server_name,
                        "input": classified.call.input
                    }));
                }
            }
            for (index, classified) in calls.iter().enumerate() {
                if classified.mapped.is_some() {
                    if let (Some(id), Some(output)) = (&use_ids[index], &outputs[index]) {
                        content.push(json!({
                            "type": "mcp_tool_result",
                            "tool_use_id": id,
                            "is_error": false,
                            "content": output.text_blocks
                        }));
                    }
                }
            }
            if has_ordinary {
                for classified in &calls {
                    if classified.mapped.is_none() {
                        content.push(json!({
                            "type": "tool_use",
                            "id": classified.call.id,
                            "name": classified.call.name,
                            "input": classified.call.input
                        }));
                    }
                }
                break "tool_use".to_string();
            }
            if self.accounting.mcp_rounds.unwrap_or(0) >= u64::from(self.max_tool_rounds) {
                return self.finish_bridge_failure(BridgeErrorKind::RoundLimitExceeded);
            }
            tail.extend(build_tail_messages(&calls, &outputs, &round.text));
        };
        let response = json!({
            "id": first_id.unwrap_or_default(),
            "type": "message",
            "role": "assistant",
            "model": first_model.unwrap_or_else(|| self.request_model.clone()),
            "content": content,
            "stop_reason": stop_reason,
            "stop_sequence": Value::Null,
            "usage": self.accounting.totals.anthropic_usage()
        });
        self.finish_non_stream_success(response)
    }

    fn finish_round_failure(mut self, failure: RoundFailure) -> Response {
        let upstream_ms = self.accounting.first_headers_ms;
        let (status, body, outcome) = failure.non_stream_response();
        self.accounting.apply(&mut self.usage);
        let request_id = self.request_id.clone();
        pipeline::settle(
            &request_id,
            &self.path,
            self.started,
            status,
            upstream_ms,
            outcome,
            self.usage,
        );
        json_response(&request_id, status, body)
    }

    fn finish_bridge_failure(mut self, kind: BridgeErrorKind) -> Response {
        let upstream_ms = self.accounting.first_headers_ms;
        self.accounting.apply(&mut self.usage);
        let request_id = self.request_id.clone();
        pipeline::settle(
            &request_id,
            &self.path,
            self.started,
            kind.status(),
            upstream_ms,
            Outcome::Completed,
            self.usage,
        );
        json_response(&request_id, kind.status(), kind.body())
    }

    fn finish_non_stream_success(mut self, response: Value) -> Response {
        let upstream_ms = self.accounting.first_headers_ms;
        self.accounting.apply(&mut self.usage);
        let request_id = self.request_id.clone();
        pipeline::settle(
            &request_id,
            &self.path,
            self.started,
            200,
            upstream_ms,
            Outcome::Completed,
            self.usage,
        );
        let body = serde_json::to_vec(&response).unwrap_or_default();
        json_response(&request_id, 200, body)
    }

    fn start_stream(self) -> Response {
        let request_id = self.request_id.clone();
        let (tx, rx) = mpsc::channel::<Result<Bytes, std::io::Error>>(64);
        tokio::spawn(async move {
            let mut session = self;
            let outcome = session.drive_stream(&tx).await;
            let upstream_ms = session.accounting.first_headers_ms;
            session.accounting.apply(&mut session.usage);
            let request_id = session.request_id.clone();
            settle_stream_once(
                &request_id,
                &session.path,
                session.started,
                upstream_ms,
                session.first_byte_at,
                outcome,
                session.usage,
            );
        });
        let stream = futures_util::stream::unfold(rx, |mut rx| async move {
            rx.recv().await.map(|item| (item, rx))
        });
        let mut response = Response::new(Body::from_stream(stream));
        response.headers_mut().insert(
            header::CONTENT_TYPE,
            HeaderValue::from_static("text/event-stream"),
        );
        response
            .headers_mut()
            .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
        with_request_id(response, &request_id)
    }

    async fn drive_stream(&mut self, tx: &mpsc::Sender<Result<Bytes, std::io::Error>>) -> Outcome {
        let mut next_block: u32 = 0;
        let mut tail: Vec<Value> = Vec::new();
        let mut started = false;
        loop {
            let round = match self.send_stream_round(&tail).await {
                Ok(round) => round,
                Err(failure) => {
                    let (error_type, message) = failure.stream_message();
                    return fail_stream(tx, &error_type, &message).await;
                }
            };
            self.accounting.mcp_rounds =
                Some(self.accounting.mcp_rounds.unwrap_or(0).saturating_add(1));
            self.accounting.add_usage(round.usage);
            if let Some(model) = &round.model {
                self.accounting.served_model = Some(model.clone());
            }
            if !started {
                started = true;
                let id = round.id.clone().unwrap_or_default();
                let model = round
                    .model
                    .clone()
                    .unwrap_or_else(|| self.request_model.clone());
                if self.first_byte_at.is_none() {
                    self.first_byte_at = Some(Instant::now());
                }
                if !send_frame(tx, message_start_frame(&id, &model)).await {
                    return Outcome::ClientDisconnected;
                }
            }
            if !round.text.is_empty() {
                let index = next_block;
                next_block += 1;
                if !send_frame(tx, text_block_start(index)).await {
                    return Outcome::ClientDisconnected;
                }
                if round.text_chunks.is_empty() {
                    if !send_frame(tx, text_delta(index, &round.text)).await {
                        return Outcome::ClientDisconnected;
                    }
                } else {
                    for chunk in &round.text_chunks {
                        if !send_frame(tx, text_delta(index, chunk)).await {
                            return Outcome::ClientDisconnected;
                        }
                    }
                }
                if !send_frame(tx, block_stop(index)).await {
                    return Outcome::ClientDisconnected;
                }
            }
            if round.tool_calls.is_empty() {
                if !send_frame(tx, self.message_delta_frame(&round.stop_reason)).await {
                    return Outcome::ClientDisconnected;
                }
                if !send_frame(tx, frame("message_stop", json!({"type": "message_stop"}))).await {
                    return Outcome::ClientDisconnected;
                }
                return Outcome::Completed;
            }
            let calls = match self.classify_calls(round.tool_calls.clone()) {
                Ok(calls) => calls,
                Err(kind) => return fail_stream(tx, kind.error_type(), kind.message()).await,
            };
            let has_ordinary = calls.iter().any(|classified| classified.mapped.is_none());
            let mut uses: Vec<Option<StreamUse>> = Vec::with_capacity(calls.len());
            let mut open_uses: Vec<u32> = Vec::new();
            for classified in &calls {
                if let Some(mapped) = &classified.mapped {
                    let index = next_block;
                    next_block += 1;
                    let id = new_mcp_tool_id();
                    let start = frame(
                        "content_block_start",
                        json!({
                            "type": "content_block_start",
                            "index": index,
                            "content_block": {
                                "type": "mcp_tool_use",
                                "id": id,
                                "name": mapped.tool_name,
                                "server_name": mapped.server_name,
                                "input": {}
                            }
                        }),
                    );
                    if !send_frame(tx, start).await {
                        return Outcome::ClientDisconnected;
                    }
                    let partial = serde_json::to_string(&classified.call.input)
                        .unwrap_or_else(|_| "{}".to_string());
                    if !send_frame(tx, input_json_delta(index, &partial)).await {
                        return Outcome::ClientDisconnected;
                    }
                    uses.push(Some(StreamUse { id }));
                    open_uses.push(index);
                } else {
                    uses.push(None);
                }
            }
            for index in open_uses {
                if !send_frame(tx, block_stop(index)).await {
                    return Outcome::ClientDisconnected;
                }
            }
            let outputs = match self.execute_bridge_calls(&calls).await {
                Ok(outputs) => outputs,
                Err(kind) => return fail_stream(tx, kind.error_type(), kind.message()).await,
            };
            for (index, classified) in calls.iter().enumerate() {
                if classified.mapped.is_some() {
                    if let (Some(use_block), Some(output)) =
                        (uses[index].as_ref(), outputs[index].as_ref())
                    {
                        let block_index = next_block;
                        next_block += 1;
                        let start = frame(
                            "content_block_start",
                            json!({
                                "type": "content_block_start",
                                "index": block_index,
                                "content_block": {
                                    "type": "mcp_tool_result",
                                    "tool_use_id": use_block.id,
                                    "is_error": false,
                                    "content": output.text_blocks
                                }
                            }),
                        );
                        if !send_frame(tx, start).await {
                            return Outcome::ClientDisconnected;
                        }
                        if !send_frame(tx, block_stop(block_index)).await {
                            return Outcome::ClientDisconnected;
                        }
                    }
                }
            }
            if has_ordinary {
                for classified in &calls {
                    if classified.mapped.is_none() {
                        let index = next_block;
                        next_block += 1;
                        let start = frame(
                            "content_block_start",
                            json!({
                                "type": "content_block_start",
                                "index": index,
                                "content_block": {
                                    "type": "tool_use",
                                    "id": classified.call.id,
                                    "name": classified.call.name,
                                    "input": {}
                                }
                            }),
                        );
                        if !send_frame(tx, start).await {
                            return Outcome::ClientDisconnected;
                        }
                        let partial = serde_json::to_string(&classified.call.input)
                            .unwrap_or_else(|_| "{}".to_string());
                        if !send_frame(tx, input_json_delta(index, &partial)).await {
                            return Outcome::ClientDisconnected;
                        }
                        if !send_frame(tx, block_stop(index)).await {
                            return Outcome::ClientDisconnected;
                        }
                    }
                }
                if !send_frame(tx, self.message_delta_frame("tool_use")).await {
                    return Outcome::ClientDisconnected;
                }
                if !send_frame(tx, frame("message_stop", json!({"type": "message_stop"}))).await {
                    return Outcome::ClientDisconnected;
                }
                return Outcome::Completed;
            }
            if self.accounting.mcp_rounds.unwrap_or(0) >= u64::from(self.max_tool_rounds) {
                let kind = BridgeErrorKind::RoundLimitExceeded;
                return fail_stream(tx, kind.error_type(), kind.message()).await;
            }
            tail.extend(build_tail_messages(&calls, &outputs, &round.text));
        }
    }

    fn message_delta_frame(&self, stop_reason: &str) -> String {
        let mut usage = Map::new();
        if let Some(object) = self
            .accounting
            .totals
            .anthropic_usage()
            .as_object()
            .cloned()
        {
            usage = object;
        }
        if !usage.contains_key("output_tokens") {
            usage.insert("output_tokens".to_string(), json!(0));
        }
        frame(
            "message_delta",
            json!({
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason, "stop_sequence": null},
                "usage": Value::Object(usage)
            }),
        )
    }
}

struct StreamUse {
    id: String,
}

fn build_tail_messages(
    calls: &[ClassifiedCall],
    outputs: &[Option<ToolCallOutput>],
    round_text: &str,
) -> Vec<Value> {
    let mut tail = Vec::new();
    let tool_calls: Vec<Value> = calls
        .iter()
        .map(|classified| {
            let arguments =
                serde_json::to_string(&classified.call.input).unwrap_or_else(|_| "{}".to_string());
            json!({
                "id": classified.call.id,
                "type": "function",
                "function": {
                    "name": classified.call.name,
                    "arguments": arguments
                }
            })
        })
        .collect();
    let mut assistant = Map::new();
    assistant.insert("role".to_string(), json!("assistant"));
    assistant.insert(
        "content".to_string(),
        if round_text.is_empty() {
            Value::Null
        } else {
            json!(round_text)
        },
    );
    assistant.insert("tool_calls".to_string(), Value::Array(tool_calls));
    tail.push(Value::Object(assistant));
    for (index, classified) in calls.iter().enumerate() {
        if classified.mapped.is_some() {
            let content = outputs
                .get(index)
                .and_then(|output| output.as_ref())
                .map(|output| output.text.clone())
                .unwrap_or_default();
            tail.push(json!({
                "role": "tool",
                "tool_call_id": classified.call.id,
                "content": content
            }));
        }
    }
    tail
}

fn converted_upstream_failure(status: u16, bytes: &[u8], request_model: &str) -> RoundFailure {
    match convert_non_stream(status, bytes, Some(request_model)) {
        ConvertedAnthropic::Error {
            diagnostics, body, ..
        } => {
            emit_all(&diagnostics);
            let (error_type, message) = envelope_error(&body);
            RoundFailure::StreamError {
                error_type,
                message,
            }
        }
        ConvertedAnthropic::Message { body, .. } => {
            let (error_type, message) = envelope_error(&body);
            RoundFailure::StreamError {
                error_type,
                message,
            }
        }
    }
}

fn envelope_error(body: &[u8]) -> (String, String) {
    serde_json::from_slice::<Value>(body)
        .ok()
        .and_then(|value| value.get("error").cloned())
        .map(|error| {
            (
                error
                    .get("type")
                    .and_then(Value::as_str)
                    .unwrap_or("api_error")
                    .to_string(),
                error
                    .get("message")
                    .and_then(Value::as_str)
                    .unwrap_or("upstream request failed")
                    .to_string(),
            )
        })
        .unwrap_or_else(|| {
            (
                "api_error".to_string(),
                "upstream request failed".to_string(),
            )
        })
}

/// #352：工具调用明细里的稳定结果类别码（不泄露原始错误）。
fn mcp_outcome_code(kind: BridgeErrorKind) -> &'static str {
    match kind {
        BridgeErrorKind::AddressNotAllowed => "address_not_allowed",
        BridgeErrorKind::CredentialUnavailable => "credential_unavailable",
        BridgeErrorKind::RequestTimedOut => "timeout",
        BridgeErrorKind::CircuitOpen => "circuit_open",
        BridgeErrorKind::AuthFailed => "auth_failed",
        BridgeErrorKind::ToolNotFound => "tool_not_found",
        BridgeErrorKind::ConnectionFailed => "connection_failed",
        BridgeErrorKind::DiscoveryFailed => "discovery_failed",
        BridgeErrorKind::ExecutionFailed => "execution_failed",
        _ => "error",
    }
}

fn new_mcp_tool_id() -> String {
    format!("mcptoolu_{}", uuid::Uuid::new_v4().simple())
}

fn frame(event: &str, data: Value) -> String {
    format!(
        "event: {event}\ndata: {}\n\n",
        serde_json::to_string(&data).unwrap_or_else(|_| "{}".to_string())
    )
}

fn message_start_frame(id: &str, model: &str) -> String {
    frame(
        "message_start",
        json!({
            "type": "message_start",
            "message": {
                "id": id,
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [],
                "stop_reason": null,
                "stop_sequence": null,
                "usage": {"input_tokens": 0, "output_tokens": 0}
            }
        }),
    )
}

fn text_block_start(index: u32) -> String {
    frame(
        "content_block_start",
        json!({
            "type": "content_block_start",
            "index": index,
            "content_block": {"type": "text", "text": ""}
        }),
    )
}

fn text_delta(index: u32, text: &str) -> String {
    frame(
        "content_block_delta",
        json!({
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "text_delta", "text": text}
        }),
    )
}

fn input_json_delta(index: u32, partial: &str) -> String {
    frame(
        "content_block_delta",
        json!({
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "input_json_delta", "partial_json": partial}
        }),
    )
}

fn block_stop(index: u32) -> String {
    frame(
        "content_block_stop",
        json!({"type": "content_block_stop", "index": index}),
    )
}

async fn send_frame(tx: &mpsc::Sender<Result<Bytes, std::io::Error>>, frame: String) -> bool {
    tx.send(Ok(Bytes::from(frame))).await.is_ok()
}

async fn fail_stream(
    tx: &mpsc::Sender<Result<Bytes, std::io::Error>>,
    error_type: &str,
    message: &str,
) -> Outcome {
    let envelope = error_body(error_type, message);
    let frame = format!(
        "event: error\ndata: {}\n\n",
        String::from_utf8_lossy(&envelope)
    );
    let _ = tx.send(Ok(Bytes::from(frame))).await;
    Outcome::UpstreamError
}

fn json_response(request_id: &str, status: u16, body: Vec<u8>) -> Response {
    let response = (
        StatusCode::from_u16(status).unwrap_or(StatusCode::BAD_GATEWAY),
        [(header::CONTENT_TYPE, "application/json")],
        body,
    )
        .into_response();
    with_request_id(response, request_id)
}

fn sse_single_error_response(request_id: &str, error_type: &str, message: &str) -> Response {
    let envelope = error_body(error_type, message);
    let frame = format!(
        "event: error\ndata: {}\n\n",
        String::from_utf8_lossy(&envelope)
    );
    let mut response = Response::new(Body::from(frame));
    response.headers_mut().insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("text/event-stream"),
    );
    response
        .headers_mut()
        .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    with_request_id(response, request_id)
}

fn settle_stream_once(
    request_id: &str,
    path: &str,
    started: Instant,
    upstream_ms: Option<u64>,
    first_byte_at: Option<Instant>,
    outcome: Outcome,
    usage: Option<UsageContext>,
) {
    let first_byte_ms = first_byte_at.map(|at| at.duration_since(started).as_millis() as u64);
    observe::emit(&RequestObservation {
        request_id: request_id.to_string(),
        path: path.to_string(),
        stream: true,
        status: 200,
        upstream_ms,
        total_ms: started.elapsed().as_millis() as u64,
        first_byte_ms,
        outcome,
    });
    if let Some(usage) = usage {
        usage.finish(started, first_byte_ms, 200);
    }
}

fn fail_json(
    request_id: &str,
    path: &str,
    started: Instant,
    status: u16,
    body: Vec<u8>,
    usage: Option<UsageContext>,
) -> Response {
    pipeline::settle(
        request_id,
        path,
        started,
        status,
        None,
        Outcome::Completed,
        usage,
    );
    json_response(request_id, status, body)
}

fn fail_bridge_error(
    request_id: &str,
    path: &str,
    started: Instant,
    kind: BridgeErrorKind,
    stream: bool,
    usage: Option<UsageContext>,
    upstream_ms: Option<u64>,
) -> Response {
    if stream {
        settle_stream_once(
            request_id,
            path,
            started,
            upstream_ms,
            None,
            Outcome::UpstreamError,
            usage,
        );
        return sse_single_error_response(request_id, kind.error_type(), kind.message());
    }
    pipeline::settle(
        request_id,
        path,
        started,
        kind.status(),
        upstream_ms,
        Outcome::Completed,
        usage,
    );
    json_response(request_id, kind.status(), kind.body())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::mcp_bridge::declaration::{ServerDecl, Toolset};
    use crate::mcp_bridge::test_support::{
        sse_chat_text, sse_chat_tool_calls, test_endpoint, test_http_client, test_state,
        test_usage, MockMcp, MockMcpConfig, MockToolReply, MockUpstream, MockUpstreamReply,
    };
    use http_body_util::BodyExt;
    use serde_json::Map;

    fn weather_tool() -> Value {
        json!({
            "name": "weather",
            "description": "查询城市天气",
            "inputSchema": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"]
            }
        })
    }

    fn weather_mcp(reply: MockToolReply) -> MockMcpConfig {
        MockMcpConfig::default()
            .with_tools(vec![weather_tool()])
            .with_reply("weather", reply)
    }

    async fn discovered_mcp(cfg: MockMcpConfig) -> (MockMcp, DiscoveredServer) {
        let mcp = MockMcp::start(cfg).await;
        let decl = ServerDecl {
            name: "srv".to_string(),
            url: mcp.url(),
            authorization_token: Some("tok".to_string()),
            toolset: Toolset {
                default_enabled: Some(true),
                configs: Map::new(),
            },
        };
        let server = client::discover_server(&test_http_client(), &decl)
            .await
            .expect("发现工具");
        (mcp, server)
    }

    fn base_request(stream: bool) -> Value {
        json!({
            "model": "mcp-group",
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "hi"}],
            "stream": stream
        })
    }

    fn with_ordinary(mut request: Value) -> Value {
        request["tools"] = json!([{
            "name": "local_calc",
            "description": "本地计算",
            "input_schema": {
                "type": "object",
                "properties": {"expr": {"type": "string"}}
            }
        }]);
        request
    }

    fn build_session(
        upstream: &MockUpstream,
        server: DiscoveredServer,
        request: Value,
        usage: Option<UsageContext>,
    ) -> BridgeSession {
        let state = test_state();
        let decls = vec![server.decl.clone()];
        let tools_by_server = vec![server.tools.clone()];
        let ordinary = mapping::ordinary_tool_names(&request);
        let tool_mapping = mapping::build_mapping(&decls, &tools_by_server, &ordinary);
        let context = tool_mapping.context();
        let base_body = to_chat_request_with_bridge(&request, Some(&context))
            .expect("请求转换")
            .body;
        let runtime = governance::ServerRuntime {
            origin: server.decl.url.clone(),
            client: test_http_client(),
            token: server
                .decl
                .authorization_token
                .clone()
                .map(SecretString::from_env_value),
            limits: client::RpcLimits {
                timeout_ms: 5000,
                max_retries: 0,
            },
            circuits: state.mcp_circuits.clone(),
            permit: None,
        };
        BridgeSession {
            state,
            request_id: "req-test".to_string(),
            path: "/v1/messages".to_string(),
            started: Instant::now(),
            send_started: Instant::now(),
            request_model: "mcp-group".to_string(),
            base_body,
            candidates: vec![test_endpoint(upstream.base())],
            discovered: vec![server],
            runtimes: vec![runtime],
            max_tool_rounds: 8,
            mapping: tool_mapping,
            ordinary_tools: ordinary,
            next_rpc_id: 0,
            executed: HashMap::new(),
            accounting: Accounting {
                mcp_rounds: Some(0),
                ..Accounting::default()
            },
            first_byte_at: None,
            usage,
        }
    }

    async fn body_json(response: Response) -> Value {
        let bytes = response
            .into_body()
            .collect()
            .await
            .expect("读取响应体")
            .to_bytes();
        serde_json::from_slice(&bytes).expect("响应 JSON")
    }

    async fn body_text(response: Response) -> String {
        let bytes = response
            .into_body()
            .collect()
            .await
            .expect("读取响应体")
            .to_bytes();
        String::from_utf8_lossy(&bytes).to_string()
    }

    fn bridge_input(request: Value, usage: Option<UsageContext>) -> BridgeInput {
        let state = test_state();
        BridgeInput {
            state,
            request_id: "req-test".to_string(),
            path: "/v1/messages".to_string(),
            started: Instant::now(),
            send_started: Instant::now(),
            request_model: Some("mcp-group".to_string()),
            request,
            candidates: vec![test_endpoint("http://127.0.0.1:1".to_string())],
            usage,
        }
    }

    #[tokio::test]
    async fn handle_bridge_validates_declaration_and_surfaces_discovery_errors() {
        let invalid = json!({
            "model": "mcp-group",
            "messages": [{"role": "user", "content": "hi"}],
            "mcp_servers": [{"type": "url", "name": "srv", "url": "https://a.test/mcp"}],
            "tools": []
        });
        let response = handle_bridge(bridge_input(invalid, test_usage())).await;
        assert_eq!(response.status(), StatusCode::BAD_REQUEST);
        let body = body_json(response).await;
        assert_eq!(
            body["error"]["message"],
            "invalid MCP server or toolset declaration"
        );

        let plain = json!({
            "model": "mcp-group",
            "messages": [{"role": "user", "content": "hi"}],
            "mcp_servers": [{"type": "url", "name": "srv", "url": "http://a.test/mcp"}],
            "tools": [{"type": "mcp_toolset", "mcp_server_name": "srv"}]
        });
        let response = handle_bridge(bridge_input(plain, test_usage())).await;
        assert_eq!(response.status(), StatusCode::BAD_REQUEST);
        let body = body_json(response).await;
        assert_eq!(body["error"]["message"], "MCP server URL must use https");

        let https_dead = json!({
            "model": "mcp-group",
            "messages": [{"role": "user", "content": "hi"}],
            "mcp_servers": [{"type": "url", "name": "srv", "url": "https://127.0.0.1:1/mcp"}],
            "tools": [{"type": "mcp_toolset", "mcp_server_name": "srv"}]
        });
        // #352：缺省 mcp.policy 时任何 MCP 地址都在连接前被拒（失败关闭）。
        let response = handle_bridge(bridge_input(https_dead.clone(), test_usage())).await;
        assert_eq!(response.status(), StatusCode::BAD_REQUEST);
        let body = body_json(response).await;
        assert_eq!(
            body["error"]["message"],
            "MCP server address is not allowed"
        );

        let mut streaming = https_dead;
        streaming["stream"] = json!(true);
        let response = handle_bridge(bridge_input(streaming, test_usage())).await;
        assert_eq!(response.status(), StatusCode::OK);
        let text = body_text(response).await;
        assert!(text.contains("event: error"));
        assert!(text.contains("MCP server address is not allowed"));
        assert!(!text.contains("message_stop"));
    }

    #[tokio::test]
    async fn non_stream_runs_multi_round_tool_loop_and_accumulates_usage() {
        let (mcp, server) = discovered_mcp(weather_mcp(MockToolReply::Content(vec![
            json!({"type": "text", "text": "北京 晴"}),
            json!({"type": "image", "data": "ignored"}),
        ])))
        .await;
        let upstream = MockUpstream::start(vec![
            MockUpstreamReply::chat_tool_calls(&[(
                "call_1",
                "mcp__srv__weather",
                r#"{"city":"北京"}"#,
            )]),
            MockUpstreamReply::chat_text("今天晴"),
        ])
        .await;
        let session = build_session(&upstream, server, base_request(false), test_usage());
        let body = body_json(session.run_non_stream().await).await;
        assert_eq!(body["type"], "message");
        assert_eq!(body["stop_reason"], "end_turn");
        assert_eq!(body["usage"]["input_tokens"], 16);
        assert_eq!(body["usage"]["output_tokens"], 8);
        assert_eq!(body["usage"]["cache_read_input_tokens"], 4);
        let content = body["content"].as_array().expect("content");
        let kinds: Vec<&str> = content
            .iter()
            .map(|block| block["type"].as_str().unwrap_or_default())
            .collect();
        assert_eq!(kinds, vec!["mcp_tool_use", "mcp_tool_result", "text"]);
        assert!(content[0]["id"]
            .as_str()
            .unwrap_or_default()
            .starts_with("mcptoolu_"));
        assert_eq!(content[0]["name"], "weather");
        assert_eq!(content[0]["server_name"], "srv");
        assert_eq!(content[1]["is_error"], false);
        assert_eq!(
            content[1]["content"],
            json!([{"type": "text", "text": "北京 晴"}])
        );
        assert_eq!(content[2]["text"], "今天晴");
        assert_eq!(upstream.request_count(), 2);
        let second = upstream.requests()[1].body_json();
        let messages = second["messages"].as_array().expect("messages");
        assert!(messages.iter().any(|message| message["role"] == "tool"
            && message["tool_call_id"] == "call_1"
            && message["content"] == "北京 晴"));
        let calls = mcp.tool_calls();
        assert_eq!(calls.len(), 1);
        assert_eq!(
            calls[0].params.as_ref().expect("params")["arguments"],
            json!({"city": "北京"})
        );
    }

    #[tokio::test]
    async fn non_stream_handles_mixed_ordinary_and_error_cases() {
        // 混合普通工具调用：MCP 调用执行一次但不进入下一轮。
        let (_mcp, server) = discovered_mcp(weather_mcp(MockToolReply::Content(vec![
            json!({"type": "text", "text": "晴"}),
        ])))
        .await;
        let upstream = MockUpstream::start(vec![MockUpstreamReply::chat_tool_calls(&[
            ("call_m", "mcp__srv__weather", r#"{"city":"上海"}"#),
            ("call_n", "local_calc", r#"{"expr":"1+1"}"#),
        ])])
        .await;
        let session = build_session(&upstream, server, with_ordinary(base_request(false)), None);
        let body = body_json(session.run_non_stream().await).await;
        assert_eq!(body["stop_reason"], "tool_use");
        let kinds: Vec<&str> = body["content"]
            .as_array()
            .expect("content")
            .iter()
            .map(|block| block["type"].as_str().unwrap_or_default())
            .collect();
        assert_eq!(kinds, vec!["mcp_tool_use", "mcp_tool_result", "tool_use"]);
        assert_eq!(body["content"][2]["id"], "call_n");
        assert_eq!(upstream.request_count(), 1);

        // 未知工具：400 MCP tool not found。
        let (_mcp, server) = discovered_mcp(weather_mcp(MockToolReply::Content(vec![]))).await;
        let upstream = MockUpstream::start(vec![MockUpstreamReply::chat_tool_calls(&[(
            "call_1",
            "mcp__srv__ghost",
            "{}",
        )])])
        .await;
        let session = build_session(&upstream, server, base_request(false), None);
        let response = session.run_non_stream().await;
        assert_eq!(response.status(), StatusCode::BAD_REQUEST);
        let body = body_json(response).await;
        assert_eq!(body["error"]["message"], "MCP tool not found");

        // MCP 工具执行失败：502。
        let (_mcp, server) = discovered_mcp(weather_mcp(MockToolReply::IsError(vec![
            json!({"type": "text", "text": "raw"}),
        ])))
        .await;
        let upstream = MockUpstream::start(vec![MockUpstreamReply::chat_tool_calls(&[(
            "call_1",
            "mcp__srv__weather",
            "{}",
        )])])
        .await;
        let session = build_session(&upstream, server, base_request(false), None);
        let response = session.run_non_stream().await;
        assert_eq!(response.status(), StatusCode::BAD_GATEWAY);
        let body = body_json(response).await;
        assert_eq!(body["error"]["message"], "MCP tool execution failed");

        // 上游 3xx：沿用既有映射（502 重定向文案）。
        let (_mcp, server) = discovered_mcp(weather_mcp(MockToolReply::Content(vec![]))).await;
        let upstream = MockUpstream::start(vec![MockUpstreamReply::status(
            302,
            vec![("location".to_string(), "https://x.test".to_string())],
            "",
        )])
        .await;
        let session = build_session(&upstream, server, base_request(false), None);
        let response = session.run_non_stream().await;
        assert_eq!(response.status(), StatusCode::BAD_GATEWAY);
        let body = body_json(response).await;
        assert_eq!(
            body["error"]["message"],
            "upstream returned a redirect response"
        );

        // 上游不可达：502 upstream unreachable；无可用候选：503 circuit_open。
        let (_mcp, server) = discovered_mcp(weather_mcp(MockToolReply::Content(vec![]))).await;
        let upstream = MockUpstream::start(Vec::new()).await;
        let mut session = build_session(&upstream, server, base_request(false), None);
        session.candidates = vec![test_endpoint("http://127.0.0.1:1".to_string())];
        let response = session.run_non_stream().await;
        assert_eq!(response.status(), StatusCode::BAD_GATEWAY);
        let body = body_json(response).await;
        assert_eq!(body["error"]["message"], "upstream unreachable");

        let (_mcp, server) = discovered_mcp(weather_mcp(MockToolReply::Content(vec![]))).await;
        let upstream = MockUpstream::start(Vec::new()).await;
        let mut session = build_session(&upstream, server, base_request(false), None);
        session.candidates = Vec::new();
        let response = session.run_non_stream().await;
        assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
        let body = body_json(response).await;
        assert_eq!(body["error"]["type"], "circuit_open");
    }

    #[tokio::test]
    async fn stream_emits_ordered_events_and_matches_non_stream_semantics() {
        let (_mcp, server) = discovered_mcp(weather_mcp(MockToolReply::Content(vec![
            json!({"type": "text", "text": "北京 晴"}),
            json!({"type": "image", "data": "ignored"}),
        ])))
        .await;
        let upstream = MockUpstream::start(vec![
            MockUpstreamReply::sse(sse_chat_tool_calls(&[(
                "call_1",
                "mcp__srv__weather",
                r#"{"city":"北京"}"#,
            )])),
            MockUpstreamReply::sse(sse_chat_text(&["北京", "今天晴"])),
        ])
        .await;
        let session = build_session(&upstream, server, base_request(true), test_usage());
        let text = body_text(session.start_stream()).await;
        assert_eq!(text.matches("event: message_start").count(), 1);
        assert_eq!(text.matches("event: message_stop").count(), 1);
        assert!(text.contains("\"type\":\"mcp_tool_use\""));
        assert!(text.contains("\"type\":\"mcp_tool_result\""));
        assert!(text.contains("input_json_delta"));
        assert!(text.contains("北京"));
        assert!(text.contains("今天晴"));
        assert!(text.contains("\"stop_reason\":\"end_turn\""));
        assert!(!text.contains("event: error"));
        assert_eq!(upstream.request_count(), 2);
    }

    #[tokio::test]
    async fn stream_mixed_ordinary_and_error_paths() {
        // 混合普通工具：结果块后再发普通 tool_use 块，不进入下一轮。
        let (_mcp, server) = discovered_mcp(weather_mcp(MockToolReply::Content(vec![
            json!({"type": "text", "text": "晴"}),
        ])))
        .await;
        let upstream = MockUpstream::start(vec![MockUpstreamReply::sse(sse_chat_tool_calls(&[
            ("call_m", "mcp__srv__weather", r#"{"city":"上海"}"#),
            ("call_n", "local_calc", r#"{"expr":"1+1"}"#),
        ]))])
        .await;
        let session = build_session(&upstream, server, with_ordinary(base_request(true)), None);
        let text = body_text(session.start_stream()).await;
        assert!(text.contains("\"type\":\"mcp_tool_use\""));
        assert!(text.contains("\"type\":\"mcp_tool_result\""));
        assert!(text.contains("\"type\":\"tool_use\""));
        assert!(text.contains("\"stop_reason\":\"tool_use\""));
        assert!(text.contains("event: message_stop"));
        assert_eq!(upstream.request_count(), 1);

        // MCP 执行失败：单帧 event: error，无 message_stop。
        let (_mcp, server) = discovered_mcp(weather_mcp(MockToolReply::IsError(vec![
            json!({"type": "text", "text": "raw"}),
        ])))
        .await;
        let upstream = MockUpstream::start(vec![MockUpstreamReply::sse(sse_chat_tool_calls(&[(
            "call_1",
            "mcp__srv__weather",
            "{}",
        )]))])
        .await;
        let session = build_session(&upstream, server, base_request(true), None);
        let text = body_text(session.start_stream()).await;
        assert_eq!(text.matches("event: error").count(), 1);
        assert!(text.contains("MCP tool execution failed"));
        assert!(!text.contains("message_stop"));

        // 未知工具：错误帧 MCP tool not found。
        let (_mcp, server) = discovered_mcp(weather_mcp(MockToolReply::Content(vec![]))).await;
        let upstream = MockUpstream::start(vec![MockUpstreamReply::sse(sse_chat_tool_calls(&[(
            "call_1",
            "mcp__srv__ghost",
            "{}",
        )]))])
        .await;
        let session = build_session(&upstream, server, base_request(true), None);
        let text = body_text(session.start_stream()).await;
        assert!(text.contains("MCP tool not found"));
        assert!(!text.contains("message_stop"));

        // 上游 SSE error 对象：沿用既有映射并遮蔽 URL。
        let (_mcp, server) = discovered_mcp(weather_mcp(MockToolReply::Content(vec![]))).await;
        let upstream = MockUpstream::start(vec![MockUpstreamReply::sse(
            "data: {\"error\":{\"type\":\"rate_limit_error\",\"message\":\"boom https://x.test\"}}\n\n"
                .to_string(),
        )])
        .await;
        let session = build_session(&upstream, server, base_request(true), None);
        let text = body_text(session.start_stream()).await;
        assert!(text.contains("rate_limit_error"));
        assert!(!text.contains("https://x.test"));
        assert!(!text.contains("message_stop"));

        // 上游非 2xx（3xx）：沿用既有映射为 error 帧。
        let (_mcp, server) = discovered_mcp(weather_mcp(MockToolReply::Content(vec![]))).await;
        let upstream = MockUpstream::start(vec![MockUpstreamReply::status(
            302,
            vec![("location".to_string(), "https://x.test".to_string())],
            "",
        )])
        .await;
        let session = build_session(&upstream, server, base_request(true), None);
        let text = body_text(session.start_stream()).await;
        assert!(text.contains("upstream returned a redirect response"));
        assert!(!text.contains("message_stop"));
    }

    #[test]
    fn frames_have_anthropic_sse_shape() {
        let start = message_start_frame("msg_1", "model");
        assert!(start.starts_with("event: message_start\ndata: "));
        assert!(start.contains("\"type\":\"message_start\""));
        let delta = text_delta(2, "你好");
        assert!(delta.contains("\"type\":\"text_delta\""));
        let close = block_stop(2);
        assert!(close.contains("content_block_stop"));
        let err = error_body("api_error", "MCP tool execution failed");
        let text = String::from_utf8_lossy(&err);
        assert!(text.contains("MCP tool execution failed"));
    }

    #[test]
    fn mcp_tool_ids_are_unique_with_prefix() {
        let first = new_mcp_tool_id();
        let second = new_mcp_tool_id();
        assert!(first.starts_with("mcptoolu_"));
        assert_ne!(first, second);
    }

    #[test]
    fn tail_messages_pair_tool_calls_and_results() {
        let calls = vec![ClassifiedCall {
            call: RoundToolCall {
                id: "call_1".to_string(),
                name: "mcp__srv__weather".to_string(),
                input: json!({"city": "北京"}),
            },
            mapped: Some(MappedTool {
                upstream_name: "mcp__srv__weather".to_string(),
                server_name: "srv".to_string(),
                tool_name: "weather".to_string(),
                server_index: 0,
                description: None,
                input_schema: json!({}),
            }),
        }];
        let outputs = vec![Some(ToolCallOutput {
            text_blocks: vec![json!({"type": "text", "text": "晴"})],
            text: "晴".to_string(),
        })];
        let tail = build_tail_messages(&calls, &outputs, "");
        assert_eq!(tail.len(), 2);
        assert_eq!(tail[0]["content"], Value::Null);
        assert_eq!(tail[0]["tool_calls"][0]["id"], "call_1");
        assert_eq!(tail[1]["role"], "tool");
        assert_eq!(tail[1]["tool_call_id"], "call_1");
        assert_eq!(tail[1]["content"], "晴");
    }
}
