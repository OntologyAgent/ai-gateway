# #182 订阅套餐额度窗口对话线测试方案

## 基本信息

- 关联议题：#182（需求，P1，v0.3.0）
- 分支：`OntologyAgent/issue-182-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-182-design`
- 设计文档：`docs/design/182-subscription-quota-window-chat.md`（设计提交 `a779ddea`）
- 统一口径（2026-12-31 需求设计QA/开发协调人确认）：以已审 #191 设计为准，`list_provider_balances` 查询时对缺失或超过 5 分钟的支持类接入方按页面同规则分块 `query_balances(refresh=false)` 自动刷新、全部成功后重读并返回 `refresh` 摘要；#182 在其上叠加 `support_label`、`unsupported_reason_text`、`error_text`、`quota_windows` 与 A2UI 富化列，不再断言旧“只读、不触上游”契约。#181 落地 `query_provider_balance`（字段 `unsupported_reason` / `reason_text` 与失败 `error` / `code` / `upstream_status`）；#183 的 `list_provider_balance_history` 由 #183 落地并保持只读、不调上游、不写快照（本方案只调用页面函数 `provider_balance.history` 校验快照一致性，不测 #183 工具）；#184 的 `query_provider_balances`（复数，含 `preset_id`、`reason_text`/`error_text`）不在本方案范围；#185/#193 只复用不重复登记。工具数量只做动态/相对断言，不写死 55/57。
- 测试范围：覆盖 AC-1 至 AC-2。额度窗口中文标签、已用/剩余百分比、状态、重置时间、原因与错误文案纯函数（与页面 `src/lib/providerBalance.ts` 同口径）；`query_provider_balance` 查询/刷新、`quota_windows` 派生字段、快照与页面/最新/历史一致、A2UI 接入方摘要 + 余额项/套餐额度窗口两张表；`list_provider_balances` 行派生字段、5 池上限、A2UI 原有列顺序与富化列；系统提示；不支持/未知模板/目录不可用/上游无套餐/成功无额度池/失败/参数错误的可读原因与不伪造 0；快照写入规则、失败隔离、权限可见性与越权执行前拒绝、零泄露。
- 不测范围：不改页面/网关/HTTP 接口/库表/权限矩阵；不测第三方真实套餐接口报文（只在可控上游与既有模板声明下验收）；不测历史查询对话工具（#183）、批量查询对话工具（#184）、自动刷新自身规则（#191，由 #191 测试覆盖；本方案仅做接口兼容与新鲜快照不误触发验证）；不测生产环境与真实计费/用量事件；不重复既有余额页面、历史与权限全量单测。
- 测试框架与模拟(Mock)策略：管理面后端 `unittest`（标准库）+ 临时 SQLite 管理库（`AuthStore.initialize()` 建 v13 快照表）与登记库（`providers` 表）；直接调 `chat_tools.dispatch` / `chat_routes.run_tool` / `chat_a2ui.blocks_for_tool` 与 `provider_balance` 服务函数；`load_gateway_presets` 返回固定订阅/不支持/无能力模板，`_gateway_call` 用 Mock 返回可控网关信封（含哨兵 `SENTINEL-182-*` 上游地址、密钥、原始正文与额外字段），`query_balances` 在新鲜快照测试中打桩防止误触发网络；不联网、不读写真实本机口令与库；构造时间全部相对当前时间生成（`now` 减数分钟为新鲜快照，重置时间用 `now` 加正偏移），历史测试把 `balance_history._now_utc` 冻结为 `now+10 分钟`，不写死绝对未来/过去日期（遵循 2027-01-01 COO 新规）。历史守卫用例当前即通过，按规范做临时变异验证并记录还原指纹。

