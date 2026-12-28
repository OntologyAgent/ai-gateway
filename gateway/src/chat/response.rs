//! 非流式响应转换：Anthropic Messages 响应 → OpenAI `chat.completion`。
//!
//! 纯函数：不发请求、不读全局状态、不碰 HTTP。
//!
//! 两个入口：
//! - `convert_non_stream`：吃上游的**原始字节 + 状态码**（WP05 接线用这个；它自己判断
//!   3xx / 非 2xx / 2xx，2xx 时用 WP01 的 `MessagesResponse` 反序列化，反序列化失败 → 502 + 诊断）；
//! - `to_chat_completion`：吃**已解析的上游响应**，纯映射（已经解过一遍的不再解一遍）。
//!
//! 口径（每条都有用例）：
//! - `id` 用上游 `message.id` **原样**（不加前缀、不编造）；上游没给 → 502（不编造 id）。
//! - `created` 是网关当前 Unix **秒**（整数）。
//! - `model` 用上游实际模型；上游没给时**回退请求模型**。
//! - `object` 恒为 `chat.completion`。
//! - `choices[0].message.role` 恒为 `assistant`；文本块拼成 `content`（没有文本时是 `null`）；
//!   `thinking` 块**累加**进 `reasoning_content`（**不混进 `content`**）；
//!   `tool_use` 块 → `tool_calls[]`（`id` 原样、`type: "function"`、`function.name` 原样、
//!   `function.arguments` 是**字符串化 JSON**，不是对象）。
//! - `finish_reason` 走 `mapping::finish_reason`；缺失 / 未映射都**回退 `stop`** 并记诊断。
//! - `usage` 按 **OpenAI 语义**：`prompt_tokens` = `input_tokens` 加上
//!   `cache_read_input_tokens` 与 `cache_creation_input_tokens`（OpenAI 的 `prompt_tokens`
//!   含缓存）；`completion_tokens` = `output_tokens`；`total_tokens` = 两者之和；
//!   `prompt_tokens_details.cached_tokens` = `cache_read_input_tokens`。
//!   缺失字段**不写 0**（沿用 `usage/extract.rs` 的 `None` / `Some(0)` 纪律）：算不出来的
//!   字段是 `null`，不是 0。
//!   UsageFact **口径不变**（仍是 Anthropic 原始 `input_tokens`，不含缓存）——两者口径不同
//!   是有意的，不要当成 bug。
//! - 上游错误：**保留状态码与 `message` 原文**，只换信封形状与 `error.type`；`message` 里的
//!   **URL 被遮蔽**（NFR-005 零泄露）。
//! - 上游 3xx：**不透传** → 502 + 诊断（避免客户端跟随到 Anthropic 端点）。
//! - 上游 2xx 但响应体不是合法 Anthropic JSON → 502 + 诊断，**不编造** `chat.completion`。
//!
//! **用量提取不在这里**：WP05 在**上游原始字节**上做，本模块只把已解析的用量映射成给客户端看的
//! `usage` 字段——不在重新编码后的响应上做提取。

use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};

use super::types::{FunctionCall, ToolCall};

use crate::wire::diagnostics::{Diagnostic, DiagnosticLevel};
use crate::wire::error::{from_upstream, ChatErrorEnvelope, GatewayError};
use crate::wire::mapping::{self, OpenAiErrorType};
use crate::wire::util::{mask_upstream_urls, unix_now};

use crate::wire::anthropic::{
    ContentBlock, MessagesResponse, UpstreamError, UpstreamErrorEnvelope, Usage,
};

// ─── 诊断代码 ────────────────────────────────────────────────────────────────
//
// 全部是 `&'static str` 常量（与 `mapping.rs` / `diagnostics.rs` 同一套写法）：稳定、可 grep、
// 不随文案变化。响应侧独有的代码定义在这里——`mapping.rs` / `diagnostics.rs` 属已批准的
// WP01 / WP02，不动。

/// 上游 `thinking` 块映射到 `reasoning_content`（spec 自定口径第 4 条：映射 + 记诊断）。
pub const DIAG_THINKING_MAPPED: &str = "thinking_mapped_to_reasoning_content";
/// `redacted_thinking` 块没有明文，被丢弃（不许伪装成思考文本）。
pub const DIAG_REDACTED_THINKING_DROPPED: &str = "redacted_thinking_dropped";
/// 不认识的内容块类型：被忽略（静默丢字段是红线，所以必须留痕）。
pub const DIAG_CONTENT_BLOCK_IGNORED: &str = "content_block_ignored";
/// 上游响应缺 `content`：按空内容处理（能转则转）。
pub const DIAG_MISSING_CONTENT: &str = "missing_content";
/// 上游响应缺必填字段（`id` / `model` / 工具 `id` / 工具 `name`）：不能转 → 502。
pub const DIAG_UPSTREAM_RESPONSE_INCOMPLETE: &str = "upstream_response_incomplete";
/// 上游 2xx 但响应体不是合法 Anthropic JSON：502（不编造成功响应）。
pub const DIAG_UPSTREAM_RESPONSE_INVALID: &str = "upstream_response_invalid";
/// 上游 3xx：不透传，502。
pub const DIAG_UPSTREAM_REDIRECT: &str = "upstream_redirect_not_followed";
/// 上游非 2xx 但响应体不是合法 Anthropic 错误信封：保留状态码，消息用固定文案。
pub const DIAG_UPSTREAM_ERROR_UNPARSABLE: &str = "upstream_error_unparsable";
/// 上游错误消息里的 URL 被遮蔽（零泄露）。
pub const DIAG_UPSTREAM_ERROR_URL_MASKED: &str = "upstream_error_url_masked";
/// 上游命中的停止序列（`stop_sequence`）没有 OpenAI 对应字段：丢弃并留痕。
pub const DIAG_STOP_SEQUENCE_DROPPED: &str = "stop_sequence_dropped";
/// `tool_use.input` 缺失：按空对象 `{}` 序列化（与请求侧「空参数 → `{}`」同一套往返纪律）。
pub const DIAG_MISSING_TOOL_INPUT: &str = "missing_tool_input";

