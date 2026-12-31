# #288 OpenAI Chat 入口：工具调用往返测试方案

## 基本信息

- 关联议题：#288（需求，P1，v0.3.0，OpenAI Chat 入口：工具调用往返）
- 分支：`OntologyAgent/issue-288-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-288-design`
- 设计文档：不需要设计（议题正文已写逐条 AC 代码依据与免设计理由）
- 测试范围：覆盖 AC-1 至 AC-2。`POST /v1/chat/completions` 非流式两轮完整工具调用往返：函数 `tools` 定义转换为上游 Anthropic `tools.input_schema`；上游 `tool_use` 转换为客户端 `chat.completion` 的 `tool_calls`（调用编号、`type: function`、函数名、字符串化 JSON 参数）与 `finish_reason: tool_calls`；次轮回传 assistant `tool_calls` 与 `role: "tool"` 转为上游 `tool_use` 与 `tool_result`（调用编号一致）；最终文本回答、`finish_reason: stop`、不再带 `tool_calls`。
- 不测范围：流式工具增量（归 #289）；并行工具、内置/服务器工具、旧 `function` 角色、structured outputs、真实公网上游；不改产品代码。
- 测试框架与模拟(Mock)策略：
  - `gateway/tests/chat.rs` 黑盒集成测试：以子进程起网关并加载虚拟密钥；`wiremock` 假上游按上游请求体区分两轮（含 `"type":"tool_result"` 的次轮请求返回最终文本，其余首轮请求返回 `tool_use`）；抓取客户端两轮响应 JSON 与上游两轮请求体，核对字段形状、工具定义转换、工具结果映射与调用编号一致性。

## 逐条 AC 覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | `tool_call_roundtrip_completes_with_final_text_answer`（首轮断言）、`tool_call_roundtrip_converts_both_directions`（既有回归） | 自动化集成测试（`cargo test --locked --manifest-path gateway/Cargo.toml --test chat`）：假上游返回 `tool_use`，断言 200、`chat.completion` 形状、`tool_calls` 调入编号/类型/函数名/合法 JSON 参数、`finish_reason: tool_calls`、上游收到 `tools[0].description` 与 `input_schema` | 实现已存在，基线全过；见失败证据 1）、2） | 见人工验收步骤 1（接口协议，无管理面页面） |
| AC-2 | `tool_call_roundtrip_completes_with_final_text_answer`（次轮断言）、`tool_call_roundtrip_converts_both_directions`（既有回归） | 自动化集成测试：次轮回传 assistant `tool_calls` 与 `role: "tool"`，断言 200、最终 assistant 文本、`finish_reason: stop`、无 `tool_calls` 字段；上游收到 `tool_use`（同调用编号、同参数对象）与 `tool_result`（`tool_use_id` 同编号、结果内容一致） | 实现已存在，基线全过；见失败证据 1）、2） | 见人工验收步骤 2（接口协议，无管理面页面） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-288-design`；分支：`OntologyAgent/issue-288-design`；本地提交范围：`7ed2c1a0..HEAD`（只含测试方案与 `gateway/tests/chat.rs` 新增用例，未改产品代码、未推送）。

1）基线（已实现补验收，无 RED 失败；新增用例实现前即通过）：

- 命令（仓库根）：`CARGO_TARGET_DIR=/tmp/uat288-target cargo test --locked --manifest-path gateway/Cargo.toml --test chat`。
- 结果：**16 passed / 0 failed**，其中 `tool_call_roundtrip_completes_with_final_text_answer` 与 `tool_call_roundtrip_converts_both_directions` 均 ok。首次全量编译耗时约 22 分钟（机器并发编译负载高），增量复跑约 2 秒。

2）临时变异验证（破坏实现后还原，证明新增断言能捕获契约破坏）：

- 变异：将 `gateway/src/chat/response.rs` 的 `serde_json::to_string(input).unwrap_or_else(|_| "{}".to_string())` 临时改为 `"{}".to_string()`。
- 命令：`CARGO_TARGET_DIR=/tmp/uat288-target cargo test --locked --manifest-path gateway/Cargo.toml --test chat tool_call_roundtrip_completes_with_final_text_answer` → **0 passed / 1 failed**，`assertion left == right failed: 工具参数与上游意图一致且不丢失`（left `{}`，right `{"city":"Beijing"}`）。
- 还原后：`gateway/src/chat/response.rs` SHA-256 `d550832e8fd5f4b6c67bdb649b91b159543d82a1e48bda24cbb57be3a742dd83`（与 `HEAD` 一致），重跑 `--test chat` **16 passed / 0 failed**；`git status --short` 产品源码无改动。

## 人工验收步骤

前提：测试环境已部署待验收 head（`AGW_GATEWAY_BASE` 与虚拟 Key 位置以交付评论为准；虚拟 Key 只放环境变量，不写入证据或日志）。本条是网关数据面 `/v1/chat/completions` 协议，无管理面页面；可打开 `FM-52`（`node aigateway-admin/scripts/verify-app.mjs --feature FM-52`）辅助观察 Playground 页面，但不作为协议主证据。准备可控 Anthropic Messages 兼容上游（记录收到的请求体，首轮返回 `tool_use`、次轮返回文本）。证据保存到 `aigateway-admin/.local/verify-app/<run-id>/` 或 `manual-288/`（脱敏响应 JSON、上游请求记录、状态码记录）。

1. **AC-1 模型发起函数工具调用时客户端收到标准 tool_calls**
   - 操作：向 `$AGW_GATEWAY_BASE/v1/chat/completions` 发送 `POST`，请求头 `Authorization: Bearer <虚拟 Key>`、`Content-Type: application/json`，body 含 `model`、`messages:[{"role":"user","content":"北京天气"}]` 与 `tools:[{"type":"function","function":{"name":"get_weather","description":"查天气","parameters":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}}]`；保存响应 JSON、HTTP 状态与上游收到的 Anthropic 请求记录。
   - 期望：HTTP 200；响应 `object=chat.completion`，`choices[0].message.role=assistant`，`content=null`，`finish_reason=tool_calls`，`tool_calls[0].id` 与上游 `tool_use.id` 一致、`type=function`、`function.name=get_weather`、`function.arguments` 是字符串且 JSON 解析后等于上游入参；上游 `tools[0].name/description` 与 `input_schema.type=object`、`properties.city.type=string` 存在。
   - 通过标准与证据：`manual-288/ac1-response.json`、`manual-288/ac1-upstream-request.json`、`manual-288/ac1-http.txt`；自动化 AC-1 用例通过。
2. **AC-2 工具结果回传后完成往返并返回最终文本**
   - 操作：把第一轮的 assistant `tool_calls` 消息与原调用编号回传，追加 `{"role":"tool","tool_call_id":"<同一调用编号>","content":"晴 25 度"}` 以及相同 `tools`，再次 `POST`；保存响应 JSON 与上游请求记录。
   - 期望：HTTP 200；响应 `object=chat.completion`，`choices[0].message.role=assistant`、`content` 等于次轮上游最终文本、`finish_reason=stop`、`message` 无 `tool_calls` 字段；上游收到 assistant `tool_use`（`id` 为同一调用编号、`name=get_weather`、`input` 为原参数对象）与 `tool_result`（`tool_use_id` 为同一调用编号、`content` 为工具结果）。
   - 通过标准与证据：`manual-288/ac2-response.json`、`manual-288/ac2-upstream-request.json`；自动化 AC-2 用例通过。
