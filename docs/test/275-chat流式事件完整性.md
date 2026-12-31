# #275 chat 流式事件完整性（连续 20 次）测试方案

## 基本信息

- 关联议题：#275（需求，P1，v0.3.0，chat 流式事件完整性（连续 20 次））
- 分支：`OntologyAgent/issue-275-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-275-design`
- 设计文档：不需要设计（需求设计QA 审核 PASS：https://github.com/OntologyAgent/ai-gateway/issues/275#issuecomment-8231243696 ；理由与代码依据见议题正文）
- 测试范围：覆盖 AC-1 至 AC-2。OpenAI Chat 入口 `/v1/chat/completions` 流式（`chat.completion.chunk` + `data: [DONE]`）连续 20 次、重复至少 2 组的完整性：文本增量与工具参数分片不丢不重不乱序、`ping` 不产 chunk、恰好一个终止 chunk 与末尾唯一 `[DONE]`、不伪造结束、失败请求不污染后续请求；失败时消息只含请求序号/事件类型/计数（不打印正文/参数）、测试侧设超时防挂死、日志零泄露且可定位。
- 不测范围：不改流式协议/顺序语义、非流式行为或网关日志字段；不测真实公网不稳定；本方案**只针对 OpenAI Chat 流式**（事件名按 `chat.completion.chunk` 与 `[DONE]`）；如另覆盖 OpenAI Responses 流式，事件名须按 #294 的官方 `response.*` 前缀口径（非本故事范围）；不改产品代码。
- 测试框架与模拟(Mock)策略：
  - `gateway/tests/chat_latency.rs`：`spawn_scripted_upstream` / 新增 `spawn_scripted_sequence` 可控 TCP 假上游按固定剧本（文本增量、工具参数分片、心跳、终止、提前断流）返回 SSE；`read_all_frames` 外层包 `tokio::time::timeout(10s)` 防挂死；`assert_integrity` 逐次断言 7 chunk + 1 `[DONE]` 的顺序/完整性/唯一终止，失败消息只报请求序号、帧数、事件计数与长度，不打印帧内容/参数；新增 `failed_stream_between_successes_does_not_pollute_following_requests` 用 3 个连接脚本（成功→提前断流→成功）验证单次失败不污染后续请求且失败流不补终止/`[DONE]`。
  - `gateway/tests/chat_stream.rs`：单场景守卫（顺序/收尾、分片重组、`ping` 不产 chunk、工具增量拼合法 JSON、提前 EOF 不伪造、流中错误只发一帧错误信封、断连、日志零泄露）。
  - AC-2 重复组与脱敏日志摘录由两次实跑 `chat_stream_events_complete_across_20_runs` 留证（不设 `NFR_LATENCY_SKIP=1`）；实现已存在，属已实现补验收。

