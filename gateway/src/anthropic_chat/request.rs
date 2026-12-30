//! Anthropic Messages 请求 → OpenAI Chat Completions 请求。
//!
//! 纯函数：不碰 HTTP、不读全局状态。入口是 `to_chat_request(&Value)`，失败只返回
//! 400 级别的原因（缺 `model` / `messages` 不是数组），内容块层面的不识别一律
//! 「丢弃 + 诊断」，不拒绝整条请求——直通面仍然优先，转换面只负责尽力而为。
//!
//! 口径：
//! - `system`（字符串或文本块数组）→ 首条 `role: "system"` 消息；
//! - `tool_use` → assistant 的 `tool_calls`（arguments 序列化成 JSON 字符串）；
//! - `tool_result` → `role: "tool"` 消息（紧跟在当前 user 消息之前）；
//! - 成对的 `mcp_tool_use` / `mcp_tool_result` → 同上标准工具调用与工具结果（结果只保留
//!   文本，配对优先同一条 assistant 消息，兼容紧邻下一条 user 消息）；`mcp_tool_listing`、
//!   顶层 `mcp_servers`、`tools` 中的 `mcp_toolset` 与其余残缺/孤立 MCP 块丢弃 + 诊断；
//! - `image`（base64 / url）→ OpenAI 的 `image_url` 内容块；
//! - `tools` → OpenAI function 工具定义；`tool_choice` 四种取值一一映射；
//! - `thinking` / `output_config` / 其它 Anthropic 专有字段 → 丢弃 + 诊断。
//!
//! 诊断只记字段路径，不记字段值（与 wire/diagnostics.rs 的零泄露约束一致）。

use std::collections::{HashMap, HashSet};

use serde_json::{json, Map, Value};

use crate::wire::diagnostics::{Diagnostic, DiagnosticLevel};

/// 顶层字段没有 OpenAI 对应，被丢弃。
pub const DIAG_UNSUPPORTED_FIELD: &str = "anthropic_field_unsupported";
/// 内容块类型没有 OpenAI 对应，被丢弃。
pub const DIAG_BLOCK_IGNORED: &str = "anthropic_block_ignored";
/// 思考内容没有 OpenAI 对应，被丢弃。
pub const DIAG_THINKING_DROPPED: &str = "thinking_dropped";
/// `tool_use` 缺 id / name。
pub const DIAG_TOOL_USE_INCOMPLETE: &str = "tool_use_incomplete";
/// `tool_result` 缺 `tool_use_id`。
pub const DIAG_TOOL_RESULT_INCOMPLETE: &str = "tool_result_incomplete";
/// 图片块缺 source 或类型不认识。
pub const DIAG_IMAGE_UNSUPPORTED: &str = "image_source_unsupported";
/// 消息角色不是 user / assistant。
pub const DIAG_ROLE_UNSUPPORTED: &str = "message_role_unsupported";
/// 空 user / assistant 消息被丢弃。
pub const DIAG_EMPTY_MESSAGE_DROPPED: &str = "empty_message_dropped";
/// 不认识的 `tool_choice`。
pub const DIAG_TOOL_CHOICE_UNSUPPORTED: &str = "tool_choice_unsupported";
/// 工具定义缺 name。
pub const DIAG_TOOL_DEF_INCOMPLETE: &str = "tool_definition_incomplete";

/// 转换结果：OpenAI Chat Completions 请求体 + 转换期诊断。
#[derive(Debug, Clone, PartialEq)]
pub struct UpstreamRequest {
    pub body: Value,
    pub diagnostics: Vec<Diagnostic>,
}

/// 转换失败：给客户端的 400 原因（稳定英文文案）+ 诊断。
#[derive(Debug, Clone, PartialEq)]
pub struct ConversionError {
    pub message: &'static str,
    pub diagnostics: Vec<Diagnostic>,
}

impl ConversionError {
    fn new(message: &'static str) -> Self {
        Self {
            message,
            diagnostics: Vec::new(),
        }
    }
}

fn note(diagnostics: &mut Vec<Diagnostic>, code: &'static str, path: impl Into<String>) {
    diagnostics.push(Diagnostic::new(code, path, DiagnosticLevel::Warn));
}

/// #349：桥接分支的请求转换上下文。已发现并映射好的 MCP 工具作为普通函数工具追加给上游；
/// 历史 MCP 块的名称映射复用 #350 的配对与改写规则，上下文只在此处携带权威映射。
#[derive(Debug, Clone, Default)]
pub struct BridgeContext {
    pub tools: Vec<BridgeTool>,
}

