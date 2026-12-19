//! 转换诊断：Responses 入口的诊断代码 + 独立 JSON 日志行。
//!
//! 一条诊断 = 「这次转换丢了什么、改写了什么」的**可编程记录**（原则 19：损耗要显式，
//! 是数据不是日志字符串）。
//!
//! **类型复用 `chat::diagnostics`，落盘函数自己写**（C-010）：
//! `chat::diagnostics::emit` 把 `source_format` / `target_format` 写死在 tracing 字段里，
//! 那是 Chat Completions 入口的常量。Responses 入口需要 `openai.responses`，
//! 所以这里自己落盘——**复用 `Diagnostic` / `DiagnosticLevel` 两个类型，不复制类型**。
//! `chat::diagnostics` 一行不改。
//!
//! 不变量（NFR-005 零泄露 / FR-015）：
//! - 诊断**只含** `code` / `path` 与两端格式名；
//! - **不含**请求 / 响应正文、凭证、身份值——`path` 是字段路径，不是字段值；
//! - 落盘失败不影响响应：`emit` 不返回错误，也不 panic。

use crate::wire::diagnostics::{Diagnostic, DiagnosticLevel};

/// 入口侧格式名（诊断行里的「来源端」）。
pub const SOURCE_FORMAT: &str = "openai.responses";
/// 上游侧格式名（诊断行里的「目标端」）。
pub const TARGET_FORMAT: &str = "anthropic.messages";

// ─── 诊断代码 ────────────────────────────────────────────────────────────────
//
// 全部是 `&'static str` 常量：稳定、可 grep、不随文案变化。

/// 没建模的字段：客户端发来的字段本网关不认识。
///
/// **诊断路径里不放客户端写的字段名**（零泄露）：路径只留结构性部分
/// （`body` / `input[0]` / `tools[0]` / `input[0].output[0]`），
/// 有几个未知字段就产几条诊断——个数不丢，名字不进日志。
pub const DIAG_UNKNOWN_PARAMETER: &str = "unknown_parameter";

/// 模型名末尾的 `[1m]`（百万上下文）是客户端本地标记，转发前剥掉。
pub const DIAG_MODEL_SUFFIX_STRIPPED: &str = "model_suffix_stripped";

/// 请求体不是合法 JSON：400。
pub const DIAG_BODY_NOT_JSON: &str = "body_not_json";
/// 请求体不是 JSON 对象：400。
pub const DIAG_BODY_NOT_OBJECT: &str = "body_not_object";
/// 请求体不符合入口协议 schema：400。
pub const DIAG_BODY_SCHEMA_MISMATCH: &str = "body_schema_mismatch";
/// 缺 `model`：400。
pub const DIAG_MODEL_MISSING: &str = "model_missing";
/// `model` 不是字符串：400。
pub const DIAG_MODEL_NOT_STRING: &str = "model_not_string";
/// 缺 `input`：400。
pub const DIAG_INPUT_MISSING: &str = "input_missing";

