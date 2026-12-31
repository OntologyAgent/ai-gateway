//! 转换诊断：类型 + 独立 JSON 日志行。
//!
//! 一条诊断 = 「这次转换丢了什么、改写了什么」的**可编程记录**（原则 19：损耗要显式，
//! 是数据不是日志字符串）。
//!
//! 不变量（NFR-005 零泄露 / FR-015）：
//! - 诊断**只含** `code` / `path` / `level` 与两端格式名；Chat 入口可另带 `request_id`
//!   （与响应头 `x-request-id` 同值，仅日志字段，不进 `Diagnostic` 数据）；
//! - **不含**请求 / 响应正文、凭证、身份值——`path` 是字段路径，不是字段值；
//! - 诊断落盘失败不影响响应：`emit` 不返回错误，也不 panic（写入器的错误由
//!   `tracing` 自己吞掉）。
//!
//! 日志行的形状由网关的 JSON 日志格式决定（与 `observe.rs` 的请求行同一套）：
//! 顶层是 `timestamp` / `level` / `fields`，本模块的字段装在 `fields` 里
//! （`code` / `path` / `source_format` / `target_format` / `message`）。
//!
//! 诊断级别即**日志级别**：`Info` → `tracing::info!`，`Warn` → `tracing::warn!`，
//! `Error` → `tracing::error!`。所以日志行里没有第二个 `level` 字段——JSON 行的
//! `level`（`INFO` / `WARN` / `ERROR`）就是诊断级别。

use serde::Serialize;

/// 入口侧格式名（诊断行里的「来源端」）。
pub const SOURCE_FORMAT: &str = "openai.chat_completions";
/// 上游侧格式名（诊断行里的「目标端」）。
pub const TARGET_FORMAT: &str = "anthropic.messages";

// ─── 诊断代码 ────────────────────────────────────────────────────────────────
//
// 全部是 `&'static str` 常量（与 `mapping.rs` 的诊断码同一套写法）：稳定、可 grep、
// 不随文案变化。

