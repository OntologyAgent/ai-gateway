# #241 用对话查价格表、订阅与跟踪提案测试方案

## 基本信息

- 关联议题：#241（需求，P2，v0.3.0）
- 分支：`OntologyAgent/issue-241-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-241-design`
- 设计文档：不需要设计（需求设计QA 不需要设计理由确认 PASS，评论 https://github.com/OntologyAgent/ai-gateway/issues/241#issuecomment-8211463612 ）
- 测试范围：覆盖 AC-1 至 AC-3。对话只读工具与页面同源接口逐项一致（价格表、计价规则、官方草案摘要、平台费、积分包、模型别名、接入点绑价、订阅套餐/模板/实例、成本分摊总览/周期/账单/分摊、跟踪状态/来源/运行/提案摘要）、A2UI 表格结构化展示、官方草案缺参中文提示、提案仅回摘要且不含原始拟改字段/快照正文/证据摘录、四内部角色可见与无权限/外部角色拒绝、只读不改库、既有读工具动作映射回归；覆盖对话目录工具 200 行与页面带 limit 接口 500 行（超限 422）、别名/绑价固定 500 行的展示上限边界，以及价格表页面接口无 limit 参数默认返回全部的现状。
- 不测范围：不新增对话工具或页面功能；不测任何写操作、提交变更、二次认证与落库；不测上游抓取与跟踪运行触发；不测生产环境；不重复既有价格/订阅/跟踪业务全量单测（由既有测试回归覆盖）。
- 测试框架与模拟(Mock)策略：管理面后端 `unittest`（`IsolatedAsyncioTestCase`、复用 `tests/backend/portal_fixture.py` 的 `PortalTestBase`）+ 临时 SQLite 管理库/登记库/身份库/用量库，经 httpx ASGITransport 调真实页面路由，对照 `chat_tools.dispatch` 的只读工具结果；用 `tracking_store` 造跟踪来源、快照、提案与失败运行（含哨兵字符串），直接插入成本账期/用量事件/持有与绑定；不联网、不读写真实 `.local/` 或 `keys/`。官方草案比较时冻结 `server.pricing.service.utc_now_iso` 避免跨秒漂移。

