//! 流式转换：Anthropic Messages 流 → OpenAI `chat.completion.chunk` 流。
//!
//! 两层，各管一件事：
//! - **分帧**（`SseFramer`）：把上游字节流切成完整 SSE 事件。三种行结束
//!   （`\r\n` / `\n` / 裸 `\r`）都认；注释行跳过；跨 chunk 的 UTF-8 多字节不丢；
//!   单事件 64 MiB 上限（超了判上游异常，流必须停）；尾部没有空行的最后一个事件
//!   也认（上游省略结尾空行很常见）。
//!   分帧器移植自 cc-switch 的 `src-tauri/src/proxy/sse.rs`（MIT），按
//!   `design/rust-设计原则.md` 重写了命名与注释，只保留**严格报错**这一种模式
//!   （参考实现还有「有界丢弃」模式，本项目要的是超限即停）。
//! - **转换**（`ChatStreamConverter`）：把每个上游事件转成零个或多个下游 SSE 帧。
//!
//! 口径（每条都有用例）：
//! - `message_start` → 首块（`delta.role = "assistant"`）；`id` 取
//!   `message_start.message.id`、`model` 取 `message_start.message.model`（缺失回退请求模型）；
//! - 文本 `content_block_delta` → `delta.content` 增量；
//! - `thinking_delta` → `delta.reasoning_content` 增量；`signature_delta` **忽略**；
//! - `tool_use` 的 `content_block_start` → `delta.tool_calls[0]`（带 index / id / type /
//!   function.name，首块的 `function.arguments` 是**空串**）；`input_json_delta` → 只带
//!   `function.arguments` 增量；
//! - `content_block_stop` 与 `ping` **不产 chunk**；
//! - `message_delta` → 带 `finish_reason` 的终止 chunk；`include_usage` 为真时再发一个
//!   只含 `usage`、`choices` 为空数组的 chunk；
//! - `message_stop` → `data: [DONE]`。
//!
//! **不补造**（T016）：没有任何一条路径会凭空造出成功 chunk。
//! - 上游在 `message_stop` 之前断流 → 不补 `[DONE]`、不补终止 chunk（只记诊断 + 标记出错）；
//! - 上游流中途 `error` 事件 → 中断流，不补终止 chunk、不补 `[DONE]`；
//! - **失败要说出来**：任何失败都交出一帧 OpenAI 错误信封（`data: {"error":{…}}`，
//!   见 `StreamError::error_frame`）。上游 `error` 事件保留 message 原文（URL 遮蔽）
//!   与 code，`error.type` 走与响应侧同一个映射；截断 / 超限没有上游原文可留，用固定文案。
//!   不发这一帧的话，客户端只看到一条没有 `[DONE]` 的流，多数客户端会当正常读完——
//!   那是静默伪造成功。
//!
//! 工具序号用**稠密映射**（内容块 index → 连续工具序号）：Anthropic 的内容块 index
//! 可能是 0=text、1=tool_use，直接当工具序号会在客户端的工具数组里留空洞。
//!
//! 用量：`message_start` 给输入 token、`message_delta` 给输出 token，两份合并后用
//! `response::convert_usage` 转成 OpenAI 语义（与非流式同一个口径）。观测侧的
//! `usage::stream::StreamUsageAccumulator` 由 WP05 拿本模块交出的**事件原文**去喂。

use std::collections::HashMap;

use serde::Serialize;
use serde_json::{Map, Value};

use super::response::{
    convert_usage, ChatUsage, DIAG_CONTENT_BLOCK_IGNORED, DIAG_REDACTED_THINKING_DROPPED,
    DIAG_STOP_SEQUENCE_DROPPED, DIAG_THINKING_MAPPED, DIAG_UPSTREAM_ERROR_URL_MASKED,
    ROLE_ASSISTANT,
};
use crate::wire::anthropic::{
    ContentBlock, ContentBlockDelta, KnownEvent, MessageDelta, MessagesEvent, MessagesResponse,
    Usage,
};
use crate::wire::diagnostics::{Diagnostic, DiagnosticLevel};
use crate::wire::framing::{
    extract_data, merge_usage, SseFramer, StreamError, StreamEvent, StreamFeed, StreamOutcome,
};
use crate::wire::mapping;
use crate::wire::util::{mask_upstream_urls, unix_now};

// ─── 诊断代码 ────────────────────────────────────────────────────────────────
//
// 全部是 `&'static str` 常量（与 `mapping.rs` / `diagnostics.rs` / `response.rs` 同一套
// 写法）：稳定、可 grep、不随文案变化。**流式独有的**代码定义在这里——
// `diagnostics.rs` / `response.rs` 属已批准的 WP02 / WP03，不动。
// 能复用的现成代码直接复用（`redacted_thinking_dropped` / `thinking_mapped_to_reasoning_content` /
// `content_block_ignored` / `stop_sequence_dropped`）。

/// 上游事件类型不认识，或事件体解析不成已知事件：被忽略，但留痕（静默丢字段是红线）。
pub const DIAG_UNKNOWN_EVENT: &str = "unknown_event";
/// `signature_delta` 没有 OpenAI 对应字段：忽略，不产 chunk。
pub const DIAG_SIGNATURE_DELTA_IGNORED: &str = "signature_delta_ignored";
/// 上游 `message_start` 没给 `id`：chunk 的 `id` 用空串（**不编造** id）。
pub const DIAG_MISSING_MESSAGE_ID: &str = "missing_message_id";
/// 工具调用缺 `id`：用空串（**不编造** id）。
pub const DIAG_MISSING_TOOL_CALL_ID: &str = "missing_tool_call_id";
/// 工具调用缺 `name`：用空串（**不编造**名字）。
pub const DIAG_MISSING_TOOL_CALL_NAME: &str = "missing_tool_call_name";
/// `input_json_delta` 对应的内容块不是工具调用：增量被丢弃（**不编造**工具序号）。
pub const DIAG_UNMAPPED_TOOL_BLOCK: &str = "unmapped_tool_block";
/// 上游在 `message_stop` 之前断流：截断，只记诊断、**不补造**。
pub const DIAG_STREAM_TRUNCATED: &str = "stream_truncated";
/// 上游发了 `message_stop` 但没有 `message_delta`：没有终止 chunk（**不补造**）。
pub const DIAG_MISSING_MESSAGE_DELTA: &str = "missing_message_delta";
/// 上游流中途的 `error` 事件：中断流（**不补造**终止 chunk 与 `[DONE]`）。
pub const DIAG_UPSTREAM_STREAM_ERROR: &str = "upstream_stream_error";
/// 单个上游事件超过 64 MiB：上游异常，流必须停。
pub const DIAG_EVENT_TOO_LARGE: &str = "event_too_large";

// ─── 常量 ────────────────────────────────────────────────────────────────────

/// 下游 chunk 的对象类型。
pub const OBJECT_CHAT_COMPLETION_CHUNK: &str = "chat.completion.chunk";

