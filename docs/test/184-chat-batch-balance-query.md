# #184 对话批量查询接入方余额测试方案

## 基本信息

- 关联议题：#184（需求，P2，v0.3.0）；已审设计：`docs/design/184-chat-batch-balance-query.md`（设计复审 PASS，提交 `57ed9ee2`）
- 分支：`OntologyAgent/issue-184-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-184-design`
- 测试范围：覆盖 AC-1 与 AC-2。
  - AC-1（页面线）：批量对话框接入方子集多选（页面传入已加载清单、默认全选、打开即查询全部、「查询所选」缓存优先、「刷新」对当前所选强制刷新、空选禁用并提示「至少选择一个接入方」）；失败项与不支持项展示本次批量 `queried_at`，不支持项注明「没有调用上游」；不支持类零上游请求、部分失败隔离、汇总计数；四个内部角色可用，无权限 403 且零上游；接口响应与对话工具结果逐项一致。
  - AC-2（对话线）：新增读工具 `query_provider_balances` 契约（省略/空串为全部、数组或逗号文本、1–100 个、去重保序、空数组/非法编号/超限返回 `invalid_provider_ids`；`refresh` 默认假、非布尔在调用查询前返回中文错误；返回 `ok/queried_at/refresh/summary{total,ok,unsupported,error}/results`，汇总与 `queried_at` 排在 `results` 前；成功与不支持项含 `preset_id`、失败项与 `provider_not_found` 不含；`reason_text`/`error_text` 取后端 `ERROR_TEXT`，未收录码走「不支持查询上游余额（码）」「余额查询失败（码）」兜底，`provider_not_found` 文案「没有这个接入方」；非 200 转中文错误且不触达上游）；`list_provider_balances` 按 #191（缺失/超过 5 分钟/时间不可解析的支持类含实验性按 100 分块 `query_balances(refresh=false)` 刷新后重读，全部成功才重读，失败保留首读并给 `refresh.ok=false`、`refresh.error`，新鲜与不支持/未知模板零上游，不提供强制刷新参数）；`SYSTEM_PROMPT` 按 #187 统一句补四个余额工具分工；A2UI 汇总文本（「共 N 项 · 成功 X · 不支持 Y · 失败 Z」）、表格（接入方、状态、结果或原因、最近查询时间）、实验性标记、失败/不支持文案、50 行截断；权限映射 `provider_balance.read` 不新增动作/角色；无权限双线拒绝且零上游、无副作用；工具计数动态不写死（本次同步把已有测试中写死的 54/133/50 绝对计数改为相对/动态断言）。
- 不测范围：不改余额适配器、网关缓存期限、模板声明与第三方报文；不改推理转发、计价、计费、用量事件与库结构；不测定时任务；不测页面布局样式；不连真实上游（对话/接口用假网关与临时 SQLite，页面交互按人工验收步骤走测试环境）；不改实现、设计、需求正文/AC 或优先级。
- 页面测试契约（断言依赖）：多选复选框 `data-testid="provider-balance-batch-option"` + `data-provider-id`；「查询所选」按钮 `data-testid="provider-balance-batch-query-selected"`（文案「查询所选」）；空选提示 `data-testid="provider-balance-batch-empty-hint"`（文案含「至少选择一个接入方」）；现有 `provider-balance-batch-refresh`（「刷新」）对当前所选生效；失败项与不支持项展示本次批量 `queried_at`，不支持项注明「没有调用上游」；`ProviderBalanceBatchDialog` 保留固定 `providerIds` 入参并新增已加载接入方清单入参（页面在 `Providers.tsx` 传入，不额外请求列表接口）。
- 测试框架与模拟(Mock)策略：后端 `aigateway-admin/tests/backend/test_chat_batch_balance.py`（`unittest` + `IsolatedAsyncioTestCase` / `httpx.ASGITransport`），临时登记库/管理库（`AuthStore.initialize()` 建快照表），`mock.patch.object(provider_balance, "load_gateway_presets")` 返回固定模板能力，`_gateway_call` 记录并返回假网关信封（含泄漏哨兵 `sk-SENTINEL-184-never-leak` 与上游地址哨兵），按 `fetched_at` 构造新鲜/过期/不可解析/缺失快照；对话全链路复用 `test_chat_error_closing.ChatErrorClosingBase` 的假模型 `MockTransport`，SSE 解析 `tool.result`/`a2ui` 并核对日志与库；权限用 `_role_of` 补丁并对照 `server.auth.permissions`。前端纯函数与源码接线断言追加在 `aigateway-admin/tests/frontend/providerBalance.test.mjs`（`node --test`）；浏览器回归扩展在 `aigateway-admin/scripts/check-provider-balance.mjs`，沿用临时 uvicorn + Playwright route 拦截 fixture。

