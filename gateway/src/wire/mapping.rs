//! 协议映射表：上游语义 → OpenAI 语义。全部是纯函数。
//!
//! 三张表：
//! - `stop_reason` → `finish_reason`（FR-008）
//! - Anthropic `error.type` → OpenAI `error.type`（FR-013）
//! - `tool_use.id` ↔ `tool_call_id` 的对应关系（请求侧 / 响应侧共用**同一个**函数）
//!
//! 共同口径：**未映射值回退到安全默认值，并产出诊断代码**——不 panic、不静默。
//! 原则 19：损耗要显式，是数据不是日志字符串。本模块只给出稳定代码，
//! 诊断的记录与落盘是 WP02 / WP03 的事。

/// 诊断代码：上游 `stop_reason` 缺失（按 `stop` 处理）。
pub const DIAG_MISSING_STOP_REASON: &str = "missing_stop_reason";
/// 诊断代码：上游 `stop_reason` 不在映射表内（回退 `stop`）。
pub const DIAG_UNMAPPED_STOP_REASON: &str = "unmapped_stop_reason";
/// 诊断代码：上游 `error.type` 不在映射表内（回退 `api_error`）。
pub const DIAG_UNMAPPED_ERROR_TYPE: &str = "unmapped_error_type";

/// 映射结果：值 + 是否需要记诊断。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Mapped<T> {
    /// 映射后的值。未命中映射表时是安全默认值。
    pub value: T,
    /// 需要记诊断时的稳定代码；`None` = 命中映射表。
    pub diagnostic: Option<&'static str>,
}

impl<T> Mapped<T> {
    /// 命中映射表：没有诊断。
    pub fn exact(value: T) -> Self {
        Self {
            value,
            diagnostic: None,
        }
    }

    /// 未命中：回退到默认值 + 一个诊断代码。
    pub fn fallback(value: T, diagnostic: &'static str) -> Self {
        Self {
            value,
            diagnostic: Some(diagnostic),
        }
    }
}

/// OpenAI 的 `finish_reason` 取值集合。取值固定且编译期已知 → 枚举（原则 3）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FinishReason {
    /// 正常结束（`end_turn` / `stop_sequence` / 未映射值 / 缺失）。
    Stop,
    /// 撞到输出长度上限（`max_tokens`）。
    Length,
    /// 模型发起工具调用（`tool_use`）。
    ToolCalls,
    /// 内容安全拒答（`refusal`）。
    ///
    /// OpenAI 的 `finish_reason` 本来就有 `content_filter` 这个取值，语义正好是
    /// 「输出被内容过滤拦下」。不映射的话会回退成 `stop`，客户端看到的是
    /// 「正常结束、内容为空」，把拒答误当成功（cc-switch 的 C15 就是这个坑）。
    ContentFilter,
}

impl FinishReason {
    /// OpenAI 线上取值。
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Stop => "stop",
            Self::Length => "length",
            Self::ToolCalls => "tool_calls",
            Self::ContentFilter => "content_filter",
        }
    }
}

/// 上游 `stop_reason` → OpenAI `finish_reason`（FR-008）。
///
/// - `end_turn` / `stop_sequence` → `stop`
/// - `max_tokens` → `length`
/// - `tool_use` → `tool_calls`
/// - `refusal` → `content_filter`（内容安全拒答，**不能**回退成 `stop`）
/// - 缺失 → `stop` + 诊断 `missing_stop_reason`
/// - 未映射值 → `stop` + 诊断 `unmapped_stop_reason`（**回退 + 诊断**，不 panic、不静默）
pub fn finish_reason(stop_reason: Option<&str>) -> Mapped<FinishReason> {
    match stop_reason {
        Some("end_turn") | Some("stop_sequence") => Mapped::exact(FinishReason::Stop),
        Some("max_tokens") => Mapped::exact(FinishReason::Length),
        Some("tool_use") => Mapped::exact(FinishReason::ToolCalls),
        Some("refusal") => Mapped::exact(FinishReason::ContentFilter),
        None => Mapped::fallback(FinishReason::Stop, DIAG_MISSING_STOP_REASON),
        Some(_) => Mapped::fallback(FinishReason::Stop, DIAG_UNMAPPED_STOP_REASON),
    }
}

/// OpenAI 错误信封的 `error.type` 取值集合。取值固定且编译期已知 → 枚举（原则 3）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OpenAiErrorType {
    /// 请求本身不合法（400 / 413）。
    InvalidRequest,
    /// 凭证无效（401）。
    Authentication,
    /// 权限不足。
    Permission,
    /// 资源不存在。
    NotFound,
    /// 触发限流（429）。
    RateLimit,
    /// 上游服务内部错误。
    Server,
    /// 兜底类别。
    Api,
}

impl OpenAiErrorType {
    /// OpenAI 线上取值。
    pub fn as_str(self) -> &'static str {
        match self {
            Self::InvalidRequest => "invalid_request_error",
            Self::Authentication => "authentication_error",
            Self::Permission => "permission_error",
            Self::NotFound => "not_found_error",
            Self::RateLimit => "rate_limit_error",
            Self::Server => "server_error",
            Self::Api => "api_error",
        }
    }
}