impl BridgeContext {
    /// 已启用工具的原 MCP 名称 → 上游函数名；不在表内即未启用或已从本次列表消失。
    fn mapped_upstream_name(&self, server_name: &str, tool_name: &str) -> Option<&str> {
        self.tools
            .iter()
            .find(|tool| tool.server_name == server_name && tool.tool_name == tool_name)
            .map(|tool| tool.upstream_name.as_str())
    }
}

/// 一个已启用并完成确定性命名映射的 MCP 工具。
#[derive(Debug, Clone)]
pub struct BridgeTool {
    pub upstream_name: String,
    pub server_name: String,
    pub tool_name: String,
    pub description: Option<String>,
    pub parameters: Value,
}

/// Anthropic Messages 请求体 → OpenAI Chat Completions 请求体。
pub fn to_chat_request(input: &Value) -> Result<UpstreamRequest, ConversionError> {
    to_chat_request_with_bridge(input, None)
}

/// 带桥接上下文的转换入口：普通非 MCP 工具按原顺序转换，桥接工具追加在后。
pub fn to_chat_request_with_bridge(
    input: &Value,
    bridge: Option<&BridgeContext>,
) -> Result<UpstreamRequest, ConversionError> {
    let Some(object) = input.as_object() else {
        return Err(ConversionError::new("request body must be a JSON object"));
    };
    let Some(model) = object.get("model").and_then(Value::as_str) else {
        return Err(ConversionError::new("model is required"));
    };
    let Some(messages) = object.get("messages").and_then(Value::as_array) else {
        return Err(ConversionError::new("messages must be an array"));
    };
    if messages.is_empty() {
        return Err(ConversionError::new("messages must not be empty"));
    }

    let mut diagnostics = Vec::new();
    let mut out_messages: Vec<Value> = Vec::new();
    let pairing = plan_mcp_pairs(messages);
    let bridge_history = bridge.map(|context| plan_bridge_history(messages, &pairing, context));

    if let Some(system) = object.get("system") {
        if let Some(text) = system_text(system, &mut diagnostics) {
            if !text.trim().is_empty() {
                out_messages.push(json!({"role": "system", "content": text}));
            }
        }
    }

    for (index, message) in messages.iter().enumerate() {
        let Some(message) = message.as_object() else {
            note(
                &mut diagnostics,
                DIAG_ROLE_UNSUPPORTED,
                format!("messages[{index}]"),
            );
            continue;
        };
        let Some(role) = message.get("role").and_then(Value::as_str) else {
            note(
                &mut diagnostics,
                DIAG_ROLE_UNSUPPORTED,
                format!("messages[{index}].role"),
            );
            continue;
        };
        let content = message.get("content");
        match role {
            "user" => convert_user_message(
                content,
                index,
                &pairing,
                bridge_history.as_ref(),
                &mut out_messages,
                &mut diagnostics,
            ),
            "assistant" => convert_assistant_message(
                content,
                index,
                &pairing,
                bridge_history.as_ref(),
                &mut out_messages,
                &mut diagnostics,
            ),
            _ => note(
                &mut diagnostics,
                DIAG_ROLE_UNSUPPORTED,
                format!("messages[{index}].role"),
            ),
        }
    }

    if out_messages
        .iter()
        .all(|m| m.get("role") == Some(&json!("system")))
    {
        return Err(ConversionError::new(
            "messages must contain at least one message",
        ));
    }

    let mut out = Map::new();
    out.insert("model".to_string(), json!(model));
    out.insert("messages".to_string(), Value::Array(out_messages));

    copy_number(object, "max_tokens", &mut out);
    copy_number(object, "temperature", &mut out);
    copy_number(object, "top_p", &mut out);

    if let Some(stops) = object.get("stop_sequences").and_then(Value::as_array) {
        let stops: Vec<Value> = stops
            .iter()
            .filter_map(|v| v.as_str().map(|s| json!(s)))
            .collect();
        if !stops.is_empty() {
            out.insert("stop".to_string(), Value::Array(stops));
        }
    }

    if let Some(stream) = object.get("stream").and_then(Value::as_bool) {
        out.insert("stream".to_string(), json!(stream));
        if stream {
            // 让 OpenAI 兼容上游在流末尾带 usage；不认识该字段的厂商一般会忽略。
            out.insert("stream_options".to_string(), json!({"include_usage": true}));
        }
    }

    convert_tools(object, &mut out, &mut diagnostics, bridge);
    convert_tool_choice(object, &mut out, &mut diagnostics);

    const HANDLED: &[&str] = &[
        "model",
        "messages",
        "system",
        "max_tokens",
        "temperature",
        "top_p",
        "stop_sequences",
        "stream",
        "tools",
        "tool_choice",
    ];
    for key in object.keys() {
        if HANDLED.contains(&key.as_str()) {
            continue;
        }
        let code = match key.as_str() {
            "thinking" | "output_config" => DIAG_THINKING_DROPPED,
            _ => DIAG_UNSUPPORTED_FIELD,
        };
        note(&mut diagnostics, code, key.clone());
    }

    Ok(UpstreamRequest {
        body: Value::Object(out),
        diagnostics,
    })
}

