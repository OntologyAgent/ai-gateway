//! Responses 流式的下游 SSE 编码：事件类型名、两行分帧与 `sequence_number` 自增。

use serde_json::{json, Map, Value};

use crate::wire::framing::StreamError;

/// 下游流的结束标记：**不带 `event:` 行、不占序号**。
const DONE_FRAME: &str = "data: [DONE]\n\n";

// ─── 事件类型名 ──────────────────────────────────────────────────────────────

pub(crate) const EVENT_RESPONSE_CREATED: &str = "response.created";
pub(crate) const EVENT_RESPONSE_IN_PROGRESS: &str = "response.in_progress";
pub(crate) const EVENT_RESPONSE_COMPLETED: &str = "response.completed";
pub(crate) const EVENT_RESPONSE_INCOMPLETE: &str = "response.incomplete";
pub(crate) const EVENT_RESPONSE_FAILED: &str = "response.failed";
pub(crate) const EVENT_OUTPUT_ITEM_ADDED: &str = "response.output_item.added";
pub(crate) const EVENT_OUTPUT_ITEM_DONE: &str = "response.output_item.done";
pub(crate) const EVENT_CONTENT_PART_ADDED: &str = "response.content_part.added";
pub(crate) const EVENT_CONTENT_PART_DONE: &str = "response.content_part.done";
pub(crate) const EVENT_OUTPUT_TEXT_DELTA: &str = "response.output_text.delta";
pub(crate) const EVENT_OUTPUT_TEXT_DONE: &str = "response.output_text.done";
pub(crate) const EVENT_FUNCTION_CALL_ARGUMENTS_DELTA: &str =
    "response.function_call_arguments.delta";
pub(crate) const EVENT_FUNCTION_CALL_ARGUMENTS_DONE: &str = "response.function_call_arguments.done";
pub(crate) const EVENT_REASONING_SUMMARY_PART_ADDED: &str = "response.reasoning_summary_part.added";
pub(crate) const EVENT_REASONING_SUMMARY_PART_DONE: &str = "response.reasoning_summary_part.done";
pub(crate) const EVENT_REASONING_SUMMARY_TEXT_DELTA: &str = "response.reasoning_summary_text.delta";
pub(crate) const EVENT_REASONING_SUMMARY_TEXT_DONE: &str = "response.reasoning_summary_text.done";

// ─── 编码器 ──────────────────────────────────────────────────────────────────

/// 下游 SSE 编码器：两行分帧 + `sequence_number` 自增。
///
/// **每条流一个实例**（原则 15：状态不共享）。序号从 1 起，只在真的发出事件时加 1。
#[derive(Debug)]
pub struct ResponsesSseEncoder {
    /// 下一个事件的序号（从 1 起）。
    next_sequence: u64,
}

impl ResponsesSseEncoder {
    /// 建一个编码器：第一个事件的序号是 1。
    pub fn new() -> Self {
        Self { next_sequence: 1 }
    }

    /// 写一个事件帧：`event: {type}\ndata: {json}\n\n`。
    ///
    /// `fields` 是事件的业务字段；`type` 与 `sequence_number` 由这里补上，
    /// 调用方不用自己记序号。
    pub fn event(
        &mut self,
        event_type: &str,
        mut fields: Map<String, Value>,
    ) -> Result<String, StreamError> {
        let sequence_number = self.next_sequence;
        self.next_sequence += 1;
        fields.insert("type".to_string(), json!(event_type));
        fields.insert("sequence_number".to_string(), json!(sequence_number));
        let json = serde_json::to_string(&Value::Object(fields))
            .map_err(|_| StreamError::Serialization)?;
        Ok(format!("event: {event_type}\ndata: {json}\n\n"))
    }

    /// 兜底事件帧：`response` 写 `null`，序号照常占用。
    ///
    /// 只在「连失败帧都序列化不出来」时用——业务载荷全是 `serde_json::Value`，
    /// 序列化实际上不会失败；真失败了也不能让流挂住。
    pub fn fallback_event(&mut self, event_type: &str) -> String {
        let sequence_number = self.next_sequence;
        self.next_sequence += 1;
        format!(
            "event: {event_type}\ndata: {{\"type\":\"{event_type}\",\"sequence_number\":{sequence_number},\"response\":null}}\n\n"
        )
    }

    /// 结束标记：`data: [DONE]\n\n`（不带 `event:` 行、不占序号）。
    pub fn done(&self) -> String {
        DONE_FRAME.to_string()
    }
}

impl Default for ResponsesSseEncoder {
    fn default() -> Self {
        Self::new()
    }
}

/// 把 `json!` 载荷转成顶层字段表。
///
/// 所有载荷都是 JSON 对象；不是对象时退化成空表——编码器照样补 `type` 与
/// `sequence_number`，帧形状不变（不会静默丢掉整帧）。
pub(crate) fn payload(value: Value) -> Map<String, Value> {
    match value {
        Value::Object(fields) => fields,
        _ => Map::new(),
    }
}
