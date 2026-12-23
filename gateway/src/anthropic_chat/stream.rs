//! OpenAI Chat Completions SSE → Anthropic Messages SSE。
//!
//! 状态机：把上游 `chat.completion.chunk` 增量拼成 Anthropic 事件序列：
//! `message_start` → `content_block_start` / `content_block_delta` → `content_block_stop`
//! → `message_delta` → `message_stop`。工具调用按上游 `tool_calls[].index` 映射到
//! 稠密的内容块序号；文本块在遇到工具块时先闭合。
//!
//! 终止纪律与既有转换器一致：上游 `error` / 截断只产出**一帧** `event: error` 然后停，
//! 不补 `message_stop`；正常结束必须先看到 `finish_reason`（或 `[DONE]`），之后才补
//! `message_delta` + `message_stop`。
//!
//! 观测侧的 `StreamEvent.raw` 保留上游 OpenAI 事件原文，用量累加器按 OpenAI 形状读取。

use std::collections::{BTreeSet, HashMap};

use serde_json::{json, Value};

use crate::pipeline::stream::FeedOutcome;
use crate::wire::diagnostics::{Diagnostic, DiagnosticLevel};
use crate::wire::framing::{extract_data, SseFramer, StreamEvent, StreamOutcome};
use crate::wire::util::mask_upstream_urls;

use super::response::map_error_type;

/// 上游 chunk 不是合法 JSON。
pub const DIAG_UNKNOWN_EVENT: &str = "unknown_event";
/// `id` 缺失。
pub const DIAG_MISSING_MESSAGE_ID: &str = "missing_message_id";
/// `reasoning_content` 被丢弃。
pub const DIAG_REASONING_DROPPED: &str = "reasoning_content_dropped";
/// 工具调用缺 id / name。
pub const DIAG_TOOL_CALL_INCOMPLETE: &str = "tool_call_incomplete";
/// 上游在 `finish_reason` 之前断流。
pub const DIAG_STREAM_TRUNCATED: &str = "stream_truncated";
/// 上游流中途的 `error` 对象。
pub const DIAG_UPSTREAM_STREAM_ERROR: &str = "upstream_stream_error";
/// `finish_reason` 缺失或无法识别。
pub const DIAG_FINISH_REASON_FALLBACK: &str = "finish_reason_fallback";

/// OpenAI Chat SSE → Anthropic Messages SSE 转换状态机。
pub struct AnthropicStreamConverter {
    framer: SseFramer,
    request_model: Option<String>,
    id: Option<String>,
    model: Option<String>,
    started: bool,
    next_block: u32,
    text_block: Option<u32>,
    tool_blocks: HashMap<u64, u32>,
    open_blocks: BTreeSet<u32>,
    stop_reason: Option<String>,
    saw_finish: bool,
    prompt_tokens: Option<u64>,
    completion_tokens: Option<u64>,
    cached_tokens: Option<u64>,
    finished: bool,
    outcome: StreamOutcome,
    diagnostics: Vec<Diagnostic>,
}

impl AnthropicStreamConverter {
    pub fn new(request_model: Option<&str>) -> Self {
        Self {
            framer: SseFramer::new(),
            request_model: request_model.map(str::to_string),
            id: None,
            model: None,
            started: false,
            next_block: 0,
            text_block: None,
            tool_blocks: HashMap::new(),
            open_blocks: BTreeSet::new(),
            stop_reason: None,
            saw_finish: false,
            prompt_tokens: None,
            completion_tokens: None,
            cached_tokens: None,
            finished: false,
            outcome: StreamOutcome::Running,
            diagnostics: Vec::new(),
        }
    }

