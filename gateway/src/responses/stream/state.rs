//! Responses 流式的每条流状态：已打开输出项、已闭合项、累计用量与结局。

use std::collections::HashMap;

use serde_json::Map;

use crate::responses::response::RequestEcho;
use crate::responses::types::OutputItem;
use crate::wire::anthropic::Usage;
use crate::wire::framing::StreamOutcome;
use crate::wire::util::unix_now;

// ─── 流状态 ──────────────────────────────────────────────────────────────────

/// 一个进行中的输出项。
#[derive(Debug)]
pub(crate) struct OpenItem {
    /// 项 id（可回溯到上游，与非流式同一套派生函数）。
    pub(crate) item_id: String,
    /// 稠密输出序号（从 0 起，与内容块 index 无关）。
    pub(crate) output_index: u32,
    /// 项内容与累加值。
    pub(crate) kind: ItemKind,
}

/// 输出项的三种内容。
#[derive(Debug)]
pub(crate) enum ItemKind {
    /// 助手文本。
    Text {
        /// 累加的文本。
        text: String,
    },
    /// 工具调用。
    FunctionCall {
        /// 调用 id（上游 `tool_use.id` 原样）。
        call_id: String,
        /// 工具名。
        name: String,
        /// 累加的入参（字符串化 JSON 的片段）。
        arguments: String,
    },
    /// 推理摘要。
    Reasoning {
        /// 累加的摘要文本。
        summary: String,
    },
}

/// 一条流的状态。**每条流一份**（原则 15：状态不共享）。
#[derive(Debug)]
pub(crate) struct ResponsesStreamState {
    /// 请求侧回显快照。
    pub(crate) echo: RequestEcho,
    /// 上游 `message_start` 给的响应 id。
    pub(crate) id: Option<String>,
    /// 上游 `message_start` 给的模型名。
    pub(crate) model: Option<String>,
    /// 本条流**所有事件共用**的创建时间（Unix 秒）。
    pub(crate) created_at: u64,
    /// 内容块 index → 进行中的输出项。
    pub(crate) open: HashMap<u32, OpenItem>,
    /// 进行中的内容块 index（按开始顺序）。
    pub(crate) open_order: Vec<u32>,
    /// 被整块丢弃的内容块 index（`redacted_thinking` / 不认识的块类型）。
    ///
    /// 丢弃本身已经记过诊断；这些块后续的增量与结束事件**不再**重复记
    /// 「没有对应输出项」——那看着像出错，其实只是已知的丢弃。
    pub(crate) ignored: Vec<u32>,
    /// 已闭合的输出项（`output_index` + 最终项）。
    pub(crate) completed: Vec<(u32, OutputItem)>,
    /// 下一个稠密输出序号。
    pub(crate) next_output_index: u32,
    /// 累计的上游用量（`message_start` + `message_delta` 合并）。
    pub(crate) usage: Usage,
    /// 上游是否给过任何 usage 对象（没给过时 `usage` 字段写 `null`，不写全 null 的对象）。
    pub(crate) usage_seen: bool,
    /// 上游 `message_delta` 给的停止原因。
    pub(crate) stop_reason: Option<String>,
    /// 是否见过 `message_delta`。
    pub(crate) message_delta_seen: bool,
    /// 是否已发终止事件。
    pub(crate) terminal_sent: bool,
    /// 流的结局。
    pub(crate) outcome: StreamOutcome,
}

impl ResponsesStreamState {
    pub(crate) fn new(echo: RequestEcho) -> Self {
        Self {
            echo,
            id: None,
            model: None,
            created_at: unix_now(),
            open: HashMap::new(),
            open_order: Vec::new(),
            ignored: Vec::new(),
            completed: Vec::new(),
            next_output_index: 0,
            usage: Usage {
                input_tokens: None,
                output_tokens: None,
                cache_read_input_tokens: None,
                cache_creation_input_tokens: None,
                unknown: Map::new(),
            },
            usage_seen: false,
            stop_reason: None,
            message_delta_seen: false,
            terminal_sent: false,
            outcome: StreamOutcome::Running,
        }
    }
}