/// `chat.completion` 的对象类型。
pub const OBJECT_CHAT_COMPLETION: &str = "chat.completion";
/// 助手角色。
pub const ROLE_ASSISTANT: &str = "assistant";

// ─── OpenAI 响应类型 ─────────────────────────────────────────────────────────

/// OpenAI 非流式响应（`chat.completion`）。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ChatCompletion {
    /// 响应 id：上游 `message.id` **原样**。
    pub id: String,
    /// 对象类型，恒为 `chat.completion`。
    pub object: String,
    /// 创建时间：网关当前 Unix **秒**（整数）。
    pub created: u64,
    /// 实际服务的模型。
    pub model: String,
    /// 候选列表。v1 只支持一个候选（`n != 1` 在入口就被拒）。
    pub choices: Vec<ChatChoice>,
    /// 用量。上游没给用量时是 `null`（不是 0）。
    #[serde(default)]
    pub usage: Option<ChatUsage>,
}

/// 一个候选。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ChatChoice {
    /// 候选序号，恒为 0。
    pub index: u32,
    /// 助手消息。
    pub message: ChatCompletionMessage,
    /// 对数概率。本网关不产出，恒为 `null`。
    #[serde(default)]
    pub logprobs: Option<Value>,
    /// 结束原因。
    pub finish_reason: String,
}

/// 助手消息。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ChatCompletionMessage {
    /// 角色，恒为 `assistant`。
    pub role: String,
    /// 文本内容。没有文本块时是 `null`（纯工具调用时也是 `null`）。
    #[serde(default)]
    pub content: Option<String>,
    /// 思维链内容（上游 `thinking` 块累加）。没有思维链时**不出现**。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reasoning_content: Option<String>,
    /// 工具调用列表。没有工具调用时**不出现**。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_calls: Option<Vec<ToolCall>>,
}

/// OpenAI 形状的用量（**OpenAI 语义**：`prompt_tokens` 含缓存）。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ChatUsage {
    /// 输入 token（含缓存）。
    #[serde(default)]
    pub prompt_tokens: Option<u32>,
    /// 输出 token。
    #[serde(default)]
    pub completion_tokens: Option<u32>,
    /// 输入 + 输出。任一算不出来就是 `null`。
    #[serde(default)]
    pub total_tokens: Option<u32>,
    /// 输入 token 的明细。缓存字段缺失时**不出现**。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub prompt_tokens_details: Option<PromptTokensDetails>,
}

/// 输入 token 的明细。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PromptTokensDetails {
    /// 命中缓存的输入 token 数。
    #[serde(default)]
    pub cached_tokens: Option<u32>,
}

// ─── 转换结果 ────────────────────────────────────────────────────────────────

/// 转换成功的产物：`chat.completion` + 转换期诊断。
#[derive(Debug, Clone, PartialEq)]
pub struct ChatCompletionResult {
    /// 转换后的响应。
    pub completion: ChatCompletion,
    /// 转换期诊断（有损 / 回退 / 丢弃都留痕）。
    pub diagnostics: Vec<Diagnostic>,
}

/// 转换失败：给客户端的 502 + 伴随诊断。
///
/// 与 `convert.rs` 的 `ConversionError` 同一套形状（错误 + 诊断）。
#[derive(Debug, Clone, PartialEq)]
pub struct ResponseError {
    /// 给客户端的错误（502）。
    pub error: GatewayError,
    /// 伴随诊断。
    pub diagnostics: Vec<Diagnostic>,
}

/// 非流式响应转换的最终产物。
#[derive(Debug, Clone, PartialEq)]
pub enum ConvertedResponse {
    /// 上游 2xx 且转换成功：给客户端 200 + `chat.completion`。
    Completion(ChatCompletionResult),
    /// 上游非 2xx，或上游 2xx 但转换失败：给客户端错误状态码 + OpenAI 错误信封。
    Error {
        /// 给客户端的状态码（上游非 2xx 时是上游状态码；转换失败时是 502）。
        status: u16,
        /// OpenAI 形状的错误信封。
        envelope: ChatErrorEnvelope,
        /// 转换期诊断。
        diagnostics: Vec<Diagnostic>,
    },
}

