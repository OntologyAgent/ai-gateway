//! OpenAI Responses 入口协议的受控类型。
//!
//! 只管**入口侧**（客户端发来的 Responses 形状、网关回给客户端的 Responses 形状）。
//! 上游侧（Anthropic Messages）的类型在 `src/chat/types.rs`，**直接引用、不复制**
//! （共享定义只有一份）。
//!
//! 不变量：
//! - **未知字段一律保留**：请求类型用 `#[serde(flatten)]` 把没建模的字段收进 `unknown`，
//!   WP02 据此产「忽略并记诊断」的条目。静默丢字段是本项目的红线。
//! - **只建模本 mission 需要的字段**：多模态内容块不做语义建模（WP02 直接 400），
//!   但要能**识别出**「这是多模态」。
//! - **托管能力字段建模但不使用**：`previous_response_id` / `conversation` / `background` /
//!   `text` / `prompt` 建模是为了 WP02 能**点名 400**，不是为了让它们生效。
//! - **类型层不做校验**：空 `input` / 未知 `role` / 未知 item 类型的拒绝规则是 WP02 的事。
//!
//! 本文件是纯类型 + 纯函数，不碰 HTTP、不碰请求路径。

use serde::de::{self, SeqAccess, Visitor};
use serde::{Deserialize, Deserializer, Serialize, Serializer};
use serde_json::{Map, Value};

/// 未知字段的存放处：一层 JSON 对象。
///
/// 类型固定为 `Map<String, Value>` 而不是 `HashMap`：保序，诊断输出的字段路径稳定。
pub type UnknownFields = Map<String, Value>;

// ─── 入口侧：请求 ────────────────────────────────────────────────────────────

/// OpenAI Responses 请求（入口侧）。
///
/// **未建模的字段不会被丢掉**——它们落在 `unknown` 里，WP02 据此决定「忽略并记诊断」。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ResponsesRequest {
    /// 请求的模型名。**原样转发**给上游，不做映射。
    ///
    /// 取 `Option`：缺省与「不是字符串」是两种不同的拒绝原因，由 WP02 在原始 JSON 上
    /// 分别判定（与 chat 入口同一条纪律），类型层不替它做决定。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub model: Option<String>,
    /// 对话输入：字符串或输入项数组。空输入的拒绝规则是 WP02 的事。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub input: Option<ResponsesInput>,
    /// 系统指令。官方是字符串；取 `Value` 是为了让 WP02 能对「不是字符串」**点名 400**，
    /// 而不是落进 serde 的通用 schema 错误。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub instructions: Option<Value>,
    /// 输出 token 上限。缺省时由 WP02 填既有配置默认值。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_output_tokens: Option<u32>,
    /// 采样温度。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub temperature: Option<f64>,
    /// 核采样。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub top_p: Option<f64>,
    /// 是否流式。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stream: Option<bool>,
    /// 工具定义。只有 `type: "function"` 有上游对应；托管工具由 WP02 判 400。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tools: Option<Vec<ResponsesTool>>,
    /// 工具选择策略。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_choice: Option<ResponsesToolChoice>,
    /// 是否允许并行工具调用。上游支持情况未知，WP02 忽略并记诊断。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub parallel_tool_calls: Option<bool>,
    /// 推理配置。**不映射**成 Anthropic `thinking`（会吞掉 `temperature` / `top_p` 改采样语义）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reasoning: Option<Value>,
    /// 开发者元数据。忽略并记诊断。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub metadata: Option<Value>,
    /// 是否由服务端保存响应。**不做**（C-012），忽略并记诊断。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub store: Option<bool>,
    /// 额外返回内容。忽略并记诊断。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub include: Option<Value>,
    /// 截断策略。忽略并记诊断。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub truncation: Option<Value>,
    /// 终端用户标识。忽略并记诊断。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub user: Option<String>,
    /// 服务层级。忽略并记诊断。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub service_tier: Option<Value>,
    /// 提示缓存键。忽略并记诊断。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub prompt_cache_key: Option<String>,
    /// 安全标识。忽略并记诊断。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub safety_identifier: Option<String>,
    /// 候选对数概率数。忽略并记诊断。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub top_logprobs: Option<u32>,
    /// 上一轮响应 id。**依赖托管状态，网关不做**（C-012），WP02 判 400。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub previous_response_id: Option<String>,
    /// 会话 id。同上，WP02 判 400。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub conversation: Option<Value>,
    /// 是否后台执行。异步轮询语义无法满足，WP02 判 400。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub background: Option<bool>,
    /// 文本输出配置（结构化输出）。上游无对应保证，WP02 判 400。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub text: Option<Value>,
    /// 提示模板引用。网关不认，WP02 判 400。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub prompt: Option<Value>,
    /// 未建模的顶层字段，原样保留。
    #[serde(flatten)]
    pub unknown: UnknownFields,
}

