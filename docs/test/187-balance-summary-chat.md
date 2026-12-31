# #187 管理后台余额页面与对话摘要补齐测试方案

## 基本信息

- 关联议题：#187（需求，P2，v0.3.0）
- 分支：`OntologyAgent/issue-187-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-187-design`
- 设计文档：`docs/design/187-balance-summary-chat.md`（设计提交 `538a0a04`）
- 测试范围：覆盖 AC-1 至 AC-3。AC-1 校验接入方详情/列表余额与额度面板、历史趋势、实验性/不支持/缓存/最近查询标记、刷新与批量汇总页面既有实现；AC-2 校验概览、订阅管理、用量汇总/花费与积分包页面口径一致、本地/上游区分、无权限不渲染不请求、失败/不支持降级不显示伪造 0；AC-3 校验对话线 `list_provider_balances` 叠加的单接入方摘要（`summary_kind`、`status_text`、`summary_text`、`summary_value_text`、`attentions`）、`overview` 计数与 `counts_text`、需关注项排序与阈值（余额 ≤0、额度已用 ≥80%、失败最严重）、主币种/多币种/额度窗口排序与金额百分比格式化、空余额与空额度不补 0、不支持/未知/失败文案；按 #191 统一口径，查询时对缺失或超过 5 分钟的支持类（含实验性）接入方按 100 分块以 `refresh=false` 自动刷新、全部成功后重读并返回 `refresh` 摘要，新鲜快照、不支持/未知模板与无权限不触发上游，摘要与关注项基于刷新后最新快照且本议题聚合自身不额外调用网关，刷新失败保留首读快照；A2UI 概览文本、需关注表（最多 5 行与「另有 N 项需关注」）、既有表格列与行结构不变、上游/本地口径提示（`list_quotas`/`usage_summary`/`list_credit_packs` 与 `list_provider_balances` 表后说明）；工具声明、结果说明与 `SYSTEM_PROMPT` 同步刷新与本地口径；`provider_balance.read` 权限映射、四内部角色可见可用、无权限不可见且直接调用在触达数据前被拒；输出零密钥/上游地址/原始响应泄露。
- 不测范围：不改页面代码、网关适配器、模板声明、第三方报文、计价/计费/额度计算/缓存期限/用量事件；不新增 HTTP 路由、权限动作、库表与后台任务；不重复 #181 `query_provider_balance`、#183 `list_provider_balance_history`、#184 `query_provider_balances` 的工具契约与 A2UI 分支（各由所属议题测试覆盖，本方案只验证 `list_provider_balances` 与同批字段/刷新叠加兼容）；不测页面 1280px 像素外观（按 `frontend.md` 走既有回归）。
- 测试框架与模拟(Mock)策略：
  - 新增后端测试 `aigateway-admin/tests/backend/test_chat_balance_summary.py`（`unittest`）：`TemporaryDirectory` 临时登记库（`providers` 表）与管理库（`AuthStore.initialize()` 建 `provider_balance_snapshots`）；`mock.patch` 替换 `server.main` 的 `ADMIN_DB`/`REGISTRY_DB`/`GATEWAY_BASE_URL`/`GATEWAY_ADMIN_TOKEN`、`provider_balance.load_gateway_presets`（返回固定 supported/experimental/unsupported 预设，或模拟目录不可用）与 `provider_balance._gateway_call`（记录接入方与 `refresh` 标志并返回可控成功信封或错误），必要时包装 `provider_balance.query_balances` 记录刷新分块；不联网、不读真实库与 `.local/`；夹具时间一律相对当前 UTC 时间生成（快照 `now - N 分钟/秒`，无绝对日期），临时库在每次测试独立的 `TemporaryDirectory`，不监听固定端口、不使用共享临时路径；工具经 `chat_routes.run_tool` 调用走真实权限复判，A2UI 经 `chat_a2ui.blocks_for_tool` 生成组件。工具计数与工具清单只做相对/包含断言，不写死绝对数量。
  - AC-1/AC-2 页面线沿用既有自动化与人工验收：`aigateway-admin/tests/backend/test_provider_balance.py`（`SingleQueryTests`/`BatchQueryTests`/`HistoryTests`/`LatestTests`/`RoutePermissionTests`）、`aigateway-admin/tests/frontend/providerBalance.test.mjs`（`UT-FE-01..12`、`UT-PANEL-01..10`）、`aigateway-admin/scripts/check-provider-balance.mjs`（`UT-E2E-01..22`），辅以 `verify-app` 页面操作留证。

