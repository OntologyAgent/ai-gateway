//! OpenAI Chat Completions 响应 → Anthropic Messages 响应（非流式）。
//!
//! 口径：
//! - 上游 3xx → 不透传（避免客户端跟到别的端点）→ 502 + `api_error`；
//! - 上游其它非 2xx → **保留状态码与 message 原文**，只换成 Anthropic 错误信封；
//! - 上游 2xx → 解析 `choices[0].message`，映射成 `message` 对象；缺必填字段时 502，
//!   不编造一个看起来合法的响应；
//! - `reasoning_content` 没有 Anthropic 对应字段 → 丢弃 + 诊断；
//! - 用量：OpenAI 的 `prompt_tokens` 含缓存，Anthropic 的 `input_tokens` 不含缓存，
//!   换算成 `input_tokens = prompt_tokens - cached_tokens` + `cache_read_input_tokens`。

use serde_json::{json, Map, Value};

use crate::wire::diagnostics::{Diagnostic, DiagnosticLevel};
use crate::wire::util::mask_upstream_urls;

/// 上游返回重定向，被拒绝。
pub const DIAG_UPSTREAM_REDIRECT: &str = "upstream_response_redirect";
/// 上游非 2xx 且响应体不是 OpenAI 错误信封。
pub const DIAG_UPSTREAM_ERROR_INVALID: &str = "upstream_error_invalid";
/// 上游 2xx 但响应体不是 JSON。
pub const DIAG_UPSTREAM_INVALID: &str = "upstream_response_invalid";
/// 缺 `choices` / `choices[0].message`。
pub const DIAG_MISSING_CHOICES: &str = "missing_choices";
/// 缺 `id`。
pub const DIAG_MISSING_ID: &str = "missing_id";
/// 缺 `model`（且没有请求模型兜底）。
pub const DIAG_MISSING_MODEL: &str = "missing_model";
/// `reasoning_content` 被丢弃。
pub const DIAG_REASONING_DROPPED: &str = "reasoning_content_dropped";
/// 工具调用参数不是合法 JSON 对象。
pub const DIAG_TOOL_ARGUMENTS_INVALID: &str = "tool_arguments_invalid";
/// `finish_reason` 缺失或无法识别，回退 `end_turn`。
pub const DIAG_FINISH_REASON_FALLBACK: &str = "finish_reason_fallback";

/// 转换结果。
#[derive(Debug, Clone, PartialEq)]
pub enum ConvertedAnthropic {
    /// 2xx 且转换成功：给客户端 200 + Anthropic `message` JSON。
    Message {
        body: Vec<u8>,
        diagnostics: Vec<Diagnostic>,
    },
    /// 上游错误 / 转换失败：给客户端 `status` + Anthropic 错误信封 JSON。
    Error {
        status: u16,
        body: Vec<u8>,
        diagnostics: Vec<Diagnostic>,
    },
}

fn note(diagnostics: &mut Vec<Diagnostic>, code: &'static str, path: &str) {
    diagnostics.push(Diagnostic::new(code, path, DiagnosticLevel::Warn));
}

/// 构造 Anthropic 错误信封字节。
pub fn error_body(error_type: &str, message: &str) -> Vec<u8> {
    serde_json::to_vec(&json!({
        "type": "error",
        "error": {"type": error_type, "message": message}
    }))
    .expect("Anthropic 错误信封一定序列化成 JSON")
}

/// OpenAI 错误类型 → Anthropic 错误类型。
pub fn map_error_type(openai_type: &str) -> &'static str {
    match openai_type {
        "invalid_request_error" => "invalid_request_error",
        "authentication_error" => "authentication_error",
        "permission_error" => "permission_error",
        "not_found_error" => "not_found_error",
        "rate_limit_error" => "rate_limit_error",
        "server_error" => "api_error",
        "overloaded_error" => "overloaded_error",
        _ => "api_error",
    }
}

