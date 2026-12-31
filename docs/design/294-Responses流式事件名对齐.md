# 294 Responses 流式事件名对齐官方 `response.*` 前缀

- 关联议题：#294（需求，P1，v0.3.0，OpenAI Responses 入口：流式对话与流式工具调用）
- 适用规范：[rust.md](../conventions/rust.md)、[clean-code.md](../conventions/clean-code.md)
- 预期偏离：无

## 背景与约束

- `gateway/src/responses/stream/encode.rs:12-28` 定义 17 个下游事件类型名：`response.created`、`response.in_progress`、`response.completed`、`response.incomplete`、`response.failed` 已带官方前缀；其余 12 个仍为省略前缀的短名：`output_item.added/done`、`content_part.added/done`、`output_text.delta/done`、`function_call_arguments.delta/done`、`reasoning_summary_part.added/done`、`reasoning_summary_text.delta/done`。
- `ResponsesSseEncoder::event`（`encode.rs:51-62`）用同一个 `event_type` 同时写 `event:` 行与数据里的 `type`，`fallback_event` 同理；转换器 `converter.rs` 所有事件都经这些常量产出。因此缺陷只在常量取值，改名不会导致 `event:` 与 `type` 不一致。
- 两条 `/v1/responses` 流式转换路径共用同一个转换器与编码器：Anthropic Messages 上游转换（`responses/mod.rs::respond_stream`）与 OpenAI Chat 上游链式转换（`responses/mod.rs::respond_chat_stream` 经 `ResponsesFromChatConverter` 再喂给 `ResponsesStreamConverter`）。改一处同时覆盖 #294 与 #80 的 Responses 流式部分；原生 Responses 上游的逐字节直通不经过网关编码。
- 既有语义保持不变：`sequence_number` 从 1 起连续（故事 AC-1 明确要求），心跳不产事件不占序号，正常以 `response.completed`/`response.incomplete` + `[DONE]` 收尾，流中错误或提前结束只写一帧 `response.failed` 且不补 `[DONE]`，首帧前非 SSE/非 2xx 走上游错误响应，客户端断连由 `StreamBody` 的 `Drop` 关闭上游流并记 `ClientDisconnected`（`pipeline/stream.rs:223-239`）。
- 外部依据：官方 Streaming events 页列出本设计全部 17 个事件名均以 `response.` 开头，官方 Python SDK 对应类型的 `type` 为 `Literal["response.<事件名>"]`（官方文档示例的 `sequence_number` 从 0 起，与故事 AC-1 的从 1 起不同；以故事 AC 为准，不改现有编号）。
- 约束：只做事件名与 `type` 对齐，不改事件字段形状、顺序、序号、终止与失败语义、诊断日志、非流式 Responses、Anthropic Messages 与 OpenAI Chat 行为；不保留短名、不双名并发的兼容层；不改钱、权限、数据结构与配置；管理面不新增页面或 ChatUI 表单。

## 方案

### 事件常量对齐（AC-1、AC-2、AC-3）

只在 `gateway/src/responses/stream/encode.rs` 修改 12 个短名常量为官方名称；5 个已带前缀的常量与编码器逻辑不动：

