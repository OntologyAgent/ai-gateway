# #235 写操作统一确认卡与确认层测试方案

## 基本信息

- 关联议题：#235（需求，P1，v0.3.0）
- 分支：`OntologyAgent/issue-235-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-235-design`
- 设计文档：`docs/design/235-unified-write-confirmation.md`（设计提交 `9d84f048c486f2c113201e83382b24acb203758a`，SHA-256 `9fedccdcf9662325bd6e77a0f836bde31d6d015328d34680ce64b30099af42d4`）
- 测试范围：覆盖 AC-1 至 AC-3。管理面后端新增 `POST /api/confirm/preview` 三项投影、确认令牌门禁、`/api/change/plan` 的 `confirm` 与缺项阻断、19 条独立写路由的 `X-Confirm-Token` 一次性/作用域绑定/过期/已消费校验、`write_confirmed` 统一确认审计与 `/api/changes`、`/api/auth/events` 查询、二次验证不可绕过、重载失败区分与重试；管理面前端共享确认卡 `ActionConfirmDialog`、共享预览客户端 `src/lib/confirm.ts`、ChatUI（`AgentPanel`、`chatFormOps`）与页面（告警、系统备份、账号、上游跟踪、成本分摊、订阅生命周期、重载入口）与计划卡（含接入方详情模型同步）接线与执行客户端令牌传递。
- 不测范围：不改数据面 Rust 与网关二进制执行逻辑；不改价格/订阅/密钥已有确认卡字段与文案（不回归其字段内容）；敏感操作清单扩充归 #240、字段校验归 #237；不测对话模型流式与日志；不做真实浏览器自动化（界面与两线一致性按人工验收步骤执行）。既有直接调用 19 条独立写路由与旧 `chatFormOps` 直接执行结果的后端单测、前端纯函数用例在新契约下需迁移（先预览再带令牌 / 动作描述符），本提交只新增用例与方案，迁移在实现 PR 中由测试工程师按开发反馈统一修订。
- 测试框架与模拟(Mock)策略：
  - `aigateway-admin/tests/backend/test_unified_write_confirm.py`：`unittest.IsolatedAsyncioTestCase` + `httpx.ASGITransport(app=server.main.app)`，临时 SQLite 管理库/登记库/身份库/用量库（`TemporaryDirectory` 自动清理）；补丁 `_session`、`_role_of`、`_run_admin`、`_gateway_reload`、`_record_reload`、`_forward`、`lifecycle.run_once` 与 `_plans`，不访问网络与真实库。自动发现的测试文件，无需额外注册。
  - `aigateway-admin/tests/frontend/unifiedWriteConfirm.test.mjs`：`node --test` 源码接线断言，注册进 `scripts/check-frontend-pure.mjs`（与现有前端纯函数测试一致）；实现缺失时逐条失败。
  - 服务端契约（测试断言依据）：`POST /api/confirm/preview` 请求体 `{kind, target, params}`（`kind` 为 20 个写操作 kind；`target` 必填非空标识；`params` 为非敏感规范化参数对象），会话必需（未登录 401），未知 kind 或缺少 target 返回 400/422，权限复用执行路由动作判定（无权 403）；成功 200 返回 `{confirm: {what, model_groups, reload, confirmable, missing}, confirm_token}`，`confirmable=true` 时才签发一次性令牌（TTL 600 秒，按 `time.time()` 判定），`confirmable=false` 时无令牌；预览不写库、不写审计、不调网关。代表操作目标：告警渠道/规则用记录编号、账号用账号编号、成本分录用账期、重载用 `gateway`、备份用 `backups`、订阅生命周期用 `subscriptions`；`what` 写明动作与目标，`model_groups` 统一「不涉及（原因）」或模型组名单，`reload` 对重载写「需要…」、其余写「不需要重载…」。计划链路 `/api/change/plan` 返回新增 `confirm`；缺 `what`（无改动）/`model_groups`（影响面不可用）/`reload`（缺 `reload_required`）任一为空时 `confirmable=false`、`change_token=null`、不写入 `_plans`、`/api/change/apply` 无法执行。19 条独立写路由在会话与权限检查之后、执行之前校验并消费请求头 `X-Confirm-Token`，失败返回 403/422 且错误码为 `confirm_required` / `confirm_invalid` / `confirm_expired` / `confirm_scope_mismatch` / `confirm_consumed`，令牌绑定账号、会话、kind、target 与 params 摘要（口令等敏感字段不参与摘要），失败重试需重新预览；确认执行后写 `admin_auth_events` 的 `write_confirmed` 事件（`method=kind`、`result=success`、`actor_id`、`source_ip`、`user_agent`、`detail={kind,target,what,model_groups,reload,execution_ref,reload_ok}`，不含口令、密钥、令牌、密文），计划类由 `/api/change/apply` 写，独立类由确认门禁写，两边 detail 字段一致；`GET /api/auth/events?event=write_confirmed` 可查，`GET /api/changes` 合并只读投影（`source=admin_auth_events`）并遵守 `audit_filter`（运维仅配置类可见、看不到权限类）。前端共享契约：`src/lib/confirm.ts` 导出 `previewConfirm` 并调用 `/api/confirm/preview`，执行客户端接受 `confirmToken` 并以 `X-Confirm-Token` 头发送；`src/components/app/ActionConfirmDialog.tsx` 导出 `ActionConfirmDialog`（三项标签、`confirmable`/`missing`、`reauth` 密码框、禁用确认、取消仅关闭、已落库/未重载/重试重载）；`PlanApplyDialog` 与 `AgentPanel` 改用共享确认卡与服务端 `confirm`；`chatFormOps` 不再返回 `reload`/`backup`/`apiAction`/`accountAction`/`trackingRun`/`trackingDecision` 直接执行结果，统一产出含 `kind`、`target`、`params` 的动作描述符；上述页面入口与重载链路改用共享预览与共享确认卡且不依赖对话通道，模型同步写入仍转计划卡并使用共享确认组件。