fn copy_number(source: &Map<String, Value>, key: &str, out: &mut Map<String, Value>) {
    if let Some(value) = source.get(key).filter(|value| value.is_number()) {
        out.insert(key.to_string(), value.clone());
    }
}

fn system_text(system: &Value, diagnostics: &mut Vec<Diagnostic>) -> Option<String> {
    match system {
        Value::String(text) => Some(text.clone()),
        Value::Array(blocks) => {
            let mut parts = Vec::new();
            for (index, block) in blocks.iter().enumerate() {
                if block.get("type").and_then(Value::as_str) == Some("text") {
                    if let Some(text) = block.get("text").and_then(Value::as_str) {
                        parts.push(text.to_string());
                    }
                } else {
                    note(diagnostics, DIAG_BLOCK_IGNORED, format!("system[{index}]"));
                }
            }
            Some(parts.join("\n"))
        }
        _ => {
            note(diagnostics, DIAG_UNSUPPORTED_FIELD, "system");
            None
        }
    }
}

/// MCP 历史块配对结果：只记录已配对的块坐标，改写阶段再决定输出或诊断。
#[derive(Default)]
struct McpPairing {
    paired_calls: HashSet<(usize, usize)>,
    paired_results: HashSet<(usize, usize)>,
}

struct McpCall<'a> {
    id: &'a str,
    name: &'a str,
    input: &'a Value,
}

fn valid_mcp_call(block: &Value) -> Option<McpCall<'_>> {
    let id = block
        .get("id")
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())?;
    let name = block
        .get("name")
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())?;
    let input = block.get("input").filter(|value| value.is_object())?;
    Some(McpCall { id, name, input })
}

fn valid_mcp_result(block: &Value) -> Option<&str> {
    let tool_use_id = block
        .get("tool_use_id")
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())?;
    let content = block.get("content")?;
    if content.is_string() || content.is_array() {
        Some(tool_use_id)
    } else {
        None
    }
}

/// 按整个 messages 数组预计算 MCP 调用与结果的配对：
/// 主口径为同一条 assistant 消息内排在调用之后的匹配结果，兼容口径为紧邻下一条
/// user 消息内的匹配结果；同一调用只认历史顺序第一条有效结果。
fn plan_mcp_pairs(messages: &[Value]) -> McpPairing {
    let mut pairing = McpPairing::default();
    let mut used_call_ids: HashSet<String> = HashSet::new();
    for (index, message) in messages.iter().enumerate() {
        let Some(object) = message.as_object() else {
            continue;
        };
        if object.get("role").and_then(Value::as_str) != Some("assistant") {
            continue;
        }
        let Some(blocks) = object.get("content").and_then(Value::as_array) else {
            continue;
        };
        let mut pending: Vec<(usize, String)> = Vec::new();
        for (block_index, block) in blocks.iter().enumerate() {
            match block.get("type").and_then(Value::as_str) {
                Some("mcp_tool_use") => {
                    if let Some(call) = valid_mcp_call(block) {
                        let duplicate = used_call_ids.contains(call.id)
                            || pending.iter().any(|(_, id)| id == call.id);
                        if !duplicate {
                            pending.push((block_index, call.id.to_string()));
                        }
                    }
                }
                Some("mcp_tool_result") => {
                    let Some(result_id) = valid_mcp_result(block) else {
                        continue;
                    };
                    if let Some(pos) = pending.iter().position(|(_, id)| id == result_id) {
                        let (call_block_index, call_id) = pending.remove(pos);
                        pairing.paired_calls.insert((index, call_block_index));
                        pairing.paired_results.insert((index, block_index));
                        used_call_ids.insert(call_id);
                    }
                }
                _ => {}
            }
        }
        if pending.is_empty() {
            continue;
        }
        let Some(next) = messages.get(index + 1).and_then(Value::as_object) else {
            continue;
        };
        if next.get("role").and_then(Value::as_str) != Some("user") {
            continue;
        }
        let Some(next_blocks) = next.get("content").and_then(Value::as_array) else {
            continue;
        };
        for (block_index, block) in next_blocks.iter().enumerate() {
            if block.get("type").and_then(Value::as_str) != Some("mcp_tool_result") {
                continue;
            }
            let Some(result_id) = valid_mcp_result(block) else {
                continue;
            };
            if let Some(pos) = pending.iter().position(|(_, id)| id == result_id) {
                let (call_block_index, call_id) = pending.remove(pos);
                pairing.paired_calls.insert((index, call_block_index));
                pairing.paired_results.insert((index + 1, block_index));
                used_call_ids.insert(call_id);
            }
        }
    }
    pairing
}