## 逐条验收条件（AC）覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | `test_ac1_page_and_chat_batch_results_match_on_shared_selection`、`test_ac2_page_batch_subset_and_permission_roles`、`test_ac2_unauthorized_member_denied_both_lines_zero_upstream`；前端 `#184 页面批量查询请求携带所选子集，空选省略 provider_ids`、`#184 批量对话框：页面传入接入方清单、子集多选、空选禁用与逐项最近查询时间`；E2E `UT-E2E-09`（`check-provider-balance.mjs` 子集多选/查询所选/刷新/空选/queried_at 断言） | 后端 ASGI 接口单测（子集、汇总、顺序、不支持零上游、四角色 200、无权限 403、与对话工具逐项一致）；前端纯函数单测 + 源码接线断言；Playwright 浏览器回归（9 家接入方夹具，Mock 返回按 `provider_ids` 过滤，验证默认全选/查询所选/刷新/空选禁用与逐项时间） | 见失败证据 1）、2）、3）：页面批量接口与对话工具对照因 `query_provider_balances` 缺失失败（RED）；前端源码断言在「Providers.tsx 应向批量对话框传入 providers 清单」失败；E2E 在「批量失败与不支持项展示本次 queried_at，不支持项注明没有调用上游」失败 | 见人工验收步骤 1（FM-04；ChatUI 无对应功能地图编号）；`node aigateway-admin/scripts/verify-app.mjs --feature FM-04` |
| AC-2 | `test_ac2_query_provider_balances_contract_fields_and_fallbacks`、`test_ac2_query_provider_balances_unknown_error_code_fallback`、`test_ac2_query_provider_balances_refresh_and_gateway_status_field`、`test_ac2_query_provider_balances_omitted_and_string_ids_normalized`、`test_ac2_query_provider_balances_validation_and_errors`、`test_ac2_query_provider_balances_summary_precedes_results_for_truncation`、`test_ac2_query_provider_balances_declaration_and_permissions`、`test_ac2_query_provider_balances_a2ui_summary_table_and_truncation`、`test_ac2_list_provider_balances_auto_refreshes_missing_and_stale_supported`、`test_ac2_list_provider_balances_fresh_unsupported_and_unknown_no_upstream`、`test_ac2_list_provider_balances_provider_ids_scope`、`test_ac2_list_provider_balances_presets_unavailable_no_refresh`、`test_ac2_list_provider_balances_no_force_refresh_and_declaration`、`test_ac2_list_provider_balances_chunks_stale_ids_by_100`、`test_ac2_list_provider_balances_refresh_failure_keeps_first_read`、`test_ac2_system_prompt_unified_balance_tool_division`、`test_ac2_tool_inventory_relative_assertions`、`test_ac2_chat_sse_batch_tool_summary_a2ui_and_no_side_effects`、`test_ac2_unauthorized_member_denied_both_lines_zero_upstream` | 后端单测：工具直调与真实 `query_balances` 集成（字段/兜底/去重保序/refresh/错误/脱敏/快照）、A2UI 文本与表格及 50 行截断、`list_provider_balances` 刷新规则/分块/失败保留首读/无强制刷新/声明、`SYSTEM_PROMPT` 与工具计数动态断言、SSE 全链路（假模型工具调用 → 工具结果 → A2UI → 对话日志）与无权限双线 403 | 见失败证据 1）、2）：`query_provider_balances` 未声明/未落地，`list_provider_balances` 仍只读快照且无 `refresh` 摘要，`SYSTEM_PROMPT` 无统一句；A2UI 无汇总与表格；共 19 个后端用例失败（RED） | 见人工验收步骤 2、3（ChatUI 无对应功能地图编号；页面 FM-04） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-184-design`；分支：`OntologyAgent/issue-184-design`；本地提交范围见本次提交（只含测试方案、测试与测试脚本，未改实现、设计、需求正文/AC 或优先级，未推送）。

1）后端 RED（在 `aigateway-admin/` 下运行 `.venv/bin/python -m unittest tests.backend.test_chat_batch_balance -v`）：21 个用例，19 个失败、2 个通过（2 个通过为既有行为守卫：`test_ac2_unauthorized_member_denied_both_lines_zero_upstream`、`test_ac2_page_batch_subset_and_permission_roles`）。
   - `query_provider_balances` 未声明：工具契约、字段/兜底、refresh、入参归一化、校验、汇总前置、权限、A2UI、SSE 全链路与页面-对话对照用例失败，典型报错 `{'ok': False, 'error': '没有这个工具：query_provider_balances'}`、`AssertionError: 'query_provider_balances' not found in ...`、SSE `tool.result ok=False`。
   - `list_provider_balances` 仍返回 main 上只读快照：`refresh` 键缺失（`AssertionError: 'refresh' not found in {...}`），声明仍写「只读，不调用上游余额接口、不写快照」，未对过期/缺失项分块刷新（`Lists differ: [] != [100, 1]`）。
   - `SYSTEM_PROMPT` 缺统一句：`AssertionError: 'list_provider_balances' not found in '你是 AiGateway 管理面的助手...'`；`query_provider_balances` 未在 `READ_TOOLS`，工具清单相对断言失败。

2）前端 RED（在 `aigateway-admin/` 下运行 `node --test tests/frontend/providerBalance.test.mjs`）：25 个用例，24 个通过、1 个失败。
   - `#184 批量对话框：页面传入接入方清单、子集多选、空选禁用与逐项最近查询时间`：`AssertionError: Providers.tsx 应向批量对话框传入 providers 清单`；当前对话框无多选/「查询所选」/空选提示，失败项与不支持项也未展示 `queried_at`。
   - `#184 页面批量查询请求携带所选子集，空选省略 provider_ids` 通过（既有 `fetchProviderBalances` 行为守卫）。

