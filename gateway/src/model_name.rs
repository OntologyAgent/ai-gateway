//! 客户端模型名末尾的**本地能力后缀**。
//!
//! Claude Code 用 `[1m]` 后缀声明「这次要用百万上下文」（它启动时的提示原话：
//! `append [1m] to the model name for 1M`）。那是**客户端本地标记**，不是模型名的一部分，
//! 上游 API 不认；直接转发会被当成未知模型拒掉。
//!
//! 这里只做「剥后缀」这一件事，不猜模型、不改大小写、不做任何映射。
//! 口径与 cc-switch 的 `strip_one_m_suffix_for_upstream` 一致（MIT，按本项目命名重写）。
//!
//! 为什么放在独立模块：三个入口（`/v1/messages` 直通、`/v1/chat/completions`、
//! `/v1/responses`）都要用它，**共享定义只有一份**。

/// 百万上下文标记（大小写不敏感）。
pub const ONE_M_MARKER: &str = "[1m]";

/// 剥掉末尾的 `[1m]` 标记，以及它前面多余的空白。
///
/// 返回 `Some(新名字)` 仅当**真的剥掉了东西**；没标记、或剥完为空，返回 `None`
/// （调用方据此决定是否留诊断：没改就不该发诊断）。
///
/// 规则：
/// - 只认**末尾**——模型名中间出现 `[1m]` 不动，那不是能力声明而是名字的一部分；
/// - 大小写不敏感：`[1M]` 与 `[1m]` 都剥；
/// - 标记前的空白一并去掉（`deepseek-chat [1m]` → `deepseek-chat`）；
/// - 剥完为空则**不剥**：宁可让上游报「不认识的模型」，也不凭空造一个空模型名。
pub fn strip_one_m_suffix(model: &str) -> Option<&str> {
    let trimmed = model.trim_end();
    let bytes = trimmed.as_bytes();
    let marker = ONE_M_MARKER.as_bytes();
    if bytes.len() < marker.len() {
        return None;
    }
    if !bytes[bytes.len() - marker.len()..].eq_ignore_ascii_case(marker) {
        return None;
    }
    let stripped = trimmed[..trimmed.len() - marker.len()].trim_end();
    if stripped.is_empty() {
        return None;
    }
    Some(stripped)
}

/// 请求体里的 `model` 字段。只读解析，非 JSON 或缺字段都返回 `None`，绝不影响转发。
/// 把请求体里 `model` 末尾的 `[1m]` 剥掉。
///
/// **快路径**：body 里没有标记字节时原样返回（绝大多数请求走这条，零解析开销）。
/// 有标记才解析 JSON；解析失败或结构不对也原样返回——直通链路的承诺是「不改就别动」，
/// 绝不能因为一个坏 body 把它变成 502。
pub(crate) fn strip_model_suffix_from_body(body: bytes::Bytes) -> bytes::Bytes {
    if !contains_one_m_marker(&body) {
        return body;
    }
    let Ok(mut value) = serde_json::from_slice::<serde_json::Value>(&body) else {
        return body;
    };
    let Some(model) = value.get("model").and_then(|m| m.as_str()) else {
        return body;
    };
    let Some(stripped) = crate::model_name::strip_one_m_suffix(model) else {
        return body;
    };
    value["model"] = serde_json::json!(stripped);
    match serde_json::to_vec(&value) {
        Ok(rewritten) => bytes::Bytes::from(rewritten),
        Err(_) => body,
    }
}

