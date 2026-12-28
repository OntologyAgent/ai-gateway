//! 非流式响应转换：Anthropic Messages 响应 → OpenAI Responses `response` 对象。
//!
//! 纯函数：不发请求、不读全局状态、不碰 HTTP。
//!
//! 两个入口：
//! - `convert_non_stream`：吃上游的**原始字节 + 状态码**（WP05 接线用这个；它自己判断
//!   3xx / 非 2xx / 2xx，2xx 时反序列化上游响应，失败 → 502 + 诊断）；
//! - `to_responses_response`：吃**已解析的上游响应**，纯映射（已经解过一遍的不再解一遍）。
//!
//! 口径（每条都有用例）：
//! - `object` 恒为 `response`；`id` 用上游 `message.id` **原样**（不加 `resp_` 前缀、不编造）；
//!   上游没给 → 502。
//! - `created_at` 是网关当前 Unix **秒**；`model` 用上游实际模型，缺失回退请求模型。
//! - **一个 Anthropic 文本块 = 一个 Responses `message` item**（不做多块拼接，非流式与流式同构）。
//! - `tool_use` → `function_call` item：`id` 与 `call_id` 都用上游 `tool_use.id` **原样**，
//!   `arguments` 是**字符串化 JSON**（不是对象）；`input` 缺失按 `"{}"` + 诊断。
//! - `thinking` → `reasoning` item（`summary` 一段）；`redacted_thinking` 没有明文，丢弃 + 诊断。
//! - `status` 走 `mapping::status_from_stop_reason`；撞到 `max_tokens` 时
//!   `status = "incomplete"` 且 `incomplete_details.reason = "max_output_tokens"`。
//! - `usage` 按 **OpenAI 语义**（`input_tokens` 含缓存）；算不出来的字段写 `null`，不写 0。
//! - 回显请求字段：能回显就回显，缺失写 `null`；`previous_response_id` 恒 `null`、`store` 恒 `false`。
//! - 上游错误：**保留状态码与 `message` 原文**，只换信封形状与 `error.type`；`message` 里的 URL 被遮蔽。
//! - 上游 3xx：**不透传** → 502 + 诊断（避免客户端跟随到 Anthropic 端点）。
//! - 上游 2xx 但响应体不是合法 Anthropic JSON → 502 + 诊断，**不编造** `response` 对象。
//!
//! **错误信封复用 `chat::error`**（Responses 与 Chat Completions 用同一个 OpenAI 错误信封），
//! 一行不改。URL 遮蔽与 Unix 秒取自 `chat::response` 的 `pub` 函数（同一份实现，不复制）。
//!
//! **用量提取不在这里**：WP05 在**上游原始字节**上做（`usage::extract::extract_non_stream`），
//! 本模块只把已解析的用量映射成给客户端看的 `usage` 字段。

use serde_json::Value;

use crate::wire::anthropic::{
    ContentBlock, MessagesResponse, UpstreamError, UpstreamErrorEnvelope,
};
use crate::wire::diagnostics::{Diagnostic, DiagnosticLevel};
use crate::wire::error::{from_upstream, ChatErrorEnvelope, GatewayError};
use crate::wire::mapping::OpenAiErrorType;
use crate::wire::util::{mask_upstream_urls, unix_now};

use super::diagnostics::{
    DIAG_REDACTED_THINKING_DROPPED, DIAG_TOOL_INPUT_MISSING, DIAG_UNKNOWN_CONTENT_BLOCK,
    DIAG_UPSTREAM_INCOMPLETE, DIAG_UPSTREAM_NOT_ANTHROPIC, DIAG_UPSTREAM_REDIRECT,
};
use super::mapping::{self, ResponseStatus};
use super::types::{
    IncompleteDetails, OutputContentPart, OutputItem, ResponsesRequest, ResponsesResponse,
    SummaryPart,
};

// ─── 诊断代码（响应侧独有）───────────────────────────────────────────────────
//
// 与 chat 入口同一套写法：稳定、可 grep、不随文案变化。跨模块共用的代码在
// `responses::diagnostics`（WP01 已批准），这里只补响应侧独有的。

/// 上游响应缺 `content`：按空输出处理（能转则转）。
pub const DIAG_MISSING_CONTENT: &str = "missing_content";
/// 上游文本块没有 `text` 字段：整块丢弃（不编造空文本 item）。
pub const DIAG_TEXT_BLOCK_WITHOUT_TEXT: &str = "text_block_without_text";
/// 上游 `thinking` 块没有 `thinking` 字段：整块丢弃。
pub const DIAG_THINKING_WITHOUT_TEXT: &str = "thinking_block_without_text";
/// 上游命中的停止序列（`stop_sequence`）没有 Responses 对应字段：丢弃并留痕。
pub const DIAG_STOP_SEQUENCE_DROPPED: &str = "stop_sequence_dropped";
/// 上游非 2xx 但响应体不是合法 Anthropic 错误信封：保留状态码，消息用固定文案。
pub const DIAG_UPSTREAM_ERROR_UNPARSABLE: &str = "upstream_error_unparsable";
/// 上游错误消息里的 URL 被遮蔽（零泄露）。
pub const DIAG_UPSTREAM_ERROR_URL_MASKED: &str = "upstream_error_url_masked";