3）浏览器回归 RED（在 `aigateway-admin/` 下先 `npm run build`，再 `node scripts/check-provider-balance.mjs`）：既有 UT-E2E-01..22 前序步骤通过，在新增断言处失败：`Error: [UT-E2E-09] 断言失败：批量失败与不支持项展示本次 queried_at，不支持项注明没有调用上游`（当前批量对话框失败项与不支持项无最近查询时间；后续子集多选/查询所选/刷新/空选断言同样未满足）。

4）既有回归基线与历史守卫变异（基线通过，临时改实现后失败，已还原并核对 SHA-256）：
   - 基线：`.venv/bin/python -m unittest tests.backend.test_chat_ops_coverage tests.backend.test_chat_api tests.backend.test_chat_read_tools_coverage tests.backend.test_chat_tool_permissions tests.backend.test_permissions tests.backend.test_provider_balance` 共 98 个用例通过；`node --test tests/frontend/providerBalance.test.mjs` 24 个既有用例通过（1 个新增 RED 除外）。
   - M1 批次去重与保序：把 `server/system/provider_balance.py` 的 `if item not in seen:` 改为 `if True:` → `BatchQueryTests.test_all_specified_dedupe_and_missing` 失败：`AssertionError: Lists differ: ['e-ok', 'missing', 'a-ok', 'e-ok'] != ['e-ok', 'missing', 'a-ok']`。还原后指纹 `e165b5313787147dfb11c72de5e79e9cfd88cbf51b979220029591c6cabb4a7e`。
   - M2 不支持类零上游：把 `provider_balance.py` 中 `query_balances` 与 `_run_query` 的 `if not capability["supported"]:` 临时改为 `if False:` → `BatchQueryTests.test_unsupported_only_zero_gateway_and_presets_failure` 失败：`AssertionError: {'total': 2, 'ok': 0, 'unsupported': 0, 'error': 2} != {'total': 2, 'ok': 0, 'unsupported': 2, 'error': 0}`。还原后指纹同上。
   - M3 只读权限守卫：把 `server/auth/permissions.py` 的 `provider_balance.read` 对 `internal_member` 从「禁止」临时改为「允许」→ `RoutePermissionTests.test_forbidden_roles_403_action_name` 失败：`AssertionError: 200 != 403 : ('internal_member', '/api/providers/deepseek/balance')`。还原后指纹 `96fce00c04f9e9f7633e898f1aba038378dccbfe549e0282903996a05477be77`。
   - M4 A2UI 余额表格：把 `server/chat/a2ui.py` 的 `"上游余额与额度"` 临时改为 `"上游余额与额度X"` → `ReadToolsCoverageTests.test_provider_balances_tool_and_a2ui` 失败：`AssertionError: '上游余额与额度X' != '上游余额与额度'`。还原后指纹 `f22b89a04791321b4710a7144f0b5f63a705b86f96c6408efb34058bc63ebcc3`。
   - M5 前端批量汇总：把 `src/lib/providerBalance.ts` 的 `summary.ok += 1` 临时改为 `summary.ok += 0` → `UT-FE-09 批量汇总与逐项状态一致` 失败（`Expected values to be strictly deep-equal`）。还原后指纹 `37cb4ac9064c71b89d46160358206f7e92f74147381c5e1c5c792f031eaeb66b`。
   - 还原后 `git status --short` 仅剩测试方案/测试/测试脚本改动；无实现文件残留改动。

