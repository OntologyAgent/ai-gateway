# #242 对话查告警规则与用量事件测试方案

## 基本信息

- 关联议题：#242（需求，P2，v0.3.0）
- 分支：`OntologyAgent/issue-242-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-242-design`
- 设计文档：`docs/design/242-chat-alerts-usage-events-query.md`（设计提交 `d5070df8`，文件 SHA-256 `34cfb0ca4b8b68a7f463872ded8057be2da7307e67b3e51e47d7282ff8d34ccb`）
- 测试范围：覆盖 AC-1 至 AC-3。告警规则/事件共享投影与摘要（`rule_config_summary`、`event_detail_summary`、`config_summary`、`detail_summary`、渠道头只留名称不含值、对话事件按 `rule_id/kind` 过滤与 20/50 条上限、A2UI 告警列、告警页列）；用量事件共享查询（`/api/usage/events` 新增 `request_id` 与 `invalid_request_id` 422、对话工具 `request_id`/`from`/`to` 闭开区间与优先于小时窗、`2xx/4xx/5xx` 与具体状态码、`limit 1–500`/`offset`、汇总数、固定 `EVENT_COLUMNS`、旧参数兼容、缺列/库不可读失败关闭、与页面同筛选逐项一致）；会话上下文数据范围裁剪与越权拦截；四个内部角色与 `internal_member` 的页面/对话权限一致；既有配额、模型组、通道健康、未计价工具声明与行为不变；前端告警页列与用量事件页筛选接线。
- 不测范围：不改告警规则引擎、阈值计算、事件评估/投递/静默与用量采集/落库/日汇总/计费；不测新增写操作（本故事无写操作）；不测数据面 Rust 选路与落库；不重复 #122 被拒请求工具、#234 运行现状查询与 #238 裁剪机制本身；不测页面 1280px 布局细节的像素级外观（按 `frontend.md` 走既有页面回归）。
- 测试框架与模拟(Mock)策略：
  - 后端：`aigateway-admin/tests/backend/test_chat_alerts_usage_events.py`，`unittest.IsolatedAsyncioTestCase` + `httpx.ASGITransport` 走真实 FastAPI 路由、权限中间件与对话通道。管理库/登记库/身份库/用量库均为 `TemporaryDirectory` 临时 SQLite；告警数据含多种规则、渠道（webhook `headers` 哨兵头 `X-Trace`、email 配置）与多事件；用量库含多时间/组织/模型/状态与固定请求编号事件。`_session`/`_role_of`、`scope_for_ctx`、对话 `_ask_model` 用 `unittest.mock` 打桩；不联网、不读真实库与 `.local/`。
  - 前端：`aigateway-admin/tests/frontend/chatAlertsUsageEvents.test.mjs`，`node --test` 读取页面与接口库源文本核对列与筛选接线，注册进 `aigateway-admin/scripts/check-frontend-pure.mjs`（沿用 #353 等前端接线测试做法）。
  - 实现契约：`server.system.alerts` 导出 `rule_config_summary(kind, config)`、`event_detail_summary(detail)`；`_rule_public`/`_event_public` 增加 `config_summary`/`detail_summary`，`_channel_public` 的 `headers` 只留名称不返回值；`tool_list_alerts` 返回与 `/api/alerts` 同款规则/事件字段并支持 `rule_id`/`kind`；`tool_usage_events` 支持 `hours`（旧名 `window_hours`）、`from`/`to`、`request_id`、`status` 类别/整数、`org_id`/`project_id`/`subject_id`/`key_id`/`model`、`limit`（默认 50，1–500）、`offset`，返回 `events` 与 `total/failed/rejected/tokens_in/tokens_out/limit/offset/returned`；`a2ui` 的 `list_alerts` 增加列、`usage_events` 增加表格与汇总/分页提示；前端 `UsageEventFilter` 增加 `requestId`/`from`/`to` 并由 `fetchUsageEvents` 映射为 `request_id`/`from`/`to`。

