# 118 管理面对话日志查看、筛选与导出

- 关联议题：#118（被审故事正文 SHA-256 `061b413e57c767b158748be13a7be28bbc144fff46e1acd0ec92a7704a7d391e`）
- 适用规范：[admin-python.md](../conventions/admin-python.md)、[frontend.md](../conventions/frontend.md)、[clean-code.md](../conventions/clean-code.md)
- 预期偏离：导出是 GET 只读端点，但会在 `admin_auth_events` 写一条导出审计事件（不写业务数据，走既有 `record_auth_event`）；其余无偏离

## 背景与约束

已有能力：`chat_turn_logs` 表（`aigateway-admin/server/auth/store.py:456-470`，索引 `(conversation_id, id)`）由 `server/chat/logs.py` 的 `record_turn`（`:86`）每轮落库，写入前经 `redact_text`/`redact_value`（`:48`、`:60`）脱敏、经 `_bounded_tool_calls`/`_bounded_diagnostics`（`:143`、`:183`）按 `MAX_FIELD_CHARS=8000`（`:20`）截断；`list_turns`（`:229`）按会话/账号查、最多 200 条；`GET /api/chat/logs`（`server/chat/routes.py:693`）按 `chat.use` 鉴权并强制非平台管理员只看本人。

缺口：没有管理面页面与侧栏入口；接口无时间/状态筛选、分页与总数、会话汇总、导出；无法按会话展开并与筛选/导出保持一致。约束（AC-1~AC-3）：平台管理员可查全量、其他有 `chat.use` 的内部账号仅本人，越权拒绝且不返回数据；页面、接口、导出都不出现密钥、密码、令牌明文；沿用既有脱敏与截断，不改对话生成、落库、保留期规则，不做写/删除/改日志，不把日志或导出交给模型。

## 方案

### 后端接口、权限与审计

**权限与可见性（三端点共用）**：沿用 `chat.use` 动作（`server/auth/permissions.py:102`），不新增权限动作、不改权限矩阵。平台管理员（`role == "platform_admin"`）可查全量并按 `account_id` 筛选；其他账号强制 `account_id = 本人`，显式传他人 `account_id` 返回既有 403 `{"error":"forbidden","action":"chat.use"}` 且不查询、不导出他人数据；无 `chat.use` 或未登录沿用既有 403/401。新路由登记到 `permissions.py` 的 `_ACTION_ROUTES`（`:537-540` 附近）映射 `chat.use`，不登记会被主中间件默认拒绝（`server/main.py` `enforce_password_change`）。

**筛选参数（共用一套解析/校验）**：`conversation_id` 精确匹配并去空白；`account_id` 仅平台管理员生效；`from`/`to` 为带时区秒级 RFC 3339，用 `server/core/timeutil.py:15` 的 `normalize_rfc3339_utc` 归一化为 UTC 后与 `ts` 按字符串比较；`status` 取值 `ok` / `error` / `cancelled`；非法参数或 `from > to` 返回 422 `invalid_parameters`。轮次分页 `limit` 默认 50、上限 200、`offset ≥ 0`；会话列表 `limit` 默认 20、上限 100、`offset ≥ 0`。

**接口**：
- `GET /api/chat/logs`（扩展现有 `routes.py:693`）：保留 `conversation_id`/`account_id`/`limit` 与响应键 `turns`、`redacted`，新增 `status`/`from`/`to`/`offset` 参数与 `total`（命中总数）；轮次按 `ts, id` 升序返回，同一会话靠 `conversation_id` + `offset` 分页拉完 `total`。既有调用（会话还原、校验脚本）不传新参数，向后兼容。
- `GET /api/chat/logs/conversations`（新增）：同一筛选条件下的会话汇总，按 `last_ts DESC, conversation_id` 排序，返回 `conversations`（`conversation_id`、`account_id`、`turn_count`、`first_ts`、`last_ts`、`models`、`statuses`）与 `total`，供页面按会话展开。
- `GET /api/chat/logs/export`（新增）：筛选与可见性同上，导出筛选命中的全部轮次（不受页面分页限制），按 `ts, id` 升序，字段与列表接口逐条一致；响应为附件 JSON（`Content-Type: application/json; charset=utf-8`、`Content-Disposition: attachment; filename="chat-logs-<UTC时间>.json"`、`Cache-Control: no-store`），正文 `{"exported_at","redacted":true,"count","turns":[...]}`，用 `StreamingResponse` 按游标分批写出控制内存。上限 `MAX_EXPORT_TURNS = 10000`，先 `COUNT` 超限则 422 `{"error":"export_too_large","message":"...请缩小时间范围等筛选条件"}` 且不生成截断文件。开始输出前向 `admin_auth_events` 写 `chat_logs_exported` 事件（操作者、来源 IP、筛选条件、命中条数、`scope: all|own`，不含任何日志正文），写审计失败返回 503 `admin_db_unavailable` 并拒绝导出。

