//! ChatRequest → Anthropic Messages 请求体 + 出站最小头集合。
//!
//! 纯函数：不发请求、不读全局状态。上游凭证由调用方以 `&SecretString` 传入。
//!
//! 转换口径（每条都有用例）：
//! - 模型名**原样转发**（不做别名、不做白名单，spec C-005）；
//! - `system` / `developer` 消息合并进顶层 `system`（**无论出现在对话的哪个位置**）；
//! - 连续同角色消息合并成一条消息的多个内容块（assistant 的所有 `tool_calls` 拼进同一条）；
//! - `role: "tool"` → `tool_result` 内容块，连续多条合并进同一条 user 消息，
//!   且 `tool_result` 块排在 user 消息内容块的**最前**；
//! - assistant 的 `tool_calls` → `tool_use` 内容块（`arguments` 必须是 JSON 对象；
//!   空串按「无参数」处理成 `{}`）；
//! - `tools[].function.parameters` → `input_schema`；
//! - `tool_choice`：auto / required / 指定函数 / none（none 分两种情况，见 `plan_tools`）；
//!   没有可用工具时 `auto` 不发（丢掉不损失语义），`required` / 指定函数 → 400；
//!   不认识的取值（字符串或对象形态）→ 400；
//! - 空串 / 纯空白的文本块丢弃并记诊断（上游不接受空文本块）；一条消息因此没有内容块就整条丢弃；
//! - `stop` → `stop_sequences`（纯空白项丢弃并记诊断）；
//! - `temperature` / `top_p` 原样转发（越界只记诊断，不拒绝、不裁剪）；
//! - `max_tokens` 缺省填配置默认值，`max_completion_tokens` 是别名。
//!
//! 出站头**只有四个**：`content-type` / `accept-encoding: identity` / `x-api-key` /
//! `anthropic-version`。**不复制任何客户端请求头**（FR-005）。
//!
//! **共用**：Anthropic 侧的小工具（消息合并、块排序、文本块、schema 补齐、采样诊断）在
//! `crate::convert_common`，与 Responses 入口同一份；入口语义映射只在本模块。

use serde_json::{json, Map, Value};

use super::types::{ChatContent, ChatMessage, ChatRequest, StopSequences, ToolChoice};
use crate::convert_common::{
    check_sampling_ranges, complete_input_schema, content_block, normalize_reasoning_effort,
    parse_tool_input, push_message, push_text_block, reasoning_controls, text_blocks_from_parts,
};
use crate::wire::diagnostics::{
    Diagnostic, DiagnosticLevel, DIAG_BLANK_STOP_DROPPED, DIAG_MAX_TOKENS_ALIAS,
    DIAG_MESSAGE_NAME_DROPPED, DIAG_MESSAGE_TOOL_CALL_ID_DROPPED, DIAG_MODEL_SUFFIX_STRIPPED,
    DIAG_NO_CONVERSATION, DIAG_REASONING_CONFIG_IGNORED, DIAG_ROLE_UNSUPPORTED,
    DIAG_STREAM_OPTIONS_NOT_FORWARDED, DIAG_SYSTEM_MERGED, DIAG_TOOL_ARGUMENTS_INVALID,
    DIAG_TOOL_CALL_ID_MISSING, DIAG_TOOL_CHOICE_NONE_KEPT, DIAG_TOOL_CHOICE_NONE_SUPPRESSED,
    DIAG_TOOL_CHOICE_REQUIRES_TOOLS, DIAG_TOOL_CHOICE_UNSUPPORTED, DIAG_TOOL_CHOICE_WITHOUT_TOOLS,
    DIAG_TOOL_STRICT_DROPPED, DIAG_USER_DROPPED,
};
use crate::wire::error::GatewayError;

use crate::wire::anthropic::{
    ContentBlock, MessagesMessage, MessagesRequest, MessagesTool, MessagesToolChoice,
};

/// 转换结果：上游请求体 + 转换期诊断。
#[derive(Debug, Clone, PartialEq)]
pub struct UpstreamRequest {
    /// 上游请求体（Anthropic Messages 的 JSON）。
    ///
    /// 用 `Value` 而不是 `MessagesRequest`：`tool_choice: "none"` 这一种取值
    /// `types.rs` 的枚举表达不了（只有 auto / any / tool），需要原样写进请求体。
    pub body: Value,
    /// 转换期诊断。
    pub diagnostics: Vec<Diagnostic>,
}

/// 转换失败：给客户端的 400 + 伴随诊断。
///
/// 拒绝也要留诊断：客户端拿到 400 的同时，运维能看到一条稳定代码（FR-015）。
#[derive(Debug, Clone, PartialEq)]
pub struct ConversionError {
    /// 给客户端的错误（400）。
    pub error: GatewayError,
    /// 伴随诊断。
    pub diagnostics: Vec<Diagnostic>,
}

impl ConversionError {
    /// 只有错误、没有伴随诊断。
    fn invalid(message: impl Into<String>) -> Self {
        Self {
            error: GatewayError::InvalidRequest(message.into()),
            diagnostics: Vec::new(),
        }
    }
}