/// `input` 的两种形态：纯文本字符串，或输入项数组。
///
/// 手写 `Deserialize`：与 `ChatContent` 同一条理由——`untagged` 在带 `flatten` 的
/// 元素上有限制，手写访问器只依赖「字符串 / 序列」两个访问方法，行为确定。
#[derive(Debug, Clone, PartialEq)]
pub enum ResponsesInput {
    /// 纯文本：等价于一条 `user` 文本消息。
    Text(String),
    /// 输入项数组。
    Items(Vec<InputItem>),
}

impl Serialize for ResponsesInput {
    fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: Serializer,
    {
        match self {
            Self::Text(text) => serializer.serialize_str(text),
            Self::Items(items) => items.serialize(serializer),
        }
    }
}

impl<'de> Deserialize<'de> for ResponsesInput {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        struct InputVisitor;

        impl<'de> Visitor<'de> for InputVisitor {
            type Value = ResponsesInput;

            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("a string or an array of input items")
            }

            fn visit_str<E>(self, value: &str) -> Result<Self::Value, E>
            where
                E: de::Error,
            {
                Ok(ResponsesInput::Text(value.to_owned()))
            }

            fn visit_seq<A>(self, mut seq: A) -> Result<Self::Value, A::Error>
            where
                A: SeqAccess<'de>,
            {
                let mut items = Vec::new();
                while let Some(item) = seq.next_element::<InputItem>()? {
                    items.push(item);
                }
                Ok(ResponsesInput::Items(items))
            }
        }

        deserializer.deserialize_any(InputVisitor)
    }
}

/// 一个输入项。
///
/// 用**一个结构体 + 可选字段**表达，不做互斥建模：类型判定靠 `kind`，其余字段原样保留。
/// `kind` 取 `Option` 是因为 `message` 项允许省略 `type`（只写 `role` + `content`）。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct InputItem {
    /// 项类型（`message` / `function_call` / `function_call_output` / `reasoning` /
    /// `custom_tool_call` / `custom_tool_call_output` / `item_reference`）。
    ///
    /// 未知类型的拒绝规则是 WP02 的事；本类型只记录原值。
    #[serde(rename = "type", default, skip_serializing_if = "Option::is_none")]
    pub kind: Option<String>,
    /// 角色（`message` 项）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub role: Option<String>,
    /// 内容（`message` 项）：字符串或内容块数组。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub content: Option<ItemContent>,
    /// 工具调用 id（`function_call` / `function_call_output` / `custom_tool_call`）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub call_id: Option<String>,
    /// 工具名（`function_call` / `custom_tool_call`）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub name: Option<String>,
    /// 工具入参（`function_call`）：**字符串化的 JSON**。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub arguments: Option<String>,
    /// 工具结果（`function_call_output` / `custom_tool_call_output`）：字符串或内容块数组。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub output: Option<Value>,
    /// 自由格式工具入参（`custom_tool_call`）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub input: Option<String>,
    /// 项 id。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub id: Option<String>,
    /// 未建模的字段，原样保留。
    #[serde(flatten)]
    pub unknown: UnknownFields,
}

/// 输入项的内容：纯文本字符串，或内容块数组。
#[derive(Debug, Clone, PartialEq)]
pub enum ItemContent {
    /// 纯文本。
    Text(String),
    /// 内容块数组。
    Parts(Vec<ResponsesContentPart>),
}

