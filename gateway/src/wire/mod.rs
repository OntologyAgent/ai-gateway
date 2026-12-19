//! 共享 wire 定义（原则 12：跨主题共用的类型只定义一份）。
//!
//! 两条转换入口都要碰的线上形状收在这一层；依赖单向——wire 不依赖任何入口模块，
//! chat/ 与 responses/ 互不依赖，都只向下依赖 wire。
//!
//! 内容：
//! - `anthropic`：上游侧 Anthropic Messages 类型（请求、响应、事件、错误信封、用量）；
//! - `error`：OpenAI 错误信封 + 网关错误分类；
//! - `mapping`：上游错误类型 → OpenAI 错误类型的映射；
//! - `diagnostics`：转换期诊断事件（协议无关）；
//! - `framing`：SSE 分帧器 + 流事件 / 结局 / 失败原因 / 用量合并；
//! - `headers`：转换面出站请求头的唯一构造点；
//! - `util`：URL 遮蔽与 Unix 秒。

use serde_json::{Map, Value};

pub mod anthropic;
pub mod diagnostics;
pub mod error;
pub mod framing;
pub mod headers;
pub mod mapping;
pub mod util;

/// 未知字段的存放处：一层 JSON 对象。
///
/// 类型固定为 `Map<String, Value>` 而不是 `HashMap`：保序，诊断输出的字段路径稳定。
pub type UnknownFields = Map<String, Value>;
