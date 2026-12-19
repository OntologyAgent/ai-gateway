//! 流式（SSE）响应的滚动用量汇总器。
//!
//! **旁路只读**：调用方把每个 TCP 分片喂进来，转发字节完全不经这里改写。
//! 只保留固定状态（当前模型 + 三个 token 计数 + 一个未完整事件的缓冲），
//! **不保存正文、不缓冲整个流**。
//!
//! 两条硬约束：
//! - **分片不是事件边界**：一个 SSE 事件被拆到多个分片时，等事件完整再解析；
//! - **提前 EOF 不补造**：收尾直接交回最后已知状态，不虚构结束事件或 token。

use super::TokenUsage;

/// 未完整事件缓冲的上限。usage 相关事件都很小；
/// 超过上限说明当前事件与用量无关（例如超长正文 delta），丢弃缓冲即可——
/// 这只影响观测，绝不影响转发。
const MAX_PENDING_EVENT_BYTES: usize = 256 * 1024;

/// 滚动汇总器。每条流一个。
#[derive(Debug, Default)]
pub struct StreamUsageAccumulator {
    /// 当前尚未完整的一个事件的字节（回车已归一化掉，仅内部副本）。
    pending: Vec<u8>,
    model: Option<String>,
    usage: TokenUsage,
    /// 缓冲超限被截断过：当前事件已不可解析，等待下一个事件边界。
    truncated: bool,
}

impl StreamUsageAccumulator {
    pub fn new() -> Self {
        Self::default()
    }

    /// 喂入一个 TCP 分片。调用方随后把同一分片**原样**转发给客户端。
    pub fn push(&mut self, chunk: &[u8]) {
        for &byte in chunk {
            // 归一化行结束（SSE 允许 CRLF / CR / LF），只作用于内部副本。
            if byte == b'\r' {
                continue;
            }
            self.pending.push(byte);
        }
        while let Some(pos) = find_boundary(&self.pending) {
            let event: Vec<u8> = self.pending.drain(..pos).collect();
            self.pending.drain(..2);
            self.process_event(&event);
        }
        if self.pending.len() > MAX_PENDING_EVENT_BYTES {
            self.pending.clear();
            self.truncated = true;
        }
    }

    /// 收尾：交回最后已知状态。提前 EOF 也走这里，不补造任何事件。
    pub fn finish(self) -> (Option<String>, TokenUsage) {
        (self.model, self.usage)
    }

    fn process_event(&mut self, event: &[u8]) {
        if self.truncated {
            self.truncated = false;
        }
        // 预筛：只有这两种事件带用量。正文 delta 不做 JSON 解析。
        // 预筛：Anthropic 的两种事件、以及任何带 usage 的 OpenAI 帧（chat 末 chunk / responses 的 response.completed）。
        if !(contains(event, b"message_start")
            || contains(event, b"message_delta")
            || contains(event, b"usage"))
        {
            return;
        }
        let mut data = String::new();
        for line in event.split(|b| *b == b'\n') {
            if let Some(rest) = line.strip_prefix(b"data:") {
                data.push_str(String::from_utf8_lossy(rest).trim_start());
            }
        }
        if data.is_empty() {
            return;
        }
        let Ok(value) = serde_json::from_str::<serde_json::Value>(&data) else {
            return;
        };
        // OpenAI 形状先试：字段名与 Anthropic 不重叠，命中就返回。
        if self.read_openai(&value) {
            return;
        }
        match value.get("type").and_then(|t| t.as_str()) {
            Some("message_start") => {
                if let Some(message) = value.get("message") {
                    if let Some(model) = message.get("model").and_then(|m| m.as_str()) {
                        self.model = Some(model.to_string());
                    }
                    if let Some(usage) = message.get("usage") {
                        self.read_usage(usage);
                    }
                }
            }
            Some("message_delta") => {
                if let Some(usage) = value.get("usage") {
                    self.read_usage(usage);
                }
            }
            _ => {}
        }
    }