impl Serialize for ItemContent {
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

impl<'de> Deserialize<'de> for ItemContent {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        struct ContentVisitor;

        impl<'de> Visitor<'de> for ContentVisitor {
            type Value = ItemContent;

            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("a string or an array of content parts")
            }

            fn visit_str<E>(self, value: &str) -> Result<Self::Value, E>
            where
                E: de::Error,
            {
                Ok(ItemContent::Text(value.to_owned()))
            }

            fn visit_seq<A>(self, mut seq: A) -> Result<Self::Value, A::Error>
            where
                A: SeqAccess<'de>,
            {
                let mut parts = Vec::new();
                while let Some(part) = seq.next_element::<ResponsesContentPart>()? {
                    parts.push(part);
                }
                Ok(ItemContent::Parts(parts))
            }
        }

        deserializer.deserialize_any(ContentVisitor)
    }
}

/// 一个输入内容块。**只为文本建模**；多模态块（`input_image` / `input_file` /
/// `input_audio`）原样留在 `unknown` 里，由 WP02 识别并判 400。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ResponsesContentPart {
    /// 内容块类型（`input_text` / `output_text` / `text` / `input_image` / …）。
    #[serde(rename = "type")]
    pub kind: String,
    /// 文本块的内容。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub text: Option<String>,
    /// 其余字段（`image_url` / `file_id` / `input_audio` 等），原样保留。
    #[serde(flatten)]
    pub unknown: UnknownFields,
}

/// 一个工具定义。
///
/// Responses 的函数工具是**扁平**形状（`{"type":"function","name":…,"parameters":…}`），
/// 与 Chat Completions 的嵌套 `function` 不同。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ResponsesTool {
    /// 工具类型。只有 `function` 有上游对应；托管工具与 `custom` 由 WP02 判 400。
    #[serde(rename = "type")]
    pub kind: String,
    /// 工具名。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub name: Option<String>,
    /// 工具描述。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub description: Option<String>,
    /// 参数 JSON Schema，原样透传给上游 `input_schema`。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub parameters: Option<Value>,
    /// 严格模式开关。上游不认，WP02 丢弃并记诊断。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub strict: Option<bool>,
    /// 未建模的字段，原样保留。
    #[serde(flatten)]
    pub unknown: UnknownFields,
}

/// 工具选择策略：模式字符串，或指定某个函数。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(untagged)]
pub enum ResponsesToolChoice {
    /// `"none"` / `"auto"` / `"required"`。
    Mode(String),
    /// 指定必须调用的函数（扁平形状：`{"type":"function","name":"f"}`）。
    Named(ToolChoiceNamed),
}

/// 指定函数的工具选择。
///
/// **不带 `flatten`**：外层是 `untagged`，带 `flatten` 的变体在 `untagged` 下不可靠。
/// 形状是否被支持由 WP02 在原始 JSON 上先判，落到这里的只可能是能解析的形态。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ToolChoiceNamed {
    /// 类型。WP02 要求恒为 `function`，其它取值 400。
    #[serde(rename = "type")]
    pub kind: String,
    /// 被指定的函数名。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub name: Option<String>,
}

// ─── 入口侧：响应 ────────────────────────────────────────────────────────────