## 逐条验收条件（AC）覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 接入方详情与列表展示余额/额度、历史、批量汇总与状态标记 | 既有自动化：`test_provider_balance.py` `SingleQueryTests`/`BatchQueryTests`/`HistoryTests`/`LatestTests`/`RoutePermissionTests`、`providerBalance.test.mjs` `UT-FE-01..12`/`UT-PANEL-01..10`、`check-provider-balance.mjs` `UT-E2E-01..22`；新增历史守卫 `test_a2ui_balance_table_columns_unchanged` | 后端接口/快照/批量/历史/路由权限单测 + 前端纯函数单测 + Playwright 页面回归（历史守卫在实现前通过，见失败证据 2 变异验证） | 页面线已实现，基线通过；作为历史守卫验证不回归（见失败证据 2） | 见人工验收步骤 1（`FM-04`、`FM-05`） |
| AC-2 概览、订阅、用量与花费页面口径一致且可用 | 既有自动化：`test_provider_balance.py` `LatestTests`/`RoutePermissionTests`、`providerBalance.test.mjs` `UT-PANEL-01..10`、`check-provider-balance.mjs` `UT-E2E-12..16`/`UT-E2E-22`；新增历史守卫 `test_balance_output_redacts_upstream_secrets` | 后端接口权限/白名单零泄露单测 + 前端摘要/概览/本地口径纯函数单测 + Playwright 页面回归（历史守卫在实现前通过，见失败证据 2 变异验证） | 页面线已实现，基线通过；作为历史守卫验证不回归（见失败证据 2） | 见人工验收步骤 2（`FM-03`、`FM-37`、`FM-38`、`FM-22`、`FM-43`） |
| AC-3 ChatUI 提供与页面同等的余额/额度摘要、历史、批量汇总与刷新能力 | 新增：`test_summary_fields_and_attentions_follow_page_rules`、`test_overview_counts_attention_order_and_counts_text`、`test_summary_edge_cases_do_not_fake_zero`、`test_unknown_support_and_presets_failure_never_queries_upstream`、`test_tool_declaration_prompt_and_result_note_describe_refresh_and_local_scope`、`test_a2ui_overview_attention_table_overflow_and_local_scope_note`、`test_a2ui_empty_no_queries_and_no_attention_states`、`test_a2ui_local_scope_notes_on_quota_usage_and_credit_pack_branches`、`test_refresh_summary_reports_no_attempt_when_nothing_stale`、`test_missing_and_stale_supporters_refresh_then_reread_into_summary`、`test_refresh_uses_refresh_false_and_chunks_by_100`、`test_refresh_failure_keeps_first_read_snapshot_and_reports_error`、`test_provider_ids_subset_and_repeated_call_limit_refresh_scope`；历史守卫：`test_fresh_snapshots_and_unsupported_templates_trigger_no_upstream`、`test_permissions_and_role_visibility_unchanged_for_balance_tools`、`test_balance_output_redacts_upstream_secrets`、`test_a2ui_balance_table_columns_unchanged` | 自动化后端工具/A2UI/权限单测：真实 `run_tool` 权限复判 + 临时登记库/管理库 + Mock 上游、A2UI 组件断言、Mock 分块刷新与失败保留、角色可见/拒绝与零上游断言、零泄露断言；历史工具（#181/#183/#184）由同批测试覆盖，本方案验证其叠加与 `provider_balance.read` 权限一致 | 见失败证据 1）：摘要/概览字段缺失、需关注表与本地口径提示缺失、声明与系统提示未更新、缺失/过期支持类未自动刷新或未重读、刷新分块/失败保留未实现即失败 | 见人工验收步骤 3（`FM-03`、`FM-04`、`FM-05`、`FM-22`、`FM-37`、`FM-43` 对照） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-187-design`；分支 `OntologyAgent/issue-187-design`；本地提交范围：`538a0a04..HEAD`（`c73b2e61` 测试方案与失败测试；最后一次收紧提交把守卫夹具 `fetched_at` 改为相对当前时间并更新方案说明，只动测试方案与测试文件，未改实现、设计、Issue 正文/AC，未推送）。

基线运行命令（在 `aigateway-admin/` 下）：`.venv/bin/python -m unittest tests.backend.test_chat_balance_summary -v`。结果（收紧后重跑同结果）：17 个用例，4 个通过（历史守卫）、13 个失败（9 FAIL、4 ERROR）。失败摘要：

1）实现缺失导致的失败（13 个，均为新行为断言）：

