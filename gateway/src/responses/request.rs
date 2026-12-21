//! 入口协议解析与校验：把 OpenAI Responses 请求体变成受控的 `ResponsesRequest`。
//!
//! 纯函数：吃 `Bytes`，吐 `ParsedRequest`（请求 + 诊断）或 `Rejected`（400 + 诊断）。
//! **不接触上游**——所有拒绝都在这一层做完（FR-014）。
//!
//! 拒绝口径（每条都有用例）：
//! - 请求体不是合法 JSON / 不是 JSON 对象 → 400；
//! - 缺 `model` / `model` 不是字符串 → 400；
//! - `instructions` 不是字符串 → 400；
//! - 托管能力字段（`previous_response_id` / `conversation` / `background: true` /
//!   `text.format` 非 `text` / `prompt`）→ 400（网关没有对应能力，静默忽略会让客户端以为生效）；
//! - 托管工具 / `custom` 工具 / 未知工具类型 → 400；
//! - `tool_choice` 的对象形态不是 `type: "function"` → 400；
//! - 输入项类型不支持（`reasoning` / `item_reference` / `custom_tool_call` /
//!   `custom_tool_call_output` / 未知类型）→ 400；
//! - 多模态内容块（`input_image` / `input_file` / `input_audio`）与未知内容块类型 → 400；
//! - 未知 `role` → 400；
//! - 缺 `input` → 400。
//!
//! 不拒绝、只记诊断：能安全忽略的字段（`metadata` / `store` / `include` / `truncation` /
//! `user` / `service_tier` / `prompt_cache_key` / `safety_identifier` / `top_logprobs` /
//! `parallel_tool_calls` / `reasoning`）与没建模的字段（`unknown_parameter`）。
//! **没有任何字段被静默丢弃**。
//!
//! 错误文案是固定字符串，**不回显请求内容**——serde 的错误信息里带原值，不能直接用。

use bytes::Bytes;
use serde_json::Value;

use crate::wire::diagnostics::{Diagnostic, DiagnosticLevel};
use crate::wire::error::GatewayError;

use super::diagnostics::{
    DIAG_BACKGROUND_REJECTED, DIAG_BODY_NOT_JSON, DIAG_BODY_NOT_OBJECT, DIAG_BODY_SCHEMA_MISMATCH,
    DIAG_CONVERSATION_REJECTED, DIAG_CUSTOM_TOOL_ITEM_REJECTED, DIAG_CUSTOM_TOOL_REJECTED,
    DIAG_HOSTED_TOOL_REJECTED, DIAG_INCLUDE_DROPPED, DIAG_INPUT_MISSING,
    DIAG_INSTRUCTIONS_UNSUPPORTED, DIAG_ITEM_REFERENCE_REJECTED, DIAG_METADATA_DROPPED,
    DIAG_MODEL_MISSING, DIAG_MODEL_NOT_STRING, DIAG_MULTIMODAL_REJECTED,
    DIAG_PARALLEL_TOOL_CALLS_DROPPED, DIAG_PREVIOUS_RESPONSE_ID_REJECTED,
    DIAG_PROMPT_CACHE_KEY_DROPPED, DIAG_PROMPT_REJECTED, DIAG_REASONING_CONFIG_IGNORED,
    DIAG_REASONING_ITEM_REJECTED, DIAG_ROLE_UNSUPPORTED, DIAG_SAFETY_IDENTIFIER_DROPPED,
    DIAG_SERVICE_TIER_DROPPED, DIAG_STORE_DROPPED, DIAG_TEXT_FORMAT_REJECTED,
    DIAG_TOOL_CHOICE_UNSUPPORTED, DIAG_TOOL_NAME_MISSING, DIAG_TOP_LOGPROBS_DROPPED,
    DIAG_TRUNCATION_DROPPED, DIAG_UNKNOWN_CONTENT_PART_TYPE, DIAG_UNKNOWN_ITEM_TYPE,
    DIAG_UNKNOWN_PARAMETER, DIAG_UNSUPPORTED_TOOL_TYPE, DIAG_USER_DROPPED,
};
use super::types::{InputItem, ItemContent, ResponsesInput, ResponsesRequest};

