# #80 经 OpenAI Chat 上游承接 Anthropic Messages 与 Responses 测试方案

## 基本信息

- 关联议题：#80（需求，P1，v0.3.0）
- 分支：`OntologyAgent/issue-80-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-80-design`
- 设计文档：`docs/design/80-经OpenAI-Chat上游承接Anthropic与Responses.md`（设计提交 `75394e12`）
- 测试范围：覆盖 AC-1 与 AC-2。`/v1/messages` 选到 `openai_chat` 接入点：OpenAI Chat 上游请求转换（模型、system/user 消息、`max_tokens`、`stream`、`stream_options.include_usage`）、Anthropic `message` 响应形状与用量、完整 Anthropic 流式事件序列（官方原名）、上游非 2xx 错误信封与流中错误终止；`/v1/responses` 经 Anthropic 轴选到同一类 `openai_chat` 接入点：请求转换、Responses 非流式对象与用量、流式事件名与 `data.type` 对齐官方 `response.*` 前缀且无短名、`sequence_number` 从 1 连续、`[DONE]` 收尾、上游错误/提前 EOF/`max_tokens` 不完整终止语义；回归确认 Anthropic Messages 事件名未被 #294 误改。
- 不测范围：不测原生 Responses/Anthropic 上游直通（不经网关编码）、工具调用/多模态/后台模式等扩展子集（设计明确只验收文本子集）；不测管理面页面（本议题无页面与 ChatUI 入口）；#294 事件名常量修复本身由 #294 承接，本方案只验收经 OpenAI Chat 上游的同一组官方事件名与无短名负向断言。
- 测试框架与模拟(Mock)策略：
  - `gateway/tests/openai_chat_upstream.rs`：Rust 黑盒集成测试；真实网关子进程 + wiremock 可控 OpenAI Chat 假上游（记录实际收到的请求体与鉴权头）+ 临时 SQLite 登记库（`native_format='openai_chat'`）；客户端抓取原始 JSON/SSE 文本，逐帧解析 `event:` 与 `data`，核对事件名、`data.type`、`sequence_number`、载荷、文本拼接与用量。
  - 独立构建目录 `CARGO_TARGET_DIR=/tmp/agw-80-target`，不改共享 Rust 构建产物；不写实现、设计与 AC。
  - #294 依赖：#294 设计（分支 `OntologyAgent/issue-294-design` 提交 `e9775515`）未合入 `main` 前，Responses 流式官方事件名断言按预期失败；合入前不得以短名通过，也不保留短名兼容。

## 逐条验收条件（AC）覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | `messages_non_stream_converts_to_openai_chat_upstream`、`messages_stream_converts_to_anthropic_events`、`ac1_messages_upstream_error_returns_anthropic_envelope_and_status`、`ac1_messages_stream_upstream_error_emits_error_event_without_message_stop` | 自动化集成测试（真实网关 → OpenAI Chat 假上游）：非流式核对请求 `messages`/`max_tokens`/无 `stream` 与 Anthropic `message` 形状/用量；流式核对 `stream:true` 与 `stream_options.include_usage:true`、官方原名事件序列、文本增量拼接与 `message_delta.usage`；上游 429 保留状态码与 Anthropic 错误信封；流中 `error` 只补一帧 `error` 不补 `message_stop` | 见失败证据 1）；历史守卫基线通过，变异验证见失败证据 2） | 见人工验收步骤 1 |
| AC-2 | `responses_non_stream_converts_via_anthropic_axis`、`responses_stream_converts_via_anthropic_axis`、`ac2_responses_upstream_error_returns_openai_envelope_and_status`、`ac2_responses_non_stream_max_tokens_maps_to_incomplete`、`ac2_responses_stream_upstream_error_emits_official_failed_without_done`、`ac2_responses_stream_early_eof_emits_official_failed_without_done`、`ac2_responses_stream_max_tokens_emits_official_incomplete_with_done` | 自动化集成测试（真实网关 → OpenAI Chat 假上游）：非流式核对请求转换、`response` 对象/状态/文本输出项/用量与 `max_tokens` 不完整映射；流式逐帧断言 `event:` 与 `data.type` 均为官方 `response.*`、无 12 个短名、序号从 1 连续、`[DONE]` 收尾、文本拼接与完成态用量；上游 429 OpenAI 错误信封；流中错误/提前 EOF 只发一帧官方 `response.failed` 且不补 `[DONE]`；`finish_reason=length` 映射官方 `response.incomplete` + `[DONE]` | 见失败证据 1）（`responses_stream_converts_via_anthropic_axis`、`ac2_responses_stream_early_eof_emits_official_failed_without_done`、`ac2_responses_stream_max_tokens_emits_official_incomplete_with_done` 因 #294 未合入按预期失败）；历史守卫变异验证见失败证据 2） | 见人工验收步骤 2 |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-80-design`；分支：`OntologyAgent/issue-80-design`；本地提交范围：`75394e12..HEAD`（只含测试方案与 `gateway/tests/openai_chat_upstream.rs`，未改实现、设计、AC 或状态标签，未推送）。

