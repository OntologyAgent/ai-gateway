//! Chat / Responses 两条转换入口共用的 Anthropic 侧请求积木。
//!
//! 两条入口的入口协议不同、入口侧映射各自演进，但目标形状同为 `wire::anthropic`
//! 的 `MessagesMessage` / `ContentBlock`，诊断口径也必须一致。这里只收口「行为必须
//! 完全一致、且只依赖共享上游类型与 `wire::diagnostics`」的小函数：消息合并、
//! 块排序、文本块构造与空白诊断、工具入参解析、schema 补齐、采样范围诊断。
//!
//! 边界：
//! - 不依赖 `chat::*` / `responses::*`；协议专属的解析、字段映射与错误构造仍在各自
//!   `convert` 模块；
//! - 文本块收集的输入类型分属两条协议，公共层只提供 `text_blocks_from_parts` 与
//!   `push_text_block`，各自保留薄适配（Rust 设计原则七：高内聚压过 DRY，
//!   不为镜像的入口协议抽公共基类）；
//! - 改动这里会同时影响两条入口。

use serde_json::{json, Map, Value};

use crate::wire::anthropic::{ContentBlock, MessagesMessage, OutputConfig, ThinkingSetting};
use crate::wire::diagnostics::{
    Diagnostic, DiagnosticLevel, DIAG_EMPTY_MESSAGE_DROPPED, DIAG_EMPTY_TEXT_BLOCK_DROPPED,
    DIAG_MESSAGES_MERGED, DIAG_TEMPERATURE_OUT_OF_RANGE, DIAG_TOOL_SCHEMA_COMPLETED,
    DIAG_TOOL_SCHEMA_COMPOSITION, DIAG_TOP_P_OUT_OF_RANGE,
};

/// 把客户端思考强度归一化成 DeepSeek Anthropic 兼容档位（`low` / `high` / `max`）。
///
/// 映射表对齐 DeepSeek 文档：minimal→low、medium/xhigh→high、ultra→max；
/// 不认识的返回 `None`（由调用方决定记诊断）。
pub(crate) fn normalize_reasoning_effort(raw: &str) -> Option<&'static str> {
    match raw.trim().to_ascii_lowercase().as_str() {
        "minimal" | "low" => Some("low"),
        "medium" | "high" | "xhigh" => Some("high"),
        "max" | "ultra" => Some("max"),
        _ => None,
    }
}

/// 组装上游 `thinking` 与 `output_config`：
/// - `enabled` 为 `Some(false)`：关闭思考，不发强度；
/// - `enabled` 为 `Some(true)` 或带合法强度：开启思考，带归一化强度；
/// - 两者都没有：不发（沿用模型默认）。
pub(crate) fn reasoning_controls(
    enabled: Option<bool>,
    effort: Option<&'static str>,
) -> (Option<ThinkingSetting>, Option<OutputConfig>) {
    if enabled == Some(false) {
        return (
            Some(ThinkingSetting {
                kind: "disabled".to_string(),
            }),
            None,
        );
    }
    if enabled == Some(true) || effort.is_some() {
        return (
            Some(ThinkingSetting {
                kind: "enabled".to_string(),
            }),
            effort.map(|value| OutputConfig {
                effort: value.to_string(),
            }),
        );
    }
    (None, None)
}

/// 追加一条上游消息；同角色的上一条还在就并进它的内容块。
pub(crate) fn push_message(
    messages: &mut Vec<MessagesMessage>,
    role: &str,
    blocks: Vec<ContentBlock>,
    path: &str,
    diagnostics: &mut Vec<Diagnostic>,
) {
    if blocks.is_empty() {
        diagnostics.push(Diagnostic::new(
            DIAG_EMPTY_MESSAGE_DROPPED,
            path,
            DiagnosticLevel::Warn,
        ));
        return;
    }
    if let Some(last) = messages.last_mut() {
        if last.role == role {
            diagnostics.push(Diagnostic::new(
                DIAG_MESSAGES_MERGED,
                path,
                DiagnosticLevel::Info,
            ));
            insert_blocks(last, blocks);
            return;
        }
    }
    let mut message = MessagesMessage {
        role: role.to_string(),
        content: Vec::new(),
    };
    insert_blocks(&mut message, blocks);
    messages.push(message);
}

/// 内容块插入规则：**tool_result 块排在最前**（文本块之前）。
///
/// 上游要求 tool_result 紧跟在带 tool_use 的 assistant 消息之后，放最前才不会错位。
fn insert_blocks(message: &mut MessagesMessage, blocks: Vec<ContentBlock>) {
    let (tool_results, rest): (Vec<ContentBlock>, Vec<ContentBlock>) = blocks
        .into_iter()
        .partition(|block| block.kind == "tool_result");
    if tool_results.is_empty() {
        message.content.extend(rest);
        return;
    }
    let insert_at = message
        .content
        .iter()
        .position(|block| block.kind != "tool_result")
        .unwrap_or(message.content.len());
    let mut content = Vec::with_capacity(message.content.len() + tool_results.len() + rest.len());
    content.extend_from_slice(&message.content[..insert_at]);
    content.extend(tool_results);
    content.extend_from_slice(&message.content[insert_at..]);
    content.extend(rest);
    message.content = content;
}

