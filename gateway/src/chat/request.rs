//! 入口协议解析与校验：把 OpenAI 请求体变成受控的 `ChatRequest`。
//!
//! 纯函数：吃 `Bytes`，吐 `ParsedRequest`（请求 + 诊断）或 `GatewayError`（400）。
//! **不接触上游**——所有拒绝都在这一层做完（FR-014 / spec 自定口径第 12 条）。
//!
//! 拒绝口径（每条都有用例）：
//! - 请求体不是合法 JSON → 400；
//! - 请求体不是 JSON 对象 → 400；
//! - 缺 `model` / `model` 不是字符串 → 400；
//! - `messages` 为空 → 400；
//! - `n != 1` → 400；
//! - 未知 `role` → 400；
//! - 多模态内容块 → 400；
//! - `tool_choice` 的对象形态不是 `type: "function"`（`allowed_tools` / `custom` 等）→ 400。
//!
//! 不拒绝、只记诊断：Anthropic 无对应字段的 OpenAI 参数（各自的诊断码）与没建模的
//! 字段（`unknown_parameter`）。**没有任何字段被静默丢弃**。
//!
//! 错误文案是固定字符串，**不回显请求内容**——serde 的错误信息里带原值，不能直接用。

use bytes::Bytes;
use serde_json::Value;

use super::types::{ChatContent, ChatRequest};
use crate::wire::diagnostics::{
    Diagnostic, DiagnosticLevel, DIAG_AUDIO_DROPPED, DIAG_FREQUENCY_PENALTY_DROPPED,
    DIAG_LOGIT_BIAS_DROPPED, DIAG_LOGPROBS_DROPPED, DIAG_METADATA_DROPPED, DIAG_MODALITIES_DROPPED,
    DIAG_PARALLEL_TOOL_CALLS_DROPPED, DIAG_PREDICTION_DROPPED, DIAG_PRESENCE_PENALTY_DROPPED,
    DIAG_RESPONSE_FORMAT_DROPPED, DIAG_SEED_DROPPED, DIAG_SERVICE_TIER_DROPPED, DIAG_STORE_DROPPED,
    DIAG_TOP_LOGPROBS_DROPPED, DIAG_UNKNOWN_PARAMETER, DIAG_USER_DROPPED,
};
use crate::wire::error::GatewayError;

/// 入口侧支持的角色。其它角色一律 400（FR-014）。
const SUPPORTED_ROLES: [&str; 5] = ["system", "developer", "user", "assistant", "tool"];

/// 已知但 Anthropic 不支持的顶层参数 → **各自的**诊断码。
///
/// 语义是「被丢弃」（客户端认识、网关也认识，但上游没有这个字段），不是「不认识」
/// （那是 `unknown_parameter`）。
///
/// `user` 是唯一例外：它被 `ChatRequest` 建模了，所以不在 `unknown` 里，由
/// `convert` 那侧记 `user_dropped`。
const DROPPED_PARAMETERS: [(&str, &str); 15] = [
    ("response_format", DIAG_RESPONSE_FORMAT_DROPPED),
    ("logprobs", DIAG_LOGPROBS_DROPPED),
    ("top_logprobs", DIAG_TOP_LOGPROBS_DROPPED),
    ("frequency_penalty", DIAG_FREQUENCY_PENALTY_DROPPED),
    ("presence_penalty", DIAG_PRESENCE_PENALTY_DROPPED),
    ("seed", DIAG_SEED_DROPPED),
    ("parallel_tool_calls", DIAG_PARALLEL_TOOL_CALLS_DROPPED),
    ("logit_bias", DIAG_LOGIT_BIAS_DROPPED),
    ("service_tier", DIAG_SERVICE_TIER_DROPPED),
    ("store", DIAG_STORE_DROPPED),
    ("metadata", DIAG_METADATA_DROPPED),
    ("user", DIAG_USER_DROPPED),
    ("modalities", DIAG_MODALITIES_DROPPED),
    ("audio", DIAG_AUDIO_DROPPED),
    ("prediction", DIAG_PREDICTION_DROPPED),
];

/// 解析结果：受控请求 + 解析期诊断。
#[derive(Debug, Clone, PartialEq)]
pub struct ParsedRequest {
    /// 解析并校验通过的请求。
    pub request: ChatRequest,
    /// 解析期诊断（被忽略 / 被丢弃的字段）。
    pub diagnostics: Vec<Diagnostic>,
}

