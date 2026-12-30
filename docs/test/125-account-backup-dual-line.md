# #125 对话与管理面账号运维及立即备份双线测试方案

## 基本信息

- 关联议题：#125（需求，P2，v0.3.0）
- 分支：`OntologyAgent/issue-125-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-125-design`
- 设计文档：不需要设计（需求设计QA 第 2 轮 PASS，评论 https://github.com/OntologyAgent/ai-gateway/issues/125#issuecomment-8210995569 ，状态变更评论 8210998861）；按故事 AC-1~AC-3 与既有实现验收，代码基准 `origin/main` `21448251f773bc68f0120cd9a7fecec8e97b4860`
- 测试范围：覆盖 AC-1 至 AC-3。账号创建、停用、启用、改角色、重发邀请、重置密码（管理员当前密码再认证 + 管理员输入新临时密码、不回显）在 ChatUI 表单/确认框与管理面页面两条线共用 `/api/auth/accounts*` 接口；一次性邀请链接只在当次结果展示、不进入对话历史/日志/页面储存；停用与改角色撤销会话、最后平台超管保护；账号审计沿用既有 `admin_auth_events` 权限审计且零口令/令牌；立即备份两条线经确认后调用 `POST /api/system/backups`，响应报告与应用日志（`system.backup ok/failed`）作为操作记录、不写变更/认证事件审计、不提供网页恢复；非平台管理员对账号与备份的表单/入口/接口全部拒绝；备份结果不含凭据。
- 不测范围：不改登录安全策略、会话策略、密码存储/加密规则与角色权限矩阵；不改备份执行/存储/恢复策略，不测生产环境真实备份/恢复；不新增备份审计结构或审计字段；不测页面视觉改版与 Playground；不连真实上游模型（ChatUI 表单路由用纯函数与源码接线验证）。
- 测试框架与模拟(Mock)策略：
  - 后端：`aigateway-admin/tests/backend/test_account_backup_dual_line.py`，`unittest` + `httpx.ASGITransport(main.app)` 真路由与临时 SQLite 管理库（真实 `AuthStore` / `PermissionStore`，真实登录 Cookie 会话）；用 `mock.patch` 模拟 `admin backup` 子进程（`subprocess.run` 返回成功 / 退出码 2 / 退出码 1 / 抛 `OSError`）与 `GATEWAY_BIN`、`GATEWAY_ADMIN_TOKEN`，不访问网络和生产库；用 `assertLogs("agw.admin")` 核对应用日志。
  - 前端：`aigateway-admin/tests/frontend/accountBackupDualLine.test.mjs`，`node --test` 跑 `buildChatFormOutcome` 纯函数行为（六类账号表单与 `plan_backup` 路由），并读取 `AgentPanel.tsx`、`AccountActionDialog.tsx`、`BackupConfirmDialog.tsx`、`UserAuthCard.tsx`、`pages/System.tsx`、`lib/accounts.ts`、`lib/backups.ts` 做接线断言（确认后才调接口、邀请链接一次性、重置密码不回显、按权限隐藏入口、无网页恢复、不落浏览器存储）；测试注册进 `scripts/check-frontend-pure.mjs`。
  - 浏览器与集成验收：`verify-app` 按功能地图 `FM-01`（登录）、`FM-29`（用户详情/登录账号卡）、`FM-48`（权限对照只读）、`FM-61`（立即备份）；ChatUI 无功能地图编号，按人工步骤在右侧 Agent 面板操作留证据。既有浏览器回归 `scripts/check-chat.mjs` 5g/5h 与 `scripts/check-permissions.mjs` 覆盖双线账号与备份流程，依赖本机联调服务，本阶段不改为离线单测。