// ─── 入口 ────────────────────────────────────────────────────────────────────

/// 上游非流式响应（原始字节 + 状态码）→ OpenAI 响应。
///
/// `status` 是上游状态码，`body` 是上游的**原始响应字节**。
///
/// 分支：
/// - **3xx** → **不透传**（spec 自定口径第 6 条：避免客户端跟随到 Anthropic 端点）→ 502 + 诊断；
/// - **其它非 2xx** → OpenAI 错误信封，**保留上游状态码与 `message` 原文**（URL 遮蔽）；
/// - **2xx** → 解析上游响应再映射；解析失败或必填字段缺失 → 502 + 诊断，
///   **不编造** `chat.completion`。
///
/// `request_model` 是客户端请求的模型名：上游响应没给 `model` 时用它兜底。
pub fn convert_non_stream(
    status: u16,
    body: &[u8],
    request_model: Option<&str>,
) -> ConvertedResponse {
    if (300..400).contains(&status) {
        let diagnostics = vec![Diagnostic::new(
            DIAG_UPSTREAM_REDIRECT,
            "status",
            DiagnosticLevel::Error,
        )];
        return ConvertedResponse::Error {
            status: 502,
            envelope: GatewayError::UpstreamUnavailable(
                "upstream returned a redirect response".to_string(),
            )
            .envelope(),
            diagnostics,
        };
    }
    if !(200..300).contains(&status) {
        let (status, envelope, diagnostics) = convert_upstream_error(status, body);
        return ConvertedResponse::Error {
            status,
            envelope,
            diagnostics,
        };
    }
    match serde_json::from_slice::<MessagesResponse>(body) {
        Ok(upstream) => match to_chat_completion(&upstream, request_model) {
            Ok(result) => ConvertedResponse::Completion(result),
            Err(error) => ConvertedResponse::Error {
                status: error.error.status(),
                envelope: error.error.envelope(),
                diagnostics: error.diagnostics,
            },
        },
        Err(_) => {
            let diagnostics = vec![Diagnostic::new(
                DIAG_UPSTREAM_RESPONSE_INVALID,
                "body",
                DiagnosticLevel::Error,
            )];
            ConvertedResponse::Error {
                status: 502,
                envelope: GatewayError::UpstreamUnavailable(
                    "upstream response is not valid Anthropic JSON".to_string(),
                )
                .envelope(),
                diagnostics,
            }
        }
    }
}

/// 已解析的上游响应 → `chat.completion`（纯映射）。
///
/// **不解字节**：已经解析过的不再解一遍。字节入口是 `convert_non_stream`。
///
/// 失败一律是 502（`GatewayError::UpstreamUnavailable`）：上游缺必填字段时
/// **不能编造**一个看起来合法的响应。
pub fn to_chat_completion(
    upstream: &MessagesResponse,
    request_model: Option<&str>,
) -> Result<ChatCompletionResult, ResponseError> {
    let mut diagnostics: Vec<Diagnostic> = Vec::new();

    // id：上游没给就没有 id——不编造。
    let Some(id) = upstream.id.clone() else {
        return Err(incomplete("id", &mut diagnostics));
    };
    // model：上游实际模型优先，缺失回退请求模型。
    let Some(model) = upstream
        .model
        .clone()
        .or_else(|| request_model.map(str::to_string))
    else {
        return Err(incomplete("model", &mut diagnostics));
    };

    // content：缺失按空内容处理（能转则转 + 诊断）。
    let blocks: &[ContentBlock] = match &upstream.content {
        Some(blocks) => blocks.as_slice(),
        None => {
            diagnostics.push(Diagnostic::new(
                DIAG_MISSING_CONTENT,
                "content",
                DiagnosticLevel::Warn,
            ));
            &[]
        }
    };

    let mut text = String::new();
    let mut reasoning = String::new();
    let mut tool_calls: Vec<ToolCall> = Vec::new();

    for (index, block) in blocks.iter().enumerate() {
        match block.kind.as_str() {
            "text" => {
                if let Some(chunk) = &block.text {
                    text.push_str(chunk);
                }
            }
            "thinking" => {
                // 累加**所有** thinking 块，不是只取第一个。
                diagnostics.push(Diagnostic::new(
                    DIAG_THINKING_MAPPED,
                    format!("content[{index}].thinking"),
                    DiagnosticLevel::Info,
                ));
                if let Some(chunk) = &block.thinking {
                    reasoning.push_str(chunk);
                }
            }
            "redacted_thinking" => {
                // 没有明文，丢弃——不许伪装成思考文本。
                diagnostics.push(Diagnostic::new(
                    DIAG_REDACTED_THINKING_DROPPED,
                    format!("content[{index}]"),
                    DiagnosticLevel::Warn,
                ));
            }
            "tool_use" => {
                let Some(tool_id) = block.id.as_deref() else {
                    return Err(incomplete(
                        &format!("content[{index}].id"),
                        &mut diagnostics,
                    ));
                };
                let Some(name) = block.name.as_deref() else {
                    return Err(incomplete(
                        &format!("content[{index}].name"),
                        &mut diagnostics,
                    ));
                };
                let arguments = match &block.input {
                    Some(input) => {
                        serde_json::to_string(input).unwrap_or_else(|_| "{}".to_string())
                    }
                    None => {
                        diagnostics.push(Diagnostic::new(
                            DIAG_MISSING_TOOL_INPUT,
                            format!("content[{index}].input"),
                            DiagnosticLevel::Info,
                        ));
                        "{}".to_string()
                    }
                };
                tool_calls.push(ToolCall {
                    // id 用上游 tool_use.id 原样，不加 call_ / chatcmpl- 前缀。
                    id: mapping::tool_call_id(tool_id).to_string(),
                    kind: "function".to_string(),
                    function: FunctionCall {
                        // 工具名不截断（上游允许 128 字符）。
                        name: name.to_string(),
                        // arguments 必须是**字符串化 JSON**，不是对象。
                        arguments,
                    },
                    unknown: Map::new(),
                });
            }
            _ => {
                // 不认识的块类型：忽略但留痕（静默丢字段是红线）。
                diagnostics.push(Diagnostic::new(
                    DIAG_CONTENT_BLOCK_IGNORED,
                    format!("content[{index}]"),
                    DiagnosticLevel::Warn,
                ));
            }
        }
    }

    // finish_reason：走 WP01 的映射表；缺失 / 未映射都回退 stop 并记诊断。
    let mapped = mapping::finish_reason(upstream.stop_reason.as_deref());
    if let Some(code) = mapped.diagnostic {
        diagnostics.push(Diagnostic::new(code, "stop_reason", DiagnosticLevel::Warn));
    }
    if upstream.stop_sequence.is_some() {
        // OpenAI 的 chat.completion 没有对应字段，只能丢——但要留痕。
        diagnostics.push(Diagnostic::new(
            DIAG_STOP_SEQUENCE_DROPPED,
            "stop_sequence",
            DiagnosticLevel::Info,
        ));
    }

    let message = ChatCompletionMessage {
        role: ROLE_ASSISTANT.to_string(),
        content: (!text.is_empty()).then_some(text),
        reasoning_content: (!reasoning.is_empty()).then_some(reasoning),
        tool_calls: (!tool_calls.is_empty()).then_some(tool_calls),
    };

    let completion = ChatCompletion {
        id,
        object: OBJECT_CHAT_COMPLETION.to_string(),
        created: unix_now(),
        model,
        choices: vec![ChatChoice {
            index: 0,
            message,
            logprobs: None,
            finish_reason: mapped.value.as_str().to_string(),
        }],
        usage: upstream.usage.as_ref().map(convert_usage),
    };

    Ok(ChatCompletionResult {
        completion,
        diagnostics,
    })
}