## 逐条验收条件（AC）覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | 后端 `test_ac1_preview_three_items_for_independent_kinds_without_side_effects`、`test_ac1_preview_rejects_unknown_kind_missing_target_forbidden_and_unauthenticated`、`test_ac1_independent_route_requires_single_use_scope_bound_token`、`test_ac1_expired_confirm_token_rejected`、`test_ac1_plan_confirm_missing_item_blocks_change_token_and_apply`；前端 `AC-1 共享确认卡组件展示三项信息、缺项禁用、二次验证与取消不执行`、`AC-1 ChatUI 独立写操作不再直接执行并统一经共享确认卡`、`AC-1 对话表单产出动作描述符并交由统一预览` | 自动化后端接口/单测（7 类代表 kind 三项齐全、无副作用、缺项禁令牌、令牌门禁五类错误、计划缺项不可应用）+ 前端源码接线与纯函数断言 | 见失败证据 1）、2）：预览路由未登记返回 403 `unregistered_route`；无令牌直调告警渠道返回 200 并写入渠道；计划响应缺 `confirm` 且缺项仍签发 `change_token`；前端缺 `ActionConfirmDialog.tsx`、`lib/confirm.ts` 与 `chatFormOps` 动作描述符 | 见人工验收步骤 1（登录按 `FM-01`；对话面板无独立 FM，按手工路径） |
| AC-2 | 后端 `test_ac2_plan_and_independent_use_same_confirm_projection_and_audit`；前端 `AC-2 页面与 ChatUI 共用确认预览接口与共享组件，页面不依赖对话服务` | 自动化后端接口测试（计划与独立类 confirm 投影、`write_confirmed` 审计字段逐项相等）+ 前端共享预览/共享组件/执行客户端令牌与页面接线断言 | 见失败证据 1）、2）：计划响应缺 `confirm`；前端缺 `lib/confirm.ts` 与共享页面接线 | 见人工验收步骤 2；`FM-49`、`FM-61`、`FM-17`、`FM-37`、`FM-39`、`FM-29`、`FM-57`；`node aigateway-admin/scripts/verify-app.mjs --plan docs/test/235-unified-write-confirmation.md --ac AC-2`；证据在 `aigateway-admin/.local/verify-app/<run-id>/FM-xx/` |
| AC-3 | 后端 `test_ac3_confirmed_execution_controlled_reload_failure_and_retry`、`test_ac3_sensitive_operations_require_reauth_and_zero_change`、`test_ac3_write_confirmed_audit_queryable_and_secret_free`、历史守卫 `test_historical_plan_sensitive_apply_requires_reauth`；前端 `AC-3 共享确认卡区分重载失败可重试且不需要重载的操作不出现重试入口`、`AC-3 计划链路与应用外确认卡片均保留受控执行路径` | 自动化后端接口测试（网关二进制/既有路由调用路径、重载失败形状与重试、生命周期与重置密码二次验证缺失/错误 403/401 零变化、审计可查且不含口令与令牌）+ 前端共享确认卡重载失败重试断言 + 历史守卫变异验证 | 见失败证据 1）、2）：预览与确认链路缺失导致新增用例失败；历史守卫当前通过，变异验证见失败证据 3） | 见人工验收步骤 3；`FM-17`、`FM-37`、`FM-29`、`FM-49`、`FM-15`；`node aigateway-admin/scripts/verify-app.mjs --plan docs/test/235-unified-write-confirmation.md --ac AC-3`；证据在 `aigateway-admin/.local/verify-app/<run-id>/FM-xx/` |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-235-design`；分支：`OntologyAgent/issue-235-design`；本地提交范围：`9d84f048..HEAD`（只含测试方案、失败测试与前端测试注册，未改实现、设计、需求正文或既有测试，未推送）。

1）管理面后端测试（实现缺失，预期失败）：在 `aigateway-admin/` 下执行 `.venv/bin/python -m unittest tests.backend.test_unified_write_confirm -v`，11 个用例中 2 个历史守卫通过、9 个新增用例失败（含计划缺项 3 个子用例与主断言共 12 条失败记录）：

- `test_ac1_preview_three_items_for_independent_kinds_without_side_effects`、`test_ac1_preview_rejects_unknown_kind_missing_target_forbidden_and_unauthenticated`、`test_ac1_expired_confirm_token_rejected`、`test_ac3_sensitive_operations_require_reauth_and_zero_change`、`test_ac3_write_confirmed_audit_queryable_and_secret_free`：均先调 `POST /api/confirm/preview`，返回 `403 {"error":"forbidden","action":null,"reason":"unregistered_route"}`（路由与权限登记缺失），无法取得三项投影与令牌。
- `test_ac1_independent_route_requires_single_use_scope_bound_token`：无 `X-Confirm-Token` 直接 `POST /api/alerts/channels` 返回 `200` 且写入渠道 `ops-webhook`（预期 403/422 `confirm_required` 且零变化）。
- `test_ac1_plan_confirm_missing_item_blocks_change_token_and_apply`：`/api/change/plan` 响应缺少 `confirm`，且 `what` 为空、影响面不可用、缺 `reload_required` 三种缺项场景仍返回非空 `change_token`（`{'change_id': 'c_...', 'report': ..., 'change_token': '...'}`）。
- `test_ac2_plan_and_independent_use_same_confirm_projection_and_audit`：计划响应缺少 `confirm`（`'confirm' not found`）。
- `test_ac3_confirmed_execution_controlled_reload_failure_and_retry`：重试重载前调用确认预览返回 403 `unregistered_route`。
- 历史守卫通过用例：`test_historical_plan_sensitive_apply_requires_reauth`、`test_historical_independent_route_permission_checked_before_confirm`。

2）管理面前端测试（实现缺失，预期失败）：在 `aigateway-admin/` 下执行 `node --test scripts/check-frontend-pure.mjs`，218 个测试中 212 个通过、6 个新增测试全部失败：

- `AC-1 共享确认卡组件展示三项信息、缺项禁用、二次验证与取消不执行`、`AC-3 共享确认卡区分重载失败可重试且不需要重载的操作不出现重试入口`、`AC-3 计划链路与应用外确认卡片均保留受控执行路径`：`缺少前端源文件 components/app/ActionConfirmDialog.tsx`。
- `AC-1 ChatUI 独立写操作不再直接执行并统一经共享确认卡`：`AgentPanel 应挂载共享确认卡`（当前仍直接调用 `saveAlertChannel`、`runCostAllocation`、`triggerTrackingRun` 等并挂载 5 个独立确认对话框）。
- `AC-1 对话表单产出动作描述符并交由统一预览`：`chatFormOps 应产出确认动作描述符`（当前仍返回 `reload`/`backup`/`apiAction`/`accountAction`/`trackingRun`/`trackingDecision` 直接执行结果）。
- `AC-2 页面与 ChatUI 共用确认预览接口与共享组件，页面不依赖对话服务`：`缺少前端源文件 lib/confirm.ts`。

3）历史守卫临时变异验证（变异后运行同命令并恢复原文件，`shasum -a 256` 核对一致）：

- `aigateway-admin/server/system/change_routes.py` 把 `/api/change/apply` 的敏感操作二次验证分支改为恒不触发（`if False and sensitive:`）→ `test_historical_plan_sensitive_apply_requires_reauth` 失败：`AssertionError: 200 != 403 : {"change_id":"c_...","exit_code":0,...}`；恢复后指纹 `940353e8bf6bc90bdebdeb552b7cb265cb8700de75268be315ec776cacde9efa`。
- `aigateway-admin/server/auth/permissions.py` 把告警写路由的动作从 `alert.write` 改为 `config.read`（只读角色可过）→ `test_historical_independent_route_permission_checked_before_confirm` 失败：`AssertionError: 200 != 403 : {"channel":{"id":"ops-webhook",...}}`；恢复后指纹 `ff785a91f015ff67649fd5f66f6d00560967e481ca09d2f85722a052d8d98c04`。

## 人工验收步骤

只在测试环境执行（具体 slot 地址以运维交付评论为准：slot1 管理面 `http://127.0.0.1:8790`/网关 `http://127.0.0.1:18081`，slot2 按交付评论如 `8792`/`18091`，不要默认 8790）。验收账号按 [docs/environments.md](../environments.md)「验收账号」在启动测试环境的同一检出根目录执行 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 后导出 `AGW_ADMIN_USER`/`AGW_ADMIN_PASSWORD`（口令不贴聊天、评论、提交、截图或日志）。需要受限角色做权限对照时，由测试工程师临时创建只读账号（验收后停用）。ChatUI 需要运维交付评论确认对话通道已配置（`CHAT_LLM_API_KEY` 或 `DEEPSEEK_API_KEY`）；未配置时 AC-1/2/3 的对话步骤记录阻塞并通知运维，同时验证页面路径不依赖对话通道。证据保存到 `aigateway-admin/.local/verify-app/<run-id>/`（页面步骤按 `FM-xx/`，对话面板手工证据放 `<run-id>/manual/AC-x/`），不提交进版本库；截图前确认无口令、Cookie、令牌、密钥明文。