**脱敏与截断复用**：读路径只读 `chat_turn_logs` 已落库内容，经 `logs.py:204` 的 `_row_to_turn` 输出，不新增明文来源、不重写已脱敏字段；`tool_calls`/`diagnostics` 以 JSON 数组原样输出，截断标记（`truncated`/`__truncated__`/「已截断」）保留，存储 JSON 损坏时沿用现有回退空数组，保证导出文件始终可解析。查询条件全部参数化绑定；筛选与分页在 SQL 层（`WHERE` + `COUNT` + `ORDER BY` + `LIMIT/OFFSET`）完成，新增 `query_turns`/`list_conversations` 复用 `_row_to_turn`，`list_turns` 与 `conversation_messages`（`:263`）保持给会话还原与既有调用。

### 页面

- 入口与权限：`src/App.tsx` 新增 `/chat-logs` 路由并包 `RequireAction action="chat.use"`；`src/components/app/AppSidebar.tsx`「观测与系统」组新增「对话日志」入口（`action: "chat.use"`，排在「用量事件」后）；`src/components/app/AppShell.tsx` 的 `titles` 增加 `/chat-logs: "对话日志"`。开发新页 `src/pages/ChatLogs.tsx` 与取数/下载模块 `src/lib/chatLogs.ts`。
- 标题「对话日志」+ 说明（平台管理员可查全量，其他账号仅本人；日志已脱敏）；右侧主操作「导出」（唯一 `default` 按钮，导出中禁用并保留宽度）、「重置筛选」与「刷新」（`outline`）。筛选区为 `glass` 卡片、与表格同区，沿用 `UsageEvents.tsx` 的筛选条与 `Changes.tsx` 的筛选胶囊样式：会话编号（等宽输入框，精确）、账号（仅 `permissions.role === "platform_admin"` 显示，选项来自既有 `GET /api/auth/accounts` 的 `listAccounts()`，平台管理员具备 `account.read`）、时间范围（起/止 `DateTimePicker`，可清空，输出 RFC 3339 UTC）、状态（全部 / 正常 / 错误 / 已取消）。1280px 下 `flex-wrap` 换行，不横向溢出。
- 会话表（`Table`，行高 44，列宽固定）：会话编号（等宽）、账号（平台管理员显示登录名/显示名，其他显示「本人」）、轮次数、时间范围（`tabular-nums`，统一时间格式）、模型（等宽）、状态摘要（文字 + 图标/圆点，不只靠颜色；正常用 `--ok`、错误用 `--destructive`、已取消用 `--warn`/弱化令牌）、展开按钮（`ChevronRight`/`ChevronDown`，照 `Changes.tsx` 展开行）。分页用 `TablePagination`（每页 10/20/50）。
- 按会话展开：展开后按当前筛选条件循环请求 `/api/chat/logs?conversation_id=…` 直到取完 `total`，按 `ts, id` 升序完整展示每轮的时间、用户消息、模型回答、模型、状态（错误/取消有文字）；再展开任意一轮显示完整用户消息、脱敏工具调用（名称、入参、结果；截断项原样展示并标明已截断）、诊断列表、错误信息；只读展示，等宽/`overflow-wrap:anywhere`，长内容在块内换行，不撑破 1280px。
- 导出：按当前筛选条件请求 `/api/chat/logs/export`，以 `fetch` 取回 blob 后用 `URL.createObjectURL` 触发下载（无既有下载惯例，封装在 `lib/chatLogs.ts`）；导出当前筛选命中的全部轮次而非仅当前页，导出前在页面标明范围；401 派发既有 `agw:unauthorized`，403 显示无权限原因，422 显示后端提示并保留筛选；不写入 `localStorage`/`sessionStorage`。
- 状态与规范：加载/空（「没有符合条件的对话日志」）/错误（带重试）/无权限四态走 `TableState`；只用 `src/index.css` 令牌与 `components/ui/*`，不新增 `text-[Npx]`、任意颜色/圆角；时间用既有格式化助手，空值「—」，编号等宽；焦点环、Esc/Enter 沿用既有组件；1280×900 无横向滚动与表头截断。

