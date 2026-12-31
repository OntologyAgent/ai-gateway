# #191 余额快照自动刷新补齐对话线测试方案

## 基本信息

- 关联议题：#191（需求，P2，v0.3.0）
- 分支：`OntologyAgent/issue-191-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-191-design`
- 设计文档：`docs/design/191-balance-snapshot-auto-refresh.md`（设计分支提交 `26b23740`）
- 测试范围：覆盖 AC-1 至 AC-3。页面线自动刷新规则回归（概览、接入方列表、接入方详情、订阅管理、用量与花费五页，页面代码不改）；对话工具 `list_provider_balances` 按页面同一 5 分钟规则（`supported`/`experimental`，不按启停过滤；缺失、抓取时间缺失/不可解析、`>=300` 秒过期）刷新缺失或过期快照、按 100 分块调用 `query_balances(refresh=false)` 后重读、`refresh` 摘要（`attempted`/`stale_provider_ids`/`ok`/`error`）、非 200/异常保留首读、部分上游失败重读后显示错误状态与上次成功时间且不伪造 0、指定范围与未知编号忽略、白名单零泄露、首次读取失败与非法参数不触发刷新；A2UI 表格标题附刷新结果、列不变、失败行显示错误原因文案与最新查询时间；工具声明/结果说明/README 如实写明会刷新且不提供强制刷新参数；无权限角色工具不可见、执行前拒绝且不读快照不请求上游；权限动作与工具清单不新增。
- 不测范围：不改页面线代码与页面交互（#191 设计明确页面线保持不动，由既有页面测试与回归脚本覆盖）；不改余额适配器、模板声明、网关 30 秒缓存与四条余额 HTTP 接口；不测 #181/#183/#184 新增的余额查询/历史/批量工具（独立议题）；不测第三方上游官方报文；不测定时轮询（本议题明确不做）。
- 测试框架与模拟(Mock)策略：
  - 后端：`aigateway-admin/tests/backend/test_chat_balance_auto_refresh.py`，`unittest` + `unittest.mock` 打桩 `provider_balance.latest_balances` 与 `provider_balance.query_balances`，按调用次序返回构造的最新摘要/重读摘要与批量结果；用相对当前 UTC 时间构造新鲜、`>=5` 分钟、缺失、不可解析时间、错误快照、`unsupported`/`unknown`、停用支持类等行；哨兵字符串放入原始正文、错误响应与上游地址做零泄露断言。相关既有测试 `tests.backend.test_chat_ops_coverage` 只把余额表格标题断言改为前缀匹配（列不变），不硬编码全局工具计数。
  - 前端：沿用既有 `aigateway-admin/tests/frontend/providerBalance.test.mjs`（`UT-PANEL-09`、`UT-PANEL-10`）与 `aigateway-admin/scripts/check-provider-balance.mjs`（`UT-E2E-22` 等五页自动刷新回归），本议题不改页面代码。
  - 全局计数与并行议题协调：#191 不新增工具、不改权限动作，新增测试不写死 `READ_TOOLS`/`DECLARATIONS`/角色工具总数，均从 `chat_routes._tool_schemas` 与 `perm.MATRIX_ZH` 动态推导；既有共享注册表计数断言（`test_chat_ops_coverage.py`、`test_chat_api.py`、`test_chat_tool_permissions.py`、`test_chat_read_tools_coverage.py`、`test_chat_alerts_usage_events.py` 等）属 #181/#183/#184 各自新增工具时更新范围，本方案不改其计数。