/// 解析 + 校验 OpenAI Chat Completions 请求。
///
/// 失败一律是 `GatewayError::InvalidRequest`（400）：不接触上游、不读全局状态。
pub fn parse(body: &Bytes) -> Result<ParsedRequest, GatewayError> {
    let raw: Value = serde_json::from_slice(body)
        .map_err(|_| GatewayError::InvalidRequest("request body is not valid JSON".to_string()))?;
    if !raw.is_object() {
        return Err(GatewayError::InvalidRequest(
            "request body must be a JSON object".to_string(),
        ));
    }
    // model 单独查：它有两种不同的拒绝原因，混进 serde 的通用错误里就分不清了。
    match raw.get("model") {
        None | Some(Value::Null) => {
            return Err(GatewayError::InvalidRequest(
                "model is required".to_string(),
            ))
        }
        Some(Value::String(_)) => {}
        Some(_) => {
            return Err(GatewayError::InvalidRequest(
                "model must be a string".to_string(),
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
            return Err(GatewayError::InvalidRequest(
                "unsupported tool_choice".to_string(),
            ));
        }
    }
    // 嵌套层级的扫描只依赖原始 JSON：先做，免得为了扫描再克隆一份请求体。
    let mut diagnostics = Vec::new();
    scan_nested_unknown(&raw, &mut diagnostics);

    // serde 的错误信息里带原值，不能回显给客户端（零泄露）。
    let request: ChatRequest = serde_json::from_value(raw).map_err(|_| {
        GatewayError::InvalidRequest(
            "request body does not match the OpenAI chat completions schema".to_string(),
        )
    })?;
    validate(&request)?;

    // 顶层：ChatRequest 没建模的字段全在 unknown 里，逐个产诊断
    //（闭环：保留未知字段就是为了产诊断）。
    let mut top_level = Vec::new();
    for key in request.unknown.keys() {
        let code = dropped_parameter_code(key).unwrap_or(DIAG_UNKNOWN_PARAMETER);
        top_level.push(Diagnostic::new(code, key.clone(), DiagnosticLevel::Warn));
    }
    top_level.append(&mut diagnostics);
    Ok(ParsedRequest {
        request,
        diagnostics: top_level,
    })
}

/// 语义无法满足的请求一律 400（FR-014）。
fn validate(request: &ChatRequest) -> Result<(), GatewayError> {
    if request.messages.is_empty() {
        return Err(GatewayError::InvalidRequest(
            "messages must not be empty".to_string(),
        ));
    }
    if let Some(n) = request.n {
        if n != 1 {
            return Err(GatewayError::InvalidRequest("n must be 1".to_string()));
        }
    }
    for message in &request.messages {
        if !SUPPORTED_ROLES.contains(&message.role.as_str()) {
            return Err(GatewayError::InvalidRequest(
                "unsupported message role".to_string(),
            ));
        }
        if let Some(ChatContent::Parts(parts)) = &message.content {
            for part in parts {
                if part.kind != "text" {
                    return Err(GatewayError::InvalidRequest(
                        "multimodal content blocks are not supported".to_string(),
                    ));
                }
            }
        }
    }
    Ok(())
}

/// 已知但 Anthropic 不支持的顶层参数 → 各自的诊断码；不认识 → `None`。
fn dropped_parameter_code(name: &str) -> Option<&'static str> {
    DROPPED_PARAMETERS
        .iter()
        .find(|(key, _)| *key == name)
        .map(|(_, code)| *code)
}

/// 扫描嵌套层级里没建模的键。
///
/// `types.rs` 的 `FunctionDef` / `FunctionCall` / `ToolChoiceFunction` 没有未知字段
/// 容器，serde 会把多出来的键**直接丢掉**——只有拿原始 JSON 才看得见，所以这里扫一遍。
fn scan_nested_unknown(raw: &Value, diagnostics: &mut Vec<Diagnostic>) {
    if let Some(messages) = raw.get("messages").and_then(Value::as_array) {
        for (index, message) in messages.iter().enumerate() {
            let path = format!("messages[{index}]");
            scan_object(
                message,
                &["role", "content", "name", "tool_calls", "tool_call_id"],
                &path,
                diagnostics,
            );
            if let Some(parts) = message.get("content").and_then(Value::as_array) {
                for (index, part) in parts.iter().enumerate() {
                    scan_object(
                        part,
                        &["type", "text"],
                        &format!("{path}.content[{index}]"),
                        diagnostics,
                    );
                }
            }
            if let Some(calls) = message.get("tool_calls").and_then(Value::as_array) {
                for (index, call) in calls.iter().enumerate() {
                    let call_path = format!("{path}.tool_calls[{index}]");
                    scan_object(call, &["id", "type", "function"], &call_path, diagnostics);
                    if let Some(function) = call.get("function") {
                        scan_object(
                            function,
                            &["name", "arguments"],
                            &format!("{call_path}.function"),
                            diagnostics,
                        );
                    }
                }
            }
        }
    }
    if let Some(tools) = raw.get("tools").and_then(Value::as_array) {
        for (index, tool) in tools.iter().enumerate() {
            let path = format!("tools[{index}]");
            scan_object(tool, &["type", "function"], &path, diagnostics);
            if let Some(function) = tool.get("function") {
                scan_object(
                    function,
                    &["name", "description", "parameters", "strict"],
                    &format!("{path}.function"),
                    diagnostics,
                );
            }
        }
    }
    if let Some(choice) = raw.get("tool_choice") {
        scan_object(choice, &["type", "function"], "tool_choice", diagnostics);
        if let Some(function) = choice.get("function") {
            scan_object(function, &["name"], "tool_choice.function", diagnostics);
        }
    }
    if let Some(options) = raw.get("stream_options") {
        scan_object(options, &["include_usage"], "stream_options", diagnostics);
    }
    if let Some(thinking) = raw.get("thinking") {
        scan_object(thinking, &["type"], "thinking", diagnostics);
    }
}

/// 扫一层对象：键不在已知清单里 → 一条 `unknown_parameter` 诊断。
fn scan_object(value: &Value, known: &[&str], path: &str, diagnostics: &mut Vec<Diagnostic>) {
    let Some(object) = value.as_object() else {
        return;
    };
    for key in object.keys() {
        if !known.contains(&key.as_str()) {
            diagnostics.push(Diagnostic::new(
                DIAG_UNKNOWN_PARAMETER,
                format!("{path}.{key}"),
                DiagnosticLevel::Warn,
            ));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn parse_value(value: Value) -> Result<ParsedRequest, GatewayError> {
        parse(&Bytes::from(value.to_string()))
    }

    /// 一个最小可用请求：能解析，字段落在受控类型里。
    #[test]
    fn parses_a_minimal_request() {
        let parsed = parse_value(json!({
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "hi"}]
        }))
        .unwrap();
        assert_eq!(parsed.request.model.as_deref(), Some("gpt-4o-mini"));
        assert_eq!(parsed.request.messages.len(), 1);
        assert_eq!(parsed.request.messages[0].role, "user");
        assert!(parsed.diagnostics.is_empty());
    }

    /// 400 之一：请求体不是合法 JSON。
    #[test]
    fn rejects_invalid_json() {
        let err = parse(&Bytes::from_static(b"{not json")).unwrap_err();
        assert_eq!(err.status(), 400);
        assert_eq!(err.envelope().error.error_type, "invalid_request_error");
    }

    /// 400 之一：请求体不是 JSON 对象。
    #[test]
    fn rejects_non_object_body() {
        let err = parse_value(json!([1, 2, 3])).unwrap_err();
        assert_eq!(err.status(), 400);
    }

    /// 400 之一：缺 `model`。
    #[test]
    fn rejects_missing_model() {
        let err =
            parse_value(json!({"messages": [{"role": "user", "content": "hi"}]})).unwrap_err();
        assert_eq!(err.status(), 400);
    }

    /// 400 之一：`model` 不是字符串（与「缺 model」是两种原因）。
    #[test]
    fn rejects_non_string_model() {
        let err = parse_value(json!({
            "model": 42,
            "messages": [{"role": "user", "content": "hi"}]
        }))
        .unwrap_err();
        assert_eq!(err.status(), 400);
    }

    /// 400 之一：空 `messages`。
    #[test]
    fn rejects_empty_messages() {
        let err = parse_value(json!({"model": "m", "messages": []})).unwrap_err();
        assert_eq!(err.status(), 400);
    }

    /// 400 之一：`n != 1`。
    #[test]
    fn rejects_n_other_than_one() {
        let err = parse_value(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "n": 2
        }))
        .unwrap_err();
        assert_eq!(err.status(), 400);
    }

    /// 400 之一：未知 `role`。
    #[test]
    fn rejects_unknown_role() {
        let err = parse_value(json!({
            "model": "m",
            "messages": [{"role": "wizard", "content": "hi"}]
        }))
        .unwrap_err();
        assert_eq!(err.status(), 400);
    }

    /// 400 之一：多模态内容块。
    #[test]
    fn rejects_multimodal_content_block() {
        let err = parse_value(json!({
            "model": "m",
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": "看这张图"},
                    {"type": "image_url", "image_url": {"url": "http://example/i.png"}}
                ]
            }]
        }))
        .unwrap_err();
        assert_eq!(err.status(), 400);
    }

    /// `n == 1` 放行（不产诊断：与上游默认一致，不是损耗）。
    #[test]
    fn accepts_n_equal_to_one() {
        let parsed = parse_value(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "n": 1
        }))
        .unwrap();
        assert_eq!(parsed.request.n, Some(1));
        assert!(parsed.diagnostics.is_empty());
    }

    /// 已知但 Anthropic 不支持的顶层参数：各自的诊断码，一个字段一条。
    #[test]
    fn dropped_parameters_get_their_own_codes() {
        let parsed = parse_value(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "response_format": {"type": "json_object"},
            "seed": 42,
            "logprobs": true
        }))
        .unwrap();
        let codes: Vec<&str> = parsed.diagnostics.iter().map(|d| d.code).collect();
        assert!(codes.contains(&DIAG_RESPONSE_FORMAT_DROPPED));
        assert!(codes.contains(&DIAG_SEED_DROPPED));
        assert!(codes.contains(&DIAG_LOGPROBS_DROPPED));
        for diagnostic in &parsed.diagnostics {
            assert_eq!(diagnostic.level, DiagnosticLevel::Warn);
        }
    }

    /// 没建模的顶层字段：`unknown_parameter`，一个键一条。
    #[test]
    fn unknown_top_level_fields_produce_unknown_parameter() {
        let parsed = parse_value(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "brand_new_field": 1,
            "another_one": {"a": 2}
        }))
        .unwrap();
        let unknown: Vec<&Diagnostic> = parsed
            .diagnostics
            .iter()
            .filter(|d| d.code == DIAG_UNKNOWN_PARAMETER)
            .collect();
        assert_eq!(unknown.len(), 2);
        let paths: Vec<&str> = unknown.iter().map(|d| d.path.as_str()).collect();
        assert!(paths.contains(&"brand_new_field"));
        assert!(paths.contains(&"another_one"));
    }

    /// 嵌套层级里没建模的键也要有诊断（serde 会把它们直接丢掉，只有原始 JSON 看得见）。
    #[test]
    fn nested_unknown_fields_produce_diagnostics() {
        let parsed = parse_value(json!({
            "model": "m",
            "messages": [{
                "role": "assistant",
                "content": null,
                "tool_calls": [{
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "f", "arguments": "{}", "surprise": 1}
                }]
            }],
            "tools": [{
                "type": "function",
                "function": {"name": "f", "parameters": {"type": "object"}, "extra": 2}
            }]
        }))
        .unwrap();
        let paths: Vec<&str> = parsed.diagnostics.iter().map(|d| d.path.as_str()).collect();
        assert!(
            paths.contains(&"messages[0].tool_calls[0].function.surprise"),
            "{paths:?}"
        );
        assert!(paths.contains(&"tools[0].function.extra"), "{paths:?}");
    }

    /// 诊断里不得出现请求正文。
    #[test]
    fn diagnostics_never_carry_request_content() {
        let parsed = parse_value(json!({
            "model": "m",
            "messages": [{"role": "user", "content": "机密正文"}],
            "secret_field": "机密正文"
        }))
        .unwrap();
        for diagnostic in &parsed.diagnostics {
            assert!(!diagnostic.path.contains("机密正文"));
            assert!(!diagnostic.code.contains("机密正文"));
        }
    }

    /// `developer` 角色是已知角色（合并到顶层 system，不拒绝）。
    #[test]
    fn accepts_developer_role() {
        let parsed = parse_value(json!({
            "model": "m",
            "messages": [{"role": "developer", "content": "规则"}]
        }))
        .unwrap();
        assert_eq!(parsed.request.messages[0].role, "developer");
    }

    /// 对象形态的 `tool_choice` 只有 `type: "function"` 支持；其它形态 400 并点名
    /// `tool_choice`（不让客户端只看到笼统的 schema 错误）。
    #[test]
    fn unsupported_tool_choice_object_shapes_are_rejected() {
        for choice in [
            json!({"type": "allowed_tools", "allowed_tools": {"mode": "auto", "tools": []}}),
            json!({"type": "custom", "custom": {"name": "f"}}),
            json!({"type": 7}),
            json!(7),
            json!(["auto"]),
        ] {
            let err = parse_value(json!({
                "model": "m",
                "messages": [{"role": "user", "content": "hi"}],
                "tool_choice": choice
            }))
            .unwrap_err();
            assert_eq!(err.status(), 400);
            assert!(
                matches!(&err, GatewayError::InvalidRequest(message) if message == "unsupported tool_choice"),
                "{err:?}"
            );
        }
    }

    /// 字符串形态与 `type: "function"` 照常通过（取值本身由转换层校验）。
    #[test]
    fn function_and_string_tool_choice_shapes_pass() {
        for choice in [
            json!("auto"),
            json!({"type": "function", "function": {"name": "f"}}),
        ] {
            parse_value(json!({
                "model": "m",
                "messages": [{"role": "user", "content": "hi"}],
                "tool_choice": choice
            }))
            .unwrap();
        }
    }
}
