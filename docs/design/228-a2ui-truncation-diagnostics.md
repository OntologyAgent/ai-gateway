# 228 对话结果截断提示与 A2UI 诊断可追

- 关联议题：#228（需求，P1，v0.3.0；被审故事正文 SHA-256 `11ed03c4c71dee8e39f16e31dcbe950d6867530624e2fe3b4fe957088fba38b8`）
- 适用规范：[admin-python.md](../conventions/admin-python.md)、[frontend.md](../conventions/frontend.md)、[clean-code.md](../conventions/clean-code.md)
- 预期偏离：无

## 背景与约束

已有能力：`server/chat/a2ui.py:22-37` 定义组件目录、属性白名单与 `MAX_TABLE_ROWS=50`、`MAX_SERIES=12`；`sanitize_components`（`:68-109`）丢弃未知组件与越界属性、截断 rows/series 并标 `truncated`；`routes.py:614-623` 把 `blocks_for_tool` 的结果转成 A2UI SSE；前端 `A2uiTable` 读取 `truncated` 显示「已截断」（`A2uiSurface.tsx:109-150`），`A2uiBarChart` 不读取该标记（`:152-175`）；每轮 `turn["diagnostics"]` 随 `done` 事件返回（`routes.py:636`）并经 `chat_logs.record_turn` 落 `chat_turn_logs.diagnostics_json`（`routes.py:1031-1040`、`logs.py:86-108`），#118 的对话日志页已展示每轮诊断（`ChatLogs.tsx:206-220`）。

缺口：`create_surface`/`update_components` 只取 `sanitize_components` 的 `[0]`（`a2ui.py:45,56`），清洗诊断在真实路由链路被丢弃；`dataModel` 仍下发截断前全量 `blocks`（`routes.py:623`）；BarChart 截断无界面提示；ChatUI 未展示本轮诊断。

约束（AC-1、AC-2）：不改组件目录、属性白名单、50 行/12 系列上限与工具结果字段；不新增组件、页面、权限动作、库表或迁移；不改页面展示、权限与既有脱敏规则；诊断不含敏感原始数据；下发浏览器的组件与数据不再携带截断前全量数据；未知组件与越界属性仍不渲染。

## 方案

### 服务端：清洗诊断进入本轮诊断，截断后数据才下发（AC-2）

- 路由层只清洗一次：`routes.py:614-623` 拿到 `blocks, notes = blocks_for_tool(...)` 后，先调用 `chat_a2ui.sanitize_components(blocks)`，把 `notes` 与清洗诊断一起 `extend` 到 `turn["diagnostics"]`。后续 `components` 与 `update_data_model` 的 `blocks` 都用清洗后的结果构造，浏览器不再收到第 51 行、第 13 根等截断前数据。`create_surface`/`update_components` 保持现有信封形状与内部白名单兜底；清洗幂等，已清洗输入不会再产生诊断。`a2ui` 信封结构与事件类型不变，组件仍带已有属性 `truncated: true`。
- 诊断文案补位置与数量：沿用 `turn["diagnostics"]` 的字符串数组，不新增字段、事件或表结构。`sanitize_components` 的诊断带组件 id 与计数，例如「组件 t0-keys（Table）超过 50 行（共 63 行），已截断为 50 行」「组件 t0-keys（Table）的属性 onClick 不在目录属性表里，已丢弃」「组件 t0-x 的类型 Script 不在目录里，已丢弃」「组件 t0-x 缺 id，已丢弃」。组件 id、类型名与属性名做长度上限与去控制字符；文案不回显单元格值、工具入参、密钥、令牌或原始结果。保留「已截断」字样，对话日志页既有标记逻辑可识别。
- 不泄露敏感值：新诊断只由结构标识与计数生成；`done.diagnostics` 原样返回，落库时继续经 `logs.redact_value` 与 `_bounded_diagnostics`（`logs.py:20,60-74,183-201`）脱敏和限长。未知工具既有诊断「没有为工具 X 定义组件」保留。

### 前端：BarChart 截断提示、ChatUI 诊断展示（AC-1、AC-2）