前提数据与基线：执行前记录 `GET /api/changes?limit=50`、`GET /api/auth/events?limit=200`、`GET /api/alerts` 的渠道/规则/静默列表、`GET /api/system/backups` 份数、`GET /api/gateway/status`、测试账号 `verify-235-user`（`ops` 角色，密码由测试工程师临时设置且不写入证据）及其当前状态；`GET /api/subscriptions` 记录至少一条生效订阅及绑定线路（无订阅时记录「无候选」场景）。测试操作使用测试专用编号（如 `verify-235-*`），验收结束清理测试渠道、静默、账号改动与测试线路，恢复网关重载状态。

1. **AC-1 对话写操作确认卡统一三项、缺项不可确认与取消零变化**
   - 功能编号：登录 `FM-01`；对话面板不是独立路由，无对应 FM，按下面路径手工执行。
   - 操作路径：登录管理面（`FM-01`），打开右侧「Agent」对话面板；依次向对话发起代表写操作并填写提交 A2UI 表单：告警渠道/规则保存、立即备份、重载网关、停用账号 `verify-235-user`、订阅生命周期检查、成本分摊重算、接入方同步模型（模型同步选择后转计划卡）。对每个操作截图确认卡并记录三项文字。
   - 期望结果：确认卡清楚显示「改了什么」「影响哪些模型组」「是否需要重载」三项；不涉及模型组/重载时显示「不涉及（原因）」「不需要重载」而非留空；重载操作显示「需要…」；确认按钮仅在可确认且二次验证满足时可用。模拟缺项：在浏览器开发者工具或 Playwright 路由拦截把 `/api/confirm/preview`（计划类为 `/api/change/plan`）响应的 `confirm.confirmable` 改为 `false`、`confirm.missing` 改为一项原因（如「影响面算不出来：用量库不可用」），重新打开确认卡，期望禁用确认按钮并显示该原因。直接调接口：用 curl 对 `/api/alerts/channels` POST 合法告警渠道体但不带 `X-Confirm-Token`，期望 403/422 且错误码 `confirm_required`；对 `/api/change/apply` 提交不存在的 `change_token`，期望 422。取消：在任一新开确认卡点「取消」或关闭，对比取消前后 `/api/alerts`、`/api/system/backups` 份数、`/api/changes` 与 `/api/auth/events?event=write_confirmed`，期望零新增、零变化。
   - 通过标准与证据：全部代表操作三项齐全且不空白；缺项确认按钮禁用并显示原因；直调执行接口被拒且渠道/审计零变化；取消零变化。证据：每个确认卡截图、拦截后的禁用截图、curl 返回 JSON、取消前后审计/列表 JSON，存 `aigateway-admin/.local/verify-app/<run-id>/manual/AC-1/`（并附 `FM-49`/`FM-61`/`FM-17` 页面证据参照）。

