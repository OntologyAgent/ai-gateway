//! 流式转换：Anthropic Messages 事件流 → OpenAI Responses 事件流。
//!
//! 两层，各管一件事：
//! - **分帧**（复用 `chat::stream::SseFramer`）：把上游字节流切成完整 SSE 事件。
//!   分帧只有一套（C-011），本模块**不另写**。
//! - **转换**（`ResponsesStreamConverter`）：每个上游事件 → 零个或多个下游 Responses 事件帧。
//!
//! ## 输出分帧
//!
//! 每个事件写**两行**：
//!
//! ```text
//! event: {事件类型}
//! data: {json}
//!
//! ```
//!
//! 与设计文档 T1 的口径一致（T1 第四版曾写「只写 `data:`」，2026-12-09 已更正）。
//! 依据：cc-switch 的 `codex_responses_sse.rs:19` 把这两行称为 **standard framing**，
//! 因为它要输出 Codex 客户端认得的事件流；LiteLLM 只写 `data:` 是它自己 Python proxy
//! 的序列化选择（`base_llm/responses/streaming.rs:19-21`），不是协议要求。
//! 两行是单行的**超集**：只读 `data:` 的客户端不受影响，按 `event:` 行分派的也能认。
//!
//! 每个事件带 `sequence_number`，**从 1 起每发一个事件加 1**，连续、无断号、无重复：
//! `ping` 与 `signature_delta` 不产事件所以不占序号；`data: [DONE]` 是结束标记，
//! **不带 `event:` 行、不占序号**。
//!
//! ## 事件映射
//!
//! | 上游 | 下游 |
//! |---|---|
//! | `message_start` | `response.created` + `response.in_progress`（`status: in_progress`） |
//! | `content_block_start` 文本 | `response.output_item.added`（message）+ `response.content_part.added` |
//! | `content_block_start` 工具 | `response.output_item.added`（function_call，`arguments: ""`） |
//! | `content_block_start` 思考 | `response.output_item.added`（reasoning）+ `response.reasoning_summary_part.added` |
//! | `text_delta` | `response.output_text.delta` |
//! | `input_json_delta` | `response.function_call_arguments.delta` |
//! | `thinking_delta` | `response.reasoning_summary_text.delta` |
//! | `signature_delta` | **不产事件**（记诊断） |
//! | `content_block_stop` 文本 | `response.output_text.done` → `response.content_part.done` → `response.output_item.done` |
//! | `content_block_stop` 工具 | `response.function_call_arguments.done` → `response.output_item.done` |
//! | `content_block_stop` 思考 | `response.reasoning_summary_text.done` → `response.reasoning_summary_part.done` → `response.output_item.done` |
//! | `message_delta` | **不产事件**（只累积 `stop_reason` 与 usage） |
//! | `message_stop` | `response.completed` 或 `response.incomplete` + `data: [DONE]` |
//! | `ping` | **不产事件**（不阻塞后续） |
//! | `error` | 一帧 `response.failed`，**不补 `[DONE]`** |
//!
//! ## 终止纪律（安全性断言）
//!
//! - 正常完成：终止事件（`response.completed` / `response.incomplete`）+ `data: [DONE]`。
//! - 上游 `error` 事件 / 提前断流 / 单事件超限：**只写一帧 `response.failed`**，
//!   **不补** `response.completed`、**不补** `[DONE]`。失败帧由转换器自己产出
//!   （`ResponsesStreamFeed::Failed::failure_frame`），序号因此连续、失败帧只有一帧。
//! - 已经发出终止事件之后**不再补**错误帧——成功就是成功。
//!
//! 不发失败帧的话，客户端只看到一条没有 `[DONE]` 的流，多数客户端会当正常读完，
//! 那是静默伪造成功。
//!
//! ## 与非流式的两处有意差异
//!
//! 1. **缺字段的块**：流式必须闭合生命周期——`response.output_item.added` 之后一定有 `response.output_item.done`，
//!    所以上游发了**缺 `text` / `thinking` 字段**的内容块时，流式会产出一个**空 item**；
//!    非流式（`response.rs`）直接丢弃整块（`text_block_without_text` /
//!    `thinking_block_without_text`）。空串块两边都保留，不算差异。
//! 2. **`created_at`**：流式每条流**只取一次**（同一流所有事件共用同一个值），
//!    不跨秒变值。
//!
//! ## 复用边界
//!
//! 只读复用 `chat::stream` 的 `SseFramer` / `extract_data` / `merge_usage` /
//! `StreamError` / `StreamOutcome` / `StreamEvent`；复用 `chat::response` 的
//! `mask_upstream_urls` / `unix_now`；复用 `chat::types` 的上游协议类型。
//! **不复用** `chat::stream` 的 `error_frame`（那是 Chat Completions 的单行信封），
//! 也不复用 chat 的任何转换逻辑。
//!
//! 观测侧：每个 `StreamEvent::raw` 是上游事件**原文**，WP05 拿它喂既有的
//! `usage::stream::StreamUsageAccumulator`（后面补 `"\n\n"` 再 `push`）。
//!
//! ## 模块拆分
//!
//! 本文件只留协议文档与模块出口：
//! - `encode`：下游事件类型名、SSE 编码器与载荷字段表；
//! - `state`：每条流的输出项与状态；
//! - `converter`：事件映射状态机、失败帧与终态响应组装；
//! - `tests`：流式转换用例。

// ─── 诊断代码（流式独有）─────────────────────────────────────────────────────
//
// 与 chat 入口同一套写法：稳定、可 grep、不随文案变化。跨模块共用的代码在
// `responses::diagnostics`（WP01 已批准），这里只补流式独有的。

/// 增量 / 结束事件落在没有对应输出项的内容块上：丢弃（**不编造** item）。
pub const DIAG_UNMAPPED_DELTA: &str = "unmapped_delta";
/// 上游没发 `content_block_stop` 就 `message_stop`：生命周期在收尾时补齐（不补内容）。
pub const DIAG_MISSING_CONTENT_BLOCK_STOP: &str = "missing_content_block_stop";
/// 同一个内容块序号出现两次 `content_block_start`：后来的整块丢弃（不编造、不改已有项）。
pub const DIAG_DUPLICATE_CONTENT_BLOCK: &str = "duplicate_content_block";
/// `content_block_stop` 落在没有对应输出项的内容块上：丢弃（**不编造** item）。
pub const DIAG_UNMAPPED_BLOCK_STOP: &str = "unmapped_block_stop";

mod converter;
mod encode;
mod state;

pub use converter::{ResponsesStreamConverter, ResponsesStreamFeed};
pub use encode::ResponsesSseEncoder;

#[cfg(test)]
mod tests;