### 双线操作设计检查

本故事不新增 ChatUI 查询路径。理由：对话日志含用户消息、模型回答、工具调用入参与结果等审计原文，按账号/会话浏览与导出属于受控的合规审计操作，不适合再由模型在 ChatUI 中转述、拼接或生成导出，会引入二次暴露面与泄露风险；故事「双线说明」「不做什么」已明确不需要对话线且不把日志正文或导出交给模型。两条线共用同一份 `chat_turn_logs` 数据、同一写入期脱敏与截断（`record_turn`）、同一 `chat.use` 权限与账号可见性规则；既有 ChatUI 对话与 `/api/chat` 落库行为不变；不向 `server/chat/tools.py` 或 `READ_TOOL_ACTIONS` 新增日志查询/导出工具。页面是完整入口，对话线不可用时查看、筛选、导出不受影响。

### 数据结构、对外协议、边界

不改库表、不加列/索引、不做迁移（`store.py` 的 `chat_turn_logs` 结构与 `SCHEMA_VERSION=15` 不变）；只读 `chat_turn_logs`，唯一新增写入是既有 `admin_auth_events` 的导出审计行。对外协议：新增 2 个管理面 GET 端点、扩展 1 个既有 GET 端点（可选参数与 `total` 向后兼容）、新增导出附件响应、错误码 `export_too_large`（422）与事件名 `chat_logs_exported`；网关数据面、ChatUI SSE、环境变量、日志字段不变。不改对话生成/流式/停止/错误收尾（`routes.py` POST `/api/chat` 的 `finally` 落库不动），不改脱敏与保留期规则、不新增「不记录正文」开关、不改保留期清理，不做写/删除/改日志。与 #230：共用后端日志数据与 `conversation_messages` 读取，本故事只补管理面查看/筛选/导出，不改 `/api/chat/conversation/{id}` 历史还原/续聊行为。

## 取舍

- 权限沿用 `chat.use`，不新增动作、也不用 `audit.read`：`audit.read` 对运维/成本管理员是部分类别、组织管理员有本组织范围，与「平台管理员全量、其他内部账号仅本人」不一致；新增动作要改矩阵、权限页与权限脚本。`chat.use` 已是现有 `/api/chat/logs` 的门禁与可见性口径，页面、接口、导出统一；代价是将来若要拆分「查日志」与「用 ChatUI」需矩阵迁移。
- 导出用 JSON 附件而非 CSV：现有管理面无导出惯例；日志含嵌套工具调用与诊断数组及多行文本，JSON 保留结构、与接口字段一一对应、截断后仍可解析；CSV 需扁平化与转义多行，且有表格公式注入风险。
- 导出流式输出 + 10000 条上限并失败关闭：控制内存与响应时长，不做静默截断，保证「导出与筛选一致」；大范围全量导出需按时间分批。导出记审计、列表不记：批量带出敏感内容需留痕，逐次查看会淹没认证审计。
- 筛选在 SQL 层完成而非应用层：否则 `total`、会话汇总与导出一致性无法保证；沿用现有 `(conversation_id, id)` 索引，不为 `ts`/`status`/`account_id` 加索引（不改库结构与迁移，内网规模可接受）。不新增模型筛选（AC 未要求）与批删/清理（属保留期议题）。

## 对钱、权限、数据结构、对外协议的影响

- 钱：无（不涉计价、计费、额度、订阅）。
- 权限：不新增/不改权限动作与矩阵，沿用 `chat.use`；非平台管理员强制本人、越权 403；导出写 `admin_auth_events` 审计；不新增二次认证（既有二次认证绑定变更计划写操作，导出为只读且已脱敏，由会话、权限、可见性与审计覆盖）。
- 数据结构：不改库表、列、索引与迁移；只读 `chat_turn_logs`，新增导出审计行写既有 `admin_auth_events`。
- 对外协议：见上文接口与错误码；既有管理面接口、ChatUI、网关协议不变。

