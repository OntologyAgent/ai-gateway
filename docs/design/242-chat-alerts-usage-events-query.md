# 242 用对话查告警规则、最近告警事件与用量事件

- 关联议题：#242（需求，P2，v0.3.0）
- 适用规范：[admin-python.md](../conventions/admin-python.md)、[frontend.md](../conventions/frontend.md)、[clean-code.md](../conventions/clean-code.md)
- 预期偏离：无。只读查询与页面筛选展示小改，不改写入链路、权限矩阵与库结构。

## 背景与约束

盘点列出的缺口：`list_alerts`（`aigateway-admin/server/chat/tools.py:1913`）的规则只给 `id/kind/name/enabled/channel_ids`，事件只给 `id/ts/kind/severity/title/status`，缺阈值/条件、收件人、订阅角色与事件详情；`usage_events`（`tools.py:1539`）只有相对小时窗、精确整数 `status`，没有 `request_id`、`offset` 与汇总数，返回列也少于页面。页面侧 `/api/alerts`（`aigateway-admin/server/system/alerts.py:1383`）已返回完整规则（`config`、`recipients`、`subscriber_roles`、渠道）与事件（`detail` 等）；`/api/usage/events`（`aigateway-admin/server/usage/routes.py:713`）已支持 `from`/`to`、`2xx/4xx/5xx` 类别、`limit`/`offset` 与汇总数，但缺 `request_id` 过滤，用量事件页也没有请求编号与日期范围筛选（`aigateway-admin/src/pages/UsageEvents.tsx:75`、`:173`）。告警页规则表与事件表未展示配置摘要、订阅角色与事件详情（`aigateway-admin/src/pages/Alerts.tsx:139`、`:181`）。

约束按 AC-1 至 AC-3：只读，不改告警规则引擎/阈值/投递/静默与用量采集/落库/日汇总/计费；不新增写操作与工具；不放开成本管理员用量事件权限；不返回渠道凭据、请求/响应正文；既有配额、模型组、通道健康、未计价工具的行为与权限不变。

## 方案

### 一、两线共用查询与投影

- 告警：在 `server/system/alerts.py` 抽出只读快照函数，`GET /api/alerts` 与 `tool_list_alerts` 共用同一批投影（`_rule_public`、`_event_public`、`_channel_public`、`_load_rules`、`_load_channels` 与静默读取）。新增两个摘要函数：`rule_config_summary(kind, config)` 把各类规则配置的阈值/条件转成可读文本，`event_detail_summary(detail)` 把事件详情转成有界中文摘要；投影新增 `config_summary`、`detail_summary`，两线显示同一字符串。渠道投影只保留引用与展示字段：`url_ref`/`password_ref` 等环境变量名、主机/端口/发件人/收件人/TLS，`headers` 只留头名称、不返回头值；渠道表本身不存明文地址与口令（`alerts.py:179` 校验只收环境变量名、拒绝认证头），工具不读环境变量。事件文本字段落库时已由 `_redact_text`（`alerts.py:728`）脱敏，两条线返回同一份 `detail`。
- 用量事件：把 `/api/usage/events` 的查询逻辑（范围条件 `_events_scope_where`、状态类别 `main._STATUS_CLASSES`、固定列 `main.EVENT_COLUMNS`、排序 `ts DESC, request_id`、总数/失败/被拒/令牌汇总、入参与错误口径）从路由处理器抽成共享查询函数，接收 `scope` 与筛选参数，路由与 `tool_usage_events` 共用。`/api/usage/events` 增加可选 `request_id` 过滤（沿用 `_REQUEST_ID_RE` 校验），`/api/usage/events/by-request/{request_id}` 保持现状并复用同一查询函数。共享查询仍用固定列；缺列或库不可读统一失败关闭，不拼缺列的部分字段（去掉该工具原来 `_optional_columns` 的局部拼列）。

### 二、对话路径（ChatUI）

只扩展既有 2 个工具的声明与处理，不新增工具、不改权限动作；`READ_TOOL_ACTIONS` 保持 `list_alerts → config.read`、`usage_events → usage.events.read`（`aigateway-admin/server/auth/permissions.py:261`、`:268`）。