## 逐条 AC 覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | `chat_stream_events_complete_across_20_runs`、`failed_stream_between_successes_does_not_pollute_following_requests`、`stream_chunks_are_in_order_and_end_with_done`、`upstream_events_split_into_arbitrary_fragments_are_reassembled`、`ping_events_produce_no_chunks`、`streaming_tool_deltas_assemble_into_valid_json`、`early_eof_does_not_fabricate_done_or_terminal_chunk`、`midstream_upstream_error_emits_exactly_one_error_frame`、`midstream_transport_error_emits_exactly_one_error_frame` | 自动化集成测试（`cargo test --locked --test chat_latency`、`--test chat_stream`）：脚本化上游连续 20 次流式请求，逐次解析 SSE 断言 7 chunk（role、两个文本增量、工具首块、两个参数增量、唯一终止 chunk）+ 末尾唯一 `[DONE]`；失败夹在成功之间时失败流不补终止/`[DONE]` 且后续成功请求完整性不变；单场景守卫覆盖分片、心跳、工具 JSON、提前 EOF、流中错误 | 实现已存在，基线全过；见失败证据（变异验证） | 见人工验收步骤 1（数据面协议，无管理面页面） |
| AC-2 | `chat_stream_events_complete_across_20_runs`（重复 2 组）、`failed_stream_between_successes_does_not_pollute_following_requests`、`stream_logs_never_contain_secrets_or_request_content` | 自动化集成测试重复运行至少 2 组并保存每组日志；失败断言不输出正文/参数与密钥（只报请求序号/计数/长度），请求外层 10s 超时防挂死；`stream_logs_never_contain_secrets_or_request_content` 断言日志无密钥/请求 marker，响应头带 `x-request-id` 可定位请求 | 实现已存在，基线全过；见失败证据（变异验证） | 见人工验收步骤 2（两组重复运行与脱敏日志摘录） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-275-design`；分支：`OntologyAgent/issue-275-design`；本地提交范围：`7ed2c1a0..HEAD`（只含测试方案与 `gateway/tests/chat_latency.rs` 测试侧加固/新增用例，未改产品代码、未推送）。

1）基线（已实现补验收，无 RED；测试侧加固与新增用例通过）：

- `CARGO_TARGET_DIR=/tmp/uat275-target cargo test --locked --manifest-path gateway/Cargo.toml --test chat_stream` → **11 passed / 0 failed**（`/tmp/uat275-stream.log`）。
- `CARGO_TARGET_DIR=/tmp/uat275-target cargo test --locked --manifest-path gateway/Cargo.toml --test chat_latency chat_stream_events_complete_across_20_runs` → **1 passed / 0 failed**（第 1 组 `/tmp/uat275-20a.log`、第 2 组 `/tmp/uat275-20b.log`；恢复后 `/tmp/uat275-20c.log`）。
- `... --test chat_latency failed_stream_between_successes_does_not_pollute_following_requests` → **1 passed / 0 failed**（`/tmp/uat275-between2.log`）。

2）临时变异验证（对 20 次完整性断言做破坏后还原）：

- 变异：临时将 `gateway/src/chat/stream.rs` 的 `const DONE_FRAME: &str = "data: [DONE]\n\n";` 改为 `data: [DONE-MUT]`。
- 命令：`CARGO_TARGET_DIR=/tmp/uat275-target cargo test --locked --manifest-path gateway/Cargo.toml --test chat_latency chat_stream_events_complete_across_20_runs` → **0 passed / 1 failed**，失败消息 `第 0 次：[DONE] 必须恰好一个且在最后（frames=8, done_positions=[]）`（仅请求序号/计数，不含帧内容；`/tmp/uat275-mut.log`）。
- 还原后：`gateway/src/chat/stream.rs` SHA-256 `f45a5be2a159003dba7f90fc71314b5eebf38592bd5460b99cf2a5998a219b9c`（与 `HEAD` 一致）；重跑 20 次用例 **1 passed / 0 failed**，`git status` 产品源码无改动。

## 人工验收步骤

前提：在测试环境或本机隔离构建上执行，使用可控 Anthropic Messages 上游（脚本含文本增量、工具参数分片与心跳）；不设 `NFR_LATENCY_SKIP=1`；密钥与请求正文不写入证据/日志。本条为网关数据面流式验证，无管理面页面，不引用页面 FM；证据保存到 `aigateway-admin/.local/verify-app/<run-id>/` 或 `manual-275/`。

1. **AC-1 连续 20 次流式完整性与单次异常不污染**
   - 操作：在仓库根连续执行（至少 2 组）：
     `CARGO_TARGET_DIR=<独立target> cargo test --locked --manifest-path gateway/Cargo.toml --test chat_latency chat_stream_events_complete_across_20_runs`
     `CARGO_TARGET_DIR=<独立target> cargo test --locked --manifest-path gateway/Cargo.toml --test chat_latency failed_stream_between_successes_does_not_pollute_following_requests`
     `CARGO_TARGET_DIR=<独立target> cargo test --locked --manifest-path gateway/Cargo.toml --test chat_stream`
   - 期望：每组 20 次全部通过（7 chunk + 末尾唯一 `[DONE]`，文本/工具参数增量顺序与内容完整，唯一终止 chunk `finish_reason=tool_calls`）；失败夹在成功之间时失败流不伪造终止/`[DONE]`、后续请求仍完整；单场景守卫全过；无挂起（测试侧 10s 超时未触发）。
   - 通过标准与证据：`manual-275/ac1-group1.log`、`manual-275/ac1-group2.log`、`manual-275/ac1-between.log`、`manual-275/ac1-chat-stream.log`（仅脱敏测试输出摘要与结果统计）；退出码均 0。
2. **AC-2 可重复、诊断可定位、无挂死、无泄漏**
   - 操作：重复执行步骤 1 的两组 20 次并保存各组摘要；执行 `CARGO_TARGET_DIR=<独立target> cargo test --locked --manifest-path gateway/Cargo.toml --test chat_stream stream_logs_never_contain_secrets_or_request_content`；如失败，检查失败输出是否只含请求序号/事件类型/计数/长度而不含文本、工具参数与密钥；核对响应头 `x-request-id` 与会话观测字段可用于定位请求。
   - 期望：至少 2 组 20 次均全部通过（异常次数 0）；无超时挂死；失败定位信息可定位到请求序号与事件计数、无正文/参数/密钥泄露；日志零泄露测试通过。
   - 通过标准与证据：`manual-275/ac2-groups-summary.md`（两组运行时间、耗时、结果）、`manual-275/ac2-log-leak.log`、脱敏日志摘录；自动化 AC-2 用例通过。