/// OpenAI Chat Completions 非流式响应 → Anthropic Messages 响应。
pub fn convert_non_stream(
    status: u16,
    body: &[u8],
    request_model: Option<&str>,
) -> ConvertedAnthropic {
    let mut diagnostics = Vec::new();
    if (300..400).contains(&status) {
        note(&mut diagnostics, DIAG_UPSTREAM_REDIRECT, "status");
        return ConvertedAnthropic::Error {
            status: 502,
            body: error_body("api_error", "upstream returned a redirect response"),
            diagnostics,
        };
    }
    if !(200..300).contains(&status) {
        let (error_type, message) = parse_openai_error(body, &mut diagnostics);
        return ConvertedAnthropic::Error {
            status,
            body: error_body(error_type, &message),
            diagnostics,
        };
    }

    let Ok(value) = serde_json::from_slice::<Value>(body) else {
        note(&mut diagnostics, DIAG_UPSTREAM_INVALID, "body");
        return ConvertedAnthropic::Error {
            status: 502,
            body: error_body("api_error", "upstream response is not valid JSON"),
            diagnostics,
        };
    };

    let Some(id) = value.get("id").and_then(Value::as_str) else {
        note(&mut diagnostics, DIAG_MISSING_ID, "id");
        return ConvertedAnthropic::Error {
            status: 502,
            body: error_body("api_error", "upstream response is missing id"),
            diagnostics,
        };
    };
    let model = value
        .get("model")
        .and_then(Value::as_str)
        .map(str::to_string)
        .or_else(|| request_model.map(str::to_string));
    let Some(model) = model else {
        note(&mut diagnostics, DIAG_MISSING_MODEL, "model");
        return ConvertedAnthropic::Error {
            status: 502,
            body: error_body("api_error", "upstream response is missing model"),
            diagnostics,
        };
    };
    let Some(choice) = value
        .get("choices")
        .and_then(Value::as_array)
        .and_then(|choices| choices.first())
    else {
        note(&mut diagnostics, DIAG_MISSING_CHOICES, "choices");
        return ConvertedAnthropic::Error {
            status: 502,
            body: error_body("api_error", "upstream response is missing choices"),
            diagnostics,
        };
    };
    let Some(message) = choice.get("message") else {
        note(&mut diagnostics, DIAG_MISSING_CHOICES, "choices[0].message");
        return ConvertedAnthropic::Error {
            status: 502,
            body: error_body("api_error", "upstream response is missing message"),
            diagnostics,
        };
    };

    let mut content: Vec<Value> = Vec::new();
    if let Some(text) = message_text(message, &mut diagnostics) {
        if !text.is_empty() {
            content.push(json!({"type": "text", "text": text}));
        }
    }
    if let Some(tool_calls) = message.get("tool_calls").and_then(Value::as_array) {
        for (index, tool_call) in tool_calls.iter().enumerate() {
            let Some(function) = tool_call.get("function") else {
                continue;
            };
            let Some(name) = function.get("name").and_then(Value::as_str) else {
                continue;
            };
            let tool_id = tool_call.get("id").and_then(Value::as_str).unwrap_or("");
            let arguments = function
                .get("arguments")
                .and_then(Value::as_str)
                .unwrap_or("{}");
            let input = match serde_json::from_str::<Value>(arguments) {
                Ok(Value::Object(map)) => Value::Object(map),
                _ => {
                    note(
                        &mut diagnostics,
                        DIAG_TOOL_ARGUMENTS_INVALID,
                        &format!("choices[0].message.tool_calls[{index}].function.arguments"),
                    );
                    json!({})
                }
            };
            content.push(json!({
                "type": "tool_use",
                "id": tool_id,
                "name": name,
                "input": input,
            }));
        }
    }

    let finish_reason = choice.get("finish_reason").and_then(Value::as_str);
    let stop_reason = match stop_reason(finish_reason) {
        Some(value) => value,
        None => {
            note(
                &mut diagnostics,
                DIAG_FINISH_REASON_FALLBACK,
                "choices[0].finish_reason",
            );
            "end_turn"
        }
    };

    let mut out = Map::new();
    out.insert("id".to_string(), json!(id));
    out.insert("type".to_string(), json!("message"));
    out.insert("role".to_string(), json!("assistant"));
    out.insert("model".to_string(), json!(model));
    out.insert("content".to_string(), Value::Array(content));
    out.insert("stop_reason".to_string(), json!(stop_reason));
    out.insert("stop_sequence".to_string(), Value::Null);
    if let Some(usage) = value.get("usage").and_then(anthropic_usage) {
        out.insert("usage".to_string(), usage);
    }

    ConvertedAnthropic::Message {
        body: serde_json::to_vec(&Value::Object(out)).expect("Anthropic 消息响应一定序列化成 JSON"),
        diagnostics,
    }
}

fn message_text(message: &Value, diagnostics: &mut Vec<Diagnostic>) -> Option<String> {
    let mut text = match message.get("content") {
        Some(Value::String(value)) => value.clone(),
        Some(Value::Array(parts)) => {
            let mut joined = String::new();
            for part in parts {
                if part.get("type").and_then(Value::as_str) == Some("text") {
                    if let Some(value) = part.get("text").and_then(Value::as_str) {
                        joined.push_str(value);
                    }
                }
            }
            joined
        }
        _ => String::new(),
    };
    if message.get("reasoning_content").is_some() {
        note(
            diagnostics,
            DIAG_REASONING_DROPPED,
            "choices[0].message.reasoning_content",
        );
    }
    if let Some(refusal) = message.get("refusal").and_then(Value::as_str) {
        if text.is_empty() {
            text = refusal.to_string();
        }
    }
    Some(text)
}

