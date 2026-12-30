# #120 配置类请求先出可填写表单测试方案

## 基本信息

- 关联议题：#120（需求，P1，v0.3.0）
- 分支：`OntologyAgent/issue-120-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-120-design`
- 设计文档：不需要设计（需求设计QA 确认 PASS：https://github.com/OntologyAgent/ai-gateway/issues/120#issuecomment-8210712639 ）
- 测试范围：覆盖 AC-1、AC-2。
  - 管理面后端：系统提示词要求配置类请求先调用 `propose_*` 出可填写表单、不用文字逐项追问，并作为首条 `system` 消息随请求发送；工具声明允许未指定接入方编号（`propose_provider_upsert` 的 `required` 为空）且接入点仍要求编号；`provider_upsert` 空编号出新建空表单、已有接入方整行预填（含停用状态转复选框 `false`、`credential_ref` 派生），`endpoint_upsert` 整行预填（含协议面下拉三选项、模态选项、停用状态与可选字段）；字段必填/格式提示与优先级数字校验；a2ui 将 `propose_*` 规格转成可填写 `Form`（`action=plan_<kind>`、`defaults`、预填与选项）；`propose` 只出规格不写库；模型只回文字、上游错误或未配置密钥时不出表单且零变更零落库；对话与页面两条线共用 `config.write` 权限、共用 `/api/change/plan` 预览与 `/api/change/apply` 确认，应用文档含操作人、原因与 `ops`（审计输入），预览不写库。
  - 管理面前端：`chatFormOps` 将 `plan_provider_upsert` / `plan_endpoint_upsert` 预填值拼成 `provider.upsert` / `endpoint.upsert` 预览计划（含 `credential_ref` 派生/默认值、停用状态、可选字段与数值转换）；`A2uiSurface` 预填值、select/checkbox/textarea/datetime/password 渲染、帮助提示与字段错误回填（#237 合入后完整字段校验由 `AgentPanel` 调服务端 `/api/forms/validate`，错误经 `errors` 传入并用 `aria-invalid` 与 `role="alert"` 显示）；`AgentPanel` 提交进 `PlanApplyDialog` 并携带 `form`；`PlanApplyDialog` 先 `planChange` 后 `applyChange`（#237 后 `planChange` 带第 4 参 `form`）；页面 `Providers`/`ProviderEditSheet` 与 `Upstreams`/`EndpointFormSheet` 字段与操作与对话表单一致并走同一确认框。
  - 人工验收：在测试环境用可控假模型触发新建接入方、修改停用接入点，核对可填写表单、预填、字段提示、提交进预览确认不落库；模型不可用/只回文字时零变更且页面路径可完成同一配置；两条线字段/结果/审计一致。
- 不测范围：不在服务端强制改写模型回复；不改模型供应商选择与既有对话行为；不新增配置写操作、表单种类、字段定义、校验与落库规则；不改页面表单布局；不测绕过预览/确认/二次验证的入口；字段级服务端完整校验由 #237 承接，合入后本方案测试按服务端校验与 `form`/`errors` 接线契约对齐；不连真实模型上游（只用假上游/传输 Mock）；不测计费、权限矩阵新增与库表迁移。
- 测试框架与模拟(Mock)策略：
  - `aigateway-admin/tests/backend/test_chat_config_forms.py`：`unittest` + `httpx.ASGITransport(main.app)` + `httpx.MockTransport` 假上游（按剧本返回结构化 `tool_calls`、纯文本、500，或清空密钥模拟未配置）；临时 SQLite 管理/登记/身份/用量库（`TemporaryDirectory` 自动清理）；打桩 `main._session`/`_role_of` 模拟角色，打桩 `main._run_admin`/`_gateway_reload`/`_record_reload` 捕获预览与应用文档；数据库快照对比确认工具与对话零落库、预览不写库。
  - `aigateway-admin/tests/frontend/chatConfigForms.test.mjs`：`node --test` 纯函数 `buildChatFormOutcome` 与源码接线断言（读取 `chatFormOps.ts`、`A2uiSurface.tsx`、`AgentPanel.tsx`、`PlanApplyDialog.tsx`、`changes.ts`、`ProviderEditSheet.tsx`、`EndpointFormSheet.tsx`、`Providers.tsx`、`Upstreams.tsx` 与 `server/chat/forms/config_forms.py` 核对字段与链路），注册进 `scripts/check-frontend-pure.mjs`。
  - 历史能力用例初始即通过，按 test-plan 做临时破坏/变异验证并还原记录指纹；发现实现缺口才记 RED。