    pub fn feed(&mut self, bytes: &[u8]) -> FeedOutcome {
        let mut events = Vec::new();
        if self.outcome != StreamOutcome::Running {
            return FeedOutcome {
                events,
                failure_frame: None,
            };
        }
        self.framer.push(bytes);
        loop {
            let block = match self.framer.next_block() {
                Ok(Some(block)) => block,
                Ok(None) => break,
                Err(_) => {
                    let frame =
                        self.failure_frame("api_error", "upstream event exceeded the limit");
                    self.outcome = StreamOutcome::Failed;
                    return FeedOutcome {
                        events,
                        failure_frame: Some(frame),
                    };
                }
            };
            match self.process_block(&block) {
                Ok(frames) => {
                    events.push(StreamEvent { raw: block, frames });
                    if self.outcome != StreamOutcome::Running {
                        break;
                    }
                }
                Err(frame) => {
                    self.outcome = StreamOutcome::Failed;
                    events.push(StreamEvent {
                        raw: block,
                        frames: Vec::new(),
                    });
                    return FeedOutcome {
                        events,
                        failure_frame: Some(frame),
                    };
                }
            }
        }
        FeedOutcome {
            events,
            failure_frame: None,
        }
    }

    pub fn finish(&mut self) -> FeedOutcome {
        let mut events = Vec::new();
        if self.outcome != StreamOutcome::Running {
            return FeedOutcome {
                events,
                failure_frame: None,
            };
        }
        if let Some(tail) = self.framer.take_tail() {
            match self.process_block(&tail) {
                Ok(frames) => events.push(StreamEvent { raw: tail, frames }),
                Err(frame) => {
                    self.outcome = StreamOutcome::Failed;
                    events.push(StreamEvent {
                        raw: tail,
                        frames: Vec::new(),
                    });
                    return FeedOutcome {
                        events,
                        failure_frame: Some(frame),
                    };
                }
            }
        }
        if self.outcome == StreamOutcome::Running && !self.finished {
            if self.saw_finish {
                let frames = self.finalize();
                self.outcome = StreamOutcome::Finished;
                events.push(StreamEvent {
                    raw: String::new(),
                    frames,
                });
            } else {
                self.diagnostics.push(Diagnostic::new(
                    DIAG_STREAM_TRUNCATED,
                    "stream",
                    DiagnosticLevel::Error,
                ));
                self.outcome = StreamOutcome::Failed;
                let frame =
                    self.failure_frame("api_error", "upstream stream ended before completion");
                return FeedOutcome {
                    events,
                    failure_frame: Some(frame),
                };
            }
        }
        FeedOutcome {
            events,
            failure_frame: None,
        }
    }

    pub fn on_transport_error(&mut self) -> FeedOutcome {
        if self.outcome != StreamOutcome::Running {
            return FeedOutcome {
                events: Vec::new(),
                failure_frame: None,
            };
        }
        self.outcome = StreamOutcome::Failed;
        FeedOutcome {
            events: Vec::new(),
            failure_frame: Some(
                self.failure_frame("api_error", "upstream stream ended before completion"),
            ),
        }
    }

    pub fn outcome(&self) -> StreamOutcome {
        self.outcome
    }

    pub fn is_finished(&self) -> bool {
        self.outcome == StreamOutcome::Finished
    }

    pub fn is_failed(&self) -> bool {
        self.outcome == StreamOutcome::Failed
    }

    pub fn take_diagnostics(&mut self) -> Vec<Diagnostic> {
        std::mem::take(&mut self.diagnostics)
    }

    fn note(&mut self, code: &'static str, path: &str) {
        self.diagnostics
            .push(Diagnostic::new(code, path, DiagnosticLevel::Warn));
    }