/// Responses 的对象类型。
pub const OBJECT_RESPONSE: &str = "response";
/// 助手角色。
pub const ROLE_ASSISTANT: &str = "assistant";
/// 输出项状态（v1 恒为 `completed`）。
pub const ITEM_STATUS_COMPLETED: &str = "completed";

// ─── 回显 ────────────────────────────────────────────────────────────────────

/// 响应里要回显的请求侧字段快照。
///
/// 从解析后的 `ResponsesRequest` 一次性取好（`RequestEcho::from_request`），
/// 转换层只读这份快照——**不接触请求体、不重复解析**。
#[derive(Debug, Clone, Default, PartialEq)]
pub struct RequestEcho {
    /// 请求模型：上游响应没给 `model` 时兜底。
    pub model: Option<String>,
    /// 回显：系统指令。
    pub instructions: Option<Value>,
    /// 回显：工具定义。
    pub tools: Option<Value>,
    /// 回显：工具选择。
    pub tool_choice: Option<Value>,
    /// 回显：采样温度。
    pub temperature: Option<f64>,
    /// 回显：核采样。
    pub top_p: Option<f64>,
    /// 回显：是否允许并行工具调用。
    pub parallel_tool_calls: Option<bool>,
    /// 回显：开发者元数据。
    pub metadata: Option<Value>,
    /// 回显：截断策略。
    pub truncation: Option<Value>,
    /// 回显：终端用户标识。
    pub user: Option<String>,
}

impl RequestEcho {
    /// 从解析后的请求取快照。
    pub fn from_request(request: &ResponsesRequest) -> Self {
        Self {
            model: request.model.clone(),
            instructions: request.instructions.clone(),
            tools: request
                .tools
                .as_ref()
                .and_then(|tools| serde_json::to_value(tools).ok()),
            tool_choice: request
                .tool_choice
                .as_ref()
                .and_then(|choice| serde_json::to_value(choice).ok()),
            temperature: request.temperature,
            top_p: request.top_p,
            parallel_tool_calls: request.parallel_tool_calls,
            metadata: request.metadata.clone(),
            truncation: request.truncation.clone(),
            user: request.user.clone(),
        }
    }
}

// ─── 转换结果 ────────────────────────────────────────────────────────────────

/// 转换成功的产物：`response` 对象 + 转换期诊断。
#[derive(Debug, Clone, PartialEq)]
pub struct ResponsesResult {
    /// 转换后的响应。
    pub response: ResponsesResponse,
    /// 转换期诊断（有损 / 回退 / 丢弃都留痕）。
    pub diagnostics: Vec<Diagnostic>,
}

/// 转换失败：给客户端的 502 + 伴随诊断。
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
    /// 上游 2xx 且转换成功：给客户端 200 + `response` 对象。
    ///
    /// 装箱：成功分支带一整份 `response` 对象（外加一串回显字段），比错误分支大得多；
    /// 不装箱会让每个错误分支也背上这份体积。
    Response(Box<ResponsesResult>),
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

