# #239 身份模型与密钥写表单整行预填测试方案

## 基本信息

- 关联议题：#239（需求，P1，v0.3.0）
- 分支：`OntologyAgent/issue-239-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-239-design`
- 设计文档：`docs/design/239-identity-key-write-forms.md`（设计提交 `b0fc8b5bb0a8a4208e78b904adef634f356441af`，SHA-256 `ae2f1b6899dec3460d05a2a0a909895dc498b859eb7ea11ddc8b539f55799409`）
- 测试范围：覆盖 AC-1 至 AC-3。
  - 实现缺口（对话线）：`key_set_allowed_models` 对话表单出表前按密钥编号回读身份库当前 `allowed_models`，列值 NULL/空串回填空串，合法 JSON 字符串数组按 `, ` 拼接；未给编号、密钥不存在、身份库未接/不可读、缺 `allowed_models` 列、坏 JSON 或非字符串数组均明确拒绝且不出空表；调用参数显式带 `allowed_models` 时仍以参数为准。页面线密钥「模型」弹窗与编辑抽屉已预填并提交同一操作。
  - 历史守卫（当前已实现，测断言补强并做变异验证）：身份对象写表单全生命周期与停用对象整行预填保留 `enabled=false`、显式启用才启用；密钥表单回读现状与非法轮换拒绝（停用/封禁/已过期）；可用模型校验与未知模型拒绝；角色可见性与工具直接调用拒绝，既有身份/密钥读工具不回归；敏感操作二次验证不可绕过、取消零变化；一次性密钥明文只经 `onSecret` 交付、不进对话历史/日志/工具结果。
- 不测范围：不改数据模型、归属规则、权限矩阵、写操作字段、页面表单布局/确认卡样式与二次验证策略；不测文档中「主体」旧术语归档；不连真实上游/生产环境；浏览器回归脚本与测试环境集成验证按人工验收步骤在测试环境执行。
- 测试框架与模拟(Mock)策略：
  - `aigateway-admin/tests/backend/test_identity_key_write_forms.py`：`unittest` + 临时 SQLite 管理库（`AuthStore.initialize()`）、身份库（用户/组织/成员关系/团队/项目/Agent/密钥，含启用、停用、封禁、过期、坏 `allowed_models` 值）、登记库（模型 `m-alpha`/`m-beta`/`m-gamma`）、用量库；`mock.patch.object(main, "ADMIN_DB"/"KEYS_DB"/"REGISTRY_DB"/"USAGE_DB")` 注入路径。敏感操作二次验证用真实 `httpx.ASGITransport(main.app)` 走 `/api/change/plan` 与 `/api/change/apply`，假的 `_run_admin` 只记录调用不执行网关二进制。所有临时目录由 `TemporaryDirectory` 清理，不读 `.local/` 或 `keys/`。
  - `aigateway-admin/tests/frontend/identityKeyWriteForms.test.mjs`：`node --test` 纯函数与源码接线断言，登记进 `scripts/check-frontend-pure.mjs`。用 `buildChatFormOutcome` 验证对话表单提交（停用对象 `enabled=false`、显式启用、可用模型名单保留与清空、轮换两操作、后缀操作）；装载 `src/lib/changes.ts` 用内存 `fetch` 模拟 `/api/auth/reauth`、`/api/change/apply`，断言一次性明文只回调 `onSecret` 且不在结果里、二次验证凭证随 `X-Reauth-Token` 发送；读取 `Keys.tsx`、`KeyEditSheet.tsx`、`PlanApplyDialog.tsx`、`AgentPanel.tsx` 核对两线预填与确认接线。