/// 入口侧支持的角色。其它角色一律 400（FR-014）。
const SUPPORTED_ROLES: [&str; 4] = ["system", "developer", "user", "assistant"];

/// 支持的文本内容块类型。其余一律 400（多模态 / 未知）。
const TEXT_PART_TYPES: [&str; 3] = ["input_text", "output_text", "text"];

/// 多模态内容块类型：v1 不做，一律 400（与 chat 入口同一条口径）。
const MULTIMODAL_PART_TYPES: [&str; 3] = ["input_image", "input_file", "input_audio"];

/// 已知的托管工具类型：网关没有对应能力，400。
const HOSTED_TOOL_TYPES: [&str; 6] = [
    "web_search",
    "file_search",
    "code_interpreter",
    "image_generation",
    "mcp",
    "tool_search",
];

/// 解析结果：受控请求 + 解析期诊断。
#[derive(Debug, Clone, PartialEq)]
pub struct ParsedRequest {
    /// 解析并校验通过的请求。
    pub request: ResponsesRequest,
    /// 解析期诊断（被忽略 / 被丢弃的字段）。
    pub diagnostics: Vec<Diagnostic>,
}

/// 解析期拒绝：给客户端的 400 + 伴随诊断。
///
/// 拒绝也要留诊断：客户端拿到 400 的同时，运维能看到一条稳定代码（FR-015）。
#[derive(Debug, Clone, PartialEq)]
pub struct Rejected {
    /// 给客户端的错误（400）。
    pub error: GatewayError,
    /// 伴随诊断。
    pub diagnostics: Vec<Diagnostic>,
}

impl Rejected {
    /// 构造一条拒绝：错误 + 一条诊断。
    fn reject(message: &str, code: &'static str, path: impl Into<String>) -> Self {
        Self {
            error: GatewayError::InvalidRequest(message.to_string()),
            diagnostics: vec![Diagnostic::new(code, path, DiagnosticLevel::Warn)],
        }
    }
}

/// 解析 + 校验 OpenAI Responses 请求。
///
/// 失败一律是 `GatewayError::InvalidRequest`（400）：不接触上游、不读全局状态。
pub fn parse(body: &Bytes) -> Result<ParsedRequest, Rejected> {
    let raw: Value = serde_json::from_slice(body).map_err(|_| {
        Rejected::reject("request body is not valid JSON", DIAG_BODY_NOT_JSON, "body")
    })?;
    if !raw.is_object() {
        return Err(Rejected::reject(
            "request body must be a JSON object",
            DIAG_BODY_NOT_OBJECT,
            "body",
        ));
    }
    // `model` 单独查：它有两种不同的拒绝原因，混进 serde 的通用错误里就分不清了。
    match raw.get("model") {
        None | Some(Value::Null) => {
            return Err(Rejected::reject(
                "model is required",
                DIAG_MODEL_MISSING,
                "model",
            ))
        }
        Some(Value::String(_)) => {}
        Some(_) => {
            return Err(Rejected::reject(
                "model must be a string",
                DIAG_MODEL_NOT_STRING,
                "model",
            ))
        }
    }
    // `tool_choice` 的形状单独查：对象形态里只有 `type: "function"` 是入口协议支持的，
    // 其它（`allowed_tools` / `custom` / 托管工具）上游没有对应表达。混进 serde 的通用
    // 错误里，客户端只会看到「请求体不匹配 schema」，不知道是哪个字段出的问题。
    if let Some(choice) = raw.get("tool_choice") {
        let supported = match choice {
            Value::Null | Value::String(_) => true,
            Value::Object(map) => match map.get("type") {
                None => true,
                Some(Value::String(kind)) => kind == "function",
                Some(_) => false,
            },
            _ => false,
        };
        if !supported {
            return Err(Rejected::reject(
                "unsupported tool_choice",
                DIAG_TOOL_CHOICE_UNSUPPORTED,
                "tool_choice",
            ));
        }
    }

    // serde 的错误信息里带原值，不能回显给客户端（零泄露）。
    let request: ResponsesRequest = serde_json::from_value(raw).map_err(|_| {
        Rejected::reject(
            "request body does not match the OpenAI responses schema",
            DIAG_BODY_SCHEMA_MISMATCH,
            "body",
        )
    })?;
    let mut diagnostics = Vec::new();
    validate(&request, &mut diagnostics)?;

    // 顶层：`ResponsesRequest` 没建模的字段全在 unknown 里，逐个产诊断
    //（闭环：保留未知字段就是为了产诊断）。
    //
    // 字段名是客户端写的，**不进诊断路径**（零泄露）：路径固定 `body`，
    // 有几个未知字段就产几条诊断。
    let mut top_level = Vec::new();
    for _ in request.unknown.keys() {
        top_level.push(Diagnostic::new(
            DIAG_UNKNOWN_PARAMETER,
            "body",
            DiagnosticLevel::Warn,
        ));
    }
    top_level.append(&mut diagnostics);
    Ok(ParsedRequest {
        request,
        diagnostics: top_level,
    })
}

