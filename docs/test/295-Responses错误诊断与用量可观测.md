# #295 OpenAI Responses 入口：错误、诊断与用量可观测测试方案

## 基本信息

- 关联议题：#295（需求，P1，v0.3.0，OpenAI Responses 入口：错误、诊断与用量可观测）
- 分支：`OntologyAgent/issue-295-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-295-design`
- 设计文档：不需要设计（理由与逐条代码依据见议题正文；已实现补验收）
- 测试范围：覆盖 AC-1 至 AC-2。`POST /v1/responses`：上游错误保留状态码、`message` 原文、`error.type` 映射与上游 `error.code`，URL（含凭据/查询哨兵）遮蔽；网关 401/413/502/503 OpenAI 错误信封；400 拒绝清单逐条返回结构性 `error.param`（整请求级问题为 `null`）且不泄露客户端字段名；未知顶层字段忽略并记 `unknown_parameter` 诊断、忽略字段逐项记诊断、不崩溃；响应与日志不含密钥/令牌/请求正文/哨兵值；Responses 诊断行只含 `code`/`path`/两端格式名/`message`，不携带 `request_id`；虚拟密钥模式下成功（非流式与流式）及失败请求（上游 400/429/500、网关 502/503）各落一条用量事件，字段口径与 Chat 入口一致；静态令牌模式成功与失败均不产出用量事件。
- 不测范围：不测 Responses 文本/工具转换正确性（归 #292/#293）与流式事件载荷/序号/失败收尾（归 #294）；不改产品代码、错误信封形状、诊断字段或用量事件字段；不覆盖后台模式、内置工具、多模态等未实现扩展。
- 测试框架与模拟(Mock)策略：
  - `gateway/tests/responses_observability.rs`：Rust 黑盒集成测试，`common` 夹具起真实网关子进程 + `wiremock` 假上游；虚拟密钥库（`spawn_chat_gateway`）产出 UsageFact，静态令牌模式（`spawn_gateway`）验证零事件；哨兵字符串放入未知字段名/值、忽略字段值、请求正文、URL 凭据与非法请求值做零泄露断言；日志从子进程输出文件回读解析转换诊断、观测行与用量事件。
  - 流式成功用例按官方 `response.*` 事件名与 `type` 断言（#294 修复口径）：#294 未合入 main 前当前实现部分事件仍为省略 `response.` 的短名，该例预期失败并备注；其余用例实现已满足。
  - 独立构建目录 `CARGO_TARGET_DIR=/tmp/uat295-target`，不改共享 Rust 构建产物；不写实现、设计与 AC。

## 逐条 AC 覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | `upstream_error_preserves_code_and_masks_url_credentials`、`upstream_unmapped_error_type_keeps_code_and_emits_diagnostic`、`rejection_list_returns_structural_param_for_every_entry`、`diagnostics_never_leak_client_sentinels_or_request_id`，既有 `upstream_error_envelopes_keep_status_and_message_and_mask_urls`、`gateway_rejections_401_and_413_use_openai_error_envelope`、`gateway_rejections_502_and_503_use_openai_error_envelope`、`unknown_top_level_field_is_ignored_with_diagnostic`、`ignored_fields_each_produce_a_diagnostic`、`logs_never_contain_secrets_or_request_content` | 自动化集成测试（`cargo test --locked --manifest-path gateway/Cargo.toml --test responses_observability --test responses`）：上游 429 带 `code` 与 URL 凭据/查询哨兵，断言状态码、OpenAI 信封、`error.type`、`error.code` 保留、`message` 原文保留、URL 遮蔽、响应/日志无哨兵与凭据；未知上游类型回退 `api_error` 且保留 `code` 并记 `unmapped_error_type`；26 条 400 拒绝例逐条断言 `invalid_request_error`、`error.param` 为结构性路径或 `null`、特定诊断码与不编造 `code`、不接触上游；未知/忽略字段请求 200 并记多项诊断，校验诊断字段集合固定、两端格式名 `openai.responses → anthropic.messages`、不含 `request_id`；200/400 响应与日志无哨兵/字段名/密钥 | 实现已存在，非流式基线全过；流式事件名预期失败见失败证据；变异验证见失败证据 | 见人工验收步骤 1（接口协议，无管理面页面；`FM-52` 仅辅助观察） |
| AC-2 | `upstream_error_paths_emit_usage_fact_consistent_with_chat_entry`、`gateway_502_and_503_emit_usage_fact_with_null_provider`、`static_token_mode_emits_no_usage_fact_on_success_or_failure`、`stream_success_emits_usage_fact_and_official_response_event_names`，既有 `usage_fact_records_provider_model_tokens_and_status`、`static_token_mode_emits_no_usage_fact`（`responses.rs`）与 `upstream_error_statuses_emit_fact_with_final_status`、`unreachable_upstream_emits_502_fact_with_null_provider`（`usage.rs`） | 自动化集成测试：上游 400/429/500 下同网关同模型分别请求 `/v1/chat/completions` 与 `/v1/responses`，各落一条 UsageFact，断言 `status_code` 为最终状态码、`model` 取请求模型、`provider` 为上游主机名、`usage_state=not_captured`、token 三字段为 `null`，并逐字段对比两入口口径一致；网关 502/503 各落一条事件且 `provider=null`；静态令牌模式成功与失败均零 UsageFact、各有一条观测行；流式成功落一条 `captured` 事件（`tokens_in=10/tokens_out=7`、`model=claude-x`、`provider=127.0.0.1`、`status_code=200`、观测 `stream=true`），同时断言全部事件名与 `data.type` 为官方 `response.*` 前缀、序号 1 起连续、`[DONE]` 收尾 | 实现已存在，非流式基线全过；流式官方事件名断言预期失败（#294 未合入 main），见失败证据；变异验证见失败证据 | 见人工验收步骤 2（含流式事件名与用量事件核对） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-295-design`；分支：`OntologyAgent/issue-295-design`；本地提交范围：`7ed2c1a0..HEAD`（只含测试方案与 `gateway/tests/responses_observability.rs`，未改产品代码、未推送）。

