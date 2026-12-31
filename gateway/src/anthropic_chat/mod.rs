//! OpenAI Chat Completions 作为**上游**的转换：Anthropic Messages ↔ OpenAI Chat。
//!
//! 这一组转换让网关能把 Anthropic Messages 和 OpenAI Responses 入口的请求发到
//! `openai_chat` 接入点（OpenRouter、硅基流动、Gemini 兼容面、百炼等），同时把
//! 上游的 `chat.completion` / `chat.completion.chunk` 转回 Anthropic 形状。
//!
//! 三条入口的协议矩阵（第一版）：
//! - `anthropic_messages` → `anthropic_messages`：直通；
//! - `anthropic_messages` → `openai_chat`：本模块；
//! - `openai_chat` → `openai_chat`：直通；
//! - `openai_chat` → `anthropic_messages`：`chat/`（既有）；
//! - `openai_responses` → `openai_responses`：直通；
//! - `openai_responses` → `anthropic_messages`：`responses/`（既有）；
//! - `openai_responses` → `openai_chat`：`responses/` 先转 Anthropic，再过本模块。
//!
//! 边界：纯转换，不碰 HTTP、不读全局状态。上线/重试/熔断由 router 负责。

pub mod request;
pub mod response;
pub mod stream;

pub use request::to_chat_request;
pub use response::{convert_non_stream, ConvertedAnthropic};
pub use stream::AnthropicStreamConverter;

use crate::wire::diagnostics::{self, Diagnostic};

/// 入口侧格式名：Anthropic Messages。
pub const SOURCE_FORMAT: &str = "anthropic.messages";
/// 上游侧格式名：OpenAI Chat Completions。
pub const TARGET_FORMAT: &str = "openai.chat_completions";

/// 按本方向的两端格式名落盘一批诊断。
pub fn emit_all(diagnostics: &[Diagnostic]) {
    diagnostics::emit_all_with_formats(diagnostics, SOURCE_FORMAT, TARGET_FORMAT, None);
}

impl crate::pipeline::stream::ConverterDrive for AnthropicStreamConverter {
    fn feed(&mut self, bytes: &[u8]) -> crate::pipeline::stream::FeedOutcome {
        AnthropicStreamConverter::feed(self, bytes)
    }
    fn finish(&mut self) -> crate::pipeline::stream::FeedOutcome {
        AnthropicStreamConverter::finish(self)
    }
    fn on_transport_error(&mut self) -> crate::pipeline::stream::FeedOutcome {
        AnthropicStreamConverter::on_transport_error(self)
    }
    fn outcome(&self) -> crate::wire::framing::StreamOutcome {
        AnthropicStreamConverter::outcome(self)
    }
    fn is_finished(&self) -> bool {
        AnthropicStreamConverter::is_finished(self)
    }
    fn is_failed(&self) -> bool {
        AnthropicStreamConverter::is_failed(self)
    }
    fn take_diagnostics(&mut self) -> Vec<diagnostics::DiagnosticBatch> {
        let diagnostics = AnthropicStreamConverter::take_diagnostics(self);
        if diagnostics.is_empty() {
            Vec::new()
        } else {
            vec![diagnostics::DiagnosticBatch {
                source_format: SOURCE_FORMAT,
                target_format: TARGET_FORMAT,
                diagnostics,
            }]
        }
    }
}