- `test_summary_fields_and_attentions_follow_page_rules`：`AssertionError: 'summary_kind' not found in {'provider_id': 'alpha', ...}`，行内摘要字段与 `attentions` 未实现。
- `test_overview_counts_attention_order_and_counts_text`：`AssertionError: None is not an instance of <class 'dict'> : 顶层必须返回 overview`。
- `test_summary_edge_cases_do_not_fake_zero`：`KeyError: 'summary_kind'`（空数据/缺字段/未知错误码/未知模板摘要未实现）。
- `test_unknown_support_and_presets_failure_never_queries_upstream`：`KeyError: 'support_label'`（未知支持能力与 `refresh` 摘要未实现）。
- `test_tool_declaration_prompt_and_result_note_describe_refresh_and_local_scope`：`AssertionError: '不触发上游刷新' unexpectedly found in '只读最新快照，不触发上游刷新；需要刷新时到接入方页面手动查询。'`（声明、结果说明与系统提示未更新）。
- `test_a2ui_overview_attention_table_overflow_and_local_scope_note`：`AssertionError: [] is not true : 需在余额表格前输出概览摘要文本块`。
- `test_a2ui_empty_no_queries_and_no_attention_states`：`KeyError: 'overview'`（空态文案与概览未实现）。
- `test_a2ui_local_scope_notes_on_quota_usage_and_credit_pack_branches`：`AssertionError: '' is not true : list_quotas 应输出本地口径提示文本块`。
- `test_refresh_summary_reports_no_attempt_when_nothing_stale`：`AssertionError: None != {'attempted': False, 'stale_provider_ids': [], 'ok': True, 'error': None}`（`refresh` 摘要未返回）。
- `test_missing_and_stale_supporters_refresh_then_reread_into_summary`：`AssertionError: False is not true`（缺失与超过 5 分钟支持类未触发自动刷新、未重读，摘要无法反映刷新后快照）。
- `test_refresh_uses_refresh_false_and_chunks_by_100`：`AssertionError: 0 != 2 : 101 个缺失接入方应按 100 分块刷新`（未调用 `query_balances`）。
- `test_refresh_failure_keeps_first_read_snapshot_and_reports_error`：`AssertionError: Lists differ: [] != [(['stale'], False)]`（刷新失败路径未实现）。
- `test_provider_ids_subset_and_repeated_call_limit_refresh_scope`：`KeyError: 'refresh'`（子集刷新范围与 `refresh` 摘要未实现）。

2）历史守卫（基线 4 个通过）的临时变异验证（变异后运行对应用例确认失败，再还原并核对 SHA-256 指纹；收紧测试后已逐项复验，4 项全部复现失败且还原哈希一致；还原后 `git status --short` 仅有测试方案与测试文件改动）：

- 新鲜快照与不支持模板零上游：在 `aigateway-admin/server/chat/tools.py` 的 `tool_list_provider_balances` 临时插入 `provider_balance._gateway_call("fresh1", ...)` → `test_fresh_snapshots_and_unsupported_templates_trigger_no_upstream` 失败：`AssertionError: False is not true : {'ok': False, 'error': '工具执行出错（AssertionError）'}`；还原后 `tools.py` SHA-256 `d95567928103947a664c3ffe2faea494da0fda572eb15a45d4b786319bb14be1`。
- 权限映射与角色可见：临时把 `aigateway-admin/server/auth/permissions.py` 的 `READ_TOOL_ACTIONS["list_provider_balances"]` 改为 `config.read` → `test_permissions_and_role_visibility_unchanged_for_balance_tools` 失败：`AssertionError: 'config.read' != 'provider_balance.read'`；还原后 `permissions.py` SHA-256 `96fce00c04f9e9f7633e898f1aba038378dccbfe549e0282903996a05477be77`。
- 零泄露白名单：临时把 `aigateway-admin/server/system/provider_balance.py` 的 `_project_balance` 改为 `cleaned = dict(item)` 并把 `tools.py` 余额项投影改为 `dict(entry)` → `test_balance_output_redacts_upstream_secrets` 失败：`AssertionError: 'secret' unexpectedly found in '... "secret": "SENTINEL-ITEM-SECRET" ...'`；还原后 `provider_balance.py` SHA-256 `e165b5313787147dfb11c72de5e79e9cfd88cbf51b979220029591c6cabb4a7e`、`tools.py` 同上前缀。
- A2UI 既有余额表列不变：临时把 `aigateway-admin/server/chat/a2ui.py` 的 `list_provider_balances` 表头首列改为「接入方名称」→ `test_a2ui_balance_table_columns_unchanged` 失败：`Lists differ: ['接入方名称', ...] != ['接入方', ...]`；还原后 `a2ui.py` SHA-256 `f22b89a04791321b4710a7144f0b5f63a705b86f96c6408efb34058bc63ebcc3`。

