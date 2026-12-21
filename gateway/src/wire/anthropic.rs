//! 上游侧的 Anthropic Messages wire 类型：请求、消息、内容块、响应、用量、SSE 事件、错误信封。
//!
//! 两条转换入口（chat/ 与 responses/）都在这组类型上做「Anthropic → OpenAI」的转换，
//! 所以定义只有这一份。本文件不认识 HTTP、不做转换——只描述线上的形状。

use serde::{Deserialize, Serialize};
use serde_json::Value;

use super::UnknownFields;

// ─── 上游侧：Anthropic Messages ───────────────────────────────────────────────

/// Anthropic Messages 请求（上游侧，网关构造后发出）。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct MessagesRequest {
    /// 模型名，原样转发。
    pub model: String,
    /// 消息列表。
    pub messages: Vec<MessagesMessage>,
    /// 输出 token 上限。Anthropic 必填。
    pub max_tokens: u32,
    /// 系统提示（由 OpenAI 的 system 消息合并而来）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub system: Option<String>,
    /// 采样温度。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub temperature: Option<f64>,
    /// 核采样。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub top_p: Option<f64>,
    /// 停止序列。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stop_sequences: Option<Vec<String>>,
    /// 是否流式。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stream: Option<bool>,
    /// 工具定义。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tools: Option<Vec<MessagesTool>>,
    /// 工具选择策略。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_choice: Option<MessagesToolChoice>,
    /// 思考模式开关（DeepSeek Anthropic 兼容格式：`{"type":"enabled|disabled"}`）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub thinking: Option<ThinkingSetting>,
    /// 思考强度（DeepSeek Anthropic 兼容格式：`{"effort":"low|high|max"}`）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub output_config: Option<OutputConfig>,
    /// 未建模的字段，原样保留。
    #[serde(flatten)]
    pub unknown: UnknownFields,
}

/// Anthropic 兼容的思考模式开关。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ThinkingSetting {
    /// `enabled` / `disabled`。
    #[serde(rename = "type")]
    pub kind: String,
}

/// Anthropic 兼容的思考强度配置。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct OutputConfig {
    /// `low` / `high` / `max`（由调用方归一化后传入）。
    pub effort: String,
}

/// Anthropic 的一条消息。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct MessagesMessage {
    /// 角色（`user` / `assistant`）。
    pub role: String,
    /// 内容块数组。
    pub content: Vec<ContentBlock>,
}

/// Anthropic 的工具定义。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct MessagesTool {
    /// 工具名。
    pub name: String,
    /// 工具描述。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub description: Option<String>,
    /// 参数 JSON Schema。
    pub input_schema: Value,
}

/// Anthropic 的工具选择策略。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum MessagesToolChoice {
    /// 模型自行决定。
    Auto {
        /// 是否禁用并行工具调用。
        #[serde(default, skip_serializing_if = "Option::is_none")]
        disable_parallel_tool_use: Option<bool>,
    },
    /// 必须调用某个工具。
    Any {
        /// 是否禁用并行工具调用。
        #[serde(default, skip_serializing_if = "Option::is_none")]
        disable_parallel_tool_use: Option<bool>,
    },
    /// 必须调用指定的那个工具。
    Tool {
        /// 工具名。
        name: String,
    },
}

/// Anthropic 的一个内容块。
///
/// 块的类型是异构的（文本 / 工具调用 / 工具结果 / 思维链 / 图片），这里用**一个结构体 +
/// 可选字段**表达，不做互斥建模：类型判定靠 `kind`，其余字段原样保留。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ContentBlock {
    /// 块类型（`text` / `tool_use` / `tool_result` / `thinking` / `image`）。
    #[serde(rename = "type")]
    pub kind: String,
    /// 文本内容。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub text: Option<String>,
    /// 工具调用 id（`tool_use`）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub id: Option<String>,
    /// 工具名（`tool_use`）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub name: Option<String>,
    /// 工具入参（`tool_use`）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub input: Option<Value>,
    /// 被回应的工具调用 id（`tool_result`）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_use_id: Option<String>,
    /// 工具结果内容（`tool_result`）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub content: Option<Value>,
    /// 思维链文本（`thinking`）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub thinking: Option<String>,
    /// 思维链签名（`thinking`）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub signature: Option<String>,
    /// 未建模的字段，原样保留。
    #[serde(flatten)]
    pub unknown: UnknownFields,
}

