//! 协议映射表：上游（Anthropic）语义 → 入口（OpenAI Responses）语义。全部是纯函数。
//!
//! 三张表：
//! - `stop_reason` → `status`（FR-008）
//! - 上游 usage → Responses usage（FR-006）
//! - 输出项 id 的派生规则（spec 自定口径第 9 条）
//!
//! 共同口径：**未映射值回退到安全默认值，并产出诊断代码**——不 panic、不静默。
//!
//! 映射结果类型 `Mapped` **复用 `chat::mapping` 的那一份**，不复制。
//!
//! 错误类型映射（上游 `error.type` → OpenAI `error.type`）**也不在这里重复定义**：
//! WP03 / WP05 直接用 `crate::wire::mapping::{upstream_error_type, OpenAiErrorType}`
//! （Responses 与 Chat Completions 用同一个 OpenAI 错误信封，映射表必须是同一份）。

use crate::wire::anthropic::Usage;
use crate::wire::mapping::Mapped;

use super::diagnostics::{DIAG_MISSING_STOP_REASON, DIAG_UNMAPPED_STOP_REASON};
use super::types::{InputTokensDetails, OutputTokensDetails, ResponsesUsage};

/// 撞到输出上限时的 `incomplete_details.reason`。
pub const INCOMPLETE_REASON_MAX_OUTPUT_TOKENS: &str = "max_output_tokens";
/// 内容安全拒答时的 `incomplete_details.reason`。
///
/// OpenAI Responses 的 `incomplete_details.reason` 只有两个取值，`content_filter`
/// 就是「被内容过滤拦下」。上游 `refusal` 落这里而不是落 `completed`——
/// 否则客户端看到「成功但内容为空」，把拒答误当成功。
pub const INCOMPLETE_REASON_CONTENT_FILTER: &str = "content_filter";

/// Responses 的 `status` 取值集合。取值固定且编译期已知 → 枚举（原则 3）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ResponseStatus {
    /// 正常结束（`end_turn` / `stop_sequence` / `tool_use` / 未映射值 / 缺失）。
    Completed,
    /// 撞到输出长度上限（`max_tokens`）。
    Incomplete,
    /// 失败（流中途出错 / 截断）。
    Failed,
    /// 进行中（流式开头）。
    InProgress,
}

impl ResponseStatus {
    /// Responses 线上取值。
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Completed => "completed",
            Self::Incomplete => "incomplete",
            Self::Failed => "failed",
            Self::InProgress => "in_progress",
        }
    }
}

/// 上游 `stop_reason` → Responses `status`（FR-008）。
///
/// - `end_turn` / `stop_sequence` / `tool_use` → `completed`
///   （Responses 没有「因为要调工具所以状态不同」这回事）
/// - `max_tokens` → `incomplete`
/// - `refusal` → `incomplete`（内容安全拒答，原因见 [`incomplete_reason`]）；
///   **不能**落 `completed`，否则客户端看到「成功但内容为空」
/// - 缺失 → `completed` + 诊断 `missing_stop_reason`
/// - 未映射值 → `completed` + 诊断 `unmapped_stop_reason`（**回退 + 诊断**，不 panic、不静默）
pub fn status_from_stop_reason(stop_reason: Option<&str>) -> Mapped<ResponseStatus> {
    match stop_reason {
        Some("end_turn") | Some("stop_sequence") | Some("tool_use") => {
            Mapped::exact(ResponseStatus::Completed)
        }
        Some("max_tokens") | Some("refusal") => Mapped::exact(ResponseStatus::Incomplete),
        None => Mapped::fallback(ResponseStatus::Completed, DIAG_MISSING_STOP_REASON),
        Some(_) => Mapped::fallback(ResponseStatus::Completed, DIAG_UNMAPPED_STOP_REASON),
    }
}

/// 上游 `stop_reason` → `incomplete_details.reason`。
///
/// 只在 `status == Incomplete` 时有意义。两个取值都来自 Responses 契约：
/// `max_output_tokens`（撞上限）与 `content_filter`（被内容过滤拦下）。
///
/// 为什么单独一个函数：`status` 与 `reason` 是两个维度。塞进
/// `Mapped<ResponseStatus>` 会让它多带一个只对 `Incomplete` 有意义的字段，
/// 而且所有 `Completed` 的调用点都得处理一个用不上的值。
pub fn incomplete_reason(stop_reason: Option<&str>) -> &'static str {
    match stop_reason {
        Some("refusal") => INCOMPLETE_REASON_CONTENT_FILTER,
        _ => INCOMPLETE_REASON_MAX_OUTPUT_TOKENS,
    }
}

// ─── 输出项 id 派生 ──────────────────────────────────────────────────────────
//
// 全部**可回溯到上游**，不随机生成（spec 自定口径第 9 条）：
// 非流式与流式用同一套函数，两边的 id 不可能对不上。

/// 助手消息项 id：`<上游 message id>_msg_<块序号>`。
pub fn message_item_id(message_id: &str, block_index: u32) -> String {
    format!("{message_id}_msg_{block_index}")
}