fn stop_reason(finish_reason: Option<&str>) -> Option<&'static str> {
    match finish_reason? {
        "stop" => Some("end_turn"),
        "length" => Some("max_tokens"),
        "tool_calls" | "function_call" => Some("tool_use"),
        "content_filter" => Some("refusal"),
        _ => None,
    }
}

fn anthropic_usage(usage: &Value) -> Option<Value> {
    let prompt = usage.get("prompt_tokens").and_then(Value::as_u64)?;
    let completion = usage.get("completion_tokens").and_then(Value::as_u64);
    let cached = usage
        .get("prompt_tokens_details")
        .and_then(|details| details.get("cached_tokens"))
        .and_then(Value::as_u64);
    let mut out = Map::new();
    out.insert(
        "input_tokens".to_string(),
        json!(prompt.saturating_sub(cached.unwrap_or(0))),
    );
    if let Some(completion) = completion {
        out.insert("output_tokens".to_string(), json!(completion));
    }
    if let Some(cached) = cached {
        out.insert("cache_read_input_tokens".to_string(), json!(cached));
    }
    Some(Value::Object(out))
}

fn parse_openai_error(body: &[u8], diagnostics: &mut Vec<Diagnostic>) -> (&'static str, String) {
    let Ok(value) = serde_json::from_slice::<Value>(body) else {
        note(diagnostics, DIAG_UPSTREAM_ERROR_INVALID, "body");
        return ("api_error", "upstream request failed".to_string());
    };
    let Some(error) = value.get("error") else {
        note(diagnostics, DIAG_UPSTREAM_ERROR_INVALID, "error");
        return ("api_error", "upstream request failed".to_string());
    };
    let upstream_type = error.get("type").and_then(Value::as_str).unwrap_or("");
    let message = error
        .get("message")
        .and_then(Value::as_str)
        .map(|message| mask_upstream_urls(message).0)
        .unwrap_or_else(|| "upstream request failed".to_string());
    (map_error_type(upstream_type), message)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn body_json(body: &[u8]) -> Value {
        serde_json::from_slice(body).expect("响应体应是 JSON")
    }

    #[test]
    fn text_and_usage_are_mapped() {
        let body = r#"{
            "id":"chatcmpl-1","model":"glm-4.7-flash",
            "choices":[{"index":0,"message":{"role":"assistant","content":"你好"},"finish_reason":"stop"}],
            "usage":{"prompt_tokens":10,"completion_tokens":4,"prompt_tokens_details":{"cached_tokens":3}}
        }"#
        .as_bytes();
        let got = convert_non_stream(200, body, None);
        let ConvertedAnthropic::Message { body, .. } = got else {
            panic!("应成功");
        };
        let value = body_json(&body);
        assert_eq!(value["type"], "message");
        assert_eq!(value["content"][0], json!({"type": "text", "text": "你好"}));
        assert_eq!(value["stop_reason"], "end_turn");
        assert_eq!(value["usage"]["input_tokens"], 7);
        assert_eq!(value["usage"]["output_tokens"], 4);
        assert_eq!(value["usage"]["cache_read_input_tokens"], 3);
    }

    #[test]
    fn tool_calls_become_tool_use_blocks() {
        let body = r#"{
            "id":"chatcmpl-2","model":"m",
            "choices":[{"message":{"role":"assistant","content":null,"tool_calls":[
                {"id":"call_1","type":"function","function":{"name":"weather","arguments":"{\"city\":\"北京\"}"}}
            ]},"finish_reason":"tool_calls"}]
        }"#
        .as_bytes();
        let ConvertedAnthropic::Message { body, .. } = convert_non_stream(200, body, None) else {
            panic!("应成功");
        };
        let value = body_json(&body);
        assert_eq!(value["stop_reason"], "tool_use");
        assert_eq!(value["content"][0]["type"], "tool_use");
        assert_eq!(value["content"][0]["input"]["city"], "北京");
    }

    #[test]
    fn upstream_error_keeps_status_and_message() {
        let body =
            br#"{"error":{"message":"rate limited https://x.test/v1","type":"rate_limit_error"}}"#;
        let got = convert_non_stream(429, body, None);
        let ConvertedAnthropic::Error { status, body, .. } = got else {
            panic!("应是错误");
        };
        assert_eq!(status, 429);
        let value = body_json(&body);
        assert_eq!(value["type"], "error");
        assert_eq!(value["error"]["type"], "rate_limit_error");
        assert!(!value["error"]["message"]
            .as_str()
            .unwrap()
            .contains("https://"));
    }

    #[test]
    fn invalid_json_is_502() {
        let ConvertedAnthropic::Error { status, .. } = convert_non_stream(200, b"not json", None)
        else {
            panic!("应是错误");
        };
        assert_eq!(status, 502);
    }
}
