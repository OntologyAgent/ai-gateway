//! SSE 分帧与流式转换的共享管线类型：分帧器、事件、结局、失败原因、喂入产出、用量合并。
//!
//! 只认「线上的形状」，不认协议语义：分帧把上游字节切成完整事件，事件带原文与下游帧；
//! 失败帧由各协议转换器产出。chat/ 与 responses/ 共用这一份（原则 12）。

use serde_json::Map;

use crate::wire::anthropic::{UpstreamError, Usage};
use crate::wire::error::{from_upstream, ChatErrorEnvelope};
use crate::wire::mapping::OpenAiErrorType;

pub(crate) const MAX_EVENT_BYTES: usize = 64 * 1024 * 1024;

/// 流中途失败时喂给 `error::from_upstream` 的占位状态码。
///
/// 响应头早已发出，状态码到不了客户端；这里只为满足构造器的形参，
/// 信封里**不含**状态码（`error.rs` 的 `envelope_shape_matches_openai` 用例锁定了形状）。
const STREAM_ERROR_PLACEHOLDER_STATUS: u16 = 502;

// ─── SSE 分帧 ────────────────────────────────────────────────────────────────

/// SSE 分帧器：把上游字节流切成完整事件。
///
/// 只做「切事件」这一件事：认三种行结束、跳过注释行、给出事件原文。
/// 字段解析在 `ChatStreamConverter` 里做（分帧不碰协议语义）。
///
/// 事件边界是**空行**（连续两个行结束符），**不是**网络分片：跨 chunk 的半个事件
/// 会一直留在缓冲里，直到凑齐。
#[derive(Debug)]
pub(crate) struct SseFramer {
    /// 还没被取走的字节。
    buffer: Vec<u8>,
    /// 当前事件在 `buffer` 里的起点。
    event_start: usize,
    /// 当前事件内容的结束位置（最后一个非空行的行结束符位置）。
    event_end: usize,
    /// 当前行内容的起点。
    line_start: usize,
    /// 扫描位置。
    cursor: usize,
    /// 上一个行结束符是**末尾的裸 `\r`**（按裸 `\r` 收了）：紧跟着的 `\n` 归它。
    bare_cr_tail: bool,
    /// 单事件字节上限。
    max_event_bytes: usize,
}

impl SseFramer {
    /// 常规分帧器：单事件上限 64 MiB。
    pub(crate) fn new() -> Self {
        Self::with_max_event_bytes(MAX_EVENT_BYTES)
    }

    /// 指定单事件上限的分帧器（测试用小上限，不去真的造 64 MiB）。
    pub(crate) fn with_max_event_bytes(max_event_bytes: usize) -> Self {
        Self {
            buffer: Vec::new(),
            event_start: 0,
            event_end: 0,
            line_start: 0,
            cursor: 0,
            bare_cr_tail: false,
            max_event_bytes,
        }
    }

    /// 追加上游字节。
    pub(crate) fn push(&mut self, bytes: &[u8]) {
        self.buffer.extend_from_slice(bytes);
    }

    /// 取下一个完整事件（**不含**结尾的分隔空行）。
    ///
    /// 没有完整事件时返回 `None`（等更多字节）。单事件超上限 → 报错（上游异常，流必须停）。
    pub(crate) fn next_block(&mut self) -> Result<Option<String>, StreamError> {
        match self.scan() {
            Some((content_end, next_start)) => {
                if content_end - self.event_start > self.max_event_bytes {
                    return Err(StreamError::EventTooLarge {
                        limit: self.max_event_bytes,
                    });
                }
                let start = self.event_start;
                let text = decode(&self.buffer[start..content_end]);
                self.event_start = next_start;
                self.event_end = next_start;
                self.line_start = next_start;
                self.cursor = next_start;
                self.compact();
                Ok(Some(text))
            }
            None => {
                if self.buffer.len() - self.event_start > self.max_event_bytes {
                    return Err(StreamError::EventTooLarge {
                        limit: self.max_event_bytes,
                    });
                }
                Ok(None)
            }
        }
    }

    /// 取出尾部还没结束的事件（上游省略结尾空行时很常见）。
    pub(crate) fn take_tail(&mut self) -> Option<String> {
        let pending = &self.buffer[self.event_start..];
        if pending.is_empty() {
            return None;
        }
        let text = decode(pending);
        let trimmed = trim_line_terminator(&text);
        if trimmed.trim().is_empty() {
            return None;
        }
        Some(trimmed.to_string())
    }