## 逐条验收条件（AC）覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | 页面线回归 `UT-PANEL-09 自动刷新判定：仅支持类且缺失或超过 5 分钟的快照进入刷新`、`UT-PANEL-10 打开页面自动刷新：过期时批量查询后重读，新鲜时不查询`、`scripts/check-provider-balance.mjs`（`UT-E2E-22` 等五页自动刷新）；对话侧规则对照 `test_ac3_stale_selection_matches_page_five_minute_rule_fixture` | 自动化前端纯函数与浏览器回归（既有，页面代码不改）+ 后端用与 `UT-PANEL-09` 同一组构造数据对照 5 分钟规则与刷新集合（`supported`/`experimental`、`unsupported`/`unknown` 不刷新） | 后端 RED 见失败证据 1）：对话侧无刷新，`query_balances` 调用 0 次；页面线既有基线 23 通过 | 见人工验收步骤 1（`FM-03`、`FM-04`、`FM-05`、`FM-37`、`FM-22`；`verify-app --plan docs/test/191-balance-snapshot-auto-refresh.md --ac AC-1` + 既有 `check-provider-balance.mjs`） |
| AC-2 | 后端 `test_ac2_no_permission_does_not_read_snapshot_or_request_upstream`、`test_ac2_a2ui_refresh_title_columns_failure_reason_and_query_time`、`test_ac3_refresh_failure_keeps_first_snapshot_and_reports_error`、`test_ac3_partial_upstream_error_after_refresh_shows_error_and_no_fake_zero`；既有 `test_chat_tool_permissions.py` SSE 全链路与页面线 `UT-PANEL-07`/`UT-E2E` 无权限与失败回归 | 自动化后端权限矩阵动态推导与执行前拒绝零调用断言、A2UI 标题/列/失败原因/查询时间/不伪造 0 断言、失败保留首读断言；既有页面与对话全链路回归 | 见失败证据 1）：无 `refresh` 摘要、A2UI 标题仍为「上游余额与额度」不含刷新结果、失败快照状态列只显示 `error`；历史守卫 `test_ac2_no_permission_...` 与 `test_ac3_first_read_failure_...` 实现前通过，变异验证见失败证据 2） | 见人工验收步骤 2（`FM-03`、`FM-04`、`FM-05`、`FM-37`、`FM-22`、`FM-48`；`verify-app --plan docs/test/191-balance-snapshot-auto-refresh.md --ac AC-2` + ChatUI 无权限/失败/查询对照） |
| AC-3 | 后端 `test_ac3_refreshes_only_stale_supported_providers_and_rereads`、`test_ac3_stale_selection_matches_page_five_minute_rule_fixture`、`test_ac3_fresh_unsupported_and_unknown_never_call_upstream`、`test_ac3_refresh_chunks_stale_ids_by_100_in_order`、`test_ac3_refresh_failure_keeps_first_snapshot_and_reports_error`、`test_ac3_multi_chunk_failure_does_not_reread_or_overwrite`、`test_ac3_refresh_exception_and_reread_failure_preserve_first_snapshot`、`test_ac3_partial_upstream_error_after_refresh_shows_error_and_no_fake_zero`、`test_ac3_specified_scope_ignores_unknown_and_whitelists_rows`、`test_ac3_first_read_failure_and_invalid_args_do_not_refresh`、`test_ac3_tool_declaration_note_and_readme_describe_auto_refresh`；页面线 `UT-PANEL-10` 与批量/最新接口既有回归 | 自动化后端工具级 Mock 与 A2UI 单测：5 分钟规则、100 分块 `refresh=false`、重读与同轮不再刷、`refresh` 摘要、失败保留与错误文案、指定接入方与未知编号、白名单零泄露、声明/结果说明/README 如实更新；对照 `/api/providers/balances/latest` 与 `/api/providers/balances/query` 同口径 | 见失败证据 1）：工具只读最新快照、不调用 `query_balances`、无 `refresh` 摘要、声明仍写「只读，不调用上游余额接口、不写快照」；保留补前缺口记录（当前 `tools.py:1268` 备注「只读最新快照，不触发上游刷新」与 RED 摘要） | 见人工验收步骤 3（ChatUI 查询/刷新全部与指定接入方，对照接口与五页；`verify-app --plan docs/test/191-balance-snapshot-auto-refresh.md --ac AC-3`） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-191-design`；分支 `OntologyAgent/issue-191-design`；本地提交范围：`26b23740..HEAD`（仅测试方案、测试与既有测试标题断言对齐，未推送，未改实现、设计、需求或 AC）。

1. 基线（新增测试后、实现尚未改动）：

   - `cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_chat_balance_auto_refresh -v`：13 个用例，9 FAIL、2 ERROR、2 PASS（历史守卫）。失败摘要：
     - `test_ac3_refreshes_only_stale_supported_providers_and_rereads`、`test_ac3_refresh_chunks_stale_ids_by_100_in_order`、`test_ac3_partial_upstream_error_after_refresh_shows_error_and_no_fake_zero`、`test_ac3_specified_scope_ignores_unknown_and_whitelists_rows`：`AssertionError: 1 != 2`（只读一次快照，未刷新重读）。
     - `test_ac3_stale_selection_matches_page_five_minute_rule_fixture`、`test_ac3_refresh_failure_keeps_first_snapshot_and_reports_error`、`test_ac3_multi_chunk_failure_does_not_reread_or_overwrite`：`AssertionError: 0 != 1`（`query_balances` 未被调用，无过期判定与刷新）。
     - `test_ac3_fresh_unsupported_and_unknown_never_call_upstream`、`test_ac3_refresh_exception_and_reread_failure_preserve_first_snapshot`：`KeyError: 'refresh'`（结果无刷新摘要）。
     - `test_ac2_a2ui_refresh_title_columns_failure_reason_and_query_time`：`AssertionError: '刷新' not found in '上游余额与额度'`（A2UI 标题未附刷新结果，失败行状态未显示原因文案）。
     - `test_ac3_tool_declaration_note_and_readme_describe_auto_refresh`：`AssertionError: '刷新' not found in '上游余额与套餐额度最新快照：…只读，不调用上游余额接口、不写快照。'`（声明、结果说明与 README 仍写只读不刷新）。
     - 通过的历史守卫：`test_ac2_no_permission_does_not_read_snapshot_or_request_upstream`（无权限不读不请求、动作映射未变）、`test_ac3_first_read_failure_and_invalid_args_do_not_refresh`（首次读取失败/非法参数返回中文原因且不刷新）。
   - `cd aigateway-admin && node --test tests/frontend/providerBalance.test.mjs`：23 通过（页面线 `UT-PANEL-09`/`UT-PANEL-10` 基线）。
   - 既有相关后端回归：`cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_chat_ops_coverage tests.backend.test_chat_api tests.backend.test_chat_read_tools_coverage tests.backend.test_chat_tool_permissions`：44 个用例通过（共享计数断言不随本议题改动）。

2. 历史守卫的临时变异验证（验证后已还原，并记录恢复后文件 SHA-256）：

   - 权限动作映射：把 `aigateway-admin/server/auth/permissions.py` 中 `READ_TOOL_ACTIONS["list_provider_balances"]` 由 `provider_balance.read` 改为 `config.read` → `test_ac2_no_permission_does_not_read_snapshot_or_request_upstream` 失败：`AssertionError: 'config.read' != 'provider_balance.read'`；还原后 SHA-256 `96fce00c04f9e9f7633e898f1aba038378dccbfe549e0282903996a05477be77`。
   - 执行前权限复判：临时短路 `aigateway-admin/server/chat/routes.py` `run_tool` 的 `_tool_allowed` 守卫 → 同一测试失败：`AssertionError: '权限' not found in '上游余额读不了（ValueError）' : internal_member`；还原后 SHA-256 `eabc179db3c6ff7da5bf72555c319abfa3260bc442931322966554ec6aa1cdd4`。
   - 页面线 5 分钟规则：临时把 `aigateway-admin/src/lib/providerBalance.ts` 的 `AUTO_REFRESH_STALE_MS` 由 `5 * 60 * 1000` 改为 `10 * 60 * 1000` → `UT-PANEL-09` 失败；还原后 SHA-256 `37cb4ac9064c71b89d46160358206f7e92f74147381c5e1c5c792f031eaeb66b`。

## 人工验收步骤

所需账号与环境：测试环境按 `docs/environments.md` 起好（管理面 `http://127.0.0.1:8790`、网关 `http://127.0.0.1:18081`，或运维交付评论给出的 slot 地址），确认 `/api/health` 返回 200 且被测 `build_commit` 等于 PR 当前 head。验收管理员账号按 `docs/environments.md`「验收账号」在启动测试环境的同一检出根目录运行 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 取得，口令只走环境变量，不贴聊天、评论、日志或证据；ChatUI 需运维交付评论写明的可控对话模型/工具调用环境，缺条件记录环境阻塞不编造。证据保存在 `aigateway-admin/.local/verify-app/<run-id>/`（截图、接口返回 JSON、日志，不提交版本库；口令、Cookie、令牌、明文密钥不进证据）。准备可控上游记录余额查询请求，并构造支持类快照缺失/超过 5 分钟/5 分钟内新鲜、错误快照、`unsupported`/`unknown` 与停用支持类接入方。