/// 下游流的结束帧。
const DONE_FRAME: &str = "data: [DONE]\n\n";

// ─── 下游 chunk 类型 ─────────────────────────────────────────────────────────

/// OpenAI 的流式 chunk（`chat.completion.chunk`）。
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ChatCompletionChunk {
    /// 响应 id：上游 `message_start.message.id` **原样**（缺失时是空串，不编造）。
    pub id: String,
    /// 对象类型，恒为 `chat.completion.chunk`。
    pub object: String,
    /// 创建时间：网关当前 Unix **秒**（整数）。
    pub created: u64,
    /// 实际服务的模型：上游给的上游优先，缺失回退请求模型。
    pub model: String,
    /// 候选列表。终止 chunk 有一个；usage chunk 是**空数组**。
    pub choices: Vec<ChatChunkChoice>,
    /// 用量。**只有 usage chunk 有**；其它 chunk 不带这个字段。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub usage: Option<ChatUsage>,
}

/// chunk 里的一个候选。
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ChatChunkChoice {
    /// 候选序号，恒为 0。
    pub index: u32,
    /// 增量内容。
    pub delta: ChatChunkDelta,
    /// 对数概率。本网关不产出，恒为 `null`。
    pub logprobs: Option<Value>,
    /// 结束原因。非终止 chunk 是 `null`。
    pub finish_reason: Option<String>,
}

/// chunk 的增量内容。
#[derive(Debug, Clone, PartialEq, Default, Serialize)]
pub struct ChatChunkDelta {
    /// 角色。只在首块出现（恒为 `assistant`）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub role: Option<String>,
    /// 文本增量。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub content: Option<String>,
    /// 思维链增量（上游 `thinking_delta`）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reasoning_content: Option<String>,
    /// 工具调用增量。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_calls: Option<Vec<ChatToolCallDelta>>,
}

/// 工具调用增量。
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ChatToolCallDelta {
    /// 工具序号（**稠密**：从 0 连续递增，与内容块 index 无关）。
    pub index: u32,
    /// 工具调用 id。只在首块出现（后续增量只带 arguments）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub id: Option<String>,
    /// 工具类型。只在首块出现（恒为 `function`）。
    #[serde(default, skip_serializing_if = "Option::is_none", rename = "type")]
    pub kind: Option<String>,
    /// 函数增量。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub function: Option<ChatFunctionDelta>,
}

/// 函数增量。
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ChatFunctionDelta {
    /// 函数名。只在首块出现。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub name: Option<String>,
    /// 参数增量（**字符串**）。首块是空串，后续是 JSON 片段。
    pub arguments: String,
}

// ─── 流状态 ──────────────────────────────────────────────────────────────────

/// 一条流的状态。**每条流一份**（原则 15：状态不共享）。
#[derive(Debug)]
struct ChatStreamState {
    /// 上游 `message_start` 给的响应 id。
    id: Option<String>,
    /// 上游 `message_start` 给的模型名。
    model: Option<String>,
    /// 客户端请求的模型名（上游没给模型时兜底）。
    request_model: Option<String>,
    /// 是否下发 usage chunk。
    include_usage: bool,
    /// 内容块 index → 稠密工具序号。
    tool_indexes: HashMap<u32, u32>,
    /// 下一个工具序号。
    next_tool_index: u32,
    /// 累计的上游用量（`message_start` + `message_delta` 合并）。
    usage: Usage,
    /// 是否已发终止 chunk。
    terminal_sent: bool,
    /// 是否已记过「thinking 映射」诊断（一条流只记一次，不按增量刷屏）。
    thinking_noted: bool,
    /// 流的结局。
    outcome: StreamOutcome,
    /// 本条流**所有 chunk 共用**的创建时间（Unix 秒）。
    ///
    /// 同一条流里不能跨秒变值：每帧各取一次当前时间会让客户端看到不一致的时间戳。
    created: u64,
}

impl ChatStreamState {
    fn new(request_model: Option<&str>, include_usage: bool) -> Self {
        Self {
            id: None,
            model: None,
            request_model: request_model.map(str::to_string),
            include_usage,
            tool_indexes: HashMap::new(),
            next_tool_index: 0,
            usage: Usage {
                input_tokens: None,
                output_tokens: None,
                cache_read_input_tokens: None,
                cache_creation_input_tokens: None,
                unknown: Map::new(),
            },
            terminal_sent: false,
            thinking_noted: false,
            outcome: StreamOutcome::Running,
            created: unix_now(),
        }
    }
}

// ─── 转换产物 ────────────────────────────────────────────────────────────────

// ─── 转换器 ──────────────────────────────────────────────────────────────────

/// 流式转换状态机。**每条流一个实例**（原则 15）。
///
/// 用法（WP05）：
/// 1. 拿到上游字节就 `feed` 一次，把吐出的帧写给客户端；
/// 2. 每个事件的 `raw` 喂给 `usage::stream::StreamUsageAccumulator`；
/// 3. 上游 EOF 时调 `finish` 一次；
/// 4. 用 `is_finished` / `is_failed` 判断该走「正常收尾」还是「按上游异常收尾」。
#[derive(Debug)]
pub struct ChatStreamConverter {
    /// 分帧器。
    framer: SseFramer,
    /// 流状态。
    state: ChatStreamState,
    /// 累计诊断（WP05 用 `take_diagnostics` 取走）。
    diagnostics: Vec<Diagnostic>,
}

impl ChatStreamConverter {
    /// 建一个转换器。
    ///
    /// - `request_model`：客户端请求的模型名（上游没给模型时兜底）；
    /// - `include_usage`：客户端要了 `stream_options.include_usage`。
    pub fn new(request_model: Option<&str>, include_usage: bool) -> Self {
        Self {
            framer: SseFramer::new(),
            state: ChatStreamState::new(request_model, include_usage),
            diagnostics: Vec::new(),
        }
    }

    /// 喂入上游原始字节（明文）。
    ///
    /// **不整体缓冲**：上游产生可转发字节后立刻吐出下游帧（NFR-002）。
    pub fn feed(&mut self, bytes: &[u8]) -> StreamFeed {
        let mut events = Vec::new();
        if self.state.outcome != StreamOutcome::Running {
            // 已经结束或已经出错：不再产出任何东西（不补造）。
            return StreamFeed::Events(events);
        }
        self.framer.push(bytes);
        loop {
            let block = match self.framer.next_block() {
                Ok(Some(block)) => block,
                Ok(None) => break,
                Err(error) => {
                    if matches!(error, StreamError::EventTooLarge { .. }) {
                        self.note(DIAG_EVENT_TOO_LARGE, "event", DiagnosticLevel::Error);
                    }
                    self.state.outcome = StreamOutcome::Failed;
                    return StreamFeed::Failed { events, error };
                }
            };
            match self.convert_block(&block) {
                Ok(frames) => events.push(StreamEvent { raw: block, frames }),
                Err(error) => {
                    // 上游 `error` 事件：中断流。事件原文照样交出去（用量累加器要看），
                    // 但**不补造**终止 chunk、不补造 `[DONE]`。
                    self.state.outcome = StreamOutcome::Failed;
                    events.push(StreamEvent {
                        raw: block,
                        frames: Vec::new(),
                    });
                    return StreamFeed::Failed { events, error };
                }
            }
            if self.state.outcome != StreamOutcome::Running {
                break;
            }
        }
        StreamFeed::Events(events)
    }

