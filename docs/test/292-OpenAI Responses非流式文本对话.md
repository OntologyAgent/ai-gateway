# #292 OpenAI Responses 入口：Responses 客户端完成非流式文本对话测试方案

## 基本信息

- 关联议题：#292（需求，P1，v0.3.0，OpenAI Responses 入口：Responses 客户端完成非流式文本对话）
- 分支：`OntologyAgent/issue-292-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-292-design`
- 设计文档：不需要设计（议题正文已写逐条 AC 代码依据与免设计理由）
- 测试范围：覆盖 AC-1 至 AC-2。`POST /v1/responses` 非流式文本请求：合法 `response` 对象完整字段（`id`/`object`/`created_at`/`status`/`model`/`output`/`usage`/`error`/`incomplete_details` 与回显字段）、`instructions` 与 `system` 消息合并到上游 `system` 且 `instructions` 在最前、输出文本与上游一致；输出上限 `max_output_tokens` 原样传上游 `max_tokens`（缺省 4096）；正常结束 `completed`、`max_tokens` → `incomplete` + `max_output_tokens`、`refusal` → `incomplete` + `content_filter` 三场景完整响应与上游请求记录。
- 不测范围：流式（归 #294 等）、工具调用往返（归 #293）、后台模式、内置/服务器工具、多模态、`previous_response_id` 等扩展；不改产品代码。
- 测试框架与模拟(Mock)策略：
  - `gateway/tests/responses.rs` 黑盒集成测试：子进程起网关并加载虚拟密钥；`wiremock` 假上游按请求输入 marker 区分正常结束、`max_tokens` 停止与 `refusal` 三种 Anthropic Messages 响应；抓取客户端完整响应 JSON 与上游请求体，核对状态、不完整原因、输出上限与消息合并。