## 逐条验收条件（AC）覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | 后端 `test_ac1_account_lifecycle_invite_role_toggle_reset_and_audit`；前端 `AC-1 前端六类账号表单路由到确认框并只在确认后调用既有账号接口`、`AC-1 一次性邀请链接只在面板状态显示，不写入对话历史或页面储存` | 自动化后端单测（真路由：创建/重发邀请/接受/停用/启用/改角色/重置密码、会话撤销、旧邀请失效、最后平台超管保护、六类审计进入 `/api/changes?category=permission` 且无口令/令牌、ChatUI 表单无敏感字段）+ 前端纯函数与源码接线测试（六类表单路由到确认框、确认后才调同一套账号接口、邀请链接只存面板状态、重置密码输入密码且不回显） | 基线全绿；变异 M1（`store.py` 重置后不强制改密）后端失败，变异 M2（`AgentPanel.tsx` 把邀请链接写入 localStorage）前端失败，详见「失败证据」 | 见人工验收步骤 1、2（`FM-01` 登录、`FM-29` 用户详情，ChatUI 面板按步骤操作；证据 `aigateway-admin/.local/verify-app/<run-id>/FM-01/`、`FM-29/`、`issue-125/AC-1/`） |
| AC-2 | 后端 `test_ac2_backup_success_failure_logs_report_and_no_audit`、`test_runtime_logging_config_emits_backup_success_without_level_override`、`test_ac2_ac3_non_platform_admin_denied_and_schemas_filtered`；前端 `AC-2 立即备份表单确认框与系统页共用接口，确认后才调用且取消不调用`、`AC-2 备份结果只展示摘要且不含凭据` | 自动化后端单测（`POST /api/system/backups` 成功返回 `ok/bundle/dirs/stores` 摘要并记 `system.backup ok bundle=… dirs=…`；退出码 2→422、其它→500、拉起失败→503 并记 `system.backup failed code=…`；变更/认证事件审计不新增备份记录；无网页恢复；对话表单只出确认表单）+ 前端纯函数与源码接线测试（`plan_backup`→确认框、确认/重试才调用、取消不调用、页面与对话共用 `createSystemBackup`、只展示摘要） | 基线全绿；变异 M3（`system/routes.py` 去掉成功日志）后端失败，变异 M4（`BackupConfirmDialog.tsx` 去掉「重试备份」）前端失败，详见「失败证据」 | 见人工验收步骤 3、4（`FM-61` 立即备份；ChatUI 面板按步骤操作；证据 `aigateway-admin/.local/verify-app/<run-id>/FM-61/`、`issue-125/AC-2/` 与应用日志摘录） |
| AC-3 | 后端 `test_ac2_ac3_non_platform_admin_denied_and_schemas_filtered`、`test_ac3_sensitive_data_not_persisted_in_logs_or_audit`；前端 `AC-3 非平台管理员账号与备份入口按权限隐藏，敏感字段不落浏览器存储` | 自动化后端单测（运维/成本管理员/内部只读的对话工具清单与直接调用拒绝、六类账号接口与备份接口 403 带 `account.write`/`ops.run`/`account.read`、账号/邀请/审计/对话日志原始库表无明文邀请 token 与口令、带标签敏感字段落库前脱敏、备份响应/日志无密钥且不写认证与变更审计）+ 前端源码接线测试（`account.write`/`account.read`/`ops.run` 控制入口、无浏览器存储写入、密码输入用 `type="password"` 并清空） | 基线全绿；变异 M5（`permissions.py` 把 `backup` 改映射 `config.write`）与 M7（`logs.py` 敏感键去掉 `token`）后端失败，变异 M6（`UserAuthCard.tsx` 去掉 `account.write` 门禁）前端失败，详见「失败证据」 | 见人工验收步骤 5（`FM-01` 登录、`FM-29` 用户详情、`FM-48` 权限对照、`FM-61` 立即备份；证据 `aigateway-admin/.local/verify-app/<run-id>/FM-01/`、`FM-29/`、`FM-48/`、`FM-61/`、`issue-125/AC-3/`） |

- 运行态日志回归补强（2026-12-30，#125 集成验证退回修复 4ad5434c 后）：新增 `BackupTests.test_runtime_logging_config_emits_backup_success_without_level_override`，不调用 `assertLogs` 临时降级级别，直接断言应用启动配置后 `agw.admin` 有效级别允许 INFO、只绑定自己的 StreamHandler 且 `propagate=False`，并通过该处理器实际输出 `INFO:     system.backup ok bundle=… dirs=1` 且只输出一次（不经 root/uvicorn access 重复）；修复前该测试因 logger 有效级别 WARNING、`logger.info` 被抑制而失败，修复后通过。

