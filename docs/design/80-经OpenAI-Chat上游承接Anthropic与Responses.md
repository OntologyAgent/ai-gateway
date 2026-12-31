# 80 经 OpenAI Chat 上游承接 Anthropic Messages 与 OpenAI Responses

- 关联议题：#80（需求，P1，v0.3.0）
- 适用规范：[rust.md](../conventions/rust.md)、[clean-code.md](../conventions/clean-code.md)
- 预期偏离：无

## 背景与约束

- 协议矩阵已允许 `anthropic_messages`、`openai_responses` 入口选到 `openai_chat` 接入点（`gateway/src/router.rs:237-245`；协议表见 `gateway/src/anthropic_chat/mod.rs:1-18`）。
- 基线（main `7ed2c1a0`）已实现两条链路，AC-1 无产品代码缺口：
  - Anthropic Messages 经 OpenAI Chat 上游：入口 `gateway/src/messages.rs:442-455`、`496-598`；请求转换 `anthropic_chat/request.rs:102-211`（system/user、`max_tokens`、`stream`、`stream_options.include_usage`）；非流式 `anthropic_chat/response.rs:80-282`；流式 `anthropic_chat/stream.rs` 输出官方原名事件 `message_start`、`content_block_start`/`content_block_delta`/`content_block_stop`、`message_delta`、`message_stop` 与 `error`。现有集成回归覆盖该类路径（`gateway/tests/openai_chat_upstream.rs:147-218`）。
  - OpenAI Responses 经 OpenAI Chat 上游：请求先转 Anthropic 再走 `anthropic_chat::to_chat_request`（`gateway/src/responses/mod.rs:299-421`）；非流式 `respond_from_chat`（`responses/mod.rs:516`）按 Chat JSON → Anthropic → Responses 转换；流式 `respond_chat_stream`/`ResponsesFromChatConverter`（`responses/mod.rs:569-692`）按 Chat SSE → Anthropic SSE → `ResponsesStreamConverter` 转换。现有集成回归覆盖该类路径（`openai_chat_upstream.rs:220-282`）。
- AC-2 的唯一缺口是 Responses 流式事件名：`gateway/src/responses/stream/encode.rs:12-28` 有 12 个常量仍为省略 `response.` 前缀的短名（输出项、内容块、文本、工具参数、思考摘要的 added/done/delta），`encode.rs:51-67` 用同一常量写 `event:` 行与数据 `type`；现有断言 `openai_chat_upstream.rs:272` 仍按短名断言。Anthropic Messages 流式事件名已是官方原名，不受影响。
- 依据：产品总监 2026-12-31 决定（msg_7b042c93ccc3）——Responses 流式事件名前缀缺陷由 #294 承接修复，#80 的 OpenAI Chat 上游 Responses 流式部分同步引用；不保留短名、不按短名验收。
- 约束：不改已实现的请求/响应转换逻辑、事件顺序、`sequence_number`（从 1 连续）、`[DONE]` 收尾与失败语义；不改 Anthropic Messages 流式事件名；不改钱、权限、数据结构、配置；不新增管理面页面或 ChatUI 入口。

## 方案

1. **AC-1**：不改产品代码，按 AC-1 补全验证证据。
2. **AC-2**：Responses 流式经 OpenAI Chat 上游沿用 `ResponsesStreamConverter` 与 `ResponsesSseEncoder`，与 Anthropic 上游路径共用编码器。事件名对齐复用 #294 已提交设计（分支 `OntologyAgent/issue-294-design` 提交 `e97755152ce499499adfe873fef9cf007d485e9a` 的 `docs/design/294-Responses流式事件名对齐.md`）：把 `gateway/src/responses/stream/encode.rs:12-28` 的 12 个短名常量统一补上官方 `response.` 前缀，编码器仍由同一常量生成 `event:` 与 `type`；`fallback_event` 使用已带前缀的 `response.failed`，不改。改这一处同时覆盖 #294 的 Anthropic 上游路径与 #80 的 OpenAI Chat 上游链式路径；原生 Responses 上游直通不经网关编码，不改写。
3. **实现归属与顺序**：#294 承接事件名修复的实现；#80 不在自己分支重复改同一常量，只随测试方案更新本议题相关断言（含 `gateway/tests/openai_chat_upstream.rs:272` 的短名断言）并补齐 AC-1/AC-2 验收证据。若 #80 的验证先于 #294 合入，官方事件名断言按预期失败，待 #294 合入后复验；合入前不得以短名通过。
4. **边界核对**：回归同时确认 Anthropic Messages 经 OpenAI Chat 上游的响应与流式事件名仍为官方原名，未被事件名修复误改。

## 取舍