## 回滚

撤回管理面代码提交并发布上一版：页面、路由、侧栏入口与两个新端点消失，`/api/chat/logs` 恢复原参数与响应；无库结构变更和迁移，`chat_turn_logs` 与既有对话落库不受影响；已写入的 `chat_logs_exported` 审计事件留在 `admin_auth_events` 中，无害。

## 验证映射

| 验收条件 | 验证方式与可观察行为 |
| --- | --- |
| AC-1 | 测试环境预置含多轮、工具调用与结果、诊断、错误与取消状态的会话日志；打开「对话日志」页面按会话编号筛选，展开会话与任意一轮：页面按轮次显示时间、用户消息、脱敏后的工具调用入参与结果、模型回答、诊断、模型与状态（错误/取消有文字标识），展开轮次可见该轮工具调用与诊断；页面与接口返回中无密钥、密码、令牌明文 |
| AC-2 | 多账号、多会话、多状态日志下，平台管理员按会话编号、账号、时间范围、状态筛选，结果只含命中轮次；展开会话按 `ts, id` 升序完整展示全部命中轮次；点击导出下载 JSON，与筛选命中轮次逐条一致（字段、脱敏、截断标记一致，不受页面分页限制）；非平台管理员带他人账号筛选或导出返回 403 且响应/导出文件无他人数据；超上限筛选导出返回 422 且不生成文件；导出后 `admin_auth_events` 出现含筛选与条数、无正文的 `chat_logs_exported` 记录 |
| AC-3 | 用平台管理员与普通内部账号分别登录：平台管理员可见/导出全部账号日志，普通内部账号只可见/导出本人日志且页面无账号筛选；消息、工具结果、回答、诊断、错误中放入的测试用密钥/密码/令牌样式字符串在页面、接口与导出中均无明文命中；超大工具结果与诊断仍按既有截断规则保存并带截断标记，导出 JSON 可解析、页面展开不报错 |

## 人话讲解

**一句话**：给管理面补一个「对话日志」页面，能按会话翻看每轮已经脱敏的对话记录、筛选并导出成 JSON 文件，权限沿用现有对话权限：平台管理员看全部，其他人只看自己。

**打个比方**：对话日志像小区门口的访客登记簿，以前簿子只能从仓库窗口手翻（调接口或查库）。现在前台摆了一张检索台：可以按会话号、账号、时间段、结果把那几页翻出来，按会话一页页摊开看，还能复印一份带走的副本；登记簿本身早就把身份证号、密码涂黑了，检索台只是照原样摊开，不会重新抄写或让机器人助手复述。

**具体怎么改**：后端在现有 `/api/chat/logs` 上加时间、状态、分页参数，并加「按会话汇总」和「导出 JSON」两个只读接口；三者用同一套筛选和可见性判断，非平台管理员传别人账号直接拒绝，不返回数据。页面放在侧栏「观测与系统」下，筛选区和会话表同屏，点会话展开看每轮，再点一轮看工具调用、诊断和错误；导出对应当前筛选的全部轮次，超过 10000 条先提示缩小范围，不偷偷截断；每次导出记一条审计（谁、什么条件、导了多少条，不记内容）。写入时的脱敏和截断规则完全不动，日志表结构与保留期规则也不动，不提供任何修改、删除或让模型查日志的入口。

**容易混淆的地方**：页面不会重新脱敏或加工数据，只展示落库时已脱敏和截断的结果；筛选在数据库里做，所以页面总数、展开顺序和导出内容一致；导出不是只导当前页；普通账号看不到账号筛选，也不是只限制页面——接口和导出同样强制本人；对话助手（ChatUI）不新增查日志或导出的能力，避免把审计原文再交给模型转述。

**总结**：只加只读查看、筛选、按会话展开和 JSON 导出，权限与脱敏沿用现有规则，不动库表、对话流程和保留期。

## 检索证据