/// ChatRequest → Anthropic Messages 请求体。
///
/// `default_max_tokens`：客户端没给 `max_tokens` / `max_completion_tokens` 时填的
/// 值（来自 `ChatEntryConfig.default_max_tokens`）。
pub fn to_upstream_request(
    request: &ChatRequest,
    default_max_tokens: u32,
) -> Result<UpstreamRequest, ConversionError> {
    let mut diagnostics = Vec::new();

    let Some(model) = request.model.clone() else {
        return Err(ConversionError::invalid("model is required"));
    };
    // 客户端本地能力标记（`[1m]`）上游不认，转发前剥掉；剥了才留诊断。
    let model = match crate::model_name::strip_one_m_suffix(&model) {
        Some(stripped) => {
            diagnostics.push(Diagnostic::new(
                DIAG_MODEL_SUFFIX_STRIPPED,
                "model",
                DiagnosticLevel::Info,
            ));
            stripped.to_string()
        }
        None => model,
    };
    let max_tokens = resolve_max_tokens(request, default_max_tokens, &mut diagnostics);
    let converted = convert_messages(request, &mut diagnostics)?;
    let plan = plan_tools(request, converted.has_tool_use, &mut diagnostics)?;
    let (tools, tool_choice, tool_choice_is_none) = match plan {
        ToolPlan::Normal { tools, tool_choice } => (tools, tool_choice, false),
        ToolPlan::NoneWithTools { tools } => (Some(tools), None, true),
        ToolPlan::Suppress => (None, None, false),
    };
    let stop_sequences = convert_stop(request, &mut diagnostics);
    check_sampling_ranges(request.temperature, request.top_p, &mut diagnostics);
    let (thinking, output_config) = convert_reasoning(request, &mut diagnostics);

    // user 只做归属，不进上游；stream_options 由响应侧消费，也不进上游请求体。
    if request.user.is_some() {
        diagnostics.push(Diagnostic::new(
            DIAG_USER_DROPPED,
            "user",
            DiagnosticLevel::Warn,
        ));
    }
    if request.stream_options.is_some() {
        diagnostics.push(Diagnostic::new(
            DIAG_STREAM_OPTIONS_NOT_FORWARDED,
            "stream_options",
            DiagnosticLevel::Info,
        ));
    }

    let upstream = MessagesRequest {
        model,
        messages: converted.messages,
        max_tokens,
        system: converted.system,
        temperature: request.temperature,
        top_p: request.top_p,
        stop_sequences,
        stream: request.stream,
        tools,
        tool_choice,
        thinking,
        output_config,
        unknown: Map::new(),
    };
    let mut body = serde_json::to_value(upstream).expect("MessagesRequest 一定序列化成 JSON");
    if tool_choice_is_none {
        // types.rs 的 MessagesToolChoice 没有 none 变体，这里补。
        body["tool_choice"] = json!({"type": "none"});
    }
    Ok(UpstreamRequest { body, diagnostics })
}

// ─── 思考控制 ────────────────────────────────────────────────────────────────

/// OpenAI Chat 形态的思考开关与强度 → Anthropic 兼容的 `thinking` + `output_config`。
///
/// 认不出的开关/强度记 `reasoning_config_ignored` 诊断（不回显原值）。
fn convert_reasoning(
    request: &ChatRequest,
    diagnostics: &mut Vec<Diagnostic>,
) -> (
    Option<crate::wire::anthropic::ThinkingSetting>,
    Option<crate::wire::anthropic::OutputConfig>,
) {
    let mut enabled = None;
    if let Some(thinking) = &request.thinking {
        match thinking
            .as_object()
            .and_then(|object| object.get("type"))
            .and_then(Value::as_str)
        {
            Some("enabled") => enabled = Some(true),
            Some("disabled") => enabled = Some(false),
            _ => diagnostics.push(Diagnostic::new(
                DIAG_REASONING_CONFIG_IGNORED,
                "thinking",
                DiagnosticLevel::Warn,
            )),
        }
    }
    let mut effort = None;
    if let Some(value) = &request.reasoning_effort {
        match value.as_str() {
            Some(raw) if raw.eq_ignore_ascii_case("none") => {
                enabled = Some(false);
            }
            Some(raw) => match normalize_reasoning_effort(raw) {
                Some(level) => effort = Some(level),
                None => diagnostics.push(Diagnostic::new(
                    DIAG_REASONING_CONFIG_IGNORED,
                    "reasoning_effort",
                    DiagnosticLevel::Warn,
                )),
            },
            None => diagnostics.push(Diagnostic::new(
                DIAG_REASONING_CONFIG_IGNORED,
                "reasoning_effort",
                DiagnosticLevel::Warn,
            )),
        }
    }
    reasoning_controls(enabled, effort)
}

// ─── max_tokens ──────────────────────────────────────────────────────────────

/// `max_completion_tokens` 是 `max_tokens` 的别名；两者同时出现以别名为准并记诊断。
fn resolve_max_tokens(
    request: &ChatRequest,
    default_max_tokens: u32,
    diagnostics: &mut Vec<Diagnostic>,
) -> u32 {
    match (request.max_tokens, request.max_completion_tokens) {
        (Some(_), Some(alias)) => {
            diagnostics.push(Diagnostic::new(
                DIAG_MAX_TOKENS_ALIAS,
                "max_tokens",
                DiagnosticLevel::Info,
            ));
            alias
        }
        (None, Some(alias)) => alias,
        (Some(value), None) => value,
        (None, None) => default_max_tokens,
    }
}

// ─── 消息 ────────────────────────────────────────────────────────────────────

/// 消息转换的结果。
struct ConvertedMessages {
    /// 顶层 system 提示（由 system / developer 消息合并而来）。
    system: Option<String>,
    /// 上游消息列表。
    messages: Vec<MessagesMessage>,
    /// 是否出现过 `tool_use`（assistant 的 `tool_calls`）。
    has_tool_use: bool,
}

