# #287 OpenAI Chat 入口：OpenAI 客户端完成非流式文本对话测试方案

## 基本信息

- 关联议题：#287（需求，P1，v0.3.0，OpenAI Chat 入口：OpenAI 客户端完成非流式文本对话）
- 分支：`OntologyAgent/issue-287-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-287-design`
- 设计文档：不需要设计（需求设计QA 审核 PASS：https://github.com/OntologyAgent/ai-gateway/issues/287#issuecomment-8231242976 ；代码依据与免设计理由见议题正文）
- 测试范围：覆盖 AC-1 至 AC-2。`POST /v1/chat/completions` 非流式文本请求的 OpenAI `chat.completion` 响应形状、文本/用量/结束原因、无工具字段；多条 `system`/`developer` 消息合并为上游 `system`；输出上限缺省默认值、仅 `max_tokens`、仅 `max_completion_tokens`、两者同时时别名优先及诊断。
- 不测范围：不测流式（归 #275 等）、工具调用往返（既有 `tool_call_roundtrip_converts_both_directions` 保留回归）、音频/图像/文件、内置/服务器工具、structured outputs、全部官方可选字段、真实公网上游；不改产品代码。
- 测试框架与模拟(Mock)策略：
  - `gateway/tests/chat.rs` 集成测试：`wiremock` 假上游返回固定 Anthropic Messages 响应（`UPSTREAM_TEXT`），真实起网关进程与虚拟密钥鉴权，抓取客户端完整响应 JSON 与上游收到的 Anthropic 请求体；核对响应字段、上游 `system`/`max_tokens` 与诊断日志。新增/补充 2 处测试断言（仅 `max_tokens` 端到端；多条 system + user 请求的响应形状断言），实现已满足，属已实现补验收。
  - 入口冒烟与单测保留：`gateway/tests/chat_smoke.rs::non_stream_success_returns_chat_completion`、`gateway/src/chat/convert.rs` 单测 `max_tokens_defaults_and_alias` 与 `gateway/tests/chat.rs` 既有 `non_stream_text_returns_chat_completion`、`system_messages_are_merged_into_upstream_system`、`max_tokens_defaults_and_alias_wins`。