## 逐条 AC 覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | `test_ac1_price_catalog_tools_match_page_with_structured_tables_and_read_only`、`test_ac1_official_price_drafts_summary_matches_page_and_missing_parameters_prompt`、`test_ac1_ac2_display_limit_chat_200_vs_page_500_boundary` | 自动化后端接口与工具测试：临时库造价格/规则/别名/绑价/平台费/积分包/套餐与官方草案；逐项断言对话工具结果与 `/api/prices`、`/api/pricing/aliases`、`/api/pricing/endpoint-bindings`、`/api/pricing/rules`、`/api/pricing/fees`、`/api/pricing/credit-packs`、`/api/pricing/plans`、`/api/pricing/holdings`、`/api/pricing/official-drafts` 一致，A2UI 输出表格，缺 `provider_id`/缺 `model` 返回中文参数提示且不泄露 `fields`/`rule_json`，调用前后各表行哈希不变；501 行边界断言对话 200 行、页面 limit=500 取 500 且 limit=501 返回 422、别名/绑价 500 行 | 历史能力守卫，当前全绿；临时破坏/变异验证见失败证据 1)、2)、4)、6) | 见人工验收步骤 1：`verify-app --plan docs/test/241-chat-pricing-subscription-tracking.md --ac AC-1`（`FM-40`、`FM-41`、`FM-42`、`FM-43`）+ ChatUI 与对应页面逐项对照、官方草案摘要与缺参提示 |
| AC-2 | `test_ac2_subscription_and_cost_tools_match_page_and_read_only`、`test_ac2_tracking_tools_match_page_and_proposal_summary_boundary`、`test_ac1_ac2_display_limit_chat_200_vs_page_500_boundary` | 自动化后端接口与工具测试：临时库造订阅模板/持有/绑定/账期/用量事件与跟踪提案、运行、失败来源；断言对话模板/实例/成本总览/周期/账单/分摊与 `/api/pricing/subscription-templates`、`/api/subscriptions`、`/api/costs/periods`、`/api/costs/subscription-bills`、`/api/costs/allocation` 一致；跟踪状态/来源/运行与 `/api/tracking/overview`、`/api/tracking/providers`、`/api/tracking/runs` 一致且错误脱敏；提案字段严格白名单，只回摘要，不含 `proposed_fields`/快照正文/证据摘录（跟踪详情页仍可见，证明只是对话边界），调用前后行哈希不变 | 历史能力守卫，当前全绿；临时破坏/变异验证见失败证据 3) | 见人工验收步骤 2：`verify-app --plan docs/test/241-chat-pricing-subscription-tracking.md --ac AC-2`（`FM-37`、`FM-38`、`FM-39`、`FM-51`）+ ChatUI 对照订阅/成本/跟踪页与提案摘要边界 |
| AC-3 | `test_ac3_role_matrix_chat_and_page_visibility_consistent`、`test_ac3_external_and_forbidden_roles_rejected_and_read_tools_unchanged`；回归 `tests.backend.test_chat_read_tools_coverage`、`tests.backend.test_permissions` 等既有套件 | 自动化权限/路由矩阵与双线对照测试：四内部角色（平台超管、运维、成本管理员、内部只读）页面接口 200、`/api/chat/info` 含全部目标工具、对话结果与页面一致；内部成员/组织管理员/组织成员/机器账号与外部账号访问页面、`/api/chat/info`、`POST /api/chat` 均 403（`chat.use` 或对应读动作），越权工具调用不触达 `dispatch`；逐角色校验 `_tool_allowed` 与矩阵判定一致，既有读工具动作映射与声明数量不回归 | 历史能力守卫，当前全绿；临时破坏/变异验证见失败证据 3)、5) | 见人工验收步骤 3：`verify-app --plan docs/test/241-chat-pricing-subscription-tracking.md --ac AC-3`（`FM-48`）+ 多角色页面/ChatUI/接口拒绝对照 |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-241-design`；分支：`OntologyAgent/issue-241-design`；本地提交范围：`10f09093..HEAD`（仅新增测试方案与本测试文件，未改实现、设计、需求正文或状态标签，未推送）。测试使用临时目录与临时数据库，未触碰共享构建目录或本机口令。

基线命令与结果（既有实现已满足本故事全部 AC，无实现缺口需要 RED）：
- `cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_chat_pricing_subscription_tracking -v`：7 个用例全部通过（`Ran 7 tests ... OK`）。
- 相关既有套件回归：`cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_chat_read_tools_coverage tests.backend.test_chat_tracking tests.backend.test_pricing_drafts tests.backend.test_subscription_cost` 退出码 0。

历史能力守卫的临时破坏/变异验证（每次仅临时改动实现文件，运行对应用例确认失败后立即写回原文，恢复后核对 `sha256sum` 与 `git status`）：

1）对话目录工具 200 行上限：临时把 `aigateway-admin/server/chat/tools.py` 中 `tool_list_prices` 的 `limit=200` 改为 `limit=201` → `test_ac1_ac2_display_limit_chat_200_vs_page_500_boundary` 失败：`AssertionError: 201 != 200 : list_prices`。恢复后文件 SHA-256 `31fea74780cf7acc35ce1f425e39344683b0638ff7372404125d4c33e4dbe4d3`。
2）对话摘要不含原始拟改字段：临时在 `tools.py` 的 `tool_list_change_proposals` 返回项增加 `"proposed_fields": payload.get("proposed_fields")` → `test_ac2_tracking_tools_match_page_and_proposal_summary_boundary` 失败：`AssertionError: Items in the first set but not the second: 'proposed_fields'`。恢复后 `tools.py` 指纹同上。
3）工具动作映射：临时把 `aigateway-admin/server/auth/permissions.py` 中 `READ_TOOL_ACTIONS["list_prices"]` 由 `config.read` 改为 `config.write` → `test_ac3_role_matrix_chat_and_page_visibility_consistent` 失败：`AssertionError: False != True : ('cost_admin', 'list_prices')`。恢复后文件 SHA-256 `c648b14a1b15cbda9b2b3ab6e3a3dc578ed59b7965af22e303654eca3b88dfb1`。
4）页面 limit 500 上限：临时把 `aigateway-admin/server/pricing/routes.py` 中 `/api/pricing/rules` 的 `limit > 500` 改为 `limit > 501` → 边界用例失败：`AssertionError: 200 != 422`。恢复后文件 SHA-256 `c2a7f8dcab1625aaa26186b7c02625b1f538e1914fa34edd9aa10882245b819c`。
5）无权限角色进入对话：临时把 `permissions.py` 中矩阵 `chat.use.internal_member` 由「禁止」改为「允许」→ 角色矩阵用例失败：`AssertionError: 200 != 403 : ('internal_member', '{"configured":false,...}')`。恢复后 `permissions.py` 指纹同 3)。
6）官方草案缺参提示：临时在 `aigateway-admin/server/pricing/drafts.py` 中去掉 `model` 必填校验（改为 `model = ""`）→ `test_ac1_official_price_drafts_summary_matches_page_and_missing_parameters_prompt` 失败：`AssertionError: True is not false : {'provider_id': 'deepseek'}`。恢复后文件 SHA-256 `7bbbb0fabd3c863a7972c0f75ca5c5c5ab293af0f9d9405a4e09bb6983e47e7b`。

边界说明：实测 `/api/prices` 无 `limit` 参数、默认返回全部行（501 行场景返回 501），页面 500 行上限体现在 `/api/pricing/aliases`、`/api/pricing/endpoint-bindings` 固定 500 与其余目录接口 `limit` 参数最大 500（`limit=501` 返回 422 `invalid_limit`）；用例按此现状断言，未改实现。若产品要求价格表页面也统一截断 500 行，另立议题处理。

## 人工验收步骤

需要的账号与环境：测试环境以运维在本 Issue 评论交付的 slot 地址为准（slot1 管理面 `http://127.0.0.1:8790`/网关 `http://127.0.0.1:18081`，或 slot2 `http://127.0.0.1:8792`/`http://127.0.0.1:18091`）；验收管理员账号在启动测试环境的同一检出（工作树）仓库根目录执行 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 取得 `UAT_ADMIN_LOGIN`/`UAT_ADMIN_PASSWORD`，口令不贴评论、日志或证据。受限内部角色用平台管理员在账号管理页/接口创建的测试内部账号（运维、成本管理员、内部只读、内部成员）与外部测试账号。ChatUI 需要交付评论写明的可控对话模型/工具调用环境（或有效对话模型凭证）；缺该条件时记录环境阻塞并交运维，不编造结果。`verify-app` 执行前按 `environments.md` 设置 `AGW_ADMIN_BASE`、`AGW_ADMIN_USER`、`AGW_ADMIN_PASSWORD`；证据保存在 `aigateway-admin/.local/verify-app/<run-id>/FM-xx/`（不提交版本库；口令、Cookie、令牌不写入证据、日志或截图）。

