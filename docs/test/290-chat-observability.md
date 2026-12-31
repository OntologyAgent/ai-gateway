# #290 OpenAI Chat 入口错误、诊断与用量可观测测试方案

## 基本信息

- 关联议题：#290（需求，P1，v0.3.0）
- 分支：`OntologyAgent/issue-290-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-290-design`
- 设计文档：`docs/design/290-OpenAI-Chat入口错误诊断与用量可观测.md`（设计提交 `22d4187f`）
- 测试范围：覆盖 AC-1 至 AC-3。AC-1 覆盖上游错误矩阵（400/401/403/404/429/500/529、未知类型、URL 遮蔽、`code` 保留）与网关拒绝（401、400 五类、404 模型不可见、429 配额、502、503；413 复用既有回归用例）的状态码、OpenAI 错误信封、`x-request-id` 与零泄露；AC-2 覆盖 Chat 入口非流式与流式全部诊断落盘点带 `request_id`（与响应头、请求观测、用量事件同值）、query 丢弃、稳定转换/参数别名/忽略字段、响应侧与流内错误、校验拒绝 `request_rejected`（路径 `model`/`messages`/`n`/`tool_choice`/`body`）与转换阶段拒绝（`tool_arguments_invalid`、`tool_call_id_missing`、`tool_choice_requires_tools`）、客户端不暴露诊断细节、零泄露，以及零泄露边界按入口区分字段集合（Responses、Messages、链式两段仍不带 `request_id`）；AC-3 覆盖虚拟密钥模式成功、上游 500、502 不可达、503 熔断、流式失败与 `/v1/messages` 直通口径一致，静态令牌模式零用量事件但有观测行，日志与事件无密钥/正文标记。
- 不测范围：不改 Anthropic Messages 直通错误信封与用量字段（仅 AC-3 做口径对照）；不测管理面页面、MCP 桥接内部与官方未实现的 Chat 字段；不新增 413 场景（由既有 `gateway/tests/chat.rs::gateway_rejections_401_and_413_use_openai_error_envelope` 守回归）。
- 测试框架与模拟(Mock)策略：
  - `gateway/tests/chat_observability.rs`：子进程黑盒网关 + `wiremock` 可控假上游；临时 SQLite 虚拟密钥库（`common::build_key_db`）与全量登记库（`registry-schema.sql`，含可见/隐藏模型组与硬限配额）；日志用 `common` 解析器回读 `conversion_diagnostics`、请求观测与用量事件；随机标记放入正文、未知字段值、查询串、敏感请求头与上游 URL，做零泄露断言。
  - `gateway/tests/zero_leak_boundary.rs`：`assert_diagnostic_shape` 按入口区分——Chat 入口强制带同值 `request_id`，Responses/Messages/链式两段强制字段集合不变且无 `request_id`；请求头、请求观测、用量事件同编号关联保持。
  - 独立构建目录 `--target-dir /tmp/agw-290-target`，不改实现/设计/AC。