/// 语义无法满足的请求一律 400（FR-014）；能安全忽略的字段只记诊断。
fn validate(request: &ResponsesRequest, diagnostics: &mut Vec<Diagnostic>) -> Result<(), Rejected> {
    reject_hosted_capabilities(request)?;
    collect_ignored_fields(request, diagnostics);
    validate_instructions(request)?;
    validate_tools(request)?;
    validate_input(request)
}

/// 托管能力字段：网关没有对应能力，静默忽略会让客户端以为生效 → 400。
fn reject_hosted_capabilities(request: &ResponsesRequest) -> Result<(), Rejected> {
    if request.previous_response_id.is_some() {
        return Err(Rejected::reject(
            "previous_response_id is not supported",
            DIAG_PREVIOUS_RESPONSE_ID_REJECTED,
            "previous_response_id",
        ));
    }
    if request.conversation.is_some() {
        return Err(Rejected::reject(
            "conversation is not supported",
            DIAG_CONVERSATION_REJECTED,
            "conversation",
        ));
    }
    if request.background == Some(true) {
        return Err(Rejected::reject(
            "background is not supported",
            DIAG_BACKGROUND_REJECTED,
            "background",
        ));
    }
    if request.prompt.is_some() {
        return Err(Rejected::reject(
            "prompt is not supported",
            DIAG_PROMPT_REJECTED,
            "prompt",
        ));
    }
    // `text.format.type == "text"` 是默认值，不拒绝；其它（`json_schema` / `json_object`）
    // 是结构化输出，上游无对应保证。
    if let Some(Value::Object(text)) = &request.text {
        if let Some(Value::Object(format)) = text.get("format") {
            let kind = format.get("type").and_then(Value::as_str);
            if kind != Some("text") {
                return Err(Rejected::reject(
                    "text.format is not supported",
                    DIAG_TEXT_FORMAT_REJECTED,
                    "text.format",
                ));
            }
        }
    }
    Ok(())
}