- **共用编码器改常量，不为 OpenAI Chat 上游另做事件名映射**：两条 Responses 流式路径共用同一转换器与编码器，单点修改保证行为一致；另做映射会出现第二份事件名定义并漂移。
- **不为短名保留兼容开关或双发事件**：按故事要求不保留短名；双发会重复事件并打乱序号，官方 SDK 按 `type` 判别也会错乱。
- **#80 不重复实现同一修复**：按产品总监决定归属 #294，避免两条分支改同一常量冲突；代价是 #80 的 Responses 流式验收依赖 #294 合入顺序。
- **不动 Anthropic 流事件名与请求转换**：AC-1 现有实现已覆盖，误改会破坏官方 Anthropic 客户端。

## 对钱、权限、数据结构、对外协议的影响

- 钱：无变化。用量仍从上游原始字节读取（流式经 `gateway/src/usage/stream.rs` 读取 OpenAI Chat 末 chunk 的 `usage`，`anthropic_chat/stream.rs:476-507` 写入 `message_delta.usage`，再由 `responses/mapping.rs:131-164` 映射；非流式经 `anthropic_chat/response.rs:265-282` 与同一映射）；计费口径不变。
- 权限：无变化。不涉及鉴权、身份、模型可见性；选路规则沿用 `gateway/src/router.rs:237-245`。
- 数据结构：无变化。无库表、列、迁移、配置项或环境变量变化。
- 对外协议：`/v1/responses` 流式（含经 OpenAI Chat 上游的链式路径）下发的事件 `event:` 名与数据 `type` 中 12 个短名改为官方 `response.*` 前缀，不再出现短名；`/v1/messages` 经 OpenAI Chat 上游保持 Anthropic 官方事件名与响应形状；请求转换、非流式 Responses、事件顺序、`sequence_number`、`[DONE]`、错误信封与失败/不完整终止语义不变。该协议变化与 #294 同一范围。

## 回滚

无数据库、配置、迁移与持久化状态。回滚即撤回 `gateway/src/responses/stream/encode.rs` 的常量（及 `responses/stream.rs`、`converter.rs` 注释中的短名引用）改动并同步回退更新后的测试断言，网关恢复输出短名事件；已建立连接与已记录用量不受影响。回滚/恢复点与 #294 分支提交一致。

## 双线操作设计检查

不适用。本议题是网关数据面协议转换（`/v1/messages`、`/v1/responses`），面向客户端开发者，不是管理面操作或查询；不新增管理面页面、ChatUI 入口、A2UI 表单、权限或审计动作。OpenAI Chat 格式接入点的登记与校验为既有能力，不新增页面或对话路径。

## 验证映射

验证方式与测试名由测试工程师在测试方案中确定，以下只写落点与判定。

| 验收条件 | 设计落点 | 验证方式 |
| --- | --- | --- |
| AC-1 | `messages.rs:442-455`、`496-598`；`anthropic_chat/request.rs:102-211`、`response.rs:80-282`、`stream.rs` | 可控 OpenAI Chat 上游分别返回非流式 JSON 与 SSE 分片：保存上游收到请求与客户端响应/SSE 原文，核对模型、system/user 消息、`max_tokens`、`stream`、`stream_options.include_usage`；核对 Anthropic message 形状、文本、结束原因与用量，以及流事件为官方原名（`message_start`、`content_block_start`/`content_block_delta`/`content_block_stop`、`message_delta`、`message_stop`）且文本一致。无产品代码改动，按测试方案补回归与证据。 |
| AC-2 | `responses/mod.rs:299-421`、`513-692`；`responses/stream/encode.rs:12-28`（#294 修复）；`anthropic_chat/stream.rs` | 可控 OpenAI Chat 上游分别返回 JSON 与 SSE：保存上游收到请求与客户端响应原文，核对模型、用户消息、输出上限、流式与用量选项；核对 Responses 非流式对象类型、完成状态、文本输出项与用量；流式逐帧核对 `event:` 与 `type` 为官方 `response.*` 名称（至少 `response.created`、`response.output_item.added`、`response.content_part.added`、`response.output_text.delta`、`response.output_text.done`、`response.content_part.done`、`response.output_item.done`、`response.completed` 等实际事件）、`sequence_number` 连续、以 `[DONE]` 收尾、文本一致、无短名负向断言；断言更新与 #294 对齐。 |
| 独立验收 | 上述两行落点 | 在同一 OpenAI Chat 上游上分别用 Anthropic Messages 与 OpenAI Responses 客户端完成非流式与流式文本调用，按 AC-1/AC-2 逐项核对，并确认 Anthropic 事件名未被误改。 |

## 人话讲解

