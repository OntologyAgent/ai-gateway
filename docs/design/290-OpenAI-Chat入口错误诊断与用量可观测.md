# 290 OpenAI Chat 入口错误、诊断与用量可观测

- 关联议题：#290（需求，P1，v0.3.0，v0.3.0 批次 1）
- 适用规范：[rust.md](../conventions/rust.md)、[clean-code.md](../conventions/clean-code.md)
- 预期偏离：无

## 背景与约束

AC-1 与 AC-3 已由现状覆盖，本次不改实现、只补验证：

- AC-1：`gateway/src/wire/error.rs` 的 `ChatError` / `ChatErrorEnvelope` / `GatewayError` 给出 OpenAI 错误信封与网关拒绝（400/401/413/502/503）；`wire/mapping.rs::upstream_error_type` 映射上游 `error.type`，未命中回退 `api_error`；`chat/response.rs::convert_upstream_error` 与 `chat/stream.rs` 保留上游状态码、`message` 原文与 `code`，经 `wire/util.rs::mask_upstream_urls` 遮蔽 URL；`chat/mod.rs` 的 400/401/404/413/415/429/502/503 都走同一信封并带 `x-request-id`，400 的 `param` 由 `invalid_request_param` 给出。已有 `gateway/tests/chat.rs`、`chat_smoke.rs`、`chat_stream.rs` 与零泄露用例覆盖。
- AC-3：Chat 入口与直通共用 `request_ctx`、`pipeline::Entry`（`settle` / `reject`）与 `usage::{CallRecord, sink}`；模型已知时成功、上游失败、熔断、流失败各落一条 `UsageFact`（`status_code`、`provider`、`model`、`tokens_in` / `tokens_out`、`usage_state`，失败为 `not_captured`），静态令牌模式无身份不落事件；已有 `chat.rs::usage_fact_records_provider_model_tokens_and_status`、`static_token_mode_emits_no_usage_fact`、`chat_smoke.rs` 失败事件用例与 `zero_leak_boundary.rs` 覆盖。

AC-2 有两处代码缺口：

1. 转换诊断没有可关联的请求标识。`wire/diagnostics.rs` 的 `emit*` 只写 `code` / `path` / `source_format` / `target_format` 与日志级别，`observe::init` 关闭 span 输出；诊断行与同请求的请求观测行、用量事件（均带 `request_id`）无法按请求对上。#312 设计明确「转换诊断不携带请求编号」，`gateway/tests/zero_leak_boundary.rs::assert_diagnostic_shape` 固定诊断字段集合并断言不含 `request_id`。
2. 请求校验拒绝不产生诊断事件。`chat/mod.rs` 只在转换阶段失败（`convert::to_upstream_request` 返回 `Err`）时 `diagnostics::emit_all(&e.diagnostics)`；`chat/request.rs::parse` / `validate` 的 400（非法 JSON、缺 `model`、空 `messages`、`n != 1`、非法 `tool_choice` 形态、未知角色、多模态等）只回错误信封，不落任何诊断事件。

约束：只改 OpenAI Chat 入口（`/v1/chat/completions`）及其流式响应的诊断落盘；不改响应与错误信封、HTTP 状态码、路由、计价、配额、权限、库表、环境变量；不改 Anthropic Messages 直通错误与用量口径；其他两条入口与桥接的诊断日志保持 #312 契约（不携带请求编号、字段集合不变）；诊断只含代码、字段路径、级别、两端格式名与请求编号，不含密钥、正文、字段值与请求头；不新增 OpenAI 错误类型或客户端可见字段（`request_id` 复用既有请求编号字段，已出现在响应头、请求观测行与用量事件；新增诊断代码只进日志）。

## 方案

### 一、Chat 入口转换诊断带请求编号（AC-2）

- `wire/diagnostics.rs` 的诊断落盘入口增加可选请求编号参数：传入时日志行 `fields` 增加 `request_id`（与响应头 `x-request-id`、同请求请求观测行和用量事件同值）；不传时输出与现状完全一致。`Diagnostic`（`code` / `path` / `level`）与 `DiagnosticBatch` 数据形状不变，请求编号不进入转换器数据。
- Chat 入口所有诊断落盘点传 `request_id`：`chat/mod.rs` 的客户端 query 丢弃、`parse` 诊断、`convert` 失败诊断、转换成功诊断、非流式响应转换诊断（`respond_non_stream`），以及流式转换（`respond_stream` → `pipeline/stream.rs` 的 `StreamBody` 收尾落盘，使用 `StreamSide` / `StreamFinish` 已持有的请求编号）。流式骨架按调用方声明决定是否附带请求编号，Responses 入口的流式诊断维持不带。
- Chat 入口诊断行形状变为 `{timestamp, level, fields: {request_id, code, path, source_format, target_format, message}}`。
- #312 的零泄露边界测试对 Chat 入口诊断字段集合的断言（允许字段增加 `request_id`）在测试阶段同步更新；三条入口诊断零泄露（无令牌、密钥、请求体值、查询串）与其余两条入口不带请求编号的断言保持。