/// 能安全忽略的字段：丢掉不改变对话语义 → 记诊断，不拒绝。
fn collect_ignored_fields(request: &ResponsesRequest, diagnostics: &mut Vec<Diagnostic>) {
    let mut push = |present: bool, code: &'static str, path: &str| {
        if present {
            diagnostics.push(Diagnostic::new(code, path, DiagnosticLevel::Warn));
        }
    };
    let reasoning_mapped = request
        .reasoning
        .as_ref()
        .and_then(Value::as_object)
        .and_then(|object| object.get("effort"))
        .and_then(Value::as_str)
        .is_some_and(|effort| {
            effort.eq_ignore_ascii_case("none")
                || crate::convert_common::normalize_reasoning_effort(effort).is_some()
        });
    push(
        request.reasoning.is_some() && !reasoning_mapped,
        DIAG_REASONING_CONFIG_IGNORED,
        "reasoning",
    );
    push(
        request.parallel_tool_calls.is_some(),
        DIAG_PARALLEL_TOOL_CALLS_DROPPED,
        "parallel_tool_calls",
    );
    push(
        request.metadata.is_some(),
        DIAG_METADATA_DROPPED,
        "metadata",
    );
    push(request.store.is_some(), DIAG_STORE_DROPPED, "store");
    push(request.include.is_some(), DIAG_INCLUDE_DROPPED, "include");
    push(
        request.truncation.is_some(),
        DIAG_TRUNCATION_DROPPED,
        "truncation",
    );
    push(request.user.is_some(), DIAG_USER_DROPPED, "user");
    push(
        request.service_tier.is_some(),
        DIAG_SERVICE_TIER_DROPPED,
        "service_tier",
    );
    push(
        request.prompt_cache_key.is_some(),
        DIAG_PROMPT_CACHE_KEY_DROPPED,
        "prompt_cache_key",
    );
    push(
        request.safety_identifier.is_some(),
        DIAG_SAFETY_IDENTIFIER_DROPPED,
        "safety_identifier",
    );
    push(
        request.top_logprobs.is_some(),
        DIAG_TOP_LOGPROBS_DROPPED,
        "top_logprobs",
    );
    if let Some(object) = request.reasoning.as_ref().and_then(Value::as_object) {
        for key in object.keys() {
            if key != "effort" {
                diagnostics.push(Diagnostic::new(
                    DIAG_REASONING_CONFIG_IGNORED,
                    format!("reasoning.{key}"),
                    DiagnosticLevel::Warn,
                ));
            }
        }
    }
}

/// `instructions` 必须是字符串（v1 不接受数组形态）。
fn validate_instructions(request: &ResponsesRequest) -> Result<(), Rejected> {
    match &request.instructions {
        None | Some(Value::Null) | Some(Value::String(_)) => Ok(()),
        Some(_) => Err(Rejected::reject(
            "instructions must be a string",
            DIAG_INSTRUCTIONS_UNSUPPORTED,
            "instructions",
        )),
    }
}

/// 工具定义：只有 `type: "function"` 有上游对应。
fn validate_tools(request: &ResponsesRequest) -> Result<(), Rejected> {
    let Some(tools) = request.tools.as_ref() else {
        return Ok(());
    };
    for (index, tool) in tools.iter().enumerate() {
        let path = format!("tools[{index}].type");
        match tool.kind.as_str() {
            "function" => {
                if tool.name.as_deref().map(str::trim).unwrap_or("").is_empty() {
                    return Err(Rejected::reject(
                        "tool name is required",
                        DIAG_TOOL_NAME_MISSING,
                        format!("tools[{index}].name"),
                    ));
                }
            }
            "custom" => {
                return Err(Rejected::reject(
                    "custom tools are not supported",
                    DIAG_CUSTOM_TOOL_REJECTED,
                    path,
                ))
            }
            kind if HOSTED_TOOL_TYPES.contains(&kind) => {
                return Err(Rejected::reject(
                    "hosted tools are not supported",
                    DIAG_HOSTED_TOOL_REJECTED,
                    path,
                ))
            }
            _ => {
                return Err(Rejected::reject(
                    "unsupported tool type",
                    DIAG_UNSUPPORTED_TOOL_TYPE,
                    path,
                ))
            }
        }
    }
    Ok(())
}

/// `input` 的存在性、输入项类型、角色与内容块类型。
fn validate_input(request: &ResponsesRequest) -> Result<(), Rejected> {
    let Some(input) = request.input.as_ref() else {
        return Err(Rejected::reject(
            "input is required",
            DIAG_INPUT_MISSING,
            "input",
        ));
    };
    let ResponsesInput::Items(items) = input else {
        // 字符串形态没有可校验的结构；空串由转换层判 400。
        return Ok(());
    };
    for (index, item) in items.iter().enumerate() {
        let path = format!("input[{index}]");
        validate_item_kind(item, &path)?;
        if matches!(item.kind.as_deref(), None | Some("message")) {
            validate_role(item, &path)?;
            validate_content(item, &path)?;
        }
    }
    Ok(())
}