/// 桥接分支的历史 MCP 块处理结果：已配对调用映射出的上游函数名与可保留的调用编号。
#[derive(Default)]
struct BridgeHistory {
    call_names: HashMap<(usize, usize), String>,
    eligible_ids: HashSet<String>,
}

/// 按本次启用映射表解析已配对调用；`server_name` 缺失、服务器未声明、工具未启用或不在本次
/// `tools/list` 的调用不进表，其配对结果也因编号不在表内一起丢弃。
fn plan_bridge_history(
    messages: &[Value],
    pairing: &McpPairing,
    bridge: &BridgeContext,
) -> BridgeHistory {
    let mut history = BridgeHistory::default();
    for &(message_index, block_index) in &pairing.paired_calls {
        let Some(block) = messages
            .get(message_index)
            .and_then(|message| message.get("content"))
            .and_then(Value::as_array)
            .and_then(|blocks| blocks.get(block_index))
        else {
            continue;
        };
        let Some(call) = valid_mcp_call(block) else {
            continue;
        };
        let Some(server_name) = block.get("server_name").and_then(Value::as_str) else {
            continue;
        };
        let Some(upstream_name) = bridge.mapped_upstream_name(server_name, call.name) else {
            continue;
        };
        history
            .call_names
            .insert((message_index, block_index), upstream_name.to_string());
        history.eligible_ids.insert(call.id.to_string());
    }
    history
}