// ─── 用量 ────────────────────────────────────────────────────────────────────

/// Anthropic 用量 → OpenAI 形状。
///
/// **OpenAI 语义**：`prompt_tokens` 含缓存。缺失字段不写 0——算不出来就是 `None`。
///
/// `pub`：WP04 的流式 usage chunk 复用**同一个**映射，两处口径不可能漂移。
pub fn convert_usage(usage: &Usage) -> ChatUsage {
    let prompt_tokens = prompt_tokens(usage);
    let completion_tokens = usage.output_tokens;
    let total_tokens = match (prompt_tokens, completion_tokens) {
        (Some(prompt), Some(completion)) => Some(prompt.saturating_add(completion)),
        _ => None,
    };
    ChatUsage {
        prompt_tokens,
        completion_tokens,
        total_tokens,
        prompt_tokens_details: usage
            .cache_read_input_tokens
            .map(|cached| PromptTokensDetails {
                cached_tokens: Some(cached),
            }),
    }
}

/// `prompt_tokens` = `input_tokens` + `cache_read_input_tokens` + `cache_creation_input_tokens`。
///
/// OpenAI 的 `prompt_tokens` **含缓存**（三家参考实现一致）。三个字段全缺时是 `None`；
/// 真实 0 值保留为 `Some(0)`。
fn prompt_tokens(usage: &Usage) -> Option<u32> {
    let input = usage.input_tokens;
    let cache_read = usage.cache_read_input_tokens;
    let cache_creation = usage.cache_creation_input_tokens;
    if input.is_none() && cache_read.is_none() && cache_creation.is_none() {
        return None;
    }
    Some(
        input
            .unwrap_or(0)
            .saturating_add(cache_read.unwrap_or(0))
            .saturating_add(cache_creation.unwrap_or(0)),
    )
}

// ─── 上游错误 ────────────────────────────────────────────────────────────────