1. **AC-1 页面线五页自动刷新回归（`FM-03`、`FM-04`、`FM-05`、`FM-37`、`FM-22`）**：
   - 命令：`AGW_ADMIN_BASE=http://127.0.0.1:8790 node aigateway-admin/scripts/verify-app.mjs --plan docs/test/191-balance-snapshot-auto-refresh.md --ac AC-1`；另执行既有 `node aigateway-admin/scripts/check-provider-balance.mjs`。
   - 操作：依次打开概览、接入方列表、接入方详情、订阅管理、用量与花费页面，记录首屏已有快照、随后自动刷新与重读结果、刷新状态；对照 `/api/providers/balances/latest`、`/api/providers/balances/query` 返回与可控上游请求记录。
   - 期望：首屏先显示已有快照；仅缺失或超过 5 分钟的支持类（含实验性）接入方触发 `refresh=false` 批量刷新并重读；新鲜、不支持、能力未知不产生上游请求；页面无密钥/地址/原始正文泄露；本轮页面代码未改动，刷新行为与对话线结果一致。
   - 证据：`aigateway-admin/.local/verify-app/<run-id>/FM-03|FM-04|FM-05|FM-37|FM-22/` 截图与接口 JSON、`check-provider-balance.mjs` 输出、可控上游请求记录与快照时间对照。

