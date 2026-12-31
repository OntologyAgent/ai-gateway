# #121 对话不可用时页面表单兜底与双线一致测试方案

## 基本信息

- 关联议题：#121（需求，P2，v0.3.0）
- 分支：`OntologyAgent/issue-121-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-121-design`（已 fast-forward 到 `origin/main` `2f18d23e`）
- 设计文档：不需要设计（需求设计QA「不需要设计」理由确认 PASS，被审正文 SHA-256 `b17539f606c04d184e2e55c4e8fd5f785b066ce8eb4baa2cbac1831b8fdf44e8`，审核评论 https://github.com/OntologyAgent/ai-gateway/issues/121#issuecomment-8210788794 ）
- 测试范围：覆盖 AC-1、AC-2。
  - 后端：74 类对话写表单注册表、表单规格/操作/权限动作一致性；变更文档类与直接接口类写操作的页面/对话共用路由与权限；敏感操作二次验证策略；代表类别（告警渠道/规则、账号创建、配额、模型组、接入方、密钥、价格）的校验拒绝与零落库；`/api/change/plan` + `/api/change/apply` 共用确认、权限、二次验证与审计；告警页面用到的渠道/规则/静默/确认/评估接口回归；`/api/costs/allocation/run` 与 `/api/subscriptions/lifecycle/run` 的页面入口校验与二次验证闸门。
  - 前端：74 类写表单在 `chatFormOps` 中全部有处理器并产出预期结果（`pending` / `reload` / `backup` / `trackingDecision` / `trackingRun` / `accountAction` / `apiAction` / `modelSync`）；74 类与页面路由/页面文件/入口组件一一对应守卫；页面入口不依赖对话通道（`@/lib/chat`、`AgentPanel`、`/api/chat`、`CHAT_LLM`）；代表类别页面与对话产出同一操作结构（密钥、订阅账单/绑定/解绑、配额、模型组），告警/账号调用同一组共享接口；治理/订阅生命周期/成本分摊/告警/账号页面的写入口与权限接线。
  - 人工验收：在测试环境模拟对话不可用，按 74 类清单核对页面入口并完成代表类别写操作；页面与 ChatUI 对同一合法/非法样本的字段、校验、确认、二次验证与审计对照。