/// OpenAI 消息 → Anthropic 消息。
fn convert_messages(
    request: &ChatRequest,
    diagnostics: &mut Vec<Diagnostic>,
) -> Result<ConvertedMessages, ConversionError> {
    let mut system_parts: Vec<String> = Vec::new();
    let mut messages: Vec<MessagesMessage> = Vec::new();
    let mut has_tool_use = false;

    for (index, message) in request.messages.iter().enumerate() {
        let path = format!("messages[{index}]");
        if message.name.is_some() {
            diagnostics.push(Diagnostic::new(
                DIAG_MESSAGE_NAME_DROPPED,
                format!("{path}.name"),
                DiagnosticLevel::Warn,
            ));
        }
        // tool_call_id 只有 role: "tool" 的消息才有上游对应（tool_result.tool_use_id）。
        if message.role != "tool" && message.tool_call_id.is_some() {
            diagnostics.push(Diagnostic::new(
                DIAG_MESSAGE_TOOL_CALL_ID_DROPPED,
                format!("{path}.tool_call_id"),
                DiagnosticLevel::Warn,
            ));
        }
        match message.role.as_str() {
            // Anthropic 不允许对话中间出现 system：一律合并到顶层。
            "system" | "developer" => {
                diagnostics.push(Diagnostic::new(
                    DIAG_SYSTEM_MERGED,
                    format!("{path}.role"),
                    DiagnosticLevel::Info,
                ));
                if let Some(text) = message_text(message) {
                    system_parts.push(text);
                }
            }
            "user" => {
                let blocks = text_blocks(message, &path, diagnostics);
                push_message(&mut messages, "user", blocks, &path, diagnostics);
            }
            "assistant" => {
                let mut blocks = text_blocks(message, &path, diagnostics);
                let tool_use = tool_use_blocks(message, &path)?;
                has_tool_use = has_tool_use || !tool_use.is_empty();
                blocks.extend(tool_use);
                push_message(&mut messages, "assistant", blocks, &path, diagnostics);
            }
            "tool" => {
                let block = tool_result_block(message, &path)?;
                push_message(&mut messages, "user", vec![block], &path, diagnostics);
            }
            _ => {
                // 解析层已挡住未知 role；这里是兜底，不 panic。
                return Err(ConversionError {
                    error: GatewayError::InvalidRequest("unsupported message role".to_string()),
                    diagnostics: vec![Diagnostic::new(
                        DIAG_ROLE_UNSUPPORTED,
                        format!("{path}.role"),
                        DiagnosticLevel::Warn,
                    )],
                });
            }
        }
    }

    let system = if system_parts.is_empty() {
        None
    } else {
        Some(system_parts.join("\n\n"))
    };
    if messages.is_empty() {
        return Err(ConversionError {
            error: GatewayError::InvalidRequest(
                "messages must contain at least one user or assistant message".to_string(),
            ),
            diagnostics: vec![Diagnostic::new(
                DIAG_NO_CONVERSATION,
                "messages",
                DiagnosticLevel::Warn,
            )],
        });
    }
    Ok(ConvertedMessages {
        system,
        messages,
        has_tool_use,
    })
}

/// 一条消息的文本（system 合并用）。没有内容、或文本全是空白 → `None`
///（上游不接受空文本；空串拼进 `system` 只会产出 `""` 或孤立的分隔符）。
fn message_text(message: &ChatMessage) -> Option<String> {
    let texts: Vec<&str> = match &message.content {
        None => Vec::new(),
        Some(ChatContent::Text(text)) => vec![text.as_str()],
        Some(ChatContent::Parts(parts)) => parts
            .iter()
            .filter_map(|part| part.text.as_deref())
            .collect(),
    };
    let kept: Vec<&str> = texts
        .into_iter()
        .filter(|text| !text.trim().is_empty())
        .collect();
    if kept.is_empty() {
        None
    } else {
        Some(kept.join("\n\n"))
    }
}

/// 一条消息的文本内容块。
///
/// 空串 / 纯空白的文本块**丢弃并记诊断**：上游不接受空文本块，发过去只会被 400。
/// 分片循环与诊断复用 `convert_common::text_blocks_from_parts`；只保留 Chat 内容形状的适配。
fn text_blocks(
    message: &ChatMessage,
    path: &str,
    diagnostics: &mut Vec<Diagnostic>,
) -> Vec<ContentBlock> {
    match &message.content {
        None => Vec::new(),
        Some(ChatContent::Text(text)) => {
            let mut out = Vec::new();
            push_text_block(&mut out, text, path, diagnostics);
            out
        }
        Some(ChatContent::Parts(parts)) => text_blocks_from_parts(
            parts.iter().map(|part| part.text.as_deref()),
            path,
            diagnostics,
        ),
    }
}

/// assistant 的 `tool_calls` → `tool_use` 内容块。
fn tool_use_blocks(
    message: &ChatMessage,
    path: &str,
) -> Result<Vec<ContentBlock>, ConversionError> {
    let Some(calls) = &message.tool_calls else {
        return Ok(Vec::new());
    };
    let mut out = Vec::new();
    for (index, call) in calls.iter().enumerate() {
        let call_path = format!("{path}.tool_calls[{index}]");
        let Some(input) = parse_tool_input(&call.function.arguments) else {
            return Err(ConversionError {
                error: GatewayError::InvalidRequest(
                    "tool call arguments must be a JSON object".to_string(),
                ),
                diagnostics: vec![Diagnostic::new(
                    DIAG_TOOL_ARGUMENTS_INVALID,
                    format!("{call_path}.function.arguments"),
                    DiagnosticLevel::Warn,
                )],
            });
        };
        let mut block = content_block("tool_use");
        block.id = Some(call.id.clone());
        block.name = Some(call.function.name.clone());
        block.input = Some(input);
        out.push(block);
    }
    Ok(out)
}

/// `role: "tool"` 的消息 → `tool_result` 内容块。
fn tool_result_block(message: &ChatMessage, path: &str) -> Result<ContentBlock, ConversionError> {
    let Some(tool_use_id) = message.tool_call_id.clone() else {
        return Err(ConversionError {
            error: GatewayError::InvalidRequest(
                "tool_call_id is required for tool messages".to_string(),
            ),
            diagnostics: vec![Diagnostic::new(
                DIAG_TOOL_CALL_ID_MISSING,
                format!("{path}.tool_call_id"),
                DiagnosticLevel::Warn,
            )],
        });
    };
    let mut block = content_block("tool_result");
    block.tool_use_id = Some(tool_use_id);
    block.content = Some(tool_result_content(message));
    Ok(block)
}

/// 工具结果内容：文本 → 字符串；内容块数组 → 文本块数组。
fn tool_result_content(message: &ChatMessage) -> Value {
    match &message.content {
        None => Value::String(String::new()),
        Some(ChatContent::Text(text)) => Value::String(text.clone()),
        Some(ChatContent::Parts(parts)) => Value::Array(
            parts
                .iter()
                .map(|part| {
                    json!({
                        "type": "text",
                        "text": part.text.clone().unwrap_or_default(),
                    })
                })
                .collect(),
        ),
    }
}

// ─── tools / tool_choice ─────────────────────────────────────────────────────