## 逐条验收条件（AC）覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | `ac1_upstream_errors_keep_openai_envelope_and_mask_urls`、`ac1_gateway_rejections_use_openai_envelope_and_redact_markers`（413 既有 `gateway_rejections_401_and_413_use_openai_error_envelope`） | 自动化集成测试（子进程网关 + wiremock 假上游；上游错误矩阵与网关拒绝逐项断言状态码、`error.message/type/param/code`、`x-request-id`、URL 遮蔽、标记零泄露；请求观测与用量事件同编号） | 两条新用例当前通过，历史守卫变异见失败证据 2）；413 既有回归用例保持通过 | 见人工验收步骤 1 |
| AC-2 | `ac2_chat_conversion_diagnostics_carry_request_id_and_never_leak`、`ac2_chat_validation_rejections_emit_request_rejected_with_field_paths`、`ac2_chat_conversion_rejections_carry_request_id_and_hide_internals`、`ac2_chat_stream_diagnostics_carry_request_id_and_never_leak`、`zero_leak_boundary.rs::chat_to_anthropic_diagnostics_use_entry_and_upstream_formats`、`responses_to_anthropic_diagnostics_use_entry_and_upstream_formats`、`messages_to_openai_chat_diagnostics_use_messages_to_chat_formats`、`responses_to_openai_chat_chain_emits_both_format_pairs` | 自动化集成测试（非流式/流式分组、同请求按响应头 `x-request-id` 检索诊断行并核对字段集合仅 `request_id/code/path/source_format/target_format/message` 与级别；校验/转换拒绝响应只含固定错误信封；非 Chat 入口字段集合与无 `request_id` 断言保持） | 当前实现 5 失败 3 通过：Chat 诊断缺 `request_id`、校验 400 无 `request_rejected`；非 Chat 入口 3 用例通过，见失败证据 1）与 2） | 见人工验收步骤 2 |
| AC-3 | `ac3_chat_usage_facts_match_passthrough_for_success_upstream_error_and_stream_failure`、`ac3_chat_usage_facts_match_passthrough_for_unreachable_and_circuit_open`、`ac3_static_token_mode_emits_no_usage_fact_but_keeps_observation` | 自动化集成测试（虚拟密钥模式经 `/v1/chat/completions` 与 `/v1/messages` 发同场景请求，按 `request_id` 核对恰一条 `usage_fact` 的 `provider/model/tokens_in/tokens_out/status_code/usage_state` 并与直通逐字段比较；静态令牌模式零事件 + 观测行；标记零泄露） | 当前通过，历史守卫变异见失败证据 2） | 见人工验收步骤 3 |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-290-design`；分支：`OntologyAgent/issue-290-design`；本地提交范围：`22d4187f..HEAD`（只含测试方案与 `gateway/tests/chat_observability.rs`、`gateway/tests/zero_leak_boundary.rs` 测试改动，未改实现、设计、需求正文或状态标签，未推送）。

运行命令（在 `gateway/` 下）：`cargo test --locked --test chat_observability --target-dir /tmp/agw-290-target -- --test-threads=1`（9 用例，5 通过 4 失败）；`cargo test --locked --test zero_leak_boundary --target-dir /tmp/agw-290-target -- --test-threads=1`（5 用例，4 通过 1 失败）。

1）实现缺口导致的 RED（5 失败）：

- `ac2_chat_conversion_diagnostics_carry_request_id_and_never_leak`：失败 `请求 <rid> 必须产生转换诊断`。当前非流式诊断行 `fields` 只有 `code/path/source_format/target_format/message`，按响应头 `request_id` 过滤为空。
- `ac2_chat_validation_rejections_emit_request_rejected_with_field_paths`：失败 `tag=invalid-json 每个被拒请求恰一条诊断: []`。当前 `parse`/`validate` 的 400 只回信封，不落 `request_rejected` 诊断。
- `ac2_chat_conversion_rejections_carry_request_id_and_hide_internals`：失败 `请求 <rid> 恰一条转换诊断: []`。转换阶段拒绝诊断缺 `request_id`。
- `ac2_chat_stream_diagnostics_carry_request_id_and_never_leak`：失败 `请求 <rid> 必须产生转换诊断`。流式请求侧与响应侧诊断缺 `request_id`。
- `zero_leak_boundary::chat_to_anthropic_diagnostics_use_entry_and_upstream_formats`：失败 `诊断字段集合与入口契约不符（expected_request_id=Some(<rid>)）`，实测 `fields` 只有 `{"code","message","path","source_format","target_format"}`，期望多 `request_id`。其余 4 个用例（Responses、Messages、链式、三条入口追踪）通过。

2）历史守卫临时变异验证（每次改实现让对应用例失败后还原，并核对 `shasum -a 256` 指纹）：

- AC-1 上游错误映射：临时把 `gateway/src/wire/mapping.rs` 的 `overloaded_error => Server` 改为 `Api` → `ac1_upstream_errors_keep_openai_envelope_and_mask_urls` 失败：`tag=upstream-529 left: "api_error" right: "server_error"`。还原指纹 `b0220f61dd9fe681ca30ed6154616a5e47daef52bfaebac20ab2c35b0db103d4`。
- AC-1 网关拒绝：临时移除 `gateway/src/wire/error.rs` 中 `CircuitOpen` 的 `.with_code("circuit_open")` → `ac1_gateway_rejections_use_openai_envelope_and_redact_markers` 失败：`left: Null right: "circuit_open"`。还原指纹 `46181bb2f22df22873f3ac45d816e51366ea46d8912216f88f9f0e945e10524f`。
- 非 Chat 入口无 `request_id` 契约：临时给 `gateway/src/wire/diagnostics.rs::emit_with_formats` 三个级别都加 `request_id = "mutated"` → `responses_to_anthropic_diagnostics_use_entry_and_upstream_formats` 与 `messages_to_openai_chat_diagnostics_use_messages_to_chat_formats` 均失败：`诊断字段集合与入口契约不符（expected_request_id=None）`，`fields` 多出 `request_id`。还原指纹 `044a60141ef9aa8a6e7ccaa74d2b6bc119b4b74879ec1c584223d68ac350ec39`。
- AC-3 用量与静态令牌守卫：临时把 `gateway/src/usage/mod.rs` 的 `provider` 固定为 `None` → `ac3_chat_usage_facts_match_passthrough_for_success_upstream_error_and_stream_failure` 失败：`left: Null right: "127.0.0.1"`；临时把 `status_code` 固定为 `200` → `ac3_chat_usage_facts_match_passthrough_for_unreachable_and_circuit_open` 失败：`left: Number(200) right: 502`；临时在 `gateway/src/pipeline/mod.rs::settle` 的 `usage=None` 分支写一条伪 `usage_fact` → `ac3_static_token_mode_emits_no_usage_fact_but_keeps_observation` 失败：`静态令牌模式不得落 UsageFact`。还原指纹：`usage/mod.rs 3b01b2eb7af04a8e79db7e519d72cdbcab1c3dd12d02b809136e3719db77578c`、`pipeline/mod.rs a6cb9a5d75b8a8f8b9077e80b4ad721134f9b2ac0ae3bb21d5aa452230bac964`。
- 还原后 `git status --short` 仅剩测试方案与两个测试文件；重跑基线仍为 `chat_observability` 5 通过 4 失败、`zero_leak_boundary` 4 通过 1 失败。

## 人工验收步骤

前提：本需求为网关数据面接口（`/v1/chat/completions`），`feature-map.md` 无对应页面功能编号，不适用页面 + ChatUI 双线；证据形式为接口响应（状态码、响应 JSON、响应头 `x-request-id`）与脱敏后的网关日志摘录，保存到本机忽略目录（不提交版本库，不写令牌/口令）。在测试环境或本机隔离目录启动待验网关：配置虚拟密钥库（明文记 `$VK`，独立测试库）与可控假上游（返回固定错误/响应并记录请求），设 `GATEWAY_USAGE_SINK=log` 便于读用量事件；以下命令在仓库根目录执行，样本标记用唯一随机串 `$M`。

1. **AC-1 错误信封与脱敏**：向 `POST http://127.0.0.1:<端口>/v1/chat/completions` 分别触发假上游 400/401/403/404/429/500/529、未知错误类型、含 URL 的 `message`、带 `code` 的错误；以及网关 401（错误令牌）、400（非法 JSON、缺 `model`、空 `messages`、`n=2`、非法 `tool_choice`）、404（隐藏模型）、429（配额 0）、502（上游不可达）、503（熔断打开）、413（超大请求体）。每次记录状态码、响应头 `x-request-id` 与响应体；在请求体、查询串和自定义敏感头放 `$M`。期望：状态码与上游一致（网关拒绝按场景），错误体为 `{"error":{message,type,param,code}}`，上游 `type` 按映射表（未知回退 `api_error`）、`message` 原文保留且 URL 被替换为 `[redacted-url]`、`code` 保留，网关拒绝同信封；响应与日志检索 `$VK`、上游密钥、`$M` 均无命中。通过标准：逐项字段与零泄露全部符合。
2. **AC-2 诊断可关联且零泄露**：同一网关发送带 `$M` 的非流式与流式请求，触发多条 `system` 合并、工具定义、`max_tokens` 与 `max_completion_tokens` 同时出现、`response_format`/`seed`/未知字段、`?marker=$M` 查询串、转换阶段拒绝（非法工具参数、缺 `tool_call_id`、`tool_choice=required` 无工具）与校验拒绝（非法 JSON、缺 `model`、空 `messages`、`n=2`、非法 `tool_choice`、未知角色、多模态）；流式另触发响应侧诊断（未知事件、流内 `error` 与 URL）。记录每个响应的 `x-request-id`，在网关日志按该编号检索 `conversion_diagnostics` 行：Chat 入口行 `fields` 恰含 `request_id/code/path/source_format/target_format/message`，`request_id` 等于响应头及同请求请求观测/用量事件编号；校验拒绝恰一条 `request_rejected`（级别 `ERROR`，路径为出错字段名或 `body`）；转换拒绝保留既有代码与路径；客户端响应只有既有错误信封/流帧，不含诊断代码、路径或内部细节；日志、响应、流帧中检索令牌、上游密钥、`$M`、查询串与上游 URL 均无命中。另对 `/v1/responses` 与 `/v1/messages` 触发诊断，核对字段集合不变且无 `request_id`。通过标准：可关联、路径定位、字段集合与零泄露全部符合。
3. **AC-3 用量事件口径**：虚拟密钥模式下经 `/v1/chat/completions` 与 `/v1/messages` 各发成功（200 带 `usage`）、上游 500、上游不可达 502、熔断 503 与流式失败请求；按各响应 `x-request-id` 在日志中检索 `usage_fact`。期望：每请求恰一条，成功 `usage_state=captured` 且 `tokens_in/tokens_out` 取上游值，失败 `not_captured` 且 token 为 `null`；`status_code` 为客户端实际状态，上游错误有 `provider`（主机名），不可达/熔断 `provider=null`；模型取实际服务模型或请求模型；两入口同场景字段一致。再以静态令牌模式（不配密钥库）向两入口发 200 请求：零 `usage_fact`、各一条请求观测行。日志与事件不出现令牌、上游密钥与 `$M`。通过标准：事件数量、字段值、直通口径与零泄露全部符合。