    /// 上游 EOF：处理尾部事件并收尾。
    ///
    /// **不补造**：没收到 `message_stop` 就不发 `[DONE]`，没收到 `message_delta`
    /// 就不发终止 chunk。截断只记诊断 + 标记出错。
    pub fn finish(&mut self) -> StreamFeed {
        let mut events = Vec::new();
        if self.state.outcome != StreamOutcome::Running {
            return StreamFeed::Events(events);
        }
        if let Some(tail) = self.framer.take_tail() {
            match self.convert_block(&tail) {
                Ok(frames) => events.push(StreamEvent { raw: tail, frames }),
                Err(error) => {
                    self.state.outcome = StreamOutcome::Failed;
                    events.push(StreamEvent {
                        raw: tail,
                        frames: Vec::new(),
                    });
                    return StreamFeed::Failed { events, error };
                }
            }
        }
        if self.state.outcome == StreamOutcome::Running {
            // 上游没发 `message_stop` 就断了：截断。**不补造** `[DONE]`。
            self.diagnostics.push(Diagnostic::new(
                DIAG_STREAM_TRUNCATED,
                "stream",
                DiagnosticLevel::Error,
            ));
            self.state.outcome = StreamOutcome::Failed;
            return StreamFeed::Failed {
                events,
                error: StreamError::Truncated,
            };
        }
        StreamFeed::Events(events)
    }

    /// 流的结局。
    pub fn outcome(&self) -> StreamOutcome {
        self.state.outcome
    }

    /// 是否已正常结束（上游发了 `message_stop`）。
    pub fn is_finished(&self) -> bool {
        self.state.outcome == StreamOutcome::Finished
    }

    /// 是否已出错（上游错误 / 分帧失败 / 提前断流）。
    pub fn is_failed(&self) -> bool {
        self.state.outcome == StreamOutcome::Failed
    }

    /// 取走累计的诊断（WP05 落盘用）。
    pub fn take_diagnostics(&mut self) -> Vec<Diagnostic> {
        std::mem::take(&mut self.diagnostics)
    }

    /// 一个上游事件 → 下游帧。
    fn convert_block(&mut self, block: &str) -> Result<Vec<String>, StreamError> {
        let Some(payload) = extract_data(block) else {
            // 没有 `data` 字段（纯注释行）：没有载荷，也没有帧。
            return Ok(Vec::new());
        };
        let event = match serde_json::from_str::<MessagesEvent>(&payload) {
            Ok(event) => event,
            Err(_) => {
                self.note(DIAG_UNKNOWN_EVENT, "event", DiagnosticLevel::Warn);
                return Ok(Vec::new());
            }
        };
        match event {
            MessagesEvent::Unknown(_) => {
                self.note(DIAG_UNKNOWN_EVENT, "event", DiagnosticLevel::Warn);
                Ok(Vec::new())
            }
            MessagesEvent::Known(known) => self.convert_event(*known),
        }
    }

    /// 一个已知事件 → 下游帧。
    fn convert_event(&mut self, event: KnownEvent) -> Result<Vec<String>, StreamError> {
        match event {
            KnownEvent::MessageStart { message } => self.on_message_start(message),
            KnownEvent::ContentBlockStart {
                index,
                content_block,
            } => self.on_content_block_start(index, content_block),
            KnownEvent::ContentBlockDelta { index, delta } => {
                self.on_content_block_delta(index, delta)
            }
            // 内容块结束：不产 chunk。
            KnownEvent::ContentBlockStop { .. } => Ok(Vec::new()),
            KnownEvent::MessageDelta { delta, usage } => self.on_message_delta(delta, usage),
            KnownEvent::MessageStop => {
                if !self.state.terminal_sent {
                    // 上游直接结束、没有终止 chunk：**不补造**，只留痕。
                    self.note(DIAG_MISSING_MESSAGE_DELTA, "stream", DiagnosticLevel::Warn);
                }
                self.state.outcome = StreamOutcome::Finished;
                Ok(vec![DONE_FRAME.to_string()])
            }
            // 心跳：不产 chunk，也不阻塞后续事件。
            KnownEvent::Ping => Ok(Vec::new()),
            KnownEvent::Error { error } => {
                self.note(
                    DIAG_UPSTREAM_STREAM_ERROR,
                    "error.type",
                    DiagnosticLevel::Error,
                );
                // message 保留原文，只遮蔽 URL（与响应侧同一个遮蔽函数）。
                let (message, masked) = mask_upstream_urls(&error.message);
                if masked {
                    self.note(
                        DIAG_UPSTREAM_ERROR_URL_MASKED,
                        "error.message",
                        DiagnosticLevel::Info,
                    );
                }
                let mapped = mapping::upstream_error_type(&error.error_type);
                if let Some(code) = mapped.diagnostic {
                    self.note(code, "error.type", DiagnosticLevel::Warn);
                }
                Err(StreamError::UpstreamError {
                    error_type: error.error_type,
                    message,
                    code: error.code,
                })
            }
        }
    }

    /// `message_start`：记 id / model / 输入 token，并发首块（只带角色）。
    fn on_message_start(&mut self, message: MessagesResponse) -> Result<Vec<String>, StreamError> {
        self.state.id = message.id.clone();
        self.state.model = message.model.clone();
        if message.id.is_none() {
            self.note(DIAG_MISSING_MESSAGE_ID, "message.id", DiagnosticLevel::Warn);
        }
        if let Some(usage) = &message.usage {
            merge_usage(&mut self.state.usage, usage);
        }
        let frame = self.delta_frame(ChatChunkDelta {
            role: Some(ROLE_ASSISTANT.to_string()),
            ..ChatChunkDelta::default()
        })?;
        Ok(vec![frame])
    }