### 二、请求校验拒绝留下诊断事件（AC-2「非法参数拒绝」）

- `chat/mod.rs` 在 `parse(&decoded)` 返回 `InvalidRequest` 时先落一条诊断再回 400：稳定代码 `request_rejected`（`DiagnosticLevel::Error`），`path` 指向出错位置——`invalid_request_param` 能识别的字段用该字段名（`model` / `messages` / `n` / `tool_choice`），角色与内容块等属 `messages` 的用 `messages`，其余整体非法或结构不符用 `body`；不写字段值、错误文案或请求正文。
- 转换阶段已实现的拒绝诊断（`tool_arguments_invalid`、`tool_call_id_missing`、`tool_choice_unsupported`、`tool_choice_requires_tools`、`no_conversation_messages`、`role_unsupported`）保持代码与路径不变，同样带请求编号。
- 客户端响应仍只有既有 OpenAI 错误信封（`message` / `type` / `param` / `code`），不返回诊断代码、路径或内部细节。

## 取舍

- **只给 Chat 入口加请求编号，不统一改三条入口**：AC-2 只覆盖 OpenAI Chat 入口；其他入口的诊断字段契约由 #312 确认并已有边界测试锁定，统一改会扩大范围，动到 Messages→Chat 上游与 Responses 的链式诊断及桥接纯函数签名。落盘入口用可选参数做扩展点，后续要统一时按同一入口传入即可；代价是同一日志消息在不同入口字段集合不同。
- **不引入全局 tracing span 自动带请求编号**：`observe::init` 关闭 span，改日志框架装配会影响所有日志行（含熔断、启动等）与现有格式断言；只给诊断落盘函数加显式字段，影响面限于 Chat 入口转换诊断。
- **校验拒绝用单一诊断代码加字段路径，不按错误原因各造代码**：客户端已有 `param` 与固定消息说明原因，日志只需能定位哪个请求、哪个字段被拒；避免再造一批与错误信封重复的代码。
- **不改客户端响应中的任何字段，不把诊断放进响应**：AC-2 要求客户端只收到必要错误提示；内部诊断只进日志。
- **沿用 #312 的零泄露不变量**：新增字段只有请求编号（本就出现在响应头与请求观测行），诊断仍不带字段值与正文；不引入通用脱敏层。

## 双线操作设计检查

不适用。本条是网关数据面（`/v1/chat/completions`）的错误信封、诊断日志与用量事件，面向运维排障；不新增或修改管理面页面、对话工具、A2UI 表单或写操作，不涉及管理面权限与审计动作。管理面用量页面由既有页面覆盖（与故事「双线说明」一致）。

## 对钱、权限、数据结构、对外协议的影响

- 钱：无。计价、计费、配额、额度与用量日汇总不变；AC-3 用量事件口径与直通一致，不改 `UsageFact` 字段与值。
- 权限：无。鉴权、身份解析、模型可见性、配额与治理拒绝不变；日志访问范围不因增加请求编号扩大。
- 数据结构：无库表、迁移、索引、审计或 `rejected_requests` 结构变化；无配置或环境变量变化。
- 对外协议：
  - HTTP API 的路径、请求/响应形状、状态码、错误信封字段（`message` / `type` / `param` / `code`）、环境变量均不变；客户端响应不新增诊断内容。
  - 日志字段：Chat 入口的转换诊断日志行新增 `request_id` 字段（与 `x-request-id` 同值）；新增请求校验拒绝的诊断事件（稳定代码 `request_rejected`、字段路径）。诊断原有字段名、代码集合（除新增 `request_rejected`）、级别与两端格式名不变；请求观测行、用量事件、被拒请求记录、身份失败日志不变；其他入口与桥接的诊断行不变。
  - 与 #312 的关系：局部放宽 Chat 入口转换诊断「不携带请求编号」的决定，其余入口维持 #312 契约。

## 回滚

纯日志与诊断落盘变更，无数据库、配置、迁移、接口与部署顺序要求。撤回提交即可：Chat 诊断行不再带 `request_id`，请求校验拒绝不再产生诊断事件，诊断代码与落盘入口回到原状；已写出的历史日志保持原样，请求转发、错误信封与用量事件不受影响。