| 常量 | 改前 | 改后 |
| --- | --- | --- |
| `EVENT_OUTPUT_ITEM_ADDED` / `EVENT_OUTPUT_ITEM_DONE` | `output_item.added` / `output_item.done` | `response.output_item.added` / `response.output_item.done` |
| `EVENT_CONTENT_PART_ADDED` / `EVENT_CONTENT_PART_DONE` | `content_part.added` / `content_part.done` | `response.content_part.added` / `response.content_part.done` |
| `EVENT_OUTPUT_TEXT_DELTA` / `EVENT_OUTPUT_TEXT_DONE` | `output_text.delta` / `output_text.done` | `response.output_text.delta` / `response.output_text.done` |
| `EVENT_FUNCTION_CALL_ARGUMENTS_DELTA` / `EVENT_FUNCTION_CALL_ARGUMENTS_DONE` | `function_call_arguments.delta` / `function_call_arguments.done` | `response.function_call_arguments.delta` / `response.function_call_arguments.done` |
| `EVENT_REASONING_SUMMARY_PART_ADDED` / `EVENT_REASONING_SUMMARY_PART_DONE` | `reasoning_summary_part.added` / `reasoning_summary_part.done` | `response.reasoning_summary_part.added` / `response.reasoning_summary_part.done` |
| `EVENT_REASONING_SUMMARY_TEXT_DELTA` / `EVENT_REASONING_SUMMARY_TEXT_DONE` | `reasoning_summary_text.delta` / `reasoning_summary_text.done` | `response.reasoning_summary_text.delta` / `response.reasoning_summary_text.done` |

- 编码器仍由同一常量写 `event:` 与 `type`；`fallback_event` 传 `EVENT_RESPONSE_FAILED`（已带前缀）不变。
- 同步更新 `responses/stream.rs` 模块注释的事件映射表、`converter.rs` 注释与方法说明中的短名引用，避免文档与实现不一致；不改代码逻辑。
- 管理面 playground 解析器 `aigateway-admin/src/lib/playgroundProtocols.ts:417-425` 已按「去掉可选 `response.` 前缀」识别 `output_text.delta`/`reasoning_summary_text.delta` 与终态事件，修复后的官方名可直接解析；保留这种兼容解析（不是对外协议兼容层），不改其运行时行为，仅同步过期注释。
- 既有把短名写死为期望的网关回归断言（`gateway/src/responses/stream/tests.rs`、`gateway/tests/responses_stream.rs`、`gateway/tests/responses_latency.rs`、`gateway/tests/openai_chat_upstream.rs:271-272`）由测试工程师按测试方案更新；实现阶段不得为凑绿保留短名。管理面 playground 对短名的解析用例可保留作为兼容解析覆盖。

### 既有行为核对（AC-1、AC-2、AC-3 的非名称部分）

以下能力已实现，本次不改，只按验收核对并补验证：

- 生命周期与序号：`message_start` → `response.created` + `response.in_progress`；块开始发输出项/内容块事件；增量发 delta；块结束按序发 done；`message_stop` 先补齐未闭合块再发终态 + `[DONE]`；`ping` 不产事件不占序号（`converter.rs`、`encode.rs`）。
- 工具调用：`content_block_start(tool_use)` 发 `response.output_item.added`（`function_call`，`arguments: ""`），`input_json_delta` 发 `response.function_call_arguments.delta`，结束发 `response.function_call_arguments.done` → `response.output_item.done`；空参数补 `{}`。
- 异常收尾：上游 `error`、提前 EOF、单事件超限只产一帧 `response.failed`，不补 `response.completed` 与 `[DONE]`；`response.incomplete` 只由 `stop_reason` 判定产生；首帧前上游错误不经 SSE；流请求遇上游 JSON 按 `respond_non_stream` 收集转换（`responses/mod.rs:454-467`、`518-530`）；客户端断连 drop 上游字节流并记 `ClientDisconnected`；日志/诊断不记正文与密钥（既有边界）。

## 取舍

- **只改常量，不加适配层**：编码器已把 `event:` 与 `type` 统一从一个事件名派生，改为官方名即可保证两者一致，不引入第二套映射或开关。代价是所有下游客户端立即收到新名称，无法同时认短名的旧客户端会失配——这正是故事「不保留短名」的要求。
- **不保留短名兼容、不做双名并发**：官方 SDK 按 `type` 判别，双发会产生重复事件与错乱序号；兼容层也会让旧短名长期泄漏。代价是已依赖短名的私有客户端需要同步升级。
- **保持既有字段子集与序号起点**：官方示例的 `sequence_number` 从 0 起，部分官方类型（如文本 delta）还带 `logprobs` 等字段；本故事明确只要求事件名与 `type` 对齐、其他字段维持已实现子集，AC-1 也规定序号从 1 起。本次不补字段、不改序号起点；若后续要完整走官方 SDK 强类型解析，另开议题评估。
- **原生 Responses 上游直通不改写**：网关不解析、不重命名上游字节流；只有网关转换生成的 Responses 流受本设计约束。