## 人工验收步骤

只在测试环境执行（管理面地址、网关地址、slot 编号、镜像、可控假上游与请求日志位置、验收后恢复步骤以运维交付评论为准，不默认 8790/18081）。验收账号在执行验收的同一检出根目录按 [docs/environments.md](../environments.md)「验收账号」的只读命令 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 取得；不同角色账号由运维按权限矩阵准备，口令只走环境变量，不贴聊天/评论/截图/提交。管理面功能地图没有 ChatUI 对话面板与余额批量对话框条目（对齐 #234 先例）；接入方清单页按 `node aigateway-admin/scripts/verify-app.mjs --feature FM-04` 留证据到 `aigateway-admin/.local/verify-app/<run-id>/FM-04/`；本议题专项证据保存到 `aigateway-admin/.local/verify-app/<run-id>/chat-184/<AC>/`（对话框截图、接口返回、假上游请求日志摘要、ChatUI 截图/会话返回、对话日志脱敏摘录、权限 403 返回；口令、Cookie、令牌、明文密钥、上游地址与原始正文不写入证据，证据不提交版本库）。

**前提**：测试环境已按交付评论部署并健康；可控上游/假上游日志可用；登记库有多家接入方：支持类（至少一家可控成功、一家可控失败、一家可验证缓存/强制刷新、一家实验性模板）、不支持类（如 OpenAI 模板）与未知/无模板项；准备平台超管、运维、成本管理员、内部只读与至少一个无权限内部成员账号（无权限账号仅验证拒绝）。验收后按交付评论恢复环境与数据。