## 逐条验收条件（AC）覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 ChatUI 查告警规则与事件能看清阈值、收件人与最近告警 | 后端 `test_alert_tool_and_api_return_rule_config_recipients_and_event_detail`、`test_list_alerts_filters_events_by_rule_id_and_kind`；前端 `告警页展示规则阈值/条件、订阅角色与事件详情列` | 自动化后端接口/工具/A2UI 单测 + 前端源文本接线测试 | 见失败证据 1）：`rule_config_summary`/`event_detail_summary` 缺失、规则/事件字段与摘要未返回、渠道头值泄露、`rule_id`/`kind` 过滤无效、告警页无新列即失败 | 见人工验收步骤 1（`FM-49`，`verify-app --feature FM-49` 或 `--plan docs/test/242-chat-alerts-usage-events-query.md --ac AC-1`） |
| AC-2 ChatUI 用量事件检索支持请求编号、日期范围、状态类别与分页 | 后端 `test_api_usage_events_filters_by_request_id_and_validates_request_id`、`test_tool_usage_events_supports_request_id_dates_status_class_and_pagination`、`test_tool_usage_events_fails_closed_on_missing_columns_or_unreadable_db`、`test_tool_usage_events_uses_session_scope_for_restricted_scope`；前端 `用量事件页新增请求编号与日期范围筛选并接到接口参数` | 自动化后端接口/工具/范围裁剪/失败关闭单测 + 前端源文本接线测试 | 见失败证据 2）：`/api/usage/events` 忽略 `request_id`、无 `invalid_request_id`、工具缺 `total/offset/from/to/status` 类别与分页校验、缺列仍返回 `ok:true`、未传会话上下文、用量事件页无新筛选即失败 | 见人工验收步骤 2（`FM-24`，`verify-app --feature FM-24` 或 `--ac AC-2`） |
| AC-3 双线权限与既有工具范围保持一致 | 后端 `test_chat_role_tool_visibility_and_page_permissions_unchanged`、`test_existing_quota_model_group_health_unpriced_tools_unchanged`（并复用 AC-1/AC-2 两线逐项一致断言） | 自动化角色×页面/对话权限矩阵 + 既有工具声明/权限/行为回归 + 双线结果一致单测 | 见失败证据 3）：动作映射或路由动作改动、成本管理员可见/可调用 `usage_events`、内部成员越权、对话结果与页面不一致、既有工具返回形状变化即失败；历史守卫已做变异验证 | 见人工验收步骤 3（`FM-49`、`FM-24`、`FM-48` 角色对照） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-242-design`；分支 `OntologyAgent/issue-242-design`；本地提交范围：`d5070df8..HEAD`（仅测试方案、测试与前端测试注册，未推送，未改实现、设计或 Issue 正文/AC）。

基线（新增测试后、实现尚未改动）：

- `cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_chat_alerts_usage_events -v`：8 个用例，7 FAIL、1 PASS（历史守卫）。失败摘要：
  1. `test_alert_tool_and_api_return_rule_config_recipients_and_event_detail`：`AssertionError: False is not true : server.system.alerts 需要导出 rule_config_summary(kind, config)`（缺失配置摘要与事件详情摘要、对话规则/事件投影与渠道头过滤）。
  2. `test_list_alerts_filters_events_by_rule_id_and_kind`：`AssertionError: 'rule_id' not found`（对话告警事件缺 `rule_id`，`rule_id`/`kind` 过滤未实现）。
  3. `test_api_usage_events_filters_by_request_id_and_validates_request_id`：`AssertionError: 5 != 1`（`/api/usage/events` 忽略 `request_id`，返回全部事件）。
  4. `test_tool_usage_events_supports_request_id_dates_status_class_and_pagination`：`AssertionError: 'total' not found in {'ok': True, 'window_hours': 24, 'events': [...], 'returned': 1}`（缺汇总/分页/日期/状态类别，且不理解 `from`/`to`）。
  5. `test_tool_usage_events_fails_closed_on_missing_columns_or_unreadable_db`：`AssertionError: True is not false : 缺列必须失败关闭，不能拼部分字段：{'ok': True, 'window_hours': 24, 'events': [], 'returned': 0}`（缺列仍成功返回）。
  6. `test_tool_usage_events_uses_session_scope_for_restricted_scope`：`AssertionError: 'req-b' not found in {'req-now'}`（`from`/`to` 与范围裁剪未实现）。
  7. `test_chat_role_tool_visibility_and_page_permissions_unchanged`：`AssertionError: Lists differ: ['req-now'] != ['req-aa', 'req-d', 'req-c', 'req-b', 'req-a']`（两线同筛选结果不一致）。
  8. `test_existing_quota_model_group_health_unpriced_tools_unchanged`：首次通过（历史守卫），按下述变异验证确认有效。
- `cd aigateway-admin && node --test tests/frontend/chatAlertsUsageEvents.test.mjs`：2 个用例，2 FAIL：
  1. `告警页展示规则阈值/条件、订阅角色与事件详情列`：`AssertionError [ERR_ASSERTION]: 规则表需要「阈值/条件」列`。
  2. `用量事件页新增请求编号与日期范围筛选并接到接口参数`：`AssertionError [ERR_ASSERTION]: 筛选区需要「请求编号」输入`。
- 相关既有测试回归：`cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_chat_ops_coverage tests.backend.test_chat_api tests.backend.test_api_read tests.backend.test_permissions tests.backend.test_alerts`：68 个通过。

历史守卫与权限映射的临时变异验证（验证后已还原，并记录恢复后文件指纹）：

- 配额工具行为：临时把 `aigateway-admin/server/chat/tools.py` 中 `tool_list_quotas` 返回键 `policies` 改为 `policy_rows` → `test_existing_quota_model_group_health_unpriced_tools_unchanged` 失败：`KeyError: 'policies'`；还原后 SHA-256 `7f0f34fbd6bc0ee6e60f8d12221f9d525696627c957d0539ab7026108752a8bd`。
- 权限动作映射：临时把 `aigateway-admin/server/auth/permissions.py` 中 `READ_TOOL_ACTIONS["usage_events"]` 由 `usage.events.read` 改为 `config.read` → `test_chat_role_tool_visibility_and_page_permissions_unchanged` 失败：`AssertionError: 'config.read' != 'usage.events.read'`；还原后 SHA-256 `5482ff083aa28493e63d98d4520c4f2229da760be1504f37dc4792f8912ad256`。

检索证据：

- rg | `rg -n "tool_list_alerts|tool_usage_events|api/usage/events|api/alerts" aigateway-admin/server aigateway-admin/tests/backend` | 仓库 | 已有工具、接口与测试位置（`tools.py:1539/1913`、`system/alerts.py:1383`、`usage/routes.py:713`、`test_chat_api.py`/`test_chat_ops_coverage.py`/`test_api_read.py`） | 2026-12-30
- 读文件 | `aigateway-admin/server/system/alerts.py`、`aigateway-admin/server/usage/routes.py`、`aigateway-admin/server/chat/tools.py`、`aigateway-admin/server/chat/a2ui.py`、`aigateway-admin/server/chat/routes.py` | 仓库管理面后端 | 现有投影、事件查询参数与工具声明/裁剪实现 | 2026-12-30
- 读文件 | `aigateway-admin/src/pages/Alerts.tsx`、`aigateway-admin/src/pages/UsageEvents.tsx`、`aigateway-admin/src/lib/usage.ts` | 仓库管理面前端 | 现有告警列与用量事件筛选/查询封装 | 2026-12-30
- 读文件 | `docs/design/242-chat-alerts-usage-events-query.md`、`docs/feature-map.md`（FM-24、FM-48、FM-49） | 仓库文档 | 已审设计与页面验证编号 | 2026-12-30

## 人工验收步骤

所需账号与环境：测试环境按 `docs/environments.md` 起好（管理面 `http://127.0.0.1:8790`、网关 `http://127.0.0.1:18081`，或运维交付评论给出的 slot 地址），先确认 `curl -fsS http://127.0.0.1:8790/api/health` 返回 200 且被测 `build_commit` 等于 PR 当前 head。验收管理员账号按 `docs/environments.md`「验收账号」在测试环境同一检出根目录运行 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 取得，口令只放环境变量，不贴聊天、评论或提交；对话面板需测试环境配置 `CHAT_LLM_API_KEY`（运维交付评论写明是否有效，占位时用可控假上游或跳过对话直接查看 `/api/chat/logs` 的工具结果）。每个 `verify-app` 运行产出目录为 `aigateway-admin/.local/verify-app/<run-id>/<FM-xx>/`（截图、接口返回 JSON、日志），不提交进版本库。

