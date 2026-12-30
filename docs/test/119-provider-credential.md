# #119 接入方凭证变量名自动生成与上游密钥更换零回显测试方案

## 基本信息

- 关联议题：#119（需求，P1，v0.3.0）
- 分支：`OntologyAgent/issue-119-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-119-design`；基线提交：`origin/main` `745247cfd1f218bc18232e9913c7b4cf27065b9d`
- 设计文档：不需要设计（需求设计QA「不需要设计」理由确认 PASS：https://github.com/OntologyAgent/ai-gateway/issues/119#issuecomment-8210640291 ；状态变更评论 #issuecomment-8210645181）
- 测试范围：覆盖 AC-1 至 AC-3，双线（ChatUI 对话线与接入方页面线）都覆盖：
  - AC-1：对话/页面接入方表单不含手填「凭证变量名」字段；未指定编号出空表单；按接入方编号自动生成凭证变量名并作为隐藏值随 `provider.upsert` 提交；修改已有接入方时预填现状并原样带回库内 `credential_ref`。编号规则示例：`deepseek` → `DEEPSEEK_API_KEY`，`mini-max` → `MINI_MAX_API_KEY`，数字开头 `123-x` → `KEY_123_X_API_KEY`，`My.Provider-2` → `MY_PROVIDER_2_API_KEY`；已有接入方保留库里现值（如 `legacy` 保留 `LEGACY_CUSTOM_API_KEY`）。
  - AC-2：更换上游密钥表单的密钥字段为密码框（`type=password`）、必填、预填为空；预填只给掩码与指纹，不回显请求中的明文；计划响应只出现 `credential_hint` 与 `credential_fingerprint`，响应与日志不含明文；提交后密码框清空（A2UI 表单与页面抽屉）；取消不产生应用调用、不落库。
  - AC-3：`provider.set_secret` 归入敏感操作，应用前必须用当前密码换一次性再验证凭证；未验证/无效凭证/无 `config.write` 权限均拒绝且不写库；`provider_upsert` 与 `provider_set_secret` 在权限矩阵与对话工具清单中同为 `config.write`（平台超管、运维允许；成本管理员、内部只读等拒绝）；页面线（`/providers`、`/providers/:id`）与 ChatUI 共用同一 `/api/change/plan` + `/api/change/apply` 确认、权限、二次验证与审计链路。
  - 既有网关封存与审计守卫：`gateway/src/admin_apply/tests/display_columns_tests.rs::provider_secret_is_sealed_and_never_reaches_audit`（库内只存密文、掩码与指纹，审计 `ops_json` 不含明文与 `"secret"` 字段；本故事不改网关，测试不改动该用例）。
- 不测范围：不改上游密钥加密/封存机制、不新增明文查看或导出入口；不合并「新建接入方 + 首次设置密钥」为一步（两线保持两步确认）；不改页面接入方表单布局、其它字段口径、二次验证策略与权限矩阵；不改凭证变量名生成规则；不测生产环境；不测计费、额度、虚拟 Key 签发/吊销。
- 测试框架与模拟(Mock)策略：
  - 管理面后端：`aigateway-admin/tests/backend/test_provider_credential_forms.py`（`unittest`，自动发现，无需注册）。`ProviderCredentialFormTests` 用 `TemporaryDirectory` 建临时登记库/身份库/用量库并 patch `main.ADMIN_DB`/`REGISTRY_DB`/`KEYS_DB`/`USAGE_DB`，直接调用 `chat_write.propose`、`chat_write.validate_values`、`chat_a2ui.blocks_for_tool`、`chat_routes.run_tool`、`chat_routes._tool_schemas`、`perm` 矩阵与 `main._sensitive_ops`；`ProviderCredentialRoutesTests`（`IsolatedAsyncioTestCase` + `httpx.ASGITransport(main.app)`）用临时管理库 `AuthStore.initialize()` 建结构，patch `auth_context` 存储、`main._session`、`main._role_of`、`main._run_admin`（模拟网关计划/应用报告，只回掩码与指纹）、`main._gateway_reload`、`main._record_reload`、`main._plans`，验证 `/api/change/plan`、`/api/change/apply` 的零回显、重载、敏感操作二次验证与角色拒绝；不访问网络与真实库。
  - 管理面前端：`aigateway-admin/tests/frontend/providerCredentialForm.test.mjs`（`node --test` 纯函数测试 + 源码接线断言，已注册进 `scripts/check-frontend-pure.mjs`）。直接导入 `buildChatFormOutcome`、`deriveCredentialRef`、`buildProviderWizardSubmit` 验证对话/页面提交结果，读取 `A2uiSurface.tsx`、`ProviderSecretSheet.tsx`、`ProviderWizard.tsx`、`ProviderEditSheet.tsx`、`ProviderDetail.tsx`、`Providers.tsx`、`AgentPanel.tsx`、`PlanApplyDialog.tsx` 核对密码框、提交清空、隐藏默认值、两步确认与共用确认/二次验证接线。
  - 人工验收：涉及页面与接口的步骤按 `/Users/luofisher/.orca/process-rules/feature-map.md` 功能编号 `FM-05`、`FM-06`、`FM-07`、`FM-08`、`FM-55` 与 `verify-app` 执行；`feature-map.md` 目前没有 ChatUI 与「直接更换上游密钥入口」的独立功能编号，这两处按页面路径、接口与命令给出人工步骤，证据统一存 `aigateway-admin/.local/verify-app/<run-id>/provider-credential/`（不提交、不写口令/令牌/明文密钥）。