/// 上游非流式响应（原始字节 + 状态码）→ Responses 响应。
///
/// 分支：
/// - **3xx** → **不透传** → 502 + 诊断；
/// - **其它非 2xx** → OpenAI 错误信封，**保留上游状态码与 `message` 原文**（URL 遮蔽）；
/// - **2xx** → 解析上游响应再映射；解析失败或必填字段缺失 → 502 + 诊断，
///   **不编造** `response` 对象。
///
/// `echo` 是请求侧快照：上游响应没给 `model` 时用它的模型兜底，并提供回显字段。
pub fn convert_non_stream(status: u16, body: &[u8], echo: &RequestEcho) -> ConvertedResponse {
    if (300..400).contains(&status) {
        return ConvertedResponse::Error {
            status: 502,
            envelope: GatewayError::UpstreamUnavailable(
                "upstream returned a redirect response".to_string(),
            )
            .envelope(),
            diagnostics: vec![Diagnostic::new(
                DIAG_UPSTREAM_REDIRECT,
                "status",
                DiagnosticLevel::Error,
            )],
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
        Ok(upstream) => match to_responses_response(&upstream, echo) {
            Ok(result) => ConvertedResponse::Response(Box::new(result)),
            Err(error) => ConvertedResponse::Error {
                status: error.error.status(),
                envelope: error.error.envelope(),
                diagnostics: error.diagnostics,
            },
        },
        Err(_) => ConvertedResponse::Error {
            status: 502,
            envelope: GatewayError::UpstreamUnavailable(
                "upstream response is not valid Anthropic JSON".to_string(),
            )
            .envelope(),
            diagnostics: vec![Diagnostic::new(
                DIAG_UPSTREAM_NOT_ANTHROPIC,
                "body",
                DiagnosticLevel::Error,
            )],
        },
    }
}

/// 已解析的上游响应 → `response` 对象（纯映射）。
///
/// **不解字节**：已经解析过的不再解一遍。字节入口是 `convert_non_stream`。
///
/// 失败一律是 502：上游缺必填字段时**不能编造**一个看起来合法的响应。
pub fn to_responses_response(
    upstream: &MessagesResponse,
    echo: &RequestEcho,
) -> Result<ResponsesResult, ResponseError> {
    let mut diagnostics: Vec<Diagnostic> = Vec::new();

    // id：上游没给就没有 id——不编造。
    let Some(id) = upstream.id.clone() else {
        return Err(incomplete("id", &mut diagnostics));
    };
    // model：上游实际模型优先，缺失回退请求模型。
    let Some(model) = upstream.model.clone().or_else(|| echo.model.clone()) else {
        return Err(incomplete("model", &mut diagnostics));
    };

    // content：缺失按空输出处理（能转则转 + 诊断）。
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

    let mut output: Vec<OutputItem> = Vec::new();
    for (index, block) in blocks.iter().enumerate() {
        let position = index as u32;
        match block.kind.as_str() {
            "text" => {
                let Some(text) = block.text.as_deref() else {
                    diagnostics.push(Diagnostic::new(
                        DIAG_TEXT_BLOCK_WITHOUT_TEXT,
                        format!("content[{index}].text"),
                        DiagnosticLevel::Warn,
                    ));
                    continue;
                };
                // 一个文本块 = 一个 message item（不做多块拼接）。
                output.push(OutputItem::Message {
                    id: mapping::message_item_id(&id, position),
                    status: ITEM_STATUS_COMPLETED.to_string(),
                    role: ROLE_ASSISTANT.to_string(),
                    content: vec![OutputContentPart::OutputText {
                        text: text.to_string(),
                        annotations: Vec::new(),
                    }],
                });
            }
            "thinking" => {
                let Some(thinking) = block.thinking.as_deref() else {
                    diagnostics.push(Diagnostic::new(
                        DIAG_THINKING_WITHOUT_TEXT,
                        format!("content[{index}].thinking"),
                        DiagnosticLevel::Warn,
                    ));
                    continue;
                };
                output.push(OutputItem::Reasoning {
                    id: mapping::reasoning_item_id(&id, position),
                    summary: vec![SummaryPart::SummaryText {
                        text: thinking.to_string(),
                    }],
                });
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
                            DIAG_TOOL_INPUT_MISSING,
                            format!("content[{index}].input"),
                            DiagnosticLevel::Info,
                        ));
                        "{}".to_string()
                    }
                };
                output.push(OutputItem::FunctionCall {
                    // id 与 call_id 都用上游 tool_use.id 原样（不编造、不加前缀）。
                    id: mapping::function_call_item_id(tool_id).to_string(),
                    status: ITEM_STATUS_COMPLETED.to_string(),
                    call_id: tool_id.to_string(),
                    name: name.to_string(),
                    // arguments 必须是**字符串化 JSON**，不是对象。
                    arguments,
                });
            }
            _ => {
                // 不认识的块类型：忽略但留痕（静默丢字段是红线）。
                diagnostics.push(Diagnostic::new(
                    DIAG_UNKNOWN_CONTENT_BLOCK,
                    format!("content[{index}]"),
                    DiagnosticLevel::Warn,
                ));
            }
        }
    }

    // status：走 WP01 的映射表；缺失 / 未映射都回退 completed 并记诊断。
    let mapped = mapping::status_from_stop_reason(upstream.stop_reason.as_deref());
    if let Some(code) = mapped.diagnostic {
        diagnostics.push(Diagnostic::new(code, "stop_reason", DiagnosticLevel::Warn));
    }
    if upstream.stop_sequence.is_some() {
        // Responses 的 response 对象没有对应字段，只能丢——但要留痕。
        diagnostics.push(Diagnostic::new(
            DIAG_STOP_SEQUENCE_DROPPED,
            "stop_sequence",
            DiagnosticLevel::Info,
        ));
    }
    let incomplete_details =
        (mapped.value == ResponseStatus::Incomplete).then(|| IncompleteDetails {
            reason: mapping::incomplete_reason(upstream.stop_reason.as_deref()).to_string(),
        });

    let response = ResponsesResponse {
        id,
        object: OBJECT_RESPONSE.to_string(),
        created_at: unix_now(),
        status: mapped.value.as_str().to_string(),
        model,
        output,
        usage: mapping::usage_from_upstream(upstream.usage.as_ref()),
        incomplete_details,
        error: None,
        instructions: echo.instructions.clone(),
        tools: echo.tools.clone(),
        tool_choice: echo.tool_choice.clone(),
        temperature: echo.temperature,
        top_p: echo.top_p,
        parallel_tool_calls: echo.parallel_tool_calls,
        metadata: echo.metadata.clone(),
        // 不做托管状态：恒为 null / false。
        previous_response_id: None,
        store: Some(false),
        truncation: echo.truncation.clone(),
        user: echo.user.clone(),
    };

    Ok(ResponsesResult {
        response,
        diagnostics,
    })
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
    // 遮蔽后的副本交给 chat::error 的转换器：状态码 / message 原文 / code 都保留，只换 type。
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
        DIAG_UPSTREAM_INCOMPLETE,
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
    use crate::responses::diagnostics::{DIAG_MISSING_STOP_REASON, DIAG_UNMAPPED_STOP_REASON};
    use serde_json::json;

    /// 造一个上游响应。
    fn parse_upstream(value: Value) -> MessagesResponse {
        serde_json::from_value(value).expect("夹具是合法的 Anthropic 响应")
    }

    /// 把转换结果摊成 JSON，便于断言线上形状。
    fn response_value(result: &ResponsesResult) -> Value {
        serde_json::to_value(&result.response).expect("response 可序列化")
    }

    /// 诊断代码列表。
    fn codes(diagnostics: &[Diagnostic]) -> Vec<&'static str> {
        diagnostics.iter().map(|d| d.code).collect()
    }

    /// 没有回显的最小快照。
    fn no_echo() -> RequestEcho {
        RequestEcho::default()
    }

    fn convert(value: Value, echo: &RequestEcho) -> Result<ResponsesResult, ResponseError> {
        to_responses_response(&parse_upstream(value), echo)
    }

    // ─── 输出项 ──────────────────────────────────────────────────────────────

    /// 纯文本响应：形状、id 原样、created_at、status、usage。
    #[test]
    fn text_response_becomes_response_object() {
        let result = convert(
            json!({
                "id": "msg_01",
                "type": "message",
                "role": "assistant",
                "model": "claude-x",
                "content": [{"type": "text", "text": "你好"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 10, "output_tokens": 4}
            }),
            &no_echo(),
        )
        .expect("可转");
        let value = response_value(&result);
        assert_eq!(value["object"], json!("response"));
        assert_eq!(value["id"], json!("msg_01"));
        assert_eq!(value["model"], json!("claude-x"));
        assert_eq!(value["status"], json!("completed"));
        assert!(value["created_at"].as_u64().expect("created_at 是整数") > 1_700_000_000);

        let item = &value["output"][0];
        assert_eq!(item["type"], json!("message"));
        assert_eq!(item["id"], json!("msg_01_msg_0"));
        assert_eq!(item["status"], json!("completed"));
        assert_eq!(item["role"], json!("assistant"));
        assert_eq!(item["content"][0]["type"], json!("output_text"));
        assert_eq!(item["content"][0]["text"], json!("你好"));
        assert_eq!(item["content"][0]["annotations"], json!([]));

        assert_eq!(value["usage"]["input_tokens"], json!(10));
        assert_eq!(value["usage"]["output_tokens"], json!(4));
        assert_eq!(value["usage"]["total_tokens"], json!(14));
        assert!(
            result.diagnostics.is_empty(),
            "{:?}",
            codes(&result.diagnostics)
        );
    }

    /// 一个文本块 = 一个 message item（不做多块拼接）；id 可回溯到上游。
    #[test]
    fn each_text_block_becomes_its_own_message_item() {
        let result = convert(
            json!({
                "id": "msg_02",
                "model": "claude-x",
                "content": [
                    {"type": "text", "text": "第一段"},
                    {"type": "text", "text": "第二段"}
                ],
                "stop_reason": "end_turn"
            }),
            &no_echo(),
        )
        .expect("可转");
        let value = response_value(&result);
        let output = value["output"].as_array().expect("output 是数组");
        assert_eq!(output.len(), 2);
        assert_eq!(output[0]["id"], json!("msg_02_msg_0"));
        assert_eq!(output[0]["content"][0]["text"], json!("第一段"));
        assert_eq!(output[1]["id"], json!("msg_02_msg_1"));
        assert_eq!(output[1]["content"][0]["text"], json!("第二段"));
    }

    /// 工具调用：id 与 call_id 都是上游 tool_use.id 原样；arguments 是**字符串化 JSON**。
    #[test]
    fn tool_use_becomes_function_call_with_stringified_arguments() {
        let result = convert(
            json!({
                "id": "msg_03",
                "model": "claude-x",
                "content": [
                    {"type": "text", "text": "查天气"},
                    {"type": "tool_use", "id": "toolu_01", "name": "get_weather", "input": {"city": "BJ"}}
                ],
                "stop_reason": "tool_use"
            }),
            &no_echo(),
        )
        .expect("可转");
        let value = response_value(&result);
        assert_eq!(value["status"], json!("completed"));
        let call = &value["output"][1];
        assert_eq!(call["type"], json!("function_call"));
        assert_eq!(call["id"], json!("toolu_01"));
        assert_eq!(call["call_id"], json!("toolu_01"));
        assert_eq!(call["status"], json!("completed"));
        assert_eq!(call["name"], json!("get_weather"));
        assert!(call["arguments"].is_string(), "arguments 必须是字符串");
        assert_eq!(call["arguments"], json!("{\"city\":\"BJ\"}"));
    }

    /// thinking → reasoning item（summary 一段）；id 可回溯。
    #[test]
    fn thinking_becomes_reasoning_item() {
        let result = convert(
            json!({
                "id": "msg_04",
                "model": "claude-x",
                "content": [
                    {"type": "thinking", "thinking": "先想一下", "signature": "sig"},
                    {"type": "text", "text": "答案"}
                ],
                "stop_reason": "end_turn"
            }),
            &no_echo(),
        )
        .expect("可转");
        let value = response_value(&result);
        let reasoning = &value["output"][0];
        assert_eq!(reasoning["type"], json!("reasoning"));
        assert_eq!(reasoning["id"], json!("rs_msg_04_0"));
        assert_eq!(reasoning["summary"][0]["type"], json!("summary_text"));
        assert_eq!(reasoning["summary"][0]["text"], json!("先想一下"));
        // 思维链不混进文本 item
        assert_eq!(value["output"][1]["type"], json!("message"));
        assert_eq!(value["output"][1]["content"][0]["text"], json!("答案"));
    }

    /// redacted_thinking 没有明文：丢弃 + 诊断，不许伪装成思考文本。
    #[test]
    fn redacted_thinking_is_dropped_with_diagnostic() {
        let result = convert(
            json!({
                "id": "msg_05",
                "model": "claude-x",
                "content": [
                    {"type": "redacted_thinking", "data": "encrypted"},
                    {"type": "text", "text": "答案"}
                ],
                "stop_reason": "end_turn"
            }),
            &no_echo(),
        )
        .expect("可转");
        let value = response_value(&result);
        assert_eq!(value["output"].as_array().unwrap().len(), 1);
        assert_eq!(value["output"][0]["type"], json!("message"));
        assert!(codes(&result.diagnostics).contains(&DIAG_REDACTED_THINKING_DROPPED));
    }

    /// 不认识的内容块：忽略但留痕。
    #[test]
    fn unknown_content_block_is_ignored_with_diagnostic() {
        let result = convert(
            json!({
                "id": "msg_06",
                "model": "claude-x",
                "content": [
                    {"type": "image", "source": {"data": "..."}},
                    {"type": "text", "text": "答案"}
                ],
                "stop_reason": "end_turn"
            }),
            &no_echo(),
        )
        .expect("可转");
        let value = response_value(&result);
        assert_eq!(value["output"].as_array().unwrap().len(), 1);
        assert!(codes(&result.diagnostics).contains(&DIAG_UNKNOWN_CONTENT_BLOCK));
    }

    /// 文本块缺 `text` / thinking 块缺 `thinking`：整块丢弃 + 诊断（不编造空 item）。
    #[test]
    fn blocks_without_text_are_dropped_with_diagnostics() {
        let result = convert(
            json!({
                "id": "msg_07",
                "model": "claude-x",
                "content": [
                    {"type": "text"},
                    {"type": "thinking", "signature": "sig"},
                    {"type": "text", "text": "答案"}
                ],
                "stop_reason": "end_turn"
            }),
            &no_echo(),
        )
        .expect("可转");
        let value = response_value(&result);
        assert_eq!(value["output"].as_array().unwrap().len(), 1);
        let list = codes(&result.diagnostics);
        assert!(list.contains(&DIAG_TEXT_BLOCK_WITHOUT_TEXT), "{list:?}");
        assert!(list.contains(&DIAG_THINKING_WITHOUT_TEXT), "{list:?}");
    }

    /// 工具入参缺失：按 `{}` 序列化（与请求侧同一套往返纪律）。
    #[test]
    fn missing_tool_input_becomes_empty_object() {
        let result = convert(
            json!({
                "id": "msg_08",
                "model": "claude-x",
                "content": [{"type": "tool_use", "id": "toolu_x", "name": "f"}],
                "stop_reason": "tool_use"
            }),
            &no_echo(),
        )
        .expect("可转");
        let value = response_value(&result);
        assert_eq!(value["output"][0]["arguments"], json!("{}"));
        assert!(codes(&result.diagnostics).contains(&DIAG_TOOL_INPUT_MISSING));
    }

    // ─── usage ───────────────────────────────────────────────────────────────

    /// usage 按 OpenAI 语义：input_tokens 含缓存（读 + 写）。
    #[test]
    fn usage_counts_cache_tokens_into_input_tokens() {
        let result = convert(
            json!({
                "id": "msg_09",
                "model": "claude-x",
                "content": [{"type": "text", "text": "hi"}],
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "cache_read_input_tokens": 3,
                    "cache_creation_input_tokens": 2
                }
            }),
            &no_echo(),
        )
        .expect("可转");
        let value = response_value(&result);
        assert_eq!(value["usage"]["input_tokens"], json!(15));
        assert_eq!(
            value["usage"]["input_tokens_details"]["cached_tokens"],
            json!(3)
        );
        assert_eq!(value["usage"]["output_tokens"], json!(5));
        assert_eq!(value["usage"]["total_tokens"], json!(20));
        // Anthropic 不报推理 token → 整个字段不出现
        assert!(value["usage"].get("output_tokens_details").is_none());
    }

    /// 缺失的用量字段是 null，不是 0；真实 0 值保留。
    #[test]
    fn missing_usage_fields_stay_null_not_zero() {
        let result = convert(
            json!({
                "id": "msg_10",
                "model": "claude-x",
                "content": [{"type": "text", "text": "hi"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 0}
            }),
            &no_echo(),
        )
        .expect("可转");
        let value = response_value(&result);
        assert_eq!(value["usage"]["input_tokens"], json!(0));
        assert_eq!(value["usage"]["output_tokens"], json!(null));
        assert_eq!(value["usage"]["total_tokens"], json!(null));
    }

    /// 上游完全没有用量：usage 是 null，不是 0。
    #[test]
    fn absent_usage_becomes_null() {
        let result = convert(
            json!({
                "id": "msg_11",
                "model": "claude-x",
                "content": [{"type": "text", "text": "hi"}],
                "stop_reason": "end_turn"
            }),
            &no_echo(),
        )
        .expect("可转");
        assert!(response_value(&result)["usage"].is_null());
    }

    // ─── status ──────────────────────────────────────────────────────────────

    /// stop_reason 全映射；撞到 max_tokens 落 incomplete + incomplete_details。
    #[test]
    fn stop_reason_maps_every_branch() {
        for stop_reason in ["end_turn", "stop_sequence", "tool_use"] {
            let result = convert(
                json!({
                    "id": "msg_12",
                    "model": "claude-x",
                    "content": [{"type": "text", "text": "hi"}],
                    "stop_reason": stop_reason
                }),
                &no_echo(),
            )
            .expect("可转");
            let value = response_value(&result);
            assert_eq!(value["status"], json!("completed"), "{stop_reason}");
            assert!(value["incomplete_details"].is_null(), "{stop_reason}");
            assert!(result.diagnostics.is_empty(), "{stop_reason}");
        }

        let max = convert(
            json!({
                "id": "msg_12",
                "model": "claude-x",
                "content": [{"type": "text", "text": "hi"}],
                "stop_reason": "max_tokens"
            }),
            &no_echo(),
        )
        .expect("可转");
        let value = response_value(&max);
        assert_eq!(value["status"], json!("incomplete"));
        assert_eq!(
            value["incomplete_details"]["reason"],
            json!("max_output_tokens")
        );
    }

    /// 未映射 / 缺失的 stop_reason：回退 completed + 诊断。
    #[test]
    fn unmapped_and_missing_stop_reason_fall_back_with_diagnostics() {
        let unknown = convert(
            json!({
                "id": "msg_13",
                "model": "claude-x",
                "content": [{"type": "text", "text": "hi"}],
                "stop_reason": "brand_new_reason"
            }),
            &no_echo(),
        )
        .expect("可转");
        assert_eq!(response_value(&unknown)["status"], json!("completed"));
        assert!(codes(&unknown.diagnostics).contains(&DIAG_UNMAPPED_STOP_REASON));

        let missing = convert(
            json!({
                "id": "msg_13",
                "model": "claude-x",
                "content": [{"type": "text", "text": "hi"}]
            }),
            &no_echo(),
        )
        .expect("可转");
        assert_eq!(response_value(&missing)["status"], json!("completed"));
        assert!(codes(&missing.diagnostics).contains(&DIAG_MISSING_STOP_REASON));
    }

    /// 缺 content / 有 stop_sequence：能转则转（回退 + 诊断）。
    #[test]
    fn missing_content_and_stop_sequence_are_diagnosed() {
        let result =
            convert(json!({"id": "msg_14", "model": "claude-x"}), &no_echo()).expect("能转则转");
        let value = response_value(&result);
        assert_eq!(value["output"], json!([]));
        assert_eq!(value["status"], json!("completed"));
        let list = codes(&result.diagnostics);
        assert!(list.contains(&DIAG_MISSING_CONTENT), "{list:?}");
        assert!(list.contains(&DIAG_MISSING_STOP_REASON), "{list:?}");

        let stopped = convert(
            json!({
                "id": "msg_14",
                "model": "claude-x",
                "content": [{"type": "text", "text": "hi"}],
                "stop_reason": "stop_sequence",
                "stop_sequence": "END"
            }),
            &no_echo(),
        )
        .expect("可转");
        assert!(codes(&stopped.diagnostics).contains(&DIAG_STOP_SEQUENCE_DROPPED));
    }

    // ─── 502：不编造 ─────────────────────────────────────────────────────────

    /// 上游没给 id / model（且请求模型也拿不到）：502，不编造。
    #[test]
    fn missing_id_or_model_is_502_not_invented() {
        let no_id = convert(
            json!({
                "model": "claude-x",
                "content": [{"type": "text", "text": "hi"}],
                "stop_reason": "end_turn"
            }),
            &no_echo(),
        )
        .expect_err("缺 id 不编造");
        assert_eq!(no_id.error.status(), 502);
        assert!(codes(&no_id.diagnostics).contains(&DIAG_UPSTREAM_INCOMPLETE));

        let no_model = convert(
            json!({
                "id": "msg_15",
                "content": [{"type": "text", "text": "hi"}],
                "stop_reason": "end_turn"
            }),
            &no_echo(),
        )
        .expect_err("缺 model 不编造");
        assert_eq!(no_model.error.status(), 502);
        assert!(codes(&no_model.diagnostics).contains(&DIAG_UPSTREAM_INCOMPLETE));
    }

    /// 工具调用缺 id / 缺名字：502，不编造。
    #[test]
    fn incomplete_tool_use_is_502() {
        for content in [
            json!([{"type": "tool_use", "name": "f", "input": {}}]),
            json!([{"type": "tool_use", "id": "toolu_x", "input": {}}]),
        ] {
            let error = convert(
                json!({
                    "id": "msg_16",
                    "model": "claude-x",
                    "content": content,
                    "stop_reason": "tool_use"
                }),
                &no_echo(),
            )
            .expect_err("缺必填字段不编造");
            assert_eq!(error.error.status(), 502);
            assert!(codes(&error.diagnostics).contains(&DIAG_UPSTREAM_INCOMPLETE));
        }
    }

    // ─── 回显 ────────────────────────────────────────────────────────────────

    /// 上游没给 model：回退请求模型。
    #[test]
    fn upstream_model_falls_back_to_request_model() {
        let echo = RequestEcho {
            model: Some("gpt-5".to_string()),
            ..RequestEcho::default()
        };
        let result = convert(
            json!({
                "id": "msg_17",
                "content": [{"type": "text", "text": "hi"}],
                "stop_reason": "end_turn"
            }),
            &echo,
        )
        .expect("可转");
        assert_eq!(response_value(&result)["model"], json!("gpt-5"));
    }

    /// 回显请求字段：能回显就回显；托管状态字段恒为 null / false。
    #[test]
    fn request_fields_are_echoed() {
        let request: ResponsesRequest = serde_json::from_value(json!({
            "model": "gpt-5",
            "input": "hi",
            "instructions": "be brief",
            "tools": [{"type": "function", "name": "f", "parameters": {"type": "object"}}],
            "tool_choice": "auto",
            "temperature": 0.3,
            "top_p": 0.9,
            "parallel_tool_calls": true,
            "metadata": {"k": "v"},
            "truncation": "auto",
            "user": "u-1"
        }))
        .expect("合法的 ResponsesRequest");
        let echo = RequestEcho::from_request(&request);
        let result = convert(
            json!({
                "id": "msg_18",
                "model": "claude-x",
                "content": [{"type": "text", "text": "hi"}],
                "stop_reason": "end_turn"
            }),
            &echo,
        )
        .expect("可转");
        let value = response_value(&result);
        assert_eq!(value["instructions"], json!("be brief"));
        assert_eq!(value["tools"][0]["name"], json!("f"));
        assert_eq!(value["tool_choice"], json!("auto"));
        assert_eq!(value["temperature"], json!(0.3));
        assert_eq!(value["top_p"], json!(0.9));
        assert_eq!(value["parallel_tool_calls"], json!(true));
        assert_eq!(value["metadata"], json!({"k": "v"}));
        assert_eq!(value["truncation"], json!("auto"));
        assert_eq!(value["user"], json!("u-1"));
        // 不做托管状态
        assert!(value["previous_response_id"].is_null());
        assert_eq!(value["store"], json!(false));
        assert!(value["error"].is_null());
    }

    /// 没有回显内容时：回显字段写 null，不省略。
    #[test]
    fn absent_echo_fields_are_null_not_omitted() {
        let result = convert(
            json!({
                "id": "msg_19",
                "model": "claude-x",
                "content": [{"type": "text", "text": "hi"}],
                "stop_reason": "end_turn"
            }),
            &no_echo(),
        )
        .expect("可转");
        let value = response_value(&result);
        for key in [
            "instructions",
            "tools",
            "tool_choice",
            "temperature",
            "top_p",
            "parallel_tool_calls",
            "metadata",
            "previous_response_id",
            "truncation",
            "user",
            "error",
            "incomplete_details",
        ] {
            assert!(value.get(key).is_some(), "缺字段：{key}");
            assert!(value[key].is_null(), "应为 null：{key}");
        }
        assert_eq!(value["store"], json!(false));
    }

    // ─── 字节入口 ────────────────────────────────────────────────────────────

    /// 字节入口：合法上游响应转成 response 对象。
    #[test]
    fn convert_non_stream_returns_response_for_valid_upstream() {
        let body = br#"{"id":"msg_20","model":"claude-x","content":[{"type":"text","text":"hi"}],"stop_reason":"end_turn","usage":{"input_tokens":1,"output_tokens":2}}"#;
        let echo = RequestEcho {
            model: Some("gpt-5".to_string()),
            ..RequestEcho::default()
        };
        let ConvertedResponse::Response(result) = convert_non_stream(200, body, &echo) else {
            panic!("合法上游响应应转成 response 对象");
        };
        let value = response_value(&result);
        assert_eq!(value["object"], json!("response"));
        assert_eq!(value["output"][0]["content"][0]["text"], json!("hi"));
        assert_eq!(value["usage"]["total_tokens"], json!(3));
    }

    /// 上游 200 但响应体不是合法 Anthropic JSON：502，不编造 response 对象。
    #[test]
    fn invalid_upstream_json_is_502_and_never_a_fake_response() {
        let converted = convert_non_stream(200, b"not json at all", &no_echo());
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
        assert!(codes(&diagnostics).contains(&DIAG_UPSTREAM_NOT_ANTHROPIC));
    }

    /// 上游 3xx 不再由纯转换函数改写成 502；转换入口在进入转换前按直通规则透传。
    #[test]
    fn redirect_is_not_converted_to_502() {
        let converted = convert_non_stream(302, b"", &no_echo());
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

    /// 上游错误：状态码、message 原文、code 都保留，只换 type 与信封形状。
    #[test]
    fn upstream_error_keeps_status_message_and_code() {
        let body =
            br#"{"type":"error","error":{"type":"rate_limit_error","message":"slow down","code":"429"}}"#;
        let converted = convert_non_stream(429, body, &no_echo());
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
        let converted = convert_non_stream(500, body, &no_echo());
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
        assert!(envelope.error.message.contains("[redacted-url]"));
        assert!(envelope.error.message.contains("failed to reach"));
        assert!(codes(&diagnostics).contains(&DIAG_UPSTREAM_ERROR_URL_MASKED));
    }

    /// 上游错误体不是合法 Anthropic 错误信封：保留状态码，消息用固定文案。
    #[test]
    fn unparsable_upstream_error_keeps_status() {
        let converted = convert_non_stream(503, b"<html>bad gateway</html>", &no_echo());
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

    /// 上游错误类型不在映射表内：回退 api_error + 诊断，message 原文保留。
    #[test]
    fn unmapped_upstream_error_type_falls_back_with_diagnostic() {
        let body = r#"{"type":"error","error":{"type":"brand_new_error","message":"原文保留"}}"#
            .as_bytes();
        let converted = convert_non_stream(500, body, &no_echo());
        let ConvertedResponse::Error {
            envelope,
            diagnostics,
            ..
        } = converted
        else {
            panic!("上游错误应走 Error 分支");
        };
        assert_eq!(envelope.error.error_type, "api_error");
        assert_eq!(envelope.error.message, "原文保留");
        assert!(!diagnostics.is_empty());
    }
}