/// 未知参数：客户端发来的字段本网关不认识，也没建模。
pub const DIAG_UNKNOWN_PARAMETER: &str = "unknown_parameter";
/// `response_format` 被丢弃（Anthropic 没有对应字段）。
pub const DIAG_RESPONSE_FORMAT_DROPPED: &str = "response_format_dropped";
/// `logprobs` 被丢弃。
pub const DIAG_LOGPROBS_DROPPED: &str = "logprobs_dropped";
/// `top_logprobs` 被丢弃。
pub const DIAG_TOP_LOGPROBS_DROPPED: &str = "top_logprobs_dropped";
/// `frequency_penalty` 被丢弃。
pub const DIAG_FREQUENCY_PENALTY_DROPPED: &str = "frequency_penalty_dropped";
/// `presence_penalty` 被丢弃。
pub const DIAG_PRESENCE_PENALTY_DROPPED: &str = "presence_penalty_dropped";
/// `seed` 被丢弃。
pub const DIAG_SEED_DROPPED: &str = "seed_dropped";
/// `parallel_tool_calls` 被丢弃。
pub const DIAG_PARALLEL_TOOL_CALLS_DROPPED: &str = "parallel_tool_calls_dropped";
/// `logit_bias` 被丢弃。
pub const DIAG_LOGIT_BIAS_DROPPED: &str = "logit_bias_dropped";
/// `service_tier` 被丢弃。
pub const DIAG_SERVICE_TIER_DROPPED: &str = "service_tier_dropped";
/// `store` 被丢弃。
pub const DIAG_STORE_DROPPED: &str = "store_dropped";
/// `metadata` 被丢弃。
pub const DIAG_METADATA_DROPPED: &str = "metadata_dropped";
/// `user` 被丢弃（只做归属，不进上游）。
pub const DIAG_USER_DROPPED: &str = "user_dropped";
/// `modalities` 被丢弃。
pub const DIAG_MODALITIES_DROPPED: &str = "modalities_dropped";
/// `audio` 被丢弃。
pub const DIAG_AUDIO_DROPPED: &str = "audio_dropped";
/// `prediction` 被丢弃。
pub const DIAG_PREDICTION_DROPPED: &str = "prediction_dropped";
/// 思考/推理配置无法识别，忽略并记诊断（chat/responses 共用）。
pub const DIAG_REASONING_CONFIG_IGNORED: &str = "reasoning_config_ignored";
/// `stream_options` 不进上游请求体（响应侧消费 `include_usage`）。
pub const DIAG_STREAM_OPTIONS_NOT_FORWARDED: &str = "stream_options_not_forwarded";
/// 模型名末尾的 `[1m]`（百万上下文）是客户端本地标记，转发前剥掉。
pub const DIAG_MODEL_SUFFIX_STRIPPED: &str = "model_suffix_stripped";
/// `system` / `developer` 消息被合并进顶层 `system` 字段。
pub const DIAG_SYSTEM_MERGED: &str = "system_merged";
/// 连续同角色消息被合并成一条消息的多个内容块。
pub const DIAG_MESSAGES_MERGED: &str = "messages_merged";
/// 消息的 `name` 字段没有上游对应，被丢弃。
pub const DIAG_MESSAGE_NAME_DROPPED: &str = "message_name_dropped";
/// 非 `role: "tool"` 的消息上的 `tool_call_id` 没有上游对应，被丢弃。
pub const DIAG_MESSAGE_TOOL_CALL_ID_DROPPED: &str = "message_tool_call_id_dropped";
/// 既没有内容也没有工具调用的消息被丢弃。
pub const DIAG_EMPTY_MESSAGE_DROPPED: &str = "empty_message_dropped";
/// 空串 / 纯空白的文本内容块被丢弃（上游不接受空文本块）。
pub const DIAG_EMPTY_TEXT_BLOCK_DROPPED: &str = "empty_text_block_dropped";
/// 停止序列里的纯空白项被丢弃（上游不接受纯空白停止序列）。
pub const DIAG_BLANK_STOP_DROPPED: &str = "blank_stop_sequence_dropped";
/// `max_tokens` 与 `max_completion_tokens` 同时出现，以后者为准。
pub const DIAG_MAX_TOKENS_ALIAS: &str = "max_tokens_alias_used";
/// 工具定义的 `strict` 没有上游对应，被丢弃。
pub const DIAG_TOOL_STRICT_DROPPED: &str = "tool_strict_dropped";
/// 工具的 `input_schema` 被补齐（缺 `type` 补 `object`、缺 `properties` 补 `{}`）。
pub const DIAG_TOOL_SCHEMA_COMPLETED: &str = "tool_input_schema_completed";
/// 工具的 `input_schema` 顶层是 `oneOf` / `anyOf` / `allOf`：原样透传但上游未必认。
pub const DIAG_TOOL_SCHEMA_COMPOSITION: &str = "tool_input_schema_composition";
/// `temperature` 不在 [0, 2]：原样透传，不拒绝、不裁剪。
pub const DIAG_TEMPERATURE_OUT_OF_RANGE: &str = "temperature_out_of_range";
/// `top_p` 不在 (0, 1]：原样透传，不拒绝、不裁剪。
pub const DIAG_TOP_P_OUT_OF_RANGE: &str = "top_p_out_of_range";
/// `tool_choice: "none"` 且请求里没有工具调用：不发 `tools`、不发 `tool_choice`。
pub const DIAG_TOOL_CHOICE_NONE_SUPPRESSED: &str = "tool_choice_none_suppressed";
/// `tool_choice: "none"` 但请求里有工具调用：仍发 `tools`，`tool_choice` 发成
/// `{"type":"none"}`。
pub const DIAG_TOOL_CHOICE_NONE_KEPT: &str = "tool_choice_none_kept";
/// 工具入参不是合法 JSON 对象：400。
pub const DIAG_TOOL_ARGUMENTS_INVALID: &str = "tool_arguments_invalid";
/// `role: "tool"` 的消息缺 `tool_call_id`：400。
pub const DIAG_TOOL_CALL_ID_MISSING: &str = "tool_call_id_missing";
/// `tool_choice` 的取值上游不支持：400。
pub const DIAG_TOOL_CHOICE_UNSUPPORTED: &str = "tool_choice_unsupported";
/// 转换后没有可发往上游的对话消息：400。
pub const DIAG_NO_CONVERSATION: &str = "no_conversation_messages";
/// 消息角色上游不支持：400。
pub const DIAG_ROLE_UNSUPPORTED: &str = "role_unsupported";
/// 有 `tool_choice` 但没有可用工具，且丢掉不损失语义（`auto`）：`tool_choice` 不发。
pub const DIAG_TOOL_CHOICE_WITHOUT_TOOLS: &str = "tool_choice_without_tools_ignored";
/// 有 `tool_choice` 但没有可用工具，且强制意图无法满足（`required` / 指定函数）：400。
pub const DIAG_TOOL_CHOICE_REQUIRES_TOOLS: &str = "tool_choice_requires_tools";
/// 请求解析 / 校验阶段拒绝（400）：`path` 指向出错字段，其余整体非法或结构不符用 `body`。
pub const DIAG_REQUEST_REJECTED: &str = "request_rejected";