## 逐条 AC 覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | 后端 `test_ac1_new_provider_form_omits_credential_ref_and_empty_id_returns_empty_form`、`test_ac1_edit_provider_keeps_existing_credential_ref_and_rule_examples`；前端 `AC-1 对话接入方表单提交按编号生成凭证变量名并保留隐藏默认值`、`AC-1 页面新建向导与编辑抽屉自动生成凭证变量名且无手填字段` | 自动化后端单测（`propose("provider_upsert", {})` 空编号空表单、字段无 `credential_ref` 且无「凭证变量名」标签、按编号生成隐藏 `defaults.credential_ref`、已有接入方预填现状并保留库内值、规则示例与 A2UI 表单组件）+ 前端纯函数与源码接线（`deriveCredentialRef` 四例、`buildChatFormOutcome` 按编号生成/优先隐藏默认值、向导提交 `credential_ref` 与分两步确认、向导/编辑抽屉无凭证变量名输入框）+ 人工验收（页面线 `FM-06`、`FM-07`、`FM-08`、`FM-55`；ChatUI 无独立 FM） | 历史能力基线全绿；变异 M1、M2、M3、M8、M12 均使对应用例失败，见失败证据 2） | 见人工验收步骤 1：`FM-06`/`FM-07`/`FM-08` 新建接入方向导、`FM-55` 编辑已有接入方展示名，以及 ChatUI 新建/修改接入方；证据存 `aigateway-admin/.local/verify-app/<run-id>/provider-credential/AC-1-*` 与对应 `FM-06/`、`FM-07/`、`FM-08/`、`FM-55/` |
| AC-2 | 后端 `test_ac2_set_secret_form_is_password_with_zero_echo_prefill`、`test_ac2_set_secret_plan_response_only_has_hint_and_fingerprint`；前端 `AC-2 对话与页面更换密钥表单均为密码框且提交后清空`；既有网关 `provider_secret_is_sealed_and_never_reaches_audit`（未改动） | 自动化后端表单/接口单测（`secret` 字段 `type=password` 且必填、预填与 A2UI 表单值为空、传参含明文也不回显、计划响应仅 `credential_hint`/`credential_fingerprint`、响应与 `agw.admin` 日志无明文、计划后无应用调用）+ 前端纯函数与源码接线（A2UI 密码框渲染并在提交后清空、页面抽屉两个密码框与打开清空、标题不回显明文）+ 既有网关封存与审计守卫 + 人工验收（页面线 `FM-05`、`FM-55` 入口；ChatUI 无独立 FM） | 历史能力基线全绿；变异 M4、M5、M6、M9、M10 使对应用例失败，见失败证据 2） | 见人工验收步骤 2：`FM-05` 接入方详情与 `FM-55` 抽屉「换密钥」入口、ChatUI 更换上游密钥表单；证据存 `aigateway-admin/.local/verify-app/<run-id>/provider-credential/AC-2-*` 与 `FM-05/`、`FM-55/` |
| AC-3 | 后端 `test_ac3_set_secret_permission_matrix_sensitive_op_and_chat_tool_guard`、`test_ac3_set_secret_apply_requires_reauth_before_write_and_cancel_is_noop`、`test_ac3_unprivileged_roles_cannot_plan_provider_writes`；前端 `AC-3 双线共用计划确认与当前密码二次验证接线` | 自动化后端权限/敏感操作/路由单测（`provider.set_secret` 在 `SENSITIVE_CHANGE_OPS`；`provider_set_secret`/`provider_upsert` 动作均为 `config.write` 且四角色矩阵判定一致；对话工具清单与 `run_tool` 对无权限角色拒绝并提示无权限；计划后取消无应用调用，缺 `X-Reauth-Token` 或无效凭证 403 且不写库，有效二次验证后应用成功；成本管理员/内部只读计划请求 403 `forbidden` `action=config.write`）+ 前端接线（AgentPanel、Providers、ProviderDetail 共用 `PlanApplyDialog`/`ProviderSecretSheet`，二次验证密码框、清空与未填密码禁用确认）+ 人工验收（页面线 `FM-05`、`FM-55`；ChatUI 无独立 FM；记录拒绝提示并对照权限矩阵） | 历史能力基线全绿；变异 M6、M7、M11 使对应用例失败，见失败证据 2） | 见人工验收步骤 3：有权限账号确认/取消、无权限账号双线拒绝与权限矩阵对照；证据存 `aigateway-admin/.local/verify-app/<run-id>/provider-credential/AC-3-*` 与 `FM-05/`、`FM-55/` |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-119-design`；分支：`OntologyAgent/issue-119-design`；本地提交范围：`745247cf..HEAD`（只含测试方案、后端/前端测试与前端测试注册，未改实现、设计或需求正文，未推送）；测试会话全部使用 `TemporaryDirectory` 临时库与临时目录，用后清理，不碰 `.local/` 或 `keys/`。

1）基线运行（AC-1 至 AC-3 能力在 main 已实现，无实现缺失 RED；按规范对历史能力做临时破坏/变异验证）：
- `cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_provider_credential_forms -v`：7 个用例全部通过（`OK`）。
- `cd aigateway-admin && node --test tests/frontend/providerCredentialForm.test.mjs`：4 个用例全部通过；`node --test scripts/check-frontend-pure.mjs`：216 个用例全部通过、0 失败（含新增 4 个）。
- 相关既有单测回归：`tests.backend.test_chat_prefills`、`tests.backend.test_permissions`、`tests.backend.test_api_change`、`tests.backend.test_chat_ops_coverage`、`tests.backend.test_reauth` 共 59 个用例全部通过（`OK`）。
- 管理面后端全量：`cd aigateway-admin && bash scripts/test-backend.sh`：1211 个用例全部通过（`OK`）；管理面前端纯函数全量：`cd aigateway-admin && node --test scripts/check-frontend-pure.mjs`：216 个用例全部通过、0 失败。

2）临时变异验证（每次只改一个实现文件的一处语义，改后运行 `cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_provider_credential_forms` 与 `node --test tests/frontend/providerCredentialForm.test.mjs`，确认新增用例失败；随后用原始字节恢复文件，`shasum -a 256` 与基线一致，`git status --short` 只剩本方案测试文件与前端测试注册）：
- M1 `aigateway-admin/server/chat/forms/config_forms.py`：给 `provider_upsert` 加回 `_field("credential_ref", "凭证变量名")` → 后端 AC-1 两个表单用例失败（表单字段出现 `credential_ref`）；恢复后指纹 `3152241602a28c88ed4b72d3395264ba5fcd841d99308eff43ddd9601bd695eb`。
- M2 `aigateway-admin/server/chat/write.py`：隐藏默认值不再放 `credential_ref`（条件改为 `False`）→ 后端 AC-1 两个用例失败（`defaults` 为空 / 缺隐藏值）；恢复后指纹 `5df0c2cbfbd145e810a9f6f70f22b51b8f2ec88ba809d1eb4efecdc782dc0421`。
- M3 `aigateway-admin/server/chat/prefills/config_prefills.py`：`derive_credential_ref` 恒返回 `WRONG_API_KEY` → 后端 AC-1 两个用例失败；恢复后指纹 `8be568700af62bf3fe94ae3204ec76554b7374205b7d5e81e9d38147d710ac72`。
- M4 `aigateway-admin/server/chat/forms/config_forms.py`：`provider_set_secret` 的 `secret` 字段 `kind` 从 `password` 改为 `text` → 后端 AC-2 表单用例失败（`text != password`）；恢复后指纹同上 `3152241602a28c88ed4b72d3395264ba5fcd841d99308eff43ddd9601bd695eb`。
- M5 `aigateway-admin/server/chat/prefills/config_prefills.py`：`prefill_provider_set_secret` 的 `secret` 改为回显 `args.get("secret")` → 后端 AC-2 表单用例失败（响应含明文探针）；恢复后指纹同上 `8be568700af62bf3fe94ae3204ec76554b7374205b7d5e81e9d38147d710ac72`。
- M6 `aigateway-admin/server/main.py`：从 `SENSITIVE_CHANGE_OPS` 移除 `provider.set_secret` → 后端 AC-2 计划响应、AC-3 二次验证/取消与敏感操作三个用例失败（`reauth.required` 变假、未验证也放行）；恢复后指纹 `a0cdd79c8d98526cc07e9e88673adae226eb852826ab88864ddb59286e3334cc`。
- M7 `aigateway-admin/server/auth/permissions.py`：`provider_set_secret` 动作由 `config.write` 改为 `config.read` → 后端 AC-3 权限矩阵/工具清单用例失败；恢复后指纹 `ff785a91f015ff67649fd5f66f6d00560967e481ca09d2f85722a052d8d98c04`。
- M8 `aigateway-admin/src/lib/providers.ts`：`deriveCredentialRef` 恒返回 `WRONG_API_KEY` → 前端 AC-1 对话提交与向导两个用例失败；恢复后指纹 `5b67734d02d36a88d69d1330110503c43b3d1cea36350679ce4d451cf7fd1d99`。
- M9 `aigateway-admin/src/components/app/a2ui/A2uiSurface.tsx`：密码框提交后不再清空（写回原值）→ 前端 AC-2 用例失败；恢复后指纹 `596d1b45d83cdcc36ee21dc3cb230d9673d851de0bca7d3b20c9ded6f9b95f1e`。
- M10 `aigateway-admin/src/components/app/ProviderSecretSheet.tsx`：把两处 `type="password"` 的第一处改成 `type="text"` → 前端 AC-2 用例失败（密码框数量不足/源码断言失败）；恢复后指纹 `66b47d47da2cc542bf9df61ce7b7ee55a11baf896ac11ea69738af4a45a5d59a`。
- M11 `aigateway-admin/src/components/app/PlanApplyDialog.tsx`：未填当前密码的禁用条件改为恒不命中 → 前端 AC-3 接线用例失败；恢复后指纹 `eed3ea80cfd656fae6da6435896e073d79c2154f5a810367150e42f601c59980`。
- M12 `aigateway-admin/src/lib/providerWizardOps.ts`：向导提交 `credential_ref` 写死为空串 → 前端 AC-1 向导用例失败；恢复后指纹 `fd590914f3bbb94b3506826ff7be32ac1e7f4b693435fa152ac4085d3a70e48b`。

## 人工验收步骤

需要的验收账号与环境：以运维工程师交付评论写明的测试环境 slot 为准（slot1 管理面 `http://127.0.0.1:8790`/网关 `http://127.0.0.1:18081`，slot2 管理面 `http://127.0.0.1:8792`/网关 `http://127.0.0.1:18091`）；先确认 `curl -fsS http://127.0.0.1:<slot 管理面端口>/api/health` 返回 200 且 `admin_db_ready=true`。平台管理员/运维账号在启动测试环境的同一检出（工作树）仓库根目录按 `docs/environments.md`「验收账号」命令 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 取得 `UAT_ADMIN_LOGIN` 与 `UAT_ADMIN_PASSWORD` 登录；另准备一个无 `config.write` 权限的内部只读或成本管理员账号（通过现有账号入驻/邀请流程在测试环境创建，口令只放安全位置）。口令、Cookie、令牌、测试密钥明文不写入证据、日志、截图或 Issue 评论。**前提数据**：记录一个既有接入方（如 `deepseek`）的展示名、当前 `credential_hint`、`credential_fingerprint` 与 `credential_ref` 原值；准备每次唯一的测试密钥字符串（如 `sk-verify-119-<run-id>`，不得使用真实密钥），验完不落任何测试密钥明文到版本库。页面线先执行 `node aigateway-admin/scripts/verify-app.mjs --plan docs/test/119-provider-credential.md --ac AC-1`（可另按 AC-2/AC-3 的 `FM-05`、`FM-55` 只读预检），证据在 `aigateway-admin/.local/verify-app/<run-id>/FM-05/`、`FM-06/`、`FM-07/`、`FM-08/`、`FM-55/`；ChatUI 与更换密钥入口无独立 FM 条目，按以下页面路径/命令操作，证据另存 `aigateway-admin/.local/verify-app/<run-id>/provider-credential/`。