- gh | `gh issue view 118 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body,comments` | GitHub Issues | 被审正文 SHA-256 `061b413e57c767b158748be13a7be28bbc144fff46e1acd0ec92a7704a7d391e`（原正文按同法哈希），`updated_at` 2026-12-30T03:34:58Z 后无正文编辑；设计文档链接栏为「（设计阶段补充）」；AC-1~AC-3 与双线说明如上 | 2026-12-30
- 读文件 | `aigateway-admin/server/chat/logs.py:20-277` | 仓库管理面后端 | `MAX_FIELD_CHARS=8000`；`redact_text`/`redact_value`、`record_turn`、`_bounded_tool_calls`、`_bounded_diagnostics`、`_row_to_turn`、`list_turns`、`conversation_messages`；存储已脱敏/截断，读路径可复用行映射 | 2026-12-30
- 读文件 | `aigateway-admin/server/auth/store.py:36`、`:456-470`、`:1195-1208`、`:2323-2378` | 仓库管理面后端 | `SCHEMA_VERSION=15`；`chat_turn_logs` 表与 `(conversation_id, id)` 索引；`admin_auth_events` 表与 `record_auth_event`/`list_auth_events` | 2026-12-30
- 读文件 | `aigateway-admin/server/chat/routes.py:183-197`、`:651-725` | 仓库管理面后端 | `_forbid`、`_is_platform_admin`；`GET /api/chat/logs` 按 `chat.use` 鉴权、非平台管理员仅本人、传他人 `account_id` 403，返回 `{"turns", "redacted"}`；POST `/api/chat` 的 `finally` 落库 | 2026-12-30
- 读文件 | `aigateway-admin/server/auth/permissions.py:38-113`、`:135-160`、`:537-540`；`aigateway-admin/server/main.py` `enforce_password_change` | 仓库管理面后端 | `chat.use` 对 platform_admin/ops/cost_admin/internal_readonly 允许、其余禁止；`audit.read` 对 ops/cost_admin 为部分类别、对 org_admin 为本组织相关；路由未登记动作默认 403 | 2026-12-30
- 读文件 | `aigateway-admin/server/core/timeutil.py:15-45`；`aigateway-admin/server/auth/routes.py:427-447`、`:1282-1316` | 仓库管理面后端 | `normalize_rfc3339_utc` 归一化带时区秒级 RFC 3339；`GET /api/auth/accounts` 需 `account.read`；`/api/auth/events` 按 `audit.read` 返回事件 | 2026-12-30
- 读文件 | `aigateway-admin/src/App.tsx`、`src/components/app/AppSidebar.tsx:42-120`、`AppShell.tsx:13-45`、`src/pages/Changes.tsx`、`src/pages/UsageEvents.tsx`、`src/pages/DeniedRequests.tsx`、`src/components/app/TableState.tsx`、`TablePagination.tsx`、`src/components/ui/date-time-picker.tsx:26`、`src/lib/accounts.ts`、`src/lib/permissions.ts` | 仓库管理面前端 | 路由 `RequireAction`、侧栏分组按 `action` 过滤、面包屑 `titles`；筛选条/胶囊/展开行/四态/分页/`DateTimePicker` 与 `listAccounts` 均可复用 | 2026-12-30
- rg | `rg 'text/csv|Content-Disposition|attachment|导出|download|Blob' aigateway-admin/server aigateway-admin/src -g '*.{py,ts,tsx}'` | 仓库管理面 | 管理面无既有文件导出/下载实现或格式惯例，导出需新建附件下载链路 | 2026-12-30
- rg | `rg 'reauth|二次认证|chat/logs' aigateway-admin/server aigateway-admin/src -g '*.{py,ts,tsx}'` | 仓库管理面 | 二次认证供写操作变更计划绑定使用；`/api/chat/logs` 当前无前端调用，仅校验脚本与单测调用 | 2026-12-30
- 读文件 | `aigateway-admin/tests/backend/test_chat_logs.py`、`test_chat_api.py`、`test_permissions.py:347-348` | 仓库管理面测试 | 既有断言覆盖脱敏、截断 JSON 合法、按账号可见与 `classify_route("GET","/api/chat/logs") == ("action","chat.use")`，扩展须保持兼容 | 2026-12-30
- 参考实现 | 主检出 `reference/litellm`、`reference/new-api`、`../cc-switch` | 本机参考克隆 | 未核对：本议题只做管理面只读查询、导出与页面，不涉及数据面、协议转换或参考实现移植，未引用或复制 | 2026-12-30
- 外部库 | 无新增或升级外部库；未调用外部文档 | — | 只使用仓库现有 Python FastAPI、SQLite、React 与 shadcn/ui 组件 | 2026-12-30