1. **AC-1 告警规则与最近事件双线一致（`FM-49`）**：
   - 准备数据：测试环境管理库含至少 2 条告警规则（如配额阈值 `thresholds [50,80,100]`、上游故障 `consecutive_5xx=5` 等）、订阅角色/收件人、通知渠道（含 webhook `headers` 哨兵头与 email 配置）与多条最近告警事件；记录操作前规则/渠道/事件数量。
   - 命令：`AGW_ADMIN_BASE=http://127.0.0.1:8790 node aigateway-admin/scripts/verify-app.mjs --feature FM-49`（或 `--plan docs/test/242-chat-alerts-usage-events-query.md --ac AC-1`），证据保存在 `.../verify-app/<run-id>/FM-49/`，同时保存 `/api/alerts?limit=50` 返回 JSON。
   - 页面路径：登录后打开「运行 → 告警与通知」→「告警规则」页签，核对「阈值/条件」显示配置摘要（如 50%/80%/100%）、「订阅角色」显示角色、通知渠道与收件人可见；切到「告警事件与投递」页签，核对「详情」列显示可读中文摘要，与 `/api/alerts` 的 `config_summary`/`detail_summary` 逐项一致。
   - 对话路径：打开右侧对话面板，问「配额阈值告警的阈值是多少、通知谁、最近一次告警是什么」。期望返回同一规则名称、启用状态、阈值/条件、收件人或订阅角色、关联渠道，以及最近事件的时间、类型、严重度、标题、状态与详情摘要；表格与摘要与页面一致；响应与页面文本中不出现渠道地址、口令或 `headers` 头值；操作前后规则、渠道、事件无变化。
   - 通过标准与证据：两线逐项一致、无敏感凭据、只读无变化；证据为 `FM-49/` 截图与接口 JSON、对话面板截图与 `/api/chat/logs?conversation_id=<id>` 工具结果（脱敏）。