## 逐条 AC 覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | `test_ac1_window_labels_match_page_rules`、`test_ac1_percent_state_reset_match_page_rules`、`test_ac1_reason_and_error_text_match_page`、`test_ac1_query_tool_windows_refresh_snapshot_and_a2ui_two_tables`、`test_ac1_list_tool_enriches_rows_and_keeps_table_column_order`、`test_ac1_tool_declarations_and_system_prompt_guide_balance_tools`；回归 `test_guard_page_service_snapshot_policy_permissions_and_list_contract` | 自动化后端单测：临时库造订阅型实验模板（`kimi-coding`）与可控网关信封，返回 5 小时/周/月/月总额度/月编程额度窗口、余额项、重置时间、缓存/实验性标记与哨兵；断言窗口标签（`5h`/`5_hour`/`week`/`weekly`/`7d`/`day`/`daily`/`24h`/`month`/`monthly`/`month_total`/`month_code`/空/未知等）、已用/剩余百分比（`%` 直取、计数型 used/limit、used/(used+remaining)、100−remaining/limit、钳制 0–100 保留一位小数、缺值空并显示「—」不补 0）、状态（正常/偏高≥80/已用尽/无限/未知）、重置文案（UTC RFC3339 / 重置时间未知 / 不设重置）、原因与错误文案与页面同词同兜底；`query_provider_balance` 默认查询与 `refresh=true` 刷新分别传网关标志，返回 `quota_windows` 派生字段与可读原因、`balance`/`quota` 分开，刷新后快照被 `list_provider_balances`、`latest_balances`、`history` 与页面服务读到同值；A2UI 输出摘要（支持/实验性、抓取时间、缓存或实时、是否写快照）与余额项、套餐额度窗口两张表，成功无额度池显示「无套餐额度」；`list_provider_balances` 行带 `support_label`/`unsupported_reason_text`/`error_text`/`quota_windows` 且保留 5 池上限与列顺序，套餐额度列逐项含窗口/已用/剩余/重置/状态；系统提示含两工具与刷新引导；响应/界面无哨兵泄露 | 见失败证据 RED 1)–6)；守卫变异见 1)–6) | 见人工验收步骤 1：`verify-app --plan docs/test/182-subscription-quota-window.md --ac AC-1`（`FM-05`、`FM-37`）+ ChatUI 查询/刷新与页面逐项对照 |
| AC-2 | `test_ac2_unsupported_no_plan_catalog_unavailable_show_reason_without_fake_zero`、`test_ac2_failure_readable_error_snapshot_and_isolation`、`test_ac2_query_tool_argument_validation_no_gateway_no_snapshot`、`test_ac2_permissions_visibility_and_forbidden_roles_never_reach_service`；回归 `test_guard_page_service_snapshot_policy_permissions_and_list_contract` | 自动化后端单测：构造模板不支持（`requires_admin_key`/`no_adapter`）、未知模板（`unknown_preset`）、目录不可用（`presets_unavailable`）、上游无套餐（`no_active_plan`）、成功无额度池、上游错误（`balance_http_error` 401）与超时（`balance_timeout`）、参数错误与无权限账号；断言两工具 A2UI 均为可读文本提示（「不支持：原因」「当前没有有效套餐」/「无套餐额度」/可读错误），不渲染 0 值、空进度条或空表；不支持/参数错误不调网关不写快照，失败只写错误快照且 `payload_json` 为 `{}` 不伪造余额，失败后登记库/接入方启停/其他接入方数据不变且另一接入方查询正常，列表显示可读 `error_text` 与「未查询」；`query_provider_balance` 工具层拒绝缺/非字符串 `provider_id`、非布尔 `refresh` 不触服务，非法编号/不存在接入方返回可读错误且不写快照；`READ_TOOL_ACTIONS` 两工具均为 `provider_balance.read`，四内部角色可见可用，内部成员/组织角色/机器账号看不到且 `run_tool` 在触达服务与网关前拒绝、无快照；四条余额路由分类不变 | 见失败证据 RED 7)–10)；守卫变异见 1)、5) | 见人工验收步骤 2：`verify-app --plan docs/test/182-subscription-quota-window.md --ac AC-2`（`FM-05`、`FM-37`、`FM-48`）+ 页面与 ChatUI 逐场景原因、快照与拒绝记录 |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-182-design`；分支：`OntologyAgent/issue-182-design`；本地提交范围：设计提交 `a779ddea` 之后仅新增本测试方案与 `aigateway-admin/tests/backend/test_subscription_quota_window_chat.py`（未改实现、设计、需求正文或状态标签，未推送）。

基线命令与 RED（实现缺失）：`cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_subscription_quota_window_chat -v`，当前 11 个用例：1 个历史守卫通过、10 个新行为用例失败（含子用例共 18 个 FAIL，`Ran 11 tests ... FAILED (failures=18)`）。逐项摘要：

1) `test_ac1_window_labels_match_page_rules`：失败 `AssertionError: None is not an instance of <class 'list'> : list_provider_balances 行需按设计带 quota_windows`（行派生字段缺失）。
2) `test_ac1_percent_state_reset_match_page_rules`：同上，`quota_windows` 缺失，百分比/状态/重置派生字段未实现。
3) `test_ac1_reason_and_error_text_match_page`：失败 `provider_balance 需提供 unsupported_reason_text(code)`（原因/错误文案函数未实现）。
4) `test_ac1_query_tool_windows_refresh_snapshot_and_a2ui_two_tables`：失败 `{'ok': False, 'error': '没有这个工具：query_provider_balance'}`（查询/刷新工具未实现）。
5) `test_ac1_list_tool_enriches_rows_and_keeps_table_column_order`：失败 `AssertionError: None != '实验性支持'`（`support_label` 等派生字段未实现）。
6) `test_ac1_tool_declarations_and_system_prompt_guide_balance_tools`：失败 `'query_provider_balance' not found in [...]`（工具声明与系统提示未实现）。
7) `test_ac2_unsupported_no_plan_catalog_unavailable_show_reason_without_fake_zero`：失败 `{'ok': False, 'error': '没有这个工具：query_provider_balance'}`（不支持/无套餐/目录不可用对话分支未实现）。
8) `test_ac2_failure_readable_error_snapshot_and_isolation`：失败 `AssertionError: 0 != 1`（工具未实现，网关未被调用）。
9) `test_ac2_query_tool_argument_validation_no_gateway_no_snapshot`：失败 `没有这个工具：query_provider_balance`（参数校验分支未实现）。
10) `test_ac2_permissions_visibility_and_forbidden_roles_never_reach_service`：失败 `AssertionError: None != 'provider_balance.read'`（`READ_TOOL_ACTIONS` 与工具可见性未实现）。
11) `test_guard_page_service_snapshot_policy_permissions_and_list_contract`：基线通过（既有页面余额服务、快照口径、权限分类与 `list_provider_balances` 5 池上限/列顺序守卫）。

历史能力守卫的临时变异验证（每次仅临时改动实现文件，运行 `tests.backend.test_subscription_quota_window_chat.ExistingBalanceContractGuardTests` 确认失败后立即写回原文，恢复后核对 `sha256sum` 与 `git status`，恢复后仅剩测试文件未跟踪改动）：

1) 不支持接入方仍写快照：临时在 `aigateway-admin/server/system/provider_balance.py` 的 `_run_query` 不支持分支加 `_record(admin_db, provider_id, preset_id, None, {"status": "ok", "fetched_at": _now_iso()})` → 守卫用例失败：`AssertionError: Lists differ: [{'id': 'pb_...` 快照列表非空 `!= []`。恢复后 `provider_balance.py` SHA-256 `e165b5313787147dfb11c72de5e79e9cfd88cbf51b979220029591c6cabb4a7e`。
2) 额度池不再白名单投影：临时把 `provider_balance.py` 的 `_project_quota` 改为 `pools.append(dict(pool))` → 守卫用例失败：`AssertionError: 'SENTINEL-182-RAW-BODY' unexpectedly found in '{"provider_id": ...}'`。恢复后指纹同上。
3) 真实成功查询不写快照：临时把 `provider_balance.py` 的 `_run_query` 成功分支 `recorded = _record(...)` 改为 `recorded = False` → 守卫用例失败：`AssertionError: False is not true`（`history_recorded`）。恢复后指纹同上。
4) `list_provider_balances` 去 5 条额度池上限：临时把 `aigateway-admin/server/chat/tools.py` 的 `(raw_quota.get("pools") or [])[:5]` 改为 `[:6]` → 守卫用例失败：`AssertionError: 6 != 5`。恢复后 `tools.py` SHA-256 `d95567928103947a664c3ffe2faea494da0fda572eb15a45d4b786319bb14be1`。
5) 列表工具动作映射改错：临时把 `aigateway-admin/server/auth/permissions.py` 的 `READ_TOOL_ACTIONS["list_provider_balances"]` 由 `provider_balance.read` 改为 `config.write` → 守卫用例失败：`AssertionError: 'config.write' != 'provider_balance.read'`。恢复后 `permissions.py` SHA-256 `96fce00c04f9e9f7633e898f1aba038378dccbfe549e0282903996a05477be77`。
6) A2UI 余额表列顺序变更：临时把 `aigateway-admin/server/chat/a2ui.py` 的 `list_provider_balances` 表列 `["接入方", "支持", ...]` 改为 `["支持", "接入方", ...]` → 守卫用例失败：`AssertionError: Lists differ: ['支持', '接入方', ...] != ['接入方', '支持', ...]`。恢复后 `a2ui.py` SHA-256 `f22b89a04791321b4710a7144f0b5f63a705b86f96c6408efb34058bc63ebcc3`。