fn convert_user_message(
    content: Option<&Value>,
    index: usize,
    pairing: &McpPairing,
    bridge_history: Option<&BridgeHistory>,
    out: &mut Vec<Value>,
    diagnostics: &mut Vec<Diagnostic>,
) {
    let Some(content) = content else {
        note(
            diagnostics,
            DIAG_EMPTY_MESSAGE_DROPPED,
            format!("messages[{index}]"),
        );
        return;
    };
    match content {
        Value::String(text) => {
            if text.is_empty() {
                note(
                    diagnostics,
                    DIAG_EMPTY_MESSAGE_DROPPED,
                    format!("messages[{index}]"),
                );
            } else {
                out.push(json!({"role": "user", "content": text}));
            }
        }
        Value::Array(blocks) => {
            let mut parts: Vec<Value> = Vec::new();
            let mut has_media = false;
            let mut only_text = true;
            for (block_index, block) in blocks.iter().enumerate() {
                let path = format!("messages[{index}].content[{block_index}]");
                match block.get("type").and_then(Value::as_str) {
                    Some("text") => {
                        if let Some(text) = block.get("text").and_then(Value::as_str) {
                            if !text.is_empty() {
                                parts.push(json!({"type": "text", "text": text}));
                            }
                        }
                    }
                    Some("image") => {
                        if let Some(part) = image_part(block) {
                            has_media = true;
                            only_text = false;
                            parts.push(part);
                        } else {
                            note(diagnostics, DIAG_IMAGE_UNSUPPORTED, path);
                        }
                    }
                    Some("tool_result") => {
                        // 先把已经攒下的用户内容吐出去，再跟 tool 消息，顺序不丢。
                        flush_user_parts(&mut parts, only_text, out);
                        only_text = true;
                        let tool_use_id = block.get("tool_use_id").and_then(Value::as_str);
                        let Some(tool_use_id) = tool_use_id else {
                            note(diagnostics, DIAG_TOOL_RESULT_INCOMPLETE, path);
                            continue;
                        };
                        let text = block
                            .get("content")
                            .map(|value| flatten_tool_result(value, &path, diagnostics))
                            .unwrap_or_default();
                        out.push(json!({
                            "role": "tool",
                            "tool_call_id": tool_use_id,
                            "content": text,
                        }));
                    }
                    Some("mcp_tool_result") => {
                        if pairing.paired_results.contains(&(index, block_index)) {
                            let Some(tool_use_id) =
                                block.get("tool_use_id").and_then(Value::as_str)
                            else {
                                note(diagnostics, DIAG_TOOL_RESULT_INCOMPLETE, path);
                                continue;
                            };
                            if let Some(history) = bridge_history {
                                if !history.eligible_ids.contains(tool_use_id) {
                                    note(diagnostics, DIAG_BLOCK_IGNORED, path);
                                    continue;
                                }
                            }
                            flush_user_parts(&mut parts, only_text, out);
                            only_text = true;
                            let text = block
                                .get("content")
                                .map(|value| flatten_tool_result(value, &path, diagnostics))
                                .unwrap_or_default();
                            out.push(json!({
                                "role": "tool",
                                "tool_call_id": tool_use_id,
                                "content": text,
                            }));
                        } else if valid_mcp_result(block).is_some() {
                            note(diagnostics, DIAG_BLOCK_IGNORED, path);
                        } else {
                            note(diagnostics, DIAG_TOOL_RESULT_INCOMPLETE, path);
                        }
                    }
                    Some("mcp_tool_use") => {
                        let code = if valid_mcp_call(block).is_some() {
                            DIAG_BLOCK_IGNORED
                        } else {
                            DIAG_TOOL_USE_INCOMPLETE
                        };
                        note(diagnostics, code, path);
                    }
                    Some("mcp_tool_listing") => note(diagnostics, DIAG_BLOCK_IGNORED, path),
                    Some("thinking") | Some("redacted_thinking") => {
                        note(diagnostics, DIAG_THINKING_DROPPED, path);
                    }
                    _ => note(diagnostics, DIAG_BLOCK_IGNORED, path),
                }
            }
            flush_user_parts(&mut parts, only_text, out);
            if parts.is_empty() && has_media {
                // 理论上不可达（has_media 时 parts 非空）。
                note(
                    diagnostics,
                    DIAG_EMPTY_MESSAGE_DROPPED,
                    format!("messages[{index}]"),
                );
            }
        }
        _ => note(
            diagnostics,
            DIAG_EMPTY_MESSAGE_DROPPED,
            format!("messages[{index}]"),
        ),
    }
}

fn flush_user_parts(parts: &mut Vec<Value>, only_text: bool, out: &mut Vec<Value>) {
    if parts.is_empty() {
        return;
    }
    if only_text {
        let text = parts
            .iter()
            .filter_map(|p| p.get("text").and_then(Value::as_str))
            .collect::<Vec<_>>()
            .join("\n");
        out.push(json!({"role": "user", "content": text}));
    } else {
        out.push(json!({"role": "user", "content": Value::Array(std::mem::take(parts))}));
        return;
    }
    parts.clear();
}