    /// `content_block_start`：工具块发首块；文本 / 思维链块的起始内容非空时也要发。
    fn on_content_block_start(
        &mut self,
        index: u32,
        content_block: ContentBlock,
    ) -> Result<Vec<String>, StreamError> {
        let ContentBlock {
            kind,
            text,
            id,
            name,
            thinking,
            ..
        } = content_block;
        match kind.as_str() {
            "tool_use" => {
                // 工具序号是**稠密**的：内容块 index 可能是 0=text、1=tool_use，
                // 直接拿内容块 index 当工具序号会在客户端的工具数组里留空洞。
                let tool_index = self.state.next_tool_index;
                self.state.next_tool_index += 1;
                self.state.tool_indexes.insert(index, tool_index);
                if id.is_none() {
                    self.note(
                        DIAG_MISSING_TOOL_CALL_ID,
                        "content_block.id",
                        DiagnosticLevel::Warn,
                    );
                }
                if name.is_none() {
                    self.note(
                        DIAG_MISSING_TOOL_CALL_NAME,
                        "content_block.name",
                        DiagnosticLevel::Warn,
                    );
                }
                let frame = self.delta_frame(ChatChunkDelta {
                    tool_calls: Some(vec![ChatToolCallDelta {
                        index: tool_index,
                        id,
                        kind: Some("function".to_string()),
                        function: Some(ChatFunctionDelta {
                            name,
                            // 首块的参数是**空串**：给 "{}" 会让客户端拼出 `{}{"a":1}`。
                            arguments: String::new(),
                        }),
                    }]),
                    ..ChatChunkDelta::default()
                })?;
                Ok(vec![frame])
            }
            "text" => match text {
                // 文本块的起始文本通常是空串；非空时不能丢。
                Some(text) if !text.is_empty() => {
                    let frame = self.delta_frame(ChatChunkDelta {
                        content: Some(text),
                        ..ChatChunkDelta::default()
                    })?;
                    Ok(vec![frame])
                }
                _ => Ok(Vec::new()),
            },
            "thinking" => match thinking {
                Some(thinking) if !thinking.is_empty() => {
                    let frame = self.delta_frame(ChatChunkDelta {
                        reasoning_content: Some(thinking),
                        ..ChatChunkDelta::default()
                    })?;
                    Ok(vec![frame])
                }
                _ => Ok(Vec::new()),
            },
            "redacted_thinking" => {
                // 没有明文，丢弃——不许伪装成思考文本。
                self.note(
                    DIAG_REDACTED_THINKING_DROPPED,
                    "content_block",
                    DiagnosticLevel::Warn,
                );
                Ok(Vec::new())
            }
            _ => {
                // 不认识的块类型：忽略但留痕（静默丢字段是红线）。
                self.note(
                    DIAG_CONTENT_BLOCK_IGNORED,
                    "content_block",
                    DiagnosticLevel::Warn,
                );
                Ok(Vec::new())
            }
        }
    }

    /// `content_block_delta`：文本 / 思维链 / 工具入参三类增量。
    fn on_content_block_delta(
        &mut self,
        index: u32,
        delta: ContentBlockDelta,
    ) -> Result<Vec<String>, StreamError> {
        let ContentBlockDelta {
            kind,
            text,
            partial_json,
            thinking,
            ..
        } = delta;
        match kind.as_str() {
            "text_delta" => {
                let Some(text) = text.filter(|value| !value.is_empty()) else {
                    return Ok(Vec::new());
                };
                let frame = self.delta_frame(ChatChunkDelta {
                    content: Some(text),
                    ..ChatChunkDelta::default()
                })?;
                Ok(vec![frame])
            }
            "thinking_delta" => {
                let Some(thinking) = thinking.filter(|value| !value.is_empty()) else {
                    return Ok(Vec::new());
                };
                if !self.state.thinking_noted {
                    self.state.thinking_noted = true;
                    self.note(
                        DIAG_THINKING_MAPPED,
                        "delta.thinking",
                        DiagnosticLevel::Info,
                    );
                }
                let frame = self.delta_frame(ChatChunkDelta {
                    reasoning_content: Some(thinking),
                    ..ChatChunkDelta::default()
                })?;
                Ok(vec![frame])
            }
            "input_json_delta" => {
                let Some(tool_index) = self.state.tool_indexes.get(&index).copied() else {
                    // 没有对应的工具块：丢弃这个增量（**不编造**工具序号）。
                    self.note(
                        DIAG_UNMAPPED_TOOL_BLOCK,
                        "delta.partial_json",
                        DiagnosticLevel::Warn,
                    );
                    return Ok(Vec::new());
                };
                let frame = self.delta_frame(ChatChunkDelta {
                    tool_calls: Some(vec![ChatToolCallDelta {
                        index: tool_index,
                        id: None,
                        kind: None,
                        function: Some(ChatFunctionDelta {
                            name: None,
                            // 参数增量**不设上限**：超长也不丢帧。
                            arguments: partial_json.unwrap_or_default(),
                        }),
                    }]),
                    ..ChatChunkDelta::default()
                })?;
                Ok(vec![frame])
            }
            "signature_delta" => {
                // 签名没有 OpenAI 对应字段：忽略，不产 chunk。
                self.note(
                    DIAG_SIGNATURE_DELTA_IGNORED,
                    "delta.signature",
                    DiagnosticLevel::Info,
                );
                Ok(Vec::new())
            }
            _ => {
                self.note(DIAG_UNKNOWN_EVENT, "delta", DiagnosticLevel::Warn);
                Ok(Vec::new())
            }
        }
    }

    /// `message_delta`：终止 chunk（带 `finish_reason`）+ 可选的 usage chunk。
    fn on_message_delta(
        &mut self,
        delta: MessageDelta,
        usage: Option<Usage>,
    ) -> Result<Vec<String>, StreamError> {
        if let Some(usage) = usage {
            merge_usage(&mut self.state.usage, &usage);
        }
        if delta.stop_sequence.is_some() {
            // OpenAI 的 chunk 没有对应字段，只能丢——但要留痕。
            self.note(
                DIAG_STOP_SEQUENCE_DROPPED,
                "delta.stop_sequence",
                DiagnosticLevel::Info,
            );
        }
        let mapped = mapping::finish_reason(delta.stop_reason.as_deref());
        if let Some(code) = mapped.diagnostic {
            self.note(code, "stop_reason", DiagnosticLevel::Warn);
        }
        self.state.terminal_sent = true;
        // 顺序固定：终止 chunk → usage chunk →（`message_stop` 时）`[DONE]`。
        let mut frames = vec![self.terminal_frame(mapped.value.as_str())?];
        if self.state.include_usage {
            frames.push(self.usage_frame()?);
        }
        Ok(frames)
    }

    /// 记一条诊断。
    fn note(&mut self, code: &'static str, path: &str, level: DiagnosticLevel) {
        self.diagnostics.push(Diagnostic::new(code, path, level));
    }

    /// 造一个带 delta 的 chunk 帧。
    fn delta_frame(&self, delta: ChatChunkDelta) -> Result<String, StreamError> {
        self.chunk_frame(
            vec![ChatChunkChoice {
                index: 0,
                delta,
                logprobs: None,
                finish_reason: None,
            }],
            None,
        )
    }

    /// 造终止 chunk（带 `finish_reason`）。
    fn terminal_frame(&self, finish_reason: &str) -> Result<String, StreamError> {
        self.chunk_frame(
            vec![ChatChunkChoice {
                index: 0,
                delta: ChatChunkDelta::default(),
                logprobs: None,
                finish_reason: Some(finish_reason.to_string()),
            }],
            None,
        )
    }

    /// 造 usage chunk：`choices` 是**空数组**，只带 `usage`。
    fn usage_frame(&self) -> Result<String, StreamError> {
        self.chunk_frame(Vec::new(), Some(convert_usage(&self.state.usage)))
    }

