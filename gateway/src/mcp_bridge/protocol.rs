//! #349 桥接循环的上游轮次解析：非流式复用 `convert_non_stream`，流式从 OpenAI SSE 拼一轮结果。
//!
//! 每轮统一得到文本、工具调用、结束原因与用量增量；响应拼装与工具循环只看这个形状。

use std::collections::HashMap;

use serde_json::{json, Value};

use crate::anthropic_chat::response::{
    map_error_type, DIAG_FINISH_REASON_FALLBACK, DIAG_REASONING_DROPPED,
    DIAG_TOOL_ARGUMENTS_INVALID,
};
use crate::wire::diagnostics::{self, Diagnostic, DiagnosticLevel};
use crate::wire::util::mask_upstream_urls;

use super::client::{block_data, sse_blocks};

/// 上游一轮里的工具调用（名称是上游函数名，输入已解析成对象）。
#[derive(Debug, Clone, PartialEq)]
pub struct RoundToolCall {
    pub id: String,
    pub name: String,
    pub input: Value,
}

/// 一轮的用量增量（按 Anthropic 口径：输入不含缓存、缓存单独计）。
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct UsageDelta {
    pub seen: bool,
    pub input: u64,
    pub output: u64,
    pub cache: u64,
    pub seen_cache: bool,
}

/// 多轮累计用量。
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct UsageTotals {
    pub seen: bool,
    pub input: u64,
    pub output: u64,
    pub cache: u64,
    pub seen_cache: bool,
}

impl UsageTotals {
    pub fn add(&mut self, delta: UsageDelta) {
        if !delta.seen {
            return;
        }
        self.seen = true;
        self.input += delta.input;
        self.output += delta.output;
        self.cache += delta.cache;
        self.seen_cache |= delta.seen_cache;
    }

    pub fn anthropic_usage(&self) -> Value {
        let mut usage = serde_json::Map::new();
        if self.seen {
            usage.insert("input_tokens".to_string(), json!(self.input));
            usage.insert("output_tokens".to_string(), json!(self.output));
            if self.seen_cache {
                usage.insert("cache_read_input_tokens".to_string(), json!(self.cache));
            }
        }
        Value::Object(usage)
    }
}

/// 一轮上游结果。
#[derive(Debug, Clone, Default, PartialEq)]
pub struct RoundResult {
    pub id: Option<String>,
    pub model: Option<String>,
    pub text: String,
    /// 流式文本增量（供 `text_delta` 流出）；非流式可为空，响应侧只看 `text`。
    pub text_chunks: Vec<String>,
    pub tool_calls: Vec<RoundToolCall>,
    pub stop_reason: String,
    pub usage: UsageDelta,
}

/// 流式轮次失败（已映射到 Anthropic 错误类别与文案）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RoundStreamError {
    pub error_type: String,
    pub message: String,
}

/// 解析 `convert_non_stream` 产出的 Anthropic `message` 响应体，还原本轮结果。
pub fn from_converted_message(body: &Value) -> RoundResult {
    let id = body.get("id").and_then(Value::as_str).map(str::to_string);
    let model = body
        .get("model")
        .and_then(Value::as_str)
        .map(str::to_string);
    let stop_reason = body
        .get("stop_reason")
        .and_then(Value::as_str)
        .unwrap_or("end_turn")
        .to_string();
    let mut text = String::new();
    let mut tool_calls = Vec::new();
    if let Some(blocks) = body.get("content").and_then(Value::as_array) {
        for block in blocks {
            match block.get("type").and_then(Value::as_str) {
                Some("text") => {
                    if let Some(value) = block.get("text").and_then(Value::as_str) {
                        text.push_str(value);
                    }
                }
                Some("tool_use") => {
                    let call_id = block
                        .get("id")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_string();
                    let name = block
                        .get("name")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_string();
                    let input = block
                        .get("input")
                        .filter(|value| value.is_object())
                        .cloned()
                        .unwrap_or_else(|| json!({}));
                    tool_calls.push(RoundToolCall {
                        id: call_id,
                        name,
                        input,
                    });
                }
                _ => {}
            }
        }
    }
    let usage = usage_from_anthropic(body.get("usage"));
    RoundResult {
        id,
        model,
        text_chunks: if text.is_empty() {
            Vec::new()
        } else {
            vec![text.clone()]
        },
        text,
        tool_calls,
        stop_reason,
        usage,
    }
}