运行命令（在 `gateway/` 下）：`CARGO_TARGET_DIR=/tmp/agw-80-target cargo test --locked --test openai_chat_upstream`。基线结果：**11 个用例，8 个通过、3 个失败**；`cargo fmt --manifest-path gateway/Cargo.toml -- --check` 与 `CARGO_TARGET_DIR=/tmp/agw-80-target cargo clippy --locked --test openai_chat_upstream -- -D warnings` 通过。

1）实现缺失导致的失败（3 个，均为 #294 官方事件名前缀未合入导致，按预期失败；不以短名作为通过）：

- `responses_stream_converts_via_anthropic_axis`：失败 `事件名必须带官方 response. 前缀：output_item.added`；实际事件为 `response.created`、`response.in_progress`、`output_item.added`、`content_part.added`、`output_text.delta`×2、`output_text.done`、`content_part.done`、`output_item.done`、`response.completed`（短名常量在 `gateway/src/responses/stream/encode.rs:12-28`）。
- `ac2_responses_stream_early_eof_emits_official_failed_without_done`：失败同上（流前段 `output_item.added` 等仍为短名；末尾 `response.failed` 本身已带前缀）。
- `ac2_responses_stream_max_tokens_emits_official_incomplete_with_done`：失败同上（`response.incomplete` 已是官方名，但前段事件仍为短名）。
- 依赖：#294 设计（分支 `OntologyAgent/issue-294-design` 提交 `e9775515`）尚未合入 `main`（当前 `origin/main` `7ed2c1a0`）；#294 合入后上述官方事件名断言转绿。本分支未改 `encode.rs` 常量，未以短名通过。
- 其余 8 个用例为历史守卫基线通过（AC-1 非流式/流式/两种错误、AC-2 非流式/两种错误/不完整映射/流中错误）。

2）历史能力守卫的临时变异验证（临时破坏实现，运行对应守卫用例确认失败，再还原并核对 `sha256sum` 指纹；还原后 `git status --short` 仅剩测试方案与测试文件）：

- 第 1 轮组合变异：
  - `gateway/src/anthropic_chat/response.rs`：`stop_reason` 映射 `"stop"`→`"stop"`、`"length"`→`"end_turn"`、`map_error_type("rate_limit_error")`→`"api_error"`。失败：`messages_non_stream_converts_to_openai_chat_upstream`（`stop_reason` left `"stop"` right `"end_turn"`）、`ac2_responses_non_stream_max_tokens_maps_to_incomplete`（status left `"completed"` right `"incomplete"`）、`ac1_messages_upstream_error_returns_anthropic_envelope_and_status` 与 `ac2_responses_upstream_error_returns_openai_envelope_and_status`（error.type left `"api_error"` right `"rate_limit_error"`）。
  - `gateway/src/anthropic_chat/stream.rs`：`message_start` 事件名改为 `message_start_mutated`、`failure_frame` 事件名改为 `error_mutated`。失败：`messages_stream_converts_to_anthropic_events`（非官方 Anthropic 事件名 `message_start_mutated`）、`ac1_messages_stream_upstream_error_emits_error_event_without_message_stop`（非官方事件名 `message_start_mutated`）。
  - `gateway/src/responses/mapping.rs`：`usage_from_upstream` 不再把缓存计入 `input_tokens`。失败：`responses_non_stream_converts_via_anthropic_axis`（`usage.input_tokens` left `7` right `10`）。
  - `gateway/src/responses/stream/encode.rs`：`EVENT_RESPONSE_FAILED` 改为 `"failed"`。失败：`ac2_responses_stream_upstream_error_emits_official_failed_without_done`（`事件名必须带官方 response. 前缀：failed`）。
- 第 2 轮组合变异（隔离请求转换与流式错误帧守卫）：
  - `gateway/src/anthropic_chat/request.rs`：禁用 `max_tokens` 转发。失败：`messages_non_stream_converts_to_openai_chat_upstream`（`sent.max_tokens` left `null` right `16`）、`messages_stream_converts_to_anthropic_events`（同）、`responses_non_stream_converts_via_anthropic_axis`（同）、`ac2_responses_non_stream_max_tokens_maps_to_incomplete`（同），以及两个上游错误用例（末尾 `sent.max_tokens` 断言）。
  - `gateway/src/anthropic_chat/stream.rs`：仅把 `failure_frame` 事件名改为 `error_mutated`。失败：`ac1_messages_stream_upstream_error_emits_error_event_without_message_stop`（非官方 Anthropic 事件名 `error_mutated`）。