- `list_alerts`：规则返回 `_rule_public` 同款字段（`id/kind/name/enabled/config/config_summary/channel_ids/recipients/subscriber_roles/updated_by/updated_at`）；事件返回 `_event_public` 同款字段加 `detail_summary`（`id/ts/rule_id/kind/severity/title/detail/detail_summary/status/acknowledged_by/acknowledged_at`），新增可选 `rule_id`、`kind` 过滤最近事件，`limit` 沿用默认 20、上限 50；渠道与静默沿用现有投影。不触发评估、不发送通知。
- `usage_events`：入参与页面查询对齐并保留旧参数——`hours`（默认 24，上限 `24 * 366`，旧名 `window_hours` 兼容）、`from`/`to`（闭开区间 `[from, to)`，给定时优先于小时窗）、`org_id`/`project_id`/`subject_id`/`key_id`/`model`、`status`（`2xx`/`4xx`/`5xx` 类别或具体整数状态码，其他值报错）、`request_id`、`limit`（默认 50，1–500）、`offset`（≥0，默认 0）。返回 `events`（行字段与页面 `EVENT_COLUMNS` 完全一致，含状态码、耗时、`ttft_ms`、用量状态、主体与项目）和汇总 `total/failed/rejected/tokens_in/tokens_out/limit/offset/returned`，顺序同页面。保留 `events` 键不改名为页面 `rows`；旧参数 `window_hours/org_id/key_id/model/status="500"/limit` 语义不变。非法状态、非法请求编号、越界或非数字分页参数按页面同一口径返回 `ok: false` 与中文原因；用量库未接、缺列或读不了失败关闭。
- 展示：`aigateway-admin/server/chat/a2ui.py` 的 `list_alerts` 分支补阈值/条件摘要、收件人、订阅角色、详情摘要列；为 `usage_events` 增加表格分支（事件行加汇总与分页提示，行数受 `MAX_TABLE_ROWS` 限制）。工具结果落对话日志仍经 `chat/logs.py` 递归脱敏。
- 越权与数据范围：工具声明继续由 `_tool_schemas(role)` 按动作裁剪（`aigateway-admin/server/chat/routes.py:266`），模型调用到达后 `run_tool` 在执行前用同一动作集合复判（`routes.py:336`），不通过不触达数据。`usage_events` 把会话上下文（账号与角色）沿 `run_tool` 传入，用页面的同一 `bindings.scope_for_ctx` 结果做范围裁剪；对话开放给四个内部角色（`chat.use`，`permissions.py:102`），其范围均为不受限，成本管理员无 `usage.events.read`（工具不可见、直接调用被拒），组织角色无 `chat.use`。告警是全局配置，页面与对话都不按组织裁剪。内部直接调用工具（测试）不传上下文时保持既有的全量行为，生产请求始终经 `run_tool` 复判。

### 三、页面路径

- 告警页：规则表增加「阈值/条件」「订阅角色」列，事件表增加「详情」列，直接显示 `/api/alerts` 新增的 `config_summary`、`detail_summary` 与既有字段；写按钮、确认与静默链路不变。
- 用量事件页：筛选区新增「请求编号」输入与「日期范围」起止时间，分别调用 `/api/usage/events` 的 `request_id` 与 `from`/`to`；保留现有相对时间、组织、模型、密钥、状态（2xx 成功 / 4xx 被拒 / 5xx 失败与具体状态码）、项目与分页（每页 10/20/50、offset 翻页）。两线走同一路由或同一共享查询函数，行数、顺序、字段与汇总逐项一致。
- 对话不可用时页面照常完成同样的查询。本故事只读，没有对话表单、确认落库与新的落库接口，不新开旁路；审计沿用对话轮次日志，读操作不写业务审计。

## 取舍

- 扩展既有 2 个工具而不新增工具或动作：读工具数（45）、内部只读可见数（41）与权限矩阵不变，既有裁剪与测试不受影响；代价是这两个工具的声明与返回变大，靠字段白名单与摘要函数控制体积。
- 字段白名单直接复用页面投影：两线天然同字段、同脱敏；渠道配置只给环境变量名与非凭据字段，事件详情沿用落库脱敏并截断摘要；任何请求/响应正文都不纳入字段。代价是 `/api/alerts` 的渠道 `config` 不再返回 `headers` 头值，页面编辑表单也不依赖该值。
- 分页与上限对齐页面接口（默认 50、上限 500、`offset`）：同一筛选可直接对照；深翻页与宽时间窗的扫描成本与页面相同。`request_id` 已是主键，`ts`、`status_code` 已有索引（`gateway/src/usage/sink.rs:106-108`）；本故事不加索引、不改表结构，进一步提速另开议题。
- 状态类别只定义 `2xx/4xx/5xx`，与页面一致；`1xx`/`3xx` 等用具体状态码查询，不新增类别，不改页面下拉口径。
- 请求编号作为事件查询过滤条件，与页面共用查询、范围与排序；不把 `rejected_requests` 的被拒记录或费用估算并入该工具（页面按请求编号追踪入口与 #122 的被拒请求工具各自覆盖）。
- 告警页 `GET /api/alerts` 仍会在首次打开时补默认规则（`_ensure_default_rules`），对话工具保持只读、不触发初始化；已有规则与事件时两线返回一致。
- 旧用量库缺列按失败关闭：两线都明确报错，不再用部分列拼结果。

## 对钱、权限、数据结构、对外协议的影响