fn usage_from_anthropic(usage: Option<&Value>) -> UsageDelta {
    let Some(usage) = usage else {
        return UsageDelta::default();
    };
    let input = usage
        .get("input_tokens")
        .and_then(Value::as_u64)
        .unwrap_or(0);
    let output = usage
        .get("output_tokens")
        .and_then(Value::as_u64)
        .unwrap_or(0);
    let cache = usage.get("cache_read_input_tokens").and_then(Value::as_u64);
    UsageDelta {
        seen: usage.get("input_tokens").is_some() || usage.get("output_tokens").is_some(),
        input,
        output,
        cache: cache.unwrap_or(0),
        seen_cache: cache.is_some(),
    }
}

#[derive(Default)]
struct PartialCall {
    id: String,
    name: String,
    arguments: String,
}

/// 解析一轮 OpenAI Chat SSE 响应体（整段已读完）。
pub fn parse_stream_round(body: &[u8]) -> Result<RoundResult, RoundStreamError> {
    let blocks = sse_blocks(body).map_err(|_| RoundStreamError {
        error_type: "api_error".to_string(),
        message: "upstream event exceeded the limit".to_string(),
    })?;
    let mut out = RoundResult {
        stop_reason: "end_turn".to_string(),
        ..RoundResult::default()
    };
    let mut partials: HashMap<u64, PartialCall> = HashMap::new();
    let mut saw_finish = false;
    for block in blocks {
        let Some(payload) = block_data(&block) else {
            continue;
        };
        let payload = payload.trim();
        if payload.is_empty() || payload == "[DONE]" {
            continue;
        }
        let Ok(chunk) = serde_json::from_str::<Value>(payload) else {
            diagnostics::emit(&Diagnostic::new(
                "unknown_event",
                "event",
                DiagnosticLevel::Warn,
            ));
            continue;
        };
        if let Some(error) = chunk.get("error") {
            let raw_type = error
                .get("type")
                .and_then(Value::as_str)
                .unwrap_or("api_error");
            let raw_message = error
                .get("message")
                .and_then(Value::as_str)
                .unwrap_or("upstream stream failed");
            let message = mask_upstream_urls(raw_message).0;
            return Err(RoundStreamError {
                error_type: map_error_type(raw_type).to_string(),
                message,
            });
        }
        if out.id.is_none() {
            if let Some(id) = chunk.get("id").and_then(Value::as_str) {
                out.id = Some(id.to_string());
            }
        }
        if out.model.is_none() {
            if let Some(model) = chunk.get("model").and_then(Value::as_str) {
                out.model = Some(model.to_string());
            }
        }
        observe_usage(&chunk, &mut out.usage);
        let Some(choice) = chunk
            .get("choices")
            .and_then(Value::as_array)
            .and_then(|choices| choices.first())
        else {
            continue;
        };
        if let Some(delta) = choice.get("delta") {
            if let Some(text) = delta.get("content").and_then(Value::as_str) {
                if !text.is_empty() {
                    out.text_chunks.push(text.to_string());
                    out.text.push_str(text);
                }
            }
            if delta
                .get("reasoning_content")
                .and_then(Value::as_str)
                .is_some_and(|value| !value.is_empty())
            {
                diagnostics::emit(&Diagnostic::new(
                    DIAG_REASONING_DROPPED,
                    "choices[0].delta.reasoning_content",
                    DiagnosticLevel::Warn,
                ));
            }
            if let Some(calls) = delta.get("tool_calls").and_then(Value::as_array) {
                for tool_call in calls {
                    merge_partial_call(&mut partials, tool_call);
                }
            }
        }
        if let Some(finish_reason) = choice.get("finish_reason").and_then(Value::as_str) {
            saw_finish = true;
            out.stop_reason = match finish_reason {
                "stop" => "end_turn",
                "length" => "max_tokens",
                "tool_calls" | "function_call" => "tool_use",
                "content_filter" => "refusal",
                _ => {
                    diagnostics::emit(&Diagnostic::new(
                        DIAG_FINISH_REASON_FALLBACK,
                        "choices[0].finish_reason",
                        DiagnosticLevel::Warn,
                    ));
                    "end_turn"
                }
            }
            .to_string();
        }
    }
    if !saw_finish {
        return Err(RoundStreamError {
            error_type: "api_error".to_string(),
            message: "upstream stream ended before completion".to_string(),
        });
    }
    let mut ordered: Vec<(u64, PartialCall)> = partials.into_iter().collect();
    ordered.sort_by_key(|(index, _)| *index);
    for (index, partial) in ordered {
        if partial.id.is_empty() || partial.name.is_empty() {
            diagnostics::emit(&Diagnostic::new(
                "tool_call_incomplete",
                format!("choices[0].delta.tool_calls[{index}]"),
                DiagnosticLevel::Warn,
            ));
        }
        let input = match serde_json::from_str::<Value>(&partial.arguments) {
            Ok(Value::Object(map)) => Value::Object(map),
            _ => {
                if !partial.arguments.trim().is_empty() {
                    diagnostics::emit(&Diagnostic::new(
                        DIAG_TOOL_ARGUMENTS_INVALID,
                        format!("choices[0].delta.tool_calls[{index}].function.arguments"),
                        DiagnosticLevel::Warn,
                    ));
                }
                json!({})
            }
        };
        out.tool_calls.push(RoundToolCall {
            id: partial.id,
            name: partial.name,
            input,
        });
    }
    Ok(out)
}