- 还原后指纹：`request.rs` `83a811b489045e40016ba751f8a0815fd0f4a457a54447847ff5fe9164b042b4`、`stream.rs` `6de2cc737fbceacfe6de55589db2abd797566f832254514ebe0068fa224c4341`、`response.rs` `47acd8ee0f8953b02f107ab49ec38627ee729c8d7263d1bac25d21dc9f533d2e`、`mapping.rs` `82752c47f662d67fd3746d9c8b363810d0bf5ff3fca6fde1e724c1dd1779fa1a`、`encode.rs` `be664c9615b6e70294a4a9720845e2555722c96e38a65ccee5ee33a3360a5928`；重跑基线仍为 8 通过、3 失败（上述 #294 相关）。

## 人工验收步骤

前提：测试环境已按 [docs/environments.md](../environments.md) 起好（网关 `http://127.0.0.1:18081`、管理面 `http://127.0.0.1:8790`，`curl -fsS http://127.0.0.1:18081/healthz` 与 `curl -fsS http://127.0.0.1:8790/api/health` 返回 200）。准备一个可控 OpenAI Chat 假上游（运维交付评论给出接入方式、记录位置与恢复步骤；或测试工程师在测试机起本地假上游并在管理面登记指向它的 `openai_chat` 模型组），假上游需记录收到的请求体并分别返回 OpenAI Chat 非流式 JSON 与 SSE 分片（含文本增量、`finish_reason`、`usage` 与 `[DONE]`）。按管理面流程签发一个可用虚拟 Key（明文只写本地临时文件，验完吊销清理），以下命令在仓库根目录执行，口令只按环境文档命令读取，不贴聊天或评论。本议题是网关数据面协议接口，不在管理面功能地图编号内，不适用页面 + ChatUI 双线；如需辅助观察可打开 `FM-52`（`node aigateway-admin/scripts/verify-app.mjs --feature FM-52`），但不作为协议主证据。证据保存到 `aigateway-admin/.local/verify-app/<run-id>/` 或 `manual-80/`（脱敏原始 SSE 文本、上游请求记录与命令/状态码记录；口令、令牌、上游密钥不写入证据、日志或截图）。

1. **AC-1 Anthropic Messages 经 OpenAI Chat 上游**：向指向 OpenAI Chat 假上游的模型组发送 `POST $AGW_GATEWAY_BASE/v1/messages`（`Authorization: Bearer <测试虚拟 Key>`）：① 非流式 `{"model":"<测试模型>","max_tokens":16,"system":"你是助手","messages":[{"role":"user","content":"你好"}]}`；② 同一请求加 `"stream":true`，用 `curl -N` 抓原始 SSE。期望：① 假上游记录请求为 OpenAI Chat 体，含 `model`、`max_tokens:16`、`messages` 依次为 system「你是助手」与 user「你好」、无 `stream`/`stream_options`；客户端 200 收到 `type:"message"`、`role:"assistant"`、文本「你好」、`stop_reason:"end_turn"` 与正确用量（`input_tokens`/`output_tokens`、缓存命中时 `cache_read_input_tokens`）。② 假上游请求含 `stream:true` 与 `stream_options.include_usage:true`；客户端事件顺序为 `message_start`、`content_block_start`、`content_block_delta`（文本增量拼接「你好」）、`content_block_stop`、`message_delta`（`stop_reason:"end_turn"` 与用量）、`message_stop`，全部官方原名且 `data.type` 与 `event:` 一致，无 `[DONE]`。通过标准：上游记录与客户端原文逐项一致，AC-1 两用例通过；证据为 `manual-80/ac1-*.txt`（脱敏请求/响应/SSE 原文）与检查说明。
2. **AC-2 OpenAI Responses 经 OpenAI Chat 上游**：向同一 OpenAI Chat 假上游模型组发送 `POST $AGW_GATEWAY_BASE/v1/responses`：① 非流式 `{"model":"<测试模型>","input":"你好","max_output_tokens":16}`；② 同一请求加 `"stream":true`，用 `curl -N` 抓原始 SSE。期望：假上游请求经转换后含 `model`、`max_tokens:16`、`messages` 为用户「你好」文本、流式加 `stream:true` 与 `stream_options.include_usage:true`；① 客户端 200 收到 `object:"response"`、`status:"completed"`、message 输出项（`content[0].type:"output_text"`、文本「你好」）与用量（`input_tokens`/`output_tokens`/`total_tokens`、`input_tokens_details.cached_tokens`）；② 逐帧核对 `event:` 与 `data.type` 均为官方 `response.*`（至少 `response.created`、`response.output_item.added`、`response.content_part.added`、`response.output_text.delta`、`response.output_text.done`、`response.content_part.done`、`response.output_item.done`、`response.completed`），不得出现 `output_text.delta` 等 12 个短名，`sequence_number` 从 1 连续，文本增量拼接「你好」，以 `response.completed` + `data: [DONE]` 收尾，完成态 `response` 的文本输出项与用量正确；另触发上游错误/提前 EOF/`finish_reason:length` 时分别核对一帧官方 `response.failed`（无 `[DONE]`）或官方 `response.incomplete` + `[DONE]`。通过标准：全部 AC-2 用例（含依赖 #294 的官方事件名断言）通过；证据为 `manual-80/ac2-*.txt` 与逐帧检查说明。