## 验证映射

验证方式与测试名由测试工程师在 `docs/test/290-<短名>.md` 测试方案中确定；以下为设计落点、场景与判定。

| 验收条件 | 设计落点 | 验证方式 |
| --- | --- | --- |
| AC-1 上游与网关错误返回 OpenAI 形状并保留可判信息 | 现状 `chat/mod.rs`、`wire/error.rs`、`wire/mapping.rs`、`chat/response.rs`、`chat/stream.rs`、`wire/util.rs`，本次不改 | 可控假上游按场景返回 400/401/403/404/429/500/529、未知错误类型、含 URL 的 `message` 与带 `code` 的错误；网关侧触发 401、413、400（非法 JSON/缺 model/空 messages/`n!=1`/非法 tool_choice）、404 模型不可见、429 配额、502 上游不可达、503 熔断；逐项核对状态码、`error.message` 原文（URL 替换为遮蔽标记）、`error.type` 映射、`error.param`、`error.code` 与 `x-request-id`；在请求体、令牌与上游密钥放唯一标记，检索响应与全部日志确认不出现 |
| AC-2 转换诊断可定位环节且不泄露敏感内容 | `wire/diagnostics.rs`（可选请求编号与落盘）、`chat/mod.rs`（全部诊断落盘点与校验拒绝诊断）、`chat/stream.rs` 与 `pipeline/stream.rs`（流式诊断落盘）、`chat/request.rs`（校验拒绝） | 用同一批带唯一标记的请求分别触发稳定转换路径（多条 system 合并、工具调用等）、参数别名（`max_tokens` 与 `max_completion_tokens` 同时出现）、被忽略字段（`response_format` / `seed` / 未知字段）、转换阶段非法参数拒绝（非法工具参数、缺 `tool_call_id` 等）与校验阶段非法请求（非法 JSON、缺 `model`、`n!=1`、非法 `tool_choice` 形态），流式与非流式各一组；记录响应头 `x-request-id`，在网关日志中按该编号检索到同请求的 `conversion_diagnostics` 行，行内字段只见 `request_id` / `code` / `path` / `source_format` / `target_format` / `message` 与日志信封，代码与字段路径能定位事件，`request_id` 与响应头、请求观测行、用量事件一致；校验阶段拒绝也有 `request_rejected` 诊断且路径指向被拒字段；客户端响应只有固定错误提示，不含诊断代码、路径或内部细节；日志、诊断与响应不含两把密钥、令牌、请求正文标记与敏感头 |
| AC-3 用量事件记录与直通链路口径一致 | 现状 `request_ctx.rs`、`pipeline/mod.rs`、`usage/mod.rs`、`usage/sink.rs`、`chat/mod.rs`，本次不改 | 虚拟密钥模式经 `/v1/chat/completions` 发成功、上游错误（4xx/5xx）、上游不可达 502、熔断 503、流式失败请求：每个请求恰一条用量事件，含 provider（有服务接入点时）、model、`tokens_in` / `tokens_out`、`status_code`、`usage_state`（成功 `captured`，失败 `not_captured` 且 token 为空），与 `/v1/messages` 直通同场景口径一致；静态令牌模式发请求核对零用量事件但有一条请求观测行；用量事件日志与记录不含密钥、令牌与请求正文标记 |

人工验收步骤：在测试环境启动网关（配置虚拟密钥身份库与用量落地端、可控假上游），用 `curl` 分别向 `/v1/chat/completions` 发送成功、上游错误、网关拒绝、校验非法与静态令牌模式请求；记录响应状态、响应体与 `x-request-id`，按 `x-request-id` 在网关日志中检索请求观测行、`conversion_diagnostics` 诊断行与 `usage_fact`，核对字段与数量，并在日志、响应中检索哨兵标记确认无泄露。

## 人话讲解

**一句话**：这条需求里错误信封和用量记录已经做好，只差让 OpenAI Chat 入口的转换诊断日志带上这次请求的编号，并在请求参数不合法被拒时也留一条诊断，方便运维按请求号把问题串起来查。

**打个比方**：网关处理和翻译请求时会在值班本上记“翻译时改了哪一栏、丢了哪个字段”，以前只写栏目名不写是哪位来访者的单子；现在在每条翻译记录旁写上同一张单子的流水号，和门口登记、结账记录对得上；遇到填错表格当场退回的单子，也补记一条“哪一栏不合格”。

**具体怎么改**：