/// 工具与 tool_choice 的处置方案。
enum ToolPlan {
    /// 照发：tools（若客户端给了）+ tool_choice（若客户端给了）。
    Normal {
        /// 上游工具定义。
        tools: Option<Vec<MessagesTool>>,
        /// 上游 tool_choice。
        tool_choice: Option<MessagesToolChoice>,
    },
    /// `tool_choice: "none"` 但请求里有工具调用：仍发 tools，tool_choice 发成
    /// `{"type":"none"}`。
    ///
    /// 历史里的 `tool_use` 必须能找到对应的工具定义，否则上游 400。
    NoneWithTools {
        /// 上游工具定义。
        tools: Vec<MessagesTool>,
    },
    /// `tool_choice: "none"` 且请求里没有工具调用：不发 tools、不发 tool_choice。
    Suppress,
}

/// 规划 tools 与 tool_choice。
fn plan_tools(
    request: &ChatRequest,
    has_tool_use: bool,
    diagnostics: &mut Vec<Diagnostic>,
) -> Result<ToolPlan, ConversionError> {
    let tools = convert_tools(request, diagnostics);
    let Some(choice) = request.tool_choice.as_ref() else {
        return Ok(ToolPlan::Normal {
            tools,
            tool_choice: None,
        });
    };
    let tool_choice = match choice {
        ToolChoice::Mode(mode) => match mode.as_str() {
            "auto" => Some(MessagesToolChoice::Auto {
                disable_parallel_tool_use: None,
            }),
            "required" => Some(MessagesToolChoice::Any {
                disable_parallel_tool_use: None,
            }),
            "none" => {
                return Ok(match (has_tool_use, tools) {
                    (true, Some(tools)) => {
                        diagnostics.push(Diagnostic::new(
                            DIAG_TOOL_CHOICE_NONE_KEPT,
                            "tool_choice",
                            DiagnosticLevel::Info,
                        ));
                        ToolPlan::NoneWithTools { tools }
                    }
                    _ => {
                        diagnostics.push(Diagnostic::new(
                            DIAG_TOOL_CHOICE_NONE_SUPPRESSED,
                            "tool_choice",
                            DiagnosticLevel::Info,
                        ));
                        ToolPlan::Suppress
                    }
                });
            }
            _ => {
                return Err(ConversionError {
                    error: GatewayError::InvalidRequest("unsupported tool_choice".to_string()),
                    diagnostics: vec![Diagnostic::new(
                        DIAG_TOOL_CHOICE_UNSUPPORTED,
                        "tool_choice",
                        DiagnosticLevel::Warn,
                    )],
                });
            }
        },
        ToolChoice::Function(function) => Some(MessagesToolChoice::Tool {
            name: function.function.name.clone(),
        }),
    };
    // 没有可用工具（缺失或空数组）时上游会回一个不可重试的 400
    //（"tool_choice may only be specified while providing tools"），所以这里必须处置：
    // - `auto` 丢掉不损失语义（上游默认就是 auto）→ 不发 + 诊断；
    // - `required` / 指定函数 没有工具可调，强制意图无法满足 → 400 + 诊断
    //   （OpenAI 自己也拒绝这个组合；悄悄返回纯文本会把客户端的意图改掉）。
    if tools.is_none() {
        if matches!(
            tool_choice,
            Some(MessagesToolChoice::Any { .. }) | Some(MessagesToolChoice::Tool { .. })
        ) {
            return Err(ConversionError {
                error: GatewayError::InvalidRequest("tool_choice requires tools".to_string()),
                diagnostics: vec![Diagnostic::new(
                    DIAG_TOOL_CHOICE_REQUIRES_TOOLS,
                    "tool_choice",
                    DiagnosticLevel::Warn,
                )],
            });
        }
        if tool_choice.is_some() {
            diagnostics.push(Diagnostic::new(
                DIAG_TOOL_CHOICE_WITHOUT_TOOLS,
                "tool_choice",
                DiagnosticLevel::Info,
            ));
        }
        return Ok(ToolPlan::Normal {
            tools,
            tool_choice: None,
        });
    }
    Ok(ToolPlan::Normal { tools, tool_choice })
}

/// `tools` → 上游工具定义（`parameters` → `input_schema`）。
///
/// 空数组按「没有工具」处理，返回 `None`（OpenAI 也把空数组当没有工具）：
/// 上游不接受「`tool_choice` + 空 `tools`」这种组合。
fn convert_tools(
    request: &ChatRequest,
    diagnostics: &mut Vec<Diagnostic>,
) -> Option<Vec<MessagesTool>> {
    let tools = request.tools.as_ref()?;
    if tools.is_empty() {
        return None;
    }
    let mut out = Vec::new();
    for (index, tool) in tools.iter().enumerate() {
        let path = format!("tools[{index}].function");
        if tool.function.strict.is_some() {
            diagnostics.push(Diagnostic::new(
                DIAG_TOOL_STRICT_DROPPED,
                format!("{path}.strict"),
                DiagnosticLevel::Warn,
            ));
        }
        out.push(MessagesTool {
            name: tool.function.name.clone(),
            description: tool.function.description.clone(),
            input_schema: complete_input_schema(
                tool.function.parameters.as_ref(),
                &path,
                diagnostics,
            ),
        });
    }
    Some(out)
}

// ─── stop / 采样参数 ─────────────────────────────────────────────────────────