2. **AC-2 无权限与失败边界，ChatUI 仅用户发起时刷新（`FM-03`、`FM-04`、`FM-05`、`FM-37`、`FM-22`、`FM-48`）**：
   - 命令：`AGW_ADMIN_BASE=http://127.0.0.1:8790 node aigateway-admin/scripts/verify-app.mjs --plan docs/test/191-balance-snapshot-auto-refresh.md --ac AC-2`（含 `FM-48` 权限对照）。
   - 操作：用无 `provider_balance.read` 账号（内部成员/组织角色/机器账号）打开五个页面与 ChatUI，尝试直接调用 `list_provider_balances`；用管理员在上游失败时打开/刷新页面并在 ChatUI 查询/刷新余额；观察页面其他区块与推理请求。
   - 期望：无权限账号页面不显示、不请求余额接口；ChatUI 无对话权限或工具清单无该工具，直接调用被拒且无请求、无快照读取；上游失败保留已有快照或显示明确失败状态（错误原因文案与上次成功时间），不显示伪造 0，不影响页面其他区块与推理；ChatUI 只在用户发起查询/刷新时按 5 分钟规则刷新缺失/过期支持类，不做被动轮询，结果与页面刷新后逐项一致。
   - 证据：无权限账号 `/api/chat/info` 工具清单与 403/拒绝响应 JSON、页面与 ChatUI 截图、可控上游请求记录（无权限场景 0 请求）、失败前后快照与页面/对话结果对照、其他区块正常记录。

3. **AC-3 ChatUI 查询/刷新余额按同一规则刷新并展示（对话线）**：
   - 命令：`AGW_ADMIN_BASE=http://127.0.0.1:8790 node aigateway-admin/scripts/verify-app.mjs --plan docs/test/191-balance-snapshot-auto-refresh.md --ac AC-3`；准备数据同上，记录查询前后 `/api/providers/balances/latest`、`/api/providers/balances/query`、`/api/providers/<id>/balance/history` 与可控上游请求记录。
   - 操作：具备 `provider_balance.read` 的管理员打开右侧对话面板，分别输入「查一下所有接入方余额」与「查询某接入方余额」各一轮（含全部与指定接入方）；按需触发上游失败场景与无权限账号直调。
   - 期望：仅查询范围内缺失或超过 5 分钟的支持类接入方触发一次批量刷新（`refresh=false`、按 100 分块）并重读展示；新鲜快照、不支持与能力未知无多余上游请求；返回表格列为接入方、支持、快照状态、余额、套餐额度、查询时间，标题显示已刷新数量或自动刷新失败提示；结果与页面刷新后及接口逐项一致，`refresh` 摘要反映是否刷新与成功/失败；失败保留已有快照或明确失败（状态列显示原因文案、不伪造 0），无权限账号被拒且无请求；补前缺口记录保留：实现前工具只读最新快照不触发刷新（`tools.py:1268`）。
   - 证据：ChatUI 查询/刷新截图、`/api/chat/logs?conversation_id=<id>` 脱敏工具结果、`/api/providers/balances/latest` 与 `/api/providers/balances/query` 返回 JSON、页面刷新后对照表、可控上游请求记录（仅缺失/过期支持类）、失败与无权限记录、补前/补后对照。