    fn process_block(&mut self, block: &str) -> Result<Vec<String>, String> {
        let Some(payload) = extract_data(block) else {
            return Ok(Vec::new());
        };
        let payload = payload.trim();
        if payload == "[DONE]" {
            if self.finished {
                return Ok(Vec::new());
            }
            let mut frames = Vec::new();
            if !self.saw_finish {
                self.note(DIAG_FINISH_REASON_FALLBACK, "finish_reason");
            }
            frames.extend(self.finalize());
            self.finished = true;
            self.outcome = StreamOutcome::Finished;
            return Ok(frames);
        }

        let Ok(chunk) = serde_json::from_str::<Value>(payload) else {
            self.note(DIAG_UNKNOWN_EVENT, "event");
            return Ok(Vec::new());
        };
        if let Some(error) = chunk.get("error") {
            self.diagnostics.push(Diagnostic::new(
                DIAG_UPSTREAM_STREAM_ERROR,
                "error.type",
                DiagnosticLevel::Error,
            ));
            let error_type = error
                .get("type")
                .and_then(Value::as_str)
                .unwrap_or("api_error");
            let raw_message = error
                .get("message")
                .and_then(Value::as_str)
                .unwrap_or("upstream stream failed");
            let message = mask_upstream_urls(raw_message).0;
            return Err(self.failure_frame(map_error_type(error_type), &message));
        }

        let mut frames = self.ensure_message_start(Some(&chunk));
        self.observe_usage(&chunk);

        if let Some(choice) = chunk
            .get("choices")
            .and_then(Value::as_array)
            .and_then(|choices| choices.first())
        {
            if let Some(delta) = choice.get("delta") {
                if let Some(text) = delta.get("content").and_then(Value::as_str) {
                    if !text.is_empty() {
                        frames.extend(self.text_frames(text));
                    }
                }
                if delta
                    .get("reasoning_content")
                    .and_then(Value::as_str)
                    .is_some_and(|value| !value.is_empty())
                {
                    self.note(DIAG_REASONING_DROPPED, "choices[0].delta.reasoning_content");
                }
                if let Some(tool_calls) = delta.get("tool_calls").and_then(Value::as_array) {
                    for tool_call in tool_calls {
                        frames.extend(self.tool_frames(tool_call));
                    }
                }
            }
            if let Some(finish_reason) = choice.get("finish_reason").and_then(Value::as_str) {
                self.saw_finish = true;
                self.stop_reason = Some(
                    match finish_reason {
                        "stop" => "end_turn",
                        "length" => "max_tokens",
                        "tool_calls" | "function_call" => "tool_use",
                        "content_filter" => "refusal",
                        _ => {
                            self.note(DIAG_FINISH_REASON_FALLBACK, "choices[0].finish_reason");
                            "end_turn"
                        }
                    }
                    .to_string(),
                );
            }
        }
        Ok(frames)
    }

    fn observe_usage(&mut self, chunk: &Value) {
        if let Some(id) = chunk.get("id").and_then(Value::as_str) {
            if self.id.is_none() {
                self.id = Some(id.to_string());
            }
        }
        if let Some(model) = chunk.get("model").and_then(Value::as_str) {
            if self.model.is_none() {
                self.model = Some(model.to_string());
            }
        }
        let Some(usage) = chunk.get("usage") else {
            return;
        };
        if let Some(prompt) = usage.get("prompt_tokens").and_then(Value::as_u64) {
            self.prompt_tokens = Some(prompt);
        }
        if let Some(completion) = usage.get("completion_tokens").and_then(Value::as_u64) {
            self.completion_tokens = Some(completion);
        }
        if let Some(cached) = usage
            .get("prompt_tokens_details")
            .and_then(|details| details.get("cached_tokens"))
            .and_then(Value::as_u64)
        {
            self.cached_tokens = Some(cached);
        }
    }

    fn ensure_message_start(&mut self, chunk: Option<&Value>) -> Vec<String> {
        if self.started {
            return Vec::new();
        }
        self.started = true;
        if let Some(chunk) = chunk {
            if let Some(id) = chunk.get("id").and_then(Value::as_str) {
                if self.id.is_none() {
                    self.id = Some(id.to_string());
                }
            }
            if let Some(model) = chunk.get("model").and_then(Value::as_str) {
                if self.model.is_none() {
                    self.model = Some(model.to_string());
                }
            }
        }
        let id = self.id.clone().unwrap_or_default();
        if id.is_empty() {
            self.note(DIAG_MISSING_MESSAGE_ID, "id");
        }
        let model = self
            .model
            .clone()
            .or_else(|| self.request_model.clone())
            .unwrap_or_default();
        vec![frame(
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
        )]
    }