    /// 按 OpenAI 形状读用量。读到就返回 true。
    ///
    /// - chat：末 chunk 的 usage.prompt_tokens / completion_tokens
    /// - responses：type == "response.completed" 的 response.usage.input_tokens / output_tokens
    ///
    /// 与 Anthropic 的字段名不重叠（input_tokens 会撞，但 Anthropic 的用它时在
    /// message.usage 里、不在顶层），所以先试 OpenAI 不会误伤。
    fn read_openai(&mut self, value: &serde_json::Value) -> bool {
        let is_completed = value.get("type").and_then(|t| t.as_str()) == Some("response.completed");
        let usage = if is_completed {
            value.get("response").and_then(|r| r.get("usage"))
        } else {
            value.get("usage")
        };
        let Some(usage) = usage else {
            return false;
        };
        let pick = |a: &str, b: &str| {
            usage
                .get(a)
                .or_else(|| usage.get(b))
                .and_then(|v| v.as_u64())
        };
        let mut hit = false;
        if let Some(n) = pick("prompt_tokens", "input_tokens") {
            self.usage.tokens_in = Some(n);
            hit = true;
        }
        if let Some(n) = pick("completion_tokens", "output_tokens") {
            self.usage.tokens_out = Some(n);
            hit = true;
        }
        let cached = usage
            .get("prompt_tokens_details")
            .or_else(|| usage.get("input_tokens_details"))
            .and_then(|d| d.get("cached_tokens"))
            .and_then(|v| v.as_u64());
        if let Some(n) = cached {
            self.usage.cached_tokens = Some(n);
            hit = true;
        }
        if let Some(model) = value.get("model").and_then(|m| m.as_str()) {
            self.model = Some(model.to_string());
        }
        hit
    }

    fn read_usage(&mut self, usage: &serde_json::Value) {
        // 「最新值替换」而不是累加：usage 报的是截至目前的总量。
        if let Some(n) = usage.get("input_tokens").and_then(|v| v.as_u64()) {
            self.usage.tokens_in = Some(n);
        }
        if let Some(n) = usage.get("output_tokens").and_then(|v| v.as_u64()) {
            self.usage.tokens_out = Some(n);
        }
        if let Some(n) = usage
            .get("cache_read_input_tokens")
            .and_then(|v| v.as_u64())
        {
            self.usage.cached_tokens = Some(n);
        }
    }
}

fn find_boundary(buffer: &[u8]) -> Option<usize> {
    buffer.windows(2).position(|w| w == b"\n\n")
}

