# #289 OpenAI Chat 入口：流式对话与流式工具调用测试方案

## 基本信息

- 关联议题：#289（需求，P1，v0.3.0，OpenAI Chat 入口：流式对话与流式工具调用）
- 分支：`OntologyAgent/issue-289-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-289-design`
- 设计文档：不需要设计（议题正文已写逐条 AC 代码依据与免设计理由）
- 测试范围：覆盖 AC-1 至 AC-3。`POST /v1/chat/completions` `stream:true` 的文本增量顺序、首字节时序、心跳不产 chunk、分片重组、`[DONE]` 收尾；流式工具调用增量拼接为合法 JSON 与完整流式往返（首轮流式工具调用 → 回传 `role: "tool"` → 次轮流式最终文本）；提前 EOF、流中途上游/传输错误只发一帧错误信封不伪造成功、客户端断开取消上游流、流式日志不含密钥与请求/响应正文哨兵。
- 不测范围：非流式响应与工具往返（归 #287/#288）；流式兜底降级与官方全部可选流式扩展字段；真实公网上游；不改产品代码。
- 测试框架与模拟(Mock)策略：
  - `gateway/tests/chat_stream.rs` 黑盒集成测试：子进程起网关并加载虚拟密钥；`common::tcp_upstream` 脚本化 SSE 上游控制分片时序、心跳与断连；两轮不同响应用 `wiremock` 按上游请求体区分（含 `"type":"tool_result"` 的次轮请求返回文本流，其余首轮返回工具流）。断言下游 SSE 帧、上游请求体、观测日志。