2. **AC-2 用量事件筛选、请求编号、日期范围与分页（`FM-24`）**：
   - 准备数据：测试环境用量库含多个时间、状态（2xx/4xx/5xx 与具体状态码）、组织、模型的用量事件，并记录一个已知请求编号与预期单条事件；另准备一个不存在的请求编号。
   - 命令：`AGW_ADMIN_BASE=http://127.0.0.1:8790 node aigateway-admin/scripts/verify-app.mjs --feature FM-24`（或 `--plan docs/test/242-chat-alerts-usage-events-query.md --ac AC-2`），证据保存在 `.../verify-app/<run-id>/FM-24/`，并保存同筛选的 `/api/usage/events?...` 返回 JSON。
   - 页面路径：打开「观测与系统 → 用量事件」`/usage`，确认筛选区新增「请求编号」输入与「日期范围」起止时间；分别按已知请求编号（应定位到单条）、日期范围（闭开区间）、状态类别 2xx 成功/4xx 被拒/5xx 失败与具体状态码、每页 10/20/50 与翻页查询；核对事件行数、顺序（新到旧）、字段（状态码、耗时、用量状态等）与汇总（总数、5xx、4xx、令牌）和同筛选接口返回逐项一致；不存在的请求编号返回 0 条。
   - 对话路径：在对话面板用同一组条件提问（如「按请求编号 `<id>` 查用量事件」「查 `<from>` 到 `<to>` 的 5xx 事件，每页 2 条看第 2 页」）。期望返回事件行、顺序、字段与汇总和页面一致（含请求编号定位到单条、翻页正确、非法状态/请求编号/分页给出中文原因）；成本管理员看不到该工具且直接调用被拒（见步骤 3）。
   - 通过标准与证据：两线同筛选逐项一致、请求编号单条定位、翻页正确、非法参数有中文提示；证据为 `FM-24/` 截图与接口返回 JSON、对话截图与 `/api/chat/logs` 工具结果。

3. **AC-3 角色×双线权限与既有工具范围一致（`FM-49`、`FM-24`、`FM-48`）**：
   - 准备账号：测试环境准备平台超管（验收管理员）、运维、成本管理员、内部只读与内部成员（`internal_member`，无 `chat.use`）账号；口令只走环境变量。
   - 逐角色核对（可用浏览器登录或带会话的 `curl` 访问管理面；验收管理员先跑 `verify-app --feature FM-49,FM-24` 留基线证据）：
     - 平台超管、运维、内部只读：对话工具清单含 `list_alerts` 与 `usage_events`（`/api/chat/info` 工具数平台超管 120、内部只读 41 与改动前一致）；`/api/alerts` 与 `/api/usage/events` 均 200，告警与用量事件在页面和对话按同条件结果一致。
     - 成本管理员：告警页 `/alerts` 与对话 `list_alerts` 可用；无用量事件权限——对话工具清单无 `usage_events`、页面用量事件入口不可用/接口 403、直接调用工具被拒。
     - 内部成员（`internal_member`）：无对话权限（`/api/chat/info` 与 `/api/chat` 403），告警页与用量事件接口均 403；在对话与页面都不可见且越权调用执行前被拒。
   - 既有工具回归：核对对话中配额、模型组、通道健康、未计价四个工具仍在且权限不变（四内部角色可用、内部成员被拒），返回字段与此前一致；或在测试环境复核 `/api/quotas`、`/api/model-groups`、`/api/system/usage-health`、`/api/usage/unpriced` 与页面正常。
   - 通过标准与证据：按角色记录页面与对话可见范围、结果与拒绝记录，证据形式为对照表 + 各角色接口返回 JSON/截图，保存在 `.../verify-app/<run-id>/FM-49/`、`FM-24/`（及权限对照页 `FM-48` 截图）。