## 人工验收步骤

需要的账号与环境：以运维在本 Issue 评论交付的 slot 地址为准（slot1 管理面 `http://127.0.0.1:8790`/网关 `http://127.0.0.1:18081`，或 slot2 管理面 `http://127.0.0.1:8792`/网关 `http://127.0.0.1:18091`）；管理员账号在启动测试环境的同一检出（工作树）仓库根目录运行 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 取得 `UAT_ADMIN_LOGIN`/`UAT_ADMIN_PASSWORD`，口令不贴评论、日志或证据。ChatUI 需要交付评论写明的可控对话模型/工具调用环境与可控假上游（含返回 5 小时/周/月/月总额度/月编程额度窗口、无套餐、错误/超时的调用方式、请求日志位置与验收后恢复步骤）；缺该条件时记录环境阻塞并交运维，不编造结果。`verify-app` 执行前按环境说明设置 `AGW_ADMIN_BASE`、`AGW_ADMIN_USER`、`AGW_ADMIN_PASSWORD`；证据保存在 `aigateway-admin/.local/verify-app/<run-id>/FM-xx/`（不提交版本库；口令、Cookie、令牌、上游密钥不写入证据、日志或截图）。

1. **AC-1 页面与对话展示订阅套餐额度窗口且数据一致、可刷新**
   - 前提：测试环境有订阅型接入方（可用 `zhipu-coding`/`kimi-coding`/`minimax-coding` 模板，如 `kimi-coding`，模板声明实验性余额能力），可控上游按运维交付方式返回多个额度窗口（含窗口标识、已用/剩余或百分比、重置时间）与余额项；管理员具备 `provider_balance.read`。
   - 操作：在仓库根执行 `node aigateway-admin/scripts/verify-app.mjs --plan docs/test/182-subscription-quota-window.md --ac AC-1` 保存 `FM-05`（`/providers/:id` 接入方详情与「查询余额」弹窗）和 `FM-37`（`/subscriptions` 订阅管理额度列）证据；用管理员打开 `/providers/:id` 点「查询余额」与「刷新」，记录 `/api/providers/{id}/balance`（`refresh=false/true`）返回、页面截图，并再次打开弹窗核对；在 ChatUI 输入「查询某接入方套餐额度」与「刷新某接入方套餐额度」，记录工具调用（应为 `query_provider_balance`，刷新带 `refresh=true`）、工具结果与 A2UI 两张表截图；对照 `GET /api/providers/balances/latest?provider_ids=...` 与 `GET /api/providers/{id}/balance/history` 同一快照。
   - 期望：页面与对话逐项一致：窗口类型/标识（5h/周/月/月总额度/月编程额度等）、已用与剩余（或百分比）、状态（正常/偏高/已用尽/无限/未知，无数据为「—」）、重置时间（UTC RFC3339，缺失「重置时间未知」，无限「不设重置」）；余额项与套餐额度窗口分列分表不混算；摘要显示抓取时间、缓存/实时与实验性标记、是否写快照；刷新后 `fetched_at` 更新、`cached=false`，页面/最新/历史读到同一条新快照；响应、界面、证据不含上游密钥、地址、原始正文或哨兵值。
   - 通过标准：页面与对话逐项一致、刷新写入同一快照、零泄露；证据为 `verify-app` 输出目录 `aigateway-admin/.local/verify-app/<run-id>/FM-05/`、`FM-37/` 的 `api-*.json`、截图与日志，以及 ChatUI 查询/刷新截图与脱敏对话日志（存同目录，如 `FM-05/chatui-query.png`、`FM-05/chatui-refresh.png`）。