    /// 造一个下游 chunk 帧（`data: {json}\n\n`）。
    fn chunk_frame(
        &self,
        choices: Vec<ChatChunkChoice>,
        usage: Option<ChatUsage>,
    ) -> Result<String, StreamError> {
        let chunk = ChatCompletionChunk {
            id: self.state.id.clone().unwrap_or_default(),
            object: OBJECT_CHAT_COMPLETION_CHUNK.to_string(),
            created: self.state.created,
            model: self.model(),
            choices,
            usage,
        };
        let json = serde_json::to_string(&chunk).map_err(|_| StreamError::Serialization)?;
        Ok(format!("data: {json}\n\n"))
    }

    /// chunk 里的模型名：上游给的上游优先，缺失回退请求模型。
    fn model(&self) -> String {
        self.state
            .model
            .clone()
            .or_else(|| self.state.request_model.clone())
            .unwrap_or_default()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::wire::framing::MAX_EVENT_BYTES;
    use serde_json::json;

    /// 造一个上游流式事件（`event:` + `data:` 两行）。
    fn sse(event: &str, data: Value) -> String {
        format!("event: {event}\ndata: {data}\n\n")
    }

    /// 一条典型的上游流（文本）。
    fn text_stream() -> String {
        let mut out = sse(
            "message_start",
            json!({
                "type": "message_start",
                "message": {
                    "id": "msg_123",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-x",
                    "content": [],
                    "usage": {"input_tokens": 10, "output_tokens": 1}
                }
            }),
        );
        out.push_str(&sse(
            "content_block_start",
            json!({
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""}
            }),
        ));
        out.push_str(&sse(
            "content_block_delta",
            json!({
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "你好"}
            }),
        ));
        out.push_str(&sse(
            "content_block_stop",
            json!({"type": "content_block_stop", "index": 0}),
        ));
        out.push_str(&sse(
            "message_delta",
            json!({
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": null},
                "usage": {"output_tokens": 7}
            }),
        ));
        out.push_str(&sse("message_stop", json!({"type": "message_stop"})));
        out
    }

    /// 把一次喂入的产出摊平成帧列表。
    fn frames_of(events: Vec<StreamEvent>) -> Vec<String> {
        events.into_iter().flat_map(|event| event.frames).collect()
    }

    /// 喂几个分片，返回（帧，转换器）。中途失败会 panic（正常流不该失败）。
    fn run_bytes(parts: &[&[u8]], include_usage: bool) -> (Vec<String>, ChatStreamConverter) {
        let mut converter = ChatStreamConverter::new(Some("gpt-4o-mini"), include_usage);
        let mut frames = Vec::new();
        for part in parts {
            match converter.feed(part) {
                StreamFeed::Events(events) => frames.extend(frames_of(events)),
                StreamFeed::Failed { events, error } => {
                    frames.extend(frames_of(events));
                    panic!("不该失败：{error:?}");
                }
            }
        }
        (frames, converter)
    }

    /// 喂几个字符串分片，返回（帧，转换器）。
    fn run(parts: &[&str], include_usage: bool) -> (Vec<String>, ChatStreamConverter) {
        let bytes: Vec<&[u8]> = parts.iter().map(|part| part.as_bytes()).collect();
        run_bytes(&bytes, include_usage)
    }

    /// 取出 `data: {...}` 帧里的 JSON。
    fn frame_json(frame: &str) -> Value {
        assert!(frame.starts_with("data: "), "{frame}");
        assert!(frame.ends_with("\n\n"), "{frame}");
        let payload = frame.strip_prefix("data: ").expect("帧以 data: 开头");
        let payload = payload.strip_suffix("\n\n").expect("帧以空行结尾");
        serde_json::from_str(payload).expect("帧是合法 JSON")
    }

    /// 把帧里的 `created` 抹成固定值。
    ///
    /// 跨**实例**比对帧时不能让它参与：每个转换器实例在构造时各取一次当前秒，
    /// 两次运行跨秒时 `created` 会差 1——它不属于「分片无关性 / 行结束无关性」要验的东西。
    /// 流内一致性由 `created_is_identical_across_all_chunks` 单独验。
    fn normalize_created(frames: &[String]) -> Vec<String> {
        frames
            .iter()
            .map(|frame| {
                if frame.contains("[DONE]") {
                    return frame.clone();
                }
                let mut value = frame_json(frame);
                value["created"] = json!(0);
                format!("data: {value}\n\n")
            })
            .collect()
    }

    /// 诊断代码列表。
    fn codes(converter: &mut ChatStreamConverter) -> Vec<&'static str> {
        converter
            .take_diagnostics()
            .iter()
            .map(|diagnostic| diagnostic.code)
            .collect()
    }

    /// 文本增量 → `delta.content`；终止 chunk 带 `finish_reason`；结尾是 `[DONE]`。
    #[test]
    fn text_stream_becomes_chat_completion_chunks() {
        let stream = text_stream();
        let (frames, mut converter) = run(&[&stream], false);
        converter.finish();
        assert_eq!(frames.len(), 4);

        let first = frame_json(&frames[0]);
        assert_eq!(first["object"], json!("chat.completion.chunk"));
        assert_eq!(first["id"], json!("msg_123"));
        assert_eq!(first["model"], json!("claude-x"));
        assert_eq!(first["choices"][0]["index"], json!(0));
        assert_eq!(first["choices"][0]["delta"]["role"], json!("assistant"));
        assert_eq!(first["choices"][0]["finish_reason"], Value::Null);

        let second = frame_json(&frames[1]);
        assert_eq!(second["choices"][0]["delta"]["content"], json!("你好"));
        assert_eq!(second["choices"][0]["finish_reason"], Value::Null);

        let third = frame_json(&frames[2]);
        assert_eq!(third["choices"][0]["delta"], json!({}));
        assert_eq!(third["choices"][0]["finish_reason"], json!("stop"));

        assert_eq!(frames[3], "data: [DONE]\n\n");
        assert!(converter.is_finished());
        assert!(!converter.is_failed());
    }

    /// `ping` 不产 chunk，也不阻塞后续事件。
    #[test]
    fn ping_produces_no_chunk() {
        let stream = format!("{}{}", sse("ping", json!({"type": "ping"})), text_stream());
        let (frames, _) = run(&[&stream], false);
        assert_eq!(frames.len(), 4, "ping 不该产帧");
    }

    /// `thinking_delta` → `delta.reasoning_content`；`signature_delta` 忽略。
    #[test]
    fn thinking_delta_becomes_reasoning_content_and_signature_is_ignored() {
        let stream = format!(
            "{}{}{}",
            sse(
                "content_block_start",
                json!({
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "thinking", "thinking": ""}
                }),
            ),
            sse(
                "content_block_delta",
                json!({
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "thinking_delta", "thinking": "想一下"}
                }),
            ),
            sse(
                "content_block_delta",
                json!({
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "signature_delta", "signature": "abc"}
                }),
            ),
        );
        let (frames, mut converter) = run(&[&stream], false);
        assert_eq!(frames.len(), 1);
        assert_eq!(
            frame_json(&frames[0])["choices"][0]["delta"]["reasoning_content"],
            json!("想一下")
        );
        assert!(codes(&mut converter).contains(&DIAG_SIGNATURE_DELTA_IGNORED));
    }

    /// 工具调用增量拼成合法 JSON；工具序号是**稠密**的（内容块 index 1 → 工具序号 0）。
    #[test]
    fn tool_call_deltas_concatenate_into_valid_json() {
        let stream = format!(
            "{}{}{}{}",
            sse(
                "content_block_start",
                json!({
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""}
                }),
            ),
            sse(
                "content_block_start",
                json!({
                    "type": "content_block_start",
                    "index": 1,
                    "content_block": {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {}}
                }),
            ),
            sse(
                "content_block_delta",
                json!({
                    "type": "content_block_delta",
                    "index": 1,
                    "delta": {"type": "input_json_delta", "partial_json": "{\"city\":\""}
                }),
            ),
            sse(
                "content_block_delta",
                json!({
                    "type": "content_block_delta",
                    "index": 1,
                    "delta": {"type": "input_json_delta", "partial_json": "北京\"}"}
                }),
            ),
        );
        let (frames, _) = run(&[&stream], false);
        assert_eq!(frames.len(), 3);

        let first_tool = frame_json(&frames[0])["choices"][0]["delta"]["tool_calls"][0].clone();
        assert_eq!(
            first_tool["index"],
            json!(0),
            "工具序号必须稠密，不能用内容块 index"
        );
        assert_eq!(first_tool["id"], json!("toolu_1"));
        assert_eq!(first_tool["type"], json!("function"));
        assert_eq!(first_tool["function"]["name"], json!("get_weather"));
        assert_eq!(
            first_tool["function"]["arguments"],
            json!(""),
            "首块参数是空串"
        );

        let second = frame_json(&frames[1])["choices"][0]["delta"]["tool_calls"][0].clone();
        assert_eq!(second["index"], json!(0));
        assert_eq!(second["function"]["arguments"], json!("{\"city\":\""));
        assert!(second.get("id").is_none(), "增量不带 id");
        assert!(second.get("type").is_none(), "增量不带 type");

        let arguments: String = frames
            .iter()
            .map(|frame| {
                frame_json(frame)["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"]
                    .as_str()
                    .expect("参数是字符串")
                    .to_string()
            })
            .collect();
        assert_eq!(arguments, "{\"city\":\"北京\"}");
        let parsed: Value = serde_json::from_str(&arguments).expect("拼起来是合法 JSON");
        assert_eq!(parsed["city"], json!("北京"));
    }

    /// `include_usage` 为真时多一个 usage chunk（`choices` 是空数组），顺序在终止 chunk 之后。
    #[test]
    fn usage_chunk_appears_only_when_include_usage_is_true() {
        let stream = text_stream();

        let (with_usage, _) = run(&[&stream], true);
        assert_eq!(with_usage.len(), 5, "终止 chunk → usage chunk → [DONE]");
        let usage = frame_json(&with_usage[3]);
        assert_eq!(usage["choices"], json!([]));
        assert_eq!(usage["usage"]["prompt_tokens"], json!(10));
        assert_eq!(usage["usage"]["completion_tokens"], json!(7));
        assert_eq!(usage["usage"]["total_tokens"], json!(17));
        assert_eq!(with_usage[4], "data: [DONE]\n\n");

        let (without_usage, _) = run(&[&stream], false);
        assert_eq!(without_usage.len(), 4);
        assert!(
            frame_json(&without_usage[0]).get("usage").is_none(),
            "不下发 usage 时不许出现 usage 字段"
        );
    }

    /// usage chunk 用 OpenAI 语义：`prompt_tokens` 含缓存（与非流式同一个口径）。
    #[test]
    fn usage_chunk_uses_openai_prompt_token_semantics() {
        let stream = format!(
            "{}{}",
            sse(
                "message_start",
                json!({
                    "type": "message_start",
                    "message": {
                        "id": "m",
                        "model": "x",
                        "usage": {
                            "input_tokens": 10,
                            "cache_read_input_tokens": 4,
                            "cache_creation_input_tokens": 1
                        }
                    }
                }),
            ),
            sse(
                "message_delta",
                json!({
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn"},
                    "usage": {"output_tokens": 2}
                }),
            ),
        );
        let (frames, _) = run(&[&stream], true);
        let usage = frame_json(&frames[2])["usage"].clone();
        assert_eq!(usage["prompt_tokens"], json!(15));
        assert_eq!(usage["completion_tokens"], json!(2));
        assert_eq!(usage["total_tokens"], json!(17));
        assert_eq!(usage["prompt_tokens_details"]["cached_tokens"], json!(4));
    }

    /// 提前 EOF：不补 `[DONE]`、不补终止 chunk；状态标记为出错。
    #[test]
    fn early_eof_never_fabricates_done_or_terminal_chunk() {
        let stream = format!(
            "{}{}",
            sse(
                "message_start",
                json!({
                    "type": "message_start",
                    "message": {"id": "msg_1", "model": "m", "usage": {"input_tokens": 1}}
                }),
            ),
            sse(
                "content_block_delta",
                json!({
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "半句"}
                }),
            ),
        );
        let mut converter = ChatStreamConverter::new(Some("gpt-4o-mini"), false);
        let mut frames = Vec::new();
        match converter.feed(stream.as_bytes()) {
            StreamFeed::Events(events) => frames.extend(frames_of(events)),
            StreamFeed::Failed { events, .. } => frames.extend(frames_of(events)),
        }
        match converter.finish() {
            StreamFeed::Events(events) => frames.extend(frames_of(events)),
            StreamFeed::Failed { events, error } => {
                frames.extend(frames_of(events));
                assert_eq!(error, StreamError::Truncated);
            }
        }

        assert_eq!(frames.len(), 2, "只有 role 帧与文本帧");
        assert!(
            !frames
                .iter()
                .any(|frame| frame.contains("\"finish_reason\":\"stop\"")),
            "不许补造终止 chunk"
        );
        assert!(
            !frames.iter().any(|frame| frame.contains("[DONE]")),
            "不许补造 [DONE]"
        );
        assert!(converter.is_failed());
        assert!(!converter.is_finished());
        assert!(codes(&mut converter).contains(&DIAG_STREAM_TRUNCATED));
    }

    /// 上游流中途的 `error` 事件：中断流，不补终止 chunk、不补 `[DONE]`；
    /// message 原文保留（URL 遮蔽），失败帧是 OpenAI 错误信封。
    #[test]
    fn upstream_error_event_stops_the_stream_without_fabrication() {
        let stream = format!(
            "{}{}",
            sse(
                "message_start",
                json!({
                    "type": "message_start",
                    "message": {"id": "msg_1", "model": "m", "usage": {"input_tokens": 1}}
                }),
            ),
            sse(
                "error",
                json!({"type": "error", "error": {
                    "type": "overloaded_error",
                    "message": "boom at https://api.example.com/v1/messages?key=abc"
                }}),
            ),
        );
        let mut converter = ChatStreamConverter::new(Some("gpt-4o-mini"), false);
        let mut frames = Vec::new();
        let error = match converter.feed(stream.as_bytes()) {
            StreamFeed::Events(events) => {
                frames.extend(frames_of(events));
                None
            }
            StreamFeed::Failed { events, error } => {
                frames.extend(frames_of(events));
                Some(error)
            }
        };
        let error = error.expect("上游 error 事件必须让流失败");
        assert_eq!(
            error,
            StreamError::UpstreamError {
                error_type: "overloaded_error".to_string(),
                message: "boom at [redacted-url]".to_string(),
                code: None,
            }
        );
        assert_eq!(frames.len(), 1, "只有 role 帧");
        assert!(!frames.iter().any(|frame| frame.contains("[DONE]")));
        assert!(converter.is_failed());

        // 失败帧：OpenAI 错误信封，`overloaded_error` 映射成 `server_error`。
        let envelope = frame_json(&error.error_frame());
        assert_eq!(envelope["error"]["type"], json!("server_error"));
        assert_eq!(
            envelope["error"]["message"],
            json!("boom at [redacted-url]")
        );
        assert_eq!(envelope["error"]["param"], Value::Null);
        assert_eq!(envelope["error"]["code"], Value::Null);

        let noted = codes(&mut converter);
        assert!(noted.contains(&DIAG_UPSTREAM_STREAM_ERROR));
        assert!(noted.contains(&DIAG_UPSTREAM_ERROR_URL_MASKED));
    }

    /// 截断（提前 EOF）的失败帧：固定文案 + `api_error`，不补 `[DONE]`。
    #[test]
    fn truncated_stream_error_frame_is_fixed_copy_without_done() {
        let mut converter = ChatStreamConverter::new(Some("m"), false);
        let error = match converter.finish() {
            StreamFeed::Events(_) => panic!("没有任何事件就 EOF 必须判截断"),
            StreamFeed::Failed { error, .. } => error,
        };
        assert_eq!(error, StreamError::Truncated);
        let frame = error.error_frame();
        assert!(!frame.contains("[DONE]"), "失败帧不许补 [DONE]");
        let envelope = frame_json(&frame);
        assert_eq!(envelope["error"]["type"], json!("api_error"));
        assert_eq!(
            envelope["error"]["message"],
            json!("upstream stream ended before completion")
        );
    }

    /// 单事件超限：失败之外还要留痕（`event_too_large` 诊断）。
    #[test]
    fn oversized_event_records_diagnostic() {
        let mut converter = ChatStreamConverter::new(Some("m"), false);
        converter.framer = SseFramer::with_max_event_bytes(64);
        let huge = format!("data: {}\n\n", "x".repeat(200));
        assert!(matches!(
            converter.feed(huge.as_bytes()),
            StreamFeed::Failed {
                error: StreamError::EventTooLarge { limit: 64 },
                ..
            }
        ));
        assert!(codes(&mut converter).contains(&DIAG_EVENT_TOO_LARGE));
        let envelope = frame_json(&StreamError::EventTooLarge { limit: 64 }.error_frame());
        assert_eq!(envelope["error"]["type"], json!("api_error"));
    }

    /// 同一条流里所有 chunk 的 `created` 是同一个值（不跨秒变值）。
    #[test]
    fn created_is_identical_across_all_chunks() {
        let (frames, _) = run(&[&text_stream()], true);
        let created: Vec<Value> = frames
            .iter()
            .filter(|frame| frame.contains("\"chat.completion.chunk\""))
            .map(|frame| frame_json(frame)["created"].clone())
            .collect();
        assert_eq!(created.len(), 4, "role / 文本 / 终止 / usage 四个 chunk");
        assert!(
            created.windows(2).all(|pair| pair[0] == pair[1]),
            "created 必须全流一致：{created:?}"
        );
    }

    /// 超长 `arguments` 增量不丢帧、不设上限。
    #[test]
    fn long_arguments_are_not_truncated() {
        let long = "x".repeat(200_000);
        let stream = format!(
            "{}{}",
            sse(
                "content_block_start",
                json!({
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "tool_use", "id": "toolu_1", "name": "f", "input": {}}
                }),
            ),
            sse(
                "content_block_delta",
                json!({
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "input_json_delta", "partial_json": long}
                }),
            ),
        );
        let (frames, _) = run(&[&stream], false);
        assert_eq!(frames.len(), 2);
        let arguments = frame_json(&frames[1])["choices"][0]["delta"]["tool_calls"][0]["function"]
            ["arguments"]
            .as_str()
            .expect("参数是字符串")
            .to_string();
        assert_eq!(arguments.len(), long.len(), "参数不许被截断");
    }

    /// 单事件超过上限 → 上游异常，流必须停。
    #[test]
    fn oversized_event_fails_the_stream() {
        let mut converter = ChatStreamConverter::new(Some("m"), false);
        converter.framer = SseFramer::with_max_event_bytes(64);
        let huge = format!("data: {}\n\n", "x".repeat(200));
        match converter.feed(huge.as_bytes()) {
            StreamFeed::Failed { error, .. } => {
                assert_eq!(error, StreamError::EventTooLarge { limit: 64 });
            }
            StreamFeed::Events(_) => panic!("超限必须失败"),
        }
        assert!(converter.is_failed());
    }

    /// 单事件上限就是 64 MiB。
    #[test]
    fn event_limit_is_64_mib() {
        assert_eq!(MAX_EVENT_BYTES, 64 * 1024 * 1024);
    }

    /// 事件被拆成任意分片，产出的帧完全一样。
    #[test]
    fn split_at_any_boundary_produces_the_same_frames() {
        let stream = text_stream();
        let bytes = stream.as_bytes();
        let (expected, _) = run(&[&stream], true);

        for split in 0..=bytes.len() {
            let (frames, _) = run_bytes(&[&bytes[..split], &bytes[split..]], true);
            assert_eq!(
                normalize_created(&frames),
                normalize_created(&expected),
                "切在 {split}"
            );
        }

        // 一个字节一个字节地喂
        let mut converter = ChatStreamConverter::new(Some("gpt-4o-mini"), true);
        let mut frames = Vec::new();
        for byte in bytes {
            match converter.feed(std::slice::from_ref(byte)) {
                StreamFeed::Events(events) => frames.extend(frames_of(events)),
                StreamFeed::Failed { events, .. } => frames.extend(frames_of(events)),
            }
        }
        assert_eq!(
            normalize_created(&frames),
            normalize_created(&expected),
            "逐字节喂必须一样"
        );
    }

    /// 三种行结束都认（`\r\n` / `\n` / 裸 `\r`）。
    #[test]
    fn three_line_endings_are_accepted() {
        let base = text_stream();
        let (expected, _) = run(&[&base], false);
        for (name, stream) in [
            ("crlf", base.replace('\n', "\r\n")),
            ("cr", base.replace('\n', "\r")),
        ] {
            let (frames, _) = run(&[&stream], false);
            assert_eq!(
                normalize_created(&frames),
                normalize_created(&expected),
                "{name}"
            );
        }
    }

    /// 尾部没有空行的最后一个事件照样处理。
    #[test]
    fn tail_without_trailing_blank_line_is_still_processed() {
        let stream = text_stream();
        let trimmed = stream.trim_end_matches('\n');
        let mut converter = ChatStreamConverter::new(Some("gpt-4o-mini"), false);
        let mut frames = Vec::new();
        match converter.feed(trimmed.as_bytes()) {
            StreamFeed::Events(events) => frames.extend(frames_of(events)),
            StreamFeed::Failed { events, .. } => frames.extend(frames_of(events)),
        }
        match converter.finish() {
            StreamFeed::Events(events) => frames.extend(frames_of(events)),
            StreamFeed::Failed { events, .. } => frames.extend(frames_of(events)),
        }
        let (expected, _) = run(&[&stream], false);
        assert_eq!(normalize_created(&frames), normalize_created(&expected));
    }

    /// 未知事件类型：记诊断、不产 chunk。
    #[test]
    fn unknown_event_is_recorded_and_produces_no_chunk() {
        let stream = format!(
            "{}{}",
            sse("brand_new", json!({"type": "brand_new", "x": 1})),
            text_stream()
        );
        let (frames, mut converter) = run(&[&stream], false);
        assert_eq!(frames.len(), 4);
        assert!(codes(&mut converter).contains(&DIAG_UNKNOWN_EVENT));
    }

    /// `redacted_thinking` 丢弃 + 诊断。
    #[test]
    fn redacted_thinking_is_dropped_with_diagnostic() {
        let stream = sse(
            "content_block_start",
            json!({
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "redacted_thinking", "data": "xxx"}
            }),
        );
        let (frames, mut converter) = run(&[&stream], false);
        assert!(frames.is_empty());
        assert!(codes(&mut converter).contains(&DIAG_REDACTED_THINKING_DROPPED));
    }

    /// 工具入参增量落在没有工具块的内容块上：丢弃 + 诊断（不编造工具序号）。
    #[test]
    fn input_json_delta_without_tool_block_is_dropped() {
        let stream = sse(
            "content_block_delta",
            json!({
                "type": "content_block_delta",
                "index": 3,
                "delta": {"type": "input_json_delta", "partial_json": "{"}
            }),
        );
        let (frames, mut converter) = run(&[&stream], false);
        assert!(frames.is_empty());
        assert!(codes(&mut converter).contains(&DIAG_UNMAPPED_TOOL_BLOCK));
    }

    /// `message_stop` 但没有 `message_delta`：不补造终止 chunk，只留痕。
    #[test]
    fn message_stop_without_message_delta_does_not_fabricate_terminal_chunk() {
        let stream = sse("message_stop", json!({"type": "message_stop"}));
        let (frames, mut converter) = run(&[&stream], false);
        assert_eq!(frames, vec!["data: [DONE]\n\n".to_string()]);
        assert!(codes(&mut converter).contains(&DIAG_MISSING_MESSAGE_DELTA));
    }

    /// 模型名：上游给的上游优先，缺失回退请求模型。
    #[test]
    fn model_falls_back_to_request_model() {
        let stream = sse(
            "message_start",
            json!({"type": "message_start", "message": {"id": "m"}}),
        );
        let (frames, _) = run(&[&stream], false);
        assert_eq!(frame_json(&frames[0])["model"], json!("gpt-4o-mini"));
    }

    /// 上游没给 id：不编造，chunk 的 id 是空串 + 诊断。
    #[test]
    fn missing_message_id_is_not_fabricated() {
        let stream = sse(
            "message_start",
            json!({"type": "message_start", "message": {"model": "m"}}),
        );
        let (frames, mut converter) = run(&[&stream], false);
        assert_eq!(frame_json(&frames[0])["id"], json!(""));
        assert!(codes(&mut converter).contains(&DIAG_MISSING_MESSAGE_ID));
    }

    /// 每个上游事件的**原文**都交出去：WP05 要用它喂既有的用量累加器。
    #[test]
    fn raw_event_text_is_handed_out_verbatim() {
        let stream = text_stream();
        let mut converter = ChatStreamConverter::new(Some("m"), false);
        let mut raws = Vec::new();
        match converter.feed(stream.as_bytes()) {
            StreamFeed::Events(events) => raws.extend(events.into_iter().map(|event| event.raw)),
            StreamFeed::Failed { events, .. } => {
                raws.extend(events.into_iter().map(|event| event.raw))
            }
        }
        assert_eq!(raws.len(), 6);
        assert!(raws[0].starts_with("event: message_start"));
        assert!(
            !raws.iter().any(|raw| raw.ends_with('\n')),
            "原文不含结尾的分隔空行"
        );

        // 事件原文 + "\n\n" 能被既有的用量累加器识别（WP05 的接法）。
        let mut accumulator = crate::usage::stream::StreamUsageAccumulator::new();
        for raw in &raws {
            accumulator.push(raw.as_bytes());
            accumulator.push(b"\n\n");
        }
        let (model, usage) = accumulator.finish();
        assert_eq!(model.as_deref(), Some("claude-x"));
        assert_eq!(usage.tokens_in, Some(10));
        assert_eq!(usage.tokens_out, Some(7));
    }

    /// 裸 `\r` 的空行：切在两个 `\r` 之间也要正确分帧。
    #[test]
    fn bare_cr_blank_line_survives_a_split_between_the_two_cr_bytes() {
        let mut converter = ChatStreamConverter::new(Some("m"), false);
        let mut raws: Vec<String> = Vec::new();

        let first = converter.feed(b"data: first\r");
        if let StreamFeed::Events(events) = first {
            raws.extend(events.into_iter().map(|event| event.raw));
        }
        assert!(raws.is_empty(), "半个事件不该产出");

        let second = converter.feed(b"\rdata: second\r\r");
        if let StreamFeed::Events(events) = second {
            raws.extend(events.into_iter().map(|event| event.raw));
        }
        assert_eq!(
            raws,
            vec!["data: first".to_string(), "data: second".to_string()]
        );
    }

    /// 不整体缓冲：事件没凑齐时不产帧，凑齐后立刻产帧（NFR-002）。
    #[test]
    fn frames_are_emitted_as_soon_as_an_event_is_complete() {
        let stream = text_stream();
        let split = stream
            .find("event: content_block_delta")
            .expect("流里有这个事件");

        let (partial, _) = run(&[&stream[..split]], false);
        assert_eq!(partial.len(), 1, "只到 message_start，只有 role 帧");

        let (whole, _) = run(&[&stream[..split], &stream[split..]], false);
        assert_eq!(whole.len(), 4);
    }
}