## 对钱、权限、数据结构、对外协议的影响

- 钱：无变化。用量累加器读取的是上游原始流（`usage/stream.rs` 按 `response.completed` 读原生 Responses 上游用量），下游事件改名不影响计费与用量记录。
- 权限：无变化。不改鉴权、身份、模型可见性。
- 数据结构：无变化。无表、列、迁移、配置、环境变量或持久化状态变化。
- 对外协议：`/v1/responses` 流式转换路径（Anthropic Messages 上游与 OpenAI Chat 上游链式转换，含 #80 的 Responses 流式部分）对客户端下发的事件 `event:` 名与数据 `type` 中 12 个短名改为官方 `response.*` 前缀，与官方文档和 SDK 类型一致；不再出现无 `response.` 前缀的事件名。事件顺序、`sequence_number`（从 1 起连续）、`[DONE]`、失败/不完整终止语义、载荷字段、非流式 Responses、Anthropic Messages 与 OpenAI Chat 输出、原生直通均不变。现有短名回归断言需同步更新；#275 的事件名口径引用本设计。

## 回滚

无数据库、配置、迁移与持久化状态，无需部署顺序。回滚即撤回常量与注释改动，网关恢复输出短名事件；已建立的连接与已记录用量不受影响。回滚前需同步回退更新后的测试断言，否则测试会按官方名断言失败。

## 双线操作设计检查

不适用。本议题是网关数据面面向 Responses 协议客户端的流式协议编码，不涉及管理面的操作或查询，没有页面路径与 ChatUI 路径，不新增 A2UI 表单、权限或审计动作；管理面 playground 只是既有协议调试页，其解析器原本已兼容官方前缀，本次不改其运行时行为。

## 验证映射

验证方式与测试名由测试工程师在测试方案中确定，以下只写落点与判定。

| 验收条件 | 设计落点 | 验证方式 |
| --- | --- | --- |
| AC-1 | `encode.rs` 12 个常量（文本生命周期事件）；`converter.rs` 生命周期与序号逻辑不变 | 可控 Anthropic Messages 上游（另可经 OpenAI Chat 上游链式路径对照）返回分段文本流并穿插心跳：保存完整 SSE 原文，逐帧断言 `event:` 与 `type` 一致且属于官方 `response.*` 名称（含 `response.created`、`response.in_progress`、`response.output_item.added`、`response.content_part.added`、`response.output_text.delta`、`response.output_text.done`、`response.content_part.done`、`response.output_item.done`、`response.completed`），无短名负向断言，`sequence_number` 从 1 连续递增且心跳不占号，文本按序拼接等于上游回答，以 `response.completed` + `[DONE]` 收尾；对照官方文档/SDK 类型链接与核对日期。 |
| AC-2 | `encode.rs` 工具调用相关常量；既有工具块转换与参数累积逻辑不变 | 可控上游以 `tool_use` 流式返回多段参数：逐帧断言 `response.output_item.added`（`function_call`）、`response.function_call_arguments.delta`、`response.function_call_arguments.done`、`response.output_item.done` 的名称与 `type` 为官方前缀、无短名；按序拼接 delta 为合法 JSON 且与上游一致，最终响应状态与工具项正确，文本与工具项不串位；经 OpenAI Chat 上游路径（#80）验证同一组事件名。 |
| AC-3 | 既有失败/终止与断连逻辑不变；`encode.rs` 中 `response.failed` 已带前缀且随常量统一输出 | 分别制造流中 `error`、提前 EOF、首帧前上游错误、客户端中途断开、上游对 `stream:true` 只回 JSON：断言流中错误/提前结束只出现一帧 `response.failed`（`event:` 与 `type` 一致，官方前缀）且无 `response.completed`/`[DONE]`；首帧前错误直接返回错误响应而非事件流；断连后上游连接取消并记录 `ClientDisconnected`；JSON 上游按既有非流式收集转换；日志与诊断不含密钥/正文（哨兵值核对）；`response.incomplete` 的人工验收步骤按故事异常场景核对官方名称与终止语义。 |
| 独立验收 | 上述三行落点 | 在可控上游下依次完成文本流、工具流与异常/断开场景，核对全部事件名与 `type` 对齐官方、生命周期完整、序号连续、工具参数合法、失败不伪造完成、无敏感泄露。 |