1. **AC-1 新建/修改接入方自动生成凭证变量名（双线）**：
   - 页面线：用平台管理员登录管理面 → `/providers` 点「新增接入方」走 `FM-06`/`FM-07`/`FM-08` → 选模板进入第二步，核对表单只有「编号」「展示名」「密钥」等字段，**没有**要求手填的「凭证变量名」；填测试专用编号 `verify-119-<run-id>`、展示名与测试密钥（密钥输入是密码框、不截图明文）→ 点「预览变更」核对确认卡与分段确认（第 1 段创建接入方，第 2 段配置密钥与线路）→ 确认应用等待「已落库」；核对接入方清单/详情出现新接入方，`GET /api/providers` 返回该接入方 `credential_ref` 符合编号规则（如 `verify-119-abc` → `VERIFY_119_ABC_API_KEY`）。再用 `FM-55` 编辑一个已有接入方，只改展示名并确认应用，核对抽屉表单无凭证变量名输入框、`GET /api/providers` 中该接入方 `credential_ref` 与修改前一致。
   - ChatUI：打开右侧 Agent 面板，用「帮我新建接入方」触发 `propose_provider_upsert`（或直接调用工具 `propose_provider_upsert` 不传编号），核对出空编号的空表单且无「凭证变量名」字段；填 `verify-119-chat-<run-id>` 与展示名后点「出变更计划」，核对确认卡与提交的计划请求首条 `provider.upsert` 带自动生成的 `credential_ref`（`VERIFY_119_CHAT_<RUN_ID>_API_KEY` 规则一致），表单里无该字段可编辑；再对已有接入方触发 `propose_provider_upsert`，核对预填展示名等现状，取消后无落库、再确认修改展示名成功且 `credential_ref` 保持库内原值。
   - 期望：两条线均无手填凭证变量名字段，自动生成值与编号规则一致，空编号可出空表单，已有接入方预填并保留原 `credential_ref`，创建/更新成功且页面列表与详情显示正确。证据：`AC-1-page-new-form.png`、`AC-1-page-new-applied.png`、`AC-1-page-edit-applied.png`、`AC-1-chat-new-form.png`、`AC-1-chat-plan-card.png`、`AC-1-chat-edit-prefill.png`、`GET /api/providers` 前后响应 JSON（脱敏，不含密钥明文）与 `FM-06/`/`FM-07/`/`FM-08/`/`FM-55/` 预检产物；通过标准：截图/响应逐项满足上述期望且无凭证变量名手填控件。