- 钱：无。不改计价、计费、额度、配额、用量汇总与计费口径。
- 权限：无新增或修改动作，矩阵不变；`list_alerts` 仍 `config.read`、`usage_events` 仍 `usage.events.read`；路由动作（`permissions.py:446`、`:535`）与工具声明裁剪、执行前复判不变；成本管理员仍无用量事件权限，组织角色仍无对话权限。
- 数据结构：无表、列、索引与迁移变化，不写管理库或用量库；新增字段在读取时计算。
- 对外协议：`/api/usage/events` 新增可选查询参数 `request_id`，新增错误 `invalid_request_id`（422，沿用同端点 422/503 口径），响应形状不变；`/api/alerts` 的规则与事件响应新增 `config_summary`、`detail_summary`，渠道 `config` 不再返回 `headers` 值，其余字段不变；`/api/chat/info` 的工具清单与数量不变；两个对话工具只增可选入参与返回字段，旧入参与 `events` 键保留，SSE 与 A2UI 信封不变；不改环境变量与日志字段。
- 与相邻议题边界：#122 补入驻/SSO/目录/被拒请求读工具并沿用同一套共用查询与裁剪机制，本故事不新增工具、不覆盖被拒请求工具；#238 锁定工具裁剪与执行前复判，本故事不改机制；#233、#230 属对话通道收尾与会话，本故事不改对话通道协议；#234 的运行现状查询不含本故事的告警与用量事件筛选。

## 回滚

改动只在管理面后端读投影与查询函数、对话工具声明与处理、对话组件与两个页面的筛选展示。回滚撤销本次提交即恢复原字段与页面筛选；无库结构、迁移或存量数据需要清理，无写入产生的新数据需要撤销，对话日志按原机制保留。

## 验证映射

| 验收条件 | 验证方式与可观察行为 |
| --- | --- |
| AC-1 | 准备多规则、渠道、订阅角色与最近事件的测试数据：有权限账号在右侧对话面板问规则阈值/条件、通知对象与最近事件原因/状态，对照告警页（FM-49，可用 `node aigateway-admin/scripts/verify-app.mjs --feature FM-49` 留存页面与 `/api/alerts` 证据；对话侧保存面板截图与工具结果）。逐项核对规则名称、启用、阈值/条件摘要、收件人/订阅角色、渠道与事件时间/类型/严重度/标题/状态/详情摘要一致；响应不含渠道地址、口令或头值；操作前后规则、渠道、事件无变化。 |
| AC-2 | 预置多时间、多状态（2xx/4xx/5xx 与具体码）、多组织/模型事件与一个已知请求编号：同一账号在对话面板按请求编号、日期范围、状态类别与分页分别查询，并在用量事件页（FM-24，用 `verify-app --feature FM-24` 或页面操作加接口返回留证）用同一组筛选复核。核对事件行数、顺序、字段（状态码、耗时、用量状态等）与汇总（总数、5xx、4xx、令牌）逐项一致；请求编号定位到单条；翻页偏移正确；用成本管理员验证对话工具不可见且直接调用被拒，页面用量事件入口同样不可用。保存对话结果、页面截图与接口返回。 |
| AC-3 | 按平台管理员、运维、成本管理员、内部只读分别记录对话可用工具清单与告警页/用量事件页可见性对照：有权限角色两线可查看的数据与结果一致；无权限角色（成本管理员看用量事件、内部成员等无对话权限角色）两线不可见且直接调用被拒；核对既有配额、模型组、通道健康、未计价工具声明、权限映射与返回行为不变，回归结果留存。 |

## 人话讲解

**一句话**：让对话面板查告警和查用量事件时，看到的字段、筛选、分页和权限跟告警页、用量事件页一样，两边读同一份数据。

**打个比方**：以前对话窗口只拿到告警规则的门牌号和用量事件的前几行简表，想看阈值、收件人和事件原因还得自己翻页面；现在把页面用的同一本账本和同一套筛子交给对话窗口，页面上多摆出请求编号、日期范围两个筛孔和阈值、详情摘要，谁能看什么、看到什么，两边一模一样。

**具体怎么改**：后端把告警读取投影和用量事件查询抽成两线共用的函数；告警规则补配置摘要、收件人、订阅角色，事件补详情摘要；用量事件工具补请求编号、日期范围、状态类别（2xx/4xx/5xx）、分页与汇总，旧参数照旧可用。对话工具不新增，仍按原查看权限裁剪并在执行前拒绝越权调用；页面只补对应筛选项和展示列，不加写操作。

**容易混淆的地方**：「被拒」指状态类别 4xx（页面上的「4xx 被拒」），不是网关在计费前拦下的被拒请求记录；请求编号在两线都只是过滤条件，查到的是同一条用量事件；渠道配置里只有环境变量名，不存也不返回真实地址、口令和头值；告警是全局配置不按组织裁剪，用量事件按现有组织/项目范围裁剪。

