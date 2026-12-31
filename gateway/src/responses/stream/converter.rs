//! Responses 流式状态机：Anthropic 事件 → 下游事件、失败帧与终态响应组装。

use serde_json::{json, Map, Value};

use crate::responses::diagnostics::{
    DIAG_EVENT_TOO_LARGE, DIAG_MISSING_MESSAGE_DELTA, DIAG_MISSING_MESSAGE_ID,
    DIAG_MISSING_TOOL_CALL_ID, DIAG_MISSING_TOOL_CALL_NAME, DIAG_REDACTED_THINKING_DROPPED,
    DIAG_SIGNATURE_DELTA_IGNORED, DIAG_STREAM_TRUNCATED, DIAG_TOOL_INPUT_MISSING,
    DIAG_UNKNOWN_CONTENT_BLOCK, DIAG_UNKNOWN_EVENT, DIAG_UPSTREAM_STREAM_ERROR,
};
use crate::responses::mapping::{self, ResponseStatus};
use crate::responses::response::{
    RequestEcho, DIAG_STOP_SEQUENCE_DROPPED, DIAG_UPSTREAM_ERROR_URL_MASKED, ITEM_STATUS_COMPLETED,
    OBJECT_RESPONSE, ROLE_ASSISTANT,
};
use crate::responses::types::{
    IncompleteDetails, OutputContentPart, OutputItem, ResponsesError, ResponsesResponse,
    ResponsesUsage, SummaryPart,
};
use crate::wire::anthropic::{
    ContentBlock, ContentBlockDelta, KnownEvent, MessageDelta, MessagesEvent, MessagesResponse,
    UpstreamError, Usage,
};
use crate::wire::diagnostics::{Diagnostic, DiagnosticLevel};
use crate::wire::framing::{
    extract_data, merge_usage, SseFramer, StreamError, StreamEvent, StreamOutcome,
};
use crate::wire::util::mask_upstream_urls;

use super::encode::{
    payload, EVENT_CONTENT_PART_ADDED, EVENT_CONTENT_PART_DONE,
    EVENT_FUNCTION_CALL_ARGUMENTS_DELTA, EVENT_FUNCTION_CALL_ARGUMENTS_DONE,
    EVENT_OUTPUT_ITEM_ADDED, EVENT_OUTPUT_ITEM_DONE, EVENT_OUTPUT_TEXT_DELTA,
    EVENT_OUTPUT_TEXT_DONE, EVENT_REASONING_SUMMARY_PART_ADDED, EVENT_REASONING_SUMMARY_PART_DONE,
    EVENT_REASONING_SUMMARY_TEXT_DELTA, EVENT_REASONING_SUMMARY_TEXT_DONE,
    EVENT_RESPONSE_COMPLETED, EVENT_RESPONSE_CREATED, EVENT_RESPONSE_FAILED,
    EVENT_RESPONSE_INCOMPLETE, EVENT_RESPONSE_IN_PROGRESS,
};
use super::state::{ItemKind, OpenItem, ResponsesStreamState};
use super::{
    ResponsesSseEncoder, DIAG_DUPLICATE_CONTENT_BLOCK, DIAG_MISSING_CONTENT_BLOCK_STOP,
    DIAG_UNMAPPED_BLOCK_STOP, DIAG_UNMAPPED_DELTA,
};

// ─── 常量 ────────────────────────────────────────────────────────────────────

/// 进行中的输出项状态。
const ITEM_STATUS_IN_PROGRESS: &str = "in_progress";

/// 文本内容块在 item 里的序号（v1 一个 message item 只有一个内容块）。
const CONTENT_INDEX: u32 = 0;
/// 推理摘要在 item 里的序号（v1 一个 reasoning item 只有一段摘要）。
const SUMMARY_INDEX: u32 = 0;

/// 截断失败的 `error.code`。
const FAILURE_CODE_TRUNCATED: &str = "stream_truncated";
/// 单事件超限失败的 `error.code`。
const FAILURE_CODE_EVENT_TOO_LARGE: &str = "event_too_large";
/// 序列化失败的 `error.code`。
const FAILURE_CODE_SERIALIZATION: &str = "serialization_failed";
/// 截断失败的固定文案（**不含上游原文**——截断没有原文可留）。
pub(crate) const FAILURE_MESSAGE_TRUNCATED: &str = "upstream stream ended before completion";
/// 序列化失败的固定文案。
const FAILURE_MESSAGE_SERIALIZATION: &str = "failed to serialize a downstream event";