2. **AC-2 更换上游密钥密码框与零回显（双线）**：
   - 页面线：进入既有接入方详情（`FM-05`）→ 点顶部「换密钥」（或清单卡片操作菜单「换密钥」），核对抽屉「密钥」「再输一遍」两个输入框均为密码框遮罩显示；输入唯一测试密钥字符串两次，点「预览变更」→ 核对确认框中改了什么只显示 `provider.set_secret` 与接入方编号，不出现明文，接口 `POST /api/change/plan` 返回的 `report.changes[0].after` 只有 `credential_hint`、`credential_fingerprint`，响应正文不含测试密钥字符串；核对二次验证输入当前密码后「确认并应用」，期望应用成功并自动重载、落库结果与详情页显示新掩码与指纹、密钥状态为「密钥已存库」；提交后输入框清空；再执行一次并点「取消」，核对无应用调用、接入方密钥掩码/指纹与变更记录无变化。用 `grep -F '<测试密钥>'` 检索管理面日志、变更记录/审计与新响应 JSON，均 0 命中（记录检索命令与结果文件）。
   - ChatUI：触发 `propose_provider_set_secret`（或说「给 <接入方> 更换上游密钥」），核对表单「上游密钥（密码框）」输入框为密码框、只读展示当前掩码与指纹；填唯一测试密钥后点「出变更计划」，核对确认卡、计划响应与页面不出现明文；取消一次确认无变化；再次确认时输入当前密码完成二次验证，核对落库成功、接入方状态更新并重载、提交后表单密码框为空；用同一唯一测试密钥字符串检索接口响应、管理面日志、审计记录与页面文本，0 命中。核对新建接入方与首次设置密钥仍分两步（`AC-1` 第 1 步建接入方落库后再通过本表单设置密钥），未合并为一次提交。
   - 期望：两线输入框均密码框遮罩，提交后清空；确认卡/计划响应/页面/日志/审计只有掩码与指纹、无明文；二次验证生效且落库成功、取消零变化。证据：`AC-2-page-secret-form.png`、`AC-2-page-plan-card.png`、`AC-2-page-applied.png`、`AC-2-chat-secret-form.png`、`AC-2-chat-plan-card.png`、`AC-2-plan-response.json`、`AC-2-audit-changes.json`、`AC-2-secret-grep.txt`（逐项 0 命中）及 `FM-05/`/`FM-55/` 预检产物；通过标准：各检索 0 命中、掩码/指纹存在且与落库一致、二次验证与取消行为符合期望。