1. **AC-1 对话查价格/规则/草案/平台费/积分包/别名/绑价与页面一致且只读**
   - 前提：测试环境有价格版本、计价规则、官方模板匹配的接入方与模型（如 deepseek/deepseek-flash）、平台费、积分包、模型别名与接入点绑价数据；ChatUI 可控模型环境可用。
   - 操作：执行 `node aigateway-admin/scripts/verify-app.mjs --plan docs/test/241-chat-pricing-subscription-tracking.md --ac AC-1` 保存 `FM-40`（价格表含价格条目/模型别名/接入点绑价页签）、`FM-41`（计价规则）、`FM-42`（平台费）、`FM-43`（积分包）证据；用管理员登录「价格表」「计价规则」「平台费」「积分包」页逐项记录代表数据；官方草案经接入方详情「官方计价草案」入口（`FM-05` 接入方详情页）或新建接入方向导第二步（`FM-07`）查看匹配到的草案摘要，或只读核对 `/api/pricing/official-drafts?provider_id=deepseek&model=deepseek-flash` 返回；再用同一账号打开右侧 ChatUI 依次询问价格表、计价规则、平台费、积分包、模型别名、接入点绑价与官方计价草案，并分别只给模型名（缺接入方）与只给接入方（缺模型）试缺参提示。
   - 期望：对话返回表格/摘要与对应页面逐项一致（价格数值/币种/生效期/状态、规则类型与基础价、费用百分比与基数、积分包面额/有效期、别名三段映射、绑价价格条目）；官方草案返回摘要（草案编号、基础价与规则目标、来源、待核对项）而非整页模板或完整 `rule_json`，缺参时提示 `provider_id 必填` / `model 必填`；操作前后价格、规则、费用、积分包、别名、绑价数据与审计无新增；无权角色不可见（见步骤 3）。页面与对话数据逐项对上；证据为 `verify-app` 摘要/接口返回 JSON、页面与 ChatUI 截图、对话日志脱敏摘录。
   - 通过标准：逐项一致、缺参提示可理解、只读无变更；证据保存于 `aigateway-admin/.local/verify-app/<run-id>/FM-40/`、`FM-41/`、`FM-42/`、`FM-43/` 及对应 ChatUI 截图/日志。