2. **AC-2 页面与 ChatUI 同一确认信息、同一规则、页面不依赖对话通道**
   - 功能编号：`FM-49`（告警与通知）、`FM-61`（立即备份）、`FM-17`（手动重载）、`FM-37`（订阅管理）、`FM-39`（订阅分摊）、`FM-29`（用户详情账号卡片）、`FM-57`（同步上游模型，接入方详情 `FM-05` 进入）。
   - 命令与环境：`AGW_ADMIN_BASE=<交付地址> AGW_GATEWAY_BASE=<交付网关地址> AGW_ADMIN_USER=<账号> AGW_ADMIN_PASSWORD=<口令> AGW_VERIFY_OPERATOR=<执行者> node aigateway-admin/scripts/verify-app.mjs --plan docs/test/235-unified-write-confirmation.md --ac AC-2`（先按交付评论核对环境 `build_commit` 等于 PR 完整 head）；随后逐项人工操作，证据同时落在 `aigateway-admin/.local/verify-app/<run-id>/FM-xx/`。
   - 操作路径：同一账号分别从页面入口与 ChatUI 对代表操作发起确认流程：告警渠道保存（`/alerts` → 通知渠道保存）、立即备份（`/system` → 数据库备份 → 立即备份）、重载（`/pending` 或侧栏网关状态卡 → 立即重载）、账号停用/启用（`/users/:id` → 登录账号卡片）、订阅生命周期（`/subscriptions` → 检查续费与失效）、成本分摊重算（`/cost-allocation` → 重算分摊）、同步模型（`/providers/:id` → 同步模型 → 计划卡）。两边分别截图确认卡并记录三项文案；分别在确认前点取消并对比 `/api/changes`、`/api/auth/events?event=write_confirmed` 与业务列表零变化；确认后核对两边调用同一既有执行接口（浏览器网络面板或管理面日志）且 `write_confirmed` 审计与既有领域审计（`admin_changes`、账号/权限事件、告警操作者字段等）形状一致。页面独立性：关闭对话面板并在浏览器拦截 `/api/chat/*` 请求（若交付环境对话未配置则天然满足），重复上述页面操作，期望全部完成；确认后清理测试数据。
   - 期望结果：同操作页面与 ChatUI 的三项文案、缺项禁用与取消行为一致；确认后结果与审计记录一致；页面在对话关闭/不可用时仍能完成全部代表写操作。
   - 通过标准与证据：逐项对比表（操作、页面三项文案、对话三项文案、确认后结果、审计字段）一致；`verify-app` `summary.md` 与 `FM-49`/`FM-61`/`FM-17`/`FM-37`/`FM-39`/`FM-29`/`FM-57` 截图与接口 JSON；取消/确认前后 JSON 对比；页面独立操作截图；存 `aigateway-admin/.local/verify-app/<run-id>/`。