3. **AC-3 敏感操作受控与双线权限一致（双线）**：
   - 有权限账号（平台超管或运维，具备 `config.write`）：分别在 ChatUI 与页面线执行更换密钥，核对确认框出现「当前密码（敏感操作二次验证）」密码框、未填当前密码前「确认并应用」不可点击；直接调用 `POST /api/change/apply` 不带 `X-Reauth-Token` 期望 403 `reauth_required` 且 `ops` 含 `provider.set_secret`、不落库；输入错误密码期望 401 `invalid_credentials` 且不落库；取消确认核对数据库前后状态（`credential_hint`、`credential_fingerprint`、`credential_mode`、变更记录）零变化；正确当前密码确认后落库成功并重载，审计记录含操作者与原因且无明文；两条线结果与审计口径一致。
   - 无权限账号（内部只读或成本管理员，权限矩阵 `config.write` 禁止）：页面线确认接入方清单操作菜单不可见，或从详情页尝试「换密钥」提交时被拒绝并显示无权限提示（`403 forbidden`，`action=config.write`）；ChatUI 工具清单不含 `propose_provider_upsert`/`propose_provider_set_secret`，直接调用工具返回「当前账号没有该工具权限」；两条线均无法落库且拒绝提示不含任何凭证信息；对照 `GET /api/auth/permissions` 或权限对照页核对 `config.write` 仅 `platform_admin`、`ops` 允许，`cost_admin`、`internal_readonly` 等禁止，与拒绝结果一致。
   - 期望：取消零变化、未验证拒绝、无权限双线被拒且口径一致、审计一致。证据：`AC-3-reauth-dialog.png`、`AC-3-apply-no-reauth.json`、`AC-3-apply-bad-password.json`、`AC-3-cancel-diff.txt`、`AC-3-unprivileged-chat-tool.json`、`AC-3-unprivileged-plan.json`、`AC-3-permission-matrix.json` 与 `FM-05/`/`FM-55/` 预检产物；通过标准：所有负例无落库、正例成功、拒绝提示与权限矩阵一致且无凭证信息泄露。验收后恢复被修改的既有接入方展示名（如改过），停用/清理测试接入方 `verify-119-*` 与测试线路，确认测试环境恢复原状。