/// body 里是否出现 `[1m]`（大小写不敏感）。
fn contains_one_m_marker(body: &[u8]) -> bool {
    let marker = crate::model_name::ONE_M_MARKER.as_bytes();
    body.windows(marker.len())
        .any(|window| window.eq_ignore_ascii_case(marker))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn plain_model_is_untouched() {
        assert_eq!(strip_one_m_suffix("deepseek-chat"), None);
        assert_eq!(strip_one_m_suffix("claude-sonnet-4-5"), None);
    }

    #[test]
    fn trailing_marker_is_stripped() {
        assert_eq!(
            strip_one_m_suffix("deepseek-chat[1m]"),
            Some("deepseek-chat")
        );
    }

    #[test]
    fn marker_is_case_insensitive() {
        assert_eq!(
            strip_one_m_suffix("deepseek-chat[1M]"),
            Some("deepseek-chat")
        );
        assert_eq!(
            strip_one_m_suffix("deepseek-chat[1m]"),
            Some("deepseek-chat")
        );
        assert_eq!(
            strip_one_m_suffix("deepseek-chat[1M]"),
            Some("deepseek-chat")
        );
    }

    #[test]
    fn whitespace_around_marker_is_cleaned() {
        assert_eq!(
            strip_one_m_suffix("deepseek-chat [1m]"),
            Some("deepseek-chat"),
            "标记前的空白也要去掉"
        );
        assert_eq!(
            strip_one_m_suffix("deepseek-chat[1m]   "),
            Some("deepseek-chat"),
            "标记后的空白不影响判定"
        );
    }

    #[test]
    fn marker_elsewhere_is_not_stripped() {
        assert_eq!(
            strip_one_m_suffix("deepseek[1m]-chat"),
            None,
            "只认末尾；中间出现是名字的一部分"
        );
        assert_eq!(strip_one_m_suffix("[1m]deepseek-chat"), None);
    }

    #[test]
    fn other_markers_are_not_stripped() {
        assert_eq!(strip_one_m_suffix("deepseek-chat[2m]"), None);
        assert_eq!(strip_one_m_suffix("deepseek-chat[1m"), None, "缺右括号");
        assert_eq!(strip_one_m_suffix("deepseek-chat1m]"), None, "缺左括号");
    }

    #[test]
    fn marker_only_is_not_stripped() {
        assert_eq!(
            strip_one_m_suffix("[1m]"),
            None,
            "剥完为空就不剥——不编造空模型名"
        );
        assert_eq!(strip_one_m_suffix("   [1m]"), None);
    }

    #[test]
    fn stripping_is_idempotent() {
        let once = strip_one_m_suffix("deepseek-chat[1m]").expect("有标记");
        assert_eq!(strip_one_m_suffix(once), None, "剥过一次就没有标记了");
    }

    // ─── 客户端能力后缀 [1m]（直通链路上的 body 重写）──────────────────────

    /// 带标记：解析、剥掉、重写。
    #[test]
    fn body_model_suffix_is_stripped() {
        let body = bytes::Bytes::from_static(
            br#"{"model":"deepseek-chat[1m]","max_tokens":16,"messages":[]}"#,
        );
        let out = strip_model_suffix_from_body(body);
        let value: serde_json::Value = serde_json::from_slice(&out).expect("仍是 JSON");
        assert_eq!(value["model"], "deepseek-chat");
        assert_eq!(value["max_tokens"], 16, "其它字段必须原样保留");
    }

    /// 没有标记：逐字节原样返回（不给直通链路加无谓的解析与重排）。
    #[test]
    fn body_without_marker_is_byte_identical() {
        let raw = br#"{"model":"deepseek-chat","x":1,"y":[2,3]}"#;
        let out = strip_model_suffix_from_body(bytes::Bytes::from_static(raw));
        assert_eq!(&out[..], &raw[..], "没标记就不该动一个字节");
    }

    /// 有标记但 body 不是合法 JSON：原样返回，不把直通变成 502。
    #[test]
    fn invalid_body_with_marker_is_returned_untouched() {
        let raw = br#"{"model":"deepseek-chat[1m]""#;
        let out = strip_model_suffix_from_body(bytes::Bytes::from_static(raw));
        assert_eq!(&out[..], &raw[..]);
    }

    /// 标记只在非 model 字段里出现：不动 body。
    #[test]
    fn marker_outside_model_is_ignored() {
        let raw = br#"{"model":"deepseek-chat","note":"shell[1m] hint"}"#;
        let out = strip_model_suffix_from_body(bytes::Bytes::from_static(raw));
        assert_eq!(&out[..], &raw[..], "别的字段带这串字符不该触发重写");
    }
}
