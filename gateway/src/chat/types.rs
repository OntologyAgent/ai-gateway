//! OpenAI Chat Completions 入口协议 与 Anthropic Messages 上游协议 的受控类型。
//!
//! 两端类型各占一半，**互不引用**（原则 14：转换与适配分开）：
//! - 入口侧（`ChatRequest` / `ChatMessage` / `ToolDef` / …）：客户端发来的 OpenAI 形状；
//! - 上游侧（`MessagesRequest` / `MessagesResponse` / `ContentBlock` / …）：网关发往 Anthropic 的形状。
//!
//! 不变量：
//! - **未知字段一律保留**：请求与响应类型都用 `#[serde(flatten)]` 把没建模的字段收进
//!   `unknown`，WP02 / WP03 据此产「忽略并记诊断」的条目。静默丢字段是本项目的红线。
//! - **只建模本 mission 需要的字段**：多模态内容块不做语义建模（WP02 直接 400）。
//! - **类型层不做校验**：空 `messages` / 未知 `role` / `n != 1` 的拒绝规则是 WP02 的事。
//!
//! 本文件是纯类型 + 纯函数，不碰 HTTP、不碰请求路径。

use crate::wire::UnknownFields;
use serde::de::{self, SeqAccess, Visitor};
use serde::{Deserialize, Deserializer, Serialize, Serializer};
use serde_json::Value;

/// 工具调用类型：OpenAI 与 Anthropic 都恒为 `function`。
fn default_tool_type() -> String {
    "function".to_string()
}

// ─── 入口侧：OpenAI Chat Completions ──────────────────────────────────────────

/// OpenAI Chat Completions 请求（入口侧）。
///
/// 只建模本 mission 需要的字段。**未建模的字段不会被丢掉**——它们落在 `unknown` 里，
/// WP02 据此决定「忽略并记诊断」（例如 `response_format` / `logprobs` / `seed`）。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ChatRequest {
    /// 请求的模型名。**原样转发**给上游，不做映射。
    ///
    /// 取 `Option`：`.model` 的缺省处理口径（FR / F-05）尚未定，由 WP02 决定，
    /// 类型层不替它做决定。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub model: Option<String>,
    /// 对话消息。空数组的拒绝规则是 WP02 的事。
    #[serde(default)]
    pub messages: Vec<ChatMessage>,
    /// 采样温度。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub temperature: Option<f64>,
    /// 核采样。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub top_p: Option<f64>,
    /// 停止序列：单个字符串或字符串数组。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stop: Option<StopSequences>,
    /// `max_tokens`。缺省时由 WP02 填配置默认值。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_tokens: Option<u32>,
    /// `max_completion_tokens`：`max_tokens` 的别名。两者同时出现时以本字段为准并记诊断。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_completion_tokens: Option<u32>,
    /// 是否流式。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stream: Option<bool>,
    /// 流式选项（目前只有 `include_usage`）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stream_options: Option<StreamOptions>,
    /// 工具定义。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tools: Option<Vec<ToolDef>>,
    /// 工具选择策略。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_choice: Option<ToolChoice>,
    /// 候选数。`n != 1` 的语义无法满足，由 WP02 判 400。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub n: Option<u32>,
    /// 终端用户标识（只做归属，不进上游）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub user: Option<String>,
    /// 思考模式开关（DeepSeek 兼容：`{"type":"enabled|disabled"}`）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub thinking: Option<Value>,
    /// 思考强度（DeepSeek 兼容 `low` / `high` / `max` 及别名）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reasoning_effort: Option<Value>,
    /// 未建模的顶层字段，原样保留。
    #[serde(flatten)]
    pub unknown: UnknownFields,
}

/// OpenAI 停止序列：字符串或字符串数组。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(untagged)]
pub enum StopSequences {
    /// 单个停止序列。
    One(String),
    /// 多个停止序列。
    Many(Vec<String>),
}

/// 一条 OpenAI 消息。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ChatMessage {
    /// 消息角色（`system` / `user` / `assistant` / `tool`）。
    ///
    /// 未知角色的拒绝规则是 WP02 的事；本类型只记录原值。
    pub role: String,
    /// 消息内容。缺省（只带 `tool_calls` 的 assistant 消息）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub content: Option<ChatContent>,
    /// 可选的消息名。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub name: Option<String>,
    /// assistant 侧发起的工具调用。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_calls: Option<Vec<ToolCall>>,
    /// `role: "tool"` 消息回指的工具调用 id。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_call_id: Option<String>,
    /// 未建模的消息字段，原样保留。
    #[serde(flatten)]
    pub unknown: UnknownFields,
}