/// 诊断级别。变体固定且编译期已知 → 枚举（原则 3）。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum DiagnosticLevel {
    /// 语义等价的改写（字段换了位置或形状，但含义没丢）。
    Info,
    /// 有损转换（字段被丢弃）。
    Warn,
    /// 转换过程中的错误说明。
    Error,
}

/// 一条诊断。
///
/// `path` 是**字段路径**（如 `messages[0].role`），不是字段值——诊断里不出现正文。
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Diagnostic {
    /// 稳定代码（取值集合见本文件的常量）。
    pub code: &'static str,
    /// 字段路径。
    pub path: String,
    /// 级别。
    pub level: DiagnosticLevel,
}

impl Diagnostic {
    /// 构造一条诊断。
    pub fn new(code: &'static str, path: impl Into<String>, level: DiagnosticLevel) -> Self {
        Self {
            code,
            path: path.into(),
            level,
        }
    }
}

/// 一组按同一格式对落盘的诊断（流式转换器按段返回，链式两段各自成批）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DiagnosticBatch {
    pub source_format: &'static str,
    pub target_format: &'static str,
    pub diagnostics: Vec<Diagnostic>,
}

/// 按指定的两端格式名输出一条诊断：独立 JSON 日志行 `conversion_diagnostics`。
///
/// 行的字段只有：`code` / `path` / 两端格式名，加上日志级别（= 诊断级别）。
/// 传入 `request_id` 时多写 `request_id`（Chat 入口；与响应头 `x-request-id` 同值），
/// 不传时字段集合与既有非 Chat 入口契约一致。
/// **没有**正文、凭证、身份值——所以这行可以原样进日志。
///
/// 落盘失败不影响响应：这里不返回错误，也不 panic。
pub fn emit_with_formats(
    diagnostic: &Diagnostic,
    source_format: &str,
    target_format: &str,
    request_id: Option<&str>,
) {
    // `Option<&str>` 实现 tracing 的 `Value`：`None` 时不记录该字段，日志行里不出现。
    match diagnostic.level {
        DiagnosticLevel::Info => tracing::info!(
            request_id = request_id,
            code = diagnostic.code,
            path = %diagnostic.path,
            source_format = source_format,
            target_format = target_format,
            "conversion_diagnostics"
        ),
        DiagnosticLevel::Warn => tracing::warn!(
            request_id = request_id,
            code = diagnostic.code,
            path = %diagnostic.path,
            source_format = source_format,
            target_format = target_format,
            "conversion_diagnostics"
        ),
        DiagnosticLevel::Error => tracing::error!(
            request_id = request_id,
            code = diagnostic.code,
            path = %diagnostic.path,
            source_format = source_format,
            target_format = target_format,
            "conversion_diagnostics"
        ),
    }
}

/// 按指定的两端格式名输出一批诊断（每条一行）。
pub fn emit_all_with_formats(
    diagnostics: &[Diagnostic],
    source_format: &str,
    target_format: &str,
    request_id: Option<&str>,
) {
    for diagnostic in diagnostics {
        emit_with_formats(diagnostic, source_format, target_format, request_id);
    }
}

/// 输出一条诊断：独立 JSON 日志行 `conversion_diagnostics`。
///
/// 默认按 Chat 入口 → Anthropic 上游的格式对落盘；其它方向用 [`emit_with_formats`]。
/// 不带请求编号（非 Chat 入口与桥接的契约）。
///
/// 落盘失败不影响响应：这里不返回错误，也不 panic。
pub fn emit(diagnostic: &Diagnostic) {
    emit_with_formats(diagnostic, SOURCE_FORMAT, TARGET_FORMAT, None);
}

/// 输出一批诊断（每条一行），不带请求编号。
pub fn emit_all(diagnostics: &[Diagnostic]) {
    emit_all_with_formats(diagnostics, SOURCE_FORMAT, TARGET_FORMAT, None);
}

/// 输出一条 Chat 入口诊断（带同请求的 `request_id`）。
pub fn emit_for_request(diagnostic: &Diagnostic, request_id: &str) {
    emit_with_formats(diagnostic, SOURCE_FORMAT, TARGET_FORMAT, Some(request_id));
}