fn convert_assistant_message(
    content: Option<&Value>,
    index: usize,
    pairing: &McpPairing,
    bridge_history: Option<&BridgeHistory>,
    out: &mut Vec<Value>,
    diagnostics: &mut Vec<Diagnostic>,
) {
    let Some(content) = content else {
        note(
            diagnostics,
            DIAG_EMPTY_MESSAGE_DROPPED,
            format!("messages[{index}]"),
        );
        return;
    };
    let mut text = String::new();
    let mut tool_calls: Vec<Value> = Vec::new();
    let mut emitted = false;
    match content {
        Value::String(value) => text.push_str(value),
        Value::Array(blocks) => {
            for (block_index, block) in blocks.iter().enumerate() {
                let path = format!("messages[{index}].content[{block_index}]");
                match block.get("type").and_then(Value::as_str) {
                    Some("text") => {
                        if let Some(value) = block.get("text").and_then(Value::as_str) {
                            text.push_str(value);
                        }
                    }
                    Some("tool_use") => {
                        let id = block.get("id").and_then(Value::as_str);
                        let name = block.get("name").and_then(Value::as_str);
                        match (id, name) {
                            (Some(id), Some(name)) => {
                                let arguments = block
                                    .get("input")
                                    .map(|input| {
                                        serde_json::to_string(input)
                                            .unwrap_or_else(|_| "{}".to_string())
                                    })
                                    .unwrap_or_else(|| "{}".to_string());
                                tool_calls.push(json!({
                                    "id": id,
                                    "type": "function",
                                    "function": {"name": name, "arguments": arguments},
                                }));
                            }
                            _ => note(diagnostics, DIAG_TOOL_USE_INCOMPLETE, path),
                        }
                    }
                    Some("mcp_tool_use") => {
                        if pairing.paired_calls.contains(&(index, block_index)) {
                            if let Some(call) = valid_mcp_call(block) {
                                let mapped_name = match bridge_history {
                                    Some(history) => history
                                        .call_names
                                        .get(&(index, block_index))
                                        .map(String::as_str),
                                    None => Some(call.name),
                                };
                                let Some(mapped_name) = mapped_name else {
                                    note(diagnostics, DIAG_BLOCK_IGNORED, path);
                                    continue;
                                };
                                let arguments = serde_json::to_string(call.input)
                                    .unwrap_or_else(|_| "{}".to_string());
                                tool_calls.push(json!({
                                    "id": call.id,
                                    "type": "function",
                                    "function": {"name": mapped_name, "arguments": arguments},
                                }));
                            }
                        } else {
                            let code = if valid_mcp_call(block).is_some() {
                                DIAG_BLOCK_IGNORED
                            } else {
                                DIAG_TOOL_USE_INCOMPLETE
                            };
                            note(diagnostics, code, path);
                        }
                    }
                    Some("mcp_tool_result") => {
                        let paired = pairing.paired_results.contains(&(index, block_index));
                        if paired {
                            let tool_use_id = block.get("tool_use_id").and_then(Value::as_str);
                            if let Some(tool_use_id) = tool_use_id {
                                if let Some(history) = bridge_history {
                                    if !history.eligible_ids.contains(tool_use_id) {
                                        note(diagnostics, DIAG_BLOCK_IGNORED, path);
                                        continue;
                                    }
                                }
                                // 结果块处拆段：先输出此前累积的文本与调用，再插工具消息。
                                flush_assistant_parts(&mut text, &mut tool_calls, out);
                                let result_text = block
                                    .get("content")
                                    .map(|value| flatten_tool_result(value, &path, diagnostics))
                                    .unwrap_or_default();
                                out.push(json!({
                                    "role": "tool",
                                    "tool_call_id": tool_use_id,
                                    "content": result_text,
                                }));
                                emitted = true;
                            } else {
                                note(diagnostics, DIAG_TOOL_RESULT_INCOMPLETE, path);
                            }
                        } else {
                            let code = if valid_mcp_result(block).is_some() {
                                DIAG_BLOCK_IGNORED
                            } else {
                                DIAG_TOOL_RESULT_INCOMPLETE
                            };
                            note(diagnostics, code, path);
                        }
                    }
                    Some("mcp_tool_listing") => {
                        note(diagnostics, DIAG_BLOCK_IGNORED, path);
                    }
                    Some("thinking") | Some("redacted_thinking") => {
                        note(diagnostics, DIAG_THINKING_DROPPED, path);
                    }
                    _ => note(diagnostics, DIAG_BLOCK_IGNORED, path),
                }
            }
        }
        _ => {
            note(
                diagnostics,
                DIAG_EMPTY_MESSAGE_DROPPED,
                format!("messages[{index}]"),
            );
            return;
        }
    }
    if !text.is_empty() || !tool_calls.is_empty() {
        flush_assistant_parts(&mut text, &mut tool_calls, out);
        emitted = true;
    }
    if !emitted {
        note(
            diagnostics,
            DIAG_EMPTY_MESSAGE_DROPPED,
            format!("messages[{index}]"),
        );
    }
}

/// 把累积的 assistant 文本与工具调用输出为一条消息；两者皆空时不输出。
fn flush_assistant_parts(text: &mut String, tool_calls: &mut Vec<Value>, out: &mut Vec<Value>) {
    if text.is_empty() && tool_calls.is_empty() {
        return;
    }
    let mut message = Map::new();
    message.insert("role".to_string(), json!("assistant"));
    if text.is_empty() {
        message.insert("content".to_string(), Value::Null);
    } else {
        message.insert("content".to_string(), json!(text.as_str()));
    }
    if !tool_calls.is_empty() {
        message.insert(
            "tool_calls".to_string(),
            Value::Array(std::mem::take(tool_calls)),
        );
    }
    out.push(Value::Object(message));
    text.clear();
}

