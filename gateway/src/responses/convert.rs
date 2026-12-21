//! Responses 请求 → Anthropic Messages 请求体 + 出站最小头集合。
//!
//! 纯函数：不发请求、不读全局状态。上游凭证由调用方传入。
//!
//! 转换口径（每条都有用例）：
//! - 模型名**原样转发**（不做别名、不做白名单）；
//! - `instructions` 与 `input` 里 `role` 为 `system` / `developer` 的消息合并进顶层 `system`
//!   （`instructions` 在最前，`\n\n` 连接），合并记诊断；
//! - `input` 为字符串 → 一条 `user` 文本消息；为数组 → 逐项：`message` → 消息、
//!   `function_call` → `tool_use`（assistant 消息）、`function_call_output` → `tool_result`（user 消息）；
//! - 相邻同角色消息合并成一条消息的多个内容块，`tool_result` 块排在内容块**最前**；
//! - 工具定义是**扁平**形状 → `tools[].input_schema`（`parameters` 原样，缺 `type` 补 `object`、
//!   缺 `properties` 补 `{}`）；
//! - `tool_choice` 映射口径与 chat 入口完全一致（auto / required / none 两种情况 / 指定函数；
//!   没有可用工具时 `auto` 不发、`required` 与指定函数 400）；
//! - `temperature` / `top_p` 原样转发（越界只记诊断，不拒绝、不裁剪）；
//! - `max_output_tokens` → `max_tokens`，缺失填既有配置默认值（不新增环境变量）；
//! - `reasoning.effort` → `thinking` + `output_config`（`none` 关闭；别名归一化；认不出记诊断后忽略）；
//! - 空串 / 纯空白的文本块丢弃并记诊断；一条消息因此没有内容块就整条丢弃；
//!   一条可发消息都不剩 → 400。
//!
//! **诊断分层**：解析层的「忽略并记诊断」清单（`metadata` / `store` / `reasoning` …）与未知顶层字段
//! 由 `request.rs` 产出，这里**不重复产**；本文件只产转换过程里的有损改写与转换层的 400。
//!
//! **共用与不共用**：Anthropic 侧的小工具（消息合并、块排序、文本块、schema 补齐、
//! 采样诊断）复用 `crate::convert_common`（与 chat 入口同一份，行为不许漂移）；入口协议
//! 专属的解析、字段映射与错误构造只在本模块。出站最小头集合复用
//! `crate::wire::headers::build_conversion_headers`——同一份四个头，不复制（FR-005）。

use axum::http::HeaderMap;
use serde_json::{json, Map, Value};

use crate::convert_common::{
    check_sampling_ranges, complete_input_schema, content_block, normalize_reasoning_effort,
    parse_tool_input, push_message, push_text_block, reasoning_controls, text_blocks_from_parts,
};
use crate::secret::SecretString;
use crate::wire::anthropic::{
    ContentBlock, MessagesMessage, MessagesRequest, MessagesTool, MessagesToolChoice,
};
use crate::wire::diagnostics::{Diagnostic, DiagnosticLevel};
use crate::wire::error::GatewayError;

use super::diagnostics::{
    DIAG_CALL_ID_MISSING, DIAG_EMPTY_TEXT_BLOCK_DROPPED, DIAG_ITEM_ID_DROPPED,
    DIAG_MODEL_SUFFIX_STRIPPED, DIAG_NO_CONVERSATION, DIAG_ROLE_UNSUPPORTED, DIAG_SYSTEM_MERGED,
    DIAG_TOOL_ARGUMENTS_EMPTY, DIAG_TOOL_ARGUMENTS_INVALID, DIAG_TOOL_CHOICE_NONE_KEPT,
    DIAG_TOOL_CHOICE_NONE_SUPPRESSED, DIAG_TOOL_CHOICE_REQUIRES_TOOLS,
    DIAG_TOOL_CHOICE_UNSUPPORTED, DIAG_TOOL_CHOICE_WITHOUT_TOOLS, DIAG_TOOL_NAME_MISSING,
    DIAG_TOOL_OUTPUT_FIELD_DROPPED, DIAG_TOOL_STRICT_DROPPED, DIAG_UNKNOWN_ITEM_TYPE,
    DIAG_UNKNOWN_PARAMETER, DIAG_UNSUPPORTED_TOOL_TYPE,
};
use super::types::{InputItem, ItemContent, ResponsesInput, ResponsesRequest, ResponsesToolChoice};

/// 转换结果：上游请求体 + 转换期诊断。
#[derive(Debug, Clone, PartialEq)]
pub struct UpstreamRequest {
    /// 上游请求体（Anthropic Messages 的 JSON）。
    ///
    /// 用 `Value` 而不是 `MessagesRequest`：`tool_choice: "none"` 这一种取值
    /// `chat::types` 的枚举表达不了（只有 auto / any / tool），需要原样写进请求体。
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

    /// 错误 + 一条诊断。
    fn reject(message: &str, code: &'static str, path: impl Into<String>) -> Self {
        Self {
            error: GatewayError::InvalidRequest(message.to_string()),
            diagnostics: vec![Diagnostic::new(code, path, DiagnosticLevel::Warn)],
        }
    }
}

