# #294 Responses 流式事件名对齐官方 `response.*` 前缀测试方案

## 基本信息

- 关联议题：#294（需求，P1，v0.3.0，OpenAI Responses 入口：流式对话与流式工具调用）
- 分支：`OntologyAgent/issue-294-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-294-design`
- 设计文档：`docs/design/294-Responses流式事件名对齐.md`（设计提交 `e9775515`，SHA-256 `d7122d6c2f1b…`，design-review PASS 评论 8231196054）
- 测试范围：覆盖 AC-1 至 AC-3。`/v1/responses` 流式转换（Anthropic Messages 上游与 OpenAI Chat 上游链式转换，含 #80 Responses 流式部分）对客户端下发的 12 个原短名事件在 `event:` 行与数据 `type` 中全部改为官方 `response.*` 前缀；文本/工具调用/思考摘要生命周期、`sequence_number` 从 1 连续、心跳不占号、`response.completed`/`response.incomplete` + `[DONE]` 收尾、异常只发一帧 `response.failed` 不补完成、断连、非流式收集与敏感信息边界保持不变；无短名负向断言（不双名、不留短名兼容）。
- 不测范围：不改事件载荷字段/顺序/序号/字段子集（不新增官方 `logprobs` 等字段、不把序号改从 0 起）；不改原生 Responses 上游直通（网关不重写上游字节流）；不改非流式 Responses、Anthropic Messages 与 OpenAI Chat 对外输出；不改管理面 Playground 运行时行为（其解析器已兼容可选 `response.` 前缀，现有 `playgroundProtocols.test.mjs` 保持原兼容用例）；不改钱/权限/数据结构/配置；不验证 #275 其他入口事件名口径（仅按 #294 设计同步引用）。
- 测试框架与模拟(Mock)策略：
  - 网关单元测试 `gateway/src/responses/stream/tests.rs`：直接驱动 `ResponsesStreamConverter`/`ResponsesSseEncoder`（内存 SSE 片段），逐帧解析 `event:` 与 `data`，断言官方 `response.*` 名称、`type` 与 `event:` 一致、无短名、生命周期/序号/失败语义。
  - 网关集成测试 `gateway/tests/responses_stream.rs`、`responses_latency.rs`：`common::tcp_upstream` 脚本化可控上游（SSE 分片/心跳/工具参数/错误/提前 EOF/断连/JSON/错误状态），真实起网关进程，抓取 `/v1/responses` 原始 SSE 文本核对事件名与 `type`、顺序、序号、终止与诊断。
  - #80 链式路径：`gateway/tests/openai_chat_upstream.rs` 的 `responses_stream_converts_via_anthropic_axis` 验证 OpenAI Chat 上游经转换后下发同一组官方 `response.*` 事件名、无短名（`event:` 行与 JSON `type` 均检查）。
  - 既有短名断言同步更新为官方名（`gateway/src/responses/stream/tests.rs`、`gateway/tests/responses_stream.rs`、`gateway/tests/responses_latency.rs`、`gateway/tests/openai_chat_upstream.rs`）；管理面 `aigateway-admin/tests/frontend/playgroundProtocols.test.mjs` 兼容解析用例保留，不作为对外短名兼容层。