## 逐条 AC 覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | `non_stream_full_response_and_three_stop_scenarios`（正常结束场景，完整响应 JSON + 上游请求记录）、`non_stream_text_returns_response_object`、`instructions_and_system_messages_merge_into_upstream_system` | 自动化集成测试（`cargo test --locked --manifest-path gateway/Cargo.toml --test responses`）：断言 200、`object=response`、`id` 原样、`status=completed`、`output` 为 `message` 输出项与 `output_text` 文本、`usage` 三数、`error`/`incomplete_details` 为 null、回显字段存在；上游 `system` 含 `instructions` 与 `rule one` 且 `instructions` 在前、`messages` 只含 user、`max_tokens=4096` | 实现已存在，基线全过；见失败证据 1） | 见人工验收步骤 1（接口协议，无管理面页面） |
| AC-2 | `non_stream_full_response_and_three_stop_scenarios`（长度截断与内容拒答场景）、`max_output_tokens_is_forwarded_as_max_tokens`、`max_tokens_stop_becomes_incomplete`、`refusal_stop_becomes_incomplete_with_content_filter` | 自动化集成测试：`max_output_tokens:42` 时上游 `max_tokens=42`，`max_tokens` 停止响应 `status=incomplete` + `incomplete_details.reason=max_output_tokens` 且输出文本保留；`refusal` 响应 `status=incomplete` + `content_filter`、输出为空、不报 `completed`；缺省输出上限场景上游 `max_tokens=4096` | 实现已存在，基线全过；见失败证据 1）、2） | 见人工验收步骤 2（接口协议，无管理面页面） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-292-design`；分支：`OntologyAgent/issue-292-design`；本地提交范围：`7ed2c1a0..HEAD`（只含测试方案与 `gateway/tests/responses.rs` 新增用例，未改产品代码、未推送）。

1）基线（已实现补验收，无 RED 失败；新增用例实现前即通过）：

- 命令（仓库根）：`CARGO_TARGET_DIR=/tmp/uat292-target cargo test --locked --manifest-path gateway/Cargo.toml --test responses`。
- 结果：**21 passed / 0 failed**，其中 `non_stream_full_response_and_three_stop_scenarios` 与既有 `non_stream_text_returns_response_object`、`max_output_tokens_is_forwarded_as_max_tokens`、`max_tokens_stop_becomes_incomplete`、`refusal_stop_becomes_incomplete_with_content_filter` 均 ok。

2）临时变异验证（输出上限传递）：将 `gateway/src/responses/convert.rs` 的 `let max_tokens = request.max_output_tokens.unwrap_or(default_max_tokens);` 临时改为 `let max_tokens = default_max_tokens;`，运行 `... --test responses non_stream_full_response_and_three_stop_scenarios` → **0 passed / 1 failed**，`assertion left == right failed: max_output_tokens 原样传上游`（left `4096`，right `42`）；还原后 SHA-256 `6aab41781b2ab67d29062778be8a33d43335fa7ea62158a1753474492d91be2e`（与 `HEAD` 一致）。

3）临时变异验证（拒答状态映射）：将 `gateway/src/responses/mapping.rs` 的 `Some("max_tokens") | Some("refusal") => Mapped::exact(ResponseStatus::Incomplete),` 临时改为只匹配 `max_tokens`，运行同一用例 → **0 passed / 1 failed**，`assertion left == right failed: 拒答不得报 completed`（left `"completed"`，right `"incomplete"`）；还原后 SHA-256 `82752c47f662d67fd3746d9c8b363810d0bf5ff3fca6fde1e724c1dd1779fa1a`（与 `HEAD` 一致），重跑 `--test responses` **21 passed / 0 failed**；`git status --short` 产品源码无改动。

## 人工验收步骤

前提：测试环境已部署待验收 head（`AGW_GATEWAY_BASE`、虚拟 Key 以交付评论为准；密钥只放环境变量，不写入证据或日志）。本条是网关数据面 `/v1/responses` 协议，无管理面页面；可打开 `FM-52`（`node aigateway-admin/scripts/verify-app.mjs --feature FM-52`）辅助观察 Playground，但不作为主证据。准备可控 Anthropic Messages 兼容上游（记录收到的请求体，可分别返回正常 `end_turn`、`max_tokens`、`refusal`）。证据保存到 `aigateway-admin/.local/verify-app/<run-id>/` 或 `manual-292/`（脱敏响应 JSON、上游请求记录、状态码记录）。

1. **AC-1 普通非流式 Responses 文本请求返回合法 response 对象**
   - 操作：向 `$AGW_GATEWAY_BASE/v1/responses` 发送 `POST`（`Authorization: Bearer <虚拟 Key>`、`Content-Type: application/json`），body `{"model":"gpt-5","instructions":"be brief","input":[{"role":"system","content":"rule one"},{"role":"user","content":"你好"}]}`；保存完整响应 JSON、HTTP 状态与上游收到的请求记录。
   - 期望：HTTP 200；响应含 `id`（上游 id 原样）、`object=response`、`created_at`（整数 Unix 秒）、`status=completed`、`model`（上游实际模型）、`output[0]` 为 `message`（`role=assistant`、`content[0].type=output_text`、`text` 等于上游回答、`annotations=[]`）、`usage.input_tokens/output_tokens/total_tokens`、`error=null`、`incomplete_details=null`、`store=false`、`previous_response_id=null` 及回显字段存在；上游 `system` 含 `instructions` 后跟 `rule one`，`messages` 只含 user，缺省 `max_tokens=4096`。
   - 通过标准与证据：`manual-292/ac1-response.json`、`manual-292/ac1-upstream-request.json`、`manual-292/ac1-http.txt`；自动化 AC-1 用例通过。
2. **AC-2 输出上限与结束原因按 Responses 语义映射**
   - 操作：依次发送：①带 `"max_output_tokens":42`、上游返回 `stop_reason=max_tokens`；②上游返回 `stop_reason=refusal`；③上游返回 `stop_reason=end_turn` 对照。每次保存响应 JSON 与上游请求记录。
   - 期望：①上游 `max_tokens=42`，响应 `status=incomplete`、`incomplete_details.reason=max_output_tokens`、`error=null`、输出文本保留；②响应 `status=incomplete`、`incomplete_details.reason=content_filter`、`error=null`、不报 `completed`、输出为空；③`status=completed`、`incomplete_details=null`；三场景均不把不完整响应误报为完成，缺省请求上游 `max_tokens=4096`。
   - 通过标准与证据：`manual-292/ac2-length-response.json`、`manual-292/ac2-length-upstream.json`、`manual-292/ac2-refusal-response.json`、`manual-292/ac2-refusal-upstream.json`、`manual-292/ac2-normal-response.json`；自动化 AC-2 用例通过。