/// Anthropic Messages 非流式响应。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct MessagesResponse {
    /// 响应 id（下游原样使用，不编造）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub id: Option<String>,
    /// 对象类型，恒为 `message`。
    #[serde(rename = "type", default, skip_serializing_if = "Option::is_none")]
    pub kind: Option<String>,
    /// 角色。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub role: Option<String>,
    /// 实际服务的模型名。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub model: Option<String>,
    /// 内容块数组。缺失时由 WP03 按「能转则转」处理。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub content: Option<Vec<ContentBlock>>,
    /// 停止原因。取值集合由 `mapping::finish_reason` 负责映射。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stop_reason: Option<String>,
    /// 命中的停止序列。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stop_sequence: Option<String>,
    /// 用量。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub usage: Option<Usage>,
    /// 未建模的字段，原样保留。
    #[serde(flatten)]
    pub unknown: UnknownFields,
}

/// Anthropic 的用量。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Usage {
    /// 输入 token 数。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub input_tokens: Option<u32>,
    /// 输出 token 数。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub output_tokens: Option<u32>,
    /// 命中缓存的输入 token 数。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cache_read_input_tokens: Option<u32>,
    /// 写入缓存的输入 token 数。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cache_creation_input_tokens: Option<u32>,
    /// 未建模的字段，原样保留。
    #[serde(flatten)]
    pub unknown: UnknownFields,
}

/// Anthropic 的一个流式事件。
///
/// 已知事件走 `Known`；**未知事件类型整份保留**在 `Unknown` 里（连 `type` 也在其中），
/// WP04 据此记诊断而不是丢弃。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(untagged)]
pub enum MessagesEvent {
    /// 已知事件。装箱是为了让两个变体的大小接近（`KnownEvent` 有 264 字节）。
    Known(Box<KnownEvent>),
    /// 未知事件类型：原始内容原样保留。
    Unknown(Value),
}

/// Anthropic 已知流式事件的类型分派。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum KnownEvent {
    /// `message_start`：整条消息的开头。
    MessageStart {
        /// 消息本体。
        message: MessagesResponse,
    },
    /// `content_block_start`：一个内容块开始。
    ContentBlockStart {
        /// 内容块序号。
        index: u32,
        /// 内容块本体。
        content_block: ContentBlock,
    },
    /// `content_block_delta`：内容块的增量。
    ContentBlockDelta {
        /// 内容块序号。
        index: u32,
        /// 增量本体。
        delta: ContentBlockDelta,
    },
    /// `content_block_stop`：一个内容块结束。
    ContentBlockStop {
        /// 内容块序号。
        index: u32,
    },
    /// `message_delta`：消息级增量（停止原因等）。
    MessageDelta {
        /// 增量本体。
        delta: MessageDelta,
        /// 用量（可能只在最后一条出现）。
        #[serde(default)]
        usage: Option<Usage>,
    },
    /// `message_stop`：消息结束。
    MessageStop,
    /// `ping`：心跳。
    Ping,
    /// `error`：流中途的错误。
    Error {
        /// 错误本体。
        error: UpstreamError,
    },
}

/// Anthropic 的内容块增量。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ContentBlockDelta {
    /// 增量类型（`text_delta` / `input_json_delta` / `thinking_delta` …）。
    #[serde(rename = "type")]
    pub kind: String,
    /// 文本增量。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub text: Option<String>,
    /// 工具入参的 JSON 片段。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub partial_json: Option<String>,
    /// 思维链增量。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub thinking: Option<String>,
    /// 思维链签名。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub signature: Option<String>,
    /// 未建模的字段，原样保留。
    #[serde(flatten)]
    pub unknown: UnknownFields,
}

/// Anthropic 的消息级增量。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct MessageDelta {
    /// 停止原因。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stop_reason: Option<String>,
    /// 命中的停止序列。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stop_sequence: Option<String>,
    /// 未建模的字段，原样保留。
    #[serde(flatten)]
    pub unknown: UnknownFields,
}

/// Anthropic 的错误对象。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct UpstreamError {
    /// 错误类型（`invalid_request_error` / `rate_limit_error` …）。
    #[serde(rename = "type")]
    pub error_type: String,
    /// 错误描述原文。转换时**原样保留**。
    pub message: String,
    /// 机器可读的错误码，原样保留。
    #[serde(default)]
    pub code: Option<String>,
    /// 未建模的字段，原样保留。
    #[serde(flatten)]
    pub unknown: UnknownFields,
}