fn image_part(block: &Value) -> Option<Value> {
    let source = block.get("source")?;
    let url = match source.get("type").and_then(Value::as_str)? {
        "base64" => {
            let media = source.get("media_type").and_then(Value::as_str)?;
            let data = source.get("data").and_then(Value::as_str)?;
            format!("data:{media};base64,{data}")
        }
        "url" => source.get("url").and_then(Value::as_str)?.to_string(),
        _ => return None,
    };
    Some(json!({"type": "image_url", "image_url": {"url": url}}))
}

fn flatten_tool_result(content: &Value, path: &str, diagnostics: &mut Vec<Diagnostic>) -> String {
    match content {
        Value::String(text) => text.clone(),
        Value::Array(blocks) => {
            let mut parts = Vec::new();
            for (index, block) in blocks.iter().enumerate() {
                if block.get("type").and_then(Value::as_str) == Some("text") {
                    if let Some(text) = block.get("text").and_then(Value::as_str) {
                        parts.push(text.to_string());
                    }
                } else {
                    note(
                        diagnostics,
                        DIAG_BLOCK_IGNORED,
                        format!("{path}.content[{index}]"),
                    );
                }
            }
            parts.join("\n")
        }
        Value::Null => String::new(),
        other => other.to_string(),
    }
}

fn convert_tools(
    object: &Map<String, Value>,
    out: &mut Map<String, Value>,
    diagnostics: &mut Vec<Diagnostic>,
    bridge: Option<&BridgeContext>,
) {
    let Some(tools) = object.get("tools").and_then(Value::as_array) else {
        return;
    };
    let mut converted = Vec::new();
    for (index, tool) in tools.iter().enumerate() {
        if tool.get("type").and_then(Value::as_str) == Some("mcp_toolset") {
            note(
                diagnostics,
                DIAG_UNSUPPORTED_FIELD,
                format!("tools[{index}]"),
            );
            continue;
        }
        let Some(name) = tool.get("name").and_then(Value::as_str) else {
            note(
                diagnostics,
                DIAG_TOOL_DEF_INCOMPLETE,
                format!("tools[{index}]"),
            );
            continue;
        };
        let mut function = Map::new();
        function.insert("name".to_string(), json!(name));
        if let Some(description) = tool.get("description").and_then(Value::as_str) {
            function.insert("description".to_string(), json!(description));
        }
        let parameters = tool
            .get("input_schema")
            .cloned()
            .unwrap_or_else(|| json!({"type": "object", "properties": {}}));
        function.insert("parameters".to_string(), parameters);
        converted.push(json!({"type": "function", "function": Value::Object(function)}));
    }
    if let Some(bridge) = bridge {
        for tool in &bridge.tools {
            let mut function = Map::new();
            function.insert("name".to_string(), json!(tool.upstream_name));
            if let Some(description) = &tool.description {
                function.insert("description".to_string(), json!(description));
            }
            function.insert("parameters".to_string(), tool.parameters.clone());
            converted.push(json!({"type": "function", "function": Value::Object(function)}));
        }
    }
    if !converted.is_empty() {
        out.insert("tools".to_string(), Value::Array(converted));
    }
}

fn convert_tool_choice(
    object: &Map<String, Value>,
    out: &mut Map<String, Value>,
    diagnostics: &mut Vec<Diagnostic>,
) {
    let Some(choice) = object.get("tool_choice") else {
        return;
    };
    let Some(kind) = choice.get("type").and_then(Value::as_str) else {
        note(diagnostics, DIAG_TOOL_CHOICE_UNSUPPORTED, "tool_choice");
        return;
    };
    let mapped = match kind {
        "auto" => json!("auto"),
        "any" => json!("required"),
        "none" => json!("none"),
        "tool" => match choice.get("name").and_then(Value::as_str) {
            Some(name) => json!({"type": "function", "function": {"name": name}}),
            None => {
                note(
                    diagnostics,
                    DIAG_TOOL_CHOICE_UNSUPPORTED,
                    "tool_choice.name",
                );
                return;
            }
        },
        _ => {
            note(diagnostics, DIAG_TOOL_CHOICE_UNSUPPORTED, "tool_choice");
            return;
        }
    };
    out.insert("tool_choice".to_string(), mapped);
}

