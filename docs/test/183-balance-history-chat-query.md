# #183 余额历史与趋势对话线补齐测试方案

## 基本信息

- 关联议题：#183（需求，P1，v0.3.0）
- 分支：`OntologyAgent/issue-183-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-183-design`
- 设计文档：`docs/design/183-balance-history-chat-query.md`（设计提交 `5f5c0fd4`，文件 SHA-256 `8ee39c1a213f1712ec0a5c208044ab34b8c62473b4309bf749ca43b43feaeb95`；按 #191 统一口径修订）
- 测试范围：AC-1 至 AC-3。AC-3 新增只读工具 `list_provider_balance_history`：声明与 `provider_balance.read` 映射、四个内部角色可见/其他角色不可见、直接调用与 `_reply` 执行前复判；复用 `provider_balance.history` 并与 `GET /api/providers/{id}/balance/history` 逐项一致；三档 `range` 边界与默认值、`limit` 默认 200/1–500、非法类型与越界不静默转换；失败码中文映射与失败不伪造余额、不进趋势；只读不调上游不写快照；A2UI 摘要/快照表/趋势表/空表/行数上限；SSE 全链路、`trend` 在 `snapshots` 前、对话日志递归脱敏。AC-1/AC-2 复用现有页面与历史接口回归，补对话线同口径验证。`list_provider_balances` 的 #191 自动刷新、`query_balances(refresh=false)` 与 `refresh` 摘要归 #191 测试，本方案把两者断言分开，不把最新快照工具当作只读零上游。
- 不测范围：不改页面、网关、库结构、权限矩阵与 HTTP 契约；不测 #191 自动刷新实现、#182/#187/#184 派生字段与 #185/#193 复用；不重测数据面 Rust 与计费/计价逻辑。
- 测试框架与模拟(Mock)策略：`aigateway-admin/tests/backend/test_chat_balance_history.py`，`unittest.IsolatedAsyncioTestCase` + `httpx.ASGITransport` 走真实 FastAPI 路由、权限中间件与对话 SSE；管理库/登记库/身份库/用量库均为 `TemporaryDirectory` 临时 SQLite。固定时钟打桩 `balance_history._now_utc` 与 `provider_balance._now_iso`；控制器 `_session`/`_role_of`、对话 `_ask_model` 用 `unittest.mock`；`provider_balance._gateway_call`、`load_gateway_presets`、`balance_history.record_snapshot`、`chat_tools._gateway_json` 打桩为 `AssertionError` 证明历史工具不联网、不读模板、不写库；不读真实库与 `.local/`。既有 6 个测试文件（`test_chat_ops_coverage.py`、`test_chat_api.py`、`test_chat_tool_permissions.py`、`test_chat_read_tools_coverage.py`、`test_chat_alerts_usage_events.py`、`test_chat_pricing_subscription_tracking.py`）同步 #183 新工具并改为按 `READ_TOOLS`/`DECLARATIONS`/`READ_TOOL_ACTIONS`/`_tool_schemas` 合并后全集动态核对工具计数与角色清单，不写死具体数字（设计 5f5c0fd4 要求）。