/// 文本块入列：空串 / 纯空白丢弃并记诊断。
pub(crate) fn push_text_block(
    out: &mut Vec<ContentBlock>,
    text: &str,
    path: &str,
    diagnostics: &mut Vec<Diagnostic>,
) {
    if text.trim().is_empty() {
        diagnostics.push(Diagnostic::new(
            DIAG_EMPTY_TEXT_BLOCK_DROPPED,
            path,
            DiagnosticLevel::Warn,
        ));
        return;
    }
    out.push(text_block(text));
}

/// 内容块数组 → 文本块：每段缺 `text` 或文本为空白时丢弃并记诊断。
///
/// 两条入口的文本块形状不同（`ChatContent::Parts` / `ItemContent::Parts`），
/// 所以只收口循环、路径与诊断口径；协议侧各自保留 `text_blocks` 适配函数。
pub(crate) fn text_blocks_from_parts<'a, I>(
    parts: I,
    path: &str,
    diagnostics: &mut Vec<Diagnostic>,
) -> Vec<ContentBlock>
where
    I: IntoIterator<Item = Option<&'a str>>,
{
    let mut out = Vec::new();
    for (index, text) in parts.into_iter().enumerate() {
        let part_path = format!("{path}.content[{index}]");
        match text {
            Some(text) => push_text_block(&mut out, text, &part_path, diagnostics),
            None => diagnostics.push(Diagnostic::new(
                DIAG_EMPTY_TEXT_BLOCK_DROPPED,
                part_path,
                DiagnosticLevel::Warn,
            )),
        }
    }
    out
}

/// 工具入参：字符串化 JSON → 对象。
///
/// 空串 / 全空白 → 空对象（工具无参数是常见合法情况，不拒绝）；非空但不是
/// 合法 JSON 对象 → `None`（调用方判 400）。
pub(crate) fn parse_tool_input(arguments: &str) -> Option<Value> {
    if arguments.trim().is_empty() {
        return Some(Value::Object(Map::new()));
    }
    let value: Value = serde_json::from_str(arguments).ok()?;
    if value.is_object() {
        Some(value)
    } else {
        None
    }
}

/// 一个空内容块（其余字段缺省）。
pub(crate) fn content_block(kind: &str) -> ContentBlock {
    ContentBlock {
        kind: kind.to_string(),
        text: None,
        id: None,
        name: None,
        input: None,
        tool_use_id: None,
        content: None,
        thinking: None,
        signature: None,
        unknown: Map::new(),
    }
}

/// 一个文本内容块。
fn text_block(text: &str) -> ContentBlock {
    let mut block = content_block("text");
    block.text = Some(text.to_string());
    block
}

/// 补齐 `input_schema`：缺 `type` 补 `object`、缺 `properties` 补 `{}`。
///
/// 顶层是 `oneOf` / `anyOf` / `allOf` 时**不展平**，原样透传并记一条 warning
/// （上游未必认这种组合子）。
pub(crate) fn complete_input_schema(
    parameters: Option<&Value>,
    path: &str,
    diagnostics: &mut Vec<Diagnostic>,
) -> Value {
    let mut schema = match parameters {
        Some(Value::Object(map)) => Value::Object(map.clone()),
        _ => Value::Object(Map::new()),
    };
    {
        let object = schema.as_object_mut().expect("刚构造的是对象");
        let had_type = object.contains_key("type");
        let had_properties = object.contains_key("properties");
        if !had_type {
            object.insert("type".to_string(), json!("object"));
        }
        if !had_properties {
            object.insert("properties".to_string(), json!({}));
        }
        if !had_type || !had_properties {
            diagnostics.push(Diagnostic::new(
                DIAG_TOOL_SCHEMA_COMPLETED,
                path,
                DiagnosticLevel::Info,
            ));
        }
        if object.contains_key("oneOf")
            || object.contains_key("anyOf")
            || object.contains_key("allOf")
        {
            diagnostics.push(Diagnostic::new(
                DIAG_TOOL_SCHEMA_COMPOSITION,
                path,
                DiagnosticLevel::Warn,
            ));
        }
    }
    schema
}

/// 采样参数越界只记诊断：**不拒绝、不裁剪**（上游是 Anthropic 兼容实现，没有模型能力表可查）。
///
/// 两条入口共用同一组诊断代码（`wire::diagnostics`），避免口径漂移。
pub(crate) fn check_sampling_ranges(
    temperature: Option<f64>,
    top_p: Option<f64>,
    diagnostics: &mut Vec<Diagnostic>,
) {
    if let Some(temperature) = temperature {
        if !(0.0..=2.0).contains(&temperature) {
            diagnostics.push(Diagnostic::new(
                DIAG_TEMPERATURE_OUT_OF_RANGE,
                "temperature",
                DiagnosticLevel::Warn,
            ));
        }
    }
    if let Some(top_p) = top_p {
        if !(top_p > 0.0 && top_p <= 1.0) {
            diagnostics.push(Diagnostic::new(
                DIAG_TOP_P_OUT_OF_RANGE,
                "top_p",
                DiagnosticLevel::Warn,
            ));
        }
    }
}
