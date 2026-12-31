# #297 Anthropic Messages 直通：配置现成客户端并完成原生文本调用测试方案

## 基本信息

- 关联议题：#297（需求，P1，v0.3.0，Anthropic Messages 直通：配置现成客户端并完成原生文本调用）
- 分支：`OntologyAgent/issue-297-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-297-design`
- 设计文档：不需要设计（理由与逐条代码依据见议题正文；已实现补验收）
- 测试范围：覆盖 AC-1 至 AC-2。`POST /v1/messages` 选到原生 `anthropic_messages` 上游时：以现成 Anthropic 客户端方式（`x-api-key`/`anthropic-version`）完成非流式文本调用，断言响应保持完整原生 Messages 形状（编号、类型、角色、文本内容块、结束原因与用量）且响应字节与上游一致、上游收到的 `model`/`max_tokens`/`system`/`messages` 与客户端发送逐字节一致；缺少必填字段的非法请求原样转发，上游原生 Anthropic 错误状态与错误体逐字节透传（不要求网关改写原生错误体）；缺失/无效访问令牌返回 401 固定 Anthropic 错误信封、不读 body、不接触上游，合法请求不受影响，响应与日志无令牌/密钥/请求正文泄露。
- 不测范围：不测流式与工具调用（归 #298）、错误调试（归 #299）；不测协议转换路径；不覆盖 server tools、thinking、PDF/图像、cache_control、批处理等未实现扩展；不改产品代码。
- 测试框架与模拟(Mock)策略：
  - `gateway/tests/messages_native_text.rs`：Rust 黑盒集成测试，`common` 夹具起真实网关子进程 + `wiremock` 可控假上游；AC-1 用虚拟密钥库（`spawn_chat_gateway`），AC-2 非法请求用虚拟密钥、鉴权用例用静态访问令牌（`spawn_gateway`）；假上游记录收到的请求字节与请求头，客户端断言响应完整字节/JSON、上游错误体原样透传与日志脱敏；哨兵字符串放入请求正文与无效令牌做零泄露断言。
  - 独立构建目录 `CARGO_TARGET_DIR=/tmp/uat297-target`，不改共享 Rust 构建产物；不写实现、设计与 AC。