/// 上游非 2xx → OpenAI 错误信封。
///
/// **保留上游状态码与 `message` 原文**（URL 遮蔽），只换信封形状与 `error.type`。
/// 响应体不是合法 Anthropic 错误信封时：保留状态码，消息用固定文案（不编造上游原文）。
fn convert_upstream_error(status: u16, body: &[u8]) -> (u16, ChatErrorEnvelope, Vec<Diagnostic>) {
    let mut diagnostics: Vec<Diagnostic> = Vec::new();
    let Ok(envelope) = serde_json::from_slice::<UpstreamErrorEnvelope>(body) else {
        diagnostics.push(Diagnostic::new(
            DIAG_UPSTREAM_ERROR_UNPARSABLE,
            "body",
            DiagnosticLevel::Warn,
        ));
        return (
            status,
            ChatErrorEnvelope::of(
                OpenAiErrorType::Api,
                "upstream returned an error response that could not be parsed",
            ),
            diagnostics,
        );
    };

    let upstream_error = envelope.error;
    let (message, masked) = mask_upstream_urls(&upstream_error.message);
    if masked {
        diagnostics.push(Diagnostic::new(
            DIAG_UPSTREAM_ERROR_URL_MASKED,
            "error.message",
            DiagnosticLevel::Info,
        ));
    }
    // 遮蔽后的副本交给 WP01 的转换器：状态码 / message 原文 / code 都保留，只换 type。
    let masked_error = UpstreamError {
        error_type: upstream_error.error_type,
        message,
        code: upstream_error.code,
        unknown: upstream_error.unknown,
    };
    let converted = from_upstream(status, &masked_error);
    if let Some(code) = converted.diagnostic {
        diagnostics.push(Diagnostic::new(code, "error.type", DiagnosticLevel::Warn));
    }
    (converted.status, converted.envelope, diagnostics)
}

// ─── 工具 ────────────────────────────────────────────────────────────────────