## 检索证据

- gh | `gh issue view 191 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body` | GitHub 议题 #191 | 正文 AC-1 至 AC-3 与双线说明；对话线需补 | 2026-12-31
- 读文件 | `docs/design/191-balance-snapshot-auto-refresh.md`、`aigateway-admin/server/system/provider_balance.py`、`aigateway-admin/server/chat/tools.py:1202-1270`、`:2595-2605`、`aigateway-admin/server/chat/a2ui.py:1511-1568`、`aigateway-admin/src/lib/providerBalance.ts:202-246`、`:1730-1776` | 仓库设计、后端与前端 | 页面线 5 分钟规则与自动刷新已实现；对话工具只读快照、无刷新与 A2UI 刷新标题 | 2026-12-31
- 读文件 | `aigateway-admin/tests/backend/test_chat_ops_coverage.py:198-245`、`aigateway-admin/tests/frontend/providerBalance.test.mjs:924-1043`、`aigateway-admin/scripts/check-provider-balance.mjs:1040-1690` | 仓库测试与回归脚本 | 既有余额工具/A2UI 测试、页面自动刷新纯函数与五页回归写法 | 2026-12-31
- 读文件 | `docs/feature-map.md`（FM-03、FM-04、FM-05、FM-22、FM-37、FM-48） | 仓库文档 | 页面操作路径与 verify-app 功能编号 | 2026-12-31

## 适配说明（2026-12-31 合 main #187 设计后测试维护）

- `tests/backend/test_chat_balance_auto_refresh.py::test_ac2_a2ui_refresh_title_columns_failure_reason_and_query_time` 原断言 `len(blocks)==1` 且 `blocks[0]` 为「上游余额与额度」表；按 #187 已审设计/测试（`docs/design/187-balance-summary-chat.md`、`docs/test/187-balance-summary-chat.md`）A2UI 将在余额表前增加概览摘要 Text / 需关注 Table、表后增加本地口径 LOCAL_NOTE Text，原断言与新契约冲突。已迁移（不改产品/不削弱 #191 原断言强度）：
  1. 按标题前缀「上游余额与额度」定位唯一余额表（`component=Table`），不再假设只有 1 个块或 `blocks[0]`；保留刷新摘要标题（含「刷新」/「2」/失败提示）、列 `BALANCE_COLUMNS`、失败原因文案、查询时间、不伪造 0/—、零泄露等全部 #191 断言。
  2. 手工构造的 `failure_result` / `failed_result` 行补齐 #187 行内字段（`support_label`/`unsupported_reason`/`unsupported_reason_text`/`error_text`/`quota_windows`/`summary_text`/`attentions`）并同步顶层 `overview`（counts/counts_text/no_queries/no_attention/empty/attention_total/attention），与真实 `list_provider_balances` 工具结果一致。
  3. 未触发刷新场景同样按标题定位余额表并保留列断言。
- 复跑（本地 `ad1029a7` 之上）：`.venv/bin/python -m unittest tests.backend.test_chat_balance_auto_refresh tests.backend.test_subscription_quota_window_chat tests.backend.test_chat_read_tools_coverage tests.backend.test_chat_api -v` → Ran 47 tests OK。

- 补修订（2026-12-31，基于 `0aa31fa0`）：`test_ac3_specified_scope_ignores_unknown_and_whitelists_rows` 的 `list_provider_balances` 行键精确集合补入 #187 设计/测试新增五个行字段：`summary_kind`、`status_text`、`summary_text`、`summary_value_text`、`attentions`（与 `docs/test/187-balance-summary-chat.md` 的 `test_summary_fields_and_attentions_follow_page_rules` 一致；仍保持精确集合断言强度，无其它字段全集锁定）。

- 再补修订（2026-12-31，基于 `ef8e6a66`）：`tests/backend/test_chat_ops_coverage.py::test_provider_balances_tool_and_a2ui` 原断言 `blocks[0]["title"].startswith("上游余额与额度")` / `blocks[0]["rows"][0][3]`；#187 实现后余额表前有概览 Text 块，改为按 `component=="Table"` 且标题前缀「上游余额与额度」定位唯一余额表（保留原标题前缀、列/单元格「100.5/200 CNY」断言强度）。