## 逐条 AC 覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | `non_stream_text_returns_chat_completion`、`non_stream_success_returns_chat_completion`、`system_messages_are_merged_into_upstream_system`（响应断言补充） | 自动化集成测试（`cargo test --locked --test chat`、`--test chat_smoke`）：假上游返回 Anthropic 文本，断言 200、`chat.completion` 对象含 id/object/created/model、`choices[0].message.role=assistant`、文本与上游一致、`finish_reason=stop`、无 `tool_calls`、`usage.prompt_tokens/completion_tokens/total_tokens` 与上游用量一致、上游请求为转换后的 Anthropic Messages；保存响应 JSON 与上游请求记录 | 实现已存在，基线全过；见失败证据（变异验证） | 见人工验收步骤 1（接口协议，无管理面页面；`FM-52` 仅辅助观察） |
| AC-2 | `system_messages_are_merged_into_upstream_system`、`max_tokens_defaults_and_alias_wins`、`explicit_max_tokens_only_is_forwarded_to_upstream`、`max_tokens_defaults_and_alias`（单测） | 自动化集成测试 + 单测：多条 `system` 合并为 `第一段\n\n第二段` 且不留在 `messages`；缺省 4096；仅 `max_tokens` 直接生效且不记别名诊断；仅 `max_completion_tokens` 生效；同时出现取别名为准并记 1 条 `max_tokens_alias_used` 诊断；响应仍为合法 Chat 响应 | 实现已存在，基线全过；见失败证据（变异验证） | 见人工验收步骤 2（接口协议，无管理面页面） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-287-design`；分支：`OntologyAgent/issue-287-design`；本地提交范围：`7ed2c1a0..HEAD`（只含测试方案与 `gateway/tests/chat.rs` 补充断言，未改产品代码、未推送）。

1）基线（已实现补验收，无 RED 失败；新增/补充断言实现前即通过）：

- 命令（仓库根）：`CARGO_TARGET_DIR=/tmp/uat287-target cargo test --locked --manifest-path gateway/Cargo.toml --test chat`。
- 结果：**16 passed / 0 failed**（`/tmp/uat287-chat.log`、恢复后 `/tmp/uat287-chat2.log`），其中 `non_stream_text_returns_chat_completion`、`system_messages_are_merged_into_upstream_system`、`max_tokens_defaults_and_alias_wins`、新增 `explicit_max_tokens_only_is_forwarded_to_upstream` 均 ok。

2）临时变异验证（对新增的“仅 max_tokens”端到端断言做破坏后还原）：

- 变异：临时将 `gateway/src/chat/convert.rs` 的 `resolve_max_tokens` 分支 `(Some(value), None) => value` 改为返回 `default_max_tokens`。
- 命令：`CARGO_TARGET_DIR=/tmp/uat287-target cargo test --locked --manifest-path gateway/Cargo.toml --test chat explicit_max_tokens_only_is_forwarded_to_upstream` → **0 passed / 1 failed**，`assertion left == right failed: 仅 max_tokens 时应直接生效`（`/tmp/uat287-mut.log`）。
- 还原后：`gateway/src/chat/convert.rs` SHA-256 `fbaa539471f1b9fba38ca9e10a3bcfa06b37135e6b5f3d9b66f1f397a772ae8a`（与 `HEAD` 一致），重跑 `--test chat` **16 passed / 0 failed**；`git status` 产品源码无改动。

## 人工验收步骤

前提：测试环境已部署新 head（`AGW_GATEWAY_BASE`、虚拟 Key 与模型以交付评论为准；密钥只放环境变量，不写证据/日志）。本条是网关数据面 `/v1/chat/completions` 协议，无管理面页面；可打开 `FM-52`（`node aigateway-admin/scripts/verify-app.mjs --feature FM-52`）辅助观察 Playground 页面，但不作为协议主证据。准备可控 Anthropic Messages 兼容上游（可记录收到的请求体并返回固定文本/用量）。证据保存到 `aigateway-admin/.local/verify-app/<run-id>/` 或 `manual-287/`（脱敏响应 JSON、上游请求记录、命令输出）。

1. **AC-1 普通非流式文本对话返回合法 OpenAI Chat 响应**
   - 操作：向 `$AGW_GATEWAY_BASE/v1/chat/completions` 发送 `POST`，请求头 `Authorization: Bearer <测试虚拟 Key>`、`Content-Type: application/json`，body `{"model":"<测试模型>","messages":[{"role":"system","content":"你是助手"},{"role":"user","content":"你好"}]}`（不设 `stream`）；保存响应 JSON、HTTP 状态与上游收到的 Anthropic 请求记录。
   - 期望：HTTP 200；响应对象含 `id`（上游 id 原样）、`object=chat.completion`、`created`（整数 Unix 秒）、`model`、`choices[0].message.role=assistant`、`choices[0].message.content` 与上游文本一致、`finish_reason=stop`、无 `tool_calls` 字段、`usage.prompt_tokens/completion_tokens/total_tokens` 与上游用量一致；上游收到转换后的 Anthropic Messages（`system` 顶层、`messages` 仅 user）。
   - 通过标准与证据：`manual-287/ac1-response.json`、`manual-287/ac1-upstream-request.json`、`manual-287/ac1-http.txt`；自动化 AC-1 用例通过。
2. **AC-2 系统消息与输出长度控制按 OpenAI 语义生效**
   - 操作：依次发送：①多条系统消息（`system` 出现在对话前/中/后，夹 user 消息）；②不指定输出上限；③仅 `max_tokens: 64`；④仅 `max_completion_tokens: 128`；⑤两者同时 `max_tokens: 64, max_completion_tokens: 256`。每次保存响应 JSON 与上游收到的 Anthropic 请求体及网关诊断日志（脱敏）。
   - 期望：多条系统消息合并为上游顶层 `system`（按出现顺序以 `\n\n` 连接），messages 中不再含系统内容，响应仍为合法 Chat 响应；缺省请求上游 `max_tokens=4096`（`GATEWAY_CHAT_DEFAULT_MAX_TOKENS` 默认值）；仅 `max_tokens` 时上游收到 64；仅别名时上游收到 128；两者同时上游收到 256 且日志有 1 条 `max_tokens_alias_used` 诊断；所有请求响应 200 且无错误。
   - 通过标准与证据：`manual-287/ac2-system-upstream.json`、`manual-287/ac2-max-tokens-*.json`、`manual-287/ac2-diagnostics.log`（脱敏）；自动化 AC-2 用例通过。