**一句话**：网关已经能把 Anthropic Messages 和 OpenAI Responses 两种客户端请求转给只支持 OpenAI Chat 的上游，这次补齐正式验收；Responses 流式事件名按官方 `response.` 前缀对齐（与 #294 同一修复）。

**打个比方**：网关是翻译员，把两种语言的请求翻成上游听得懂的 OpenAI Chat 语言。以前 Responses 流式回稿里有 12 个事件名漏念了官方“姓” `response.`，这次由 #294 校准，本议题确认这条经 OpenAI Chat 上游的翻译路径也一起生效。

**具体会怎么改**：Responses 客户端 `stream:true` 经 OpenAI Chat 上游时，收到的事件名与 `type` 变成 `response.output_text.delta` 等官方名，不再有短名；Anthropic Messages 客户端经同一上游的响应与事件名保持原名；请求转换、事件顺序、编号和收尾都不变。

**容易混淆的地方**：事件名修复实现归 #294，不在 #80 重做；原生 Responses 上游直通不经过网关改写；这里只验收文本、非流式/流式与现有实现子集，不含工具扩展、多模态等。

**总结**：双协议转换能力已有，本议题补验收，唯一对外协议变化是与 #294 共用的事件名前缀对齐，不花钱、不碰权限和数据结构。

## 检索证据

- gh | `gh issue view 80 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body,comments` | GitHub Issues | 被审故事正文 SHA-256 `b1ed009ab802102a0f77eb5486c20ac7b5504d755d371020bbe0cb696bed2b4b`（story-review PASS 绑定版本）；AC-1/AC-2 要求经 OpenAI Chat 上游转换与官方事件名，不做什么限 MCP 桥接与其他协议扩展 | 2026-12-31
- gh | `gh issue view 294 --json body,comments`、`gh issue view 275 --json body` | GitHub Issues | #294 承接 Responses 流式事件名修复并已有设计文档链接；#275 事件名口径注明按 #294 官方前缀 | 2026-12-31
- git | `git show origin/OntologyAgent/issue-294-design:docs/design/294-Responses流式事件名对齐.md`、`git rev-parse origin/OntologyAgent/issue-294-design` | 分支 `OntologyAgent/issue-294-design`（提交 `e97755152ce499499adfe873fef9cf007d485e9a`，未合入 main `7ed2c1a0`） | 设计明确改 `encode.rs:12-28` 12 个常量为官方 `response.*`，同一改动覆盖 Anthropic 上游与 OpenAI Chat 上游链式转换（#80）；不改事件顺序、序号、失败语义 | 2026-12-31
- rg | `rg -n "respond_openai_chat_upstream|to_chat_request|convert_non_stream|AnthropicStreamConverter" gateway/src/messages.rs gateway/src/anthropic_chat` | gateway/src | AC-1 路径已实现：请求转 OpenAI Chat、非流式转 Anthropic message、流式输出官方 Anthropic 事件名，含 `max_tokens`、`stream_options.include_usage` | 2026-12-31
- rg | `rg -n "respond_from_chat|respond_chat_stream|ResponsesFromChatConverter|chat_body" gateway/src/responses/mod.rs` | gateway/src | AC-2 路径已实现：Responses 请求经 Anthropic 轴转 Chat；响应按 Chat JSON/SSE → Anthropic → Responses，流式复用 `ResponsesStreamConverter`/`ResponsesSseEncoder` | 2026-12-31
- rg | `rg -n "EVENT_|output_text.delta" gateway/src/responses/stream/encode.rs gateway/tests/openai_chat_upstream.rs` | gateway | `encode.rs:12-28` 中 12 个短名常量、5 个已带前缀常量；`encode.rs:51-67` 同一事件名写 `event:` 与 `type`；`openai_chat_upstream.rs:272` 现有短名断言 | 2026-12-31
- rg | `rg -n "can_serve|OpenAiChat" gateway/src/router.rs`、`rg -n "openai_chat|native_format" aigateway-admin/src` | gateway、aigateway-admin | 协议矩阵允许 `anthropic_messages`/`openai_responses` → `openai_chat`；管理面已有 OpenAI Chat 格式接入点登记/校验能力 | 2026-12-31
- rg | `rg -n "response\.output_text\.delta" reference/litellm reference/../cc-switch/src-tauri/src`（主检出路径 `/Volumes/AI ToolsChain/AI-Gateway/reference/litellm`、`/Volumes/AI ToolsChain/cc-switch`） | 参考实现 LiteLLM `1ff4875f`、cc-switch `2773c2fe` | LiteLLM `litellm/responses/streaming_iterator.py:2969`、cc-switch `src-tauri/src/proxy/response_processor.rs:659` 均使用官方 `response.output_text.delta` 命名（仅参考命名，不复制代码） | 2026-12-31