/// Anthropic 的错误信封（`{"type":"error","error":{…}}`）。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct UpstreamErrorEnvelope {
    /// 信封类型，恒为 `error`。
    #[serde(rename = "type", default, skip_serializing_if = "Option::is_none")]
    pub kind: Option<String>,
    /// 错误本体。
    pub error: UpstreamError,
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{json, Map};

    /// 上游请求：可选字段缺省时**不**发 null（Anthropic 不接受 null）。
    #[test]
    fn messages_request_omits_absent_optional_fields() {
        let req = MessagesRequest {
            model: "m".to_string(),
            messages: vec![MessagesMessage {
                role: "user".to_string(),
                content: vec![ContentBlock {
                    kind: "text".to_string(),
                    text: Some("hi".to_string()),
                    id: None,
                    name: None,
                    input: None,
                    tool_use_id: None,
                    content: None,
                    thinking: None,
                    signature: None,
                    unknown: Map::new(),
                }],
            }],
            max_tokens: 4096,
            system: None,
            temperature: None,
            top_p: None,
            stop_sequences: None,
            stream: None,
            tools: None,
            tool_choice: None,
            thinking: None,
            output_config: None,
            unknown: Map::new(),
        };
        let v = serde_json::to_value(&req).unwrap();
        assert_eq!(
            v,
            json!({
                "model": "m",
                "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
                "max_tokens": 4096
            })
        );
        assert!(v.get("temperature").is_none());
    }

    /// 上游响应：未知字段保留。
    #[test]
    fn messages_response_round_trips_and_keeps_unknown_fields() {
        let raw = json!({
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-x",
            "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 3, "output_tokens": 5},
            "future_field": {"a": 1}
        });
        let resp: MessagesResponse = serde_json::from_value(raw.clone()).unwrap();
        assert_eq!(resp.id.as_deref(), Some("msg_1"));
        assert_eq!(resp.stop_reason.as_deref(), Some("end_turn"));
        assert_eq!(resp.usage.as_ref().unwrap().input_tokens, Some(3));
        assert!(resp.unknown.contains_key("future_field"));
        assert_eq!(serde_json::to_value(&resp).unwrap(), raw);
    }

    /// 流式事件：已知事件按类型分派；未知事件整份保留。
    #[test]
    fn messages_event_dispatches_known_and_keeps_unknown() {
        let known = json!({
            "type": "message_start",
            "message": {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "content": [],
                "usage": {"input_tokens": 3}
            }
        });
        let ev: MessagesEvent = serde_json::from_value(known).unwrap();
        let MessagesEvent::Known(boxed) = ev else {
            panic!("应是 message_start");
        };
        let KnownEvent::MessageStart { message } = *boxed else {
            panic!("应是 message_start");
        };
        assert_eq!(message.id.as_deref(), Some("msg_1"));
        assert_eq!(message.usage.unwrap().input_tokens, Some(3));

        let delta = json!({
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "he"}
        });
        let ev: MessagesEvent = serde_json::from_value(delta).unwrap();
        let MessagesEvent::Known(boxed) = ev else {
            panic!("应是 content_block_delta");
        };
        let KnownEvent::ContentBlockDelta { index, delta } = *boxed else {
            panic!("应是 content_block_delta");
        };
        assert_eq!(index, 0);
        assert_eq!(delta.text.as_deref(), Some("he"));

        let unknown = json!({"type": "brand_new", "payload": {"x": 1}});
        let ev: MessagesEvent = serde_json::from_value(unknown.clone()).unwrap();
        let MessagesEvent::Unknown(raw) = ev else {
            panic!("未知事件应保留原始内容");
        };
        assert_eq!(raw, unknown);
    }

    /// 上游错误信封：message 原文与 code 都留着。
    #[test]
    fn upstream_error_envelope_parses() {
        let raw = json!({
            "type": "error",
            "error": {"type": "rate_limit_error", "message": "slow down", "code": "429"}
        });
        let env: UpstreamErrorEnvelope = serde_json::from_value(raw).unwrap();
        assert_eq!(env.error.error_type, "rate_limit_error");
        assert_eq!(env.error.message, "slow down");
        assert_eq!(env.error.code.as_deref(), Some("429"));
    }
}