3. **AC-3 确认后经受控路径执行、重载失败区分可重试、二次验证不可绕过与审计可追溯**
   - 功能编号：`FM-17`（手动重载）、`FM-37`（订阅生命周期）、`FM-29`（账号重置密码）、`FM-49`（告警写操作）、`FM-15`（变更记录）。
   - 命令与环境：`node aigateway-admin/scripts/verify-app.mjs --plan docs/test/235-unified-write-confirmation.md --ac AC-3`（环境变量同上）；重载失败场景需运维配合（停掉本 slot 测试网关进程或使其不可达后恢复，不动生产）。
   - 操作路径与期望：
     - 计划类需重载操作（如 `FM-60` 保存统计时区或 `FM-13` 新增测试接入点）：确认前核对计划卡三项；确认后核对经既有 `/api/change/apply` 与网关二进制执行（`/api/changes` 有变更记录、网关调用重载）。模拟重载失败：运维停掉测试网关后确认一笔需重载的计划，期望结果卡分开提示「已落库、未重载」与原因、提供「重试重载」按钮；恢复网关后点击「重试重载」，期望重载成功、`/api/changes` 有重载审计、`write_confirmed` 的 `reload_ok=true`。再执行一个不需要重载的独立操作（告警渠道保存或立即备份），期望结果卡不出现重试重载入口。
     - 敏感操作：对账号 `verify-235-user` 重置密码（`FM-29` 登录账号卡片）和订阅生命周期检查（`FM-37`）：确认卡显示当前密码输入框；不填密码确认按钮禁用；填入错误管理员密码/当前密码并尝试确认，期望服务端 403/401 报错、目标账号密码与订阅数据零变化、`write_confirmed` 零新增；填入正确密码确认，期望经既有管理面路由执行成功（重置密码撤销会话并下次改密；生命周期按既有路径执行），页面与 ChatUI 确认卡的三项文案一致。
     - 统一审计：确认后查询 `GET /api/auth/events?event=write_confirmed` 与 `GET /api/changes?limit=50`，核对记录含操作者、来源地址、结果、三项快照（`what`/`model_groups`/`reload`）、`execution_ref`、`reload_ok`，计划类与独立类字段形状一致，可在变更记录按分类筛到；检查详情不含口令、新密码、确认令牌或密钥明文。
   - 通过标准与证据：落库与重载结果清晰区分且可重试，独立无重载操作无重试入口；未二次验证/错误密码/取消均零变化；两线审计字段一致可追溯且无敏感信息。证据：结果卡截图、`/api/changes` 与 `/api/auth/events?event=write_confirmed` 脱敏 JSON、重载失败/恢复前后 `FM-17` 证据、`FM-37`/`FM-29`/`FM-49`/`FM-15` 证据，存 `aigateway-admin/.local/verify-app/<run-id>/FM-xx/` 与 `manual/AC-3/`。

## 检索证据

- rg | `rg -n "WRITE_KIND_ORDER|chatFormOps|PlanApplyDialog|confirmCardReady|describeModelImpact|account/disable|alerts/channels|subscription_lifecycle_run" aigateway-admin` | 仓库管理面 | 20 类独立确认 kind、现有三项文案来源 `PlanApplyDialog.tsx`/`impact.ts`、19 条独立写路由与确认对话框接线 | 2026-12-30
- rg | `rg -n "admin_auth_events|record_auth_event|permission_changes|test-backend.sh|check-frontend-pure" aigateway-admin scripts` | 仓库测试与审计 | 统一确认审计复用 `admin_auth_events` 与 `/api/changes` 投影；后端 `unittest` 自动发现、前端纯函数测试注册在 `check-frontend-pure.mjs` | 2026-12-30