1. **AC-1 页面批量查询所选/全部接入方并返回逐项结果与汇总**
   - 四个有权限角色分别登录，打开「运行 → 接入方」(`/providers`)，点击「查询全部余额」。期望对话框列出全部接入方且默认全选，打开立即查询全部；逐项显示成功余额/额度与成功查询时间、失败原因与本次批量 `queried_at`、不支持原因与本次 `queried_at` 并注明「没有调用上游」；汇总显示总数/成功/不支持/失败计数；部分失败提示可见且不阻塞其他项；不支持类上游请求数为零；响应与页面无密钥或上游地址。
   - 取消勾选部分接入方后点「查询所选」：仅对所选支持类发请求（`refresh=false`），结果只含所选；再点「刷新」：对当前所选发 `refresh=true` 强制刷新（对照假上游日志确认绕过缓存/重新请求）；取消全部勾选：「查询所选」与「刷新」禁用并显示「至少选择一个接入方」。
   - 用无权限内部成员账号访问 `/providers` 与 `POST /api/providers/balances/query`：页面不显示余额查询入口/不请求余额接口，接口返回 403 `{"error":"forbidden","action":"provider_balance.read"}`，上游零请求；用其他外部/机器账号核对同样被拒。
   - 对照 `/api/providers/balances/latest` 与历史快照：逐项结果、时间与汇总一致；坏数据（可控失败）只影响对应项；接入方配置/路由与用量事件无变化。
   - 通过标准：全部与子集查询/刷新逐项与汇总正确、不支持类零上游、部分失败隔离、四权限角色可用、无权限拒绝零上游、无泄露。证据：对话框与接口返回截图/JSON、假上游请求日志摘要、FM-04 `verify-app` 目录、脱敏检查记录。

2. **AC-2 对话线发起全部/指定接入方批量余额查询并返回逐项/汇总**
   - 用内部只读或成本管理员账号打开 ChatUI：先问「查一下全部接入方余额」，再问「刷新这几家接入方余额（带具体接入方名称或编号）」。期望模型调用 `query_provider_balances`（首轮 `refresh=false`、指定子集/刷新轮 `refresh=true`），A2UI 显示汇总文本「共 N 项 · 成功 X · 不支持 Y · 失败 Z」与表格（接入方、状态、结果或原因、最近查询时间）；成功项显示余额或套餐额度摘要（实验性标「实验性支持」），失败项显示 `error_text`，不支持项显示 `reason_text` 并注明「没有调用上游」，失败/不支持项最近查询时间为本次 `queried_at`。同一批接入方与页面批量结果逐项对照一致；不支持类上游零请求、部分失败只影响对应项。
   - 查询范围与参数：指定单个或逗号分隔/数组编号、重复编号去重保序；省略为全部；非法编号/空数组/超 100 个返回中文 `invalid_provider_ids` 文案；`refresh` 非布尔返回中文错误且无上游请求。
   - `list_provider_balances` 分工（#191）：在快照新鲜（5 分钟内）与只有不支持类时问「看最新余额」不发上游请求；构造缺失或超过 5 分钟的支持类后询问，确认仅对缺失/过期支持类按 100 分块 `refresh=false` 自动刷新一次并重读，不支持/未知模板不发请求；上游失败时保留首读快照且刷新摘要标记失败；工具不接受强制刷新参数（强制刷新用 `query_provider_balances` 的 `refresh=true`）。
   - 脱敏与隔离：在 ChatUI 响应、`GET /api/chat/conversation/<id>`、`/api/chat/logs` 与证据中搜索测试密钥明文、上游地址与原始正文哨兵均不出现；查询前后接入方配置、线路/路由、推理请求与用量事件数不变，仅新增余额快照；对话日志含工具名、入参与结果且已脱敏。
   - 通过标准：对话批量查询/刷新与页面同口径一致，A2UI 汇总与表格正确，`list_provider_balances` 遵守 #191 自动刷新分工，零泄露、无配置/用量副作用。证据：ChatUI 截图/会话接口返回、`/api/chat/logs` 脱敏摘录、假上游日志摘要、页面同批对照结果。