fn merge_partial_call(partials: &mut HashMap<u64, PartialCall>, tool_call: &Value) {
    let index = tool_call
        .get("index")
        .and_then(Value::as_u64)
        .unwrap_or(partials.len() as u64);
    let entry = partials.entry(index).or_default();
    if entry.id.is_empty() {
        if let Some(id) = tool_call.get("id").and_then(Value::as_str) {
            entry.id = id.to_string();
        }
    }
    if let Some(function) = tool_call.get("function") {
        if entry.name.is_empty() {
            if let Some(name) = function.get("name").and_then(Value::as_str) {
                entry.name = name.to_string();
            }
        }
        if let Some(arguments) = function.get("arguments").and_then(Value::as_str) {
            entry.arguments.push_str(arguments);
        }
    }
}

fn observe_usage(chunk: &Value, usage: &mut UsageDelta) {
    let Some(observed) = chunk.get("usage") else {
        return;
    };
    let Some(prompt) = observed.get("prompt_tokens").and_then(Value::as_u64) else {
        return;
    };
    let completion = observed
        .get("completion_tokens")
        .and_then(Value::as_u64)
        .unwrap_or(0);
    let cached = observed
        .get("prompt_tokens_details")
        .and_then(|details| details.get("cached_tokens"))
        .and_then(Value::as_u64);
    usage.seen = true;
    usage.input += prompt.saturating_sub(cached.unwrap_or(0));
    usage.output += completion;
    if let Some(cached) = cached {
        usage.cache += cached;
        usage.seen_cache = true;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn sse(chunks: &[Value]) -> Vec<u8> {
        let mut out = String::new();
        for chunk in chunks {
            out.push_str(&format!(
                "data: {}\n\n",
                serde_json::to_string(chunk).expect("chunk json")
            ));
        }
        out.push_str("data: [DONE]\n\n");
        out.into_bytes()
    }

    #[test]
    fn parses_stream_text_and_usage() {
        let body = sse(&[
            json!({"id": "c1", "model": "m", "choices": [{"delta": {"content": "你"}}]}),
            json!({"id": "c1", "model": "m", "choices": [{"delta": {"content": "好"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 10, "completion_tokens": 4, "prompt_tokens_details": {"cached_tokens": 2}}}),
        ]);
        let round = parse_stream_round(&body).expect("解析成功");
        assert_eq!(round.text, "你好");
        assert_eq!(round.text_chunks, vec!["你", "好"]);
        assert_eq!(round.stop_reason, "end_turn");
        assert_eq!(round.id.as_deref(), Some("c1"));
        assert_eq!(round.model.as_deref(), Some("m"));
        assert_eq!(
            round.usage,
            UsageDelta {
                seen: true,
                input: 8,
                output: 4,
                cache: 2,
                seen_cache: true,
            }
        );
        let mut totals = UsageTotals::default();
        totals.add(round.usage);
        totals.add(round.usage);
        assert_eq!(
            totals.anthropic_usage(),
            json!({"input_tokens": 16, "output_tokens": 8, "cache_read_input_tokens": 4})
        );
        assert_eq!(UsageTotals::default().anthropic_usage(), json!({}));
    }

    #[test]
    fn parses_stream_tool_calls_with_invalid_arguments_fallback() {
        let body = sse(&[
            json!({"id": "c1", "model": "m", "choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_a", "function": {"name": "mcp__srv__a", "arguments": "{\"x\":"}}]}}]}),
            json!({"id": "c1", "model": "m", "choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "1}"}}, {"index": 1, "id": "call_b", "function": {"name": "local_calc", "arguments": "{}"}}]}}]}),
            json!({"id": "c1", "model": "m", "choices": [{"delta": {}, "finish_reason": "tool_calls"}]}),
        ]);
        let round = parse_stream_round(&body).expect("解析成功");
        assert_eq!(round.stop_reason, "tool_use");
        assert_eq!(round.tool_calls.len(), 2);
        assert_eq!(round.tool_calls[0].id, "call_a");
        assert_eq!(round.tool_calls[0].name, "mcp__srv__a");
        assert_eq!(round.tool_calls[0].input, json!({"x": 1}));
        assert_eq!(round.tool_calls[1].input, json!({}));

        let invalid = sse(&[
            json!({"id": "c1", "choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c", "function": {"name": "n", "arguments": "{bad"}}]}, "finish_reason": "tool_calls"}]}),
        ]);
        let round = parse_stream_round(&invalid).expect("解析成功");
        assert_eq!(round.tool_calls[0].input, json!({}));
    }

    #[test]
    fn reports_stream_errors_and_truncation() {
        let error_body = sse(&[
            json!({"error": {"message": "boom https://x.test/v1", "type": "rate_limit_error"}}),
        ]);
        let error = parse_stream_round(&error_body).expect_err("应报错");
        assert_eq!(error.error_type, "rate_limit_error");
        assert!(!error.message.contains("https://"));

        let truncated = sse(&[json!({"id": "c1", "choices": [{"delta": {"content": "hi"}}]})]);
        let error = parse_stream_round(&truncated).expect_err("截断应报错");
        assert_eq!(error.message, "upstream stream ended before completion");

        let unknown = b"data: not-json\n\n".to_vec();
        let error = parse_stream_round(&unknown).expect_err("无 finish_reason 应报错");
        assert_eq!(error.error_type, "api_error");
    }

    #[test]
    fn converts_converted_message_back_to_round() {
        let message = json!({
            "id": "m1",
            "model": "upstream-model",
            "stop_reason": "tool_use",
            "content": [
                {"type": "text", "text": "先查一下"},
                {"type": "tool_use", "id": "call_1", "name": "mcp__srv__weather", "input": {"city": "北京"}},
                {"type": "tool_use", "id": "", "name": "", "input": "bad"}
            ],
            "usage": {"input_tokens": 8, "output_tokens": 4, "cache_read_input_tokens": 2}
        });
        let round = from_converted_message(&message);
        assert_eq!(round.id.as_deref(), Some("m1"));
        assert_eq!(round.model.as_deref(), Some("upstream-model"));
        assert_eq!(round.stop_reason, "tool_use");
        assert_eq!(round.text, "先查一下");
        assert_eq!(round.text_chunks, vec!["先查一下"]);
        assert_eq!(round.tool_calls.len(), 2);
        assert_eq!(round.tool_calls[0].input, json!({"city": "北京"}));
        assert_eq!(round.tool_calls[1].input, json!({}));
        assert_eq!(round.usage.input, 8);
        assert_eq!(round.usage.cache, 2);
        let empty = from_converted_message(&json!({"content": []}));
        assert!(empty.text_chunks.is_empty());
        assert_eq!(empty.stop_reason, "end_turn");
    }
}