1）基线（已实现补验收，非流式全过；流式官方事件名断言预期失败）：

- 命令（仓库根）：`CARGO_TARGET_DIR=/tmp/uat295-target CARGO_PROFILE_DEV_DEBUG=0 CARGO_PROFILE_TEST_DEBUG=0 CARGO_INCREMENTAL=0 cargo test --locked --manifest-path gateway/Cargo.toml --test responses_observability`。
- 结果：**7 passed / 1 failed**（`/tmp/uat295-test2.log`）。通过：`upstream_error_preserves_code_and_masks_url_credentials`、`upstream_unmapped_error_type_keeps_code_and_emits_diagnostic`、`rejection_list_returns_structural_param_for_every_entry`、`diagnostics_never_leak_client_sentinels_or_request_id`、`upstream_error_paths_emit_usage_fact_consistent_with_chat_entry`、`gateway_502_and_503_emit_usage_fact_with_null_provider`、`static_token_mode_emits_no_usage_fact_on_success_or_failure`。
- 预期失败：`stream_success_emits_usage_fact_and_official_response_event_names` 在官方前缀断言失败：`事件名必须带官方 response. 前缀（#294 修复范围）：output_item.added`（`/tmp/uat295-test2.log`）。按任务口径流式事件名采用官方 `response.*` 前缀；#294（`OntologyAgent/issue-294-design`，未合入 main）修复实现合入后该用例应转绿，其余断言（用量事件、序号、文本拼接、`[DONE]`）不变。

2）临时变异验证（每次变异后运行对应用例确认失败，再还原原文件并核对 SHA-256 指纹；基线恢复后产品源码无改动）：

- m1 上游错误码保留：临时将 `gateway/src/wire/error.rs` 的 `error.code = upstream.code.clone();` 改为 `error.code = None;` → `upstream_error_preserves_code_and_masks_url_credentials` 失败：`assertion left == right failed: 上游 error.code 原样保留`，`left: Null right: String("rate_limit_exceeded")`（`/tmp/uat295-mut1.log`）。还原后 `wire/error.rs` SHA-256 `46181bb2f22df22873f3ac45d816e51366ea46d8912216f88f9f0e945e10524f`。
- m2 400 结构性 `param`：临时将 `gateway/src/responses/mod.rs` 的 `invalid_request_param` 分支 `other => Some(other.to_string()),` 改为 `_other => None,` → `rejection_list_returns_structural_param_for_every_entry` 失败：`body={"input":"hi"} 应有结构性 param`，`left: Null right: String("model")`（`/tmp/uat295-mut2.log`）。还原后 `responses/mod.rs` SHA-256 `503174e341dc01161caba8cf8ce8cb274d39fe763e0a0426c5b7e719c80d23de`。
- m3 未知字段名零泄露：临时将 `gateway/src/responses/request.rs` 未知字段诊断路径从固定 `"body"` 改为 `field.clone()` → `diagnostics_never_leak_client_sentinels_or_request_id` 失败：`未知字段路径固定 body: ["SENTINEL-295-FIELD-…", "reasoning", …]`（`/tmp/uat295-mut3.log`）。还原后 `responses/request.rs` SHA-256 `97874d96cadad6c8e626cea6aa6a3a35f17674d5db292d643222d534331aaa73`。
- m4 失败路径用量事件：临时将 `gateway/src/pipeline/mod.rs` 的 `settle` 改为仅在 `status < 400` 时调用 `u.finish` → `upstream_error_paths_emit_usage_fact_consistent_with_chat_entry` 失败：`两个入口各一条 UsageFact: []`，`left: 0 right: 2`（`/tmp/uat295-mut4.log`）。还原后 `pipeline/mod.rs` SHA-256 `a6cb9a5d75b8a8f8b9077e80b4ad721134f9b2ac0ae3bb21d5aa452230bac964`。
- m5 诊断不携带 `request_id`：临时在 `gateway/src/wire/diagnostics.rs` 的 `emit_with_formats` 三个日志分支加入 `request_id = "mut-295-request-id"` 字段 → `diagnostics_never_leak_client_sentinels_or_request_id` 失败：诊断字段集合不等于允许集合（多出 `request_id`）（`/tmp/uat295-mut5.log`）。还原后 `wire/diagnostics.rs` SHA-256 `044a60141ef9aa8a6e7ccaa74d2b6bc119b4b74879ec1c584223d68ac350ec39`。
- m6 URL 遮蔽与凭据哨兵：临时让 `gateway/src/wire/util.rs` 的 `mask_upstream_urls` 直接返回 `(message.to_string(), false)` → `upstream_error_preserves_code_and_masks_url_credentials` 失败：响应 `message` 原样出现 `https://user:pass@api.example.com/v1/messages?key=SENTINEL-295-URL-…`（`/tmp/uat295-mut6.log`）。还原后 `wire/util.rs` SHA-256 `80b2c3aaad64c20452df94edef4d0ae548a98780d7a6902b12b45993d7cd1301`。