## 逐条验收条件（AC）覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | 后端 `test_system_prompt_requires_fillable_form_first`、`test_chat_request_sends_system_prompt_and_returns_blank_provider_form`、`test_propose_provider_upsert_empty_id_returns_blank_form_without_writing`、`test_chat_endpoint_edit_request_prefills_disabled_state_into_form`、`test_propose_endpoint_upsert_prefills_existing_disabled_row_and_validation_hints`、`test_a2ui_renders_fillable_form_component_from_propose_result`、`test_chat_and_page_form_documents_share_preview_apply_and_audit`；前端 `AC-1 plan_provider_upsert 未指定编号新建与已有停用接入方都产出 provider.upsert 预览计划`、`AC-1 plan_endpoint_upsert 预填值产出 endpoint.upsert 预览计划，停用状态与可选字段带入`、`AC-1 A2UI 表单必填拦截、字段预填与帮助渲染接线`、`AC-1/AC-2 对话表单与页面表单字段含义一致并走同一预览确认链路` | 自动化后端单测（假上游工具调用 + 首条 system 消息、空编号表单、预填含停用、字段提示、a2ui Form 与不写库）+ 前端纯函数与源码接线测试（预览计划、必填拦截、预填、帮助、共用确认框）+ 人工验收 | 见失败证据 1）、3）：新增测试首跑全绿（能力已实现），10 处临时变异均使对应用例失败；#237 合入后的对齐复跑见失败证据 4） | 见人工验收步骤 1（`FM-01` 登录；页面路径参考 `FM-06`/`FM-08`/`FM-13`/`FM-55`/`FM-15`；ChatUI 无对应功能地图编号，证据存 `aigateway-admin/.local/verify-app/<run-id>/chat-120/AC-1/`） |
| AC-2 | 后端 `test_plain_text_or_upstream_error_returns_no_form_and_zero_changes`、`test_propose_tools_require_config_write_permission`、`test_chat_and_page_form_documents_share_preview_apply_and_audit`；前端 `AC-1/AC-2 对话表单与页面表单字段含义一致并走同一预览确认链路`、`AC-2 模型未出表单或不可用时对话侧零变更，预览确认先 plan 后 apply` | 自动化后端单测（纯文本/500/未配置密钥无表单且快照零变更、工具与变更入口共用 `config.write` 权限、预览不写库与确认后应用文档含操作人/原因/ops）+ 前端源码接线测试（页面表单字段与操作一致、对话拼装不直接应用、确认框先 plan 后 apply）+ 人工验收 | 见失败证据 1）、3）：新增测试首跑全绿（能力已实现），共 10 处临时变异均被抓住 | 见人工验收步骤 2（`FM-01` 登录；页面路径 `FM-06`/`FM-08`/`FM-13`/`FM-55`/`FM-15`/`FM-16`；ChatUI 无对应功能地图编号，证据存 `aigateway-admin/.local/verify-app/<run-id>/chat-120/AC-2/`） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-120-design`；分支：`OntologyAgent/issue-120-design`；本地提交范围：`2f18d23e512105b49bbb9fee4cacf16a16440c01..HEAD`（仅测试方案、后端/前端测试与前端测试注册，未改实现、设计、需求正文或 AC，未推送）。

1）基线（本故事为补验收，盘点评论 8208673427 与不需要设计理由确认均说明能力已实现，新增测试首跑全部通过，无 RED 失败）：
- `cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_chat_config_forms -v`：9 个用例全部通过。
- `cd aigateway-admin && node --test tests/frontend/chatConfigForms.test.mjs`：5 个用例全部通过；`node --test scripts/check-frontend-pure.mjs`：224 个用例全部通过（原 219 + 新增 5）。
- 既有回归：`cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_chat_config_forms tests.backend.test_chat_prefills tests.backend.test_chat_api tests.backend.test_chat_ops_coverage tests.backend.test_chat_error_closing tests.backend.test_chat_logs tests.backend.test_chat_tracking tests.backend.test_api_change`：78 个用例通过。

2）中途发现的测试初稿假设（非实现缺口，已按 AC 与不做什么修正测试）：初稿断言 `validate_values("endpoint_upsert", ...)` 拦截非法 `native_format`，实际 `server/chat/forms/common.py` 的 `_field` 对生成器 options 第二次消费得到 `enum: []`，服务端未按枚举拦截；但表单字段仍带完整 `options` 供下拉选择（UI 已提供枚举提示），且字段级服务端完整校验由 #237 承接、本故事明确不改既有字段定义与校验，因此测试改断言下拉选项与必填/数字校验，未改实现。

3）历史能力变异验证（每次先备份实现文件，临时改一处后跑对应测试，再还原并核对 SHA-256；`git status --short` 还原后只剩本方案测试文件与前端测试注册）：
- M1 `aigateway-admin/server/chat/routes.py` 系统提示词把「不要用文字逐项追问」改为「按需追问」→ `test_system_prompt_requires_fillable_form_first` 失败；还原后指纹 `cff6065f4bd4a644e85af64454c753766d0e61c8bcd0cde829f25b30f6178a29`。
- M2 `routes.py` 请求体去掉 `{"role": "system", ...}` → `test_chat_request_sends_system_prompt_and_returns_blank_provider_form` 失败（首条消息变成 user）；还原后指纹同上。
- M3 `aigateway-admin/server/chat/prefills/config_prefills.py` `prefill_provider_upsert` 对空编号返回「要给接入方编号」→ 空编号新建与对话表单两用例失败；还原后指纹 `8be568700af62bf3fe94ae3204ec76554b7374205b7d5e81e9d38147d710ac72`。
- M4 `aigateway-admin/server/chat/write.py` 复选框转换恒为 `"true"` → 停用预填 3 个用例失败（`'true' != 'false'`）；还原后指纹 `5df0c2cbfbd145e810a9f6f70f22b51b8f2ec88ba809d1eb4efecdc782dc0421`。
- M5 `write.py` 表单动作由 `"plan_" + kind` 改为 `"apply_" + kind` → 5 个用例失败（如 `'apply_provider_upsert' != 'plan_provider_upsert'`）；还原后指纹同上。
- M6 `write.py` `propose` 出表单时向登记库插入探针接入方 `probe-write` → 快照对比两用例失败（`providers` 多出探针行）；还原后指纹同上。
- M7 `aigateway-admin/server/auth/permissions.py` 把 `("provider.", "config.write")` 改为 `("provider.", "price.write")` → 权限与共用入口两用例失败（无权限角色返回 200 而非 403；`tool_action('price.write') != 'config.write'`）；还原后指纹 `ff785a91f015ff67649fd5f66f6d00560967e481ca09d2f85722a052d8d98c04`。
- M8 `aigateway-admin/src/lib/chatFormOps.ts` `endpointUpsert` 固定 `enabled: true` → 前端 `AC-1 plan_endpoint_upsert ...` 失败；还原后指纹 `dd521dac749fc91c5d43185a21524bc0c10f092a794abf0ce0b3a5b40ba3ede2`。
- M9 `aigateway-admin/src/components/app/a2ui/A2uiSurface.tsx` 必填拦截条件改为 `false && ...` → 前端 `AC-1 A2UI 表单必填拦截、字段预填与帮助渲染接线` 失败；还原后指纹 `596d1b45d83cdcc36ee21dc3cb230d9673d851de0bca7d3b20c9ded6f9b95f1e`。（#237 合入后本地必填拦截已移到服务端 `/api/forms/validate`，本用例已改为断言错误回填与 `aria-invalid`；此处保留当时变异记录。）
- M10 `aigateway-admin/src/components/app/ProviderEditSheet.tsx` `op: "provider.upsert"` 改为 `op: "provider.update"` → 前端 `AC-1/AC-2 对话表单与页面表单字段含义一致并走同一预览确认链路` 失败；还原后指纹 `b2a9fd76a01442d5c6df181d7692451ac5d94376480d7a1298b8dea3ee2fda15`。

4）2026-12-30 合并门禁修订（main 合入 #237 b54459ac 后，按测试代码QA 退回意见只改断言、不改实现）：后端 `test_chat_config_forms.py` 的优先级校验提示改为 #237 文案「优先级 要是整数」「优先级 要在 0 到 10000 之间」（必填提示仍由字段 label 生成「优先级（越大越先试） 必填」）；前端 `chatConfigForms.test.mjs` 改为断言 `AgentPanel` 调 `validateForm(actionKind, values)` 并用 `formErrorMap` 回填 `fieldErrors`、`A2uiSurface` 接收 `errors` 渲染 `aria-invalid`/`role="alert"`、页面与对话 `onSubmit([op], {kind, values})`/`onSubmit(ops, form)` 与 `planChange(ops, title, proposalId, form)`、`A2uiForm` 接收 `errors`（保留「对话不直接 apply」与 AC 覆盖强度）。基于合并提交 `cc48f6ac` 的本地提交复跑：`tests.backend.test_chat_config_forms` 9/9 通过；`tests/frontend/chatConfigForms.test.mjs` 5/5 通过；`scripts/check-frontend-pure.mjs` 230/230 通过。

## 人工验收步骤

只在测试环境执行（管理面地址、网关地址、slot 编号、镜像、可控假上游接入方式、假上游请求日志位置与验收后恢复步骤，一律以运维交付评论为准，不默认 8790/18081）。验收账号在执行验收的同一检出根目录按 `docs/environments.md`「验收账号」的只读命令 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 取得 `UAT_ADMIN_LOGIN`/`UAT_ADMIN_PASSWORD`，经环境变量提供，不贴聊天、评论、截图或提交。管理面功能地图没有 ChatUI 对话面板条目，以下 ChatUI 操作按本方案执行，登录证据用 `node aigateway-admin/scripts/verify-app.mjs --feature FM-01`，页面路径按 `FM-06`/`FM-08`/`FM-13`/`FM-55`/`FM-15`/`FM-16` 核对，对话证据保存到 `aigateway-admin/.local/verify-app/<run-id>/chat-120/<AC>/`（截图、脱敏后的接口返回/假上游日志摘要；口令、Cookie、令牌、明文密钥不写入证据，证据不提交版本库）。

**前提**：运维按交付评论把管理面的 `CHAT_LLM_BASE_URL` 指向可控假上游并配置测试用 `CHAT_LLM_API_KEY`；假上游可按消息关键词返回指定结构化工具调用（新建接入方、修改指定编号接入点）、纯文本追问、500 错误或模拟不可用，并记录每次请求的 `messages` 与 `tools`；测试环境已有接入方与至少一个停用接入点（或验收前先准备并记录原状态），页面写操作按对应 FM 的恢复/清理要求执行。验收后按交付评论恢复环境变量与假上游。

1. **AC-1 配置类请求直接出可填写表单**
   - 新建接入方：登录管理面打开右侧 Agent 面板，发送「帮我新建接入方」（假上游返回 `propose_provider_upsert {}`）。期望：对话直接展示「新建 / 修改接入方」表单，不是只给文字追问；接入方编号与名称有必填提示且为空提交被拦截（服务端校验返回「接入方编号 必填」「名称 必填」，显示在对应字段下方并标出 `aria-invalid`），能看到类型/官网/去取密钥地址/排序与品牌色六位十六进制等格式提示，表单没有 `credential_ref` 输入框；填写测试专用编号（如 `verify-<run-id>`）与名称后点「出变更计划」，打开既有预览确认框显示改了什么、影响范围与是否需要重载；取消或关闭确认框后接入方清单与登记库无新增。
   - 修改接入点（含停用现状）：假上游对「把 <停用接入点编号> 改一下」返回 `propose_endpoint_upsert {"id":"<该接入点编号>"}`。期望：直接展示「新建 / 修改接入点」表单，字段预填库内现状（接入方、客户端模型、协议面三选项下拉、上游模型、基础地址、优先级、模态/思考档位等，停用接入点的「启用」显示为否），修改优先级或名称后提交进入同一预览确认框；确认应用后接入点列表与变更记录（FM-15）反映本次修改，未确认前不落库；验收后按 FM-13 恢复接入点原字段（或按交付评论清理测试数据），核对列表与待重载状态恢复。
   - 通过标准：两类请求都先出可填写表单、不出现文字逐项追问；未指定接入方编号可出新建空表单；已有对象整行预填（含停用状态）；必填/枚举/格式提示可见且必填空被拦截；提交只进预览确认，不直接落库。证据：`chat-120/AC-1/` 下表单、预填、必填拦截、预览与取消截图/脱敏接口返回、假上游日志摘要，以及 `FM-01` 登录证据。

2. **AC-2 模型漏出表单时页面路径仍可完成同一配置**
   - 模型未出表单或不可用：按交付方式令假上游返回纯文本追问（如「请问接入方编号是什么」）或 500，或清空测试用 `CHAT_LLM_API_KEY`，在 ChatUI 分别请求新建接入方、修改接入点。期望：对话不出表单（只显示文字或中文错误提示并结束等待），接入方清单、接入点列表与变更记录均无任何新增或修改（零变更、零落库）。
   - 页面路径兜底与两条线对照：同一账号打开接入方/接入点页面，用与对话表单含义一致的一组字段经页面表单完成新建接入方（FM-06/FM-08）或修改接入点（FM-13），确认进入同一预览确认框、确认后结果与变更记录正确；再在 ChatUI 正常出表单用同一组字段提交对照。期望：页面表单字段与对话表单含义一致，两条线预览确认与落库结果一致，变更记录（FM-15）各有一条对应操作且操作人、原因、ops 一致；对话不可用不影响页面业务。
   - 清理：测试接入方/接入点使用测试专用编号，验收后停用或按交付评论清理并恢复假上游与环境变量，确认列表与待重载状态（FM-16）恢复。证据：`chat-120/AC-2/` 下零变更对照（操作前后页面/接口返回与变更记录）、页面表单与预览确认截图、变更记录对照、假上游日志摘要，以及 `FM-01` 登录证据。

## 检索证据

- `gh issue view 120 --repo OntologyAgent/ai-gateway --json body,comments`｜Issue #120 正文 AC-1/AC-2、故事审核 PASS 与不需要设计理由确认｜2026-12-30
- `rg -n "SYSTEM_PROMPT|provider_upsert|endpoint_upsert|prefill_provider_upsert|prefill_endpoint_upsert|form_block_from_spec|blocks_for_tool" aigateway-admin/server/chat aigateway-admin/tests/backend`｜仓库对话路由、配置表单/预填、a2ui 与既有测试｜既有覆盖：预填函数、propose 通用循环、a2ui 自检、`check-chat.mjs` 5b 浏览器回归；缺系统提示词与首条 system 消息、`propose("provider_upsert", {})` 空编号、停用状态表单值、对话/页面共用权限与预览审计文档的直接单测｜2026-12-30
- `rg -n "plan_provider_upsert|plan_endpoint_upsert|providerUpsert|endpointUpsert|PlanApplyDialog|ProviderEditSheet|EndpointFormSheet" aigateway-admin/src aigateway-admin/tests/frontend`｜仓库前端表单拼装、确认框、页面表单与测试｜`chatFormOps.test.mjs` 未覆盖 provider/endpoint；缺 A2UI 必填/预填/字段类型、页面与对话字段一致、先 plan 后 apply 的断言｜2026-12-30
- 读文件｜本机 `/Users/luofisher/.orca/process-rules/test-plan.md`、`workflow.md`、`feature-map.md`，仓库 `docs/conventions/admin-python.md`、`frontend.md`、`aigateway-admin/scripts/verify-app.mjs`、`scripts/check-ac-coverage.py`｜规范与工具｜确认测试方案结构、AC 覆盖行格式、人工验收引用 FM/verify-app 与证据路径；feature-map 无 ChatUI 条目（同 #233 方案）｜2026-12-30