/// 输出一批 Chat 入口诊断（每条一行，带同请求的 `request_id`）。
pub fn emit_all_for_request(diagnostics: &[Diagnostic], request_id: &str) {
    emit_all_with_formats(diagnostics, SOURCE_FORMAT, TARGET_FORMAT, Some(request_id));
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

    /// 诊断的数据形状：只有 code / path / level 三个字段。
    #[test]
    fn diagnostic_carries_only_code_path_and_level() {
        let diagnostic = Diagnostic::new(
            DIAG_UNKNOWN_PARAMETER,
            "messages[0].role",
            DiagnosticLevel::Warn,
        );
        let value = serde_json::to_value(&diagnostic).unwrap();
        assert_eq!(
            value,
            serde_json::json!({
                "code": "unknown_parameter",
                "path": "messages[0].role",
                "level": "warn"
            })
        );
        let keys: Vec<&String> = value.as_object().unwrap().keys().collect();
        assert_eq!(keys.len(), 3);
    }

    /// 日志行：独立一行，带 code / path / 级别与两端格式，**没有**正文与凭证。
    #[test]
    fn emits_one_json_line_per_diagnostic() {
        let lines = capture(|| {
            emit_all(&[
                Diagnostic::new(DIAG_UNKNOWN_PARAMETER, "seed", DiagnosticLevel::Warn),
                Diagnostic::new(
                    DIAG_SYSTEM_MERGED,
                    "messages[0].role",
                    DiagnosticLevel::Info,
                ),
            ]);
        });
        assert_eq!(lines.len(), 2);

        let first = &lines[0];
        assert_eq!(first["fields"]["code"], "unknown_parameter");
        assert_eq!(first["fields"]["path"], "seed");
        assert_eq!(first["level"], "WARN");
        assert_eq!(first["fields"]["source_format"], SOURCE_FORMAT);
        assert_eq!(first["fields"]["target_format"], TARGET_FORMAT);
        assert_eq!(first["fields"]["message"], "conversion_diagnostics");

        let second = &lines[1];
        assert_eq!(second["fields"]["code"], "system_merged");
        assert_eq!(second["level"], "INFO");
    }

    /// 传入请求编号时诊断行多带 `request_id`；不传时该字段不出现（非 Chat 入口契约）。
    #[test]
    fn request_id_is_emitted_only_when_supplied() {
        let diagnostic = Diagnostic::new(DIAG_UNKNOWN_PARAMETER, "seed", DiagnosticLevel::Warn);
        let with = capture(|| {
            emit_with_formats(&diagnostic, SOURCE_FORMAT, TARGET_FORMAT, Some("req-123"));
        });
        assert_eq!(with.len(), 1);
        assert_eq!(with[0]["fields"]["request_id"], "req-123");
        assert_eq!(with[0]["fields"]["code"], "unknown_parameter");

        let without =
            capture(|| emit_with_formats(&diagnostic, SOURCE_FORMAT, TARGET_FORMAT, None));
        assert_eq!(without.len(), 1);
        assert!(without[0]["fields"].get("request_id").is_none());
    }

    /// 日志行里不得出现请求正文 / 凭证 / 身份值——诊断只带字段路径。
    #[test]
    fn log_line_never_carries_payload_or_credentials() {
        let secret = "sk-upstream-0123456789abcdef";
        let lines = capture(|| {
            emit(&Diagnostic::new(
                DIAG_UNKNOWN_PARAMETER,
                "messages[0].content",
                DiagnosticLevel::Warn,
            ));
        });
        let text = serde_json::to_string(&lines[0]).unwrap();
        assert!(!text.contains(secret), "{text}");
        assert!(!text.contains(r#"content":""#), "{text}");
        // 顶层只允许日志框架自己的键；fields 里只允许诊断的字段。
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
        assert_eq!(DIAG_UNKNOWN_PARAMETER, "unknown_parameter");
        assert_eq!(DIAG_RESPONSE_FORMAT_DROPPED, "response_format_dropped");
        assert_eq!(DIAG_TEMPERATURE_OUT_OF_RANGE, "temperature_out_of_range");
        // 级别序列化成稳定的小写字符串（`as_str` 已删：与 `Serialize` 重复）。
        assert_eq!(
            serde_json::to_value(DiagnosticLevel::Warn).unwrap(),
            serde_json::json!("warn")
        );
        assert_eq!(
            serde_json::to_value(DiagnosticLevel::Info).unwrap(),
            serde_json::json!("info")
        );
        assert_eq!(
            serde_json::to_value(DiagnosticLevel::Error).unwrap(),
            serde_json::json!("error")
        );
    }
}