## 逐条验收条件（AC）覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 页面与接口可查看单接入方 7/30/90 天余额历史与趋势 | 新增 `BalanceHistoryChatBase.test_tool_matches_history_api_for_all_ranges_boundaries_and_defaults`、`BalanceHistoryChatBase.test_tool_limit_default_200_truncates_and_explicit_bounds`、`BalanceHistoryChatBase.test_a2ui_summary_snapshot_and_trend_tables`；复用 `QueryHistoryTests.test_range_filters_7d_30d_90d`、`HistoryTests.test_ranges_limits_and_trend`、`check-provider-balance.mjs` UT-E2E-07/11/17/21 | 自动化后端工具/接口/A2UI 单测 + 既有页面回归脚本：工具、`GET /api/providers/{id}/balance/history` 与 `provider_balance.history` 三路同字段逐项一致；7/30/90 与默认 30d、倒序快照、成功/失败状态、余额与额度窗口、趋势点一致；成功/失败混合和 205 条截断；A2UI 摘要/快照表/趋势表与接口一致 | 见失败证据 1）：新工具未实现时 9 个新用例全部 RED，失败原因均为缺少 `list_provider_balance_history` 声明/处理器或权限映射；AC-1 既有页面/历史接口回归通过，见失败证据 2） | 见人工验收步骤 1（`FM-01`、`FM-05`，`verify-app --plan docs/test/183-balance-history-chat-query.md --ac AC-1`） |
| AC-2 失败查询留痕、窗口边界与权限正确 | 新增 `test_tool_rejects_invalid_params_types_and_maps_errors`、`test_tool_declared_mapped_and_visible_only_to_balance_readers`、`test_tool_reuses_history_and_is_read_only`、`test_a2ui_summary_snapshot_and_trend_tables`（失败快照不伪造）、`test_sse_model_call_to_unauthorized_tool_is_denied_without_data`；复用 `RecordSnapshotTests.test_error_response_stores_empty_payload_and_error_code`、`QueryHistoryTests.test_range_filters_7d_30d_90d`、`QueryHistoryTests.test_error_snapshots_are_excluded_from_trend`、`RoutePermissionTests.test_forbidden_roles_403_action_name`、`test_permissions.py` | 自动化后端单测：恰在 7/30/90 天边界内外快照计入/排除；失败快照只留 `status=error`/`error_code`、空余额额度且不进趋势；非法 range/limit/类型拒绝、错误码映射 `ERROR_TEXT`；无权限角色工具不可见、直接调用与 SSE `_reply` 执行前被拒且不触达数据；只读不改快照/登记库、不调上游 | 见失败证据 1）：新工具缺失导致校验/失败映射/权限守卫断言失败；见失败证据 2）3）：既有边界、失败零伪造、路由 403 与趋势排除回归通过，临时变异验证失败后已还原并记录指纹 | 见人工验收步骤 2（`FM-05`、`FM-48`，`verify-app --plan docs/test/183-balance-history-chat-query.md --ac AC-2`） |
| AC-3 需补对话线——ChatUI 查询余额历史与趋势 | `test_tool_declared_mapped_and_visible_only_to_balance_readers`、`test_tool_matches_history_api_for_all_ranges_boundaries_and_defaults`、`test_tool_limit_default_200_truncates_and_explicit_bounds`、`test_tool_rejects_invalid_params_types_and_maps_errors`、`test_tool_reuses_history_and_is_read_only`、`test_a2ui_summary_snapshot_and_trend_tables`、`test_a2ui_empty_range_shows_empty_tables_and_respects_row_limit`、`test_chat_sse_uses_tool_emits_a2ui_and_logs_redacted_without_side_effects`、`test_sse_model_call_to_unauthorized_tool_is_denied_without_data`；既有 `test_chat_ops_coverage.py`、`test_chat_api.py`、`test_chat_tool_permissions.py`、`test_chat_read_tools_coverage.py`、`test_chat_alerts_usage_events.py`、`test_chat_pricing_subscription_tracking.py` 动态清单同步断言 | 自动化后端工具/接口/A2UI/SSE 单测 + 角色×权限矩阵核对：四个内部角色可见并可调用且与页面/接口逐项一致，其他角色不可见/被拒；A2UI 摘要、快照表、趋势表、空表提示与行数上限；`trend` 在 `snapshots` 前；SSE 全链路、日志脱敏、只读零副作用；工具计数与角色清单按合并后全集动态核对 | 见失败证据 1）：新用例 9/9 RED（含 SSE `tool.result` `ok:false` 与 `READ_TOOL_ACTIONS` 缺失）；既有清单同步用例因新工具缺失失败；AC-3 历史守卫与发现明细见失败证据 2）3） | 见人工验收步骤 3（`FM-01`、`FM-05`、`FM-48`，`verify-app --plan docs/test/183-balance-history-chat-query.md --ac AC-3`） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-183-design`；分支：`OntologyAgent/issue-183-design`；本地提交范围：`5f5c0fd4..HEAD`（只含测试方案与后端测试/测试夹具，未改实现、设计、需求正文或 AC，未推送）。

1）新工具实现缺失导致的 RED：

- 命令（`aigateway-admin/` 下）：`.venv/bin/python -m unittest tests.backend.test_chat_balance_history -v`。结果：9 个用例全部失败（`Ran 9 tests in 16.794s`，含子测试共 `FAILED (failures=38)`）。失败摘要：
  - `test_tool_declared_mapped_and_visible_only_to_balance_readers`：`AssertionError` / `list_provider_balance_history` 未声明、`READ_TOOL_ACTIONS` 无映射、角色清单与动态全集核对失败。
  - `test_tool_matches_history_api_for_all_ranges_boundaries_and_defaults`、`test_tool_limit_default_200_truncates_and_explicit_bounds`、`test_tool_rejects_invalid_params_types_and_maps_errors`、`test_tool_reuses_history_and_is_read_only`、`test_a2ui_summary_snapshot_and_trend_tables`、`test_a2ui_empty_range_shows_empty_tables_and_respects_row_limit`：`{'ok': False, 'error': '没有这个工具：list_provider_balance_history'}`（分发器与声明缺失）。
  - `test_chat_sse_uses_tool_emits_a2ui_and_logs_redacted_without_side_effects`：`tool.result` 为 `('list_provider_balance_history', False)`，期望 `ok: true` 与 A2UI 表格/日志结果。
  - `test_sse_model_call_to_unauthorized_tool_is_denied_without_data`：`perm.READ_TOOL_ACTIONS.get(TOOL)` 为 `None`，期望 `'provider_balance.read'`。
- 既有测试动态清单同步后的 RED（新工具缺失）：
  - `.venv/bin/python -m unittest tests.backend.test_chat_ops_coverage`：13 个测试，1 error + 1 failure；`test_read_action_mapping_and_roles`：`KeyError: 'list_provider_balance_history'`；`test_new_read_tools_role_matrix_and_direct_run_tool_guard`：`AssertionError: False is not true : ('platform_admin', 'list_provider_balance_history')`。
  - `test_chat_api.py` 目标用例：`test_chat_routes_info_logs_and_validation` 报 `/api/chat/info` 工具清单缺 `list_provider_balance_history`；`test_tool_dispatch_read_tools` 报 `没有这个工具：list_provider_balance_history`。
  - `test_chat_tool_permissions.py` 目标用例：internal_readonly 列表缺 `list_provider_balance_history`。
  - 动态清单同步的历史守卫基线通过：`test_chat_read_tools_coverage.ChatReadToolDeclarationAndGuardTests.test_new_read_tools_declared_mapped_and_role_filtered`、`test_chat_alerts_usage_events` 的 `test_existing_quota_model_group_health_unpriced_tools_unchanged`、`test_chat_pricing_subscription_tracking` 的 `test_ac3_role_matrix_chat_and_page_visibility_consistent` 均 OK。

2）既有 AC-1/AC-2 回归（实现改动前基线）：

- `cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_balance_history tests.backend.test_permissions`：55 个通过。
- `cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_provider_balance.HistoryTests tests.backend.test_provider_balance.RoutePermissionTests`：8 个通过。
- `test_chat_ops_coverage` 中既有 `test_provider_balances_tool_and_a2ui` 不属本方案的新工具断言；`list_provider_balances` 按 #191 自动刷新与 `refresh` 摘要回归由 #191 测试覆盖，与本方案历史工具只读断言分开。

3）历史守卫变异验证（验证后已还原并核对 SHA-256）：

- AC-2 窗口边界：临时把 `aigateway-admin/server/system/balance_history.py` 的 `query_history` 中 `fetched_at >= ?` 改为 `fetched_at > ?` → `test_balance_history.QueryHistoryTests.test_range_filters_7d_30d_90d` 失败：4 个范围子测试均报边界快照缺失；还原后指纹 `3a8dd2b3e4978edc6f300c0678078cd2df2146144cacd6686c214d005da0ffb1`。
- AC-2 趋势排除失败：临时把同一文件 `build_trend` 的 `if snapshot.get("status") != "ok": continue` 改为 `== "never_ok"` → `test_balance_history.BuildTrendUnitTests.test_build_trend_empty_and_failed` 失败：`{'balance_series': [{'currency': 'CNY', 'type': 'wallet', ...}]} != {'balance_series': [], 'quota_series': []}`；还原后指纹同上。
- 新工具 9 个用例均为 RED，无直接通过的新用例需变异；上述既有关键守卫的变异证明边界与失败排除断言有效。

## 人工验收步骤

前提：测试环境由运维按交付评论部署（slot 地址、镜像、完整提交、上游依赖凭证是否有效以交付评论为准；上游凭证占位时按交付评论使用可控假上游并记录请求位置与恢复步骤）。验收账号在测试环境同一检出根目录按 `docs/environments.md`「验收账号」的只读命令 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 取得，口令、Cookie、令牌不贴聊天、不写证据或截图；证据保存到 `aigateway-admin/.local/verify-app/<run-id>/` 下，不提交版本库。ChatUI 无专属功能地图编号，页面侧引用 `FM-01`、`FM-05`、`FM-48`，对话证据另存 `.../verify-app/<run-id>/chat-183/<AC>/`。每个 `verify-app` 运行产出目录为 `aigateway-admin/.local/verify-app/<run-id>/<FM-xx>/`（截图、接口返回 JSON、日志）。

1. **AC-1 页面、接口与对话三线历史一致（`FM-01`、`FM-05`）**：
   - 准备数据：测试环境管理库含同一接入方在 7/30/90 天窗口内多次成功快照与至少一次失败快照（可用已有快照；或对可控假上游触发真实查询生成，失败快照保留 `status=error` 与错误码、余额为空）。
   - 命令：`AGW_ADMIN_BASE=<交付地址> node aigateway-admin/scripts/verify-app.mjs --plan docs/test/183-balance-history-chat-query.md --ac AC-1`（执行 `FM-01` 登录与 `FM-05` 接入方详情），并保存 `GET /api/providers/<provider_id>/balance/history?range=7d|30d|90d` 返回 JSON。
   - 页面路径：登录后打开接入方详情 `/providers/<id>` 的「历史趋势」，依次切换 7 / 30 / 90 天，核对快照序列倒序、抓取时间、成功/失败状态、余额项与额度窗口、趋势点与同 range 接口返回逐项一致；仅显示该接入方数据，不含上游密钥/地址/原文。
   - 对话路径：打开右侧对话面板，要求「查询 `<provider_id>` 最近 7 天、30 天、90 天余额历史与趋势」，核对摘要、快照表与趋势表（序列、时间、剩余与总额或已用与上限）与页面和接口逐项一致；趋势不含失败快照；`GET /api/chat/logs?conversation_id=<id>` 中工具结果脱敏且 `trend` 在 `snapshots` 前。
   - 通过标准与证据：三线同范围逐项一致、无敏感信息、只读无新快照；证据为 `FM-01/`、`FM-05/` 截图与接口 JSON、对话面板截图、脱敏 SSE/会话返回，保存至 `.../chat-183/AC-1/`。

2. **AC-2 边界、失败留痕、权限与只读（`FM-05`、`FM-48`）**：
   - 准备数据：构造恰好落在 7/30/90 天边界及边界外一秒钟的快照、失败查询快照，以及无 `provider_balance.read` 权限账号（可用权限对照页或测试环境已有角色账号；口令只走环境变量）。
   - 命令：`AGW_ADMIN_BASE=<交付地址> node aigateway-admin/scripts/verify-app.mjs --plan docs/test/183-balance-history-chat-query.md --ac AC-2`（执行 `FM-05`、`FM-48`），另保存各 range 接口返回与边界样本、无权限账号的 403 返回 JSON。
   - 页面/接口路径：分别查 7/30/90 天与默认范围，核对边界快照计入/越界不计入；失败快照只显示状态与错误码、不显示伪造余额、不进趋势；无权限账号打开接入方详情不渲染历史、接口返回 403 `provider_balance.read` 且无余额数据；查询前后快照与最新摘要、路由/推理状态不变。
   - 对话路径：用有权限账号发请求核对范围边界与失败快照展示；用无权限账号登录后的账号（无 `chat.use` 或工具被裁剪）核对对话入口 403、`/api/chat/info` 无 `list_provider_balance_history`，并直接尝试调用被拒且无数据返回；保存拒绝记录。
   - 通过标准与证据：边界稳定、失败不伪造、无权限拒绝、只读无副作用；证据为 `FM-05/`、`FM-48/` 截图与接口 JSON、无权限 403/拒绝摘录、查询前后对照，保存至 `.../chat-183/AC-2/`。

3. **AC-3 对话工具、A2UI、权限与清单（`FM-01`、`FM-05`、`FM-48`）**：
   - 准备账号与数据：平台超管、运维、成本管理员、内部只读四个内部角色账号，以及 `internal_member`、外部组织成员或机器账号各一个；准备同一接入方 7/30/90 天成功/失败快照样本。
   - 命令：`AGW_ADMIN_BASE=<交付地址> node aigateway-admin/scripts/verify-app.mjs --plan docs/test/183-balance-history-chat-query.md --ac AC-3`（执行 `FM-01`、`FM-05`、`FM-48`）；分别在四角色会话下保存 `GET /api/chat/info` 工具清单 JSON，并对照 `/api/auth/permissions`。
   - 对话路径：四个内部角色分别在 ChatUI 请求指定接入方 7/30/90 天余额历史与趋势，核对返回快照序列、成功/失败状态、趋势摘要与页面/接口逐项一致；A2UI 显示文本摘要、快照表、趋势表，失败快照不显示伪造余额，空范围显示空表提示，无条形图跨币种换算；直接调用工具（或诱导模型调用无权工具）被拒且不触达数据。
   - 既有能力与 #191 分界：核对 `/api/chat/info` 与工具声明齐全、既有历史接口与 `list_provider_balances` 仍可用；`list_provider_balances` 的自动刷新与 `refresh` 摘要按 #191 验收（本方案只确认其仍在且历史工具自身不触发刷新/不写快照，不把两者混为一谈）。
   - 通过标准与证据：四角色可见可用且与页面/接口一致，无权角色不可见/被拒，A2UI 三类展示正确，历史工具只读；证据为 `FM-01/`、`FM-05/`、`FM-48/` 目录、各角色 `/api/chat/info` JSON、对话截图与脱敏 `/api/chat/logs` 工具结果，保存至 `.../chat-183/AC-3/`。

## 检索证据

- gh | `gh issue view 183 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body` | GitHub Issue #183 | AC-1 至 AC-3 正文与双线说明；AC-3 要求对话线查询 7/30/90 天历史与趋势、与页面/接口一致、越界/失败/无权限/只读 | 2026-12-31
- 读文件 | `docs/design/183-balance-history-chat-query.md`（`5f5c0fd4`）、`docs/design/191-balance-snapshot-auto-refresh.md`（`26b23740`） | 仓库设计文档 | #183 历史工具只读、复用 `provider_balance.history`、`trend` 在 `snapshots` 前、A2UI 摘要/快照表/趋势表；#191 负责 `list_provider_balances` 自动刷新与 `refresh` 摘要；#183 清单同步按合并后全集不写死数字 | 2026-12-31
- rg | `rg -n "provider_balance\\.history|def query_history|def build_trend|RANGE_DAYS|ERROR_TEXT|provider_balance_snapshots" aigateway-admin/server/system/provider_balance.py aigateway-admin/server/system/balance_history.py aigateway-admin/server/system/inventory_routes.py` | 仓库管理面后端 | 历史接口、闭区间范围过滤、趋势聚合跳过失败、错误码映射与 v13 快照表位置 | 2026-12-31
- rg | `rg -n "READ_TOOLS|READ_TOOL_ACTIONS|_tool_schemas|run_tool|blocks_for_tool|list_provider_balances" aigateway-admin/server/chat/tools.py aigateway-admin/server/chat/routes.py aigateway-admin/server/chat/a2ui.py aigateway-admin/server/auth/permissions.py aigateway-admin/tests/backend` | 仓库测试与实现 | 现有余额工具与 A2UI 分支、权限裁剪/执行前复判/4000 字符截断位置；既有工具数量断言已改为动态全集核对；测试夹具使用 `tests.backend` 临时库与 `httpx.ASGITransport` 先例 | 2026-12-31
- 读文件 | `docs/feature-map.md`（FM-01、FM-05、FM-48）、`aigateway-admin/scripts/check-provider-balance.mjs`（UT-E2E-07/11/17/21）、`docs/test/238-chat-tool-permissions.md` | 仓库文档与回归脚本 | 无 ChatUI 专属 FM；页面引用 FM-01 登录、FM-05 接入方详情、FM-48 权限对照；页面对话双线可复用 verify-app 按 AC 执行；页面历史趋势回归由 check-provider-balance 覆盖 | 2026-12-31
- reference | 本次测试未引用或移植参考实现代码，未读取参考克隆；口径依据已审设计与当前仓库代码 | 参考实现 | 未核对参考实现测试 | 2026-12-31