3）既有回归基线（AC-1/AC-2 页面线相关）：

- `cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_provider_balance tests.backend.test_chat_read_tools_coverage tests.backend.test_chat_api`：首次 55 个用例，54 通过、1 个失败样本 `BatchQueryTests.test_item_timeout`（并发环境下耗时 0.367s 超过 0.2s 阈值），单独重跑 `test_item_timeout` 通过（0.119s）；收紧后串行重跑 55/55 全部通过（`OK`）。失败样本如实记录不丢弃，其余用例无回归。
- `cd aigateway-admin && node --test tests/frontend/providerBalance.test.mjs`：23 个用例全部通过（收紧后重跑同）。

## 人工验收步骤

前提：测试环境按 `docs/environments.md` 起好（管理面 `http://127.0.0.1:8790`、网关 `http://127.0.0.1:18081`，或运维交付评论给出的 slot 地址；端口隔离：按交付评论分配的 slot 地址设置 `AGW_ADMIN_BASE`/`AGW_GATEWAY_BASE`，`verify-app` 不写死主机与端口，不同 slot 用独立 Cookie jar，不共用共享临时路径），先确认 `curl -fsS http://127.0.0.1:8790/api/health` 返回 200 且被测 `build_commit` 等于 PR 当前 head。验收管理员账号按 `docs/environments.md`「验收账号」在测试环境同一检出根目录运行 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 取得，口令只放环境变量，不贴聊天、评论或提交；对话面板需测试环境配置 `CHAT_LLM_API_KEY`（运维交付评论写明是否有效，占位时用可控假上游或跳过对话直接查看 `/api/chat/logs` 工具结果）。每个 `verify-app` 运行产出目录为 `aigateway-admin/.local/verify-app/<run-id>/<FM-xx>/`（截图、接口返回 JSON、日志），不提交进版本库。准备至少一个支持类（含实验性）接入方、一个不支持类接入方与可控上游记录（运维评论给出地址与恢复步骤），并构造新鲜（5 分钟内）、超过 5 分钟缺失快照、失败与多余额项/额度窗口数据。

1. **AC-1 详情/列表/批量页面线（`FM-04`、`FM-05`）**：
   - 命令：`AGW_ADMIN_BASE=http://127.0.0.1:8790 node aigateway-admin/scripts/verify-app.mjs --feature FM-04,FM-05`（或 `--plan docs/test/187-balance-summary-chat.md --ac AC-1`），证据保存在 `.../verify-app/<run-id>/FM-04/`、`FM-05/`；并保存 `/api/providers/balances/latest` 与 `/api/providers/balances/query` 返回 JSON。
   - 页面路径：打开接入方列表，核对各接入方余额摘要、实验性/不支持/缓存/最近查询标记、批量查询入口与汇总对话框；打开接入方详情 `FM-05`，核对余额项与额度窗口（与货币余额分开）、历史趋势、实验性/不支持原因/缓存/最近查询时间与刷新按钮；点击刷新并执行批量查询（含子集），核对逐项结果、部分失败与汇总计数，刷新后快照与最近查询时间更新，不支持类无上游请求，页面与接口无密钥/上游地址/原始响应泄露。操作前后核对快照表与可控上游请求记录。
   - 通过标准与证据：两线（页面与接口）字段口径一致、不支持类零上游、脱敏通过；证据为 `FM-04/`、`FM-05/` 截图与接口 JSON、刷新前后快照时间与上游请求记录。

2. **AC-2 概览/订阅/用量花费页面口径（`FM-03`、`FM-37`、`FM-38`、`FM-22`、`FM-43`）**：
   - 命令：`AGW_ADMIN_BASE=http://127.0.0.1:8790 node aigateway-admin/scripts/verify-app.mjs --feature FM-03,FM-37,FM-38,FM-22,FM-43`（或 `--ac AC-2`）。
   - 页面路径：依次打开概览、订阅管理/订阅套餐与持有、用量汇总（用量与花费）、积分包与账本页面，核对余额/额度摘要面板与接入方详情最新快照逐项一致（计数、关注项、实验性/不支持/失败、最近时间）；核对本地配额、本地用量与估算花费、平台积分账本与上游余额/套餐额度明确分开且文案标注；用无 `provider_balance.read` 账号打开同类页面确认不渲染且不请求余额数据（接口 403、上游零请求）；构造失败/不支持快照确认降级提示且不显示伪造 0。
   - 通过标准与证据：各页面摘要与详情最新快照一致、本地/上游不混淆、无权限与降级符合预期；证据为各 `FM-xx/` 截图与接口 JSON、无权限与失败场景记录。