/// OpenAI 消息内容：纯文本字符串，或内容块数组。
///
/// 手写 `Deserialize`：字符串与数组两种形状用 `untagged` 会在内容块上遇到
/// `flatten` 的限制；手写访问器只依赖「字符串 / 序列」两个访问方法，行为确定。
#[derive(Debug, Clone, PartialEq)]
pub enum ChatContent {
    /// 纯文本。
    Text(String),
    /// 内容块数组。
    Parts(Vec<ContentPart>),
}

impl Serialize for ChatContent {
    fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: Serializer,
    {
        match self {
            Self::Text(text) => serializer.serialize_str(text),
            Self::Parts(parts) => parts.serialize(serializer),
        }
    }
}

impl<'de> Deserialize<'de> for ChatContent {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        struct ContentVisitor;

        impl<'de> Visitor<'de> for ContentVisitor {
            type Value = ChatContent;

            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("a string or an array of content parts")
            }

            fn visit_str<E>(self, value: &str) -> Result<Self::Value, E>
            where
                E: de::Error,
            {
                Ok(ChatContent::Text(value.to_owned()))
            }

            fn visit_seq<A>(self, mut seq: A) -> Result<Self::Value, A::Error>
            where
                A: SeqAccess<'de>,
            {
                let mut parts = Vec::new();
                while let Some(part) = seq.next_element::<ContentPart>()? {
                    parts.push(part);
                }
                Ok(ChatContent::Parts(parts))
            }
        }

        deserializer.deserialize_any(ContentVisitor)
    }
}

/// 一个内容块。**只为文本建模**；多模态块（`image_url` 等）原样留在 `unknown` 里，
/// 由 WP02 识别并判 400。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ContentPart {
    /// 内容块类型（`text` / `image_url` / …）。
    #[serde(rename = "type")]
    pub kind: String,
    /// 文本块的内容。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub text: Option<String>,
    /// 其余字段（`image_url` / `input_audio` 等），原样保留。
    #[serde(flatten)]
    pub unknown: UnknownFields,
}

/// 助手消息里的一个工具调用。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ToolCall {
    /// 工具调用 id。与上游 `tool_use.id` 一一对应（见 `mapping::tool_call_id`）。
    pub id: String,
    /// 调用类型，恒为 `function`。
    #[serde(rename = "type", default = "default_tool_type")]
    pub kind: String,
    /// 被调用的函数。
    pub function: FunctionCall,
    /// 未建模的字段，原样保留。
    #[serde(flatten)]
    pub unknown: UnknownFields,
}

/// 工具调用的函数部分。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct FunctionCall {
    /// 函数名。
    pub name: String,
    /// 参数字符串（**字符串化的 JSON**，不是对象）。
    pub arguments: String,
}

/// 一个工具定义。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ToolDef {
    /// 工具类型，恒为 `function`。
    #[serde(rename = "type", default = "default_tool_type")]
    pub kind: String,
    /// 函数定义。
    pub function: FunctionDef,
    /// 未建模的字段，原样保留。
    #[serde(flatten)]
    pub unknown: UnknownFields,
}

/// 工具的函数定义。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct FunctionDef {
    /// 函数名。
    pub name: String,
    /// 函数描述。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub description: Option<String>,
    /// 参数 JSON Schema，原样透传给上游 `input_schema`。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub parameters: Option<Value>,
    /// 严格模式开关。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub strict: Option<bool>,
}

/// 工具选择策略：模式字符串，或指定某个函数。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(untagged)]
pub enum ToolChoice {
    /// `"none"` / `"auto"` / `"required"`。
    Mode(String),
    /// 指定必须调用的函数。
    Function(ToolChoiceFunction),
}

/// 指定函数的工具选择。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ToolChoiceFunction {
    /// 类型，恒为 `function`。
    #[serde(rename = "type", default = "default_tool_type")]
    pub kind: String,
    /// 被指定的函数。
    pub function: ToolChoiceFunctionSpec,
}

/// 被指定的函数名。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ToolChoiceFunctionSpec {
    /// 函数名。
    pub name: String,
}

