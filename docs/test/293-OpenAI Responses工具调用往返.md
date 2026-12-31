# #293 OpenAI Responses 入口：工具调用往返测试方案

## 基本信息

- 关联议题：#293（需求，P1，v0.3.0，OpenAI Responses 入口：工具调用往返）
- 分支：`OntologyAgent/issue-293-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-293-design`
- 设计文档：不需要设计（议题正文已写逐条 AC 代码依据与免设计理由）
- 测试范围：覆盖 AC-1 至 AC-2。`POST /v1/responses` 非流式完整工具调用往返：函数工具定义转上游 Anthropic `tools.input_schema`；上游 `tool_use` → 客户端 `function_call` 输出项（`call_id`/`name`/合法 JSON 字符串 `arguments`）；次轮回传 `function_call` 与 `function_call_output` → 上游 `tool_use` 与 `tool_result`（调用编号一致）；最终文本输出项与 `completed` 状态、不再要求调用同一工具；流式工具调用与最终文本往返（事件名按官方 `response.*` 口径断言，当前 main 依赖 #294 修复）；日志不含工具参数/结果正文哨兵。
- 不测范围：内置/服务器工具、自定义工具、多模态工具结果、`previous_response_id` 等扩展；非流式文本与结束原因矩阵（归 #292）；流式事件名修复本身归 #294；不改产品代码。
- 测试框架与模拟(Mock)策略：
  - `gateway/tests/responses.rs` 黑盒集成测试：子进程起网关并加载虚拟密钥；`wiremock` 假上游按上游请求体区分两轮（含 `"type":"tool_result"` 的次轮请求返回最终文本，其余首轮返回 `tool_use`）；抓取客户端两轮响应 JSON 与上游两轮请求体核对字段、调用编号与结果文本。
  - `gateway/tests/responses_stream.rs` 集成测试：`wiremock` 返回两段 SSE（首轮工具参数增量流、次轮文本流），按请求体匹配轮次；断言官方 `response.*` 事件名与 `type` 一致、事件顺序、序号连续、参数拼接与上游请求记录。
  - 日志哨兵：在 `logs_never_contain_secrets_or_request_content` 的请求中放入 `function_call.arguments` 与 `function_call_output.output` 唯一 marker，断言日志不含密钥与这些正文。