// —— 400：语义无法满足（托管能力 / 形态不支持）——
/// `previous_response_id`：依赖托管状态，网关不做（C-012）。
pub const DIAG_PREVIOUS_RESPONSE_ID_REJECTED: &str = "previous_response_id_rejected";
/// `conversation`：依赖托管状态，网关不做。
pub const DIAG_CONVERSATION_REJECTED: &str = "conversation_rejected";
/// `background: true`：异步轮询语义无法满足。
pub const DIAG_BACKGROUND_REJECTED: &str = "background_rejected";
/// `text.format`：结构化输出，上游无对应保证。
pub const DIAG_TEXT_FORMAT_REJECTED: &str = "text_format_rejected";
/// `prompt`：提示模板引用，网关不认。
pub const DIAG_PROMPT_REJECTED: &str = "prompt_rejected";
/// 托管工具（web search / file search / code interpreter / image generation / MCP / tool search）。
pub const DIAG_HOSTED_TOOL_REJECTED: &str = "hosted_tool_rejected";
/// `custom` 类型工具：v1 不做。
pub const DIAG_CUSTOM_TOOL_REJECTED: &str = "custom_tool_rejected";
/// `item_reference` 输入项：依赖托管状态。
pub const DIAG_ITEM_REFERENCE_REJECTED: &str = "item_reference_rejected";
/// `reasoning` 输入项：v1 不做加密推理透传。
pub const DIAG_REASONING_ITEM_REJECTED: &str = "reasoning_item_rejected";
/// `custom_tool_call` / `custom_tool_call_output` 输入项：v1 不做。
pub const DIAG_CUSTOM_TOOL_ITEM_REJECTED: &str = "custom_tool_item_rejected";
/// 多模态内容块（`input_image` / `input_file` / `input_audio`）。
pub const DIAG_MULTIMODAL_REJECTED: &str = "multimodal_rejected";
/// 未知的输入项类型。
pub const DIAG_UNKNOWN_ITEM_TYPE: &str = "unknown_item_type";
/// 未知的内容块类型。
pub const DIAG_UNKNOWN_CONTENT_PART_TYPE: &str = "unknown_content_part_type";
/// 消息角色上游不支持：400。
pub const DIAG_ROLE_UNSUPPORTED: &str = "role_unsupported";
/// `instructions` 不是字符串。
pub const DIAG_INSTRUCTIONS_UNSUPPORTED: &str = "instructions_unsupported";
/// 工具入参不是合法 JSON 对象：400。
pub const DIAG_TOOL_ARGUMENTS_INVALID: &str = "tool_arguments_invalid";
/// 函数工具缺 `name`：400。
pub const DIAG_TOOL_NAME_MISSING: &str = "tool_name_missing";
/// 工具类型既不是 `function` 也不是已知的托管 / `custom` 类型：400。
pub const DIAG_UNSUPPORTED_TOOL_TYPE: &str = "unsupported_tool_type";
/// 工具调用 / 工具结果缺 `call_id`：400。
pub const DIAG_CALL_ID_MISSING: &str = "call_id_missing";
/// 转换后没有可发往上游的对话消息：400。
pub const DIAG_NO_CONVERSATION: &str = "no_conversation_messages";
/// `tool_choice` 的取值上游不支持：400。
pub const DIAG_TOOL_CHOICE_UNSUPPORTED: &str = "tool_choice_unsupported";
/// 有 `tool_choice` 但没有可用工具，且强制意图无法满足（`required` / 指定函数）：400。
pub const DIAG_TOOL_CHOICE_REQUIRES_TOOLS: &str = "tool_choice_requires_tools";

// —— 忽略并记诊断 ——
/// `reasoning` 请求侧配置：映射成 `thinking` 会改采样语义，不做。
pub const DIAG_REASONING_CONFIG_IGNORED: &str = "reasoning_config_ignored";
/// `parallel_tool_calls` 被丢弃。
pub const DIAG_PARALLEL_TOOL_CALLS_DROPPED: &str = "parallel_tool_calls_dropped";
/// `metadata` 被丢弃。
pub const DIAG_METADATA_DROPPED: &str = "metadata_dropped";
/// `store` 被丢弃（不做托管状态）。
pub const DIAG_STORE_DROPPED: &str = "store_dropped";
/// `include` 被丢弃。
pub const DIAG_INCLUDE_DROPPED: &str = "include_dropped";
/// `truncation` 被丢弃。
pub const DIAG_TRUNCATION_DROPPED: &str = "truncation_dropped";
/// `user` 被丢弃。
pub const DIAG_USER_DROPPED: &str = "user_dropped";
/// `service_tier` 被丢弃。
pub const DIAG_SERVICE_TIER_DROPPED: &str = "service_tier_dropped";
/// `prompt_cache_key` 被丢弃。
pub const DIAG_PROMPT_CACHE_KEY_DROPPED: &str = "prompt_cache_key_dropped";
/// `safety_identifier` 被丢弃。
pub const DIAG_SAFETY_IDENTIFIER_DROPPED: &str = "safety_identifier_dropped";
/// `top_logprobs` 被丢弃。
pub const DIAG_TOP_LOGPROBS_DROPPED: &str = "top_logprobs_dropped";
/// 客户端 query 被丢弃（只带字段路径 `query`，不带值）。
pub const DIAG_CLIENT_QUERY_DROPPED: &str = "client_query_dropped";