/// ResponsesRequest → Anthropic Messages 请求体。
///
/// `default_max_tokens`：客户端没给 `max_output_tokens` 时填的值
/// （来自 `ChatEntryConfig.default_max_tokens`，**复用既有环境变量，不新增**）。
pub fn to_upstream_request(
    request: &ResponsesRequest,
    default_max_tokens: u32,
) -> Result<UpstreamRequest, ConversionError> {
    let mut diagnostics = Vec::new();

    let Some(model) = request.model.clone() else {
        // 解析层已挡住；这里是兜底，不 panic。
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
    let max_tokens = request.max_output_tokens.unwrap_or(default_max_tokens);
    let converted = convert_input(request, &mut diagnostics)?;
    let plan = plan_tools(request, converted.has_tool_use, &mut diagnostics)?;
    let (tools, tool_choice, tool_choice_is_none) = match plan {
        ToolPlan::Normal { tools, tool_choice } => (tools, tool_choice, false),
        ToolPlan::NoneWithTools { tools } => (Some(tools), None, true),
        ToolPlan::Suppress => (None, None, false),
    };
    check_sampling_ranges(request.temperature, request.top_p, &mut diagnostics);
    let (thinking, output_config) = convert_reasoning(request, &mut diagnostics);

    let upstream = MessagesRequest {
        model,
        messages: converted.messages,
        max_tokens,
        system: converted.system,
        temperature: request.temperature,
        top_p: request.top_p,
        // Responses 协议没有停止序列字段。
        stop_sequences: None,
        stream: request.stream,
        tools,
        tool_choice,
        thinking,
        output_config,
        unknown: Map::new(),
    };
    let mut body = serde_json::to_value(upstream).expect("MessagesRequest 一定序列化成 JSON");
    if tool_choice_is_none {
        // chat::types 的 MessagesToolChoice 没有 none 变体，这里补。
        body["tool_choice"] = json!({"type": "none"});
    }
    Ok(UpstreamRequest { body, diagnostics })
}

// ─── 思考控制 ────────────────────────────────────────────────────────────────

/// Responses 的 `reasoning.effort` → Anthropic 兼容的 `thinking` + `output_config`。
///
/// `none` 关闭思考；合法档位/别名开启并映射；形状不对或认不出的档位记诊断后忽略
///（不拒绝、不回显原值）。
fn convert_reasoning(
    request: &ResponsesRequest,
    diagnostics: &mut Vec<Diagnostic>,
) -> (
    Option<crate::wire::anthropic::ThinkingSetting>,
    Option<crate::wire::anthropic::OutputConfig>,
) {
    let Some(reasoning) = &request.reasoning else {
        return (None, None);
    };
    let raw = reasoning
        .as_object()
        .and_then(|object| object.get("effort"))
        .and_then(Value::as_str);
    match raw {
        Some(effort) if effort.eq_ignore_ascii_case("none") => {
            reasoning_controls(Some(false), None)
        }
        Some(effort) => match normalize_reasoning_effort(effort) {
            Some(level) => reasoning_controls(Some(true), Some(level)),
            None => {
                diagnostics.push(Diagnostic::new(
                    crate::wire::diagnostics::DIAG_REASONING_CONFIG_IGNORED,
                    "reasoning",
                    DiagnosticLevel::Warn,
                ));
                (None, None)
            }
        },
        None => {
            diagnostics.push(Diagnostic::new(
                crate::wire::diagnostics::DIAG_REASONING_CONFIG_IGNORED,
                "reasoning",
                DiagnosticLevel::Warn,
            ));
            (None, None)
        }
    }
}

/// 出站最小头集合：**只有四个头**，直接复用 chat 入口的那一份（不复制）。
///
/// **不复制任何客户端请求头**（FR-005）：客户端的 `authorization` / `x-api-key` /
/// OpenAI 专有头一律不进上游。
pub fn build_outbound_headers(api_key: &SecretString) -> HeaderMap {
    crate::wire::headers::build_conversion_headers(api_key)
}

// ─── 输入 → 消息 ─────────────────────────────────────────────────────────────

/// 输入转换的结果。
struct ConvertedInput {
    /// 顶层 system 提示（由 `instructions` 与 system / developer 消息合并而来）。
    system: Option<String>,
    /// 上游消息列表。
    messages: Vec<MessagesMessage>,
    /// 是否出现过 `tool_use`（`function_call` 输入项）。
    has_tool_use: bool,
}

/// Responses 输入 → Anthropic 消息。
fn convert_input(
    request: &ResponsesRequest,
    diagnostics: &mut Vec<Diagnostic>,
) -> Result<ConvertedInput, ConversionError> {
    let mut system_parts: Vec<String> = Vec::new();
    let mut messages: Vec<MessagesMessage> = Vec::new();
    let mut has_tool_use = false;

    // `instructions` 排在最前：它是「这次调用的系统指令」，位置在对话之前。
    if let Some(Value::String(text)) = request.instructions.as_ref() {
        if text.trim().is_empty() {
            diagnostics.push(Diagnostic::new(
                DIAG_EMPTY_TEXT_BLOCK_DROPPED,
                "instructions",
                DiagnosticLevel::Warn,
            ));
        } else {
            diagnostics.push(Diagnostic::new(
                DIAG_SYSTEM_MERGED,
                "instructions",
                DiagnosticLevel::Info,
            ));
            system_parts.push(text.clone());
        }
    }

    match request.input.as_ref() {
        // 解析层已挡住缺失 `input`；这里兜底成「没有消息」→ 400，不 panic。
        None => {}
        Some(ResponsesInput::Text(text)) => {
            let mut blocks = Vec::new();
            push_text_block(&mut blocks, text, "input", diagnostics);
            push_message(&mut messages, "user", blocks, "input", diagnostics);
        }
        Some(ResponsesInput::Items(items)) => {
            for (index, item) in items.iter().enumerate() {
                let path = format!("input[{index}]");
                collect_item_field_diagnostics(item, &path, diagnostics);
                match item.kind.as_deref() {
                    // `message` 项允许省略 `type`。
                    None | Some("message") => match item.role.as_deref().unwrap_or("") {
                        // Anthropic 不允许对话中间出现 system：一律合并到顶层。
                        "system" | "developer" => {
                            diagnostics.push(Diagnostic::new(
                                DIAG_SYSTEM_MERGED,
                                format!("{path}.role"),
                                DiagnosticLevel::Info,
                            ));
                            if let Some(text) = item_text(item) {
                                system_parts.push(text);
                            }
                        }
                        "user" => {
                            let blocks = text_blocks(item, &path, diagnostics);
                            push_message(&mut messages, "user", blocks, &path, diagnostics);
                        }
                        "assistant" => {
                            let blocks = text_blocks(item, &path, diagnostics);
                            push_message(&mut messages, "assistant", blocks, &path, diagnostics);
                        }
                        _ => {
                            // 解析层已挡住未知 role；这里是兜底，不 panic。
                            return Err(ConversionError::reject(
                                "unsupported message role",
                                DIAG_ROLE_UNSUPPORTED,
                                format!("{path}.role"),
                            ));
                        }
                    },
                    Some("function_call") => {
                        let block = tool_use_block(item, &path, diagnostics)?;
                        has_tool_use = true;
                        push_message(&mut messages, "assistant", vec![block], &path, diagnostics);
                    }
                    Some("function_call_output") => {
                        let block = tool_result_block(item, &path, diagnostics)?;
                        push_message(&mut messages, "user", vec![block], &path, diagnostics);
                    }
                    Some(_) => {
                        // 解析层已挡住未知项类型；这里是兜底，不 panic。
                        return Err(ConversionError::reject(
                            "unsupported input item type",
                            DIAG_UNKNOWN_ITEM_TYPE,
                            format!("{path}.type"),
                        ));
                    }
                }
            }
        }
    }

    let system = if system_parts.is_empty() {
        None
    } else {
        Some(system_parts.join("\n\n"))
    };
    if messages.is_empty() {
        return Err(ConversionError::reject(
            "input must produce at least one user or assistant message",
            DIAG_NO_CONVERSATION,
            "input",
        ));
    }
    Ok(ConvertedInput {
        system,
        messages,
        has_tool_use,
    })
}

/// 输入项里不进上游的字段：项 id 与没建模的字段，逐个记诊断（**不静默丢**）。
fn collect_item_field_diagnostics(item: &InputItem, path: &str, diagnostics: &mut Vec<Diagnostic>) {
    if item.id.is_some() {
        diagnostics.push(Diagnostic::new(
            DIAG_ITEM_ID_DROPPED,
            format!("{path}.id"),
            DiagnosticLevel::Warn,
        ));
    }
    // 字段名是客户端写的，**不进诊断路径**（零泄露）：路径只留结构性部分。
    for _ in item.unknown.keys() {
        diagnostics.push(Diagnostic::new(
            DIAG_UNKNOWN_PARAMETER,
            path.to_string(),
            DiagnosticLevel::Warn,
        ));
    }
}

/// 一条消息的文本（system 合并用）。没有内容、或文本全是空白 → `None`
///（上游不接受空文本；空串拼进 `system` 只会产出 `""` 或孤立的分隔符）。
fn item_text(item: &InputItem) -> Option<String> {
    let texts: Vec<&str> = match &item.content {
        None => Vec::new(),
        Some(ItemContent::Text(text)) => vec![text.as_str()],
        Some(ItemContent::Parts(parts)) => parts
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
/// 分片循环与诊断复用 `convert_common::text_blocks_from_parts`；只保留 Responses 内容形状的适配。
fn text_blocks(
    item: &InputItem,
    path: &str,
    diagnostics: &mut Vec<Diagnostic>,
) -> Vec<ContentBlock> {
    match &item.content {
        None => Vec::new(),
        Some(ItemContent::Text(text)) => {
            let mut out = Vec::new();
            push_text_block(&mut out, text, path, diagnostics);
            out
        }
        Some(ItemContent::Parts(parts)) => text_blocks_from_parts(
            parts.iter().map(|part| part.text.as_deref()),
            path,
            diagnostics,
        ),
    }
}

/// `function_call` 输入项 → `tool_use` 内容块。
///
/// `call_id` 是配对 `function_call_output` 的那个 id，原样做 `tool_use.id`；
/// 项自己的 `id`（`fc_…`）不进上游，已在 `collect_item_field_diagnostics` 记诊断。
fn tool_use_block(
    item: &InputItem,
    path: &str,
    diagnostics: &mut Vec<Diagnostic>,
) -> Result<ContentBlock, ConversionError> {
    let Some(call_id) = non_blank(item.call_id.as_deref()) else {
        return Err(ConversionError::reject(
            "call_id is required for function_call items",
            DIAG_CALL_ID_MISSING,
            format!("{path}.call_id"),
        ));
    };
    let Some(name) = non_blank(item.name.as_deref()) else {
        return Err(ConversionError::reject(
            "name is required for function_call items",
            DIAG_TOOL_NAME_MISSING,
            format!("{path}.name"),
        ));
    };
    let arguments = item.arguments.as_deref().unwrap_or("");
    let Some(input) = parse_tool_input(arguments) else {
        return Err(ConversionError::reject(
            "tool call arguments must be a JSON object",
            DIAG_TOOL_ARGUMENTS_INVALID,
            format!("{path}.arguments"),
        ));
    };
    if arguments.trim().is_empty() {
        diagnostics.push(Diagnostic::new(
            DIAG_TOOL_ARGUMENTS_EMPTY,
            format!("{path}.arguments"),
            DiagnosticLevel::Info,
        ));
    }
    let mut block = content_block("tool_use");
    block.id = Some(call_id.to_string());
    block.name = Some(name.to_string());
    block.input = Some(input);
    Ok(block)
}

/// `function_call_output` 输入项 → `tool_result` 内容块。
fn tool_result_block(
    item: &InputItem,
    path: &str,
    diagnostics: &mut Vec<Diagnostic>,
) -> Result<ContentBlock, ConversionError> {
    let Some(call_id) = non_blank(item.call_id.as_deref()) else {
        return Err(ConversionError::reject(
            "call_id is required for function_call_output items",
            DIAG_CALL_ID_MISSING,
            format!("{path}.call_id"),
        ));
    };
    let mut block = content_block("tool_result");
    block.tool_use_id = Some(call_id.to_string());
    block.content = Some(tool_result_content(item.output.as_ref(), path, diagnostics));
    Ok(block)
}

/// 工具结果内容。
///
/// - 字符串 → 原样字符串；
/// - 全是带 `text` 的内容块数组 → 文本块数组（内容块里除 `type` / `text` 以外的字段
///   不进上游，**逐个记诊断**，不静默丢）；
/// - 其余（对象 / 数字 / 布尔 / 混合数组）→ **序列化成一个字符串**，不丢内容。
fn tool_result_content(
    output: Option<&Value>,
    path: &str,
    diagnostics: &mut Vec<Diagnostic>,
) -> Value {
    match output {
        None | Some(Value::Null) => Value::String(String::new()),
        Some(Value::String(text)) => Value::String(text.clone()),
        Some(Value::Array(parts)) => {
            let blocks: Option<Vec<Value>> = parts
                .iter()
                .map(|part| {
                    let text = part.as_object()?.get("text")?.as_str()?;
                    Some(json!({"type": "text", "text": text}))
                })
                .collect();
            match blocks {
                Some(blocks) if !blocks.is_empty() => {
                    for (index, part) in parts.iter().enumerate() {
                        let Some(object) = part.as_object() else {
                            continue;
                        };
                        let dropped = object
                            .keys()
                            .filter(|key| key.as_str() != "type" && key.as_str() != "text")
                            .count();
                        // 字段名是客户端写的，路径只留结构性部分。
                        for _ in 0..dropped {
                            diagnostics.push(Diagnostic::new(
                                DIAG_TOOL_OUTPUT_FIELD_DROPPED,
                                format!("{path}.output[{index}]"),
                                DiagnosticLevel::Warn,
                            ));
                        }
                    }
                    Value::Array(blocks)
                }
                _ => Value::String(
                    serde_json::to_string(&Value::Array(parts.clone())).unwrap_or_default(),
                ),
            }
        }
        Some(other) => Value::String(serde_json::to_string(other).unwrap_or_default()),
    }
}

/// 去首尾空白后非空的字符串。
fn non_blank(value: Option<&str>) -> Option<&str> {
    value.filter(|text| !text.trim().is_empty())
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
    /// `tool_choice: "none"` 但输入里有工具调用：仍发 tools，tool_choice 发成
    /// `{"type":"none"}`。
    ///
    /// 历史里的 `tool_use` 必须能找到对应的工具定义，否则上游 400。
    NoneWithTools {
        /// 上游工具定义。
        tools: Vec<MessagesTool>,
    },
    /// `tool_choice: "none"` 且输入里没有工具调用：不发 tools、不发 tool_choice。
    Suppress,
}

/// 规划 tools 与 tool_choice（口径与 chat 入口一致）。
fn plan_tools(
    request: &ResponsesRequest,
    has_tool_use: bool,
    diagnostics: &mut Vec<Diagnostic>,
) -> Result<ToolPlan, ConversionError> {
    let tools = convert_tools(request, diagnostics)?;
    let Some(choice) = request.tool_choice.as_ref() else {
        return Ok(ToolPlan::Normal {
            tools,
            tool_choice: None,
        });
    };
    let tool_choice = match choice {
        ResponsesToolChoice::Mode(mode) => match mode.as_str() {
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
                return Err(ConversionError::reject(
                    "unsupported tool_choice",
                    DIAG_TOOL_CHOICE_UNSUPPORTED,
                    "tool_choice",
                ));
            }
        },
        ResponsesToolChoice::Named(named) => {
            if named.kind != "function" {
                return Err(ConversionError::reject(
                    "unsupported tool_choice",
                    DIAG_TOOL_CHOICE_UNSUPPORTED,
                    "tool_choice.type",
                ));
            }
            let Some(name) = non_blank(named.name.as_deref()) else {
                return Err(ConversionError::reject(
                    "tool_choice name is required",
                    DIAG_TOOL_NAME_MISSING,
                    "tool_choice.name",
                ));
            };
            Some(MessagesToolChoice::Tool {
                name: name.to_string(),
            })
        }
    };
    // 没有可用工具（缺失或空数组）时上游会回一个不可重试的 400
    //（"tool_choice may only be specified while providing tools"），所以这里必须处置：
    // - `auto` 丢掉不损失语义（上游默认就是 auto）→ 不发 + 诊断；
    // - `required` / 指定函数 没有工具可调，强制意图无法满足 → 400 + 诊断。
    if tools.is_none() {
        if matches!(
            tool_choice,
            Some(MessagesToolChoice::Any { .. }) | Some(MessagesToolChoice::Tool { .. })
        ) {
            return Err(ConversionError::reject(
                "tool_choice requires tools",
                DIAG_TOOL_CHOICE_REQUIRES_TOOLS,
                "tool_choice",
            ));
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

/// `tools` → 上游工具定义（扁平形状的 `parameters` → `input_schema`）。
///
/// 空数组按「没有工具」处理，返回 `None`（OpenAI 也把空数组当没有工具）：
/// 上游不接受「`tool_choice` + 空 `tools`」这种组合。
fn convert_tools(
    request: &ResponsesRequest,
    diagnostics: &mut Vec<Diagnostic>,
) -> Result<Option<Vec<MessagesTool>>, ConversionError> {
    let Some(tools) = request.tools.as_ref() else {
        return Ok(None);
    };
    if tools.is_empty() {
        return Ok(None);
    }
    let mut out = Vec::new();
    for (index, tool) in tools.iter().enumerate() {
        let path = format!("tools[{index}]");
        // 解析层已挡住非 function 工具；这里是兜底，不 panic。
        if tool.kind != "function" {
            return Err(ConversionError::reject(
                "unsupported tool type",
                DIAG_UNSUPPORTED_TOOL_TYPE,
                format!("{path}.type"),
            ));
        }
        let Some(name) = non_blank(tool.name.as_deref()) else {
            return Err(ConversionError::reject(
                "tool name is required",
                DIAG_TOOL_NAME_MISSING,
                format!("{path}.name"),
            ));
        };
        if tool.strict.is_some() {
            diagnostics.push(Diagnostic::new(
                DIAG_TOOL_STRICT_DROPPED,
                format!("{path}.strict"),
                DiagnosticLevel::Warn,
            ));
        }
        // 字段名是客户端写的，**不进诊断路径**（零泄露）：路径只留结构性部分。
        for _ in tool.unknown.keys() {
            diagnostics.push(Diagnostic::new(
                DIAG_UNKNOWN_PARAMETER,
                path.clone(),
                DiagnosticLevel::Warn,
            ));
        }
        out.push(MessagesTool {
            name: name.to_string(),
            description: tool.description.clone(),
            input_schema: complete_input_schema(tool.parameters.as_ref(), &path, diagnostics),
        });
    }
    Ok(Some(out))
}

// ─── 采样参数 ────────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::DEFAULT_CHAT_MAX_TOKENS;
    use crate::wire::diagnostics::{
        DIAG_EMPTY_MESSAGE_DROPPED, DIAG_MESSAGES_MERGED, DIAG_TEMPERATURE_OUT_OF_RANGE,
        DIAG_TOOL_SCHEMA_COMPLETED, DIAG_TOOL_SCHEMA_COMPOSITION, DIAG_TOP_P_OUT_OF_RANGE,
    };
    use serde_json::json;

    /// 直接从 JSON 造 `ResponsesRequest`（绕过解析层的校验，用来测转换层的拒绝规则）。
    fn responses_request(value: Value) -> ResponsesRequest {
        serde_json::from_value(value).expect("测试样例是合法的 ResponsesRequest")
    }

    fn convert(value: Value) -> Result<UpstreamRequest, ConversionError> {
        to_upstream_request(&responses_request(value), DEFAULT_CHAT_MAX_TOKENS)
    }

    fn codes(result: &UpstreamRequest) -> Vec<&str> {
        result.diagnostics.iter().map(|d| d.code).collect()
    }

    fn count(result: &UpstreamRequest, code: &str) -> usize {
        codes(result).iter().filter(|c| **c == code).count()
    }

    fn reject(value: Value) -> ConversionError {
        match convert(value.clone()) {
            Ok(_) => panic!("应当被拒绝：{value}"),
            Err(err) => err,
        }
    }

    fn messages(result: &UpstreamRequest) -> &Vec<Value> {
        result.body["messages"].as_array().expect("messages 是数组")
    }

    fn blocks(message: &Value) -> &Vec<Value> {
        message["content"].as_array().expect("内容块是数组")
    }

    // ─── 模型名后缀 ──────────────────────────────────────────────────────────

    /// 末尾的 `[1m]` 转发前剥掉，并留一条诊断；没有后缀时不剥也不产诊断。
    #[test]
    fn model_suffix_is_stripped_and_diagnosed() {
        let result = convert(json!({"model": "deepseek-chat[1m]", "input": "hi"})).expect("可转换");
        assert_eq!(result.body["model"], json!("deepseek-chat"), "后缀必须剥掉");
        assert!(codes(&result).contains(&DIAG_MODEL_SUFFIX_STRIPPED));

        let plain = convert(json!({"model": "deepseek-chat", "input": "hi"})).expect("可转换");
        assert_eq!(plain.body["model"], json!("deepseek-chat"));
        assert!(!codes(&plain).contains(&DIAG_MODEL_SUFFIX_STRIPPED));
    }

    // ─── 输入形态 ────────────────────────────────────────────────────────────

    /// 字符串输入 → 一条 user 文本消息；模型名原样；`max_tokens` 填默认值。
    #[test]
    fn string_input_becomes_one_user_message() {
        let result = convert(json!({"model": "claude-x", "input": "hi"})).unwrap();
        assert_eq!(result.body["model"], json!("claude-x"));
        assert_eq!(result.body["max_tokens"], json!(DEFAULT_CHAT_MAX_TOKENS));
        assert!(result.body.get("system").is_none());
        let list = messages(&result);
        assert_eq!(list.len(), 1);
        assert_eq!(list[0]["role"], json!("user"));
        let content = blocks(&list[0]);
        assert_eq!(content.len(), 1);
        assert_eq!(content[0]["type"], json!("text"));
        assert_eq!(content[0]["text"], json!("hi"));
        assert!(result.diagnostics.is_empty(), "{:?}", codes(&result));
    }

    /// `instructions` 与 system / developer 消息合并进顶层 `system`，`instructions` 在最前。
    #[test]
    fn instructions_and_system_messages_merge_into_top_level_system() {
        let result = convert(json!({
            "model": "m",
            "instructions": "be brief",
            "input": [
                {"role": "system", "content": "sys"},
                {"role": "developer", "content": "dev"},
                {"role": "user", "content": "hi"}
            ]
        }))
        .unwrap();
        assert_eq!(result.body["system"], json!("be brief\n\nsys\n\ndev"));
        assert_eq!(messages(&result).len(), 1);
        assert_eq!(count(&result, DIAG_SYSTEM_MERGED), 3);
    }

    /// 空白的 `instructions` 不产出 `system: ""`，只记诊断。
    #[test]
    fn blank_instructions_do_not_produce_an_empty_system() {
        let result = convert(json!({"model": "m", "instructions": "   ", "input": "hi"})).unwrap();
        assert!(result.body.get("system").is_none());
        assert!(codes(&result).contains(&DIAG_EMPTY_TEXT_BLOCK_DROPPED));
    }

    /// 数组输入逐项映射：message / function_call / function_call_output。
    #[test]
    fn item_array_maps_messages_tool_calls_and_tool_results() {
        let result = convert(json!({
            "model": "m",
            "input": [
                {"role": "user", "content": [{"type": "input_text", "text": "weather?"}]},
                {
                    "type": "function_call",
                    "call_id": "toolu_1",
                    "name": "get_weather",
                    "arguments": "{\"city\":\"BJ\"}"
                },
                {"type": "function_call_output", "call_id": "toolu_1", "output": "sunny"}
            ]
        }))
        .unwrap();
        let list = messages(&result);
        assert_eq!(list.len(), 3);

        assert_eq!(list[0]["role"], json!("user"));
        assert_eq!(blocks(&list[0])[0]["text"], json!("weather?"));

        assert_eq!(list[1]["role"], json!("assistant"));
        let call = &blocks(&list[1])[0];
        assert_eq!(call["type"], json!("tool_use"));
        assert_eq!(call["id"], json!("toolu_1"));
        assert_eq!(call["name"], json!("get_weather"));
        assert_eq!(call["input"], json!({"city": "BJ"}));

        assert_eq!(list[2]["role"], json!("user"));
        let tool_result = &blocks(&list[2])[0];
        assert_eq!(tool_result["type"], json!("tool_result"));
        assert_eq!(tool_result["tool_use_id"], json!("toolu_1"));
        assert_eq!(tool_result["content"], json!("sunny"));
    }

    /// 相邻同角色项合并成一条消息的多个内容块；连续 `function_call` 并入同一条 assistant。
    #[test]
    fn adjacent_same_role_items_merge_into_one_message() {
        let result = convert(json!({
            "model": "m",
            "input": [
                {"role": "user", "content": "a"},
                {"role": "user", "content": "b"},
                {"type": "function_call", "call_id": "c1", "name": "f", "arguments": "{}"},
                {"type": "function_call", "call_id": "c2", "name": "g", "arguments": "{}"}
            ]
        }))
        .unwrap();
        let list = messages(&result);
        assert_eq!(list.len(), 2);
        assert_eq!(blocks(&list[0]).len(), 2);
        assert_eq!(list[1]["role"], json!("assistant"));
        assert_eq!(blocks(&list[1]).len(), 2);
        assert!(codes(&result).contains(&DIAG_MESSAGES_MERGED));
    }

    /// `tool_result` 块排在同一条 user 消息内容块的最前。
    #[test]
    fn tool_result_blocks_are_placed_first() {
        let result = convert(json!({
            "model": "m",
            "input": [
                {"type": "function_call", "call_id": "c1", "name": "f", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "c1", "output": "ok"},
                {"role": "user", "content": "thanks"}
            ]
        }))
        .unwrap();
        let list = messages(&result);
        assert_eq!(list.len(), 2);
        let content = blocks(&list[1]);
        assert_eq!(content.len(), 2);
        assert_eq!(content[0]["type"], json!("tool_result"));
        assert_eq!(content[1]["type"], json!("text"));
    }

    /// 空串 / 纯空白文本块丢弃并记诊断；其余内容照常。
    #[test]
    fn blank_text_blocks_are_dropped_with_a_diagnostic() {
        let result = convert(json!({
            "model": "m",
            "input": [{"role": "user", "content": [
                {"type": "input_text", "text": ""},
                {"type": "input_text", "text": "  \t"},
                {"type": "input_text", "text": "hi"}
            ]}]
        }))
        .unwrap();
        let content = blocks(&messages(&result)[0]);
        assert_eq!(content.len(), 1);
        assert_eq!(content[0]["text"], json!("hi"));
        assert_eq!(count(&result, DIAG_EMPTY_TEXT_BLOCK_DROPPED), 2);
    }

    /// 文本类型的内容块缺 `text` 字段：丢弃并记诊断（不编造空文本）。
    #[test]
    fn text_part_without_text_is_dropped_with_a_diagnostic() {
        let result = convert(json!({
            "model": "m",
            "input": [{"role": "user", "content": [
                {"type": "input_text"},
                {"type": "output_text", "text": "hi"}
            ]}]
        }))
        .unwrap();
        let content = blocks(&messages(&result)[0]);
        assert_eq!(content.len(), 1);
        assert_eq!(content[0]["text"], json!("hi"));
        assert_eq!(count(&result, DIAG_EMPTY_TEXT_BLOCK_DROPPED), 1);
    }

    /// 内容为空的消息整条丢弃并记诊断。
    #[test]
    fn message_without_content_is_dropped_whole() {
        let result = convert(json!({
            "model": "m",
            "input": [
                {"role": "user", "content": "   "},
                {"role": "assistant", "content": "ok"}
            ]
        }))
        .unwrap();
        let list = messages(&result);
        assert_eq!(list.len(), 1);
        assert_eq!(list[0]["role"], json!("assistant"));
        assert!(codes(&result).contains(&DIAG_EMPTY_MESSAGE_DROPPED));
    }

    /// 一条可发消息都不剩 → 400（不把空对话发给上游）。
    #[test]
    fn input_that_leaves_no_message_is_rejected() {
        for body in [
            json!({"model": "m", "input": []}),
            json!({"model": "m", "input": "   "}),
            json!({"model": "m", "input": [{"role": "system", "content": "只有系统提示"}]}),
            json!({"model": "m", "input": [{"role": "user", "content": null}]}),
            json!({"model": "m"}),
        ] {
            let err = reject(body.clone());
            assert_eq!(err.error.status(), 400, "{body}");
            assert_eq!(err.diagnostics[0].code, DIAG_NO_CONVERSATION, "{body}");
        }
    }

    /// 未知 role / 未知输入项类型：转换层兜底 400（解析层已挡住，这里不 panic）。
    #[test]
    fn unsupported_role_and_item_type_are_rejected_without_panicking() {
        let err = reject(json!({"model": "m", "input": [{"role": "wizard", "content": "hi"}]}));
        assert_eq!(err.error.status(), 400);
        assert_eq!(err.diagnostics[0].code, DIAG_ROLE_UNSUPPORTED);

        let err = reject(json!({"model": "m", "input": [{"type": "brand_new"}]}));
        assert_eq!(err.error.status(), 400);
        assert_eq!(err.diagnostics[0].code, DIAG_UNKNOWN_ITEM_TYPE);

        let err = reject(json!({"input": "hi"}));
        assert_eq!(err.error.status(), 400);
    }

    /// 输入项自己的 `id` 与没建模的字段：记诊断，不静默丢。
    #[test]
    fn item_id_and_unknown_item_fields_are_diagnosed() {
        let result = convert(json!({
            "model": "m",
            "input": [{"role": "user", "content": "hi", "id": "msg_x", "future": "y"}]
        }))
        .unwrap();
        let list = codes(&result);
        assert!(list.contains(&DIAG_ITEM_ID_DROPPED), "{list:?}");
        assert!(list.contains(&DIAG_UNKNOWN_PARAMETER), "{list:?}");
        // 客户端写的字段名不进诊断路径
        for diagnostic in &result.diagnostics {
            assert!(!diagnostic.path.contains("future"), "{}", diagnostic.path);
            assert!(
                diagnostic.path.starts_with("input[0]"),
                "{}",
                diagnostic.path
            );
        }
    }

    /// 客户端自己写的字段名（哪怕长得像密钥、或有 4 KB 长）**永远不进诊断路径**。
    #[test]
    fn client_authored_field_names_never_reach_diagnostic_paths() {
        let secret_key = "sk-upstream-0123456789abcdef";
        let huge_key = "k".repeat(4096);
        let mut item = json!({"role": "user", "content": "hi"});
        item[secret_key] = json!(1);
        item[huge_key.as_str()] = json!(2);
        let mut tool = json!({"type": "function", "name": "f"});
        tool[secret_key] = json!(3);

        let result = convert(json!({"model": "m", "input": [item], "tools": [tool]})).unwrap();
        assert_eq!(count(&result, DIAG_UNKNOWN_PARAMETER), 3);
        for diagnostic in &result.diagnostics {
            assert!(!diagnostic.path.contains(secret_key), "{}", diagnostic.path);
            assert!(diagnostic.path.len() < 64, "{}", diagnostic.path);
        }
    }

    /// 工具结果内容块里除 `type` / `text` 以外的字段：逐个记诊断，不静默丢。
    #[test]
    fn tool_output_extra_fields_are_diagnosed() {
        let result = convert(json!({
            "model": "m",
            "input": [{"type": "function_call_output", "call_id": "c", "output": [
                {"type": "output_text", "text": "a", "annotations": [], "logprobs": {}}
            ]}]
        }))
        .unwrap();
        let block = &blocks(&messages(&result)[0])[0];
        assert_eq!(block["content"], json!([{"type": "text", "text": "a"}]));
        assert_eq!(count(&result, DIAG_TOOL_OUTPUT_FIELD_DROPPED), 2);
        for diagnostic in &result.diagnostics {
            assert!(
                !diagnostic.path.contains("annotations"),
                "{}",
                diagnostic.path
            );
            assert!(!diagnostic.path.contains("logprobs"), "{}", diagnostic.path);
        }
    }

    /// `function_call` 的项 id 不进上游：`tool_use.id` 用 `call_id`。
    #[test]
    fn function_call_item_id_is_dropped_and_call_id_is_used() {
        let result = convert(json!({
            "model": "m",
            "input": [
                {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "f", "arguments": "{}"}
            ]
        }))
        .unwrap();
        let call = &blocks(&messages(&result)[0])[0];
        assert_eq!(call["id"], json!("call_1"));
        assert!(codes(&result).contains(&DIAG_ITEM_ID_DROPPED));
    }

    // ─── 工具调用与工具结果 ──────────────────────────────────────────────────

    /// 工具入参：空串按 `{}` 发并记诊断；非对象 JSON → 400。
    #[test]
    fn tool_arguments_rules() {
        let blank = convert(json!({
            "model": "m",
            "input": [{"type": "function_call", "call_id": "c", "name": "f", "arguments": "  "}]
        }))
        .unwrap();
        assert_eq!(blocks(&messages(&blank)[0])[0]["input"], json!({}));
        assert!(codes(&blank).contains(&DIAG_TOOL_ARGUMENTS_EMPTY));

        for arguments in ["not json", "[1,2]", "\"text\"", "7"] {
            let err = reject(json!({
                "model": "m",
                "input": [
                    {"type": "function_call", "call_id": "c", "name": "f", "arguments": arguments}
                ]
            }));
            assert_eq!(err.error.status(), 400, "{arguments}");
            assert_eq!(
                err.diagnostics[0].code, DIAG_TOOL_ARGUMENTS_INVALID,
                "{arguments}"
            );
        }
    }

    /// `function_call` 缺 `call_id` / 缺 `name` → 400。
    #[test]
    fn function_call_requires_call_id_and_name() {
        let err = reject(json!({
            "model": "m",
            "input": [{"type": "function_call", "name": "f", "arguments": "{}"}]
        }));
        assert_eq!(err.error.status(), 400);
        assert_eq!(err.diagnostics[0].code, DIAG_CALL_ID_MISSING);

        let err = reject(json!({
            "model": "m",
            "input": [{"type": "function_call", "call_id": "c", "arguments": "{}"}]
        }));
        assert_eq!(err.error.status(), 400);
        assert_eq!(err.diagnostics[0].code, DIAG_TOOL_NAME_MISSING);
    }

    /// `function_call_output`：缺 `call_id` → 400；内容形态逐种映射。
    #[test]
    fn function_call_output_content_shapes() {
        let err = reject(json!({
            "model": "m",
            "input": [{"type": "function_call_output", "output": "ok"}]
        }));
        assert_eq!(err.error.status(), 400);
        assert_eq!(err.diagnostics[0].code, DIAG_CALL_ID_MISSING);

        for (output, expected) in [
            (json!("sunny"), json!("sunny")),
            (
                json!([{"type": "output_text", "text": "a"}, {"type": "input_text", "text": "b"}]),
                json!([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]),
            ),
            (json!({"temp": 21}), json!("{\"temp\":21}")),
            (json!(7), json!("7")),
            (json!(null), json!("")),
        ] {
            let result = convert(json!({
                "model": "m",
                "input": [{"type": "function_call_output", "call_id": "c", "output": output}]
            }))
            .unwrap();
            let block = &blocks(&messages(&result)[0])[0];
            assert_eq!(block["type"], json!("tool_result"));
            assert_eq!(block["content"], expected);
        }

        // 缺 `output` → 空串
        let result = convert(json!({
            "model": "m",
            "input": [{"type": "function_call_output", "call_id": "c"}]
        }))
        .unwrap();
        assert_eq!(blocks(&messages(&result)[0])[0]["content"], json!(""));
    }

    // ─── 工具定义与 tool_choice ──────────────────────────────────────────────

    /// 扁平工具定义 → `tools[].input_schema`；`strict` 丢弃并记诊断。
    #[test]
    fn flat_tool_definitions_map_to_input_schema() {
        let result = convert(json!({
            "model": "m",
            "input": "hi",
            "tools": [{
                "type": "function",
                "name": "get_weather",
                "description": "查天气",
                "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
                "strict": true
            }]
        }))
        .unwrap();
        let tool = &result.body["tools"][0];
        assert_eq!(tool["name"], json!("get_weather"));
        assert_eq!(tool["description"], json!("查天气"));
        assert_eq!(tool["input_schema"]["type"], json!("object"));
        assert_eq!(
            tool["input_schema"]["properties"]["city"]["type"],
            json!("string")
        );
        assert!(codes(&result).contains(&DIAG_TOOL_STRICT_DROPPED));
    }

    /// `input_schema` 补齐：缺 `type` 补 `object`、缺 `properties` 补 `{}`；组合子原样透传并告警。
    #[test]
    fn input_schema_is_completed_and_composition_warns() {
        let result = convert(json!({
            "model": "m",
            "input": "hi",
            "tools": [
                {"type": "function", "name": "f"},
                {"type": "function", "name": "g", "parameters": {"oneOf": [{"type": "object"}]}}
            ]
        }))
        .unwrap();
        assert_eq!(
            result.body["tools"][0]["input_schema"],
            json!({"type": "object", "properties": {}})
        );
        assert!(codes(&result).contains(&DIAG_TOOL_SCHEMA_COMPLETED));
        assert!(result.body["tools"][1]["input_schema"]
            .get("oneOf")
            .is_some());
        assert!(codes(&result).contains(&DIAG_TOOL_SCHEMA_COMPOSITION));
    }

    /// 工具定义里没建模的字段：记诊断，不静默丢。
    #[test]
    fn unknown_tool_fields_are_diagnosed() {
        let result = convert(json!({
            "model": "m",
            "input": "hi",
            "tools": [{"type": "function", "name": "f", "future_field": 1}]
        }))
        .unwrap();
        assert!(codes(&result).contains(&DIAG_UNKNOWN_PARAMETER));
        for diagnostic in &result.diagnostics {
            assert!(
                !diagnostic.path.contains("future_field"),
                "{}",
                diagnostic.path
            );
        }
    }

    /// 工具类型不是 function / 工具缺 name：转换层兜底 400。
    #[test]
    fn non_function_or_nameless_tool_is_rejected() {
        let err = reject(json!({
            "model": "m",
            "input": "hi",
            "tools": [{"type": "web_search"}]
        }));
        assert_eq!(err.error.status(), 400);
        assert_eq!(err.diagnostics[0].code, DIAG_UNSUPPORTED_TOOL_TYPE);

        let err = reject(json!({
            "model": "m",
            "input": "hi",
            "tools": [{"type": "function"}]
        }));
        assert_eq!(err.error.status(), 400);
        assert_eq!(err.diagnostics[0].code, DIAG_TOOL_NAME_MISSING);
    }

    /// `tool_choice` 的四种支持形态。
    #[test]
    fn tool_choice_modes_are_mapped() {
        let tools = json!([{"type": "function", "name": "f", "parameters": {"type": "object"}}]);

        let auto =
            convert(json!({"model": "m", "input": "hi", "tools": tools, "tool_choice": "auto"}))
                .unwrap();
        assert_eq!(auto.body["tool_choice"], json!({"type": "auto"}));

        let required = convert(
            json!({"model": "m", "input": "hi", "tools": tools, "tool_choice": "required"}),
        )
        .unwrap();
        assert_eq!(required.body["tool_choice"], json!({"type": "any"}));

        let named = convert(json!({
            "model": "m",
            "input": "hi",
            "tools": tools,
            "tool_choice": {"type": "function", "name": "f"}
        }))
        .unwrap();
        assert_eq!(
            named.body["tool_choice"],
            json!({"type": "tool", "name": "f"})
        );
    }

    /// `tool_choice: "none"` 的两种情况：输入里没有工具调用 → 全不发；有工具调用 → 仍发 tools。
    #[test]
    fn tool_choice_none_has_two_cases() {
        let tools = json!([{"type": "function", "name": "f", "parameters": {"type": "object"}}]);

        let suppressed =
            convert(json!({"model": "m", "input": "hi", "tools": tools, "tool_choice": "none"}))
                .unwrap();
        assert!(suppressed.body.get("tools").is_none());
        assert!(suppressed.body.get("tool_choice").is_none());
        assert!(codes(&suppressed).contains(&DIAG_TOOL_CHOICE_NONE_SUPPRESSED));

        let kept = convert(json!({
            "model": "m",
            "input": [
                {"type": "function_call", "call_id": "c", "name": "f", "arguments": "{}"}
            ],
            "tools": tools,
            "tool_choice": "none"
        }))
        .unwrap();
        assert!(kept.body.get("tools").is_some());
        assert_eq!(kept.body["tool_choice"], json!({"type": "none"}));
        assert!(codes(&kept).contains(&DIAG_TOOL_CHOICE_NONE_KEPT));
    }

    /// 没有可用工具时：`auto` 丢掉并记诊断；`required` / 指定函数 → 400。
    #[test]
    fn tool_choice_without_tools() {
        for body in [
            json!({"model": "m", "input": "hi", "tool_choice": "auto"}),
            json!({"model": "m", "input": "hi", "tools": [], "tool_choice": "auto"}),
        ] {
            let result = convert(body.clone()).unwrap();
            assert!(result.body.get("tools").is_none(), "{body}");
            assert!(result.body.get("tool_choice").is_none(), "{body}");
            assert!(
                codes(&result).contains(&DIAG_TOOL_CHOICE_WITHOUT_TOOLS),
                "{body}"
            );
        }

        for body in [
            json!({"model": "m", "input": "hi", "tool_choice": "required"}),
            json!({"model": "m", "input": "hi", "tools": [], "tool_choice": "required"}),
            json!({"model": "m", "input": "hi", "tool_choice": {"type": "function", "name": "f"}}),
        ] {
            let err = reject(body.clone());
            assert_eq!(err.error.status(), 400, "{body}");
            assert_eq!(
                err.diagnostics[0].code, DIAG_TOOL_CHOICE_REQUIRES_TOOLS,
                "{body}"
            );
        }
    }

    /// 不支持的 `tool_choice`：未知模式字符串 / 非 function 的对象形态 / 缺 name。
    #[test]
    fn unsupported_tool_choice_is_rejected() {
        let tools = json!([{"type": "function", "name": "f", "parameters": {"type": "object"}}]);

        let err =
            reject(json!({"model": "m", "input": "hi", "tools": tools, "tool_choice": "banana"}));
        assert_eq!(err.error.status(), 400);
        assert_eq!(err.diagnostics[0].code, DIAG_TOOL_CHOICE_UNSUPPORTED);

        let err = reject(json!({
            "model": "m",
            "input": "hi",
            "tools": tools,
            "tool_choice": {"type": "custom", "name": "f"}
        }));
        assert_eq!(err.error.status(), 400);
        assert_eq!(err.diagnostics[0].code, DIAG_TOOL_CHOICE_UNSUPPORTED);

        let err = reject(json!({
            "model": "m",
            "input": "hi",
            "tools": tools,
            "tool_choice": {"type": "function"}
        }));
        assert_eq!(err.error.status(), 400);
        assert_eq!(err.diagnostics[0].code, DIAG_TOOL_NAME_MISSING);
    }

    // ─── 采样、长度、流式 ────────────────────────────────────────────────────

    /// `max_output_tokens` → `max_tokens`；缺失填既有配置默认值（不新增环境变量）。
    #[test]
    fn max_output_tokens_maps_to_max_tokens() {
        let default = convert(json!({"model": "m", "input": "hi"})).unwrap();
        assert_eq!(default.body["max_tokens"], json!(DEFAULT_CHAT_MAX_TOKENS));

        let explicit =
            convert(json!({"model": "m", "input": "hi", "max_output_tokens": 100})).unwrap();
        assert_eq!(explicit.body["max_tokens"], json!(100));
    }

    /// `temperature` / `top_p` 原样转发；越界只记诊断，不拒绝、不裁剪。
    #[test]
    fn sampling_parameters_are_forwarded_verbatim() {
        let ok = convert(json!({"model": "m", "input": "hi", "temperature": 0.3, "top_p": 0.9}))
            .unwrap();
        assert_eq!(ok.body["temperature"], json!(0.3));
        assert_eq!(ok.body["top_p"], json!(0.9));
        assert!(ok.diagnostics.is_empty());

        let out = convert(json!({"model": "m", "input": "hi", "temperature": 3.5, "top_p": 0.0}))
            .unwrap();
        assert_eq!(out.body["temperature"], json!(3.5));
        assert_eq!(out.body["top_p"], json!(0.0));
        assert!(codes(&out).contains(&DIAG_TEMPERATURE_OUT_OF_RANGE));
        assert!(codes(&out).contains(&DIAG_TOP_P_OUT_OF_RANGE));
    }

    /// `stream` 原样转发。
    #[test]
    fn stream_flag_is_forwarded() {
        let result = convert(json!({"model": "m", "input": "hi", "stream": true})).unwrap();
        assert_eq!(result.body["stream"], json!(true));
    }

    /// `reasoning.effort` 映射成 Anthropic 兼容的 `thinking` + `output_config`。
    #[test]
    fn reasoning_effort_maps_to_thinking_and_output_config() {
        let result = convert(json!({
            "model": "m",
            "input": "hi",
            "reasoning": {"effort": "medium"},
            "temperature": 0.5
        }))
        .unwrap();
        assert_eq!(result.body["thinking"], json!({"type": "enabled"}));
        assert_eq!(result.body["output_config"], json!({"effort": "high"}));
        assert_eq!(result.body["temperature"], json!(0.5));
        assert!(result.diagnostics.is_empty());
    }

    /// `reasoning.effort: "none"` 关闭思考；认不出的档位记诊断后忽略。
    #[test]
    fn reasoning_none_disables_and_unknown_effort_is_diagnosed() {
        let off = convert(json!({
            "model": "m",
            "input": "hi",
            "reasoning": {"effort": "none"}
        }))
        .unwrap();
        assert_eq!(off.body["thinking"], json!({"type": "disabled"}));
        assert!(off.body.get("output_config").is_none());

        let unknown = convert(json!({
            "model": "m",
            "input": "hi",
            "reasoning": {"effort": "turbo"}
        }))
        .unwrap();
        assert!(unknown.body.get("thinking").is_none());
        assert!(unknown.body.get("output_config").is_none());
        assert!(codes(&unknown).contains(&"reasoning_config_ignored"));
    }

    /// 请求体里只有 Anthropic Messages 的字段。
    #[test]
    fn upstream_body_only_has_anthropic_fields() {
        let result = convert(json!({
            "model": "m",
            "input": "hi",
            "stream": true,
            "instructions": "be brief",
            "metadata": {"k": "v"},
            "store": false
        }))
        .unwrap();
        for key in result.body.as_object().unwrap().keys() {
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
                    "thinking",
                    "output_config",
                    "tool_choice"
                ]
                .contains(&key.as_str()),
                "多出来的字段：{key}"
            );
        }
    }

    /// 出站头：只有四个，且**不含任何客户端头**（复用 chat 入口的那一份）。
    #[test]
    fn outbound_headers_are_exactly_the_minimal_set() {
        let headers = build_outbound_headers(&SecretString::from_str_for_test(
            "sk-upstream-0123456789abcdef",
        ));
        assert_eq!(headers.len(), 4);
        let names: Vec<&str> = headers.keys().map(|name| name.as_str()).collect();
        for required in [
            "content-type",
            "accept-encoding",
            "x-api-key",
            "anthropic-version",
        ] {
            assert!(names.contains(&required), "缺少 {required}: {names:?}");
        }
        for forbidden in [
            "authorization",
            "user-agent",
            "accept",
            "host",
            "content-length",
            "x-client-custom",
            "openai-organization",
            "x-stainless-lang",
        ] {
            assert!(!names.contains(&forbidden), "多出 {forbidden}: {names:?}");
        }
        assert_eq!(headers.get("content-type").unwrap(), "application/json");
        assert_eq!(headers.get("accept-encoding").unwrap(), "identity");
        assert_eq!(headers.get("anthropic-version").unwrap(), "2023-06-01");
        assert_eq!(
            headers.get("x-api-key").unwrap(),
            "sk-upstream-0123456789abcdef"
        );
    }
}