/// OpenAI Responses 非流式响应（网关构造后回给客户端）。
///
/// **回显字段一律写 `null` 也不省略**：客户端按官方形状解析，缺字段与 `null` 不等价。
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ResponsesResponse {
    /// 响应 id：上游 message id **原样**（不加 `resp_` 前缀、不编造）。
    pub id: String,
    /// 对象类型，恒为 `response`。
    pub object: String,
    /// 创建时间（Unix 秒）。同一条流里所有事件共用同一个值。
    pub created_at: u64,
    /// 状态（`completed` / `incomplete` / `failed` / `in_progress`）。
    pub status: String,
    /// 实际服务的模型名。
    pub model: String,
    /// 输出项数组。
    pub output: Vec<OutputItem>,
    /// 用量。算不出来时写 `null`，不写 0。
    pub usage: Option<ResponsesUsage>,
    /// 未完成原因（`status == "incomplete"` 时有值）。
    pub incomplete_details: Option<IncompleteDetails>,
    /// 失败原因（`status == "failed"` 时有值）。
    pub error: Option<ResponsesError>,
    /// 回显：系统指令。
    pub instructions: Option<Value>,
    /// 回显：工具定义。
    pub tools: Option<Value>,
    /// 回显：工具选择。
    pub tool_choice: Option<Value>,
    /// 回显：采样温度。
    pub temperature: Option<f64>,
    /// 回显：核采样。
    pub top_p: Option<f64>,
    /// 回显：是否允许并行工具调用。
    pub parallel_tool_calls: Option<bool>,
    /// 回显：开发者元数据。
    pub metadata: Option<Value>,
    /// 回显：上一轮响应 id。**恒为 `null`**（不做托管状态）。
    pub previous_response_id: Option<String>,
    /// 回显：是否保存。**恒为 `false`**（不做托管状态）。
    pub store: Option<bool>,
    /// 回显：截断策略。
    pub truncation: Option<Value>,
    /// 回显：终端用户标识。
    pub user: Option<String>,
}

/// 一个输出项。
#[derive(Debug, Clone, PartialEq, Serialize)]
#[serde(tag = "type")]
pub enum OutputItem {
    /// 助手文本消息。
    #[serde(rename = "message")]
    Message {
        /// 项 id（可回溯到上游，见 `mapping::message_item_id`）。
        id: String,
        /// 项状态，恒为 `completed`。
        status: String,
        /// 角色，恒为 `assistant`。
        role: String,
        /// 内容块数组。
        content: Vec<OutputContentPart>,
    },
    /// 工具调用。
    #[serde(rename = "function_call")]
    FunctionCall {
        /// 项 id：上游 `tool_use.id` 原样。
        id: String,
        /// 项状态，恒为 `completed`。
        status: String,
        /// 调用 id：上游 `tool_use.id` 原样（与 `id` 相同，不编造）。
        call_id: String,
        /// 工具名。
        name: String,
        /// 入参：**字符串化的 JSON**。
        arguments: String,
    },
    /// 推理摘要（Anthropic `thinking` 的落点）。
    #[serde(rename = "reasoning")]
    Reasoning {
        /// 项 id（见 `mapping::reasoning_item_id`）。
        id: String,
        /// 摘要数组。
        summary: Vec<SummaryPart>,
    },
}

/// 输出内容块。
#[derive(Debug, Clone, PartialEq, Serialize)]
#[serde(tag = "type")]
pub enum OutputContentPart {
    /// 助手文本。
    #[serde(rename = "output_text")]
    OutputText {
        /// 文本内容。
        text: String,
        /// 注解数组。v1 恒为空。
        annotations: Vec<Value>,
    },
}

/// 推理摘要的一段。
#[derive(Debug, Clone, PartialEq, Serialize)]
#[serde(tag = "type")]
pub enum SummaryPart {
    /// 摘要文本。
    #[serde(rename = "summary_text")]
    SummaryText {
        /// 摘要内容。
        text: String,
    },
}

/// Responses 的用量（OpenAI 语义：`input_tokens` 含缓存）。
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ResponsesUsage {
    /// 输入 token 数（含缓存读与缓存写）。
    pub input_tokens: Option<u32>,
    /// 输入明细。
    pub input_tokens_details: Option<InputTokensDetails>,
    /// 输出 token 数。
    pub output_tokens: Option<u32>,
    /// 输出明细。**缺失时整个字段不出现**（不是写 `null`）。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub output_tokens_details: Option<OutputTokensDetails>,
    /// 合计。只在输入与输出都算得出来时才有值。
    pub total_tokens: Option<u32>,
}

/// 输入 token 明细。
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct InputTokensDetails {
    /// 命中缓存的输入 token 数。
    pub cached_tokens: Option<u32>,
}

/// 输出 token 明细。
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct OutputTokensDetails {
    /// 推理 token 数。
    pub reasoning_tokens: Option<u32>,
}

/// 未完成原因。
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct IncompleteDetails {
    /// 原因（撞到输出上限时为 `max_output_tokens`）。
    pub reason: String,
}