## 逐条 AC 覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | `ac1_text_stream_uses_official_response_prefixed_event_names`、`text_stream_produces_the_full_lifecycle_in_order`、`sequence_numbers_start_at_one_and_are_contiguous`、`ping_produces_no_event_and_consumes_no_sequence_number`、`stream_text_produces_full_lifecycle_and_done`、`ping_produces_no_event_and_consumes_no_sequence_number`（集成）、`responses_stream_events_are_complete_across_twenty_runs` | 自动化单元测试 + 集成测试（脚本化 Anthropic Messages 上游返回分段文本/心跳；逐帧断言 `event:` 与 `type` 为官方 `response.*`、无短名、顺序完整、序号 1 起连续、心跳不占号、正文拼接正确、`response.completed` + `[DONE]` 收尾） | 见失败证据 1）、2）、3）、4） | 见人工验收步骤 1（接口协议无管理面页面；可用 `FM-52` Playground 辅助观察，但不作为主证据） |
| AC-2 | `ac2_tool_and_reasoning_events_use_official_response_prefix`、`tool_call_lifecycle_and_arguments_concatenate_into_valid_json`、`thinking_lifecycle_uses_reasoning_events`、`stream_tool_arguments_concatenate_into_valid_json`、`responses_stream_converts_via_anthropic_axis`（#80 Chat 上游链式路径） | 自动化单元测试 + 集成测试（脚本化上游返回 `tool_use` 多段 `input_json_delta` 与思考摘要；逐帧断言官方 `response.output_item.added/done`、`response.function_call_arguments.delta/done`、`response.reasoning_summary_*`、无短名、参数拼接为合法 JSON 与上游一致、文本与工具项不串位；Chat 上游路径同一组事件名） | 见失败证据 1）、2）、3）、4） | 见人工验收步骤 2（含 #80 OpenAI Chat 上游路径对照；`FM-52` 仅辅助观察） |
| AC-3 | `ac3_failed_stream_uses_official_response_prefix_without_done`、`early_eof_writes_one_failed_frame_and_no_done`、`upstream_error_event_writes_one_failed_frame_and_no_done`、`early_eof_writes_response_failed_without_done`、`upstream_error_event_writes_response_failed`、`client_disconnect_is_recorded_as_client_disconnected`、`stream_request_with_json_upstream_is_collected_as_non_stream`、`upstream_error_status_before_first_frame_does_not_start_sse`、`max_tokens_produces_response_incomplete_with_reason` | 自动化单元测试 + 集成测试（流中 `error`、提前 EOF、首帧前错误状态、客户端断连、流式请求但上游回 JSON；断言仅一帧官方 `response.failed`、无 `response.completed`/`[DONE]`、首帧前错误不开始 SSE、断连记 `ClientDisconnected`、`response.incomplete` 官方名、日志/诊断无密钥正文哨兵） | 见失败证据 1）、2） | 见人工验收步骤 3（含 `response.incomplete` 异常场景与脱敏核对） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-294-design`；分支：`OntologyAgent/issue-294-design`；本地提交范围：`e9775515..HEAD`（只含测试方案与测试断言更新，未改实现、未推送）。

1）实现缺失导致的失败（新行为断言）：

- 网关单元测试命令（仓库根）：`CARGO_TARGET_DIR=/tmp/uat294-target cargo test --locked --manifest-path gateway/Cargo.toml --bin ai-gateway-passthrough responses::stream`。基线结果：**35 passed / 17 failed**（`/tmp/uat294-unit-red4.log`）：
  - 新增 `ac1_text_stream_uses_official_response_prefixed_event_names`、`ac2_tool_and_reasoning_events_use_official_response_prefix`、`ac3_failed_stream_uses_official_response_prefix_without_done` 全部失败，`assert_official_response_event_names` 在 `src/responses/stream/tests.rs:291` 报 `事件名必须带官方 response. 前缀：output_item.added`（`/tmp/uat294-unit-red3.log` 单独运行 0 passed / 3 failed）。
  - 既有生命周期/工具/思考/失败用例按官方名更新后同样失败（`text_stream_produces_the_full_lifecycle_in_order` 等 14 例），实现改回官方前缀后转绿。
2）网关集成测试命令：`CARGO_TARGET_DIR=/tmp/uat294-target cargo test --locked --manifest-path gateway/Cargo.toml --test responses_stream`。基线结果：**5 passed / 3 failed**（`/tmp/uat294-integ-red.log`）：`stream_text_produces_full_lifecycle_and_done`、`stream_tool_arguments_concatenate_into_valid_json`、`early_eof_writes_response_failed_without_done` 均在 `assert_official_response_frames` 报 `事件名必须带官方 response. 前缀：output_item.added`；`upstream_error_event_writes_response_failed` 等无文本/工具短名事件流的守卫用例当前通过。
3）#80 Chat 上游链式路径：`CARGO_TARGET_DIR=/tmp/uat294-target cargo test --locked --manifest-path gateway/Cargo.toml --test openai_chat_upstream responses_stream_converts_via_anthropic_axis` → **0 passed / 1 failed**（`/tmp/uat294-chatup-red.log`）：`text.contains("event: response.output_text.delta")` 失败（当前仍输出 `event: output_text.delta`）；修复后补充的「无短名/全部 `event:` 带 `response.`」断言一并转绿。
4）时延回归套件：`CARGO_TARGET_DIR=/tmp/uat294-target cargo test --locked --manifest-path gateway/Cargo.toml --test responses_latency responses_stream_events_are_complete_across_twenty_runs` → **0 passed / 1 failed**（`/tmp/uat294-latency-red.log`）：第 1 次事件名单以 `output_item.added` 起，新增官方前缀断言失败。

## 人工验收步骤

前提：测试环境已按交付评论部署待验收 head（`AGW_GATEWAY_BASE`、验收账号与虚拟 Key 位置以交付评论为准；口令/虚拟 Key 明文只放环境变量，不写入证据或日志）。本故事是网关数据面 `/v1/responses` 协议，不经管理面页面；如需观察管理面调试页可打开 `FM-52`（`node aigateway-admin/scripts/verify-app.mjs --feature FM-52`，仅页面加载辅助，不作为协议主证据）。准备可控假上游（Anthropic Messages SSE 脚本：分段文本 + `ping` 心跳；`tool_use` 多段 `input_json_delta`；流中 `error`；提前 EOF；首帧前非 SSE/非 2xx；以及 OpenAI Chat 上游流式脚本），证据保存到 `aigateway-admin/.local/verify-app/<run-id>/` 或 `manual-294/`（原始 SSE 文本、命令与状态码脱敏记录）。

1. **AC-1 文本流官方事件名、顺序、序号与收尾**（接口：`POST $AGW_GATEWAY_BASE/v1/responses`，`{"model":"<测试模型>","input":"hi","stream":true}`，`Authorization: Bearer <测试虚拟 Key>`，`curl -N` 抓原始 SSE）
   - 操作：上游依次返回 `message_start`、文本块（多段 `text_delta`，穿插 `ping`）、`content_block_stop`、`message_delta(stop_reason=end_turn)`、`message_stop`；保存完整 SSE 原文。
   - 期望：事件顺序为 `response.created`、`response.in_progress`、`response.output_item.added`、`response.content_part.added`、`response.output_text.delta`（多帧）、`response.output_text.done`、`response.content_part.done`、`response.output_item.done`、`response.completed` + `data: [DONE]`；每帧 `event:` 与 JSON `type` 一致且全部带 `response.` 前缀，无任何短名（`event: output_text.delta` 等不得出现）；`sequence_number` 从 1 连续递增，`ping` 不产事件不占号；文本增量拼接等于上游回答。
   - 通过标准与证据：`manual-294/ac1-text-sse.txt`（脱敏原始 SSE）与 `ac1-text-check.md`（逐帧名称/type/序号/拼接结论）；自动化 AC-1 用例通过。
2. **AC-2 工具调用与思考摘要事件名及参数增量（含 #80 Chat 上游路径）**
   - 操作：① Anthropic Messages 上游返回 `tool_use` 块（多段 `input_json_delta` 组成合法 JSON）与 thinking/signature 摘要块；`curl -N` 抓 `/v1/responses` SSE。② 另用 OpenAI Chat 上游流式（`tool_calls` 分片）经同一 `/v1/responses` 路径抓 SSE。
   - 期望：两路径事件名与 `type` 均为官方 `response.output_item.added/done`（`function_call`）、`response.function_call_arguments.delta/done`、`response.reasoning_summary_part.added/done`、`response.reasoning_summary_text.delta/done` 等，无短名；delta 拼接为合法 JSON 且与上游参数一致，`done.arguments` 与拼接一致，文本与工具项不串位；完成态 output 项正确。
   - 通过标准与证据：`manual-294/ac2-tool-anthropic-sse.txt`、`manual-294/ac2-tool-chat-sse.txt` 及检查说明；自动化 AC-2 与 `responses_stream_converts_via_anthropic_axis` 通过。
3. **AC-3 异常收尾、终止纪律与脱敏**
   - 操作：分别制造①流中上游 `error`；②提前 EOF（无 `message_stop`）；③首帧前上游返回 4xx/5xx 或非 SSE；④客户端中途断开连接（curl 中途 Ctrl-C/断开）；⑤上游对 `stream:true` 只回 JSON；⑥`stop_reason=max_tokens` 触发不完整；请求/响应正文与上游密钥含哨兵值。
   - 期望：①②⑥按情况只出现一帧官方 `response.failed`（`event:` 与 `type` 一致、带 `response.` 前缀）且无 `response.completed`/`[DONE]`，`response.incomplete` 只由 `stop_reason` 产生且为官方名；③直接返回错误信封/非 SSE 而非事件流；④断开后上游连接被取消，观测记 `ClientDisconnected`；⑤按既有非流式收集返回 `response` 对象；网关日志/诊断/事件不含密钥与正文哨兵。
   - 通过标准与证据：`manual-294/ac3-failure-*.txt`（各场景脱敏 SSE/状态码/日志摘要与哨兵检查结果）；自动化 AC-3 与集成失败/断连/JSON/首帧前错误/不完整用例通过。
