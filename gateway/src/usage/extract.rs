//! 非流式响应的只读用量提取。
//!
//! **旁路**：输入是已经收集好的响应字节，输出只用于事件字段。
//! 解析失败、非 JSON、缺字段都返回「未采集」，**不返回错误、不影响转发**。

use super::TokenUsage;

/// 从响应里读到的东西。两个字段都可能没有。
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct ExtractedUsage {
    pub model: Option<String>,
    pub usage: TokenUsage,
}

/// 缓存 token 的字段名（Anthropic Messages：命中缓存的输入 token）。
const CACHE_READ_FIELD: &str = "cache_read_input_tokens";

fn number(value: Option<&serde_json::Value>) -> Option<u64> {
    value.and_then(|v| v.as_u64())
}

/// 在非流式响应体上提取模型与 usage。真实 0 值保留为 `Some(0)`。
pub fn extract_non_stream(body: &[u8]) -> ExtractedUsage {
    let Ok(value) = serde_json::from_slice::<serde_json::Value>(body) else {
        return ExtractedUsage::default();
    };
    let model = value
        .get("model")
        .and_then(|m| m.as_str())
        .map(str::to_string);
    let usage = value.get("usage");
    ExtractedUsage {
        model,
        usage: TokenUsage {
            tokens_in: number(usage.and_then(|u| u.get("input_tokens"))),
            tokens_out: number(usage.and_then(|u| u.get("output_tokens"))),
            cached_tokens: number(usage.and_then(|u| u.get(CACHE_READ_FIELD))),
        },
    }
}

/// OpenAI Chat Completions 形状：usage.prompt_tokens / completion_tokens。
pub fn extract_openai_chat(body: &[u8]) -> ExtractedUsage {
    extract_openai(
        body,
        "prompt_tokens",
        "completion_tokens",
        "prompt_tokens_details",
    )
}

/// OpenAI Responses 形状：usage.input_tokens / output_tokens。
pub fn extract_openai_responses(body: &[u8]) -> ExtractedUsage {
    extract_openai(
        body,
        "input_tokens",
        "output_tokens",
        "input_tokens_details",
    )
}

/// 两种 OpenAI 形状只有字段名不同，解析逻辑共用。
///
/// 与 Anthropic 的差别：缓存命中数在 details.cached_tokens，不是顶级字段。
fn extract_openai(
    body: &[u8],
    in_field: &str,
    out_field: &str,
    details_field: &str,
) -> ExtractedUsage {
    let Ok(value) = serde_json::from_slice::<serde_json::Value>(body) else {
        return ExtractedUsage::default();
    };
    let model = value
        .get("model")
        .and_then(|m| m.as_str())
        .map(str::to_string);
    let usage = value.get("usage");
    let cached = usage
        .and_then(|u| u.get(details_field))
        .and_then(|d| d.get("cached_tokens"));
    ExtractedUsage {
        model,
        usage: TokenUsage {
            tokens_in: number(usage.and_then(|u| u.get(in_field))),
            tokens_out: number(usage.and_then(|u| u.get(out_field))),
            cached_tokens: number(cached),
        },
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// OpenAI chat：prompt/completion_tokens，缓存数在 details 里。
    #[test]
    fn openai_chat_reads_prompt_and_completion_tokens() {
        let body = br#"{"model":"deepseek-flash","usage":{"prompt_tokens":11,"completion_tokens":7,"prompt_tokens_details":{"cached_tokens":3}}}"#;
        let got = extract_openai_chat(body);
        assert_eq!(got.model.as_deref(), Some("deepseek-flash"));
        assert_eq!(got.usage.tokens_in, Some(11));
        assert_eq!(got.usage.tokens_out, Some(7));
        assert_eq!(got.usage.cached_tokens, Some(3));
    }

    /// OpenAI responses：input/output_tokens。
    #[test]
    fn openai_responses_reads_input_and_output_tokens() {
        let body = br#"{"model":"m","usage":{"input_tokens":5,"output_tokens":9,"input_tokens_details":{"cached_tokens":2}}}"#;
        let got = extract_openai_responses(body);
        assert_eq!(got.usage.tokens_in, Some(5));
        assert_eq!(got.usage.tokens_out, Some(9));
        assert_eq!(got.usage.cached_tokens, Some(2));
    }

    /// 缺 usage 或非 JSON：不报错，全部为 None。
    #[test]
    fn openai_shapes_degrade_without_usage() {
        assert_eq!(extract_openai_chat(b"{}").usage.tokens_in, None);
        assert_eq!(extract_openai_chat(b"not json").usage.tokens_out, None);
        assert_eq!(extract_openai_responses(b"{}").usage.cached_tokens, None);
    }

    #[test]
    fn full_usage_is_extracted() {
        let body = br#"{"model":"deepseek-chat","usage":{"input_tokens":11,"output_tokens":7,"cache_read_input_tokens":3}}"#;
        let got = extract_non_stream(body);
        assert_eq!(got.model.as_deref(), Some("deepseek-chat"));
        assert_eq!(got.usage.tokens_in, Some(11));
        assert_eq!(got.usage.tokens_out, Some(7));
        assert_eq!(got.usage.cached_tokens, Some(3));
    }

    #[test]
    fn real_zero_is_kept_not_null() {
        let body = br#"{"model":"m","usage":{"input_tokens":0,"output_tokens":0}}"#;
        let got = extract_non_stream(body);
        assert_eq!(got.usage.tokens_in, Some(0), "真实 0 值不得写成 null");
        assert_eq!(got.usage.tokens_out, Some(0));
        assert_eq!(got.usage.cached_tokens, None);
    }

    #[test]
    fn missing_usage_is_not_captured() {
        let got = extract_non_stream(br#"{"model":"m"}"#);
        assert_eq!(got.model.as_deref(), Some("m"));
        assert_eq!(got.usage, TokenUsage::default());
    }

    #[test]
    fn null_usage_fields_are_not_zero() {
        let got = extract_non_stream(
            br#"{"model":"m","usage":{"input_tokens":null,"output_tokens":null}}"#,
        );
        assert_eq!(got.usage.tokens_in, None);
        assert_eq!(got.usage.tokens_out, None);
    }

    #[test]
    fn non_json_and_garbage_do_not_fail() {
        for body in [
            &b"not json"[..],
            &b""[..],
            &b"[1,2,3]"[..],
            &b"\"text\""[..],
        ] {
            let got = extract_non_stream(body);
            assert_eq!(got, ExtractedUsage::default());
        }
    }

    #[test]
    fn non_object_usage_is_ignored() {
        let got = extract_non_stream(br#"{"model":"m","usage":"lots"}"#);
        assert_eq!(got.usage, TokenUsage::default());
    }
}