    fn text_frames(&mut self, text: &str) -> Vec<String> {
        let mut frames = Vec::new();
        let index = match self.text_block {
            Some(index) => index,
            None => {
                let index = self.next_block;
                self.next_block += 1;
                self.text_block = Some(index);
                self.open_blocks.insert(index);
                frames.push(frame(
                    "content_block_start",
                    json!({
                        "type": "content_block_start",
                        "index": index,
                        "content_block": {"type": "text", "text": ""}
                    }),
                ));
                index
            }
        };
        frames.push(frame(
            "content_block_delta",
            json!({
                "type": "content_block_delta",
                "index": index,
                "delta": {"type": "text_delta", "text": text}
            }),
        ));
        frames
    }

    fn tool_frames(&mut self, tool_call: &Value) -> Vec<String> {
        let tool_index = tool_call.get("index").and_then(Value::as_u64).unwrap_or(0);
        let mut frames = Vec::new();
        let block_index = match self.tool_blocks.get(&tool_index).copied() {
            Some(index) => index,
            None => {
                if let Some(text_block) = self.text_block.take() {
                    self.open_blocks.remove(&text_block);
                    frames.push(close_frame(text_block));
                }
                let index = self.next_block;
                self.next_block += 1;
                self.tool_blocks.insert(tool_index, index);
                self.open_blocks.insert(index);
                let id = tool_call.get("id").and_then(Value::as_str).unwrap_or("");
                let name = tool_call
                    .get("function")
                    .and_then(|function| function.get("name"))
                    .and_then(Value::as_str)
                    .unwrap_or("");
                if id.is_empty() || name.is_empty() {
                    self.note(
                        DIAG_TOOL_CALL_INCOMPLETE,
                        &format!("choices[0].delta.tool_calls[{tool_index}]"),
                    );
                }
                frames.push(frame(
                    "content_block_start",
                    json!({
                        "type": "content_block_start",
                        "index": index,
                        "content_block": {
                            "type": "tool_use",
                            "id": id,
                            "name": name,
                            "input": {}
                        }
                    }),
                ));
                index
            }
        };
        if let Some(arguments) = tool_call
            .get("function")
            .and_then(|function| function.get("arguments"))
            .and_then(Value::as_str)
        {
            if !arguments.is_empty() {
                frames.push(frame(
                    "content_block_delta",
                    json!({
                        "type": "content_block_delta",
                        "index": block_index,
                        "delta": {"type": "input_json_delta", "partial_json": arguments}
                    }),
                ));
            }
        }
        frames
    }

    fn finalize(&mut self) -> Vec<String> {
        let mut frames = self.ensure_message_start(None);
        let open: Vec<u32> = self.open_blocks.iter().copied().collect();
        for index in open {
            frames.push(close_frame(index));
        }
        self.open_blocks.clear();
        self.text_block = None;

        let stop_reason = self
            .stop_reason
            .clone()
            .unwrap_or_else(|| "end_turn".to_string());
        let output_tokens = self.completion_tokens.unwrap_or(0);
        let mut usage = json!({"output_tokens": output_tokens});
        if let Some(prompt) = self.prompt_tokens {
            let cached = self.cached_tokens.unwrap_or(0);
            usage["input_tokens"] = json!(prompt.saturating_sub(cached));
            if let Some(cached) = self.cached_tokens {
                usage["cache_read_input_tokens"] = json!(cached);
            }
        }
        frames.push(frame(
            "message_delta",
            json!({
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason, "stop_sequence": null},
                "usage": usage
            }),
        ));
        frames.push(frame("message_stop", json!({"type": "message_stop"})));
        frames
    }

    fn failure_frame(&self, error_type: &str, message: &str) -> String {
        frame(
            "error",
            json!({
                "type": "error",
                "error": {"type": error_type, "message": message}
            }),
        )
    }
}