// ─── 转换产物 ────────────────────────────────────────────────────────────────

/// 一次喂入（或一次收尾）的产出。
#[derive(Debug, Clone, PartialEq)]
pub enum ResponsesStreamFeed {
    /// 正常推进。
    Events(Vec<StreamEvent>),
    /// 出错：先前产出的事件**照常发出去**，然后写 `failure_frame`、关流。
    Failed {
        /// 出错前已经产出的事件。
        events: Vec<StreamEvent>,
        /// 唯一的一帧 `response.failed`（序号连续，**没有** `[DONE]`）。
        failure_frame: String,
        /// 停流的原因。
        error: StreamError,
    },
}

// ─── 转换器 ──────────────────────────────────────────────────────────────────

/// 流式转换状态机。**每条流一个实例**（原则 15）。
///
/// 用法（WP05）：
/// 1. 拿到上游字节就 `feed` 一次，把吐出的帧写给客户端；
/// 2. 每个事件的 `raw` 喂给 `usage::stream::StreamUsageAccumulator`；
/// 3. 上游 EOF 时调 `finish` 一次（上游传输错误也走 `finish`，按截断处理）；
/// 4. 用 `is_finished` / `is_failed` 判断该走「正常收尾」还是「按上游异常收尾」。
#[derive(Debug)]
pub struct ResponsesStreamConverter {
    /// 分帧器（复用 chat 的那一套）。
    pub(crate) framer: SseFramer,
    /// 下游编码器（序号在这里）。
    encoder: ResponsesSseEncoder,
    /// 流状态。
    state: ResponsesStreamState,
    /// 累计诊断（WP05 用 `take_diagnostics` 取走）。
    diagnostics: Vec<Diagnostic>,
}

impl ResponsesStreamConverter {
    /// 建一个转换器。`echo` 是请求侧快照（回显字段 + 模型兜底）。
    pub fn new(echo: RequestEcho) -> Self {
        Self {
            framer: SseFramer::new(),
            encoder: ResponsesSseEncoder::new(),
            state: ResponsesStreamState::new(echo),
            diagnostics: Vec::new(),
        }
    }

    /// 喂入上游原始字节（明文）。
    ///
    /// **不整体缓冲**：上游产生可转发字节后立刻吐出下游帧（NFR-002）。
    pub fn feed(&mut self, bytes: &[u8]) -> ResponsesStreamFeed {
        let mut events = Vec::new();
        if self.state.outcome != StreamOutcome::Running {
            // 已经结束或已经出错：不再产出任何东西（不补造）。
            return ResponsesStreamFeed::Events(events);
        }
        self.framer.push(bytes);
        loop {
            let block = match self.framer.next_block() {
                Ok(Some(block)) => block,
                Ok(None) => break,
                Err(error) => return self.fail(events, error),
            };
            match self.convert_block(&block) {
                Ok(frames) => events.push(StreamEvent { raw: block, frames }),
                Err(error) => {
                    // 上游 `error` 事件：中断流。事件原文照样交出去（用量累加器要看），
                    // 但**不补造**终止事件、不补造 `[DONE]`。
                    events.push(StreamEvent {
                        raw: block,
                        frames: Vec::new(),
                    });
                    return self.fail(events, error);
                }
            }
            if self.state.outcome != StreamOutcome::Running {
                break;
            }
        }
        ResponsesStreamFeed::Events(events)
    }