2. **AC-2 不支持/无套餐/失败与无权限场景有明确边界且不伪造 0**
   - 前提：测试环境准备模板不支持或未知模板接入方、可控上游返回无套餐（`no_active_plan`）与上游错误/超时的接入方、成功但无额度池的接入方，以及无 `provider_balance.read` 的受限内部/组织/机器账号和至少一个正常接入方。
   - 操作：执行 `node aigateway-admin/scripts/verify-app.mjs --plan docs/test/182-subscription-quota-window.md --ac AC-2` 保存 `FM-05`、`FM-37` 与 `FM-48`（`/permissions` 权限对照）证据；用管理员在 `/providers/:id` 与 `/subscriptions` 逐场景查询并记录接口返回、页面与快照；在 ChatUI 对同样场景发起查询/刷新，记录工具结果与 A2UI 文本/表格；失败后对正常接入方再查一次并发送一次正常推理请求；用无权限账号尝试页面接口、`/api/chat` 与直接调用工具，记录拒绝响应与上游请求日志。
   - 期望：模板不支持/未知模板/目录不可用显示「不支持：原因」（如「不支持：这个模板没有声明余额能力」「不支持：接入方模板不存在」「不支持：暂时读不到网关模板目录」），上游无套餐显示「当前没有有效套餐」，成功无额度池显示「无套餐额度」，失败显示可读原因（`balance_http_error` 含「HTTP 状态」）；均不显示伪造 0、空进度条或空表面板；不支持/参数错误不调网关不写快照，失败只写错误快照且不伪造余额，不影响推理、路由、熔断、接入方启停与其他接入方数据；无权限账号页面 403、对话看不到工具且直接调用在触达服务与上游前被拒，无快照写入；对话日志脱敏。
   - 通过标准：逐场景原因文案与页面一致、无伪造 0、失败隔离与快照规则正确、无权限两线均拒且上游/快照零新增；证据为 `aigateway-admin/.local/verify-app/<run-id>/FM-05/`、`FM-37/`、`FM-48/` 的接口返回 JSON、页面与 ChatUI 截图、快照行记录、可控上游请求日志脱敏摘要与 403 响应；证据文件不提交版本库。