/// 输入项类型：不支持的形态一律 400。
fn validate_item_kind(item: &InputItem, path: &str) -> Result<(), Rejected> {
    match item.kind.as_deref() {
        // `message` 项允许省略 `type`。
        None | Some("message") | Some("function_call") | Some("function_call_output") => Ok(()),
        Some("reasoning") => Err(Rejected::reject(
            "reasoning input items are not supported",
            DIAG_REASONING_ITEM_REJECTED,
            format!("{path}.type"),
        )),
        Some("item_reference") => Err(Rejected::reject(
            "item_reference input items are not supported",
            DIAG_ITEM_REFERENCE_REJECTED,
            format!("{path}.type"),
        )),
        Some("custom_tool_call") | Some("custom_tool_call_output") => Err(Rejected::reject(
            "custom tool input items are not supported",
            DIAG_CUSTOM_TOOL_ITEM_REJECTED,
            format!("{path}.type"),
        )),
        Some(_) => Err(Rejected::reject(
            "unsupported input item type",
            DIAG_UNKNOWN_ITEM_TYPE,
            format!("{path}.type"),
        )),
    }
}

/// 角色：只有四个已知角色有上游对应。
fn validate_role(item: &InputItem, path: &str) -> Result<(), Rejected> {
    let role = item.role.as_deref().unwrap_or("");
    if SUPPORTED_ROLES.contains(&role) {
        return Ok(());
    }
    Err(Rejected::reject(
        "unsupported message role",
        DIAG_ROLE_UNSUPPORTED,
        format!("{path}.role"),
    ))
}