    /// 找下一个事件边界。
    ///
    /// 返回 `(事件内容的结束位置, 下一个事件的起点)`；没有完整边界时返回 `None`。
    fn scan(&mut self) -> Option<(usize, usize)> {
        // 上一个行结束符可能是 `\r\n`：紧跟着的 `\n` 归它，不另起一行。
        if self.bare_cr_tail && self.cursor < self.buffer.len() {
            self.bare_cr_tail = false;
            if self.buffer[self.cursor] == b'\n' {
                self.cursor += 1;
                self.event_start = self.cursor;
                self.event_end = self.cursor;
                self.line_start = self.cursor;
            }
        }
        while self.cursor < self.buffer.len() {
            let Some(offset) = self.buffer[self.cursor..]
                .iter()
                .position(|byte| *byte == b'\n' || *byte == b'\r')
            else {
                // 这一行还没结束：等下一个字节。
                self.cursor = self.buffer.len();
                return None;
            };
            let terminator_at = self.cursor + offset;
            let terminator_len = if self.buffer[terminator_at] == b'\n' {
                1
            } else {
                match self.buffer.get(terminator_at + 1) {
                    Some(b'\n') => 2,
                    Some(_) => 1,
                    None => {
                        // 末尾的裸 `\r`：可能是 `\r\n`，等下一个字节再判断。
                        if terminator_at != self.line_start {
                            // 这一行还没定：不能收事件，等下一个字节。
                            self.cursor = terminator_at;
                            return None;
                        }
                        // 空行：事件内容已经确定（结束于上一行的行结束符），
                        // 只有「下一个事件从哪儿开始」还差一个字节——先按裸 `\r` 收，
                        // 下个字节是 `\n` 的话再归给上一个行结束符。
                        let content_end = self.event_end;
                        self.bare_cr_tail = true;
                        return Some((content_end, terminator_at + 1));
                    }
                }
            };
            let after = terminator_at + terminator_len;
            if terminator_at == self.line_start {
                // 空行 = 事件边界。
                return Some((self.event_end, after));
            }
            // 非空行：事件内容到这一行的行结束符之前。
            self.event_end = terminator_at;
            self.line_start = after;
            self.cursor = after;
        }
        None
    }

    /// 丢掉已消费的前缀，保持下标是相对值。
    fn compact(&mut self) {
        if self.event_start == 0 {
            return;
        }
        self.buffer.drain(..self.event_start);
        self.event_end -= self.event_start;
        self.line_start -= self.event_start;
        self.cursor -= self.event_start;
        self.event_start = 0;
    }
}

/// 事件字节 → 文本。非法 UTF-8 走有损替换（U+FFFD）：不让一个坏字节毁掉整条流，
/// 解析不成的事件会记诊断、不产 chunk。
fn decode(bytes: &[u8]) -> String {
    String::from_utf8_lossy(bytes).into_owned()
}

/// 去掉末尾的一个行结束符。
fn trim_line_terminator(text: &str) -> &str {
    if let Some(rest) = text.strip_suffix("\r\n") {
        rest
    } else if let Some(rest) = text.strip_suffix('\n') {
        rest
    } else if let Some(rest) = text.strip_suffix('\r') {
        rest
    } else {
        text
    }
}

/// 按 SSE 的三种行结束（`\r\n` / `\n` / 裸 `\r`）拆行。
fn split_lines(text: &str) -> Vec<&str> {
    let bytes = text.as_bytes();
    let mut lines = Vec::new();
    let mut start = 0;
    let mut index = 0;
    while index < bytes.len() {
        match bytes[index] {
            b'\n' => {
                lines.push(&text[start..index]);
                index += 1;
                start = index;
            }
            b'\r' => {
                lines.push(&text[start..index]);
                index += 1;
                if bytes.get(index) == Some(&b'\n') {
                    index += 1;
                }
                start = index;
            }
            _ => index += 1,
        }
    }
    lines.push(&text[start..]);
    lines
}

/// 取出事件里的 `data` 载荷。
///
/// 按 SSE 规范：注释行（`:` 开头）跳过；`field: value` 与 `field:value` 都认
/// （值前的**一个**空格去掉）；多条 `data:` 行用 `\n` 连接。没有 `data` 字段时是 `None`。
pub(crate) fn extract_data(block: &str) -> Option<String> {
    let mut data_lines: Vec<&str> = Vec::new();
    for line in split_lines(block) {
        if line.is_empty() || line.starts_with(':') {
            continue;
        }
        let (field, value) = match line.find(':') {
            Some(position) => {
                let value = &line[position + 1..];
                (&line[..position], value.strip_prefix(' ').unwrap_or(value))
            }
            None => (line, ""),
        };
        if field == "data" {
            data_lines.push(value);
        }
    }
    if data_lines.is_empty() {
        return None;
    }
    Some(data_lines.join("\n"))
}

/// 流的结局。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StreamOutcome {
    /// 还在进行中。
    Running,
    /// 正常结束：上游发了 `message_stop`。
    Finished,
    /// 出错：上游 `error` 事件 / 分帧失败 / 提前断流。
    Failed,
}