/// `stop` → `stop_sequences`：字符串转单元素数组；纯空白项丢弃并记诊断。
fn convert_stop(request: &ChatRequest, diagnostics: &mut Vec<Diagnostic>) -> Option<Vec<String>> {
    let stop = request.stop.as_ref()?;
    let items: Vec<String> = match stop {
        StopSequences::One(text) => vec![text.clone()],
        StopSequences::Many(texts) => texts.clone(),
    };
    let mut out = Vec::new();
    for (index, item) in items.iter().enumerate() {
        if item.trim().is_empty() {
            diagnostics.push(Diagnostic::new(
                DIAG_BLANK_STOP_DROPPED,
                format!("stop[{index}]"),
                DiagnosticLevel::Warn,
            ));
            continue;
        }
        out.push(item.clone());
    }
    if out.is_empty() {
        None
    } else {
        Some(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::DEFAULT_CHAT_MAX_TOKENS;
    use crate::wire::diagnostics::{
        DIAG_EMPTY_TEXT_BLOCK_DROPPED, DIAG_MESSAGES_MERGED, DIAG_TEMPERATURE_OUT_OF_RANGE,
        DIAG_TOOL_SCHEMA_COMPLETED, DIAG_TOOL_SCHEMA_COMPOSITION, DIAG_TOP_P_OUT_OF_RANGE,
    };
    use serde_json::json;

    /// 直接从 JSON 造 `ChatRequest`（绕过解析层的校验，用来测转换层的拒绝规则）。
    fn chat_request(value: Value) -> ChatRequest {
        serde_json::from_value(value).expect("测试样例是合法的 ChatRequest")
    }

    fn convert(value: Value) -> Result<UpstreamRequest, ConversionError> {
        to_upstream_request(&chat_request(value), DEFAULT_CHAT_MAX_TOKENS)
    }

    fn codes(result: &UpstreamRequest) -> Vec<&str> {
        result.diagnostics.iter().map(|d| d.code).collect()
    }

    /// 末尾的 `[1m]`（客户端本地上下文标记）转发前剥掉，并留一条诊断。
    #[test]
    fn model_suffix_is_stripped_and_diagnosed() {
        let result = convert(json!({
            "model": "gpt-4o-mini[1m]",
            "messages": [{"role": "user", "content": "hi"}]
        }))
        .expect("可转换");
        assert_eq!(result.body["model"], "gpt-4o-mini", "后缀必须剥掉");
        assert!(codes(&result).contains(&DIAG_MODEL_SUFFIX_STRIPPED));

        // 没有后缀时不剥、也不产诊断。
        let plain = convert(json!({
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "hi"}]
        }))
        .expect("可转换");
        assert_eq!(plain.body["model"], "gpt-4o-mini");
        assert!(!codes(&plain).contains(&DIAG_MODEL_SUFFIX_STRIPPED));
    }

    /// 模型名原样转发（不做别名、不做白名单）。
    #[test]
    fn model_is_forwarded_verbatim() {
        let result = convert(json!({
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "hi"}]
        }))
        .unwrap();
        assert_eq!(result.body["model"], "gpt-4o-mini");
    }

    /// system 消息 → 顶层 system 字段，messages 里不再有 system 角色。
    #[test]
    fn system_message_becomes_top_level_system() {
        let result = convert(json!({
            "model": "m",
            "messages": [
                {"role": "system", "content": "be brief"},
                {"role": "user", "content": "hi"}
            ]
        }))
        .unwrap();
        assert_eq!(result.body["system"], "be brief");
        assert_eq!(result.body["messages"].as_array().unwrap().len(), 1);
        assert_eq!(result.body["messages"][0]["role"], "user");
        assert!(codes(&result).contains(&DIAG_SYSTEM_MERGED));
    }

    /// 对话中间的 system 也合并到顶层（Anthropic 不允许中间出现 system）。
    #[test]
    fn system_in_the_middle_is_still_merged_to_the_top() {
        let result = convert(json!({
            "model": "m",
            "messages": [
                {"role": "user", "content": "hi"},
                {"role": "system", "content": "be brief"},
                {"role": "assistant", "content": "hello"}
            ]
        }))
        .unwrap();
        assert_eq!(result.body["system"], "be brief");
        let roles: Vec<&str> = result.body["messages"]
            .as_array()
            .unwrap()
            .iter()
            .map(|m| m["role"].as_str().unwrap())
            .collect();
        assert_eq!(roles, vec!["user", "assistant"]);
    }

    /// 多条 system 用 `\n\n` 连接。
    #[test]
    fn multiple_system_messages_are_joined() {
        let result = convert(json!({
            "model": "m",
            "messages": [
                {"role": "system", "content": "一"},
                {"role": "developer", "content": "二"},
                {"role": "user", "content": "hi"}
            ]
        }))
        .unwrap();
        assert_eq!(result.body["system"], "一\n\n二");
    }

    /// 连续同角色消息合并成一条消息的多个内容块。
    #[test]
    fn consecutive_same_role_messages_are_merged() {
        let result = convert(json!({
            "model": "m",
            "messages": [
                {"role": "user", "content": "一"},
                {"role": "user", "content": "二"}
            ]
        }))
        .unwrap();
        let messages = result.body["messages"].as_array().unwrap();
        assert_eq!(messages.len(), 1);
        assert_eq!(messages[0]["content"].as_array().unwrap().len(), 2);
        assert!(codes(&result).contains(&DIAG_MESSAGES_MERGED));
    }

    /// 工具结果 → tool_result 块；连续多条合并进同一条 user 消息。
    #[test]
    fn tool_results_merge_into_one_user_message() {
        let result = convert(json!({
            "model": "m",
            "messages": [
                {"role": "user", "content": "天气"},
                {"role": "assistant", "content": null, "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "w", "arguments": "{\"city\":\"BJ\"}"}},
                    {"id": "call_2", "type": "function", "function": {"name": "w", "arguments": "{}"}}
                ]},
                {"role": "tool", "tool_call_id": "call_1", "content": "晴"},
                {"role": "tool", "tool_call_id": "call_2", "content": "26度"}
            ]
        }))
        .unwrap();
        let messages = result.body["messages"].as_array().unwrap();
        assert_eq!(messages.len(), 3);
        // assistant 的两个 tool_calls 拼进同一条 assistant 消息
        let assistant = &messages[1];
        assert_eq!(assistant["role"], "assistant");
        let blocks = assistant["content"].as_array().unwrap();
        assert_eq!(blocks.len(), 2);
        assert_eq!(blocks[0]["type"], "tool_use");
        assert_eq!(blocks[0]["id"], "call_1");
        assert_eq!(blocks[0]["name"], "w");
        assert_eq!(blocks[0]["input"], json!({"city": "BJ"}));
        assert_eq!(blocks[1]["id"], "call_2");
        // 两条工具结果合并进同一条 user 消息
        let user = &messages[2];
        assert_eq!(user["role"], "user");
        let blocks = user["content"].as_array().unwrap();
        assert_eq!(blocks.len(), 2);
        assert_eq!(blocks[0]["type"], "tool_result");
        assert_eq!(blocks[0]["tool_use_id"], "call_1");
        assert_eq!(blocks[1]["tool_use_id"], "call_2");
    }

    /// tool_result 块排在 user 消息内容块的最前（文本块之前）。
    #[test]
    fn tool_result_blocks_come_before_text_blocks() {
        let result = convert(json!({
            "model": "m",
            "messages": [
                {"role": "assistant", "content": null, "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "w", "arguments": "{}"}}
                ]},
                {"role": "tool", "tool_call_id": "call_1", "content": "晴"},
                {"role": "user", "content": "继续"}
            ]
        }))
        .unwrap();
        let messages = result.body["messages"].as_array().unwrap();
        // tool 结果与后面的 user 文本并成同一条 user 消息
        assert_eq!(messages.len(), 2);
        let blocks = messages[1]["content"].as_array().unwrap();
        assert_eq!(blocks[0]["type"], "tool_result");
        assert_eq!(blocks[1]["type"], "text");
    }

    /// 工具入参空串 → 空对象（不拒绝、不记诊断）。
    #[test]
    fn empty_tool_arguments_become_empty_object() {
        let result = convert(json!({
            "model": "m",
            "messages": [
                {"role": "assistant", "content": null, "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "w", "arguments": "  "}}
                ]},
                {"role": "user", "content": "hi"}
            ]
        }))
        .unwrap();
        assert_eq!(result.body["messages"][0]["content"][0]["input"], json!({}));
        assert!(!codes(&result).contains(&DIAG_TOOL_ARGUMENTS_INVALID));
    }

    /// 消息上没被用到的字段也要有诊断（`name` / 非 tool 消息的 `tool_call_id`）。
    #[test]
    fn unused_message_fields_are_diagnosed() {
        let result = convert(json!({
            "model": "m",
            "messages": [
                {"role": "user", "content": "hi", "name": "bob", "tool_call_id": "call_1"}
            ]
        }))
        .unwrap();
        assert!(codes(&result).contains(&DIAG_MESSAGE_NAME_DROPPED));
        assert!(codes(&result).contains(&DIAG_MESSAGE_TOOL_CALL_ID_DROPPED));
    }

    /// 工具入参非空但不是 JSON 对象 → 400 + 诊断。
    #[test]
    fn invalid_tool_arguments_are_rejected() {
        let err = convert(json!({
            "model": "m",
            "messages": [
                {"role": "assistant", "content": null, "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "w", "arguments": "not json"}}
                ]},
                {"role": "user", "content": "hi"}
            ]
        }))
        .unwrap_err();
        assert_eq!(err.error.status(), 400);
        assert_eq!(err.diagnostics[0].code, DIAG_TOOL_ARGUMENTS_INVALID);
    }

    /// `role: "tool"` 缺 `tool_call_id` → 400。
    #[test]
    fn tool_message_without_tool_call_id_is_rejected() {
        let err = convert(json!({
            "model": "m",
            "messages": [
                {"role": "assistant", "content": null, "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "w", "arguments": "{}"}}
                ]},
                {"role": "tool", "content": "晴"}
            ]
        }))
        .unwrap_err();
        assert_eq!(err.error.status(), 400);
        assert_eq!(err.diagnostics[0].code, DIAG_TOOL_CALL_ID_MISSING);
    }

    /// 工具定义 → `input_schema`；名称与描述不变。
    #[test]
    fn tools_become_input_schema() {
        let result = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [{
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "查天气",
                    "parameters": {
                        "type": "object",
                        "properties": {"city": {"type": "string"}},
                        "required": ["city"]
                    }
                }
            }]
        }))
        .unwrap();
        let tools = result.body["tools"].as_array().unwrap();
        assert_eq!(tools[0]["name"], "get_weather");
        assert_eq!(tools[0]["description"], "查天气");
        assert_eq!(
            tools[0]["input_schema"],
            json!({
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"]
            })
        );
    }

    /// `input_schema` 缺 type / properties → 补齐并记诊断。
    #[test]
    fn input_schema_is_completed_with_a_diagnostic() {
        let result = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [{
                "type": "function",
                "function": {"name": "f", "parameters": {"properties": {"a": {"type": "string"}}}}
            }]
        }))
        .unwrap();
        let schema = &result.body["tools"][0]["input_schema"];
        assert_eq!(schema["type"], "object");
        assert!(schema["properties"].is_object());
        assert!(codes(&result).contains(&DIAG_TOOL_SCHEMA_COMPLETED));
    }

    /// `input_schema` 顶层是 oneOf → 原样透传（不展平）+ warning 诊断。
    #[test]
    fn input_schema_composition_is_kept_and_warned() {
        let result = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [{
                "type": "function",
                "function": {
                    "name": "f",
                    "parameters": {"oneOf": [{"type": "object"}, {"type": "string"}]}
                }
            }]
        }))
        .unwrap();
        assert_eq!(
            result.body["tools"][0]["input_schema"]["oneOf"],
            json!([{"type": "object"}, {"type": "string"}])
        );
        assert!(codes(&result).contains(&DIAG_TOOL_SCHEMA_COMPOSITION));
    }

    /// 工具的 `strict` 丢弃并记诊断。
    #[test]
    fn tool_strict_is_dropped_with_a_diagnostic() {
        let result = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [{
                "type": "function",
                "function": {"name": "f", "strict": true, "parameters": {"type": "object"}}
            }]
        }))
        .unwrap();
        assert!(result.body["tools"][0].get("strict").is_none());
        assert!(codes(&result).contains(&DIAG_TOOL_STRICT_DROPPED));
    }

    /// `tool_choice` 三种取值。
    #[test]
    fn tool_choice_maps_auto_required_and_named_function() {
        let tools = json!([{
            "type": "function",
            "function": {"name": "f", "parameters": {"type": "object"}}
        }]);
        let auto = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": tools,
            "tool_choice": "auto"
        }))
        .unwrap();
        assert_eq!(auto.body["tool_choice"], json!({"type": "auto"}));

        let required = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": tools,
            "tool_choice": "required"
        }))
        .unwrap();
        assert_eq!(required.body["tool_choice"], json!({"type": "any"}));

        let named = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": tools,
            "tool_choice": {"type": "function", "function": {"name": "f"}}
        }))
        .unwrap();
        assert_eq!(
            named.body["tool_choice"],
            json!({"type": "tool", "name": "f"})
        );
    }

    /// `tool_choice: "none"` 且请求里没有工具调用 → 不发 tools、不发 tool_choice。
    #[test]
    fn tool_choice_none_without_tool_calls_suppresses_tools() {
        let result = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [{
                "type": "function",
                "function": {"name": "f", "parameters": {"type": "object"}}
            }],
            "tool_choice": "none"
        }))
        .unwrap();
        assert!(result.body.get("tools").is_none());
        assert!(result.body.get("tool_choice").is_none());
        assert!(codes(&result).contains(&DIAG_TOOL_CHOICE_NONE_SUPPRESSED));
    }

    /// `tool_choice: "none"` 但请求里有工具调用 → 仍发 tools，tool_choice 发成
    /// `{"type":"none"}`。
    #[test]
    fn tool_choice_none_with_tool_calls_keeps_tools() {
        let result = convert(json!({
            "model": "m",
            "messages": [
                {"role": "assistant", "content": null, "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
                ]},
                {"role": "user", "content": "hi"}
            ],
            "tools": [{
                "type": "function",
                "function": {"name": "f", "parameters": {"type": "object"}}
            }],
            "tool_choice": "none"
        }))
        .unwrap();
        assert_eq!(result.body["tools"][0]["name"], "f");
        assert_eq!(result.body["tool_choice"], json!({"type": "none"}));
        assert!(codes(&result).contains(&DIAG_TOOL_CHOICE_NONE_KEPT));
    }

    /// 不认识的 `tool_choice` → 400 + 诊断。
    #[test]
    fn unknown_tool_choice_is_rejected() {
        let err = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "tool_choice": "maybe"
        }))
        .unwrap_err();
        assert_eq!(err.error.status(), 400);
        assert_eq!(err.diagnostics[0].code, DIAG_TOOL_CHOICE_UNSUPPORTED);
    }

    /// 没有可用工具时：`auto` 丢掉不损失语义 → 不发 `tool_choice` + 诊断。
    #[test]
    fn tool_choice_auto_without_tools_is_omitted() {
        let result = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "tool_choice": "auto"
        }))
        .unwrap();
        assert!(result.body.get("tool_choice").is_none());
        assert!(codes(&result).contains(&DIAG_TOOL_CHOICE_WITHOUT_TOOLS));
    }

    /// 没有可用工具时：`required` 的强制意图无法满足 → 400（OpenAI 同样拒绝）。
    #[test]
    fn tool_choice_required_without_tools_is_rejected() {
        let err = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "tool_choice": "required"
        }))
        .unwrap_err();
        assert_eq!(err.error.status(), 400);
        assert_eq!(err.diagnostics[0].code, DIAG_TOOL_CHOICE_REQUIRES_TOOLS);
    }

    /// 没有可用工具时：指定函数同样无法满足 → 400。
    #[test]
    fn named_tool_choice_without_tools_is_rejected() {
        let err = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "tool_choice": {"type": "function", "function": {"name": "f"}}
        }))
        .unwrap_err();
        assert_eq!(err.error.status(), 400);
        assert_eq!(err.diagnostics[0].code, DIAG_TOOL_CHOICE_REQUIRES_TOOLS);
    }

    /// 空 `tools` 数组按「没有工具」处理：不发 `tools`，`tool_choice` 走无工具规则。
    #[test]
    fn empty_tools_array_counts_as_no_tools() {
        let result = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [],
            "tool_choice": "auto"
        }))
        .unwrap();
        assert!(result.body.get("tools").is_none());
        assert!(result.body.get("tool_choice").is_none());
        assert!(codes(&result).contains(&DIAG_TOOL_CHOICE_WITHOUT_TOOLS));

        let err = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [],
            "tool_choice": "required"
        }))
        .unwrap_err();
        assert_eq!(err.error.status(), 400);
        assert_eq!(err.diagnostics[0].code, DIAG_TOOL_CHOICE_REQUIRES_TOOLS);
    }

    /// `stop` 字符串 → 单元素数组；数组原样。
    #[test]
    fn stop_is_converted_to_stop_sequences() {
        let one = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "stop": "END"
        }))
        .unwrap();
        assert_eq!(one.body["stop_sequences"], json!(["END"]));

        let many = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "stop": ["A", "B"]
        }))
        .unwrap();
        assert_eq!(many.body["stop_sequences"], json!(["A", "B"]));
    }

    /// 纯空白停止序列丢弃并记诊断（上游不接受纯空白 stop sequence）。
    #[test]
    fn blank_stop_sequences_are_dropped_with_a_diagnostic() {
        let result = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "stop": ["A", "  ", "\t"]
        }))
        .unwrap();
        assert_eq!(result.body["stop_sequences"], json!(["A"]));
        assert_eq!(
            codes(&result)
                .iter()
                .filter(|code| **code == DIAG_BLANK_STOP_DROPPED)
                .count(),
            2
        );
    }

    /// `temperature` / `top_p` 原样转发。
    #[test]
    fn sampling_parameters_are_forwarded_verbatim() {
        let result = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "temperature": 0.3,
            "top_p": 0.9
        }))
        .unwrap();
        assert_eq!(result.body["temperature"], 0.3);
        assert_eq!(result.body["top_p"], 0.9);
    }

    /// 采样参数越界：记 warning 诊断，**不拒绝、不裁剪**。
    #[test]
    fn out_of_range_sampling_parameters_warn_but_pass_through() {
        let result = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "temperature": 3.5,
            "top_p": 0.0
        }))
        .unwrap();
        assert_eq!(result.body["temperature"], 3.5);
        assert_eq!(result.body["top_p"], 0.0);
        assert!(codes(&result).contains(&DIAG_TEMPERATURE_OUT_OF_RANGE));
        assert!(codes(&result).contains(&DIAG_TOP_P_OUT_OF_RANGE));
    }

    /// `max_tokens` 缺省填配置默认值；别名优先。
    #[test]
    fn max_tokens_defaults_and_alias() {
        let default = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}]
        }))
        .unwrap();
        assert_eq!(default.body["max_tokens"], DEFAULT_CHAT_MAX_TOKENS);

        let explicit = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 100
        }))
        .unwrap();
        assert_eq!(explicit.body["max_tokens"], 100);

        let alias = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "max_completion_tokens": 200
        }))
        .unwrap();
        assert_eq!(alias.body["max_tokens"], 200);

        let both = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 100,
            "max_completion_tokens": 200
        }))
        .unwrap();
        assert_eq!(both.body["max_tokens"], 200);
        assert!(codes(&both).contains(&DIAG_MAX_TOKENS_ALIAS));
    }

    /// `user` 与 `stream_options` 不进上游请求体，各有诊断。
    #[test]
    fn user_and_stream_options_are_not_forwarded() {
        let result = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "user": "u-1",
            "stream_options": {"include_usage": true}
        }))
        .unwrap();
        assert!(result.body.get("user").is_none());
        assert!(result.body.get("stream_options").is_none());
        assert!(codes(&result).contains(&DIAG_USER_DROPPED));
        assert!(codes(&result).contains(&DIAG_STREAM_OPTIONS_NOT_FORWARDED));
    }

    /// 转换后没有可发往上游的对话消息 → 400。
    #[test]
    fn conversation_without_user_or_assistant_is_rejected() {
        let err = convert(json!({
            "model": "m",
            "messages": [{"role": "system", "content": "只有系统提示"}]
        }))
        .unwrap_err();
        assert_eq!(err.error.status(), 400);
        assert_eq!(err.diagnostics[0].code, DIAG_NO_CONVERSATION);
    }

    /// 内容为空的消息被丢弃后一条不剩 → 400（不把空对话发给上游）。
    #[test]
    fn messages_that_all_get_dropped_are_rejected() {
        let err = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": null}]
        }))
        .unwrap_err();
        assert_eq!(err.error.status(), 400);
        assert_eq!(err.diagnostics[0].code, DIAG_NO_CONVERSATION);
    }

    /// 空串 / 纯空白文本块丢弃并记诊断（上游不接受空文本块）；其余内容照常。
    #[test]
    fn blank_text_blocks_are_dropped_with_a_diagnostic() {
        let result = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": ""},
                {"type": "text", "text": "  \t"},
                {"type": "text", "text": "hi"}
            ]}]
        }))
        .unwrap();
        let content = result.body["messages"][0]["content"]
            .as_array()
            .expect("内容块是数组");
        assert_eq!(content.len(), 1);
        assert_eq!(content[0]["text"], json!("hi"));
        let dropped = codes(&result)
            .iter()
            .filter(|code| **code == DIAG_EMPTY_TEXT_BLOCK_DROPPED)
            .count();
        assert_eq!(dropped, 2);
    }

    /// 只有空串的一条消息 → 整条丢弃 → 400。
    #[test]
    fn a_single_blank_message_is_rejected() {
        let err = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": ""}]
        }))
        .unwrap_err();
        assert_eq!(err.error.status(), 400);
        assert_eq!(err.diagnostics[0].code, DIAG_NO_CONVERSATION);
    }

    /// 空的 system 文本不产出 `system: ""`。
    #[test]
    fn blank_system_text_does_not_produce_an_empty_system_field() {
        let result = convert(json!({
            "model": "m",
            "messages": [
                {"role": "system", "content": "   "},
                {"role": "user", "content": "hi"}
            ]
        }))
        .unwrap();
        assert!(result.body.get("system").is_none());
    }

    /// 未知 role → 400（转换层的兜底）。
    #[test]
    fn unknown_role_is_rejected() {
        let err = convert(json!({
            "model": "m",
            "messages": [{"role": "wizard", "content": "hi"}]
        }))
        .unwrap_err();
        assert_eq!(err.error.status(), 400);
        assert_eq!(err.diagnostics[0].code, DIAG_ROLE_UNSUPPORTED);
    }

    /// 请求体里不得出现客户端侧的东西：只有 Anthropic Messages 的字段。
    #[test]
    fn upstream_body_only_has_anthropic_fields() {
        let result = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": true,
            "response_format": {"type": "json_object"}
        }))
        .unwrap();
        let keys: Vec<&str> = result
            .body
            .as_object()
            .unwrap()
            .keys()
            .map(|k| k.as_str())
            .collect();
        for key in keys {
            assert!(
                [
                    "model",
                    "messages",
                    "max_tokens",
                    "system",
                    "temperature",
                    "top_p",
                    "stop_sequences",
                    "stream",
                    "tools",
                    "tool_choice",
                ]
                .contains(&key),
                "多出来的字段：{key}"
            );
        }
        assert_eq!(result.body["stream"], true);
    }

    /// Chat 的 `thinking` 与 `reasoning_effort` 映射成 Anthropic 兼容的
    /// `thinking` + `output_config`；认不出的值记诊断后忽略。
    #[test]
    fn thinking_and_reasoning_effort_map_to_upstream_controls() {
        let result = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "thinking": {"type": "enabled"},
            "reasoning_effort": "max"
        }))
        .unwrap();
        assert_eq!(result.body["thinking"], json!({"type": "enabled"}));
        assert_eq!(result.body["output_config"], json!({"effort": "max"}));
        assert!(result.diagnostics.is_empty());

        let off = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "thinking": {"type": "disabled"},
            "reasoning_effort": "high"
        }))
        .unwrap();
        assert_eq!(off.body["thinking"], json!({"type": "disabled"}));
        assert!(off.body.get("output_config").is_none());

        let invalid = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "thinking": {"type": "auto"},
            "reasoning_effort": "turbo"
        }))
        .unwrap();
        assert!(invalid.body.get("thinking").is_none());
        assert!(invalid.body.get("output_config").is_none());
        let codes = codes(&invalid);
        assert!(codes.contains(&"reasoning_config_ignored"));
    }

    /// 强度别名按 DeepSeek 映射表归一化；参数缺省时不向上游发思考字段。
    #[test]
    fn reasoning_effort_aliases_are_normalized() {
        let result = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "reasoning_effort": "minimal"
        }))
        .unwrap();
        assert_eq!(result.body["thinking"], json!({"type": "enabled"}));
        assert_eq!(result.body["output_config"], json!({"effort": "low"}));

        let none = convert(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}]
        }))
        .unwrap();
        assert!(none.body.get("thinking").is_none());
        assert!(none.body.get("output_config").is_none());
    }
}