- #235 统一确认层适配（2026-12-30，合并 main 4b9ac4bc 后；`accountBackupDualLine.test.mjs` 同步迁移）：旧 `AccountActionDialog`/`BackupConfirmDialog` 已由共享 `ActionConfirmDialog` + `lib/writeActions.ts` 取代，六类账号与备份表单统一产出 `confirm` 动作描述符（重置密码带 `reauth:true`，邀请链接由执行结果 data 交面板局部状态）；19 条独立写路由需先 `POST /api/confirm/preview` 取 `X-Confirm-Token`（账号创建/角色/停用/启用/重发邀请/重置密码、立即备份）；`test_account_backup_dual_line.py` 改为走真实预览接口取一次性令牌并带 `X-Confirm-Token` 调用，保留原成功/失败/权限/脱敏断言。成功备份经统一确认层写一条 `admin_auth_events.write_confirmed` 确认审计（失败不写），备份本身仍以应用日志与响应报告为记录、不写 system.backup/backup_failed 审计；`/api/changes?category=permission` 仍无备份记录。

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-125-design`；分支：`OntologyAgent/issue-125-design`；本地提交范围：`21448251f773bc68f0120cd9a7fecec8e97b4860..HEAD`（只含测试方案、测试与测试注册，未改实现、设计、需求正文或优先级，未推送）。

1）既有实现已满足全部 AC，无实现缺口 RED；新增测试基线全绿（历史/既有能力校准回归）：

- 后端（在 `aigateway-admin/` 下执行 `.venv/bin/python -m unittest tests.backend.test_account_backup_dual_line`）：`Ran 5 tests ... OK`。
- 前端（在 `aigateway-admin/` 下执行 `node --test scripts/check-frontend-pure.mjs`）：`tests 224 / pass 224 / fail 0`（含本议题 5 个新用例）。
- 既有相关回归（`tests.backend.test_permissions test_permission_audit test_api_auth test_backups test_chat_logs test_chat_api test_chat_prefills test_chat_ops_coverage`）：`Ran 85 tests ... OK`。

2）临时破坏 / 变异验证（每条基线通过、临时改实现后失败、已还原并核对 sha256 与工作树无实现差异）：

- M1（AC-1 重置密码强制改密）：`aigateway-admin/server/auth/store.py` `admin_reset_password` 的 `must_change_password=1` 临时改为 `0`，执行 `.venv/bin/python -m unittest tests.backend.test_account_backup_dual_line.AccountLifecycleTests.test_ac1_account_lifecycle_invite_role_toggle_reset_and_audit` → `FAILED (failures=1)`，`AssertionError: False is not True`（重置后 `must_change_password` 未置真）。还原后 SHA-256：`a4a3a5c3eec1a003d28d04f472c4d82e4a2de288da762fac978b6a92e315dcaa`。
- M2（AC-1 邀请链接不落浏览器储存）：`aigateway-admin/src/components/app/AgentPanel.tsx` 的 `onInvite` 临时加了 `window.localStorage.setItem("agw.invite", url)`，执行 `node --test scripts/check-frontend-pure.mjs` → `pass 223 / fail 1`，失败用例 `AC-1 一次性邀请链接只在面板状态显示，不写入对话历史或页面储存`。还原后 SHA-256：`03428724e476868a5370135cbc89fad9a6a7dace2d0d845130a3dfa51b0f3fe9`。
- M3（AC-2 备份应用日志）：`aigateway-admin/server/system/routes.py` 临时去掉成功分支的 `main.logger.info("system.backup ok bundle=%s dirs=%d", …)`，执行 `.venv/bin/python -m unittest tests.backend.test_account_backup_dual_line.BackupTests.test_ac2_backup_success_failure_logs_report_and_no_audit` → `FAILED (failures=1)`，`AssertionError: no logs of level INFO or higher triggered on agw.admin`。还原后 SHA-256：`d4853ec83d5a623f9e663a20be55681ced3aa8cc2366886e11b3f91bd75bb09b`。
- M4（AC-2 备份失败可重试）：`aigateway-admin/src/components/app/BackupConfirmDialog.tsx` 把按钮文案 `重试备份` 临时改为 `重试`，执行 `node --test scripts/check-frontend-pure.mjs` → `pass 223 / fail 1`，失败用例 `AC-2 立即备份表单确认框与系统页共用接口，确认后才调用且取消不调用`。还原后 SHA-256：`edf8b7a13488d20044baeb486b1cbf4897d54ffba31913d5aa3bd7fae8a7fbbc`。
- M5（AC-3 备份权限只允许平台超管）：`aigateway-admin/server/auth/permissions.py` 把 `"backup": "ops.run"` 临时改为 `"config.write"`，执行 `.venv/bin/python -m unittest tests.backend.test_account_backup_dual_line.BackupTests.test_ac2_ac3_non_platform_admin_denied_and_schemas_filtered` → `FAILED (failures=1)`，`AssertionError: 'propose_backup' unexpectedly found in {…} : ops`。还原后 SHA-256：`ff785a91f015ff67649fd5f66f6d00560967e481ca09d2f85722a052d8d98c04`。
- M6（AC-3 页面账号写入口按 `account.write` 隐藏）：`aigateway-admin/src/components/app/UserAuthCard.tsx` 把 `const canWrite = can("account.write")` 临时改为 `true`，执行 `node --test scripts/check-frontend-pure.mjs` → `pass 223 / fail 1`，失败用例 `AC-3 非平台管理员账号与备份入口按权限隐藏，敏感字段不落浏览器存储`。还原后 SHA-256：`04fdfbd23520b74d90129468ce04dddef408dfe06c76b097cf333d070926b2ec`。
- M7（AC-3 对话日志脱敏敏感键）：`aigateway-admin/server/chat/logs.py` 的 `SENSITIVE_KEYS` 临时删掉 `"token"`，执行 `.venv/bin/python -m unittest tests.backend.test_account_backup_dual_line.SensitiveLeakTests.test_ac3_sensitive_data_not_persisted_in_logs_or_audit` → `FAILED (failures=1)`，`AssertionError: '<邀请 token>' unexpectedly found in '…conv_125_guard…'`（工具调用结果里的 token 未被脱敏）。还原后 SHA-256：`3195a8dace5e0a88a1f31c6b8da0aa80efa1a6976a3cda2f7e9a3fb8a2ff065c`。

还原后 `git status --short` 只剩本议题新增/注册的测试文件与测试方案；上述 10 个相关实现文件 SHA-256 与基线一致（`server/auth/store.py`、`server/system/routes.py`、`server/auth/permissions.py`、`server/chat/logs.py`、`src/components/app/AgentPanel.tsx`、`src/components/app/BackupConfirmDialog.tsx`、`src/components/app/UserAuthCard.tsx`、`src/pages/System.tsx`、`src/components/app/AccountActionDialog.tsx`、`src/lib/chatFormOps.ts`）。

## 人工验收步骤

只在测试环境执行（管理面地址、网关地址、slot 编号、镜像、访问信息与上游依赖凭证有效性一律以运维交付评论为准，不默认 8790/18081）。验收账号在执行验收的同一检出根目录按 [docs/environments.md](../../docs/environments.md)「验收账号」的只读命令 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 取得，经环境变量提供，不贴聊天、评论、截图或提交；准备 `ops`、`cost_admin`、`internal_readonly` 等非平台管理员测试账号（可由平台管理员在 `/users/:id` 登录账号卡创建后停用/改角色，或按交付环境既有账号）。证据保存到 `aigateway-admin/.local/verify-app/<run-id>/`（`FM-01`/`FM-29`/`FM-48`/`FM-61` 目录与 `issue-125/AC-1|AC-2|AC-3/` 截图、脱敏接口返回、日志摘录），口令、邀请 token、Cookie 不写入证据、日志或截图，证据不提交版本库。

1. **AC-1 页面路径账号全生命周期（`FM-01`、`FM-29`、`FM-48`）**
   - 运行 `node aigateway-admin/scripts/verify-app.mjs --feature FM-01,FM-29,FM-48` 留登录、用户详情与权限对照基线证据。
   - 登录平台管理员，打开 `/users` 进入任意测试用户的 `/users/:id` 页面，找到「登录账号」卡：
     1. 点「开通登录账号」填写登录名创建账号，确认生成一次性邀请链接只在此处显示；复制链接后点「关闭」，刷新页面确认链接不再显示；用 `POST /api/auth/invite/info` 确认该链接有效。
     2. 对待激活/已停用账号点「重发邀请」，确认旧链接立即失效（`POST /api/auth/invite/info` 返回 `valid: false`）、新链接可用且只显示一次；用新链接接受邀请并登录新账号。
     3. 对新账号点「停用登录账号」后，其已有会话的下一请求立即 401；点「启用登录账号」恢复为已激活。
     4. 点「改角色」改为运维，确认成功提示且该账号已有会话失效；对最后一个平台超管降级应被拒（「至少保留一个启用的平台超管」）。
     5. 点「重置密码」，先填错「你的当前密码」应提示「管理员密码不正确。」且不生效；再填正确当前管理员密码与新临时密码（两次输入一致）确认，页面只显示「已重置 … 的密码并撤销其全部会话；对方下次登录必须改密」，不回显新密码；用新临时密码登录需强制改密。
   - 核对账号审计：调用 `GET /api/changes?category=permission&limit=200`，上述账号操作出现 `account.create`、`account.invite`、`account.disable`、`account.enable`、`account.role`、`account.reset_password`；响应与 `GET /api/auth/events` 不含口令与邀请 token。
   - 通过标准：六类操作页面均可完成、结果与管理面接口一致、敏感口令/链接不残留；证据为 `/users/:id` 各步骤截图、脱敏接口返回与 `/api/changes` 返回。

2. **AC-1 ChatUI 路径账号全生命周期**
   - 在同一登录态打开右侧 Agent 面板（`FM-01` 登录证据复用），通过对话依次让助手出「新建账号」「重发邀请」「停用/启用账号」「修改账号角色」「重置账号密码」表单：六张表单均先出预填表单，点「下一步：确认…」进入确认框，在确认框点确认后才执行；取消/关闭不调用接口、不改账号状态。
   - 创建/重发邀请成功后，一次性邀请链接只出现在面板底部「一次性邀请链接，只显示这一次」提示区，点「我已保存」或刷新后消失；核对 `GET /api/chat/conversation/<会话编号>`、`GET /api/chat/logs` 与浏览器 `localStorage`/`sessionStorage` 均无邀请 token。
   - 重置密码确认框要求输入当前管理员密码、新临时密码与确认；两次新密码不一致或管理员密码错误时停留确认框并提示；成功后只显示「已重置…」不回显密码，页面文本、对话历史、日志与 localStorage 均无该密码。
   - 两线一致性：页面与 ChatUI 完成同一操作后账号状态、角色、会话失效与 `/api/changes?category=permission` 审计结果一致。
   - 通过标准：六类操作两线均可用、结果一致、邀请链接一次性、密码不回显不残留；证据为面板各步骤截图、脱敏接口返回、`/api/chat/logs` 与 `/api/changes?category=permission` 返回。

3. **AC-2 页面路径立即备份（`FM-61`）**
   - 运行 `node aigateway-admin/scripts/verify-app.mjs --feature FM-61` 自动打开 `/system` 并确认「数据库备份」区块与「立即备份」按钮可见；记录验收前「最近备份」份数。
   - 点击「立即备份」，按钮变「备份中…」后恢复，显示「已生成备份目录 …」；「最近备份」新增一条校验通过（清单 / 大小）的备份；记录管理面应用日志中 `system.backup ok bundle=<目录名> dirs=<数量>`，并与当次响应报告（`bundle`、`dirs`、`stores`）和备份目录产物一致。
   - 失败与重试：按交付环境允许的可控方式使备份失败（例如临时将备份目录设为不可写后还原，或由运维给出可控失败方式），页面显示「备份失败：<原因>」；恢复后再次点击可成功；应用日志记录 `system.backup failed code=<退出码>`，响应报告含失败原因，可按时间、成功/失败结果、备份目录名、库数量或失败原因检索。
   - 核对页面不提供网页恢复入口；`GET /api/auth/events` 与 `GET /api/changes?category=permission` 不出现备份记录（不要求出现在变更/认证事件审计）。
   - 通过标准：成功与失败可重试行为、响应摘要、应用日志与备份目录产物一致，不写变更/认证事件审计、无网页恢复；证据为 `/system` 截图、脱敏响应、应用日志摘录、`/api/system/backups` 列表返回。

4. **AC-2 ChatUI 路径立即备份**
   - 在右侧 Agent 面板让助手出「立即备份」表单，确认表单显示「将执行（只读展示）」与「恢复只在停机窗口用命令行 admin restore」说明；点「下一步：确认备份」，取消或关闭确认框不新增备份。
   - 确认后等待结果，显示「已生成备份 <目录名>，写入 <n> 个目录，<m> 个库（<大小>）」摘要；核对应用日志 `system.backup ok bundle=… dirs=…` 与当次响应报告一致，备份目录出现新快照且校验通过。
   - 失败场景：按交付环境可控失败方式触发一次失败，确认框显示「备份失败：<原因>」与「重试备份」按钮；恢复条件后点「重试备份」成功，应用日志出现 `system.backup failed code=…` 后跟成功记录。
   - 通过标准：两条线备份行为、权限与操作记录口径一致；结果不含密钥/凭据；证据为面板截图、脱敏响应、应用日志摘录与备份目录列表。

5. **AC-3 权限边界与敏感信息零泄露（`FM-01`、`FM-29`、`FM-48`、`FM-61`）**
   - 依次用 `ops`、`cost_admin`、`internal_readonly` 等非平台管理员登录（`FM-01` 登录证据）：在 ChatUI 观察可用工具/表单清单，不应出现账号六类写表单与立即备份表单；尝试直接调用 `POST /api/auth/accounts`、`POST /api/auth/accounts/<id>/{disable,enable,role,invite,reset-password}` 与 `POST /api/system/backups`，均返回 403 且 `error=forbidden`，`action` 分别对应 `account.write` / `ops.run`；`GET /api/auth/accounts` 返回 403 `account.read`。
   - 页面路径：进入 `/users/:id`，非平台管理员看不到账号六类写按钮（无 `account.read` 时显示「当前角色没有 account.read，不能查看或维护登录账号…」）；打开 `/system`（`FM-61` precheck）确认「立即备份」按钮禁用并显示「需要 ops.run 权限（平台超管）」；`FM-48` 权限对照页仍为只读展示。
   - 零明文：用唯一邀请 token / 临时密码字符串（如 `Issue125-<run-id>` 形式）在对话历史 `GET /api/chat/conversation/<id>`、`GET /api/chat/logs`、应用日志、浏览器 `localStorage`/`sessionStorage` 与页面文本中检索，均无命中；账号审计响应含业务操作但不含口令与 token；备份响应/结果不含密钥、凭据或快照内容。
   - 通过标准：两条线权限一致、非平台管理员全部被拒、敏感信息无残留、备份操作记录以应用日志与响应报告为准且不写入变更/认证事件审计；证据为各角色可用表单清单/页面截图、403 返回、检索记录与接口返回。

## 检索证据

- `rg | rg -n "account_create|account_reset_password|system\\.backup|backup" aigateway-admin/tests/backend aigateway-admin/scripts/check-chat.mjs aigateway-admin/scripts/check-permissions.mjs` | 仓库管理面测试与浏览器回归 | 命中 194 处：已有账号表单预填/权限单测（`test_permissions.py`、`test_chat_prefills.py`）、账号审计（`test_permission_audit.py`）、认证路由测试（`test_api_auth.py`）、备份清单助手（`test_backups.py`）与浏览器回归 `check-chat.mjs` 5g/5h、`check-permissions.mjs`；缺针对 ChatUI 与页面双线一致、备份日志/响应/不写审计与非平台管理员整体拒绝的集中自动化用例，本方案补齐 | 2026-12-30
- `rg | grep -n "FM-01\\|FM-29\\|FM-48\\|FM-61\\|ChatUI" /Users/luofisher/.orca/process-rules/feature-map.md` | 本机功能地图 | 有 FM-01 登录、FM-29 查看用户详情、FM-48 查看权限对照、FM-61 立即备份；无 ChatUI 对话面板条目，对话路径按议题双线说明人工操作并留证据 | 2026-12-30
- 读文件 | `aigateway-admin/server/chat/forms/account_forms.py`、`server/chat/prefills/account_prefills.py`、`server/system/routes.py`、`server/auth/routes.py`、`server/auth/permissions.py`、`server/auth/permission_audit.py`、`server/chat/logs.py`、`src/lib/chatFormOps.ts`、`src/components/app/AccountActionDialog.tsx`、`src/components/app/BackupConfirmDialog.tsx`、`src/components/app/AgentPanel.tsx`、`src/components/app/UserAuthCard.tsx`、`src/pages/System.tsx`、`src/lib/accounts.ts`、`src/lib/backups.ts` | 仓库 `origin/main` `21448251f773bc68f0120cd9a7fecec8e97b4860` | 确认既有实现与 AC 口径：六类账号表单/确认框/接口权限 `account.write`、重置密码管理员输入不回显、`admin_auth_events`→权限审计、备份 `POST /api/system/backups` 调 `admin backup` 且日志 `system.backup ok/failed`、权限 `ops.run`、无备份审计与网页恢复、邀请链接仅面板状态 | 2026-12-30
- 读文件 | `/Users/luofisher/.orca/process-rules/test-plan.md`、`workflow.md`、`feature-map.md`、`docs/conventions/admin-python.md`、`docs/conventions/frontend.md`、Issue #125 正文与评论 | 本机流程真源、仓库规范与议题记录 | 确认测试方案结构、AC 覆盖表、RED/变异证据、人工验收步骤、verify-app 与功能地图引用要求，以及需求设计QA「不需要设计」与备份操作记录按应用日志/响应报告口径 | 2026-12-30