/// 工具调用项 id：上游 `tool_use.id` **原样**。
///
/// 项 id 与 `call_id` 用同一个值——不编造、不加前缀。
pub fn function_call_item_id(tool_use_id: &str) -> &str {
    tool_use_id
}

/// 推理项 id：`rs_<上游 message id>_<块序号>`。
///
/// Anthropic 的 `thinking` 块没有 id，只能按位置**派生**（确定性、可追溯，不随机）。
pub fn reasoning_item_id(message_id: &str, block_index: u32) -> String {
    format!("rs_{message_id}_{block_index}")
}

// ─── usage 映射 ──────────────────────────────────────────────────────────────

/// 上游 usage → Responses usage（OpenAI 语义）。
///
/// - `input_tokens` = `input_tokens` + `cache_read_input_tokens` + `cache_creation_input_tokens`
///   （OpenAI 的 `input_tokens` 含缓存；三家参考实现一致）
/// - `input_tokens_details.cached_tokens` = `cache_read_input_tokens`
/// - `total_tokens` 只在输入与输出都算得出来时才有值
/// - `output_tokens_details.reasoning_tokens` = 上游 `usage.output_tokens_details.thinking_tokens`
///   （有就填，没有就整个字段不出现，不写 `null`）。
///   不能因为「Anthropic 官方不报推理 token 数」就写死 `None`——
///   DeepSeek 报 `thinking_tokens`，写死等于把上游给的信息丢了
/// - 上游完全没有 usage 对象 → 整个 `usage` 为 `None`
///
/// **缓存字段缺省按 0 算**：Anthropic 在没有命中缓存时直接省略这两个字段，
/// 省略的语义是「零」而不是「未知」——所以这里写 0 不算编造。
pub fn usage_from_upstream(usage: Option<&Usage>) -> Option<ResponsesUsage> {
    let usage = usage?;
    let cache_read = usage.cache_read_input_tokens.unwrap_or(0);
    let cache_creation = usage.cache_creation_input_tokens.unwrap_or(0);
    let input_tokens = usage
        .input_tokens
        .map(|input| input + cache_read + cache_creation);
    let output_tokens = usage.output_tokens;
    let total_tokens = match (input_tokens, output_tokens) {
        (Some(input), Some(output)) => Some(input + output),
        _ => None,
    };
    // DeepSeek 把推理 token 数放在 `usage.output_tokens_details.thinking_tokens`。
    // 未建模的字段都收在 `Usage::unknown` 里，这里只取这一个，其它原样留着。
    // 流式下它只出现在 `message_delta.usage`（`message_start` 里没有），
    // 靠 `chat::stream::merge_usage` 带过来。
    let reasoning_tokens = usage
        .unknown
        .get("output_tokens_details")
        .and_then(|details| details.get("thinking_tokens"))
        .and_then(serde_json::Value::as_u64)
        .and_then(|n| u32::try_from(n).ok());
    Some(ResponsesUsage {
        input_tokens,
        input_tokens_details: Some(InputTokensDetails {
            cached_tokens: Some(cache_read),
        }),
        output_tokens,
        output_tokens_details: reasoning_tokens.map(|reasoning_tokens| OutputTokensDetails {
            reasoning_tokens: Some(reasoning_tokens),
        }),
        total_tokens,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::wire::anthropic::Usage;

    /// `stop_reason` → `status`：命中映射表的分支。
    #[test]
    fn status_maps_every_branch() {
        for reason in ["end_turn", "stop_sequence", "tool_use"] {
            let mapped = status_from_stop_reason(Some(reason));
            assert_eq!(mapped.value, ResponseStatus::Completed, "{reason}");
            assert_eq!(mapped.diagnostic, None, "{reason}");
        }
        let max = status_from_stop_reason(Some("max_tokens"));
        assert_eq!(max.value, ResponseStatus::Incomplete);
        assert_eq!(max.diagnostic, None);
        assert_eq!(ResponseStatus::Completed.as_str(), "completed");
        assert_eq!(ResponseStatus::Incomplete.as_str(), "incomplete");
        assert_eq!(ResponseStatus::Failed.as_str(), "failed");
        assert_eq!(ResponseStatus::InProgress.as_str(), "in_progress");
        assert_eq!(INCOMPLETE_REASON_MAX_OUTPUT_TOKENS, "max_output_tokens");
    }

    /// 内容安全拒答：`incomplete` + `content_filter`，**不能**当成功结束。
    ///
    /// 回归：以前 `refusal` 落「未映射值」分支，回退成 `completed`，
    /// 客户端看到「成功但内容为空」，把拒答误当成功。
    #[test]
    fn refusal_maps_to_incomplete_with_content_filter() {
        let mapped = status_from_stop_reason(Some("refusal"));
        assert_eq!(mapped.value, ResponseStatus::Incomplete);
        assert_eq!(mapped.diagnostic, None, "refusal 已知，不该再报未映射");
        assert_eq!(
            incomplete_reason(Some("refusal")),
            INCOMPLETE_REASON_CONTENT_FILTER
        );
        assert_eq!(incomplete_reason(Some("refusal")), "content_filter");
        // 其它落 Incomplete 的原因仍然是撞上限
        assert_eq!(
            incomplete_reason(Some("max_tokens")),
            INCOMPLETE_REASON_MAX_OUTPUT_TOKENS
        );
        assert_eq!(incomplete_reason(None), INCOMPLETE_REASON_MAX_OUTPUT_TOKENS);
    }

    /// 未映射 / 缺失：回退 + 诊断，不 panic 不静默。
    #[test]
    fn unmapped_and_missing_stop_reason_fall_back_with_diagnostic() {
        let missing = status_from_stop_reason(None);
        assert_eq!(missing.value, ResponseStatus::Completed);
        assert_eq!(missing.diagnostic, Some(DIAG_MISSING_STOP_REASON));

        let unknown = status_from_stop_reason(Some("brand_new_reason"));
        assert_eq!(unknown.value, ResponseStatus::Completed);
        assert_eq!(unknown.diagnostic, Some(DIAG_UNMAPPED_STOP_REASON));
    }

    /// 输出项 id 全部可回溯到上游，且非流式与流式共用同一套函数。
    #[test]
    fn item_ids_are_derived_from_upstream_ids() {
        assert_eq!(message_item_id("msg_1", 0), "msg_1_msg_0");
        assert_eq!(message_item_id("msg_1", 2), "msg_1_msg_2");
        assert_eq!(function_call_item_id("toolu_abc"), "toolu_abc");
        assert_eq!(reasoning_item_id("msg_1", 0), "rs_msg_1_0");
        // 同样的输入必须得到同样的输出（不随机）
        assert_eq!(message_item_id("msg_1", 0), message_item_id("msg_1", 0));
    }

    /// usage：含缓存时 `input_tokens` 是三项之和。
    #[test]
    fn usage_sums_cache_tokens_into_input() {
        let usage = Usage {
            input_tokens: Some(10),
            output_tokens: Some(5),
            cache_read_input_tokens: Some(3),
            cache_creation_input_tokens: Some(2),
            unknown: serde_json::Map::new(),
        };
        let mapped = usage_from_upstream(Some(&usage)).unwrap();
        assert_eq!(mapped.input_tokens, Some(15));
        assert_eq!(
            mapped.input_tokens_details,
            Some(InputTokensDetails {
                cached_tokens: Some(3)
            })
        );
        assert_eq!(mapped.output_tokens, Some(5));
        assert_eq!(mapped.total_tokens, Some(20));
        // 上游没报推理 token → 整个字段不出现（不是写 null）
        assert_eq!(mapped.output_tokens_details, None);
    }

    /// usage：上游报了 `output_tokens_details.thinking_tokens` → 映射成 `reasoning_tokens`。
    ///
    /// 回归：以前这里是写死的 `None`，理由是「Anthropic 不报推理 token 数」。
    /// 那个前提对 Anthropic 成立、对 DeepSeek 不成立——它报 `thinking_tokens`。
    #[test]
    fn thinking_tokens_map_to_reasoning_tokens() {
        let mut unknown = serde_json::Map::new();
        unknown.insert(
            "output_tokens_details".to_string(),
            serde_json::json!({"thinking_tokens": 42}),
        );
        let usage = Usage {
            input_tokens: Some(10),
            output_tokens: Some(50),
            cache_read_input_tokens: None,
            cache_creation_input_tokens: None,
            unknown,
        };
        let mapped = usage_from_upstream(Some(&usage)).unwrap();
        assert_eq!(
            mapped.output_tokens_details,
            Some(OutputTokensDetails {
                reasoning_tokens: Some(42)
            })
        );
        assert_eq!(mapped.total_tokens, Some(60));
    }

    /// usage：缓存字段缺省按 0 算；算不出来的项写 `None` 不写 0。
    #[test]
    fn usage_treats_absent_cache_as_zero_and_keeps_unknowns_none() {
        let usage = Usage {
            input_tokens: Some(7),
            output_tokens: None,
            cache_read_input_tokens: None,
            cache_creation_input_tokens: None,
            unknown: serde_json::Map::new(),
        };
        let mapped = usage_from_upstream(Some(&usage)).unwrap();
        assert_eq!(mapped.input_tokens, Some(7));
        assert_eq!(
            mapped.input_tokens_details,
            Some(InputTokensDetails {
                cached_tokens: Some(0)
            })
        );
        assert_eq!(mapped.output_tokens, None);
        // 输出算不出来 → 合计也写 None，不写 0
        assert_eq!(mapped.total_tokens, None);
    }

    /// usage：上游完全没有 usage 对象 → 整个 `usage` 为 `None`。
    #[test]
    fn absent_usage_maps_to_none() {
        assert_eq!(usage_from_upstream(None), None);
    }
}