/// Anthropic `error.type` → OpenAI `error.type`。
///
/// 未映射值 → `api_error` + 诊断 `unmapped_error_type`。
pub fn upstream_error_type(upstream_type: &str) -> Mapped<OpenAiErrorType> {
    match upstream_type {
        "invalid_request_error" => Mapped::exact(OpenAiErrorType::InvalidRequest),
        "authentication_error" => Mapped::exact(OpenAiErrorType::Authentication),
        "permission_error" => Mapped::exact(OpenAiErrorType::Permission),
        "not_found_error" => Mapped::exact(OpenAiErrorType::NotFound),
        "rate_limit_error" => Mapped::exact(OpenAiErrorType::RateLimit),
        // 上游没有同名的类别，按语义落到最接近的一个。
        "request_too_large" => Mapped::exact(OpenAiErrorType::InvalidRequest),
        "overloaded_error" => Mapped::exact(OpenAiErrorType::Server),
        "api_error" => Mapped::exact(OpenAiErrorType::Api),
        _ => Mapped::fallback(OpenAiErrorType::Api, DIAG_UNMAPPED_ERROR_TYPE),
    }
}

/// `tool_use.id` ↔ `tool_call_id` 的对应关系：**唯一**定义处。
///
/// 请求侧（`role: "tool"` 的 `tool_call_id` → 上游 `tool_result.tool_use_id`）与
/// 响应侧（上游 `tool_use.id` → `tool_calls[].id`）共用这一个函数，
/// 两侧不可能漂移。
///
/// 当前语义是**原样透传**：不改写、不加前缀、不编造。将来若要规范化（例如统一加
/// `call_` 前缀），只改这一处。
pub fn tool_call_id(tool_use_id: &str) -> &str {
    tool_use_id
}

#[cfg(test)]
mod tests {
    use super::*;

    /// `stop_reason` → `finish_reason`：命中映射表的分支。
    #[test]
    fn finish_reason_maps_every_branch() {
        assert_eq!(finish_reason(Some("end_turn")).value, FinishReason::Stop);
        assert_eq!(
            finish_reason(Some("stop_sequence")).value,
            FinishReason::Stop
        );
        assert_eq!(
            finish_reason(Some("max_tokens")).value,
            FinishReason::Length
        );
        assert_eq!(
            finish_reason(Some("tool_use")).value,
            FinishReason::ToolCalls
        );
        assert_eq!(FinishReason::Stop.as_str(), "stop");
        assert_eq!(FinishReason::Length.as_str(), "length");
        assert_eq!(FinishReason::ToolCalls.as_str(), "tool_calls");
        assert_eq!(FinishReason::ContentFilter.as_str(), "content_filter");
        // 内容安全拒答必须自成一类：回退成 stop 会让「被拒」看起来像「正常说完」
        assert_eq!(
            finish_reason(Some("refusal")).value,
            FinishReason::ContentFilter
        );
        assert_eq!(finish_reason(Some("refusal")).diagnostic, None);
        // 命中映射表：没有诊断
        assert_eq!(finish_reason(Some("end_turn")).diagnostic, None);
    }

    /// 未映射 / 缺失：回退 + 诊断，不 panic 不静默。
    #[test]
    fn unmapped_and_missing_stop_reason_fall_back_with_diagnostic() {
        let missing = finish_reason(None);
        assert_eq!(missing.value, FinishReason::Stop);
        assert_eq!(missing.diagnostic, Some(DIAG_MISSING_STOP_REASON));

        let unknown = finish_reason(Some("brand_new_reason"));
        assert_eq!(unknown.value, FinishReason::Stop);
        assert_eq!(unknown.diagnostic, Some(DIAG_UNMAPPED_STOP_REASON));
    }

    /// 上游错误类型 → OpenAI 错误类型。
    #[test]
    fn upstream_error_type_maps_and_falls_back() {
        for (upstream, expected) in [
            ("invalid_request_error", OpenAiErrorType::InvalidRequest),
            ("authentication_error", OpenAiErrorType::Authentication),
            ("permission_error", OpenAiErrorType::Permission),
            ("not_found_error", OpenAiErrorType::NotFound),
            ("rate_limit_error", OpenAiErrorType::RateLimit),
            ("request_too_large", OpenAiErrorType::InvalidRequest),
            ("overloaded_error", OpenAiErrorType::Server),
            ("api_error", OpenAiErrorType::Api),
        ] {
            let mapped = upstream_error_type(upstream);
            assert_eq!(mapped.value, expected, "{upstream}");
            assert_eq!(mapped.diagnostic, None, "{upstream}");
        }

        let unknown = upstream_error_type("brand_new_error");
        assert_eq!(unknown.value, OpenAiErrorType::Api);
        assert_eq!(unknown.diagnostic, Some(DIAG_UNMAPPED_ERROR_TYPE));
    }

    /// 工具调用 id 的对应关系只有一个定义处，且当前是原样透传。
    #[test]
    fn tool_call_id_is_the_single_mapping_point() {
        assert_eq!(tool_call_id("toolu_1"), "toolu_1");
        assert_eq!(tool_call_id("call_1"), "call_1");
        assert_eq!(tool_call_id(""), "");
    }

    /// OpenAI 错误类型的线上取值。
    #[test]
    fn openai_error_types_have_stable_strings() {
        assert_eq!(
            OpenAiErrorType::InvalidRequest.as_str(),
            "invalid_request_error"
        );
        assert_eq!(
            OpenAiErrorType::Authentication.as_str(),
            "authentication_error"
        );
        assert_eq!(OpenAiErrorType::Permission.as_str(), "permission_error");
        assert_eq!(OpenAiErrorType::NotFound.as_str(), "not_found_error");
        assert_eq!(OpenAiErrorType::RateLimit.as_str(), "rate_limit_error");
        assert_eq!(OpenAiErrorType::Server.as_str(), "server_error");
        assert_eq!(OpenAiErrorType::Api.as_str(), "api_error");
    }
}