3. **AC-3 ChatUI 摘要、刷新与本地口径（对照 `FM-03`、`FM-04`、`FM-05`、`FM-22`、`FM-37`、`FM-43`）**：
   - 准备数据：同一环境同时准备新鲜快照（5 分钟内）、缺失快照或超过 5 分钟的支持类（含实验性）接入方、不支持类与可控上游；记录可控上游请求数，确保刷新前后可对比。
   - 对话路径：打开右侧对话面板，分别提问「查一下所有接入方余额摘要」与「只查某接入方余额摘要」，核对返回的概览计数（已查询/余额不足/额度 ≥80%/失败）、需关注清单（失败最严重，其次余额不足，再额度 ≥80%，同严重度按接入方编号）、单接入方摘要文案（上游余额/套餐额度/未查询/查询失败/不支持）、实验性/不支持原因/最近查询时间；与页面概览、接入方列表/详情及 `/api/providers/balances/latest` 返回逐项对照一致。
   - 刷新与边界：确认新鲜快照与不支持/未知模板无上游请求；缺失或超过 5 分钟的支持类按规则自动刷新（`refresh=false`，每次分块 ≤100）后重读，摘要与关注项反映刷新后最新快照，`refresh` 摘要显示是否触发与失败原因；构造刷新失败确认保留首读快照并显示失败原因；确认摘要聚合本身不额外调用网关；核对本地配额（`list_quotas`）、用量与估算花费（`usage_summary`）、积分账本（`list_credit_packs`）提示与上游余额区分，且「上游余额与额度」表后显示本地口径说明；使用内部只读/运维/成本管理员/平台超管与内部成员账号分别核对对话工具可见性与直接调用拒绝（无权限无上游请求）；检查对话日志与返回无密钥、上游地址或原始响应。
   - 通过标准与证据：对话与页面/接口逐项一致、刷新规则与边界符合、无权限与脱敏通过；证据为对话面板截图、`/api/chat/logs?conversation_id=<id>` 工具结果、可控上游请求记录与对照表，保存在 `.../verify-app/<run-id>/` 下相关 `FM-xx/` 目录或独立子目录。

## 检索证据

- 读文件 | `docs/design/187-balance-summary-chat.md`（设计提交 `538a0a04`）、`docs/design/191-balance-snapshot-auto-refresh.md`（`git show 26b23740`）、`docs/design/182-subscription-quota-window-chat.md`（`git show a779ddea`）、`docs/design/184-chat-batch-balance-query.md`（`git show c87c6e8d`） | 仓库文档 | 摘要/关注项/概览字段、A2UI 概览与需关注表、本地口径提示、#191 5 分钟分块自动刷新与 `refresh` 摘要契约 | 2026-12-31
- 读文件 | `aigateway-admin/src/lib/providerBalance.ts:559-1200`、`aigateway-admin/src/components/app/ProviderBalanceSummaryPanel.tsx:96-205` | 仓库管理面前端 | 单接入方摘要、关注项阈值/严重度/排序、概览计数与 `counts_text`、空态与「另有 N 项需关注」文案真源 | 2026-12-31
- rg | `rg -n "def tool_list_provider_balances|list_provider_balances|blocks_for_tool|READ_TOOL_ACTIONS" aigateway-admin/server/chat/tools.py aigateway-admin/server/chat/a2ui.py aigateway-admin/server/auth/permissions.py` | 仓库管理面后端 | 现有工具实现/声明/A2UI 分支/权限映射位置，确认 main 上仅原始快照行与原始码展示，无摘要/概览/刷新 | 2026-12-31
- 读文件 | `aigateway-admin/tests/backend/test_provider_balance.py`、`aigateway-admin/tests/frontend/providerBalance.test.mjs`、`aigateway-admin/scripts/check-provider-balance.mjs`、`docs/feature-map.md` | 仓库测试与功能地图 | AC-1/AC-2 既有自动化与页面验收编号；Mock 方式（可控网关信封、临时 SQLite） | 2026-12-31
- 读文件 | `aigateway-admin/server/system/provider_balance.py:990-1150`、`aigateway-admin/server/system/balance_history.py:87-125`、`:240-294` | 仓库管理面后端 | `latest_balances` 行结构、快照白名单投影与刷新写入路径 | 2026-12-31