## 逐条 AC 覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | `native_non_stream_text_returns_full_native_response_and_forwards_request_unchanged` | 自动化集成测试（真实网关 → 原生 Anthropic Messages 假上游；虚拟密钥）：客户端经 `x-api-key` + `anthropic-version` 发送含 `model`/`max_tokens`/`system`/`messages` 的非紧凑请求；断言 200、响应与上游原生 Messages 响应逐字节一致、`id`/`type`/`role`/`model`/`content[0].type=text`/`text`/`stop_reason`/`usage` 完整、上游收到请求字段与客户端发送一致且请求体逐字节一致、上游协议头保留、客户端凭据剥离、用量事件字段正确 | 实现已存在，基线全过；见失败证据（变异验证） | 见人工验收步骤 1（接口协议，无管理面页面；`FM-52` 仅辅助观察） |
| AC-2 | `native_missing_required_field_forwards_unchanged_and_passes_upstream_error_through`、`native_unauthorized_requests_keep_anthropic_envelope_and_do_not_touch_upstream` | 自动化集成测试（真实网关 → 原生 Anthropic Messages 假上游）：①缺 `messages`/`max_tokens` 的非法请求原样转发给上游，上游返回 400 原生 Anthropic 错误体，客户端收到与上游逐字节一致的 400 错误体（不套 OpenAI 信封、不追加字段、不改写）；②缺失令牌与无效令牌返回 401 固定 Anthropic 错误信封 `{"type":"error","error":{"type":"authentication_error","message":"invalid gateway token"}}`、带 `x-request-id`、上游零请求、不回显令牌；③合法请求随后返回 200 不受影响；响应与日志不含令牌/上游凭证/请求哨兵 | 实现已存在，基线全过；见失败证据（变异验证） | 见人工验收步骤 2（含未授权/非法请求与脱敏日志摘要） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-297-design`；分支：`OntologyAgent/issue-297-design`；本地提交范围：`7ed2c1a0..HEAD`（只含测试方案与 `gateway/tests/messages_native_text.rs`，未改产品代码、未推送）。

1）基线（已实现补验收，无 RED；新增断言通过）：

- 命令（仓库根）：`CARGO_TARGET_DIR=/tmp/uat297-target CARGO_PROFILE_DEV_DEBUG=0 CARGO_PROFILE_TEST_DEBUG=0 CARGO_INCREMENTAL=0 cargo test --locked --manifest-path gateway/Cargo.toml --test messages_native_text`。
- 结果：**3 passed / 0 failed**（`/tmp/uat297-test2.log`）：`native_non_stream_text_returns_full_native_response_and_forwards_request_unchanged`、`native_missing_required_field_forwards_unchanged_and_passes_upstream_error_through`、`native_unauthorized_requests_keep_anthropic_envelope_and_do_not_touch_upstream`。

2）临时变异验证（每次变异后运行对应用例确认失败，再还原原文件并核对 SHA-256 指纹；恢复后产品源码无改动）：

- m1 请求体原样透传：临时将 `gateway/src/messages.rs` 原生分支的 `decoded.clone()` 改为紧凑重序列化 → `native_non_stream_text_returns_full_native_response_and_forwards_request_unchanged` 失败：`请求体逐字节透传`（上游收到紧凑 JSON 字节而非客户端原始非紧凑字节；`/tmp/uat297-mut1.log`）。还原后 `messages.rs` SHA-256 `ddf4386309b16f2f9df60bded65b18d0450225c04fffbdb4b4383b5ba478beba`。
- m2 原生上游错误体原样透传：临时在 `gateway/src/forward.rs` 非流式响应体末尾追加空格 → `native_missing_required_field_forwards_unchanged_and_passes_upstream_error_through` 失败：`原生上游错误体必须原样透传，不要求改写`（`/tmp/uat297-mut2.log`）。还原后 `forward.rs` SHA-256 `296d05d51d8311644b7e2eb5346311868922fcbb7d5bb2614f52e69613b97813`。
- m3 401 Anthropic 错误信封：临时将 `gateway/src/auth.rs` 的 `AUTH_ERROR_BODY` 文案 `invalid gateway token` 改为 `invalid gateway token MUT` → `native_unauthorized_requests_keep_anthropic_envelope_and_do_not_touch_upstream` 失败：`缺失令牌返回固定 Anthropic 错误信封`，`left` 含 `MUT`、`right` 为固定信封（`/tmp/uat297-mut3.log`）。还原后 `auth.rs` SHA-256 `4b5bc65dd8d484bbd303a4ebe7d2f27dd290e179d64ca0500253d3d3d114edd2`。

## 人工验收步骤

前提：测试环境已按交付评论部署待验收 head（`AGW_GATEWAY_BASE`、验收账号与虚拟 Key 位置以交付评论为准；口令/虚拟 Key 明文只放环境变量，不写入证据或日志）。本条是网关数据面 `POST /v1/messages` 原生直通协议，无管理面页面；如需观察管理面调试页可打开 `FM-52`（`node aigateway-admin/scripts/verify-app.mjs --feature FM-52`，仅页面加载辅助，不作为协议主证据）。准备可控 Anthropic Messages 兼容假上游，记录收到的请求体与请求头并返回固定原生 Messages 响应/错误体。证据保存到 `aigateway-admin/.local/verify-app/<run-id>/` 或 `manual-297/`（脱敏响应 JSON、上游请求记录、命令输出、日志摘要；令牌与正文哨兵不写入证据）。

1. **AC-1 现成 Anthropic 客户端完成原生非流式文本调用**
   - 操作：向 `$AGW_GATEWAY_BASE/v1/messages` 发送 `POST`，请求头 `x-api-key: <测试虚拟 Key>`、`anthropic-version: 2023-06-01`、`Content-Type: application/json`，body 含 `{"model":"<测试模型>","max_tokens":512,"system":"你是助手","messages":[{"role":"user","content":"你好"}]}`（不带 `stream`）；保存客户端响应完整 JSON、HTTP 状态与上游收到的请求记录。
   - 期望：HTTP 200；响应 `type=message`、`role=assistant`、`content[0].type=text` 且文本与上游一致、`stop_reason=end_turn`、`usage.input_tokens/output_tokens` 与上游一致，响应与上游原生响应逐字节一致；上游收到的 `model`、`max_tokens`、`system`、`messages` 与客户端发送一致且请求体逐字节一致，`x-api-key` 为网关上游密钥、客户端 `authorization` 被剥离、`anthropic-version` 保留；客户端无需改动即可读取回答。
   - 通过标准与证据：`manual-297/ac1-response.json`、`manual-297/ac1-upstream-request.json`、`manual-297/ac1-http.txt`；自动化 AC-1 用例通过。
2. **AC-2 鉴权与非法请求保持原生协议形状且无泄露**
   - 操作：①不带鉴权头与带无效令牌分别向 `$AGW_GATEWAY_BASE/v1/messages` 发送合法请求；②带合法令牌发送缺少必填字段的请求 `{"model":"<测试模型>","client_sentinel":"SENTINEL-297"}`，假上游返回 400 原生 Anthropic 错误体 `{"type":"error","error":{"type":"invalid_request_error","message":"messages: Field required"}}`；③再发送一条合法请求；保存各状态码、响应 JSON、上游请求记录与网关脱敏日志摘要。
   - 期望：①均返回 401、固定 Anthropic 错误信封 `{"type":"error","error":{"type":"authentication_error","message":"invalid gateway token"}}`、带 `x-request-id`、上游零请求且响应/日志不回显令牌；②请求原样转发到上游（网关不预拒绝、不改写），客户端收到与上游逐字节一致的 400 原生错误体（不改写为 OpenAI 信封、不追加字段）；③合法请求返回 200；日志与响应均不含网关令牌、上游凭证、无效令牌与请求正文哨兵。
   - 通过标准与证据：`manual-297/ac2-unauthorized.json`、`manual-297/ac2-invalid-upstream.json`、`manual-297/ac2-upstream-request.json`、`manual-297/ac2-log-excerpt.txt`（脱敏）；自动化 AC-2 用例通过。
