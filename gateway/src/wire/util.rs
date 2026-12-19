//! 零泄露与时间的小工具，两条转换入口共用（单一真相源）。

/// URL 被遮蔽后的占位串。
const URL_REDACTED: &str = "[redacted-url]";
/// URL 的终止分隔符：空白之外，标点也算 URL 的一部分边界。
const URL_DELIMITERS: [char; 10] = ['"', '\'', '<', '>', '(', ')', ']', '}', ',', '`'];

/// 上游错误消息里的 URL 遮蔽（NFR-005 零泄露）。
///
/// 只遮蔽**带 scheme** 的 URL（`http://` / `https://` / `ws://` / `wss://`），
/// 从 scheme 起一直到空白或引号类分隔符为止；其余原文保留。
///
/// 返回遮蔽后的文本与「有没有遮蔽过」。
///
/// `pub`：WP04 的流式错误帧复用**同一个**遮蔽，两处口径不可能漂移。
pub fn mask_upstream_urls(message: &str) -> (String, bool) {
    const SCHEMES: [&str; 4] = ["https://", "http://", "wss://", "ws://"];
    let mut out = String::with_capacity(message.len());
    let mut rest = message;
    let mut masked = false;
    while let Some((position, scheme)) = SCHEMES
        .iter()
        .filter_map(|scheme| rest.find(*scheme).map(|position| (position, *scheme)))
        .min_by_key(|(position, _)| *position)
    {
        out.push_str(&rest[..position]);
        let tail = &rest[position + scheme.len()..];
        let end = tail
            .find(|c: char| c.is_whitespace() || URL_DELIMITERS.contains(&c))
            .unwrap_or(tail.len());
        out.push_str(URL_REDACTED);
        masked = true;
        rest = &tail[end..];
    }
    out.push_str(rest);
    (out, masked)
}

/// 网关当前 Unix 秒（无符号，给 OpenAI 响应的 `created` 用）。
///
/// `pub`：WP04 的 chunk `created` 复用同一个来源；取时钟的实现统一转调
/// [`crate::time::unix_now`]，全仓只保留一份时钟口径。
pub fn unix_now() -> u64 {
    crate::time::unix_now().max(0) as u64
}