/// 流式选项。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct StreamOptions {
    /// 是否在终止 chunk 之前下发用量。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub include_usage: Option<bool>,
    /// 未建模的字段，原样保留。
    #[serde(flatten)]
    pub unknown: UnknownFields,
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// 入口请求往返：未建模的字段必须原样回来（WP02 产诊断的前提）。
    #[test]
    fn chat_request_round_trips_and_keeps_unknown_fields() {
        let raw = json!({
            "model": "gpt-4o-mini",
            "messages": [
                {"role": "system", "content": "be brief"},
                {"role": "user", "content": "hi"}
            ],
            "response_format": {"type": "json_object"},
            "seed": 42,
            "logprobs": true
        });
        let req: ChatRequest = serde_json::from_value(raw.clone()).unwrap();
        assert_eq!(req.model.as_deref(), Some("gpt-4o-mini"));
        assert_eq!(req.messages.len(), 2);
        assert_eq!(req.messages[0].role, "system");
        assert_eq!(
            req.messages[1].content,
            Some(ChatContent::Text("hi".to_string()))
        );
        // 未建模的字段进 unknown，不被静默丢掉
        assert_eq!(
            req.unknown.get("response_format"),
            Some(&json!({"type": "json_object"}))
        );
        assert_eq!(req.unknown.get("seed"), Some(&json!(42)));
        assert_eq!(req.unknown.get("logprobs"), Some(&json!(true)));
        // 往返：再序列化回去，未知字段还在，一个字节不多一个字节不少
        assert_eq!(serde_json::to_value(&req).unwrap(), raw);
    }

    /// 内容块数组：文本块正常建模，多模态块原样保留（WP02 据此判 400）。
    #[test]
    fn chat_content_parses_text_and_parts() {
        let raw = json!({
            "role": "user",
            "content": [
                {"type": "text", "text": "看这张图"},
                {"type": "image_url", "image_url": {"url": "http://example/i.png"}}
            ]
        });
        let msg: ChatMessage = serde_json::from_value(raw.clone()).unwrap();
        let Some(ChatContent::Parts(parts)) = &msg.content else {
            panic!("content 应是内容块数组: {:?}", msg.content);
        };
        assert_eq!(parts.len(), 2);
        assert_eq!(parts[0].kind, "text");
        assert_eq!(parts[0].text.as_deref(), Some("看这张图"));
        assert_eq!(parts[1].kind, "image_url");
        assert!(parts[1].unknown.contains_key("image_url"));
        assert_eq!(serde_json::to_value(&msg).unwrap(), raw);
    }

    /// 工具调用往返：id 原样保留，arguments 是字符串化的 JSON。
    #[test]
    fn tool_calls_round_trip() {
        let raw = json!({
            "role": "assistant",
            "content": null,
            "tool_calls": [{
                "id": "call_1",
                "type": "function",
                "function": {"name": "get_weather", "arguments": "{\"city\":\"BJ\"}"}
            }]
        });
        let msg: ChatMessage = serde_json::from_value(raw.clone()).unwrap();
        let calls = msg.tool_calls.as_ref().unwrap();
        assert_eq!(calls[0].id, "call_1");
        assert_eq!(calls[0].kind, "function");
        assert_eq!(calls[0].function.name, "get_weather");
        assert_eq!(calls[0].function.arguments, "{\"city\":\"BJ\"}");
        // content 为 null 时不参与序列化
        assert_eq!(
            serde_json::to_value(&msg).unwrap(),
            json!({
                "role": "assistant",
                "tool_calls": [{
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": "{\"city\":\"BJ\"}"}
                }]
            })
        );
    }

    /// `stop` 与 `tool_choice` 的两种形状都收。
    #[test]
    fn stop_and_tool_choice_accept_both_shapes() {
        let one: ChatRequest =
            serde_json::from_value(json!({"messages": [], "stop": "END"})).unwrap();
        assert_eq!(one.stop, Some(StopSequences::One("END".to_string())));
        let many: ChatRequest =
            serde_json::from_value(json!({"messages": [], "stop": ["A", "B"]})).unwrap();
        assert_eq!(
            many.stop,
            Some(StopSequences::Many(vec!["A".to_string(), "B".to_string()]))
        );

        let auto: ChatRequest =
            serde_json::from_value(json!({"messages": [], "tool_choice": "auto"})).unwrap();
        assert_eq!(auto.tool_choice, Some(ToolChoice::Mode("auto".to_string())));
        let named: ChatRequest = serde_json::from_value(json!({
            "messages": [],
            "tool_choice": {"type": "function", "function": {"name": "f"}}
        }))
        .unwrap();
        assert_eq!(
            named.tool_choice,
            Some(ToolChoice::Function(ToolChoiceFunction {
                kind: "function".to_string(),
                function: ToolChoiceFunctionSpec {
                    name: "f".to_string()
                },
            }))
        );
    }
}