## 检索证据

- gh | `gh issue view 182 --json number,title,body,labels,state` | GitHub Issue #182 | 用户故事、AC-1/AC-2、双线说明与设计文档链接；页面线已实现，需补对话线且不能仅以差异说明通过 | 2026-12-31
- 读文件 | `docs/design/182-subscription-quota-window-chat.md:17-33`、`docs/design/182-subscription-quota-window-chat.md:60-68` | 仓库设计 | 额度窗口标签/百分比/状态/重置/原因文案规则、`quota_windows` 派生字段、两工具 A2UI 展示、权限与系统提示、验证映射 | 2026-12-31
- git | `git show 29ed6c17:docs/design/181-...`、`git show 26b23740:docs/design/191-...`、`git show a9e8f995:docs/design/183-...`、`git show 5f5c0fd4 -- docs/design/183-balance-history-chat-query.md` | 同批设计分支 | #181 `query_provider_balance` 契约与字段；#191 `list_provider_balances` 自动刷新、`refresh` 摘要与 5 分钟规则；#183 新设计按 #191 口径同步且历史工具只读 | 2026-12-31
- 读文件 | `aigateway-admin/src/lib/providerBalance.ts:260-360`、`:480-730`、`:1177-1250`；`aigateway-admin/tests/frontend/providerBalance.test.mjs` UT-FE-01~04 | 仓库管理面前端 | 页面原因/错误/支持状态文案、窗口标签、百分比公式、状态阈值、重置时间与前端纯函数期望值，Python 测试用同一组输入交叉核对 | 2026-12-31
- 读文件 | `aigateway-admin/server/system/provider_balance.py:39-74`、`:308-375`、`:478-628`、`:990-1035`；`aigateway-admin/server/system/balance_history.py:240-294`、`:420-455` | 仓库管理面后端 | 现有 `ERROR_TEXT`、信封白名单投影、单查/批量/最新/历史与快照写入/保留；无对话格式化函数与查询工具 | 2026-12-31
- 读文件 | `aigateway-admin/server/chat/tools.py:1202-1270`、`:2595-2605`；`aigateway-admin/server/chat/a2ui.py:185-188`、`:1511-1568`；`aigateway-admin/server/chat/routes.py:49-70`、`:336-424`；`aigateway-admin/server/auth/permissions.py:115`、`:261`、`:488-491` | 仓库管理面后端 | 现有 `list_provider_balances` 白名单与 A2UI 列、工具按动作裁剪与执行前复判、四条余额路由 `provider_balance.read`、系统提示无余额工具引导 | 2026-12-31
- rg | `rg -n "zhipu_coding_quota|kimi_coding_quota|minimax_coding_quota" gateway/provider-presets.json gateway/src/balance/parsers.rs` | 仓库数据面 | 三个订阅模板声明实验性额度适配器；本方案不改适配器与第三方报文，仅验收既有模板声明与可控信封 | 2026-12-31
- 读文件 | `docs/feature-map.md` FM-05、FM-37、FM-48 | 仓库功能地图 | 接入方详情、订阅管理、权限对照的人工验收入口与 `verify-app` 功能编号 | 2026-12-31
- 未核对 | 参考实现（LiteLLM / new-api / cc-switch） | 本机参考克隆 | 本方案只复用本仓库页面与后端既有口径，未读取或复制参考实现代码，未核对 | 2026-12-31
- 读文件 | `/Users/luofisher/.orca/process-rules/test-plan.md`、`workflow.md`、`docs/feature-map.md`、`docs/conventions/README.md` | 本机流程真源与仓库规范 | 测试方案结构、防漂移断言、相对当前时间（不写死绝对未来/过去日期）、动态空闲端口/不共享临时路径、失败样本不得丢弃；人工验收引用 `verify-app` 与 `FM-05`/`FM-37`/`FM-48` | 2027-01-01