1. OpenAI Chat 入口的转换诊断日志每行多一个 `request_id`，值和响应头 `x-request-id`、请求记录、用量记录里的编号一样，按这个编号就能搜出同一请求的全部异常；流式响应也一样。
2. 请求体校验不过（不是合法 JSON、缺模型、`n` 不是 1、不支持的 `tool_choice` 形态等）被 400 拒绝时也写一条诊断，代码固定为 `request_rejected`，位置写哪个字段出的问题，不带字段值。
3. 错误信封、状态码、用量记录、其他入口和 Anthropic Messages 直通都不动；日志里仍不出现密钥、令牌和请求正文。

**容易混淆的地方**：

- **请求编号不是新增的诊断内容**：它本来就是响应头和请求记录里的编号，只是带到转换诊断行上；诊断仍只有代码、字段路径、级别、两端格式名和这个编号。
- **只有 OpenAI Chat 入口加了这个字段**：其余入口的转换诊断保持 #312 的约定不带请求编号，避免顺手改变其他已验收入口。
- **校验拒绝的诊断只进日志**：客户端拿到的还是原有 OpenAI 错误信封，看不到诊断代码和路径。
- **#312 的零泄露要求不变**：只是允许 Chat 入口诊断行多带请求编号，仍然不含字段值、正文和密钥。

**总结**：给 OpenAI Chat 入口的转换诊断补上请求编号、给请求校验拒绝补一条诊断；其余能力已实现，按验收补测试与证据。

## 检索证据

- `gh | gh issue view 290 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body,comments` | Issue #290 | 正文、AC-1/AC-2/AC-3、不做什么、双线说明、设计文档链接栏占位；story-review PASS 绑定正文 SHA-256 `865693da2593eb4b505986fd78a42f5c0048787ba105e77ed836d3b677731ad5` | 2026-12-31
- `rg | rg -n "emit_with_formats|emit_all|request_id" gateway/src/wire/diagnostics.rs gateway/src/observe.rs` | gateway/src | 诊断行只写 code/path/source_format/target_format 与级别；`observe::init` 关闭 span；仅请求观测与身份失败日志带 request_id | 2026-12-31
- `rg | rg -n "assert_diagnostic_shape|contains_key\(\"request_id\"\)" gateway/tests/zero_leak_boundary.rs` | gateway/tests | 既有零泄露测试固定诊断字段集合，并断言诊断行不含 request_id | 2026-12-31
- 读文件 | `docs/design/312-请求路径零泄露与启动配置安全边界.md:11,26,47,61,101` | 仓库 docs/design | #312 决策：不改诊断字段集合、不要求转换诊断携带请求编号 | 2026-12-31
- `rg | rg -n "pub fn parse|fn validate|GatewayError::InvalidRequest|diagnostics::emit_all" gateway/src/chat/request.rs gateway/src/chat/mod.rs` | gateway/src/chat | 校验阶段 400 不落诊断；转换阶段失败才 `emit_all` 诊断；诊断在 `chat/mod.rs` 与 `pipeline/stream.rs` 落盘 | 2026-12-31
- `rg | rg -n "ChatError|from_upstream|mask_upstream_urls|GatewayError|upstream_error_type" gateway/src/wire/error.rs gateway/src/wire/mapping.rs gateway/src/wire/util.rs gateway/src/chat/response.rs gateway/src/chat/stream.rs` | gateway/src | AC-1 错误信封、上游错误映射、URL 遮蔽与网关拒绝信封已实现并有单测/集成测试 | 2026-12-31
- `rg | rg -n "UsageFact|usage_state|status_code|static_token|usage_fact" gateway/src/usage/mod.rs gateway/tests/chat.rs gateway/tests/chat_smoke.rs gateway/tests/zero_leak_boundary.rs` | gateway 与测试 | AC-3 用量事件含 provider/model/tokens/status_code/usage_state，成功与失败路径均有事件，静态令牌模式无事件，已有测试覆盖 | 2026-12-31
- `git | git log --oneline -8 -- gateway/src/wire/diagnostics.rs gateway/src/chat gateway/tests/zero_leak_boundary.rs` | 仓库 git 历史 | #312（`de7e9592`）修正诊断格式名并明确不携带请求编号；#310（`926c78e3`）调整响应头与 3xx 行为 | 2026-12-31
- 参考实现 | 主检出 `reference/litellm`、`reference/new-api`、`../cc-switch` | 本机参考克隆 | 未核对：本设计只改网关本地诊断日志字段与校验拒绝诊断，不涉及协议映射或参考实现移植，未引用或复制 | 2026-12-31