3. **AC-2 无权限双线拒绝与推理/用量隔离**
   - 用无权限内部成员账号：ChatUI 无入口或 `GET /api/chat/info`、`POST /api/chat` 返回 403 `{"error":"forbidden","action":"chat.use"}`；页面 `POST /api/providers/balances/query` 返回 403 `provider_balance.read`；两条线均上游零请求、快照零写入。直接越权调用工具（如通过脚本）被拒且不触达查询函数。
   - 批量失败前后核对接入方配置、路由与用量事件数不变，推理请求正常（任选模型发一次推理成功），无错误用量新增。
   - 通过标准：无权限两线均拒且零上游/零快照；失败仅影响对应项、不改变配置/路由/推理/用量。证据：403 响应摘录（脱敏）、假上游请求日志（0 次）、快照与用量计数前后对照、推理请求成功记录。

## 检索证据

- `gh | gh issue view 184 --json title,body` | GitHub 议题 #184 正文与 AC-1/AC-2、不做什么、双线说明 | 2026-12-31
- 读文件 | `docs/design/184-chat-batch-balance-query.md`（提交 `57ed9ee2`） | 已审设计：`query_provider_balances` 契约、两线共用 `query_balances`、A2UI/`SYSTEM_PROMPT`、`list_provider_balances` 按 #191、页面子集多选与逐项时间、验证映射 | 2026-12-31
- git | `git show origin/OntologyAgent/issue-191-design:docs/design/191-balance-snapshot-auto-refresh.md`、`git show origin/OntologyAgent/issue-187-design:docs/design/187-balance-summary-chat.md` | 同批已审设计 | #191 新鲜度规则（支持类含实验性、缺失/超 5 分钟/不可解析、100 分块 `refresh=false`、全部成功重读、失败保留首读、`refresh` 四字段摘要、无强制刷新）；#187 `SYSTEM_PROMPT` 统一句工具分工 | 2026-12-31
- 读文件 | `aigateway-admin/server/system/provider_balance.py:39-75`、`:631-840`、`:1000-1078`；`server/system/inventory_routes.py:150-200`；`server/chat/tools.py:1202-1270`、`:2338-2890`；`server/chat/a2ui.py:185-300`、`:1511-1580`；`server/chat/routes.py:49-63`、`:336-440`；`server/auth/permissions.py:236-285`、`:480-500` | 仓库实现 | 错误码文案 `ERROR_TEXT`、批次校验/并发/白名单信封/快照、最新摘要行字段、A2UI 表格与 50 行模式、`SYSTEM_PROMPT`、工具声明/裁剪/复判、权限动作与路由 | 2026-12-31
- 读文件 | `aigateway-admin/src/components/app/ProviderBalanceBatchDialog.tsx`、`src/pages/Providers.tsx:170-240`、`:405-416`、`src/lib/providerBalance.ts:300-380`、`:1326-1368`、`:1620-1776` | 仓库前端 | 现有批量对话框仅查全部、无子集选择与失败/不支持项 `queried_at`；`batchSummaryText` 文案；`fetchProviderBalances` 已支持 `provider_ids`/`refresh`；页面自动刷新规则 | 2026-12-31
- 读文件 | `aigateway-admin/tests/backend/test_provider_balance.py`、`test_chat_ops_coverage.py`、`test_chat_api.py`、`test_chat_read_tools_coverage.py`、`test_chat_alerts_usage_events.py`、`test_chat_pricing_subscription_tracking.py`、`aigateway-admin/tests/frontend/providerBalance.test.mjs`、`aigateway-admin/scripts/check-provider-balance.mjs` | 仓库既有测试与回归脚本 | 复用临时库/假网关/MockTransport/Playwright fixture 方式；确认写死 54/133/50 的计数断言并改为动态/相对断言 | 2026-12-31
- 读文件 | `/Users/luofisher/.orca/process-rules/test-plan.md`、`workflow.md`、`feature-map.md`；`docs/test/234-runtime-status-chat.md` | 本机流程真源与同批测试方案范例 | 测试方案结构与 AC 覆盖表、RED/变异证据、人工步骤、`verify-app` 引用与 ChatUI 无功能地图编号的处理 | 2026-12-31
- 未核对 | 参考实现（LiteLLM / new-api / cc-switch）与外部文档 | 本机参考克隆 | 本议题只复用仓库既有余额查询与对话工具接线，无参考实现或外部协议依赖，未读取 | 2026-12-31
