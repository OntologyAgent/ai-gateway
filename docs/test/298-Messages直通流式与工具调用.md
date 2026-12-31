# #298 Anthropic Messages 直通：保持流式与工具调用行为测试方案

## 基本信息

- 关联议题：#298（需求，P1，v0.3.0，Anthropic Messages 直通：保持流式与工具调用行为）
- 分支：`OntologyAgent/issue-298-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-298-design`
- 设计文档：不需要设计（理由与逐条代码依据见议题正文；已实现补验收）
- 测试范围：覆盖 AC-1 至 AC-2。`POST /v1/messages` 原生直通路径：上游分段返回带文本、工具调用与 `ping` 心跳的 SSE，断言客户端收到的完整 SSE 原文与上游逐字节一致、事件类型/顺序/内容/结束原因不变（含文本增量拼接、`input_json_delta` 增量拼接为合法 JSON）；两轮流式工具调用 → 助手 `tool_use` 块与用户 `tool_result` 块原样回传 → 最终文本回答，断言两轮请求体与响应字节逐字节透传、工具调用编号/名称/参数/结果内容/错误标记不被改写、`stop_reason` 完整（`tool_use` → `end_turn`）。
- 不测范围：不测普通非流式文本与鉴权/非法请求（归 #297）、错误调试（归 #299）；不覆盖 server tools、thinking、PDF/图像、cache_control、批处理；不改写原生上游错误体；不改产品代码。
- 测试框架与模拟(Mock)策略：
  - `gateway/tests/messages_native_stream_tools.rs`：Rust 黑盒集成测试，`common` 夹具起真实网关子进程；AC-1 用 `common::tcp_upstream` 将完整 SSE 原文按任意字节切点分 3 段写出（验证不丢、不重排、不补造），收集客户端完整 SSE 字节并逐事件解析；AC-2 用 `wiremock` 按请求体特征分别返回流式工具调用 SSE 与第二轮最终文本，记录两轮上游收到的请求字节；静态访问令牌鉴权，响应/请求体字节级对照。
  - 独立构建目录 `CARGO_TARGET_DIR=/tmp/uat298-target`，不改共享 Rust 构建产物；不写实现、设计与 AC。