/// 流式转换的失败原因。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum StreamError {
    /// 单个上游事件超过上限：上游异常，流必须停。
    EventTooLarge {
        /// 上限字节数。
        limit: usize,
    },
    /// 上游流中途的 `error` 事件：中断流（不补造终止 chunk、不补 `[DONE]`）。
    UpstreamError {
        /// 上游的 `error.type`，原样。
        error_type: String,
        /// 上游的 `error.message`，**URL 已遮蔽**（与响应侧同一个遮蔽函数）。
        message: String,
        /// 上游的 `error.code`，原样（可缺）。
        code: Option<String>,
    },
    /// 上游在 `message_stop` 之前断流：截断（不补造）。
    Truncated,
    /// 下游 chunk 序列化失败。防御性分支：当前 chunk 结构里没有不可序列化的内容。
    Serialization,
}

impl StreamError {
    /// 失败时给客户端的 OpenAI 错误信封。
    ///
    /// 上游 `error` 事件：保留 message（遮蔽后）与 code，`error.type` 走
    /// `error::from_upstream`——与响应侧**同一个**映射，两处不可能漂移。
    /// 其余失败没有上游原文可留，用固定文案（不编造上游原文）。
    ///
    /// 信封里**没有状态码**：流中途响应头早已发出，状态码无处安放，客户端也读不到。
    pub fn envelope(&self) -> ChatErrorEnvelope {
        match self {
            Self::UpstreamError {
                error_type,
                message,
                code,
            } => {
                from_upstream(
                    STREAM_ERROR_PLACEHOLDER_STATUS,
                    &UpstreamError {
                        error_type: error_type.clone(),
                        message: message.clone(),
                        code: code.clone(),
                        unknown: Map::new(),
                    },
                )
                .envelope
            }
            Self::EventTooLarge { limit } => ChatErrorEnvelope::of(
                OpenAiErrorType::Api,
                format!("upstream event exceeded the {limit}-byte limit"),
            ),
            Self::Truncated => ChatErrorEnvelope::of(
                OpenAiErrorType::Api,
                "upstream stream ended before completion",
            ),
            Self::Serialization => ChatErrorEnvelope::of(
                OpenAiErrorType::Api,
                "failed to serialize a downstream chunk",
            ),
        }
    }

    /// 失败帧：`data: {"error":{…}}\n\n`。
    ///
    /// WP05 的接法：写完 `StreamFeed::Failed` 里已有事件的帧之后写这一帧，然后**关流**——
    /// 不补终止 chunk、不补 `[DONE]`。
    pub fn error_frame(&self) -> String {
        let json = serde_json::to_string(&self.envelope()).unwrap_or_else(|_| {
            // 信封只含字符串与 null，序列化不可能失败；真失败了也不能让流挂住。
            r#"{"error":{"message":"upstream stream failed","type":"api_error","param":null,"code":null}}"#
                .to_string()
        });
        format!("data: {json}\n\n")
    }
}

/// 一条上游事件的转换产物。
#[derive(Debug, Clone, PartialEq)]
pub struct StreamEvent {
    /// 上游事件的**原始文本**（不含结尾的分隔空行）。
    ///
    /// WP05 拿它喂既有的 `usage::stream::StreamUsageAccumulator`（后面补 `"\n\n"`
    /// 再 `push`），所以这里交出去的是**原文**，不是解析后的结构。
    pub raw: String,
    /// 转换出的下游 SSE 帧。每帧形如 `data: {json}\n\n`。
    pub frames: Vec<String>,
}

/// 一次喂入（或一次收尾）的产出。
#[derive(Debug, Clone, PartialEq)]
pub enum StreamFeed {
    /// 正常推进。
    Events(Vec<StreamEvent>),
    /// 出错：先前产出的事件**照常发出去**，然后流必须停。
    Failed {
        /// 出错前已经产出的事件。
        events: Vec<StreamEvent>,
        /// 停流的原因。
        error: StreamError,
    },
}

/// 合并两份用量：**后出现的非空字段覆盖先出现的**。
///
/// 上游在 `message_start` 报输入 token、在 `message_delta` 报输出 token，
/// 两份拼起来才是完整的用量。
pub(crate) fn merge_usage(base: &mut Usage, incoming: &Usage) {
    if incoming.input_tokens.is_some() {
        base.input_tokens = incoming.input_tokens;
    }
    if incoming.output_tokens.is_some() {
        base.output_tokens = incoming.output_tokens;
    }
    if incoming.cache_read_input_tokens.is_some() {
        base.cache_read_input_tokens = incoming.cache_read_input_tokens;
    }
    if incoming.cache_creation_input_tokens.is_some() {
        base.cache_creation_input_tokens = incoming.cache_creation_input_tokens;
    }
    // 未建模字段也要带过来：`output_tokens_details`（推理 token）只在
    // `message_delta.usage` 里出现，`message_start` 那份没有它。漏掉就永远拿不到。
    // 后到的覆盖先到的，与上面几个字段「最新值」的口径一致。
    for (key, value) in &incoming.unknown {
        base.unknown.insert(key.clone(), value.clone());
    }
}