## 逐条 AC 覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | `stream_chunks_are_in_order_and_end_with_done`、`first_chunk_arrives_before_upstream_stream_ends`、`ping_events_produce_no_chunks`、`upstream_events_split_into_arbitrary_fragments_are_reassembled`、`include_usage_controls_the_usage_chunk` | 自动化集成测试（`cargo test --locked --manifest-path gateway/Cargo.toml --test chat_stream`）：脚本化上游分段文本、心跳与分片，断言 `text/event-stream`、增量顺序与拼接、首字节到达早于上游结束、`finish_reason: stop`、唯一 `[DONE]` | 实现已存在，基线全过；见失败证据 1） | 见人工验收步骤 1（接口协议，无管理面页面） |
| AC-2 | `streaming_tool_call_roundtrip_completes_with_final_text_stream`、`streaming_tool_deltas_assemble_into_valid_json` | 自动化集成测试：首轮流式工具增量（`index`/`id`/`type`/`name`/空串 `arguments` 与参数增量拼成合法 JSON、`finish_reason: tool_calls`）；次轮回传同调用编号工具结果后流式文本拼接为最终文本、`finish_reason: stop`、无工具增量；断言上游两轮 `tool_use`/`tool_result` 与调用编号一致 | 实现已存在，基线全过；见失败证据 1）、2） | 见人工验收步骤 2（接口协议，无管理面页面） |
| AC-3 | `early_eof_does_not_fabricate_done_or_terminal_chunk`、`midstream_upstream_error_emits_exactly_one_error_frame`、`midstream_transport_error_emits_exactly_one_error_frame`、`client_disconnect_cancels_upstream_stream`、`stream_logs_never_contain_secrets_or_request_content`（补响应正文哨兵） | 自动化集成测试：提前 EOF 与流中途错误只发一帧 OpenAI 错误信封、无 `[DONE]`/终止块；断连后上游观察到写失败；日志不含两把密钥、请求正文 marker 与响应正文 marker | 实现已存在，基线全过；见失败证据 1）、3） | 见人工验收步骤 3（接口与日志，无管理面页面） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-289-design`；分支：`OntologyAgent/issue-289-design`；本地提交范围：`7ed2c1a0..HEAD`（只含测试方案与 `gateway/tests/chat_stream.rs` 新增/补充断言，未改产品代码、未推送）。

1）基线（已实现补验收，无 RED 失败；新增/补充断言实现前即通过）：

- 命令（仓库根）：`CARGO_TARGET_DIR=/tmp/uat289-target cargo test --locked --manifest-path gateway/Cargo.toml --test chat_stream`。
- 结果：**12 passed / 0 failed**，其中 `streaming_tool_call_roundtrip_completes_with_final_text_stream` 与补充响应哨兵后的 `stream_logs_never_contain_secrets_or_request_content` 均 ok。

2）临时变异验证（流式往返断言）：将 `gateway/src/chat/stream.rs` 的 `arguments: partial_json.unwrap_or_default(),` 临时改为 `arguments: String::new(),`，运行 `... --test chat_stream streaming_tool_call_roundtrip_completes_with_final_text_stream` → **0 passed / 1 failed**，参数拼接断言 `left: ""`、`right: "{\"city\":\"Beijing\"}"`；还原后 SHA-256 `f45a5be2a159003dba7f90fc71314b5eebf38592bd5460b99cf2a5998a219b9c`（与 `HEAD` 一致），重跑 **12 passed / 0 failed**。

3）临时变异验证（响应正文零泄露哨兵）：在 `gateway/src/chat/stream.rs` 的 `text_delta` 分支临时插入 `eprintln!("leaked-response-body: {text}");`，运行 `... --test chat_stream stream_logs_never_contain_secrets_or_request_content` → **0 passed / 1 failed**，`日志泄露了敏感材料: resp-<随机哨兵>`；还原后 SHA-256 同上，重跑 **12 passed / 0 failed**；`git status --short` 产品源码无改动。

## 人工验收步骤

前提：测试环境已部署待验收 head（`AGW_GATEWAY_BASE`、虚拟 Key 以交付评论为准；密钥只放环境变量，不写入证据或日志）。本条是网关数据面 `/v1/chat/completions` 流式协议，无管理面页面；可打开 `FM-52`（`node aigateway-admin/scripts/verify-app.mjs --feature FM-52`）辅助观察 Playground，但不作为主证据。准备可控 Anthropic Messages SSE 上游（记录收到的请求体，按场景返回分片文本、流式工具参数、流中 `error` 或提前 EOF）。证据保存到 `aigateway-admin/.local/verify-app/<run-id>/` 或 `manual-289/`（原始 SSE、上游请求记录、脱敏日志摘录）。

1. **AC-1 流式文本顺序增量与正确收尾**
   - 操作：`curl -N` 向 `$AGW_GATEWAY_BASE/v1/chat/completions` 发送 `POST`（`Authorization: Bearer <虚拟 Key>`），body `{"model":"<测试模型>","stream":true,"messages":[{"role":"user","content":"hi"}]}`；上游分段返回 `message_start`、文本块两段 `text_delta` 并穿插 `ping` 心跳与注释行、`message_delta(end_turn)`、`message_stop`，两段间停顿。保存完整 SSE 原文与上游分片时刻。
   - 期望：响应头 `Content-Type: text/event-stream`；首帧在上游流结束前到达；帧顺序为角色块、文本增量块、终止块（`finish_reason=stop`）、`data: [DONE]`；文本增量按序拼接等于上游回答；心跳 `ping` 与注释行不产帧；无重复/缺失内容。
   - 通过标准与证据：`manual-289/ac1-stream.sse`、`manual-289/ac1-upstream-record.txt`；自动化 AC-1 用例通过。
2. **AC-2 流式工具增量拼接与后续往返**
   - 操作：①发送带函数工具定义与 `stream:true` 的请求，上游流式返回 `tool_use` 块与多段 `input_json_delta`；保存完整 SSE。②用首轮 `tool_calls`（同一调用编号）与 `role:"tool"`（`tool_call_id` 同编号、工具输出）发起第二次 `stream:true` 请求，上游返回流式文本；保存响应与上游两轮请求记录。
   - 期望：首轮首块含 `index=0`、`id`、`type=function`、`function.name`、空串 `arguments`；参数增量按序拼接为合法 JSON 且解析等于上游入参；唯一终止块 `finish_reason=tool_calls`、以 `[DONE]` 收尾。次轮流式文本拼接等于上游最终回答，`finish_reason=stop`、无工具调用增量、以 `[DONE]` 收尾；上游两轮 `tool_use.id` 与 `tool_result.tool_use_id` 同为该调用编号，结果内容一致。
   - 通过标准与证据：`manual-289/ac2-tool-stream.sse`、`manual-289/ac2-roundtrip-response.sse`、`manual-289/ac2-upstream-requests.json`；自动化 AC-2 用例通过。
3. **AC-3 异常收尾、断连取消与日志脱敏**
   - 操作：分别在流中制造①上游 `error` 事件（message 含上游 URL）、②提前 EOF（无 `message_stop`）、③传输中断；④客户端读到前两块后主动断开连接；⑤正常请求中请求正文与响应正文放唯一哨兵值，保存网关日志。
   - 期望：①②③各只出现一帧 `error` 信封（`data: {"error":...}`），没有 `finish_reason` 终止块与 `[DONE]`，URL 被遮蔽；④上游在数秒内观察到写失败（连接被取消）；⑤日志不含虚拟 Key、上游密钥、请求正文哨兵与响应正文哨兵。
   - 通过标准与证据：`manual-289/ac3-error.sse`、`manual-289/ac3-eof.sse`、`manual-289/ac3-disconnect.txt`、`manual-289/ac3-log-redacted.log`；自动化 AC-3 用例通过。