    /// 上游 EOF：处理尾部事件并收尾。
    ///
    /// **不补造**：没收到 `message_stop` 就写一帧 `response.failed`（截断），
    /// **不发** `[DONE]`、**不发** `response.completed`。
    pub fn finish(&mut self) -> ResponsesStreamFeed {
        let mut events = Vec::new();
        if self.state.outcome != StreamOutcome::Running {
            return ResponsesStreamFeed::Events(events);
        }
        if let Some(tail) = self.framer.take_tail() {
            match self.convert_block(&tail) {
                Ok(frames) => events.push(StreamEvent { raw: tail, frames }),
                Err(error) => {
                    events.push(StreamEvent {
                        raw: tail,
                        frames: Vec::new(),
                    });
                    return self.fail(events, error);
                }
            }
        }
        if self.state.outcome == StreamOutcome::Running {
            // 上游没发 `message_stop` 就断了：截断。
            return self.fail(events, StreamError::Truncated);
        }
        ResponsesStreamFeed::Events(events)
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

    // ─── 失败路径 ────────────────────────────────────────────────────────────

    /// 停流：记诊断、产**唯一一帧** `response.failed`、标记出错。
    ///
    /// 只在流还 `Running` 时调用——终止事件已经发出之后不会再走到这里。
    fn fail(&mut self, events: Vec<StreamEvent>, error: StreamError) -> ResponsesStreamFeed {
        match &error {
            StreamError::EventTooLarge { .. } => {
                self.note(DIAG_EVENT_TOO_LARGE, "event", DiagnosticLevel::Error);
            }
            StreamError::Truncated => {
                self.note(DIAG_STREAM_TRUNCATED, "stream", DiagnosticLevel::Error);
            }
            StreamError::UpstreamError { .. } | StreamError::Serialization => {}
        }
        self.state.outcome = StreamOutcome::Failed;
        let failure_frame = self.failure_frame(&error);
        ResponsesStreamFeed::Failed {
            events,
            failure_frame,
            error,
        }
    }

    /// 失败帧：`response.failed`（带完整 `response` 对象，`status: "failed"`）。
    ///
    /// 上游 `error` 事件保留 `message` 原文（URL 已遮蔽）与 code；截断 / 超限 / 序列化
    /// 没有上游原文可留，用固定文案。**不补 `[DONE]`**。
    fn failure_frame(&mut self, error: &StreamError) -> String {
        let (code, message) = match error {
            StreamError::UpstreamError {
                error_type,
                message,
                code,
            } => (
                code.clone().unwrap_or_else(|| error_type.clone()),
                message.clone(),
            ),
            StreamError::Truncated => (
                FAILURE_CODE_TRUNCATED.to_string(),
                FAILURE_MESSAGE_TRUNCATED.to_string(),
            ),
            StreamError::EventTooLarge { limit } => (
                FAILURE_CODE_EVENT_TOO_LARGE.to_string(),
                format!("upstream event exceeded the {limit}-byte limit"),
            ),
            StreamError::Serialization => (
                FAILURE_CODE_SERIALIZATION.to_string(),
                FAILURE_MESSAGE_SERIALIZATION.to_string(),
            ),
        };
        let response = self.response_object(
            ResponseStatus::Failed,
            self.completed_output(),
            self.usage_snapshot(),
            None,
            Some(ResponsesError { code, message }),
        );
        let fields = payload(json!({ "response": response }));
        match self.encoder.event(EVENT_RESPONSE_FAILED, fields) {
            Ok(frame) => frame,
            Err(_) => self.encoder.fallback_event(EVENT_RESPONSE_FAILED),
        }
    }

    // ─── 事件转换 ────────────────────────────────────────────────────────────

    /// 一个上游事件 → 下游帧。
    fn convert_block(&mut self, block: &str) -> Result<Vec<String>, StreamError> {
        let Some(data) = extract_data(block) else {
            // 没有 `data` 字段（纯注释行）：没有载荷，也没有帧。
            return Ok(Vec::new());
        };
        let event = match serde_json::from_str::<MessagesEvent>(&data) {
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
            KnownEvent::ContentBlockStop { index } => self.on_content_block_stop(index),
            KnownEvent::MessageDelta { delta, usage } => self.on_message_delta(delta, usage),
            KnownEvent::MessageStop => self.on_message_stop(),
            // 心跳：不产事件、不占序号、不阻塞后续事件。
            KnownEvent::Ping => Ok(Vec::new()),
            KnownEvent::Error { error } => self.on_upstream_error(error),
        }
    }

    /// `message_start`：记 id / model / 输入 token，发 `response.created` + `response.in_progress`。
    fn on_message_start(&mut self, message: MessagesResponse) -> Result<Vec<String>, StreamError> {
        self.state.id = message.id.clone();
        self.state.model = message.model.clone();
        if message.id.is_none() {
            self.note(DIAG_MISSING_MESSAGE_ID, "message.id", DiagnosticLevel::Warn);
        }
        if let Some(usage) = &message.usage {
            merge_usage(&mut self.state.usage, usage);
            self.state.usage_seen = true;
        }
        // 两个事件带同一份快照：`status: in_progress`、输出为空、usage 为 null。
        let snapshot =
            self.response_object(ResponseStatus::InProgress, Vec::new(), None, None, None);
        let snapshot = serde_json::to_value(&snapshot).map_err(|_| StreamError::Serialization)?;
        let created = self.encoder.event(
            EVENT_RESPONSE_CREATED,
            payload(json!({ "response": snapshot })),
        )?;
        let in_progress = self.encoder.event(
            EVENT_RESPONSE_IN_PROGRESS,
            payload(json!({ "response": snapshot })),
        )?;
        Ok(vec![created, in_progress])
    }

    /// `content_block_start`：开一个输出项，发 `response.output_item.added`（+ 文本 / 思考的内容块起始事件）。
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
            input,
            thinking,
            ..
        } = content_block;
        if self.state.open.contains_key(&index) {
            // 同一个序号开了两次：后来的整块丢弃（不改已有项、不编造新项）。
            self.note(
                DIAG_DUPLICATE_CONTENT_BLOCK,
                "content_block.index",
                DiagnosticLevel::Warn,
            );
            return Ok(Vec::new());
        }
        let message_id = self.state.id.clone().unwrap_or_default();
        let output_index = self.state.next_output_index;
        let mut frames = Vec::new();
        match kind.as_str() {
            "text" => {
                self.state.next_output_index += 1;
                let item_id = mapping::message_item_id(&message_id, index);
                self.open_item(
                    index,
                    OpenItem {
                        item_id: item_id.clone(),
                        output_index,
                        kind: ItemKind::Text {
                            text: String::new(),
                        },
                    },
                );
                frames.push(self.encoder.event(
                    EVENT_OUTPUT_ITEM_ADDED,
                    payload(json!({
                        "output_index": output_index,
                        "item": {
                            "id": item_id,
                            "type": "message",
                            "status": ITEM_STATUS_IN_PROGRESS,
                            "role": ROLE_ASSISTANT,
                            "content": []
                        }
                    })),
                )?);
                frames.push(self.encoder.event(
                    EVENT_CONTENT_PART_ADDED,
                    payload(json!({
                        "item_id": item_id,
                        "output_index": output_index,
                        "content_index": CONTENT_INDEX,
                        "part": {"type": "output_text", "text": "", "annotations": []}
                    })),
                )?);
                // 起始文本通常是空串；非空时不能丢，按增量发出去。
                if let Some(text) = text.filter(|value| !value.is_empty()) {
                    frames.extend(self.text_delta(index, &text)?);
                }
            }
            "tool_use" => {
                self.state.next_output_index += 1;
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
                let call_id = id.clone().unwrap_or_default();
                let tool_name = name.clone().unwrap_or_default();
                // 项 id 与 call_id 都用上游 tool_use.id 原样（不编造、不加前缀）。
                let item_id = mapping::function_call_item_id(&call_id).to_string();
                self.open_item(
                    index,
                    OpenItem {
                        item_id: item_id.clone(),
                        output_index,
                        kind: ItemKind::FunctionCall {
                            call_id: call_id.clone(),
                            name: tool_name.clone(),
                            arguments: String::new(),
                        },
                    },
                );
                frames.push(self.encoder.event(
                    EVENT_OUTPUT_ITEM_ADDED,
                    payload(json!({
                        "output_index": output_index,
                        "item": {
                            "id": item_id,
                            "type": "function_call",
                            "status": ITEM_STATUS_IN_PROGRESS,
                            "call_id": call_id,
                            "name": tool_name,
                            "arguments": ""
                        }
                    })),
                )?);
                // 起始 input 非空时不能丢：按参数增量发出去。空对象不发——
                // 否则后面拼上增量会变成 `{}{"a":1}`。
                if let Some(seed) = input.filter(|value| !is_empty_object(value)) {
                    let seed =
                        serde_json::to_string(&seed).map_err(|_| StreamError::Serialization)?;
                    frames.extend(self.arguments_delta(index, &seed)?);
                }
            }
            "thinking" => {
                self.state.next_output_index += 1;
                let item_id = mapping::reasoning_item_id(&message_id, index);
                self.open_item(
                    index,
                    OpenItem {
                        item_id: item_id.clone(),
                        output_index,
                        kind: ItemKind::Reasoning {
                            summary: String::new(),
                        },
                    },
                );
                frames.push(self.encoder.event(
                    EVENT_OUTPUT_ITEM_ADDED,
                    payload(json!({
                        "output_index": output_index,
                        "item": {
                            "id": item_id,
                            "type": "reasoning",
                            "status": ITEM_STATUS_IN_PROGRESS,
                            "summary": []
                        }
                    })),
                )?);
                frames.push(self.encoder.event(
                    EVENT_REASONING_SUMMARY_PART_ADDED,
                    payload(json!({
                        "item_id": item_id,
                        "output_index": output_index,
                        "summary_index": SUMMARY_INDEX,
                        "part": {"type": "summary_text", "text": ""}
                    })),
                )?);
                if let Some(thinking) = thinking.filter(|value| !value.is_empty()) {
                    frames.extend(self.reasoning_delta(index, &thinking)?);
                }
            }
            "redacted_thinking" => {
                // 没有明文，丢弃——不许伪装成思考文本。
                self.note(
                    DIAG_REDACTED_THINKING_DROPPED,
                    "content_block",
                    DiagnosticLevel::Warn,
                );
                self.state.ignored.push(index);
            }
            _ => {
                // 不认识的块类型：忽略但留痕（静默丢字段是红线）。
                self.note(
                    DIAG_UNKNOWN_CONTENT_BLOCK,
                    "content_block",
                    DiagnosticLevel::Warn,
                );
                self.state.ignored.push(index);
            }
        }
        Ok(frames)
    }

    /// `content_block_delta`：文本 / 工具入参 / 思考三类增量。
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
        if self.state.ignored.contains(&index) {
            // 这个块已经被整块丢弃（记过诊断）：后续增量不再重复留痕。
            return Ok(Vec::new());
        }
        match kind.as_str() {
            "text_delta" => {
                let Some(text) = text.filter(|value| !value.is_empty()) else {
                    return Ok(Vec::new());
                };
                self.text_delta(index, &text)
            }
            "thinking_delta" => {
                let Some(thinking) = thinking.filter(|value| !value.is_empty()) else {
                    return Ok(Vec::new());
                };
                self.reasoning_delta(index, &thinking)
            }
            "input_json_delta" => {
                let Some(partial) = partial_json.filter(|value| !value.is_empty()) else {
                    return Ok(Vec::new());
                };
                self.arguments_delta(index, &partial)
            }
            "signature_delta" => {
                // 签名没有 Responses 对应字段：忽略，不产事件、不占序号。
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

    /// `content_block_stop`：闭合输出项，发各自的 done 序列 + `response.output_item.done`。
    fn on_content_block_stop(&mut self, index: u32) -> Result<Vec<String>, StreamError> {
        if self.state.ignored.contains(&index) {
            // 这个块已经被整块丢弃（记过诊断）：结束事件不再重复留痕。
            return Ok(Vec::new());
        }
        let Some(item) = self.state.open.remove(&index) else {
            // 没有对应的输出项：不编造 item，只留痕。
            self.note(
                DIAG_UNMAPPED_BLOCK_STOP,
                "content_block.index",
                DiagnosticLevel::Warn,
            );
            return Ok(Vec::new());
        };
        self.state.open_order.retain(|open| *open != index);
        let OpenItem {
            item_id,
            output_index,
            kind,
        } = item;
        let mut frames = Vec::new();
        let done_item = match kind {
            ItemKind::Text { text } => {
                frames.push(self.encoder.event(
                    EVENT_OUTPUT_TEXT_DONE,
                    payload(json!({
                        "item_id": item_id,
                        "output_index": output_index,
                        "content_index": CONTENT_INDEX,
                        "text": text
                    })),
                )?);
                frames.push(self.encoder.event(
                    EVENT_CONTENT_PART_DONE,
                    payload(json!({
                        "item_id": item_id,
                        "output_index": output_index,
                        "content_index": CONTENT_INDEX,
                        "part": {"type": "output_text", "text": text, "annotations": []}
                    })),
                )?);
                OutputItem::Message {
                    id: item_id,
                    status: ITEM_STATUS_COMPLETED.to_string(),
                    role: ROLE_ASSISTANT.to_string(),
                    content: vec![OutputContentPart::OutputText {
                        text,
                        annotations: Vec::new(),
                    }],
                }
            }
            ItemKind::FunctionCall {
                call_id,
                name,
                arguments,
            } => {
                let arguments = if arguments.is_empty() {
                    // 一个参数增量都没收到：按 `{}` 给（与非流式 `input` 缺失同一个口径）。
                    self.note(
                        DIAG_TOOL_INPUT_MISSING,
                        "content_block.input",
                        DiagnosticLevel::Info,
                    );
                    "{}".to_string()
                } else {
                    arguments
                };
                frames.push(self.encoder.event(
                    EVENT_FUNCTION_CALL_ARGUMENTS_DONE,
                    payload(json!({
                        "item_id": item_id,
                        "output_index": output_index,
                        "arguments": arguments
                    })),
                )?);
                OutputItem::FunctionCall {
                    id: item_id,
                    status: ITEM_STATUS_COMPLETED.to_string(),
                    call_id,
                    name,
                    arguments,
                }
            }
            ItemKind::Reasoning { summary } => {
                frames.push(self.encoder.event(
                    EVENT_REASONING_SUMMARY_TEXT_DONE,
                    payload(json!({
                        "item_id": item_id,
                        "output_index": output_index,
                        "summary_index": SUMMARY_INDEX,
                        "text": summary
                    })),
                )?);
                frames.push(self.encoder.event(
                    EVENT_REASONING_SUMMARY_PART_DONE,
                    payload(json!({
                        "item_id": item_id,
                        "output_index": output_index,
                        "summary_index": SUMMARY_INDEX,
                        "part": {"type": "summary_text", "text": summary}
                    })),
                )?);
                OutputItem::Reasoning {
                    id: item_id,
                    summary: vec![SummaryPart::SummaryText { text: summary }],
                }
            }
        };
        frames.push(self.encoder.event(
            EVENT_OUTPUT_ITEM_DONE,
            payload(json!({ "output_index": output_index, "item": done_item })),
        )?);
        self.state.completed.push((output_index, done_item));
        Ok(frames)
    }

    /// `message_delta`：**只累积** `stop_reason` 与 usage，不产事件。
    fn on_message_delta(
        &mut self,
        delta: MessageDelta,
        usage: Option<Usage>,
    ) -> Result<Vec<String>, StreamError> {
        if let Some(usage) = &usage {
            merge_usage(&mut self.state.usage, usage);
            self.state.usage_seen = true;
        }
        if delta.stop_sequence.is_some() {
            // Responses 的 response 对象没有对应字段，只能丢——但要留痕。
            self.note(
                DIAG_STOP_SEQUENCE_DROPPED,
                "delta.stop_sequence",
                DiagnosticLevel::Info,
            );
        }
        if delta.stop_reason.is_some() {
            self.state.stop_reason = delta.stop_reason;
        }
        self.state.message_delta_seen = true;
        Ok(Vec::new())
    }

    /// `message_stop`：闭合还开着的块，发终止事件 + `[DONE]`。
    fn on_message_stop(&mut self) -> Result<Vec<String>, StreamError> {
        let mut frames = Vec::new();
        // 生命周期必须闭合：`response.output_item.added` 之后一定有 `response.output_item.done`。
        // 还没闭合的块在这里补齐 done 序列（**只闭合，不补内容**）。
        let pending = self.state.open_order.clone();
        for index in pending {
            self.note(
                DIAG_MISSING_CONTENT_BLOCK_STOP,
                "content_block.index",
                DiagnosticLevel::Warn,
            );
            frames.extend(self.on_content_block_stop(index)?);
        }
        if !self.state.message_delta_seen {
            // 没有 `message_delta` 就没有 `stop_reason`：按 `completed` 处理并留痕
            // （与非流式缺 `stop_reason` 同一个口径，不编造 `incomplete`）。
            self.note(DIAG_MISSING_MESSAGE_DELTA, "stream", DiagnosticLevel::Warn);
        }
        let mapped = mapping::status_from_stop_reason(self.state.stop_reason.as_deref());
        if let Some(code) = mapped.diagnostic {
            self.note(code, "stop_reason", DiagnosticLevel::Warn);
        }
        let incomplete_details =
            (mapped.value == ResponseStatus::Incomplete).then(|| IncompleteDetails {
                reason: mapping::incomplete_reason(self.state.stop_reason.as_deref()).to_string(),
            });
        let response = self.response_object(
            mapped.value,
            self.completed_output(),
            self.usage_snapshot(),
            incomplete_details,
            None,
        );
        let event_type = if mapped.value == ResponseStatus::Incomplete {
            EVENT_RESPONSE_INCOMPLETE
        } else {
            EVENT_RESPONSE_COMPLETED
        };
        frames.push(
            self.encoder
                .event(event_type, payload(json!({ "response": response })))?,
        );
        frames.push(self.encoder.done());
        self.state.terminal_sent = true;
        self.state.outcome = StreamOutcome::Finished;
        Ok(frames)
    }

    /// 上游 `error` 事件：中断流（交出一帧 `response.failed`，不补 `[DONE]`）。
    fn on_upstream_error(&mut self, error: UpstreamError) -> Result<Vec<String>, StreamError> {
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
        Err(StreamError::UpstreamError {
            error_type: error.error_type,
            message,
            code: error.code,
        })
    }

    // ─── 增量 ────────────────────────────────────────────────────────────────

    /// 文本增量 → `response.output_text.delta`。没有对应文本项时丢弃 + 诊断。
    fn text_delta(&mut self, index: u32, delta: &str) -> Result<Vec<String>, StreamError> {
        let Some((item_id, output_index)) = self.text_item(index) else {
            self.note(DIAG_UNMAPPED_DELTA, "delta.text", DiagnosticLevel::Warn);
            return Ok(Vec::new());
        };
        if let Some(ItemKind::Text { text }) = self.item_kind_mut(index) {
            text.push_str(delta);
        }
        Ok(vec![self.encoder.event(
            EVENT_OUTPUT_TEXT_DELTA,
            payload(json!({
                "item_id": item_id,
                "output_index": output_index,
                "content_index": CONTENT_INDEX,
                "delta": delta
            })),
        )?])
    }

    /// 工具入参增量 → `response.function_call_arguments.delta`。
    fn arguments_delta(&mut self, index: u32, delta: &str) -> Result<Vec<String>, StreamError> {
        let Some((item_id, output_index)) = self.function_call_item(index) else {
            self.note(
                DIAG_UNMAPPED_DELTA,
                "delta.partial_json",
                DiagnosticLevel::Warn,
            );
            return Ok(Vec::new());
        };
        if let Some(ItemKind::FunctionCall { arguments, .. }) = self.item_kind_mut(index) {
            // 参数增量**不设上限**：超长也不丢帧。
            arguments.push_str(delta);
        }
        Ok(vec![self.encoder.event(
            EVENT_FUNCTION_CALL_ARGUMENTS_DELTA,
            payload(json!({
                "item_id": item_id,
                "output_index": output_index,
                "delta": delta
            })),
        )?])
    }

    /// 思考增量 → `response.reasoning_summary_text.delta`。
    fn reasoning_delta(&mut self, index: u32, delta: &str) -> Result<Vec<String>, StreamError> {
        let Some((item_id, output_index)) = self.reasoning_item(index) else {
            self.note(DIAG_UNMAPPED_DELTA, "delta.thinking", DiagnosticLevel::Warn);
            return Ok(Vec::new());
        };
        if let Some(ItemKind::Reasoning { summary }) = self.item_kind_mut(index) {
            summary.push_str(delta);
        }
        Ok(vec![self.encoder.event(
            EVENT_REASONING_SUMMARY_TEXT_DELTA,
            payload(json!({
                "item_id": item_id,
                "output_index": output_index,
                "summary_index": SUMMARY_INDEX,
                "delta": delta
            })),
        )?])
    }

    // ─── 状态辅助 ────────────────────────────────────────────────────────────

    /// 记一条诊断。
    fn note(&mut self, code: &'static str, path: &str, level: DiagnosticLevel) {
        self.diagnostics.push(Diagnostic::new(code, path, level));
    }

    /// 登记一个进行中的输出项。
    fn open_item(&mut self, index: u32, item: OpenItem) {
        self.state.open.insert(index, item);
        self.state.open_order.push(index);
    }

    /// 取内容块的可变内容（没有这个块时是 `None`）。
    fn item_kind_mut(&mut self, index: u32) -> Option<&mut ItemKind> {
        self.state.open.get_mut(&index).map(|item| &mut item.kind)
    }

    /// 文本项的 `(item_id, output_index)`；这个块不是文本项时是 `None`。
    fn text_item(&self, index: u32) -> Option<(String, u32)> {
        let item = self.state.open.get(&index)?;
        matches!(item.kind, ItemKind::Text { .. })
            .then(|| (item.item_id.clone(), item.output_index))
    }

    /// 工具项的 `(item_id, output_index)`；这个块不是工具项时是 `None`。
    fn function_call_item(&self, index: u32) -> Option<(String, u32)> {
        let item = self.state.open.get(&index)?;
        matches!(item.kind, ItemKind::FunctionCall { .. })
            .then(|| (item.item_id.clone(), item.output_index))
    }

    /// 推理项的 `(item_id, output_index)`；这个块不是推理项时是 `None`。
    fn reasoning_item(&self, index: u32) -> Option<(String, u32)> {
        let item = self.state.open.get(&index)?;
        matches!(item.kind, ItemKind::Reasoning { .. })
            .then(|| (item.item_id.clone(), item.output_index))
    }

    /// 已闭合的输出项（按 `output_index` 升序）。
    fn completed_output(&self) -> Vec<OutputItem> {
        let mut items = self.state.completed.clone();
        items.sort_by_key(|(output_index, _)| *output_index);
        items.into_iter().map(|(_, item)| item).collect()
    }

    /// 累计用量 → Responses usage；上游一个 usage 都没给过时是 `None`。
    fn usage_snapshot(&self) -> Option<ResponsesUsage> {
        if !self.state.usage_seen {
            return None;
        }
        mapping::usage_from_upstream(Some(&self.state.usage))
    }

    /// `response` 对象里的模型名：上游给的上游优先，缺失回退请求模型。
    fn model(&self) -> String {
        self.state
            .model
            .clone()
            .or_else(|| self.state.echo.model.clone())
            .unwrap_or_default()
    }

    /// 造一个 `response` 对象（与非流式同一个类型，形状不可能漂移）。
    fn response_object(
        &self,
        status: ResponseStatus,
        output: Vec<OutputItem>,
        usage: Option<ResponsesUsage>,
        incomplete_details: Option<IncompleteDetails>,
        error: Option<ResponsesError>,
    ) -> ResponsesResponse {
        ResponsesResponse {
            // 上游没给 id 时是空串（**不编造** id）+ 诊断。
            id: self.state.id.clone().unwrap_or_default(),
            object: OBJECT_RESPONSE.to_string(),
            created_at: self.state.created_at,
            status: status.as_str().to_string(),
            model: self.model(),
            output,
            usage,
            incomplete_details,
            error,
            instructions: self.state.echo.instructions.clone(),
            tools: self.state.echo.tools.clone(),
            tool_choice: self.state.echo.tool_choice.clone(),
            temperature: self.state.echo.temperature,
            top_p: self.state.echo.top_p,
            parallel_tool_calls: self.state.echo.parallel_tool_calls,
            metadata: self.state.echo.metadata.clone(),
            // 不做托管状态：恒为 null / false。
            previous_response_id: None,
            store: Some(false),
            truncation: self.state.echo.truncation.clone(),
            user: self.state.echo.user.clone(),
        }
    }
}

/// JSON 值是不是空对象（`{}`）。
fn is_empty_object(value: &Value) -> bool {
    value.as_object().is_some_and(Map::is_empty)
}