## 检索证据

- `gh | gh issue view 290 --json title,body,labels` | GitHub Issue #290 | 读取 AC-1 至 AC-3、不做什么与双线说明 | 2026-12-31
- 读文件 | `docs/design/290-OpenAI-Chat入口错误诊断与用量可观测.md`（提交 `22d4187f`） | 仓库 docs/design | 设计缺口：Chat 诊断无请求编号、校验 400 不落诊断；Chat 入口诊断字段集合放宽为允许 `request_id`，其余入口与桥接维持 #312 契约 | 2026-12-31
- rg | `rg -n "emit_all|emit_with_formats|DIAG_|request_rejected|assert_diagnostic_shape" gateway/src gateway/tests` | 仓库 gateway | 诊断落盘点与现有零泄露断言、`chat.rs`/`chat_smoke.rs`/`chat_stream.rs` 既有错误与用量覆盖（413 既有回归） | 2026-12-31
- rg | `rg -n "usage_fact|usage_state|not_captured|provider" gateway/src/usage gateway/tests/usage.rs gateway/tests/chat_smoke.rs` | 仓库 gateway | `UsageFact` 字段与失败路径口径、直通用例夹具与事件解析方式 | 2026-12-31
- reference | 本次测试未引用或移植参考实现代码，未读取参考克隆 | 参考实现 | 未核对参考实现测试 | 2026-12-31