## 逐条验收条件（AC）覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | 后端 `test_disabled_identity_objects_prefill_keeps_enabled_false`、`test_identity_write_forms_cover_lifecycle_and_reject_bad_targets`；前端 `AC-1 对话身份表单提交停用对象保留 enabled=false，显式启用才为 true` | 自动化后端单测（用户/团队/项目/Agent/组织/成员关系写表单全生命周期回读与缺失目标拒绝；停用对象预填 `enabled=false` 且表单复选框 `false`，仅改展示名仍停用，显式启用才启用；新建对象默认启用）+ 前端纯函数（提交操作保留 `enabled:false` 与整行字段） | 历史守卫，当前通过；变异验证见失败证据 2） | 见人工验收步骤 1（FM-01 登录；页面 FM-26～FM-35；ChatUI 无功能地图编号） |
| AC-2 | 后端 `test_key_set_allowed_models_prefill_reads_current_models_and_form_value`、`test_key_set_allowed_models_prefill_fails_closed_on_missing_key_or_db`、`test_key_set_allowed_models_prefill_fails_closed_on_missing_column_or_bad_value`、`test_key_allowed_models_validation_and_plan_reject_unknown_model`、`test_key_lifecycle_forms_prefill_current_state_and_reject_illegal_rotate`、`test_key_plaintext_never_leaks_to_chat_logs_or_tool_results`；前端 `AC-2 对话可用模型表单按预填现状提交且与页面两线预填一致`、`AC-2 对话轮换表单产出新签与宽限到期两个操作，非法宽限被拒`、`AC-2 一次性密钥明文只交给 onSecret，不留在 apply 结果里` | 自动化后端单测（对话可用模型预填回读 JSON 名单、NULL/空串/空列表回空、显式参数优先；缺编号/缺密钥/缺身份库/库损坏/缺列提示 `admin migrate --keys`/坏 JSON 与非字符串数组失败关闭；模型存在性跨库校验；密钥备注/别名/到期/封禁/解封/删除/轮换预填与停用/封禁/过期/参数非法拒绝；日志与工具结果脱敏零明文）+ 前端纯函数、`fetch` 模拟与源码接线（可用模型预填不误清空、页面与对话同用 `key.set_allowed_models`、轮换生成 `key.create` + `key.set_expiry`、明文只走 `onSecret`） | 实现缺失导致 RED 见失败证据 1）；历史守卫变异见失败证据 2） | 见人工验收步骤 2（FM-01 登录；FM-18～FM-21 密钥页；ChatUI 无功能地图编号） |
| AC-3 | 后端 `test_write_permissions_visibility_and_direct_guard_match_action_matrix`、`test_sensitive_identity_and_key_ops_require_reauth`、`test_sensitive_apply_requires_reauth_and_cancel_leaves_no_change`；前端 `AC-3 敏感操作二次验证凭证随 apply 请求头发送，验证前不调用 apply` | 自动化后端单测（平台超管/运维/成本管理员/内部只读的身份与密钥写工具可见性与直接调用拒绝；身份/密钥读工具对内部角色可用、内部成员被拒且读数据正常；敏感操作清单与 `/api/change/plan` 返回二次验证要求、`/api/change/apply` 无凭证/错凭证 403、凭证一次性使用、仅预览不落库）+ 前端行为与源码接线（二次验证先调 `/api/auth/reauth`，凭证随 `X-Reauth-Token` 发送；确认框未输入密码不调 `applyChange`） | 历史守卫，当前通过；变异验证见失败证据 2） | 见人工验收步骤 3（FM-01 登录；页面 FM-18～FM-35；ChatUI 无功能地图编号） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-239-design`；分支：`OntologyAgent/issue-239-design`；本地提交范围：`b0fc8b5b..HEAD`（只含测试方案、失败测试与前端测试注册，未改实现、设计、需求正文或状态标签，未推送）。

1）实现缺失导致的失败（RED）：在 `aigateway-admin/` 下执行 `.venv/bin/python -m unittest tests.backend.test_identity_key_write_forms -v`，11 个用例中 8 个通过、3 个失败（均为新行为断言）：

- `test_key_set_allowed_models_prefill_reads_current_models_and_form_value`：`{'id': 'k-active', 'allowed_models': ''} != {'id': 'k-active', 'allowed_models': 'm-alpha, m-beta'}`（对话表单未回读身份库现状，空表提交会清空已有模型限制）。
- `test_key_set_allowed_models_prefill_fails_closed_on_missing_key_or_db`：`{'id': '', 'allowed_models': ''} is not None`（未给编号仍出空表，未返回「要给密钥编号」；缺密钥/缺库同样不拒绝）。
- `test_key_set_allowed_models_prefill_fails_closed_on_missing_column_or_bad_value`：`{'id': 'k-bad-json', 'allowed_models': ''} is not None : k-bad-json`（坏 JSON 被静默当作「不限」出表，未失败关闭；缺列也不提示迁移）。

2）历史守卫能力（基线 8 个后端用例与 5 个前端用例通过）的临时变异验证；每次变异后运行对应用例确认失败，再还原原文件并核对 `sha256sum` 指纹：

- 停用对象预填保留 `enabled`：临时把 `server/chat/prefills/identity_prefills.py` 的 `prefill_user_upsert` 已有行分支 `"enabled": bool(row.get("enabled"))` 改为 `True` → `test_disabled_identity_objects_prefill_keeps_enabled_false` 失败：`AssertionError: True is not false : user_upsert`。还原后指纹 `ddec485bc9bd8148f306e9b850fa1fd5c44bc9d4febafefd79cb74cd476003cb`。
- 非法轮换拒绝：临时把 `server/chat/prefills/config_prefills.py` 的 `if not row.get("enabled"):` 改为 `if False and not row.get("enabled"):` → `test_key_lifecycle_forms_prefill_current_state_and_reject_illegal_rotate` 失败：`AssertionError: True is not false`（停用密钥被允许出轮换表单）。还原后指纹 `8be568700af62bf3fe94ae3204ec76554b7374205b7d5e81e9d38147d710ac72`。
- 可用模型跨库校验：临时把 `server/system/catalog_governance.py` 的 `key.set_allowed_models` 分支 `if exists is None:` 改为 `if False and exists is None:` → `test_key_allowed_models_validation_and_plan_reject_unknown_model` 失败：`'可用模型不存在：m-missing' not found in ''`。还原后指纹 `b0dfb8ed2cb5eef48ff56323652a11446a25ecad005ea4e94ad6f89933bb748c`。
- 对话日志脱敏：临时把 `server/chat/logs.py` 的 `safe_answer = redact_text(answer or "")` 改为 `safe_answer = answer or ""` → `test_key_plaintext_never_leaks_to_chat_logs_or_tool_results` 失败：明文哨兵值出现在 `chat_turn_logs` 回答字段。还原后指纹 `3195a8dace5e0a88a1f31c6b8da0aa80efa1a6976a3cda2f7e9a3fb8a2ff065c`。
- 写工具权限与直接调用守卫：临时把 `server/chat/routes.py` 的 `_tool_allowed` 返回值改为 `True` → `test_write_permissions_visibility_and_direct_guard_match_action_matrix` 失败：`AssertionError: True != False : ('ops', 'propose_key_create')`。还原后指纹 `cff6065f4bd4a644e85af64454c753766d0e61c8bcd0cde829f25b30f6178a29`。
- 敏感操作二次验证：临时把 `server/system/change_routes.py` 的 `if sensitive:` 改为 `if False and sensitive:` → `test_sensitive_apply_requires_reauth_and_cancel_leaves_no_change` 失败：`AssertionError: 200 != 403`（无凭证直接应用成功）。还原后指纹 `940353e8bf6bc90bdebdeb552b7cb265cb8700de75268be315ec776cacde9efa`。
- 一次性明文只走回调：临时删除 `aigateway-admin/src/lib/changes.ts` 的 `delete body.secret;` → 前端 `AC-2 一次性密钥明文只交给 onSecret，不留在 apply 结果里` 失败：`apply 返回值不应保留 secret 字段`。还原后指纹 `f2560c46f6fc6e592c4556cbd5ea883fed04672f2b4d57483587668868c0a49f`。
- 可用模型提交不清空：临时把 `aigateway-admin/src/lib/chatFormOps.ts` 的 `keySetAllowedModels` 返回 `allowed_models: []` → 前端 `AC-2 对话可用模型表单按预填现状提交且与页面两线预填一致` 失败（`AssertionError: Expected values to be strictly deep-equal`）。还原后指纹 `dd521dac749fc91c5d43185a21524bc0c10f092a794abf0ce0b3a5b40ba3ede2`。
- 还原后实现文件 `git diff` 为空、`git status --short` 仅剩本议题测试方案/测试文件与前端测试注册；前端全量纯函数测试 `node --test scripts/check-frontend-pure.mjs` 224 通过 0 失败；既有相关后端回归 `.venv/bin/python -m unittest tests.backend.test_chat_prefills tests.backend.test_identity_model_api tests.backend.test_chat_ops_coverage tests.backend.test_permissions tests.backend.test_reauth tests.backend.test_chat_logs tests.backend.test_identity_change_flow` 75 个用例通过。

## 人工验收步骤

只在测试环境执行：环境地址、slot 编号、镜像、可控假上游接入方式与恢复步骤一律以运维交付评论为准（不默认 8790/18081）。验收账号按 [docs/environments.md](../environments.md)「验收账号」的只读命令 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 在启动测试环境的同一工作树根目录取得，经页面输入或环境变量提供；口令、Cookie、令牌、密钥明文不写入证据、日志、截图或评论。管理面功能地图没有 ChatUI 对话面板条目，登录用 `FM-01`（可执行 `node aigateway-admin/scripts/verify-app.mjs --feature FM-01` 留登录证据）；页面只读预检分别可执行 `node aigateway-admin/scripts/verify-app.mjs --feature FM-26,FM-28,FM-30,FM-32,FM-34,FM-18`（用户/团队/项目/Agent/组织清单与密钥列表），也可按方案批量执行 `node aigateway-admin/scripts/verify-app.mjs --plan docs/test/239-identity-key-write-forms.md --ac AC-1`（路径按验收实际 AC 替换）。ChatUI 与写操作证据保存到 `aigateway-admin/.local/verify-app/<run-id>/chat-239/<AC>/`（界面截图、脱敏后的接口返回/审计记录、日志检索摘要、数据库或身份库前后对照），证据不提交版本库。

1. **AC-1 身份模型对象双线全生命周期与停用状态保留**
   - 前提：准备测试专用用户、团队、项目、Agent、组织及成员关系（含至少 1 个已停用对象、1 个被密钥引用的对象以便验证删除冲突）；记录操作前身份库相关行（账号/组织/团队/项目/Agent/成员关系与启用状态）。
   - 页面线：登录管理面（FM-01），分别打开用户/团队/项目/Agent/组织页面（FM-26～FM-35）完成新建、修改展示名/属性、停用、启用、删除以及组织/团队增加与移除成员；对停用对象只改展示名提交，确认对象仍为停用；显式启用后才启用；尝试删除被密钥/成员关系引用的对象，期望后端拒绝且页面显示可读原因；保存每步截图、接口返回与操作后身份库行对照。
   - 对话线：打开右侧 Agent 面板，用自然语言要求对同一批对象执行相同操作；打开对话表单核对已有对象整行预填当前值（停用对象「启用」复选框为未勾选/`false`），只改展示名提交后核对对象仍停用，显式勾选启用后才启用；删除或约束冲突提交时核对确认界面/结果提示后端原因；对照页面线与对话线结果、审计记录与数据库前后数据一致。
   - 通过标准：两条线均可完成上述操作且结果与审计一致；整行预填带出现状，停用对象默认保持停用，仅显式启用才启用；删除/约束冲突被拒并显示原因；无越权或误启用。证据：两线截图、表单预填对照、接口返回、身份库前后行、审计记录。

2. **AC-2 密钥生命周期、轮换与零明文残留**
   - 前提：准备测试专用启用密钥、停用密钥、已封禁密钥、已过期密钥及归属对象（用户/团队/项目/Agent/组织），记录操作前密钥行（不含明文）。发测试密钥时明文只临时写到本机临时内存/文件用于验证，不截图、不贴评论。
   - 页面线：登录后打开虚拟 Key 列表与详情（FM-18、FM-19），按需执行签发（FM-20）、吊销（FM-21）及密钥编辑/「模型」弹窗：核对打开编辑抽屉与模型弹窗时已带出当前可用模型；完成签发、吊销、轮换（设置宽限期）、封禁/解封、改备注/别名/到期/可用模型；对停用、封禁、已过期密钥尝试轮换，期望被拒并显示原因；敏感操作（签发/吊销/到期/封禁/解封/删除）核对二次验证输入当前密码，取消或错误密码不落库且零变化；签发成功时明文只在当次结果卡显示一次；保存截图、接口返回、审计与密钥库状态对照。
   - 对话线：在 Agent 面板分别要求打开已有密钥的「限制可用模型」表单并核对可用模型字段已预填当前名单（如 `m-alpha, m-beta`），原样提交确认不会误清空；留空提交才清空为不限制；对不存在密钥要求修改可用模型，期望明确拒绝且不出空表单（缺列/坏值场景另见自动化失败证据）；再完成签发、吊销、轮换并设宽限期、封禁/解封、改备注/别名/到期/可用模型；对停用、封禁、已过期密钥尝试轮换，期望被拒并说明原因；敏感操作核对二次验证提示与取消零变化；用唯一测试密钥/明文哨兵在 ChatUI 历史、`GET /api/chat/logs`（或管理面对话日志页）与网关/管理面日志中检索，期望零命中，明文只在当次结果卡出现。
   - 通过标准：两条线操作与审计一致并遵守归属规则；轮换生成新密钥并给旧密钥设宽限期，明文仅显示一次且不入历史/日志；非法轮换被拒且原因可读；二次验证生效；取消零变化。证据：两线截图、脱敏接口返回、审计与密钥库状态对照、明文哨兵检索结果。

3. **AC-3 权限、预填与敏感操作边界一致**
   - 前提：准备平台超管账号与运维、成本管理员、内部只读等内部角色账号（按权限矩阵配置），同一账号可访问管理面页面与 ChatUI；准备停用对象与带 `allowed_models` 的已有密钥。
   - 角色可见性与直接调用：以各内部角色登录，检查身份对象页（FM-26～FM-35）与密钥页（FM-18～FM-21）写入口可见性，并在 ChatUI 中检查身份/密钥写操作工具是否可见；用非平台管理员账号（无对应写权限）直接调用写接口或对话工具（如 `/api/change/plan` 提交身份/密钥写操作、对话工具 `propose_key_set_allowed_models`/`propose_user_upsert`），期望两条线均不可见或被拒并给出权限原因；核对平台超管两线可用；保存角色×操作可见性对照表与拒绝响应。
   - 预填与二次验证：用平台超管打开停用对象写表单（对话与页面），核对整行预填中启用状态为未启用/`false`，仅改展示名提交后仍停用；打开已有密钥可用模型表单核对两条线均带出当前名单；执行敏感操作（如吊销/删除/改到期/封禁），分别核对不输入密码、错密码、取消、凭证重复使用时被拒且不落库，页面与对话共用同一确认与二次验证流程不可绕过。
   - 回归：核对既有身份与密钥只读页面及读工具（用户/团队/项目/Agent/组织/密钥列表与详情）在权限内正常展示数据且不出现明文/哈希；证据保存角色矩阵、预填对照截图、拒绝响应与二次验证结果。
   - 通过标准：页面可执行的写在 ChatUI 按相同权限可见/执行；无权限角色两条线均不可见且直接调用被拒；整行预填与可用模型预填两线一致且不误启停用对象；敏感操作二次验证不可绕过；既有读行为不回归。证据：角色对照表、两线截图、直接调用拒绝记录、二次验证结果、读页面/读工具接口返回。

## 检索证据

- `rg | rg -n "prefill_key_set_allowed_models|key_set_allowed_models|allowed_models|prefill_user_upsert|prefill_team_upsert|prefill_project_upsert|prefill_agent_upsert" aigateway-admin/server aigateway-admin/tests aigateway-admin/src` | 仓库实现、测试与前端 | 现有实现 `v12_prefills.py:97-103` 只回显参数不读身份库；`identity_prefills.py` 身份对象预填回读 `enabled`；现有测试 `test_chat_prefills.py` 仅断言参数透传，无停用对象预填与可用模型回读断言；前端 `Keys.tsx`/`KeyEditSheet.tsx` 已预填并提交 `key.set_allowed_models`，`chatFormOps.ts` 负责拼装同操作 | 2026-12-30
- `rg | rg -n "对话|ChatUI|Agent 面板" /Users/luofisher/.orca/process-rules/feature-map.md` | 本机功能地图 | 无 ChatUI 对话面板条目；登录为 FM-01，身份对象页为 FM-26～FM-35，密钥页为 FM-18～FM-21；人工步骤按议题双线说明执行 | 2026-12-30
- 读文件 | `docs/design/239-identity-key-write-forms.md`、`/Users/luofisher/.orca/process-rules/test-plan.md`、`workflow.md`、`feature-map.md`、`docs/conventions/admin-python.md`、`clean-code.md` | 已审设计、流程真源与工程规范 | 确认预填补齐契约（读身份库、失败关闭、缺列迁移提示、参数优先）与测试方案格式、AC 覆盖表、RED/变异证据、人工步骤、verify-app 引用要求 | 2026-12-30
- 读文件 | `aigateway-admin/server/chat/write.py`、`routes.py`、`logs.py`、`server/auth/permissions.py`、`server/system/change_routes.py`、`server/system/change_flow.py` | 管理面后端 | 确认写表单 `propose` 仅出表单、工具权限走动作矩阵、日志脱敏、敏感操作清单与 `/api/change/plan`/`apply` 二次验证链路，作为历史守卫的验证依据 | 2026-12-30