## 人话讲解

**一句话**：网关给 Responses 客户端发的流式事件，有些名字少了官方前缀 `response.`，这次把名字补全，客户端按官方 SDK 里的名字就能认出来。

**打个比方**：网关是个转接员，原本对着一份官方事件名清单念稿子；其中有 12 条它自己把“姓”（`response.` 前缀）省了，只念了名字。听稿的人手里拿的是官方清单，对不上号就收不到文本和工具参数。这次只是把稿子改回和官方清单逐字一致，念的顺序、编号、收尾规矩都不变。

**具体会怎么改**：客户端用 `stream:true` 请求 Responses 时，除已经带前缀的创建、进行中、完成、失败等事件外，输出项、内容块、文本增量、工具参数增量、思考摘要增量及各自结束事件的 `event:` 名与数据里的 `type` 都改成官方 `response.` 前缀名称，例如 `response.output_text.delta`、`response.function_call_arguments.done`、`response.reasoning_summary_part.added`；不再出现省略前缀的短名。事件顺序、编号从 1 连续、心跳不占号、正常以 `response.completed`（或 `response.incomplete`）加 `[DONE]` 结束、异常只发一帧 `response.failed` 且不伪造完成、断连取消上游，都保持原样。管理面调试页早已两种名字都认，不受影响。

**容易混淆的地方**：

- 这是网关“转换出来的”事件流改名，原生 Responses 上游直通原样转发，网关不重写上游事件名。
- 只改事件名和 `type`，不改事件里的字段内容；官方示例的序号从 0 起，本项目故事要求从 1 起，保持从 1 起不变。
- 不给旧短名留兼容开关，也不两种名字都发；依赖短名的客户端要同步升级。
- 失败与不完整的收尾语义没变，只是 `event:` 与 `type` 一起按官方名称输出。

**总结**：把 Responses 流式事件名与 `type` 统一补成官方 `response.*` 前缀，行为与计费、权限、数据结构均不动。

## 检索证据