**总结**：两线共用查询与投影，对话补齐告警详情与用量事件筛选分页，页面补同款筛选项与展示，权限、数据结构、计费口径都不变。

## 检索证据

- gh | `gh issue view 242 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body,comments` | GitHub Issue #242 | 正文、盘点评论与 story-review PASS；被审正文 SHA-256 `91c6c34e4aa50770e2b345692c125369a9aa71fd26865f344b69a0ec19dcbf32`；缺口为告警规则缺阈值/条件/收件人/订阅角色与事件详情、用量事件缺请求编号/日期范围/状态类别/分页 | 2026-12-30
- gh | `gh issue view 122/238/233/230 --repo OntologyAgent/ai-gateway` | 相邻议题 | #122 补入驻/SSO/目录/被拒请求读工具并采用共用查询函数；#238 锁定裁剪与执行前复判；#233 对话错误收尾；#230 会话延续；本故事只动告警与用量事件查询 | 2026-12-30
- rg | `rg -n "def tool_list_alerts|def tool_usage_events|READ_TOOLS|ROLE_AWARE_TOOLS" aigateway-admin/server/chat/tools.py` | 仓库 | 两工具在 `:1913`、`:1539`；声明在 `:2461`、`:2349`；读工具 45 项（`:2023`）；`dispatch` 与角色参数在 `:2509-2520` | 2026-12-30
- 读文件 | `aigateway-admin/server/system/alerts.py:136-176`、`:179-309`、`:1383-1447` | 仓库管理面后端 | `_channel_public`/`_rule_public`/`_event_public` 字段；渠道校验只收环境变量名与邮箱等、拒绝认证头；`/api/alerts` 返回规则配置、收件人、订阅角色、事件 `detail` 与投递；读取时补默认规则会写库 | 2026-12-30
- 读文件 | `aigateway-admin/server/usage/routes.py:690-870`、`aigateway-admin/server/main.py:631-653`、`aigateway-admin/server/auth/bindings.py:224-336` | 仓库管理面后端 | `/api/usage/events` 支持 `hours`、`from`/`to`、`org/project/subject/key/model/status`、`limit≤500`、`offset` 与汇总；状态类别 `2xx/4xx/5xx`；`by-request` 按请求编号查单条并做范围裁剪；`EVENT_COLUMNS` 固定 19 列 | 2026-12-30
- 读文件 | `aigateway-admin/server/auth/permissions.py:82-102`、`:233-279`、`:446`、`:535-540` | 仓库管理面后端 | `config.read`/`usage.events.read`/`chat.use` 矩阵；`list_alerts`/`usage_events` 动作映射；告警路由 `config.read`、用量事件路由 `usage.events.read`；成本管理员禁用量事件、组织角色禁对话 | 2026-12-30
- 读文件 | `aigateway-admin/server/chat/routes.py:266-346`、`:601`、`:627`、`aigateway-admin/server/chat/a2ui.py:1276-1345`、`:1487` | 仓库管理面后端 | 工具声明按角色动作裁剪；`run_tool` 执行前复判；工具结果回传模型截断 4000 字符；`list_alerts` 有表格分支、`usage_events` 无分支 | 2026-12-30
- 读文件 | `aigateway-admin/src/pages/Alerts.tsx:139-200`、`aigateway-admin/src/pages/UsageEvents.tsx:75-120`、`:173-190`、`:276-288`、`aigateway-admin/src/lib/usage.ts:336-347`、`aigateway-admin/src/lib/v12.ts:189` | 仓库管理面前端 | 告警页事件/规则表列与 `fetchAlerts` 上限 200；用量事件页只有相对时间窗、组织/模型/密钥/状态/项目与分页，无请求编号与日期范围输入 | 2026-12-30
- rg | `rg -n "CREATE TABLE IF NOT EXISTS usage_events|CREATE INDEX" gateway/src/usage/sink.rs gateway/src/migrate/spec.rs` | 仓库数据面 | `usage_events` 以 `request_id` 为主键，已有 `ts`、`status_code`、`endpoint_id` 索引；无 SQL 迁移需求 | 2026-12-30
- 读文件 | `docs/conventions/admin-python.md`、`docs/conventions/frontend.md`、`docs/conventions/clean-code.md`、`docs/feature-map.md:470-483`、`:855-868` | 仓库文档 | 只读接口不写库、失败关闭；表格筛选与分页沿用既有组件与四态；FM-24 用量事件、FM-49 告警与通知 | 2026-12-30
- 参考实现 | `docs/references/README.md` 登记 | 本机参考克隆 | 本故事为管理面内部只读查询与页面筛选对齐，不涉数据面协议或外部库接口，未引用或复制参考实现代码 | 2026-12-30