// —— 转换过程中的有损改写 ——
/// `instructions` 与 `system` / `developer` 消息合并进顶层 `system`。
pub const DIAG_SYSTEM_MERGED: &str = "system_merged";
/// 空串 / 纯空白的文本内容块被丢弃（上游不接受空文本块）。
pub const DIAG_EMPTY_TEXT_BLOCK_DROPPED: &str = "empty_text_block_dropped";
/// 输入项自己的 `id`（`fc_…` / `msg_…`）不进上游：上游用 `call_id` 配对工具调用。
pub const DIAG_ITEM_ID_DROPPED: &str = "item_id_dropped";
/// 工具结果内容块里除 `type` / `text` 以外的字段（如 `annotations`）不进上游。
pub const DIAG_TOOL_OUTPUT_FIELD_DROPPED: &str = "tool_output_field_dropped";
/// 工具定义的 `strict` 没有上游对应，被丢弃。
pub const DIAG_TOOL_STRICT_DROPPED: &str = "tool_strict_dropped";
/// 工具入参为空串，按 `{}` 发（无参数是常见合法情况）。
pub const DIAG_TOOL_ARGUMENTS_EMPTY: &str = "tool_arguments_empty";
/// `tool_choice: "none"` 且请求里没有工具调用：不发 `tools`、不发 `tool_choice`。
pub const DIAG_TOOL_CHOICE_NONE_SUPPRESSED: &str = "tool_choice_none_suppressed";
/// `tool_choice: "none"` 但请求里有工具调用：仍发 `tools`，`tool_choice` 发成 `{"type":"none"}`。
pub const DIAG_TOOL_CHOICE_NONE_KEPT: &str = "tool_choice_none_kept";
/// 有 `tool_choice` 但没有可用工具，且丢掉不损失语义（`auto`）：`tool_choice` 不发。
pub const DIAG_TOOL_CHOICE_WITHOUT_TOOLS: &str = "tool_choice_without_tools_ignored";
/// `redacted_thinking` 被丢弃（v1 不做加密推理透传）。
pub const DIAG_REDACTED_THINKING_DROPPED: &str = "redacted_thinking_dropped";
/// `signature_delta` 被忽略（不产事件）。
pub const DIAG_SIGNATURE_DELTA_IGNORED: &str = "signature_delta_ignored";
/// 上游 `stop_reason` 缺失（按 `completed` 处理）。
pub const DIAG_MISSING_STOP_REASON: &str = "missing_stop_reason";
/// 上游 `stop_reason` 不在映射表内（回退 `completed`）。
pub const DIAG_UNMAPPED_STOP_REASON: &str = "unmapped_stop_reason";
/// `tool_use.input` 缺失，`arguments` 按 `"{}"` 给。
pub const DIAG_TOOL_INPUT_MISSING: &str = "tool_input_missing";
/// 不认识的上游内容块类型被忽略。
pub const DIAG_UNKNOWN_CONTENT_BLOCK: &str = "unknown_content_block";

// —— 上游响应问题 ——
/// 上游 2xx 但响应体不是合法 Anthropic JSON：502。
pub const DIAG_UPSTREAM_NOT_ANTHROPIC: &str = "upstream_response_not_anthropic";
/// 上游 2xx 但缺必填字段：502（不编造）。
pub const DIAG_UPSTREAM_INCOMPLETE: &str = "upstream_response_incomplete";
/// 上游 3xx 不透传：502。
pub const DIAG_UPSTREAM_REDIRECT: &str = "upstream_redirect_not_followed";

// —— 流式 ——
/// 上游事件类型不认识（忽略，不阻塞后续）。
pub const DIAG_UNKNOWN_EVENT: &str = "unknown_event";
/// 上游 `message_start` 缺 message id。
pub const DIAG_MISSING_MESSAGE_ID: &str = "missing_message_id";
/// 上游 `tool_use` 缺 id。
pub const DIAG_MISSING_TOOL_CALL_ID: &str = "missing_tool_call_id";
/// 上游 `tool_use` 缺 name。
pub const DIAG_MISSING_TOOL_CALL_NAME: &str = "missing_tool_call_name";
/// 上游流没有 `message_delta` 就结束了。
pub const DIAG_MISSING_MESSAGE_DELTA: &str = "missing_message_delta";
/// 上游流中途断开（没有 `message_stop`）。
pub const DIAG_STREAM_TRUNCATED: &str = "stream_truncated";
/// 单个 SSE 事件超过上限。
pub const DIAG_EVENT_TOO_LARGE: &str = "event_too_large";
/// 上游流里出现 `error` 事件。
pub const DIAG_UPSTREAM_STREAM_ERROR: &str = "upstream_stream_error";

/// 输出一条诊断：独立 JSON 日志行 `conversion_diagnostics`。
///
/// 行的字段只有：`code` / `path` / 两端格式名，加上日志级别（= 诊断级别）。
/// **没有**正文、凭证、身份值——所以这行可以原样进日志。
///
/// 落盘失败不影响响应：这里不返回错误，也不 panic。
pub fn emit(diagnostic: &Diagnostic) {
    match diagnostic.level {
        DiagnosticLevel::Info => tracing::info!(
            code = diagnostic.code,
            path = %diagnostic.path,
            source_format = SOURCE_FORMAT,
            target_format = TARGET_FORMAT,
            "conversion_diagnostics"
        ),
        DiagnosticLevel::Warn => tracing::warn!(
            code = diagnostic.code,
            path = %diagnostic.path,
            source_format = SOURCE_FORMAT,
            target_format = TARGET_FORMAT,
            "conversion_diagnostics"
        ),
        DiagnosticLevel::Error => tracing::error!(
            code = diagnostic.code,
            path = %diagnostic.path,
            source_format = SOURCE_FORMAT,
            target_format = TARGET_FORMAT,
            "conversion_diagnostics"
        ),
    }
}