- 条形图提示：`A2uiBarChart` 读取组件已有属性 `item.truncated`，在图表底部显示与 `A2uiTable` 相同样式的「已截断」文字（`text-caption`、`text-faint`，文字提示而非仅颜色，符合 `frontend.md` 状态不只靠颜色）。超过 12 根显示，恰好 12 根或更少不显示。不新增组件属性，不改目录/白名单，不在前端按数组长度推断截断（服务端已裁到上限，前端算不出原始超限，也不复制上限常量）。
- ChatUI 本轮诊断：`AgentPanel.tsx` 的 `Turn` 增加 `diagnostics: string[]`，在 `done` 事件保存 `event.data.diagnostics`；非空时在该轮回答下方用原生 `<details>` 显示「本轮诊断（N 条）」与诊断列表。沿用现有字号令牌，不改 ChatUI 外层布局、错误收尾或历史重放。
- 对话日志可追：`chat_turn_logs.diagnostics_json` 与 `GET /api/chat/logs` 结构不变，诊断进入后 #118 对话日志页自动显示；不修改该页面、接口、导出、脱敏与保留期。

### 双线操作设计检查

- 对话路径（ChatUI）：工具结果经服务端清洗后以 A2UI 表格/条形图呈现；超限显示「已截断」，诊断显示在本轮 ChatUI 并落入对话日志。
- 页面路径：同一数据仍可在既有页面查询，例如用量汇总（`/usage-summary`，FM-22）与虚拟 Key 列表（`/keys`，FM-18）；页面不渲染对话结果，不新增页面操作。本故事不改变页面展示与权限。
- 共用数据、权限与审计：对话只读工具与页面复用同一读模型与库（如 `tool_usage_summary` 调 `server.usage.summary.aggregate` 与用量页同源，`tool_list_keys` 读身份库）；工具按 `_tool_allowed` 与目标动作裁剪（`routes.py:179`），对话与日志均沿用 `chat.use`（`permissions.py:102,537-542`），日志沿用平台超管全量、其他账号仅本人的可见性（#118）；本故事不新增写操作或审计动作。确认理由：本故事只补 ChatUI 结果截断提示与诊断可追，页面路径既有不变，符合「双线说明」。

### 数据结构、对外协议与边界

- 库表/迁移：不改 `chat_turn_logs` 结构（`store.py:456-470`）与迁移，`diagnostics_json` 仍为字符串 JSON 数组，只增加条目内容。
- 对外协议：`POST /api/chat` SSE 事件类型与字段不变；`done.diagnostics` 仍为字符串数组，增加 A2UI 清洗诊断条目；A2UI 1.0 子集信封不变，仅 `components`/`dataModel` 内容限在 50 行/12 根内并带 `truncated` 标志；无新错误码、环境变量或日志字段；管理面页面接口与网关数据面不变。
- 前端 props：A2UI 组件属性不变；仅 `AgentPanel` 内部状态增加诊断列表。
- 相邻边界：#118 对话日志页只读复用，不改页面/接口/导出/脱敏/保留期；#230 会话续聊与上下文裁剪不涉及（A2UI 与诊断不进对话历史重放）；#233 错误收尾、并发与 DSML 不改，本设计只处理成功查询结果链路。

## 取舍

- 诊断复用 `turn["diagnostics"]` 与 `diagnostics_json`，不新增结构化字段或表：零库表与接口迁移，现有对话日志页即可展示与标记「已截断」；代价是诊断仍为面向人的字符串，机器解析弱，本故事只需要可查与定位。
- 截断由服务端 `truncated` 标志携带，前端不计算：服务端清洗时知道原长度并裁剪，下发的数据已在上限内；复用已白名单属性，不改组件目录；代价是界面不显示原始数量与上限，数量写在诊断中。
- 路由层清洗一次并用清洗后 `blocks` 同时构造 `components` 与 `dataModel`，不保留原 `dataModel` 全量：避免全量数据继续下发浏览器；信封构造函数保留白名单兜底，清洗幂等，代价是一次轻量重复校验。
- 诊断补组件 id 与数量：能定位是哪个组件/属性/上限；只含结构标识与计数，不含值。代价是文案略长，受既有日志长度上限约束。