## 逐条 AC 覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | `native_stream_preserves_event_order_content_and_bytes` | 自动化集成测试（真实网关 → 原生 Anthropic Messages 假上游，分 3 段写入）：上游脚本含 `message_start`、文本块 2 段 `text_delta`、`ping`、`tool_use` 块与 2 段 `input_json_delta`、`message_delta(stop_reason=tool_use)`、`message_stop`；断言客户端收到的完整 SSE 与上游逐字节一致、事件名与顺序逐项相等且 `data.type` 与 `event` 一致、文本增量拼接为「你好，世界」、`input_json_delta` 拼接为合法 JSON `{"city":"北京"}`、结束原因为 `tool_use`、观测行 `path=/v1/messages`/`stream=true`/`status=200` | 实现已存在，基线全过；见失败证据（变异验证） | 见人工验收步骤 1（接口协议，无管理面页面；`FM-52` 仅辅助观察） |
| AC-2 | `native_tool_use_and_tool_result_round_trip_stream_to_final_answer` | 自动化集成测试（真实网关 → 原生 Anthropic Messages 假上游）：第一轮带工具定义发起 `stream:true` 请求，上游 SSE 返回 `tool_use` 块（`id=toolu_r1`、`name=get_weather`）与两段 `input_json_delta`，断言拼接为合法 JSON 且 `stop_reason=tool_use`；第二轮把助手 `tool_use` 块与用户 `tool_result` 块（同 `tool_use_id`、结果文本、`is_error:false`）回传，上游收到两轮请求体逐字节一致、工具定义与两个块字段原样、第二轮返回最终文本「北京晴 25 度」与 `end_turn` 且响应与上游逐字节一致 | 实现已存在，基线全过；见失败证据（变异验证） | 见人工验收步骤 2（含两轮请求/响应与流式增量原文） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-298-design`；分支：`OntologyAgent/issue-298-design`；本地提交范围：`7ed2c1a0..HEAD`（只含测试方案与 `gateway/tests/messages_native_stream_tools.rs`，未改产品代码、未推送）。

1）基线（已实现补验收，无 RED；新增断言通过）：

- 命令（仓库根）：`CARGO_TARGET_DIR=/tmp/uat298-target CARGO_PROFILE_DEV_DEBUG=0 CARGO_PROFILE_TEST_DEBUG=0 CARGO_INCREMENTAL=0 cargo test --locked --manifest-path gateway/Cargo.toml --test messages_native_stream_tools`。
- 结果：**2 passed / 0 failed**（`/tmp/uat298-test2.log`）：`native_stream_preserves_event_order_content_and_bytes`、`native_tool_use_and_tool_result_round_trip_stream_to_final_answer`。

2）临时变异验证（每次变异后运行对应用例确认失败，再还原原文件并核对 SHA-256 指纹；恢复后产品源码无改动）：

- m1 流式字节与事件顺序：临时将 `gateway/src/forward.rs` 的 `ObservedStream::poll_next` 改为每个分片追加一个 `\n` → `native_stream_preserves_event_order_content_and_bytes` 失败：`客户端收到的完整 SSE 原文必须与上游逐字节一致`（客户端字节与上游原文不等；`/tmp/uat298-mut1.log`）。还原后 `forward.rs` SHA-256 `296d05d51d8311644b7e2eb5346311868922fcbb7d5bb2614f52e69613b97813`。
- m2 原生请求体逐字节透传（工具块往返）：临时将 `gateway/src/messages.rs` 原生分支的 `decoded.clone()` 改为在请求体末尾追加空格 → `native_tool_use_and_tool_result_round_trip_stream_to_final_answer` 失败：`第一轮请求体逐字节一致`（`/tmp/uat298-mut2b.log`）。还原后 `messages.rs` SHA-256 `ddf4386309b16f2f9df60bded65b18d0450225c04fffbdb4b4383b5ba478beba`。

## 人工验收步骤

前提：测试环境已按交付评论部署待验收 head（`AGW_GATEWAY_BASE`、验收账号与虚拟 Key 位置以交付评论为准；口令/令牌明文只放环境变量，不写入证据或日志）。本条是网关数据面 `POST /v1/messages` 原生直通协议，无管理面页面；如需观察管理面调试页可打开 `FM-52`（`node aigateway-admin/scripts/verify-app.mjs --feature FM-52`，仅页面加载辅助，不作为协议主证据）。准备可控 Anthropic Messages 兼容假上游（可脚本化 SSE 分片并记录请求体）。证据保存到 `aigateway-admin/.local/verify-app/<run-id>/` 或 `manual-298/`（脱敏 SSE 原文、上游事件记录、两轮请求/响应、命令输出）。

1. **AC-1 原生流式事件顺序与内容不变**
   - 操作：向 `$AGW_GATEWAY_BASE/v1/messages` 发送 `POST`，请求头 `Authorization: Bearer <测试访问令牌>`、`anthropic-version: 2023-06-01`、`Content-Type: application/json`，body `{"model":"<测试模型>","max_tokens":256,"stream":true,"tools":[{"name":"get_weather","description":"查天气","input_schema":{"type":"object","properties":{"city":{"type":"string"}}}}],"messages":[{"role":"user","content":"北京天气"}]}`，`curl -N` 抓完整 SSE 原文；假上游分段返回含 `message_start`、文本块两段 `text_delta`、`ping`、`tool_use` 块两段 `input_json_delta`、`message_delta(stop_reason=tool_use)`、`message_stop` 的脚本。
   - 期望：HTTP 200、`content-type: text/event-stream`、带 `x-request-id`；客户端收到的完整 SSE 字节与假上游写出逐字节一致；事件类型与顺序完整保留（含 `ping`，无丢失、无重排、无伪造结束）；文本增量拼接为「你好，世界」；两段 `input_json_delta.partial_json` 拼接为合法 JSON `{"city":"北京"}`；`message_delta.delta.stop_reason=tool_use`。
   - 通过标准与证据：`manual-298/ac1-sse.txt`（脱敏原始 SSE）、`manual-298/ac1-upstream-sse.txt`、`manual-298/ac1-check.md`（逐事件名称/顺序/拼接结论）；自动化 AC-1 用例通过。
2. **AC-2 原生工具调用与工具结果往返不被改写**
   - 操作：第一轮向 `$AGW_GATEWAY_BASE/v1/messages` 发送带 `tools` 定义与 `stream:true` 的请求并抓流；按返回的 `tool_use` 块构造第二轮请求（messages 依次为原 user 消息、assistant `tool_use` 块、user `tool_result` 块，含 `tool_use_id`、`content` 文本、`is_error`），上游对第二轮返回最终文本响应的原生 Messages JSON；保存两轮请求/响应原文、流式工具增量原文与假上游收到的请求记录。
   - 期望：第一轮客户端收到原生 `tool_use` 内容块（编号、名称、参数），流式参数增量拼接为合法 JSON，结束原因为 `tool_use`；第二轮假上游收到的请求体与客户端发送逐字节一致，`tools` 定义、`tool_use` 块与 `tool_result` 块（调用编号、结果内容、`is_error` 标记）原样不改写；第二轮客户端收到正常文本「北京晴 25 度」与 `stop_reason=end_turn`，响应与上游原生响应逐字节一致。
   - 通过标准与证据：`manual-298/ac2-round1-request.json`、`manual-298/ac2-round1-sse.txt`、`manual-298/ac2-round2-request.json`、`manual-298/ac2-round2-response.json`、`manual-298/ac2-upstream-requests.json`（脱敏）；自动化 AC-2 用例通过。