/// 输出一批诊断（每条一行）。
pub fn emit_all(diagnostics: &[Diagnostic]) {
    for diagnostic in diagnostics {
        emit(diagnostic);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::Value;
    use std::io::Write;
    use std::sync::{Arc, Mutex};

    /// 测试用的收集写入器：把日志行收进内存。
    #[derive(Clone)]
    struct Capture(Arc<Mutex<Vec<u8>>>);

    impl Write for Capture {
        fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
            self.0.lock().expect("capture lock").extend_from_slice(buf);
            Ok(buf.len())
        }

        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }

    /// 收集一段闭包里发出的日志行。
    fn capture(f: impl FnOnce()) -> Vec<Value> {
        let buffer = Arc::new(Mutex::new(Vec::new()));
        let sink = Capture(Arc::clone(&buffer));
        let subscriber = tracing_subscriber::fmt()
            .json()
            .with_ansi(false)
            .with_target(false)
            .with_current_span(false)
            .with_span_list(false)
            .with_writer(move || sink.clone())
            .finish();
        tracing::subscriber::with_default(subscriber, f);
        let bytes = buffer.lock().expect("capture lock").clone();
        String::from_utf8(bytes)
            .expect("日志是 UTF-8")
            .lines()
            .map(|line| serde_json::from_str::<Value>(line).expect("日志行是 JSON"))
            .collect()
    }

    /// 源格式必须能跟 Chat 入口区分开（C-010）。
    #[test]
    fn source_format_is_responses_not_chat() {
        assert_eq!(SOURCE_FORMAT, "openai.responses");
        assert_eq!(TARGET_FORMAT, "anthropic.messages");
        assert_ne!(SOURCE_FORMAT, crate::wire::diagnostics::SOURCE_FORMAT);
    }

    /// 日志行：独立一行，带 code / path / 级别与两端格式，**没有**正文与凭证。
    #[test]
    fn emits_one_json_line_per_diagnostic() {
        let lines = capture(|| {
            emit_all(&[
                Diagnostic::new(
                    DIAG_HOSTED_TOOL_REJECTED,
                    "tools[0].type",
                    DiagnosticLevel::Error,
                ),
                Diagnostic::new(DIAG_METADATA_DROPPED, "metadata", DiagnosticLevel::Warn),
            ]);
        });
        assert_eq!(lines.len(), 2);

        let first = &lines[0];
        assert_eq!(first["fields"]["code"], "hosted_tool_rejected");
        assert_eq!(first["fields"]["path"], "tools[0].type");
        assert_eq!(first["level"], "ERROR");
        assert_eq!(first["fields"]["source_format"], "openai.responses");
        assert_eq!(first["fields"]["target_format"], "anthropic.messages");
        assert_eq!(first["fields"]["message"], "conversion_diagnostics");

        let second = &lines[1];
        assert_eq!(second["fields"]["code"], "metadata_dropped");
        assert_eq!(second["level"], "WARN");
    }

    /// 日志行里不得出现请求正文 / 凭证 / 身份值——诊断只带字段路径。
    #[test]
    fn log_line_never_carries_payload_or_credentials() {
        let secret = "sk-upstream-0123456789abcdef";
        let lines = capture(|| {
            emit(&Diagnostic::new(
                DIAG_UNKNOWN_PARAMETER,
                "input[0].content",
                DiagnosticLevel::Warn,
            ));
        });
        let text = serde_json::to_string(&lines[0]).unwrap();
        assert!(!text.contains(secret), "{text}");
        assert!(!text.contains(r#"content":""#), "{text}");
        let object = lines[0].as_object().unwrap();
        for key in object.keys() {
            assert!(
                ["timestamp", "level", "fields"].contains(&key.as_str()),
                "多出来的字段：{key}"
            );
        }
        for key in lines[0]["fields"].as_object().unwrap().keys() {
            assert!(
                ["code", "path", "source_format", "target_format", "message"]
                    .contains(&key.as_str()),
                "多出来的字段：{key}"
            );
        }
    }

    /// 诊断代码是稳定字符串：改了文案不会改代码。
    #[test]
    fn diagnostic_codes_are_stable_strings() {
        assert_eq!(DIAG_HOSTED_TOOL_REJECTED, "hosted_tool_rejected");
        assert_eq!(
            DIAG_PREVIOUS_RESPONSE_ID_REJECTED,
            "previous_response_id_rejected"
        );
        assert_eq!(DIAG_MULTIMODAL_REJECTED, "multimodal_rejected");
        assert_eq!(DIAG_STREAM_TRUNCATED, "stream_truncated");
        assert_eq!(DIAG_NO_CONVERSATION, "no_conversation_messages");
    }
}