## 对钱、权限、数据结构、对外协议的影响

- 钱：无，不涉计价、计费、额度与订阅。
- 权限：无新增或修改动作；对话与日志沿用 `chat.use` 与现有工具动作裁剪；诊断只回到发起本轮的账号，并进入其可见的对话日志（平台超管全量、其他账号仅本人），可见范围不扩大。
- 数据结构：无库表、列、索引或迁移变化；`chat_turn_logs.diagnostics_json` 内容增加，沿用现有脱敏与长度截断。
- 对外协议：SSE `done.diagnostics` 条目增加；A2UI `a2ui` 信封的 `components`/`dataModel` 不再含截断前全量数据；事件与字段结构不变。

## 回滚

撤回管理面提交并发布上一版即可：SSE 诊断不再带 A2UI 条目，`dataModel` 恢复原样，BarChart 截断提示与 ChatUI 诊断折叠消失；无库表迁移或数据改写，已写入日志保留无害；无部署顺序要求。

## 验证映射

| 验收条件 | 验证方式与可观察行为 |
| --- | --- |
| AC-1 | 用可控工具结果/模型响应在 ChatUI 触发 51 行表格与 13 系列条形图：表格只显示前 50 行、条形图只显示前 12 根，两处均出现「已截断」文字；恰好 50 行/12 系列及更小结果不出现提示；浏览器收到的 `a2ui` 事件中 `components` 与 `dataModel` 均不含第 51 行/第 13 根；到页面线核对同一数据：用量汇总（`/usage-summary`，FM-22）与虚拟 Key 列表（`/keys`，FM-18）仍可查询完整数据，展示与权限不变。证据形式：ChatUI 截图/文本、`a2ui` 事件载荷记录、页面截图（页面线可用 `verify-app --feature FM-22` / `FM-18`）。 |
| AC-2 | 用可控结果触发未知组件、越界属性、超 50 行与超 12 系列：ChatUI 本轮回答下「本轮诊断」列出原因、组件 id 与数量；同一轮 `done.diagnostics` 与对话日志页（`/chat-logs` 展开轮次的诊断区）或 `GET /api/chat/logs` 返回包含相同条目，且无原始单元格值、工具入参与哨兵密钥明文；未知组件与越界属性不出现在渲染结果；日志仍按 `chat.use` 与账号可见性查询。证据形式：ChatUI 截图/文本、SSE `done` 返回、对话日志页截图与日志记录；feature-map 暂无 ChatUI/对话日志编号，人工步骤按页面路径与接口执行并留存证据。 |

## 人话讲解

**一句话**：对话里表格和图表显示不下时，界面会说「已截断」；被丢掉的组件属性和截断原因会写进本轮诊断与对话日志，运维查得到，也不会把敏感原始数据写进去。

**打个比方**：以前窗口贴了张告示「超过 50 行的不显示」，但只在表格窗口贴，图表窗口没贴；后厨把「这道菜属性不合法，扔了」的小纸条塞进了抽屉，前台永远看不到。现在图表窗口也贴同样的告示，后厨的小纸条直接摆到前台并收进登记簿，纸条上只写哪道菜、什么原因、扔了多少，不抄客人信息。

**具体怎么改**：服务端在把工具结果转成面板前先统一过白名单清洗，把清洗时产生的诊断（未知组件、越界属性、超行数/根数及数量）记到本轮诊断；组件和数据模型都只用清洗后的内容，浏览器不再收到被截掉的多余行与数据。前端条形图像表格一样读取 `truncated` 标志显示「已截断」；ChatUI 在该轮回答下折叠显示本轮诊断；对话日志页照旧展示落库诊断。页面线和权限不动。

**容易混淆的地方**：不是在浏览器里数行数判断截断，服务端裁完后前端已经看不出原始超限；不新增 A2UI 属性或组件目录；诊断里不会出现单元格内容、工具参数或密钥明文；不是把所有工具原始结果塞进诊断。

**总结**：补齐条形图截断提示、把清洗诊断接进现有对话诊断与日志链路、只下发截断后的数据，页面路径与权限保持不变。