/// 内容块类型：文本放行；多模态与未知类型 400。
fn validate_content(item: &InputItem, path: &str) -> Result<(), Rejected> {
    let Some(ItemContent::Parts(parts)) = item.content.as_ref() else {
        return Ok(());
    };
    for (index, part) in parts.iter().enumerate() {
        let part_path = format!("{path}.content[{index}].type");
        if TEXT_PART_TYPES.contains(&part.kind.as_str()) {
            continue;
        }
        if MULTIMODAL_PART_TYPES.contains(&part.kind.as_str()) {
            return Err(Rejected::reject(
                "multimodal content is not supported",
                DIAG_MULTIMODAL_REJECTED,
                part_path,
            ));
        }
        return Err(Rejected::reject(
            "unsupported content part type",
            DIAG_UNKNOWN_CONTENT_PART_TYPE,
            part_path,
        ));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn json_bytes(value: Value) -> Bytes {
        Bytes::from(serde_json::to_vec(&value).unwrap())
    }

    fn parse_value(value: Value) -> Result<ParsedRequest, Rejected> {
        parse(&json_bytes(value))
    }

    fn codes(result: &ParsedRequest) -> Vec<&str> {
        result.diagnostics.iter().map(|d| d.code).collect()
    }

    /// 最小合法请求。
    #[test]
    fn minimal_request_parses() {
        let parsed = parse_value(json!({"model": "gpt-5", "input": "hi"})).unwrap();
        assert_eq!(parsed.request.model.as_deref(), Some("gpt-5"));
        assert_eq!(
            parsed.request.input,
            Some(ResponsesInput::Text("hi".to_string()))
        );
        assert!(parsed.diagnostics.is_empty());
    }

    /// 请求体不是合法 JSON / 不是对象 / 缺 model / model 不是字符串 / 不合 schema → 400，
    /// 各带自己的诊断码（不都塞进 `unknown_parameter`）。
    #[test]
    fn malformed_bodies_are_rejected_with_their_own_codes() {
        for (body, code) in [
            (Bytes::from_static(b"not json"), DIAG_BODY_NOT_JSON),
            (json_bytes(json!([1, 2, 3])), DIAG_BODY_NOT_OBJECT),
            (json_bytes(json!({"input": "hi"})), DIAG_MODEL_MISSING),
            (
                json_bytes(json!({"model": 7, "input": "hi"})),
                DIAG_MODEL_NOT_STRING,
            ),
            (
                json_bytes(json!({"model": "m", "input": "hi", "tools": "nope"})),
                DIAG_BODY_SCHEMA_MISMATCH,
            ),
        ] {
            let err = parse(&body).unwrap_err();
            assert_eq!(
                err.error.status(),
                400,
                "{:?}",
                String::from_utf8_lossy(&body)
            );
            assert_eq!(err.diagnostics[0].code, code);
        }
    }

    /// 未知字段的**名字**不进诊断路径（零泄露）：路径固定 `body`，个数靠条数体现。
    #[test]
    fn unknown_field_names_never_reach_diagnostic_paths() {
        let secret_key = "sk-upstream-0123456789abcdef";
        let huge_key = "k".repeat(4096);
        let mut body = json!({"model": "m", "input": "hi"});
        body[secret_key] = json!(1);
        body[huge_key.as_str()] = json!(2);

        let parsed = parse_value(body).unwrap();
        let unknown: Vec<&Diagnostic> = parsed
            .diagnostics
            .iter()
            .filter(|d| d.code == DIAG_UNKNOWN_PARAMETER)
            .collect();
        assert_eq!(unknown.len(), 2);
        for diagnostic in unknown {
            assert_eq!(diagnostic.path, "body");
            assert!(!diagnostic.path.contains(secret_key));
            assert!(diagnostic.path.len() < 64);
        }
    }

    /// 托管能力字段逐条 400，各带自己的诊断码。
    #[test]
    fn hosted_capability_fields_are_rejected_one_by_one() {
        for (body, code) in [
            (
                json!({"model": "m", "input": "hi", "previous_response_id": "resp_1"}),
                DIAG_PREVIOUS_RESPONSE_ID_REJECTED,
            ),
            (
                json!({"model": "m", "input": "hi", "conversation": {"id": "c1"}}),
                DIAG_CONVERSATION_REJECTED,
            ),
            (
                json!({"model": "m", "input": "hi", "background": true}),
                DIAG_BACKGROUND_REJECTED,
            ),
            (
                json!({"model": "m", "input": "hi", "prompt": {"id": "p1"}}),
                DIAG_PROMPT_REJECTED,
            ),
            (
                json!({"model": "m", "input": "hi", "text": {"format": {"type": "json_schema"}}}),
                DIAG_TEXT_FORMAT_REJECTED,
            ),
        ] {
            let err = parse_value(body.clone()).unwrap_err();
            assert_eq!(err.error.status(), 400, "{body}");
            assert_eq!(err.diagnostics[0].code, code, "{body}");
        }
    }

    /// `text.format.type == "text"` 是默认值，不拒绝。
    #[test]
    fn default_text_format_is_not_rejected() {
        let parsed = parse_value(json!({
            "model": "m",
            "input": "hi",
            "text": {"format": {"type": "text"}}
        }))
        .unwrap();
        assert!(parsed.request.text.is_some());
    }

    /// `background: false` 不拒绝（只有 true 是异步语义）。
    #[test]
    fn background_false_is_not_rejected() {
        assert!(parse_value(json!({"model": "m", "input": "hi", "background": false})).is_ok());
    }

    /// `instructions` 不是字符串 → 400。
    #[test]
    fn non_string_instructions_are_rejected() {
        let err =
            parse_value(json!({"model": "m", "input": "hi", "instructions": ["a"]})).unwrap_err();
        assert_eq!(err.error.status(), 400);
        assert_eq!(err.diagnostics[0].code, DIAG_INSTRUCTIONS_UNSUPPORTED);
    }

    /// 工具类型：function 放行；托管 / custom / 未知 400；function 缺 name 400。
    #[test]
    fn tool_types_are_validated() {
        let ok = parse_value(json!({
            "model": "m",
            "input": "hi",
            "tools": [{"type": "function", "name": "f", "parameters": {"type": "object"}}]
        }))
        .unwrap();
        assert_eq!(ok.request.tools.as_ref().unwrap().len(), 1);

        for (tool, code) in [
            (json!({"type": "web_search"}), DIAG_HOSTED_TOOL_REJECTED),
            (json!({"type": "mcp"}), DIAG_HOSTED_TOOL_REJECTED),
            (
                json!({"type": "custom", "name": "f"}),
                DIAG_CUSTOM_TOOL_REJECTED,
            ),
            (json!({"type": "brand_new"}), DIAG_UNSUPPORTED_TOOL_TYPE),
            (json!({"type": "function"}), DIAG_TOOL_NAME_MISSING),
        ] {
            let err = parse_value(json!({"model": "m", "input": "hi", "tools": [tool.clone()]}))
                .unwrap_err();
            assert_eq!(err.error.status(), 400, "{tool}");
            assert_eq!(err.diagnostics[0].code, code, "{tool}");
        }
    }

    /// `tool_choice` 的对象形态只有 `type: "function"` 支持。
    #[test]
    fn tool_choice_shape_is_validated() {
        assert!(parse_value(json!({"model": "m", "input": "hi", "tool_choice": "auto"})).is_ok());
        assert!(parse_value(
            json!({"model": "m", "input": "hi", "tool_choice": {"type": "function", "name": "f"}})
        )
        .is_ok());
        let err = parse_value(json!({
            "model": "m",
            "input": "hi",
            "tool_choice": {"type": "allowed_tools", "tools": []}
        }))
        .unwrap_err();
        assert_eq!(err.error.status(), 400);
        assert_eq!(err.diagnostics[0].code, DIAG_TOOL_CHOICE_UNSUPPORTED);
    }

    /// 输入项类型：不支持的形态逐条 400。
    #[test]
    fn unsupported_input_item_types_are_rejected() {
        for (item, code) in [
            (
                json!({"type": "reasoning", "summary": []}),
                DIAG_REASONING_ITEM_REJECTED,
            ),
            (
                json!({"type": "item_reference", "id": "x"}),
                DIAG_ITEM_REFERENCE_REJECTED,
            ),
            (
                json!({"type": "custom_tool_call", "call_id": "c", "name": "f", "input": "x"}),
                DIAG_CUSTOM_TOOL_ITEM_REJECTED,
            ),
            (
                json!({"type": "custom_tool_call_output", "call_id": "c", "output": "x"}),
                DIAG_CUSTOM_TOOL_ITEM_REJECTED,
            ),
            (json!({"type": "brand_new"}), DIAG_UNKNOWN_ITEM_TYPE),
        ] {
            let err = parse_value(json!({"model": "m", "input": [item.clone()]})).unwrap_err();
            assert_eq!(err.error.status(), 400, "{item}");
            assert_eq!(err.diagnostics[0].code, code, "{item}");
        }
    }

    /// 内容块：文本放行；多模态与未知 400。
    #[test]
    fn content_part_types_are_validated() {
        let ok = parse_value(json!({
            "model": "m",
            "input": [{"role": "user", "content": [
                {"type": "input_text", "text": "a"},
                {"type": "output_text", "text": "b"},
                {"type": "text", "text": "c"}
            ]}]
        }))
        .unwrap();
        assert!(ok.request.input.is_some());

        for (part, code) in [
            (
                json!({"type": "input_image", "image_url": "http://x/i.png"}),
                DIAG_MULTIMODAL_REJECTED,
            ),
            (
                json!({"type": "input_file", "file_id": "f"}),
                DIAG_MULTIMODAL_REJECTED,
            ),
            (
                json!({"type": "input_audio", "data": "x"}),
                DIAG_MULTIMODAL_REJECTED,
            ),
            (json!({"type": "brand_new"}), DIAG_UNKNOWN_CONTENT_PART_TYPE),
        ] {
            let err = parse_value(json!({
                "model": "m",
                "input": [{"role": "user", "content": [part.clone()]}]
            }))
            .unwrap_err();
            assert_eq!(err.error.status(), 400, "{part}");
            assert_eq!(err.diagnostics[0].code, code, "{part}");
        }
    }

    /// 未知 role → 400。
    #[test]
    fn unknown_role_is_rejected() {
        let err = parse_value(json!({
            "model": "m",
            "input": [{"role": "wizard", "content": "hi"}]
        }))
        .unwrap_err();
        assert_eq!(err.error.status(), 400);
        assert_eq!(err.diagnostics[0].code, DIAG_ROLE_UNSUPPORTED);
    }

    /// 缺 `input` → 400。
    #[test]
    fn missing_input_is_rejected() {
        let err = parse_value(json!({"model": "m"})).unwrap_err();
        assert_eq!(err.error.status(), 400);
        assert_eq!(err.diagnostics[0].code, DIAG_INPUT_MISSING);
    }

    /// 能安全忽略的字段逐条产诊断，不拒绝。
    #[test]
    fn ignorable_fields_produce_diagnostics_without_rejection() {
        let parsed = parse_value(json!({
            "model": "m",
            "input": "hi",
            "reasoning": {"effort": "turbo"},
            "parallel_tool_calls": true,
            "metadata": {"k": "v"},
            "store": false,
            "include": ["reasoning.encrypted_content"],
            "truncation": "auto",
            "user": "u-1",
            "service_tier": "auto",
            "prompt_cache_key": "k",
            "safety_identifier": "s",
            "top_logprobs": 3
        }))
        .unwrap();
        let codes = codes(&parsed);
        for expected in [
            DIAG_REASONING_CONFIG_IGNORED,
            DIAG_PARALLEL_TOOL_CALLS_DROPPED,
            DIAG_METADATA_DROPPED,
            DIAG_STORE_DROPPED,
            DIAG_INCLUDE_DROPPED,
            DIAG_TRUNCATION_DROPPED,
            DIAG_USER_DROPPED,
            DIAG_SERVICE_TIER_DROPPED,
            DIAG_PROMPT_CACHE_KEY_DROPPED,
            DIAG_SAFETY_IDENTIFIER_DROPPED,
            DIAG_TOP_LOGPROBS_DROPPED,
        ] {
            assert!(codes.contains(&expected), "缺少 {expected}: {codes:?}");
        }
    }

    /// `reasoning` 里只映射 `effort`；其它子字段（如 `summary`）记诊断，不静默丢。
    #[test]
    fn unsupported_reasoning_subfields_are_diagnosed() {
        let parsed = parse_value(json!({
            "model": "m",
            "input": "hi",
            "reasoning": {"effort": "high", "summary": "auto"}
        }))
        .unwrap();
        let diagnostics = parsed.diagnostics;
        assert!(
            diagnostics
                .iter()
                .any(|d| d.code == DIAG_REASONING_CONFIG_IGNORED && d.path == "reasoning.summary"),
            "{diagnostics:?}"
        );
        assert!(
            !diagnostics
                .iter()
                .any(|d| d.code == DIAG_REASONING_CONFIG_IGNORED && d.path == "reasoning"),
            "{diagnostics:?}"
        );
    }

    /// 没建模的顶层字段进 `unknown` 并产 `unknown_parameter` 诊断（不静默丢）。
    #[test]
    fn unknown_top_level_fields_are_diagnosed_not_dropped() {
        let parsed = parse_value(json!({
            "model": "m",
            "input": "hi",
            "future_field": {"a": 1}
        }))
        .unwrap();
        assert!(codes(&parsed).contains(&DIAG_UNKNOWN_PARAMETER));
        assert!(parsed.request.unknown.contains_key("future_field"));
    }
}