/// 失败原因。
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ResponsesError {
    /// 机器可读错误码。
    pub code: String,
    /// 给人看的说明。**不含上游原文**（截断 / 超限没有原文可留）。
    pub message: String,
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// 入口请求往返：未建模的字段必须原样回来（WP02 产诊断的前提）。
    #[test]
    fn request_round_trips_and_keeps_unknown_fields() {
        let raw = json!({
            "model": "gpt-5",
            "input": "hi",
            "instructions": "be brief",
            "max_output_tokens": 100,
            "store": false,
            "future_field": {"a": 1}
        });
        let req: ResponsesRequest = serde_json::from_value(raw.clone()).unwrap();
        assert_eq!(req.model.as_deref(), Some("gpt-5"));
        assert_eq!(req.input, Some(ResponsesInput::Text("hi".to_string())));
        assert_eq!(req.instructions, Some(json!("be brief")));
        assert_eq!(req.max_output_tokens, Some(100));
        assert_eq!(req.store, Some(false));
        assert_eq!(req.unknown.get("future_field"), Some(&json!({"a": 1})));
        assert_eq!(serde_json::to_value(&req).unwrap(), raw);
    }

    /// `input` 的两种形态：字符串与输入项数组。
    #[test]
    fn input_accepts_string_and_item_array() {
        let text: ResponsesRequest =
            serde_json::from_value(json!({"model": "m", "input": "hi"})).unwrap();
        assert_eq!(text.input, Some(ResponsesInput::Text("hi".to_string())));

        let items: ResponsesRequest = serde_json::from_value(json!({
            "model": "m",
            "input": [
                {"role": "user", "content": "hi"},
                {"type": "function_call", "call_id": "c1", "name": "f", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "c1", "output": "ok"}
            ]
        }))
        .unwrap();
        let Some(ResponsesInput::Items(items)) = items.input else {
            panic!("应是输入项数组");
        };
        assert_eq!(items.len(), 3);
        // message 项允许省略 type
        assert_eq!(items[0].kind, None);
        assert_eq!(items[0].role.as_deref(), Some("user"));
        assert_eq!(items[0].content, Some(ItemContent::Text("hi".to_string())));
        assert_eq!(items[1].kind.as_deref(), Some("function_call"));
        assert_eq!(items[1].arguments.as_deref(), Some("{}"));
        assert_eq!(items[2].output, Some(json!("ok")));
    }

    /// 内容块数组：文本块正常建模，多模态块原样保留（WP02 据此判 400）。
    #[test]
    fn content_parts_keep_multimodal_blocks_for_rejection() {
        let raw = json!({
            "role": "user",
            "content": [
                {"type": "input_text", "text": "看这张图"},
                {"type": "input_image", "image_url": "http://example/i.png"}
            ]
        });
        let item: InputItem = serde_json::from_value(raw.clone()).unwrap();
        let Some(ItemContent::Parts(parts)) = &item.content else {
            panic!("应是内容块数组");
        };
        assert_eq!(parts.len(), 2);
        assert_eq!(parts[0].kind, "input_text");
        assert_eq!(parts[0].text.as_deref(), Some("看这张图"));
        assert_eq!(parts[1].kind, "input_image");
        assert!(parts[1].unknown.contains_key("image_url"));
        assert_eq!(serde_json::to_value(&item).unwrap(), raw);
    }

    /// 工具定义是扁平形状；`tool_choice` 的两种形态都收。
    #[test]
    fn tools_are_flat_and_tool_choice_accepts_both_shapes() {
        let raw = json!({
            "model": "m",
            "tools": [{"type": "function", "name": "f", "parameters": {"type": "object"}}],
            "tool_choice": {"type": "function", "name": "f"}
        });
        let req: ResponsesRequest = serde_json::from_value(raw.clone()).unwrap();
        let tools = req.tools.as_ref().unwrap();
        assert_eq!(tools[0].kind, "function");
        assert_eq!(tools[0].name.as_deref(), Some("f"));
        assert_eq!(
            req.tool_choice,
            Some(ResponsesToolChoice::Named(ToolChoiceNamed {
                kind: "function".to_string(),
                name: Some("f".to_string()),
            }))
        );
        assert_eq!(serde_json::to_value(&req).unwrap(), raw);

        let auto: ResponsesRequest =
            serde_json::from_value(json!({"model": "m", "tool_choice": "auto"})).unwrap();
        assert_eq!(
            auto.tool_choice,
            Some(ResponsesToolChoice::Mode("auto".to_string()))
        );
    }

    /// 托管能力字段建模但不使用：WP02 靠它们点名 400。
    #[test]
    fn hosted_state_fields_are_modelled_for_rejection() {
        let req: ResponsesRequest = serde_json::from_value(json!({
            "model": "m",
            "input": "hi",
            "previous_response_id": "resp_1",
            "conversation": {"id": "conv_1"},
            "background": true,
            "text": {"format": {"type": "json_schema"}},
            "prompt": {"id": "pmpt_1"}
        }))
        .unwrap();
        assert_eq!(req.previous_response_id.as_deref(), Some("resp_1"));
        assert_eq!(req.conversation, Some(json!({"id": "conv_1"})));
        assert_eq!(req.background, Some(true));
        assert!(req.text.is_some());
        assert!(req.prompt.is_some());
    }

    /// 响应形状：回显字段写 `null` 也不省略；`output_tokens_details` 缺失时整个字段不出现。
    #[test]
    fn response_shape_keeps_null_echo_fields_and_omits_absent_details() {
        let resp = ResponsesResponse {
            id: "msg_1".to_string(),
            object: "response".to_string(),
            created_at: 7,
            status: "completed".to_string(),
            model: "claude-x".to_string(),
            output: vec![OutputItem::Message {
                id: "msg_1_msg_0".to_string(),
                status: "completed".to_string(),
                role: "assistant".to_string(),
                content: vec![OutputContentPart::OutputText {
                    text: "ok".to_string(),
                    annotations: vec![],
                }],
            }],
            usage: Some(ResponsesUsage {
                input_tokens: Some(3),
                input_tokens_details: Some(InputTokensDetails {
                    cached_tokens: Some(0),
                }),
                output_tokens: Some(5),
                output_tokens_details: None,
                total_tokens: Some(8),
            }),
            incomplete_details: None,
            error: None,
            instructions: None,
            tools: None,
            tool_choice: None,
            temperature: None,
            top_p: None,
            parallel_tool_calls: None,
            metadata: None,
            previous_response_id: None,
            store: Some(false),
            truncation: None,
            user: None,
        };
        let v = serde_json::to_value(&resp).unwrap();
        // 回显字段写 null，不省略
        assert_eq!(v["instructions"], Value::Null);
        assert_eq!(v["previous_response_id"], Value::Null);
        assert_eq!(v["store"], json!(false));
        // output_tokens_details 缺失 → 整个字段不出现
        assert!(v["usage"].get("output_tokens_details").is_none());
        assert_eq!(v["usage"]["input_tokens"], json!(3));
        assert_eq!(v["output"][0]["type"], json!("message"));
        assert_eq!(v["output"][0]["content"][0]["type"], json!("output_text"));
        assert_eq!(v["output"][0]["content"][0]["text"], json!("ok"));
    }

    /// 三种输出项的线上形状。
    #[test]
    fn output_items_serialise_to_openai_shapes() {
        let call = OutputItem::FunctionCall {
            id: "toolu_1".to_string(),
            status: "completed".to_string(),
            call_id: "toolu_1".to_string(),
            name: "get_weather".to_string(),
            arguments: "{\"city\":\"BJ\"}".to_string(),
        };
        assert_eq!(
            serde_json::to_value(&call).unwrap(),
            json!({
                "type": "function_call",
                "id": "toolu_1",
                "status": "completed",
                "call_id": "toolu_1",
                "name": "get_weather",
                "arguments": "{\"city\":\"BJ\"}"
            })
        );

        let reasoning = OutputItem::Reasoning {
            id: "rs_msg_1_0".to_string(),
            summary: vec![SummaryPart::SummaryText {
                text: "because".to_string(),
            }],
        };
        assert_eq!(
            serde_json::to_value(&reasoning).unwrap(),
            json!({
                "type": "reasoning",
                "id": "rs_msg_1_0",
                "summary": [{"type": "summary_text", "text": "because"}]
            })
        );
    }
}