## 检索证据

- gh | `gh issue view 228 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body,comments` | GitHub Issue #228、评论与标签 | 被审故事正文按 JSON 原始 body 计算 SHA-256 `11ed03c4c71dee8e39f16e31dcbe950d6867530624e2fe3b4fe957088fba38b8`，与 story-review PASS 一致；`设计文档链接` 为「（设计阶段补充）」；盘点评论 8208677909 列明三处缺口 | 2026-12-30
- 读文件 | `aigateway-admin/server/chat/a2ui.py:22-109,145,1487-1490` | 仓库管理面后端 | `COMPONENTS`/`ALLOWED_PROPS`、`MAX_TABLE_ROWS=50`、`MAX_SERIES=12`；`sanitize_components` 丢弃未知组件/越界属性并截断且标 `truncated`；`create_surface`/`update_components` 只取清洗结果 `[0]` 丢弃诊断 | 2026-12-30
- 读文件 | `aigateway-admin/server/chat/routes.py:501-636,1005-1040` | 仓库管理面后端 | `turn["diagnostics"]` 汇总 `blocks_for_tool` 的 notes、随 `done` 返回并 `record_turn` 落库；`update_data_model` 用未清洗 `blocks`；`create_surface`/`update_components` 丢弃清洗诊断 | 2026-12-30
- 读文件 | `aigateway-admin/server/chat/logs.py:20,48-74,86-108,183-201`；`aigateway-admin/server/auth/store.py:456-470` | 仓库管理面后端 | `chat_turn_logs.diagnostics_json` 字段与 `record_turn` 的 `redact_value`、`_bounded_diagnostics` 脱敏/限长；无新字段需求 | 2026-12-30
- 读文件 | `aigateway-admin/src/components/app/a2ui/A2uiSurface.tsx:109-175`；`aigateway-admin/src/lib/a2ui.ts:1-69` | 仓库管理面前端 | `A2uiTable` 已按 `item.truncated` 显示「已截断」；`A2uiBarChart` 未读取；前端只合并 A2UI 信封，不读 dataModel 内容 | 2026-12-30
- 读文件 | `aigateway-admin/src/components/app/AgentPanel.tsx:27-31,100-125,240-265`；`aigateway-admin/src/pages/ChatLogs.tsx:206-220` | 仓库管理面前端 | ChatUI 的 `Turn` 未保存 `done.diagnostics`；#118 对话日志页已有每轮诊断展示并对「已截断」加文字标记 | 2026-12-30
- 读文件 | `aigateway-admin/server/chat/tools.py:1392-1495`；`aigateway-admin/server/auth/permissions.py:102,537-542` | 仓库管理面后端 | 读工具与页面复用读模型/库（`usage_summary` 调 `server.usage.summary.aggregate`）；对话与日志路由统一挂 `chat.use` | 2026-12-30
- rg | `rg -n "sanitize_components\|blocks_for_tool\|create_surface\|diagnostics" aigateway-admin/server aigateway-admin/src aigateway-admin/tests` | 仓库管理面 | 证实现有单测只覆盖 `sanitize_components` 纯函数与工具结果映射，未覆盖路由链路的清洗诊断进入 `done.diagnostics`/日志 | 2026-12-30
- git | `git log --oneline -- aigateway-admin/server/chat/a2ui.py aigateway-admin/src/components/app/a2ui/A2uiSurface.tsx` | 仓库历史 | A2UI 子集与截断逻辑由 `52426daa`/`c4906d10` 等引入，未见后续诊断透传与图表提示修复提交 | 2026-12-30
- 参考实现 | 主检出 `reference/litellm`、`reference/new-api`、`../cc-switch` | 本机参考克隆 | 未核对：本故事只改管理面内部 A2UI 清洗诊断与前端组件渲染，不涉及数据面、协议转换或参考实现移植，未引用或复制 | 2026-12-30
- 外部库 | 无新增或升级外部库；未调用外部文档 | — | 只使用仓库现有 Python FastAPI、React 与 shadcn/ui 组件 | 2026-12-30