#[cfg(test)]
mod tests {
    use super::*;

    fn converted(input: Value) -> UpstreamRequest {
        to_chat_request(&input).expect("合法 Anthropic 请求应能转换")
    }

    #[test]
    fn basic_text_and_system_are_mapped() {
        let got = converted(json!({
            "model": "glm-4.7-flash",
            "max_tokens": 128,
            "temperature": 0.3,
            "stop_sequences": ["END"],
            "system": "你是助手",
            "messages": [{"role": "user", "content": "你好"}]
        }));
        assert_eq!(got.body["model"], "glm-4.7-flash");
        assert_eq!(got.body["max_tokens"], 128);
        assert_eq!(got.body["temperature"], 0.3);
        assert_eq!(got.body["stop"], json!(["END"]));
        assert_eq!(
            got.body["messages"],
            json!([
                {"role": "system", "content": "你是助手"},
                {"role": "user", "content": "你好"}
            ])
        );
    }

    #[test]
    fn tool_use_and_tool_result_are_ordered() {
        let got = converted(json!({
            "model": "m",
            "max_tokens": 16,
            "messages": [
                {"role": "assistant", "content": [
                    {"type": "text", "text": "查一下"},
                    {"type": "tool_use", "id": "call_1", "name": "weather", "input": {"city": "北京"}}
                ]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "call_1", "content": "晴"},
                    {"type": "text", "text": "谢谢"}
                ]}
            ]
        }));
        let messages = got.body["messages"].as_array().unwrap();
        assert_eq!(messages[0]["role"], "assistant");
        assert_eq!(messages[0]["tool_calls"][0]["id"], "call_1");
        assert_eq!(
            messages[0]["tool_calls"][0]["function"]["arguments"],
            "{\"city\":\"北京\"}"
        );
        assert_eq!(messages[1]["role"], "tool");
        assert_eq!(messages[1]["tool_call_id"], "call_1");
        assert_eq!(messages[1]["content"], "晴");
        assert_eq!(messages[2], json!({"role": "user", "content": "谢谢"}));
    }

    #[test]
    fn tools_and_tool_choice_are_mapped() {
        let got = converted(json!({
            "model": "m",
            "max_tokens": 8,
            "tools": [{"name": "get", "description": "取数", "input_schema": {"type": "object"}}],
            "tool_choice": {"type": "tool", "name": "get"},
            "messages": [{"role": "user", "content": "x"}]
        }));
        assert_eq!(got.body["tools"][0]["type"], "function");
        assert_eq!(got.body["tools"][0]["function"]["name"], "get");
        assert_eq!(
            got.body["tool_choice"],
            json!({"type": "function", "function": {"name": "get"}})
        );
    }

    #[test]
    fn image_block_becomes_image_url() {
        let got = converted(json!({
            "model": "m",
            "max_tokens": 8,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "看图"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAA"}}
            ]}]
        }));
        let content = got.body["messages"][0]["content"].as_array().unwrap();
        assert_eq!(content[0]["text"], "看图");
        assert_eq!(content[1]["image_url"]["url"], "data:image/png;base64,AAA");
    }

    #[test]
    fn unsupported_anthropic_fields_are_dropped_with_diagnostics() {
        let got = converted(json!({
            "model": "m",
            "max_tokens": 8,
            "thinking": {"type": "enabled"},
            "metadata": {"user_id": "u"},
            "messages": [{"role": "user", "content": [
                {"type": "thinking", "thinking": "x"},
                {"type": "text", "text": "hi"}
            ]}]
        }));
        assert!(got.body.get("thinking").is_none());
        assert!(got.body.get("metadata").is_none());
        let codes: Vec<&str> = got.diagnostics.iter().map(|d| d.code).collect();
        assert!(codes.contains(&DIAG_THINKING_DROPPED));
        assert!(codes.contains(&DIAG_UNSUPPORTED_FIELD));
    }

    #[test]
    fn missing_model_or_messages_is_rejected() {
        assert!(to_chat_request(&json!({"messages": []})).is_err());
        assert!(to_chat_request(&json!({"model": "m"})).is_err());
        assert!(to_chat_request(&json!({"model": "m", "messages": []})).is_err());
    }
}