fn close_frame(index: u32) -> String {
    frame(
        "content_block_stop",
        json!({"type": "content_block_stop", "index": index}),
    )
}

fn frame(event: &str, data: Value) -> String {
    format!(
        "event: {event}\ndata: {}\n\n",
        serde_json::to_string(&data).unwrap_or_else(|_| "{}".to_string())
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    fn frames(events: &[StreamEvent]) -> Vec<String> {
        events
            .iter()
            .flat_map(|event| event.frames.clone())
            .collect()
    }

    fn joined(out: &FeedOutcome) -> String {
        frames(&out.events).join("")
    }

    #[test]
    fn text_chunks_become_anthropic_events() {
        let mut converter = AnthropicStreamConverter::new(Some("glm-4.7-flash"));
        let first = converter.feed(
            "data: {\"id\":\"c1\",\"model\":\"glm\",\"choices\":[{\"delta\":{\"role\":\"assistant\",\"content\":\"你\"}}]}\n\n"
                .as_bytes(),
        );
        let text = joined(&first);
        assert!(text.contains("event: message_start"));
        assert!(text.contains("\"text\":\"你\""));
        let second = converter.feed(
            "data: {\"id\":\"c1\",\"model\":\"glm\",\"choices\":[{\"delta\":{\"content\":\"好\"},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":5,\"completion_tokens\":2}}\n\n"
                .as_bytes(),
        );
        let second_text = joined(&second);
        assert!(second_text.contains("text_delta"));
        let done = converter.feed(b"data: [DONE]\n\n");
        let done_text = joined(&done);
        assert!(done_text.contains("event: message_delta"));
        assert!(done_text.contains("\"stop_reason\":\"end_turn\""));
        assert!(done_text.contains("event: message_stop"));
        assert!(converter.is_finished());
    }

    #[test]
    fn tool_call_deltas_open_tool_block() {
        let mut converter = AnthropicStreamConverter::new(Some("m"));
        let out = converter.feed(
            b"data: {\"id\":\"c1\",\"model\":\"m\",\"choices\":[{\"delta\":{\"tool_calls\":[{\"index\":0,\"id\":\"call_1\",\"function\":{\"name\":\"weather\",\"arguments\":\"{\\\"city\\\"\"}}]},\"finish_reason\":\"tool_calls\"}]}\n\n",
        );
        let text = joined(&out);
        assert!(text.contains("tool_use"));
        assert!(text.contains("\"name\":\"weather\""));
        assert!(text.contains("input_json_delta"));
        let done = converter.feed(b"data: [DONE]\n\n");
        assert!(joined(&done).contains("\"stop_reason\":\"tool_use\""));
    }

    #[test]
    fn error_chunk_fails_without_message_stop() {
        let mut converter = AnthropicStreamConverter::new(Some("m"));
        let out = converter.feed(
            b"data: {\"error\":{\"message\":\"boom https://x.test\",\"type\":\"rate_limit_error\"}}\n\n",
        );
        let failure = out.failure_frame.expect("应有失败帧");
        assert!(failure.contains("event: error"));
        assert!(failure.contains("rate_limit_error"));
        assert!(!failure.contains("https://"));
        assert!(!failure.contains("message_stop"));
        assert!(converter.is_failed());
    }

    #[test]
    fn eof_without_finish_reason_is_truncated() {
        let mut converter = AnthropicStreamConverter::new(Some("m"));
        let _ = converter
            .feed(b"data: {\"id\":\"c1\",\"choices\":[{\"delta\":{\"content\":\"hi\"}}]}\n\n");
        let out = converter.finish();
        let failure = out.failure_frame.expect("截断应有失败帧");
        assert!(failure.contains("stream ended before completion"));
        assert!(converter.is_failed());
    }
}