## 测试维护说明（2026-12-31 实现提交 21fb3512 / 合 main 3331ca99 后）

- 实现后按 #182 设计与 #191 统一自动刷口径修订 2 处测试侧断言（不改产品代码，不削弱原断言强度）：
  1. `tests/backend/test_chat_balance_auto_refresh.py`（#191 既有测试）`list_provider_balances` 行键集合期望加入 #182 新增四字段 `support_label`、`unsupported_reason_text`、`error_text`、`quota_windows`（与 `test_subscription_quota_window_chat.py` 的 DERIVED_182_KEYS 断言一致）。
  2. `tests/backend/test_subscription_quota_window_chat.py` 新鲜快照不触发自动刷新用例：为实验性支持类 `zhipu-coding` 补一条新鲜快照（`preset_id=zhipu-coding`、`adapter=zhipu_coding_quota`、余额/额度池为空、2 分钟前），使作用域内全部支持类接入方均有新鲜快照；保留「`refresh.attempted` 为 False、`query_balances` 不被调用（打桩抛异常不触发）」断言，符合 #191「缺失或超 5 分钟的支持类自动刷新」口径。
- 复跑：`cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_chat_balance_auto_refresh tests.backend.test_subscription_quota_window_chat -v` → Ran 24 tests OK（本地 `21fb3512` 之上）。

## 测试夹具时间漂移修正（2026-12-31，PR #458 head 278c4fc7 之上）

- CI 管理面失败 `test_ac1_list_tool_enriches_rows_and_keeps_table_column_order`（`refresh.attempted` 为 True）：根因是测试模块导入时固定 `NOW`，全量套件运行约 130–140 秒后 `kimi-coding` 等快照年龄（原 `-3min`）超过 5 分钟，按 #191 规则正确触发自动刷新；非实现缺陷。
- 修订（只改测试夹具与说明，不改断言/期望、不改实现关自动刷新）：
  1. 删除模块级 `NOW`/`FETCHED_AT` 常量；`_ts()` 每次调用按 `datetime.now(timezone.utc)` 现取基准（`_now()`），`_subscription_envelope`/`_latest_row` 默认 `fetched_at=None` 时调用时生成 `_ts(seconds=-10)`。
  2. `balance_history._now_utc` 冻结 mock 改为 `_now() + timedelta(minutes=10)`（调用时基准）。
  3. 快照/信封 `fetched_at` 偏移统一改为安全秒级：list 新鲜快照用例 kimi `-10s`、zhipu `-8s`、empty `-6s`、deepseek 旧成功 `-20s`、deepseek 最新错误 `-5s`；其余新鲜/查询夹具 `-5s`~`-40s`。全量套件即使运行数分钟，年龄仍远小于 300 秒阈值。
- 复跑：`cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_subscription_quota_window_chat tests.backend.test_chat_balance_auto_refresh -v` → Ran 24 tests OK。