- gh | `gh issue view 294 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body,comments` | GitHub Issues | 被审故事正文 SHA-256 `f5533deabb34418bbb65c5fe2f12bcc7fecdd06949994bf65d49fe3b3faf5486`；AC-1~AC-3 要求官方 `response.*` 事件名与 `type`、序号从 1 连续、不保留短名；不做什么限其他协议扩展与页面/ChatUI；依赖与风险点名与 #80/#275 同步并评估对外协议变更 | 2026-12-31
- gh | `gh issue view 80 --json body`、`gh issue view 275 --json body` | GitHub Issues | #80 的 Responses 经 OpenAI Chat 上游流式部分要求同步对齐官方 `response.*` 前缀，现有断言 `event: output_text.delta` 需随 #294 修复；#275 事件名口径注明按 #294 的官方前缀口径 | 2026-12-31
- rg | `rg -n "EVENT_|event\(|fallback_event|failure_frame" gateway/src/responses/stream/encode.rs gateway/src/responses/stream/converter.rs` | gateway/src | `encode.rs:12-28` 共 17 个事件常量，5 个已带 `response.` 前缀、12 个为短名；编码器 `event` 用同一 `event_type` 写 `event:` 行与 `type`，`fallback_event` 传 `EVENT_RESPONSE_FAILED`；转换器全部事件经常量产出，失败帧只一帧 | 2026-12-31
- rg | `rg -n "ResponsesStreamConverter|ResponsesSseEncoder|respond_chat_stream|ResponsesFromChatConverter|respond_non_stream" gateway/src/responses/mod.rs gateway/src/responses/stream.rs` | gateway/src | `/v1/responses` 的 Anthropic 上游转换与 OpenAI Chat 上游链式转换共用 `ResponsesStreamConverter`/`ResponsesSseEncoder`；上游非 SSE 或非 2xx 走 `respond_non_stream`；原生 Responses 上游走直通不改写 | 2026-12-31
- rg | `rg -n "output_item|content_part|output_text|function_call_arguments|reasoning_summary" gateway aigateway-admin/src aigateway-admin/tests --glob '!**/target/**'` | 仓库 | 短名仅出现在 `encode.rs` 常量、模块注释、gateway 单测/集成断言（`responses/stream/tests.rs`、`responses_stream.rs`、`responses_latency.rs`、`openai_chat_upstream.rs:271-272`）及管理面 playground 注释/用例；`playgroundProtocols.ts:417-425` 已去掉可选 `response.` 前缀，官方名与短名都能解析 | 2026-12-31
- rg | `rg -n "ClientDisconnected|StreamBody|impl.*Drop|StreamOutcome" gateway/src/pipeline/stream.rs gateway/src/stream_finish.rs gateway/src/observe.rs gateway/src/forward.rs` | gateway/src | 流式 body `Drop` 时按未定 outcome 记 `ClientDisconnected` 并 drop 上游字节流关闭连接；转换器 `Finished` 记 `Completed`，失败记 `UpstreamError`；收尾统一 `StreamFinish` | 2026-12-31
- firecrawl_scrape | `https://developers.openai.com/api/reference/resources/responses/streaming-events`（prompt 请求列出 `response.*` 事件名） | OpenAI 官方文档 | 页面列出本设计涉及的全部官方事件名：`response.created`、`response.in_progress`、`response.output_item.added/done`、`response.content_part.added/done`、`response.output_text.delta/done`、`response.function_call_arguments.delta/done`、`response.reasoning_summary_part.added/done`、`response.reasoning_summary_text.delta/done`、`response.completed`、`response.failed`、`response.incomplete`；文档示例含 `sequence_number` 从 0 起 | 2026-12-31
- Context7 | `/openai/openai-python` 查 `ResponseTextDeltaEvent`、`ResponseFunctionCallArgumentsDeltaEvent`、`ResponseCreatedEvent` 与 `/websites/developers_openai_api` 查 streaming-events | OpenAI SDK 与官方文档 | `type` 为 `Literal["response.output_text.delta"]`、`Literal["response.function_call_arguments.delta"]`、`Literal["response.created"]`；文本事件类型还要求 `logprobs` 等字段；`response.content_part.added/done`、`response.failed`、`response.incomplete` 的 `type` 均为官方前缀 | 2026-12-31
- rg | `rg -n "response\.(output_item|content_part|output_text|function_call_arguments|reasoning_summary|created|in_progress|completed|failed|incomplete)" reference`（主检出 `reference/litellm`、`/Volumes/AI ToolsChain/cc-switch`） | 参考实现 LiteLLM `1ff4875f`、cc-switch `2773c2f` | LiteLLM `litellm/responses/streaming_iterator.py:2969,3653-3659` 与 cc-switch `src-tauri/src/proxy/providers/codex_responses_sse.rs:102-366` 均使用官方 `response.*` 前缀同组事件名（仅参考命名，不复制代码） | 2026-12-31
- git | `git log --oneline --all -- gateway/src/responses/stream/encode.rs`、`git log --oneline -S'output_text.delta' -- gateway/src/responses` | 仓库历史 | 事件编码来自初始导入提交 `52426daa`，无后续改名或兼容先例 | 2026-12-31