fn contains(haystack: &[u8], needle: &[u8]) -> bool {
    haystack
        .windows(needle.len())
        .any(|window| window == needle)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// OpenAI chat：末 chunk 才带 usage，取最后一次的值。
    #[test]
    fn openai_chat_stream_reads_last_usage_chunk() {
        let mut acc = StreamUsageAccumulator::new();
        acc.push(b"data: {\"choices\":[{\"delta\":{\"content\":\"hi\"}}]}\n\n");
        acc.push(b"data: {\"model\":\"deepseek-flash\",\"choices\":[],\"usage\":{\"prompt_tokens\":11,\"completion_tokens\":7,\"prompt_tokens_details\":{\"cached_tokens\":3}}}\n\n");
        let (model, usage) = acc.finish();
        assert_eq!(model.as_deref(), Some("deepseek-flash"));
        assert_eq!(usage.tokens_in, Some(11));
        assert_eq!(usage.tokens_out, Some(7));
        assert_eq!(usage.cached_tokens, Some(3));
    }

    /// OpenAI responses：用量在 response.completed 的 response.usage 里。
    #[test]
    fn openai_responses_stream_reads_completed_event() {
        let mut acc = StreamUsageAccumulator::new();
        acc.push(b"event: response.created\ndata: {\"type\":\"response.created\"}\n\n");
        acc.push(b"event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"usage\":{\"input_tokens\":5,\"output_tokens\":9}}}\n\n");
        let (_, usage) = acc.finish();
        assert_eq!(usage.tokens_in, Some(5));
        assert_eq!(usage.tokens_out, Some(9));
    }

    const START: &str = "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"model\":\"deepseek-chat\",\"usage\":{\"input_tokens\":11,\"output_tokens\":1,\"cache_read_input_tokens\":3}}}\n\n";
    const DELTA: &str = "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":27}}\n\n";

    #[test]
    fn start_and_delta_are_accumulated() {
        let mut acc = StreamUsageAccumulator::new();
        acc.push(START.as_bytes());
        acc.push(DELTA.as_bytes());
        let (model, usage) = acc.finish();
        assert_eq!(model.as_deref(), Some("deepseek-chat"));
        assert_eq!(usage.tokens_in, Some(11));
        assert_eq!(usage.tokens_out, Some(27), "末帧输出 token 覆盖首帧初值");
        assert_eq!(usage.cached_tokens, Some(3));
    }

    #[test]
    fn event_split_across_chunks_is_reassembled() {
        let mut acc = StreamUsageAccumulator::new();
        let bytes = START.as_bytes();
        acc.push(&bytes[..17]);
        acc.push(&bytes[17..53]);
        acc.push(&bytes[53..]);
        acc.push(DELTA.as_bytes());
        let (model, usage) = acc.finish();
        assert_eq!(model.as_deref(), Some("deepseek-chat"));
        assert_eq!(usage.tokens_out, Some(27));
    }

    #[test]
    fn byte_by_byte_feeding_matches_whole_feeding() {
        let mut whole = StreamUsageAccumulator::new();
        whole.push(START.as_bytes());
        let mut trickle = StreamUsageAccumulator::new();
        for byte in START.as_bytes() {
            trickle.push(&[*byte]);
        }
        assert_eq!(whole.finish(), trickle.finish());
    }

    #[test]
    fn crlf_line_endings_are_accepted() {
        let mut acc = StreamUsageAccumulator::new();
        acc.push(START.replace('\n', "\r\n").as_bytes());
        acc.push(DELTA.replace('\n', "\r\n").as_bytes());
        let (model, usage) = acc.finish();
        assert_eq!(model.as_deref(), Some("deepseek-chat"));
        assert_eq!(usage.tokens_out, Some(27));
    }

    #[test]
    fn early_eof_returns_last_known_state_without_inventing_tokens() {
        let mut acc = StreamUsageAccumulator::new();
        acc.push(START.as_bytes());
        let (_, usage) = acc.finish();
        assert_eq!(usage.tokens_in, Some(11));
        assert_eq!(usage.tokens_out, Some(1));
    }

    #[test]
    fn stream_without_usage_is_not_captured() {
        let mut acc = StreamUsageAccumulator::new();
        acc.push(b"event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"delta\":{\"text\":\"hello\"}}\n\n");
        acc.push(b"event: ping\ndata: {}\n\n");
        let (model, usage) = acc.finish();
        assert_eq!(model, None);
        assert_eq!(usage, TokenUsage::default());
    }

    #[test]
    fn large_text_delta_does_not_disturb_usage() {
        let mut acc = StreamUsageAccumulator::new();
        acc.push(START.as_bytes());
        let big = format!(
            "event: content_block_delta\ndata: {{\"type\":\"content_block_delta\",\"delta\":{{\"text\":\"{}\"}}}}\n\n",
            "x".repeat(4096)
        );
        acc.push(big.as_bytes());
        acc.push(DELTA.as_bytes());
        let (_, usage) = acc.finish();
        assert_eq!(usage.tokens_out, Some(27));
    }

    #[test]
    fn oversized_pending_event_is_dropped_not_buffered_forever() {
        let mut acc = StreamUsageAccumulator::new();
        acc.push(&vec![b'x'; MAX_PENDING_EVENT_BYTES + 16]);
        assert!(acc.pending.len() <= MAX_PENDING_EVENT_BYTES);
    }

    #[test]
    fn real_zero_output_is_kept() {
        let mut acc = StreamUsageAccumulator::new();
        acc.push(b"event: message_delta\ndata: {\"type\":\"message_delta\",\"usage\":{\"output_tokens\":0}}\n\n");
        let (_, usage) = acc.finish();
        assert_eq!(usage.tokens_out, Some(0), "真实 0 值不得抹成 null");
    }
}