2. **AC-2 对话查订阅/成本分摊/跟踪摘要与页面一致且提案只给摘要**
   - 前提：测试环境已有订阅模板、订阅实例/绑定、成本分摊账期/账单/分摊结果与用量事件、跟踪来源/运行/待处理提案（含拟改字段与原文快照）。
   - 操作：执行 `node aigateway-admin/scripts/verify-app.mjs --plan docs/test/241-chat-pricing-subscription-tracking.md --ac AC-2` 保存 `FM-37`（订阅管理）、`FM-38`（订阅套餐与持有）、`FM-39`（订阅分摊）、`FM-51`（上游跟踪）证据；用管理员打开订阅管理、订阅套餐、订阅分摊与上游跟踪页记录模板/实例/周期/汇总/分项/状态与提案列表；再用同一账号在 ChatUI 依次询问订阅模板、订阅实例、成本分摊概览/周期/账单/分摊（指定账期与分组）、跟踪状态、跟踪来源、跟踪运行与跟踪提案摘要；在上游跟踪页打开同一提案详情核对拟改字段与证据摘录。
   - 期望：对话结果与页面一致（周期、账单金额/币种、分摊汇总与分项、提案状态/类型/标题/生效期/合并次数/证据链接）；对话中的跟踪提案只含摘要字段，不出现原始拟改字段、整页原文、快照正文或证据摘录（详情仍需在上游跟踪页查看）；操作前后订阅、账期、账单、分摊与提案数据不变；无权限角色不可见（见步骤 3）。证据为 `verify-app` 摘要/接口返回 JSON、页面与 ChatUI 截图、脱敏对话日志及提案列表/详情对照。
   - 通过标准：双线一致、提案摘要边界成立、只读无变更；证据保存于 `aigateway-admin/.local/verify-app/<run-id>/FM-37/`、`FM-38/`、`FM-39/`、`FM-51/` 及 ChatUI 截图/日志。

3. **AC-3 多角色页面与对话权限一致、外部/无权限账号被拒**
   - 前提：平台管理员准备运维、成本管理员、内部只读、内部成员测试内部账号与外部测试账号；权限矩阵已配置。
   - 操作：执行 `node aigateway-admin/scripts/verify-app.mjs --plan docs/test/241-chat-pricing-subscription-tracking.md --ac AC-3` 保存 `FM-48`（权限对照）证据；分别以平台管理员、运维、成本管理员、内部只读登录，查看价格表/计价规则/平台费/积分包/订阅管理/订阅分摊/上游跟踪页面并打开 ChatUI 询问同一对象，记录可见范围与结果；再以内部成员、外部账号登录尝试打开这些页面、打开/调用对话接口及直接调用工具，记录拒绝结果；对照权限对照页 `config.read`、`usage.summary.read`、`chat.use` 规则。
   - 期望：四个内部角色页面可见数据与 ChatUI 查询结果一致且都能打开对话；内部成员、组织角色、机器账号与外部账号在页面与对话入口均被拒（403，`chat.use` 或对应读动作），工具清单不可见、直接调用执行前被拒；外部账号不能进入 ChatUI；既有价格/订阅/跟踪页面与读工具行为不回归（配合回归套件通过）。
   - 通过标准：按角色列出的页面/对话可见范围与拒绝结果一致，越权均在前置拒绝；证据为权限矩阵与 `/api/chat/info` 清单、403 响应 JSON、各角色页面与 ChatUI 截图、脱敏日志、`verify-app` 输出目录。

## 检索证据

- rg | `rg -n "limit=200|limit=500|1 到 500|_draft_summary|list_change_proposals|list_subscription_costs" aigateway-admin/server/chat/tools.py aigateway-admin/server/pricing/routes.py aigateway-admin/server/chat/routes.py aigateway-admin/server/auth/permissions.py` | 仓库管理面 | 对话目录工具单次 200 行、页面目录接口 limit 上限 500（别名/绑价固定 500）、草案摘要字段白名单与提案摘要字段白名单均已有实现，无本轮新增实现改动 | 2026-12-30
- rg | `rg -n "tool_list_prices|tool_list_change_proposals|tool_list_subscription_costs|tool_tracking_status|class PortalTestBase" aigateway-admin/server/chat/tools.py aigateway-admin/tests/backend/portal_fixture.py` | 仓库测试与夹具 | 复用 `PortalTestBase` 临时库与 ASGI 路由对照模式，既有 `test_chat_read_tools_coverage.py` 有直接工具与页面比对先例 | 2026-12-30
- reference | 本次测试未引用或移植参考实现代码，未读取参考克隆；测试口径只依据 Issue #241 AC、设计确认评论与当前仓库代码 | 参考实现 | 未核对参考实现测试 | 2026-12-30