- 不测范围：不新增写操作种类、后端接口、业务规则、计费、权限矩阵、数据结构或对外协议；不重复验收 #237 服务端完整校验接线、#240 敏感操作二次验证补齐；不测 74 类之外的管理动作（onboarding 邮件设置、跟踪源配置、邀请撤回/重发等）；不测对话模型质量与 ChatUI 交互本身（#233）；不测生产环境与真实上游模型。
- 测试框架与模拟(Mock)策略：
  - `aigateway-admin/tests/backend/test_dual_line_write_coverage.py`：`unittest` + 临时 SQLite 管理/身份/登记/用量库 + `httpx.ASGITransport` 真 ASGI 路由；变更应用用 `_run_admin` / `_gateway_reload` / `_record_reload` 补丁模拟网关二进制，不访问网络与真实库。
  - `aigateway-admin/tests/frontend/dualLineWriteCoverage.test.mjs`：`node --test`，通过 `registerHooks` 解析 `@/` 别名动态导入 `chatFormOps.ts` 与共享构建函数；从 `server/chat/forms/__init__.py` 解析 `WRITE_KIND_ORDER` 作为 74 类单一来源；页面入口守卫读取页面与组件源码断言路由、入口标记与无对话依赖；已注册进 `scripts/check-frontend-pure.mjs`。
  - 历史/既有能力测试（新增用例当前全绿）均做临时破坏变异验证并还原，记录恢复后文件指纹；本轮无新增实现缺口，无需 RED 失败用例。
  - #237 契约适配（2026-12-30）：告警规则页坏 JSON 现由页面共享校验客户端 `validateForm("alert_rule_upsert", …)` 调 `/api/forms/validate` 拦截并回填 `ruleErrors`（原「规则配置必须是合法 JSON」本地文案断言改为断言该共享校验接线）；告警静默合法样本窗口改为 2026-12-01T00:00:00Z–2026-12-02T00:00:00Z（24 小时，符合 #237 静默时长上限）。
  - 浏览器回归脚本（`check-prices.mjs`、`check-keys.mjs` 等）依赖 Playwright 浏览器与联调/测试环境；本机未安装 Playwright 浏览器且无网关二进制/运行环境，本轮未运行，浏览器侧按人工验收步骤执行。
  - #240 契约适配（2026-12-30）：#240 已将 5 个治理写操作（`subscription_binding.upsert`、`subscription_binding.remove`、`quota.upsert`、`quota.remove`、`model_group.upsert`）加入 `SENSITIVE_CHANGE_OPS` 并要求当前密码二次验证。本方案测试按 #240 现状对齐：`test_representative_ops_share_sensitive_reauth_policy` 断言上述 5 项为敏感操作；`test_representative_ops_share_confirmation_reauth_and_audit_path` 将 `quota.upsert`、`model_group.upsert` 移入敏感链路（计划 `reauth.required=true` → 缺凭证 403 `reauth_required` 且计划不被消耗 → 当前密码换一次性凭证 → apply 成功并核对操作人/原因/ops/重载 → 同一计划重放被拒），保留确认/权限/审计一致性覆盖；非敏感代表保留 `provider.upsert` 与 `endpoint.upsert`。
  - #235 契约适配（2026-12-30）：19 条独立写路由需 `X-Confirm-Token`；`AlertPageApiTests` 的合法告警渠道/规则/静默创建与结束/事件确认/评估改为先 `/api/confirm/preview` 取令牌再带令牌调用（非法样本仍在确认门禁前被校验拒绝）。前端迁移到共享确认层：`governanceReauth` 改断言 `ActionConfirmDialog` 的密码框/空密码禁用/关闭清空与 `PlanApplyDialog` 的 reauth 接线；`chatConfigForms` 改断言 `PlanApplyDialog` 复用 `ActionConfirmDialog` 且 `applyChange` 只在 `onConfirm={runApply}` 内；`dualLineWriteCoverage` 改断言独立 kind 产出 `confirm` 描述符、`AgentPanel` 经 `executeConfirmAction` + `ActionConfirmDialog` 且不直调旧接口/旧确认框，`writeActions` 调同一组告警/账号接口。
  - #124 与 #352 契约适配（2026-12-30）：#124 增补 `usage_rebuild`（直接接口类 `DIRECT_API_KINDS`/`DIRECT_API_ROUTES`，页面入口 `pages/System.tsx` 标记「重试重建日汇总」）；#352 增补 `mcp_policy_update`、`mcp_credential_set`、`mcp_credential_remove` 三类写表单（变更文档链路 `setting.upsert` key=mcp.policy / `mcp_credential.set` / `mcp_credential.remove`，页面入口均在 `pages/Governance.tsx` MCP 桥接治理页签，标记分别为 `key: "mcp.policy"`、`op: "mcp_credential.set"`、`op: "mcp_credential.remove"`）。合并后写表单共 78 类；三议题对齐后同步 `test_dual_line_write_coverage.py`/`dualLineWriteCoverage.test.mjs` 计数 78、`VALID_SAMPLES`、`expectedTypes`、`DIRECT_API_KINDS`/`DIRECT_API_ROUTES` 与 `PAGE_ENTRIES`（其中告警 6 类与 19 条独立写路由按 #235 为 `confirm`，`usage_rebuild` 为 `usageRebuild`）；不改本方案 AC 与断言强度。