## 人工验收步骤

前提：测试环境已按交付评论部署待验收 head（`AGW_GATEWAY_BASE`、验收账号与虚拟 Key 位置以交付评论为准；口令/虚拟 Key 明文只放环境变量，不写入证据或日志）。本条是网关数据面 `/v1/responses` 协议，无管理面页面；如需观察管理面调试页可打开 `FM-52`（`node aigateway-admin/scripts/verify-app.mjs --feature FM-52`，仅页面加载辅助，不作为协议主证据）。准备可控 Anthropic Messages 兼容假上游（按场景返回错误状态/错误体与 SSE 流，并记录收到的请求）。证据保存到 `aigateway-admin/.local/verify-app/<run-id>/` 或 `manual-295/`（脱敏响应 JSON、上游错误记录、脱敏诊断日志摘录、用量事件记录；哨兵值实际用于检查后不写入证据）。

1. **AC-1 错误信封、非法字段诊断与脱敏**
   - 操作：向 `$AGW_GATEWAY_BASE/v1/responses` 依次发送：①上游 400/401/429/500 错误（其中一例含 `error.code` 与 URL 凭据哨兵）及网关拒绝 401/413/502/503 场景；②含未知顶层字段、忽略字段（`metadata`/`store`/`include`/`prompt_cache_key` 等）、非法字段（如非法 `tool_choice`、缺必填字段、`previous_response_id`）的请求；保存各状态码、响应 JSON、上游错误记录、脱敏日志摘录与自动化结果。
   - 期望：失败场景返回 OpenAI 错误信封（`message`/`type`/`param`/`code`），上游状态码保留、`error.type` 走映射、上游 `error.code` 保留、消息原文保留且 URL 被遮蔽为 `[redacted-url]`；400 的 `error.param` 为结构性字段路径（如 `previous_response_id`、`tools[0].type`、`input[0].role`），整请求级问题为 `null`，不把客户端字段名原样当作结构错误；未知/忽略字段按既有策略忽略并留诊断、不崩溃；响应与日志不含密钥、令牌、请求正文、URL 凭据与哨兵；诊断日志行只有 `code`/`path`/`source_format`/`target_format`/`message`，不携带 `request_id`。
   - 通过标准与证据：`manual-295/ac1-errors.txt`（各场景状态码与响应 JSON）、`manual-295/ac1-diagnostics.jsonl`（脱敏诊断行）、`manual-295/ac1-check.md`（逐项错误形状/param/脱敏核对）；自动化 AC-1 用例通过。
2. **AC-2 用量事件口径、静态令牌零事件与流式事件名**
   - 操作：虚拟密钥模式下分别完成成功（非流式、流式）与失败（上游 4xx/5xx、网关 502/503）Responses 请求；静态令牌模式下完成成功与失败请求；查询用量事件接口/网关结构化事件日志；保存用量事件、观测行与脱敏日志摘录。流式请求核对官方 `response.*` 事件名（#294 合入后应有前缀）。
   - 期望：虚拟密钥模式每次成功与失败请求恰落一条用量事件：成功为 `usage_state=captured` 且 tokens 与上游一致，失败为 `usage_state=not_captured`、tokens 为 `null`；字段 `provider`/`model`/`status_code`/`usage_state`/tokens 口径与 Anthropic Messages、OpenAI Chat 两条链路口径一致（无 Served attempt 时 `provider=null`）；静态令牌模式不产生用量事件但仍有一条请求观测行；用量事件与日志不含密钥、正文等敏感内容；流式成功事件名与 `data.type` 均为官方 `response.*`、序号 1 起连续、以 `response.completed` 与 `[DONE]` 收尾。
   - 通过标准与证据：`manual-295/ac2-usage-facts.json`、`manual-295/ac2-observations.jsonl`、`manual-295/ac2-stream-sse.txt`（脱敏）、`manual-295/ac2-check.md`；自动化 AC-2 用例通过（流式用例在 #294 合入后转绿；#294 未合入前记录预期失败）。