/// 上游响应缺必填字段：502 + 诊断。
fn incomplete(path: &str, diagnostics: &mut Vec<Diagnostic>) -> ResponseError {
    diagnostics.push(Diagnostic::new(
        DIAG_UPSTREAM_RESPONSE_INCOMPLETE,
        path,
        DiagnosticLevel::Error,
    ));
    ResponseError {
        error: GatewayError::UpstreamUnavailable(format!(
            "upstream response is missing required field: {path}"
        )),
        diagnostics: diagnostics.clone(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// 造一个上游响应。
    fn parse_upstream(value: serde_json::Value) -> MessagesResponse {
        serde_json::from_value(value).expect("夹具是合法的 Anthropic 响应")
    }

    /// 把转换结果摊成 JSON，便于断言线上形状。
    fn completion_value(result: &ChatCompletionResult) -> serde_json::Value {
        serde_json::to_value(&result.completion).expect("chat.completion 可序列化")
    }

    /// 诊断代码列表。
    fn codes(diagnostics: &[Diagnostic]) -> Vec<&'static str> {
        diagnostics
            .iter()
            .map(|diagnostic| diagnostic.code)
            .collect()
    }

    /// 纯文本响应：形状、id、created、finish_reason、usage 三字段。
    #[test]
    fn text_response_becomes_chat_completion() {
        let upstream = parse_upstream(json!({
            "id": "msg_01",
            "type": "message",
            "role": "assistant",
            "model": "claude-x",
            "content": [{"type": "text", "text": "你好"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 4}
        }));
        let result = to_chat_completion(&upstream, None).expect("可转");
        let value = completion_value(&result);
        assert_eq!(value["object"], json!("chat.completion"));
        assert_eq!(value["id"], json!("msg_01"));
        assert_eq!(value["model"], json!("claude-x"));
        assert!(value["created"].as_u64().expect("created 是整数") > 1_700_000_000);
        assert_eq!(value["choices"][0]["index"], json!(0));
        assert_eq!(value["choices"][0]["message"]["role"], json!("assistant"));
        assert_eq!(value["choices"][0]["message"]["content"], json!("你好"));
        assert_eq!(value["choices"][0]["finish_reason"], json!("stop"));
        assert_eq!(value["usage"]["prompt_tokens"], json!(10));
        assert_eq!(value["usage"]["completion_tokens"], json!(4));
        assert_eq!(value["usage"]["total_tokens"], json!(14));
        assert!(result.diagnostics.is_empty());
    }

    /// 工具调用：id 原样、类型 function、arguments 是**字符串化 JSON**。
    #[test]
    fn tool_use_becomes_tool_calls_with_stringified_arguments() {
        let upstream = parse_upstream(json!({
            "id": "msg_02",
            "model": "claude-x",
            "content": [
                {"type": "text", "text": "查天气"},
                {"type": "tool_use", "id": "toolu_01", "name": "get_weather", "input": {"city": "BJ"}}
            ],
            "stop_reason": "tool_use"
        }));
        let result = to_chat_completion(&upstream, None).expect("可转");
        let value = completion_value(&result);
        let call = &value["choices"][0]["message"]["tool_calls"][0];
        assert_eq!(call["id"], json!("toolu_01"));
        assert_eq!(call["type"], json!("function"));
        assert_eq!(call["function"]["name"], json!("get_weather"));
        // arguments 必须是字符串，不是对象
        assert!(call["function"]["arguments"].is_string());
        assert_eq!(call["function"]["arguments"], json!("{\"city\":\"BJ\"}"));
        assert_eq!(value["choices"][0]["finish_reason"], json!("tool_calls"));
        assert_eq!(value["choices"][0]["message"]["content"], json!("查天气"));
    }

    /// 多个工具调用：顺序与上游 id 都保留。
    #[test]
    fn multiple_tool_calls_keep_order_and_upstream_ids() {
        let upstream = parse_upstream(json!({
            "id": "msg_03",
            "model": "claude-x",
            "content": [
                {"type": "tool_use", "id": "toolu_a", "name": "f1", "input": {"x": 1}},
                {"type": "tool_use", "id": "toolu_b", "name": "f2", "input": {}}
            ],
            "stop_reason": "tool_use"
        }));
        let result = to_chat_completion(&upstream, None).expect("可转");
        let value = completion_value(&result);
        let calls = value["choices"][0]["message"]["tool_calls"]
            .as_array()
            .expect("tool_calls 是数组");
        assert_eq!(calls.len(), 2);
        assert_eq!(calls[0]["id"], json!("toolu_a"));
        assert_eq!(calls[0]["function"]["name"], json!("f1"));
        assert_eq!(calls[0]["function"]["arguments"], json!("{\"x\":1}"));
        assert_eq!(calls[1]["id"], json!("toolu_b"));
        assert_eq!(calls[1]["function"]["arguments"], json!("{}"));
    }

    /// 工具名不截断（上游允许 128 字符，OpenAI 的 64 上限是别的实现的规矩）。
    #[test]
    fn tool_name_is_not_truncated() {
        let name = "n".repeat(128);
        let upstream = parse_upstream(json!({
            "id": "msg_04",
            "model": "claude-x",
            "content": [{"type": "tool_use", "id": "toolu_x", "name": name, "input": {}}],
            "stop_reason": "tool_use"
        }));
        let result = to_chat_completion(&upstream, None).expect("可转");
        let value = completion_value(&result);
        assert_eq!(
            value["choices"][0]["message"]["tool_calls"][0]["function"]["name"],
            json!(name)
        );
    }

    /// thinking 累加所有块，进 reasoning_content，不混进 content。
    #[test]
    fn thinking_becomes_reasoning_content_and_never_enters_content() {
        let upstream = parse_upstream(json!({
            "id": "msg_05",
            "model": "claude-x",
            "content": [
                {"type": "thinking", "thinking": "先想一下", "signature": "sig"},
                {"type": "text", "text": "答案"},
                {"type": "thinking", "thinking": "再想一点"}
            ],
            "stop_reason": "end_turn"
        }));
        let result = to_chat_completion(&upstream, None).expect("可转");
        let value = completion_value(&result);
        let message = &value["choices"][0]["message"];
        assert_eq!(message["reasoning_content"], json!("先想一下再想一点"));
        assert_eq!(message["content"], json!("答案"));
        assert!(codes(&result.diagnostics).contains(&DIAG_THINKING_MAPPED));
    }

    /// redacted_thinking 没有明文：丢弃 + 诊断，不许伪装成思考文本。
    #[test]
    fn redacted_thinking_is_dropped_with_diagnostic() {
        let upstream = parse_upstream(json!({
            "id": "msg_06",
            "model": "claude-x",
            "content": [
                {"type": "redacted_thinking", "data": "encrypted"},
                {"type": "text", "text": "答案"}
            ],
            "stop_reason": "end_turn"
        }));
        let result = to_chat_completion(&upstream, None).expect("可转");
        let value = completion_value(&result);
        let message = &value["choices"][0]["message"];
        assert!(message.get("reasoning_content").is_none());
        assert_eq!(message["content"], json!("答案"));
        assert!(codes(&result.diagnostics).contains(&DIAG_REDACTED_THINKING_DROPPED));
    }

    /// 不认识的内容块：忽略但留痕。
    #[test]
    fn unknown_content_block_is_ignored_with_diagnostic() {
        let upstream = parse_upstream(json!({
            "id": "msg_07",
            "model": "claude-x",
            "content": [
                {"type": "image", "source": {"data": "..."}},
                {"type": "text", "text": "答案"}
            ],
            "stop_reason": "end_turn"
        }));
        let result = to_chat_completion(&upstream, None).expect("可转");
        let value = completion_value(&result);
        assert_eq!(value["choices"][0]["message"]["content"], json!("答案"));
        assert!(codes(&result.diagnostics).contains(&DIAG_CONTENT_BLOCK_IGNORED));
    }

    /// usage 按 OpenAI 语义：prompt_tokens 含缓存（读 + 写）。
    #[test]
    fn usage_counts_cache_tokens_into_prompt_tokens() {
        let upstream = parse_upstream(json!({
            "id": "msg_08",
            "model": "claude-x",
            "content": [{"type": "text", "text": "hi"}],
            "stop_reason": "end_turn",
            "usage": {
                "input_tokens": 10,
                "output_tokens": 5,
                "cache_read_input_tokens": 3,
                "cache_creation_input_tokens": 2
            }
        }));
        let result = to_chat_completion(&upstream, None).expect("可转");
        let value = completion_value(&result);
        assert_eq!(value["usage"]["prompt_tokens"], json!(15));
        assert_eq!(value["usage"]["completion_tokens"], json!(5));
        assert_eq!(value["usage"]["total_tokens"], json!(20));
        assert_eq!(
            value["usage"]["prompt_tokens_details"]["cached_tokens"],
            json!(3)
        );
    }

    /// 缺失的用量字段是 null，不是 0；真实 0 值保留。
    #[test]
    fn missing_usage_fields_stay_null_not_zero() {
        let upstream = parse_upstream(json!({
            "id": "msg_09",
            "model": "claude-x",
            "content": [{"type": "text", "text": "hi"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 0}
        }));
        let result = to_chat_completion(&upstream, None).expect("可转");
        let value = completion_value(&result);
        assert_eq!(value["usage"]["prompt_tokens"], json!(0));
        assert_eq!(value["usage"]["completion_tokens"], json!(null));
        assert_eq!(value["usage"]["total_tokens"], json!(null));
        assert!(value["usage"].get("prompt_tokens_details").is_none());
    }

    /// 上游完全没有用量：usage 是 null，不是 0。
    #[test]
    fn absent_usage_becomes_null() {
        let upstream = parse_upstream(json!({
            "id": "msg_10",
            "model": "claude-x",
            "content": [{"type": "text", "text": "hi"}],
            "stop_reason": "end_turn"
        }));
        let result = to_chat_completion(&upstream, None).expect("可转");
        let value = completion_value(&result);
        assert!(value["usage"].is_null());
    }

    /// stop_reason 全映射。
    #[test]
    fn stop_reason_maps_every_branch() {
        for (stop_reason, expected) in [
            ("end_turn", "stop"),
            ("stop_sequence", "stop"),
            ("max_tokens", "length"),
            ("tool_use", "tool_calls"),
        ] {
            let upstream = parse_upstream(json!({
                "id": "msg_11",
                "model": "claude-x",
                "content": [{"type": "text", "text": "hi"}],
                "stop_reason": stop_reason
            }));
            let result = to_chat_completion(&upstream, None).expect("可转");
            let value = completion_value(&result);
            assert_eq!(
                value["choices"][0]["finish_reason"],
                json!(expected),
                "{stop_reason}"
            );
            assert!(result.diagnostics.is_empty(), "{stop_reason}");
        }
    }

    /// 未映射的 stop_reason：回退 stop + 诊断。
    #[test]
    fn unmapped_stop_reason_falls_back_to_stop_with_diagnostic() {
        let upstream = parse_upstream(json!({
            "id": "msg_12",
            "model": "claude-x",
            "content": [{"type": "text", "text": "hi"}],
            "stop_reason": "brand_new_reason"
        }));
        let result = to_chat_completion(&upstream, None).expect("可转");
        let value = completion_value(&result);
        assert_eq!(value["choices"][0]["finish_reason"], json!("stop"));
        assert!(codes(&result.diagnostics).contains(&mapping::DIAG_UNMAPPED_STOP_REASON));
    }

    /// 缺 content / stop_reason：能转则转（回退 + 诊断）。
    #[test]
    fn missing_content_and_stop_reason_fall_back_with_diagnostics() {
        let upstream = parse_upstream(json!({"id": "msg_13", "model": "claude-x"}));
        let result = to_chat_completion(&upstream, None).expect("能转则转");
        let value = completion_value(&result);
        assert_eq!(value["choices"][0]["finish_reason"], json!("stop"));
        assert_eq!(value["choices"][0]["message"]["content"], json!(null));
        assert!(value["choices"][0]["message"].get("tool_calls").is_none());
        assert!(codes(&result.diagnostics).contains(&DIAG_MISSING_CONTENT));
        assert!(codes(&result.diagnostics).contains(&mapping::DIAG_MISSING_STOP_REASON));
    }

    /// 上游没给 model：回退请求模型。
    #[test]
    fn upstream_model_falls_back_to_request_model() {
        let upstream = parse_upstream(json!({
            "id": "msg_14",
            "content": [{"type": "text", "text": "hi"}],
            "stop_reason": "end_turn"
        }));
        let result = to_chat_completion(&upstream, Some("gpt-4o-mini")).expect("可转");
        let value = completion_value(&result);
        assert_eq!(value["model"], json!("gpt-4o-mini"));
    }

    /// 上游没给 id：502，不编造 id。
    #[test]
    fn missing_id_is_502_not_invented() {
        let upstream = parse_upstream(json!({
            "model": "claude-x",
            "content": [{"type": "text", "text": "hi"}],
            "stop_reason": "end_turn"
        }));
        let error = to_chat_completion(&upstream, None).expect_err("缺 id 不编造");
        assert_eq!(error.error.status(), 502);
        assert!(codes(&error.diagnostics).contains(&DIAG_UPSTREAM_RESPONSE_INCOMPLETE));
    }

    /// 工具调用缺 id / 缺名字：502，不编造。
    #[test]
    fn incomplete_tool_use_is_502() {
        for content in [
            json!([{"type": "tool_use", "name": "f", "input": {}}]),
            json!([{"type": "tool_use", "id": "toolu_x", "input": {}}]),
        ] {
            let upstream = parse_upstream(json!({
                "id": "msg_15",
                "model": "claude-x",
                "content": content,
                "stop_reason": "tool_use"
            }));
            let error = to_chat_completion(&upstream, None).expect_err("缺必填字段不编造");
            assert_eq!(error.error.status(), 502);
        }
    }

    /// 工具入参缺失：按空对象序列化（与请求侧同一套往返纪律）。
    #[test]
    fn missing_tool_input_becomes_empty_object() {
        let upstream = parse_upstream(json!({
            "id": "msg_16",
            "model": "claude-x",
            "content": [{"type": "tool_use", "id": "toolu_x", "name": "f"}],
            "stop_reason": "tool_use"
        }));
        let result = to_chat_completion(&upstream, None).expect("可转");
        let value = completion_value(&result);
        assert_eq!(
            value["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"],
            json!("{}")
        );
        assert!(codes(&result.diagnostics).contains(&DIAG_MISSING_TOOL_INPUT));
    }

    /// 字节入口：合法上游响应转成 chat.completion。
    #[test]
    fn convert_non_stream_returns_completion_for_valid_upstream() {
        let body = br#"{"id":"msg_17","model":"claude-x","content":[{"type":"text","text":"hi"}],"stop_reason":"end_turn","usage":{"input_tokens":1,"output_tokens":2}}"#;
        let converted = convert_non_stream(200, body, Some("gpt-4o-mini"));
        let ConvertedResponse::Completion(result) = converted else {
            panic!("合法上游响应应转成 chat.completion");
        };
        let value = completion_value(&result);
        assert_eq!(value["object"], json!("chat.completion"));
        assert_eq!(value["choices"][0]["message"]["content"], json!("hi"));
        assert_eq!(value["usage"]["total_tokens"], json!(3));
    }

    /// 上游错误：状态码、message 原文、code 都保留，只换 type 与信封形状。
    #[test]
    fn upstream_error_keeps_status_message_and_code() {
        let body =
            br#"{"type":"error","error":{"type":"rate_limit_error","message":"slow down","code":"429"}}"#;
        let converted = convert_non_stream(429, body, None);
        let ConvertedResponse::Error {
            status,
            envelope,
            diagnostics,
        } = converted
        else {
            panic!("上游错误应走 Error 分支");
        };
        assert_eq!(status, 429);
        assert_eq!(envelope.error.message, "slow down");
        assert_eq!(envelope.error.error_type, "rate_limit_error");
        assert_eq!(envelope.error.code.as_deref(), Some("429"));
        assert!(diagnostics.is_empty());
    }

    /// 上游错误的 message 保留原文，但 URL 被遮蔽（零泄露）。
    #[test]
    fn upstream_error_message_masks_urls() {
        let body = br#"{"type":"error","error":{"type":"api_error","message":"failed to reach https://api.example.com/v1/messages?key=abc"}}"#;
        let converted = convert_non_stream(500, body, None);
        let ConvertedResponse::Error {
            envelope,
            diagnostics,
            ..
        } = converted
        else {
            panic!("上游错误应走 Error 分支");
        };
        assert!(
            !envelope.error.message.contains("api.example.com"),
            "{}",
            envelope.error.message
        );
        assert!(
            envelope.error.message.contains("[redacted-url]"),
            "{}",
            envelope.error.message
        );
        // 原文的其余部分保留
        assert!(envelope.error.message.contains("failed to reach"));
        assert!(codes(&diagnostics).contains(&DIAG_UPSTREAM_ERROR_URL_MASKED));
    }

    /// 上游错误体不是合法 Anthropic 错误信封：保留状态码，消息用固定文案。
    #[test]
    fn unparsable_upstream_error_keeps_status() {
        let converted = convert_non_stream(503, b"<html>bad gateway</html>", None);
        let ConvertedResponse::Error {
            status,
            envelope,
            diagnostics,
        } = converted
        else {
            panic!("上游错误应走 Error 分支");
        };
        assert_eq!(status, 503);
        assert_eq!(envelope.error.error_type, "api_error");
        assert!(codes(&diagnostics).contains(&DIAG_UPSTREAM_ERROR_UNPARSABLE));
    }

    /// 上游 3xx 不再由纯转换函数改写成 502；转换入口在进入转换前按直通规则透传。
    #[test]
    fn redirect_is_not_converted_to_502() {
        let converted = convert_non_stream(302, b"", None);
        let ConvertedResponse::Error {
            status,
            diagnostics,
            ..
        } = converted
        else {
            panic!("3xx 不能变成成功响应");
        };
        assert_eq!(status, 302, "3xx 不应被纯转换函数改写成 502");
        assert!(
            !codes(&diagnostics)
                .iter()
                .any(|code| *code == "upstream_redirect_not_followed"),
            "3xx 转 502 分支与诊断应已移除: {diagnostics:?}"
        );
    }

    /// 上游 200 但响应体不是合法 Anthropic JSON：502，不编造 chat.completion。
    #[test]
    fn invalid_upstream_json_is_502_and_never_a_fake_completion() {
        let converted = convert_non_stream(200, b"not json at all", None);
        let ConvertedResponse::Error {
            status,
            envelope,
            diagnostics,
        } = converted
        else {
            panic!("非法 JSON 不能返回成功响应");
        };
        assert_eq!(status, 502);
        assert_eq!(envelope.error.error_type, "api_error");
        assert!(codes(&diagnostics).contains(&DIAG_UPSTREAM_RESPONSE_INVALID));
    }
}