## 逐条 AC 覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | `tool_call_roundtrip_completes_with_final_text_answer`（首轮断言）、`tool_definitions_and_tool_use_convert_both_directions`、`stream_tool_roundtrip_uses_official_event_names_and_completes`（首轮流式，待 #294 合入转绿） | 自动化集成测试（`cargo test --locked --manifest-path gateway/Cargo.toml --test responses`、`--test responses_stream`）：断言 200、`object=response`、`status=completed`、`output[0]` 为 `function_call`（`call_id`/`name`/`arguments` 合法 JSON）、上游收到工具定义 `input_schema`；流式断言 `response.output_item.added`、`response.function_call_arguments.delta/done`、`response.output_item.done`、`response.completed` | 非流式实现已存在基线全过；流式官方事件名在当前 main 为 RED（见失败证据 2），#294 合入后转绿 | 见人工验收步骤 1（接口协议，无管理面页面） |
| AC-2 | `tool_call_roundtrip_completes_with_final_text_answer`（次轮断言）、`function_call_and_output_items_become_tool_blocks`、`stream_tool_roundtrip_uses_official_event_names_and_completes`（次轮流式）、`logs_never_contain_secrets_or_request_content`（工具参数/结果哨兵） | 自动化集成测试：次轮回传 `function_call` 与 `function_call_output`，断言最终文本 `message` 输出项、`status=completed`、`error`/`incomplete_details` 为 null、无 `function_call` 输出项；上游收到 `tool_use`（同 `call_id`、同入参）与 `tool_result`（同 `tool_use_id`、结果内容一致）；日志不含工具参数/结果正文 | 非流式实现已存在基线全过；日志哨兵经临时变异验证；流式官方事件名见失败证据 2 | 见人工验收步骤 2（接口协议，无管理面页面） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-293-design`；分支：`OntologyAgent/issue-293-design`；本地提交范围：`7ed2c1a0..HEAD`（只含测试方案与 `gateway/tests/responses.rs`、`gateway/tests/responses_stream.rs` 新增/补充断言，未改产品代码、未推送）。

1）非流式基线（已实现补验收）：命令（仓库根）`CARGO_TARGET_DIR=/tmp/uat293-target cargo test --locked --manifest-path gateway/Cargo.toml --test responses` → **21 passed / 0 failed**，其中 `tool_call_roundtrip_completes_with_final_text_answer` 与补充哨兵后的 `logs_never_contain_secrets_or_request_content` 均 ok。

2）流式官方事件名 RED（依赖 #294 未合入 `main` 7ed2c1a0 的已知缺口，按任务口径先按官方 `response.*` 断言并注明）：

- 命令：`CARGO_TARGET_DIR=/tmp/uat293-target cargo test --locked --manifest-path gateway/Cargo.toml --test responses_stream` → **8 passed / 1 failed**。
- 失败用例 `stream_tool_roundtrip_uses_official_event_names_and_completes`：首轮工具流事件序列实际为 `response.created, response.in_progress, output_item.added, function_call_arguments.delta ×2, function_call_arguments.done, output_item.done, response.completed`（短名），期望为 `response.created, response.in_progress, response.output_item.added, response.function_call_arguments.delta ×2, response.function_call_arguments.done, response.output_item.done, response.completed`。事件其余内容（`call_id`、参数拼接、`response.completed`）与 #294 设计一致；#294 将 12 个短名常量改为官方前缀后本用例按官方名通过。其余 8 个既有流式用例按当前短名实现通过。

3）临时变异验证（非流式往返与日志哨兵）：

- 往返：将 `gateway/src/responses/convert.rs` 的 `tool_result_block` 内容临时改为 `Value::String(String::new())`，运行 `... --test responses tool_call_roundtrip_completes_with_final_text_answer` → **0 passed / 1 failed**，`assertion left == right failed`（left `""`，right `"晴 25 度"`）；还原后 SHA-256 `6aab41781b2ab67d29062778be8a33d43335fa7ea62158a1753474492d91be2e`（与 `HEAD` 一致）。
- 日志哨兵：在 `tool_use_block` 与 `tool_result_block` 临时插入 `eprintln!` 打印 `arguments` 与 `output`，运行 `... --test responses logs_never_contain_secrets_or_request_content` → **0 passed / 1 failed**，`工具参数正文不许进日志：... arg-<随机哨兵>`；还原后重跑 `--test responses` **21 passed / 0 failed**，`git status --short` 产品源码无改动。

## 人工验收步骤

前提：测试环境已部署待验收 head（`AGW_GATEWAY_BASE`、虚拟 Key 以交付评论为准；密钥只放环境变量，不写入证据或日志）。本条是网关数据面 `/v1/responses` 协议，无管理面页面；可打开 `FM-52`（`node aigateway-admin/scripts/verify-app.mjs --feature FM-52`）辅助观察 Playground，但不作为主证据。准备可控 Anthropic Messages 兼容上游（记录收到的请求体，首轮返回 `tool_use`、次轮返回文本；流式按 #294 修复后事件名核对）。证据保存到 `aigateway-admin/.local/verify-app/<run-id>/` 或 `manual-293/`（脱敏响应 JSON、SSE 原文、上游请求记录）。

1. **AC-1 模型发起函数工具调用时客户端收到标准 function_call 输出项**
   - 操作：向 `$AGW_GATEWAY_BASE/v1/responses` 发送 `POST`（`Authorization: Bearer <虚拟 Key>`），body 含 `model`、`input:"北京天气"`、`tools:[{"type":"function","name":"get_weather","description":"查天气","parameters":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}]`；保存响应 JSON、HTTP 状态与上游收到的 Anthropic 请求记录。
   - 期望：HTTP 200；响应 `object=response`、`status=completed`、`error=null`、`incomplete_details=null`；`output[0].type=function_call`、`id`/`call_id` 与上游 `tool_use.id` 一致、`name=get_weather`、`arguments` 为字符串且 JSON 解析等于上游入参；上游 `tools[0].name/description/input_schema` 正确转换。
   - 通过标准与证据：`manual-293/ac1-response.json`、`manual-293/ac1-upstream-request.json`；自动化非流式 AC-1 用例通过（流式按 #294 修复后核对官方事件名）。
2. **AC-2 function_call 与 function_call_output 回传后完成最终回答**
   - 操作：把第一轮 `function_call` 输出项（保留 `call_id`/`name`/`arguments`）与 `{"type":"function_call_output","call_id":"<同一调用编号>","output":"晴 25 度"}` 作为 `input` 数组连同工具定义再次 `POST`；保存响应 JSON 与上游请求记录。
   - 期望：HTTP 200；响应 `object=response`、`status=completed`、`error`/`incomplete_details` 为 null；`output` 为文本 `message` 项（`output_text` 文本等于次轮上游回答），不含 `function_call` 项；上游 `messages` 含 `tool_use`（同 `call_id` 与入参）与 `tool_result`（`tool_use_id` 同编号、内容为工具结果）；日志不含参数/结果正文。
   - 通过标准与证据：`manual-293/ac2-response.json`、`manual-293/ac2-upstream-request.json`、`manual-293/ac2-log-redacted.log`；自动化 AC-2 用例通过。