## 检索证据

- `gh issue view 119 --repo OntologyAgent/ai-gateway --json title,body,comments`｜Issue #119 正文（AC-1 至 AC-3、双线说明、设计不需要理由）、故事审核 PASS 评论 8209006877 与设计审核 PASS 评论 8210640291/状态变更 8210645181｜2026-12-30
- `rg -n "provider_upsert|provider_set_secret|credential_ref|derive_credential_ref|SENSITIVE_CHANGE_OPS" aigateway-admin/server aigateway-admin/src aigateway-admin/tests gateway/src/admin_apply`｜实现与既有测试位置｜main `745247cfd1f218bc18232e9913c7b4cf27065b9d`｜2026-12-30
- `/Users/luofisher/.orca/process-rules/test-plan.md`、`workflow.md`、`feature-map.md`、`/Users/luofisher/.orca/bots/bot-7/SOUL.md`｜测试方案格式、AC 覆盖与角色边界、FM-05/06/07/08/55 功能编号｜2026-12-30 只读读取
- `docs/conventions/README.md`、`admin-python.md`、`frontend.md`｜后端/前端测试与验证规范｜main `745247cf`｜2026-12-30
- 参考实现：本故事为纯内部凭证管理，不涉第三方 API 协议或外部平台行为，无需官方一手依据；未查阅外部参考实现。