## 逐条验收条件（AC）覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | 后端 `test_all_74_write_kinds_have_form_spec_and_permission_action`、`test_change_document_kinds_map_to_same_permission_action_as_tool`、`test_direct_api_kinds_map_to_shared_route_and_action`、`test_alert_page_api_crud_and_invalid_zero_persistence`、`test_representative_ops_share_confirmation_reauth_and_audit_path`、`test_cost_allocation_run_and_subscription_lifecycle_route_gates`；前端 `AC-1 对话写表单 74 类全覆盖：每类都有处理器且产出预期结果`、`AC-1 74 类写操作在管理面页面都有独立入口（页面 ↔ 对话表单一一对应守卫）`、`AC-1 页面回归缺口补齐：治理/订阅生命周期/成本分摊/告警/账号页面的写入口与权限接线` | 自动化后端单测（74 类表单字段/操作/权限动作；页面/对话共用路由与权限；变更确认/重载/审计；告警接口 CRUD 与非法零落库；成本分摊/订阅生命周期页面门禁）+ 前端纯函数与源码接线测试（74 类对话分派结果、74 类页面路由/文件/入口标记一一对应、页面无对话通道依赖、治理/订阅/分摊/告警/账号入口与权限接线） | 既有能力当前全绿；变异验证见失败证据 M1–M8（移除写表单注册、改页面入口标记、移除对话处理器、改共享操作字段、放宽校验/二次验证/账期门禁均被测试抓住并已还原） | 见人工验收步骤 1（FM-01、FM-04、FM-11、FM-13、FM-17、FM-20、FM-21、FM-37、FM-39、FM-40、FM-49、FM-50、FM-55、FM-56、FM-57、FM-58、FM-60、FM-61） |
| AC-2 | 后端 `test_representative_ops_share_sensitive_reauth_policy`、`test_representative_ops_share_confirmation_reauth_and_audit_path`、`test_invalid_ops_rejected_without_plan_token`、`test_alert_validation_parity_between_chat_forms_and_page_api`、`test_account_create_chat_validation_and_store_reject_same_bad_samples`、`test_quota_chat_validation_rejects_bad_samples_and_v12_refs`；前端 `AC-2 代表类别：密钥/订阅/配额/模型组页面与对话产出同一操作结构`、`AC-2 代表类别：告警/账号页面与对话确认链路和共享接口接线` | 自动化后端单测（代表类别同一操作集经同一 `/api/change/plan`+`apply` 的权限/二次验证/审计/零落库；告警渠道与规则页面接口与对话表单对同一样本同时接受/拒绝；账号创建与配额跨库校验拒绝同一非法样本；敏感操作清单）+ 前端纯函数与源码接线测试（页面与对话产出一致操作结构；告警/账号调用同一组共享接口；确认卡与二次验证接线） | 既有能力当前全绿；变异验证见失败证据 M2、M2b、M3、M6、M8（放宽告警校验、跳过敏感二次验证、改共享密钥操作字段、跳过账期校验均被测试抓住并已还原） | 见人工验收步骤 2（FM-01、FM-18、FM-19、FM-20、FM-28、FM-29、FM-40、FM-49、FM-50、FM-55、FM-60、FM-61） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-121-design`；分支：`OntologyAgent/issue-121-design`；本地提交范围：`2f18d23e..HEAD`（只含测试方案、测试与测试注册，未改实现、设计、需求正文或优先级，未推送）。

1）基线（既有实现满足，新增测试当前通过）：

- 在 `aigateway-admin/` 下执行 `.venv/bin/python -m unittest tests.backend.test_dual_line_write_coverage -v`：11 个用例全部通过。
- 在 `aigateway-admin/` 下执行 `.venv/bin/python -m unittest tests.backend.test_dual_line_write_coverage tests.backend.test_chat_ops_coverage tests.backend.test_permissions tests.backend.test_api_change tests.backend.test_alerts tests.backend.test_api_auth tests.backend.test_governance_and_bindings tests.backend.test_subscription_cost tests.backend.test_subscription_lifecycle tests.backend.test_api_read`：140 个用例全部通过。
- 在 `aigateway-admin/` 下执行 `node --test scripts/check-frontend-pure.mjs`：224 个测试全部通过（含新增 5 个）。
- 浏览器回归未执行：本机无 Playwright 浏览器缓存（`~/Library/Caches/ms-playwright` 为空）、无网关二进制与常驻管理面/前端服务；`check-prices.mjs` 覆盖 `/provider-fees`、`/credit-packs`、`/billing-plans`，`check-keys.mjs` 覆盖密钥页配额表单，本议题缺口页面（`/governance`、`/subscriptions` 生命周期、`/cost-allocation` 重算、`/alerts`）由新增后端接口测试、前端源码接线守卫与人工验收步骤覆盖。

2）临时破坏变异验证（新增用例全部能抓住回归，每次变异后还原原文件并核对 SHA-256 与 `git diff --exit-code` 为空）：

- M1 移除写表单注册：`aigateway-admin/server/chat/forms/__init__.py` 从 `WRITE_KIND_ORDER` 删去 `"alert_evaluate"` → `test_all_74_write_kinds_have_form_spec_and_permission_action` 失败：`AssertionError: 73 != 74`；恢复后指纹 `ecb2708b420790aca5941a50a424c3655ab882a61aefb25f9ea94c460bf8e595`。
- M2 放宽告警渠道校验：`aigateway-admin/server/system/alerts.py` 的 `validate_channel_payload` 跳过渠道 id 正则 → `test_alert_validation_parity_between_chat_forms_and_page_api` 失败：`AssertionError: unexpectedly None`（非法 `Bad ID` 未被拒绝）；恢复后指纹 `9ba8e1c49a00bdfbd0196a3dc58556069068be5a6fb7c61bd09df130308178b4`。
- M2b 同上变异跑页面 API 回归：`test_alert_page_api_crud_and_invalid_zero_persistence` 失败：`AssertionError: 200 != 422`（非法渠道被接受）；恢复后指纹同 M2。
- M3 跳过敏感二次验证：`aigateway-admin/server/system/change_routes.py` 把 `if sensitive:` 改为 `if False and sensitive:` → `test_representative_ops_share_confirmation_reauth_and_audit_path` 6 处失败（敏感操作未返回 403 `reauth_required`，`price.publish` 直接走到 422）；恢复后指纹 `940353e8bf6bc90bdebdeb552b7cb265cb8700de75268be315ec776cacde9efa`。
- M4 移除对话处理器：`aigateway-admin/src/lib/chatFormOps.ts` 删除 `alert_evaluate: alertEvaluate,` → 前端 `AC-1 对话写表单 74 类全覆盖…` 失败：`alert_evaluate 合法样本不应得到提示：这个动作我还不会处理：plan_alert_evaluate`；恢复后指纹 `dd521dac749fc91c5d43185a21524bc0c10f092a794abf0ce0b3a5b40ba3ede2`。
- M5 改页面入口标记：`aigateway-admin/src/pages/Governance.tsx` 把 `op: "quota.remove"` 改为 `op: "quota.delete"` → 前端 `AC-1 74 类写操作在管理面页面都有独立入口…` 与 `AC-1 页面回归缺口补齐…` 失败：`Governance 页面缺少 op: "quota.remove"`；恢复后指纹 `e35788f6cf3ca25751e5a747d3450731f96de12d3ba8d7b28b7774472fa63500`。
- M6 改共享操作字段：`aigateway-admin/src/lib/keys.ts` 的 `keyCreateOp` 把 `organization_id` 改写成 `org_id` → 前端 `AC-2 代表类别：密钥/订阅/配额/模型组页面与对话产出同一操作结构` 失败：`organization_id: 'org-fin'` 与 `org_id: 'org-fin'` 不一致；恢复后指纹 `024c8d4e2048d4ca077d85ebe222b057234d2b226deab7cbc22e3917f0fc3f6f`。
- M7 改组件入口标记：`aigateway-admin/src/components/app/KeyEditSheet.tsx` 把 `op: "key.set_alias"` 改为 `op: "key.alias.set"` → 前端页面入口守卫失败：`key_set_alias: 组件 components/app/KeyEditSheet.tsx 缺少入口标记 op: "key.set_alias"`；恢复后指纹 `6d9adb3354a85fee779ad521800d6dfc9c412e6e7416654fce541c560a34f424`。
- M8 跳过成本分摊账期校验：`aigateway-admin/server/subscriptions/service.py` 的 `run_allocation_draft` 跳过 `valid_period` 校验 → `test_cost_allocation_run_and_subscription_lifecycle_route_gates` 4 处失败：`AssertionError: 503 != 422`；恢复后指纹 `695f378757c23470d614ee421e62fc780402f23934d9472e7c3c0e98cf7878d4`。

3）工作树在还原后 clean（仅含本方案与测试文件改动；未改实现文件）。

## 人工验收步骤

只在测试环境执行（管理面地址、网关地址、slot 编号、镜像、可控假上游接入方式、假上游请求日志位置与验收后恢复步骤，一律以运维交付评论为准，不默认 8790/18081；`AGW_ADMIN_BASE`/`AGW_GATEWAY_BASE` 按 delivered slot 设置）。验收账号在执行验收的同一检出根目录按 [docs/environments.md](../environments.md)「验收账号」命令 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 取得，经环境变量 `AGW_ADMIN_USER` / `AGW_ADMIN_PASSWORD` 提供，不贴聊天、评论、截图、日志或提交；需要不同权限账号时按交付评论用既有角色账号或测试夹具准备。登录证据用 `node aigateway-admin/scripts/verify-app.mjs --feature FM-01`；按 AC 批量跑只读预检可用 `node aigateway-admin/scripts/verify-app.mjs --plan docs/test/121-page-form-fallback.md --ac AC-1`（AC-2 同理）；证据默认落在 `aigateway-admin/.local/verify-app/<run-id>/FM-xx/`（截图、接口返回、日志），ChatUI 证据放 `aigateway-admin/.local/verify-app/<run-id>/dual-line-121/<AC>/`；证据不提交版本库，口令、Cookie、令牌、密钥明文不写入证据。**前提**：已按运维交付评论确认管理面与网关在线、`build_commit` 与当前交付头一致；准备测试专用组织/用户/团队/项目/密钥/接入方/接入点/订阅等夹具并记录改前状态，验收后按交付评论或夹具说明恢复/清理，不碰他人数据。

1. **AC-1 对话不可用时页面入口齐全且可完成写操作**
   - 对话不可用准备：按交付评论让 ChatUI 处于「对话通道未配置」（清空 `CHAT_LLM_API_KEY` 与 `DEEPSEEK_API_KEY` 后重启）或让可控假上游返回故障/断开；确认右侧 Agent 面板显示未配置或故障提示、页面正常可用。
   - 74 类入口核对：以自动化守卫 `aigateway-admin/tests/frontend/dualLineWriteCoverage.test.mjs` 的 `PAGE_ENTRIES` 与下文附录「74 类写操作 → 页面入口对照」为清单，逐类打开对应页面路由（`/organizations`、`/dictionary`、`/prices`、`/providers`、`/providers/:id`、`/upstreams`、`/keys`、`/keys/:id`、`/pending`、`/system`、`/users`、`/users/:id`、`/price-rules`、`/provider-fees`、`/billing-plans`、`/subscriptions`、`/cost-allocation`、`/credit-packs`、`/tracking`、`/governance`、`/teams`、`/teams/:id`、`/projects`、`/projects/:id`、`/agents`、`/agents/:id`、`/alerts`），核对每类写操作都有对应按钮/表单入口、无「只能对话完成、页面无入口」的操作；可结合只读预检 `FM-04`（接入方清单）、`FM-11`（接入点启停入口）、`FM-13`（新增接入点表单）、`FM-17`（待重载页立即重载按钮）、`FM-20`/`FM-21`（签发/吊销入口）、`FM-37`/`FM-39`（订阅管理/订阅分摊页）、`FM-40`（价格表页）、`FM-49`（告警与通知页）、`FM-50`（配额与模型治理页）、`FM-55`/`FM-56`/`FM-57`（接入方编辑/加线路/同步入口）、`FM-58`（新建订阅入口）、`FM-60`/`FM-61`（统计时区/立即备份入口）留页面与只读证据。
   - 代表类别写操作（对话不可用环境，页面独立完成，每类至少做一条合法操作并清理）：身份（新建/修改组织、团队、项目、Agent、用户与成员关系，`/organizations`、`/teams`、`/projects`、`/agents`、`/users`）、接入方与接入点（编辑接入方展示属性、新增/停用接入点、同步模型，`/providers`、`/upstreams`）、密钥（签发、改备注/别名/到期、封禁/解封、吊销，`/keys`、`/keys/:id`，明文不截图）、价格与订阅（发布价格/规则/平台费/积分包/套餐、新建/绑定/解绑订阅、录入账单与重算分摊，`/prices`、`/price-rules`、`/provider-fees`、`/credit-packs`、`/billing-plans`、`/subscriptions`、`/cost-allocation`）、配额与模型组（新建/编辑/移除配额、编辑模型组，`/governance`）、告警（新建/编辑渠道与规则、静默、确认事件、立即评估，`/alerts`）、账号与运维（账号创建/角色/启停/重发邀请/重置密码，`/users/:id`；统计时区、立即备份、手动重载，`/system`、`/pending`）、跟踪与同步（运行跟踪、重试来源、忽略/驳回提案，`/tracking`）。
   - 期望：每类入口可见、字段与页面提示正常；页面提交走预览/确认（`PlanApplyDialog` 确认卡或对应确认框），敏感操作要求再输入当前密码，合法操作落库并能在「变更记录」/对应审计看到记录；页面操作不依赖对话通道；无页面缺失项。主题若中途模型故障（可控假上游故障）也重复代表项，确认页面不受影响。
   - 证据与通过标准：每类代表操作保存页面截图、确认卡（改了什么/影响模型组/是否重载/二次验证）、提交后结果与变更记录接口返回；74 类核对表逐项勾选或记录缺口；`verify-app` `summary.md` 可直接粘贴行留存；全部代表类别通过且无遗漏即通过。证据路径：`aigateway-admin/.local/verify-app/<run-id>/FM-xx/` 与 `.../dual-line-121/AC-1/`。

2. **AC-2 页面与 ChatUI 写表单字段、校验、确认、二次验证与审计一致**
   - 前提：恢复/配置 ChatUI（按交付评论把 `CHAT_LLM_BASE_URL` 指向可控假上游并配置 `CHAT_LLM_API_KEY`，确认右侧 Agent 面板可用）；同一管理员账号可同时访问页面与 ChatUI；准备合法与非法样本各一套，至少覆盖接入方（`provider_upsert` / `endpoint_upsert`）、密钥（`key_create` / `key_set_expiry`）、价格或订阅（`price_publish` / `subscription_cost_record` 或 `subscription_binding_upsert`）、配额或模型组（`quota_upsert` / `model_group_upsert`）、账号（`account_create` / `account_role`）、告警（`alert_channel_upsert` / `alert_rule_upsert`）。
   - 操作：对每个代表类别，在页面表单和 ChatUI 写表单（让 Agent 通过 `propose_*` 出对应表单，按相同字段值填写）分别提交相同样本：合法样本各提交一次（或仅提交一次后对比两线预览与结果，不重复落库）；非法样本（必填缺失、格式/正则非法、枚举非法、数值越界、坏 JSON 等）两条线各提交一次。记录字段名称/含义、页面错误提示与对话 `notice`/接口 4xx 响应、确认卡三项（改了什么、影响模型组、是否需要重载）与二次验证提示、提交前后接口/库状态与审计记录。
   - 期望：同一写操作两条线字段含义与必填/格式/范围校验的接受/拒绝结果一致；非法样本两条线均不落库、前后状态零变化、不产生变更记录；合法样本两条线产出相同结果与审计分类/操作人；确认信息三项一致；敏感操作（如签发/吊销/改到期密钥、发布价格与平台费/积分包/套餐、录入订阅账单、更换接入方密钥等）两条线都要求二次验证；治理类订阅绑定增删、配额增删、模型组发布/修改自 #240 起也属于敏感操作，两条线都必须先输入当前密码换一次性凭证后才能应用；ChatUI 与页面可共用不同前端实现但口径一致，不存在只在一侧可完成的写操作。若发现不一致，记录现象、样本与两侧返回，交开发工程师按同一 Issue 分支修复后复测。
   - 证据与通过标准：每类保存页面与 ChatUI 表单/错误/确认卡截图或脱敏接口返回、提交前后状态对照、变更记录/审计对照；敏感项保存二次验证弹窗截图（不保存口令）；按代表类别逐项判定一致且非法零变化即通过。证据路径：`aigateway-admin/.local/verify-app/<run-id>/FM-xx/`（页面只读预检）与 `.../dual-line-121/AC-2/`（双线对照）。验收后用同一交付评论的恢复步骤还原假上游、环境变量与测试夹具。

## 附录：74 类写操作 → 页面入口对照

自动化守卫与页面入口映射真源：`aigateway-admin/tests/frontend/dualLineWriteCoverage.test.mjs` 的 `PAGE_ENTRIES` 与 `VALID_SAMPLES`（任何新增/删除写操作必须同步更新，否则前端测试失败）。下表按 `WRITE_KIND_ORDER` 顺序列出各类写操作的页面路由与页面文件（页面入口组件由守卫逐项断言）：

| # | 写操作（kind） | 页面路由 | 页面文件 |
| --- | --- | --- | --- |
| 1 | `org_upsert` | `/organizations` | `pages/Organizations.tsx` |
| 2 | `org_disable` | `/organizations` | `pages/Organizations.tsx` |
| 3 | `dictionary_upsert` | `/dictionary` | `pages/Dictionary.tsx` |
| 4 | `dictionary_disable` | `/dictionary` | `pages/Dictionary.tsx` |
| 5 | `price_publish` | `/prices` | `pages/Prices.tsx` |
| 6 | `provider_upsert` | `/providers` | `pages/Providers.tsx` |
| 7 | `provider_set_secret` | `/providers/:id` | `pages/ProviderDetail.tsx` |
| 8 | `provider_disable` | `/providers` | `pages/Providers.tsx` |
| 9 | `endpoint_upsert` | `/upstreams` | `pages/Upstreams.tsx` |
| 10 | `endpoint_disable` | `/upstreams` | `pages/Upstreams.tsx` |
| 11 | `key_create` | `/keys` | `pages/Keys.tsx` |
| 12 | `key_revoke` | `/keys` | `pages/Keys.tsx` |
| 13 | `key_rotate` | `/keys` | `pages/Keys.tsx` |
| 14 | `reload` | `/pending` | `pages/Pending.tsx` |
| 15 | `setting_upsert` | `/system` | `pages/System.tsx` |
| 16 | `account_create` | `/users/:id` | `pages/UserDetail.tsx` |
| 17 | `account_disable` | `/users/:id` | `pages/UserDetail.tsx` |
| 18 | `account_enable` | `/users/:id` | `pages/UserDetail.tsx` |
| 19 | `account_role` | `/users/:id` | `pages/UserDetail.tsx` |
| 20 | `account_invite` | `/users/:id` | `pages/UserDetail.tsx` |
| 21 | `account_reset_password` | `/users/:id` | `pages/UserDetail.tsx` |
| 22 | `backup` | `/system` | `pages/System.tsx` |
| 23 | `price_rule_publish` | `/price-rules` | `pages/PriceRules.tsx` |
| 24 | `provider_fee_publish` | `/provider-fees` | `pages/ProviderFees.tsx` |
| 25 | `billing_plan_publish` | `/billing-plans` | `pages/BillingPlans.tsx` |
| 26 | `subscription_create` | `/subscriptions` | `pages/Subscriptions.tsx` |
| 27 | `subscription_binding_upsert` | `/subscriptions` | `pages/Subscriptions.tsx` |
| 28 | `subscription_binding_remove` | `/subscriptions` | `pages/Subscriptions.tsx` |
| 29 | `subscription_cost_record` | `/cost-allocation` | `pages/CostAllocation.tsx` |
| 30 | `credit_pack_publish` | `/credit-packs` | `pages/CreditPacks.tsx` |
| 31 | `tracking_proposal_ignore` | `/tracking` | `pages/Tracking.tsx` |
| 32 | `tracking_proposal_reject` | `/tracking` | `pages/Tracking.tsx` |
| 33 | `tracking_run` | `/tracking` | `pages/Tracking.tsx` |
| 34 | `quota_upsert` | `/governance` | `pages/Governance.tsx` |
| 35 | `quota_remove` | `/governance` | `pages/Governance.tsx` |
| 36 | `model_group_upsert` | `/governance` | `pages/Governance.tsx` |
| 37 | `key_set_allowed_models` | `/keys` | `pages/Keys.tsx` |
| 38 | `user_upsert` | `/users` | `pages/Users.tsx` |
| 39 | `user_disable` | `/users` | `pages/Users.tsx` |
| 40 | `user_enable` | `/users` | `pages/Users.tsx` |
| 41 | `user_delete` | `/users/:id` | `pages/UserDetail.tsx` |
| 42 | `org_delete` | `/organizations/:id` | `pages/OrganizationDetail.tsx` |
| 43 | `org_member_upsert` | `/organizations/:id` | `pages/OrganizationDetail.tsx` |
| 44 | `org_member_remove` | `/organizations/:id` | `pages/OrganizationDetail.tsx` |
| 45 | `team_upsert` | `/teams` | `pages/Teams.tsx` |
| 46 | `team_disable` | `/teams` | `pages/Teams.tsx` |
| 47 | `team_enable` | `/teams` | `pages/Teams.tsx` |
| 48 | `team_delete` | `/teams/:id` | `pages/TeamDetail.tsx` |
| 49 | `team_member_upsert` | `/teams/:id` | `pages/TeamDetail.tsx` |
| 50 | `team_member_remove` | `/teams/:id` | `pages/TeamDetail.tsx` |
| 51 | `project_upsert` | `/projects` | `pages/Projects.tsx` |
| 52 | `project_disable` | `/projects` | `pages/Projects.tsx` |
| 53 | `project_delete` | `/projects/:id` | `pages/ProjectDetail.tsx` |
| 54 | `agent_upsert` | `/agents` | `pages/Agents.tsx` |
| 55 | `agent_disable` | `/agents` | `pages/Agents.tsx` |
| 56 | `agent_enable` | `/agents` | `pages/Agents.tsx` |
| 57 | `key_set_note` | `/keys/:id` | `pages/KeyDetail.tsx` |
| 58 | `key_set_alias` | `/keys/:id` | `pages/KeyDetail.tsx` |
| 59 | `key_block` | `/keys/:id` | `pages/KeyDetail.tsx` |
| 60 | `key_unblock` | `/keys/:id` | `pages/KeyDetail.tsx` |
| 61 | `key_delete` | `/keys/:id` | `pages/KeyDetail.tsx` |
| 62 | `model_alias_upsert` | `/prices` | `pages/Prices.tsx` |
| 63 | `endpoint_price_binding_upsert` | `/prices` | `pages/Prices.tsx` |
| 64 | `endpoint_price_binding_remove` | `/prices` | `pages/Prices.tsx` |
| 65 | `key_set_expiry` | `/keys/:id` | `pages/KeyDetail.tsx` |
| 66 | `subscription_lifecycle_run` | `/subscriptions` | `pages/Subscriptions.tsx` |
| 67 | `cost_allocation_run` | `/cost-allocation` | `pages/CostAllocation.tsx` |
| 68 | `model_sync` | `/providers/:id` | `pages/ProviderDetail.tsx` |
| 69 | `alert_channel_upsert` | `/alerts` | `pages/Alerts.tsx` |
| 70 | `alert_rule_upsert` | `/alerts` | `pages/Alerts.tsx` |
| 71 | `alert_silence_add` | `/alerts` | `pages/Alerts.tsx` |
| 72 | `alert_silence_end` | `/alerts` | `pages/Alerts.tsx` |
| 73 | `alert_event_ack` | `/alerts` | `pages/Alerts.tsx` |
| 74 | `alert_evaluate` | `/alerts` | `pages/Alerts.tsx` |

## 检索证据

- `rg | rg -n "WRITE_KIND_ORDER|DIRECT_HANDLERS|OPS_HANDLERS|buildChatFormOutcome|keyCreateOp|buildQuotaUpsertOp|buildBillOp|buildBindingOp|saveAlertChannel|createAccount" aigateway-admin/server aigateway-admin/src aigateway-admin/tests` | 仓库管理面前后端、测试与脚本 | 确认 74 类注册表、对话分派与页面入口/共享构建函数现状，定位 74 类覆盖、页面入口守卫与代表类别一致性测试落点 | 2026-12-30
- `gh | gh issue view 121 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body,comments` | GitHub Issue #121 正文、标签与评论 | 核对 AC-1/AC-2、「不需要设计」理由确认 PASS 评论 8210788794、状态变更评论 8210792673 与测试缺口盘点评论 | 2026-12-30
- 读文件 | `/Users/luofisher/.orca/process-rules/test-plan.md`、`workflow.md`、`feature-map.md`、`/Users/luofisher/.orca/bots/bot-7/SOUL.md`、`docs/conventions/frontend.md`、`docs/conventions/admin-python.md`、`docs/conventions/clean-code.md` | 本机流程真源、角色边界与仓库规范 | 确认测试方案结构、AC 覆盖表与 verify-app 引用要求、人工验收证据规则、前端/后端测试注册方式 | 2026-12-30
- 读文件 | `aigateway-admin/server/chat/forms/__init__.py`、`server/chat/write.py`、`server/chat/validation.py`、`server/system/alerts.py`、`server/system/change_routes.py`、`server/auth/permissions.py`、`aigateway-admin/src/lib/chatFormOps.ts`、`aigateway-admin/src/App.tsx`、各页面与表单组件、`aigateway-admin/scripts/verify-app-core.mjs` | 仓库实现与工具 | 逐项核对 74 类操作/路由/权限/校验与页面入口标记，确认 `verify-app --plan` 需要 AC 首列引用 FM 编号及证据目录结构 | 2026-12-30
