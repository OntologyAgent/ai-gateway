# 183 余额历史与趋势对话线补齐

- 关联议题：#183（需求，v0.3.0 批次 3）
- 适用规范：[admin-python.md](../conventions/admin-python.md)、[clean-code.md](../conventions/clean-code.md)
- 预期偏离：无。本议题新增的历史查询工具只读与 A2UI 展示；不改页面、网关、库结构与权限矩阵；既有 `list_provider_balances` 的行为以已审 #191 设计为准（查询时按规则自动刷新过期支持类接入方并新增 `refresh` 摘要）。

## 背景与约束

页面与接口线已经实现：管理库 v13 有 `provider_balance_snapshots` 表（`aigateway-admin/server/core/v13_schema.py:10-27`），真实上游成功与失败结果按白名单写入（`server/system/provider_balance.py:447`、`:478`、`:528`；`server/system/balance_history.py:240`），保留 90 天、单接入方最多 2000 条（`balance_history.py:18-19`、`:211`）；`GET /api/providers/{provider_id}/balance/history`（`server/system/inventory_routes.py:184`）经 `provider_balance.history`（`:845`）与 `balance_history.query_history`（`:420`）按 UTC 闭区间返回 7/30/90 天快照与趋势，页面 `ProviderBalanceHistory.tsx:81` 嵌入接入方详情（`ProviderBalanceSummaryPanel.tsx:646`、`ProviderDetail.tsx:378`）；权限动作 `provider_balance.read` 已覆盖路由与矩阵（`server/auth/permissions.py:73`、`:115`、`:490`）。

缺口只在 AC-3：对话只读工具只有 `list_provider_balances`（`server/chat/tools.py:1202`、`:2595`；`server/chat/a2ui.py:1511`；`permissions.py:261`），只返回最新快照，没有 7/30/90 天历史与趋势查询。`list_provider_balances` 按已审 #191 口径在查询时对缺失或超过 5 分钟的支持类接入方按页面同规则分块 `query_balances(refresh=false)` 自动刷新、全部成功后重读，结果新增 `refresh` 摘要，声明改为“查询时按规则自动刷新”；它不再声称只读、零上游或无副作用，本议题不修改其行为与字段。

约束：本议题新增的 `list_provider_balance_history` 只读，不调上游、不刷新、不写快照（本议题自身聚合不额外调用网关）；不新开 HTTP 接口，不改页面与权限矩阵，不改数据结构；不返回密钥、上游地址或原文；与页面共用 `provider_balance.read` 和同一查询函数，不复制校验与趋势聚合。

## 方案

### 页面与接口线（AC-1、AC-2，现状）

写入只发生在拿到真实上游结果时：成功按白名单规范化，失败只记 `status=error` 与 `error_code`、payload 为空对象，不伪造余额；缓存命中、unsupported 与不可记录错误不写。查询走 `provider_balance.history`：校验接入方与 `range`/`limit`，调用 `query_history` 按 `[now - 天数, now]` 要求时间戳闭区间过滤，倒序返回快照，`build_trend` 按 `(currency, type)` 与 `pool.id` 升序聚合且跳过失败快照。页面接入方详情按 7/30/90 天页签展示，无权限不渲染也不发请求。AC-1、AC-2 无需改产品代码，交测试与验收证据补齐；本轮只补 AC-3。

### 对话线（AC-3）

- **新增只读工具 `list_provider_balance_history`**，在 `READ_TOOLS` 声明，`READ_TOOL_ACTIONS` 映射到既有动作 `provider_balance.read`，不新增动作。入参：`provider_id` 必填；`range` 可选 `7d` / `30d` / `90d`，默认 `30d`；`limit` 可选整数 1–500，默认 200（与页面接口默认一致，同范围同参数结果逐项可比）；非法类型或越界按接口同口径拒绝，不做静默转换。
- **处理复用页面读函数**：取 `main.REGISTRY_DB` 与 `main.ADMIN_DB`，调用 `provider_balance.history(provider_id, range, limit, registry_db=..., admin_db=...)`，不传网关参数、不联网（与按 #191 口径会触发上游自动刷新的 `list_provider_balances` 不同，本工具不触发上游刷新）。成功返回 `ok: true` 加接口同名字段 `provider_id` / `range` / `from` / `to` / `sampled_at` / `retention` / `snapshots` / `trend` / `truncated`，字段值沿用接口投影，不二次裁剪、不重算；`trend` 排在 `snapshots` 前，避免工具结果回传模型时的 4000 字符截断先丢掉趋势。失败用 `provider_balance.ERROR_TEXT` 映射中文 `error`（接入方不存在、参数不合法、快照表未就绪等），错误码与接口一致；范围内无快照返回 `ok: true` 与空列表。返回内容由既有白名单投影，不含密钥、上游地址与原文。
- **权限、范围与只读**：工具声明由 `_tool_schemas(role)` 按动作裁剪，`run_tool` 与 `_reply` 在执行前用同一动作集合复判（`server/chat/routes.py:202`、`:336`、`:406`）；无权限角色看不到工具，直接调用返回无权限且不触达数据。余额数据是全局配置、不按组织裁剪，与页面一致。本工具不写库、不写业务审计、不调上游；对话轮次日志沿用 `server/chat/logs.py` 的递归脱敏。
- **A2UI**：`blocks_for_tool` 新增分支，输出一段文本摘要（接入方、范围、起止时间、成功/失败条数、是否截断、保留策略）、快照表（抓取时间、状态、余额、套餐额度、错误）与趋势表（序列、时间、剩余与总额或已用与上限）。失败快照只显示状态与错误文本，不显示伪造余额；空范围给空表提示。只用既有 `Text` / `Table` 组件与行数上限，不新增组件，不用条形图做跨币种或跨单位换算。
- **清单同步**：`/api/chat/info` 与工具声明多 1 个只读工具；工具计数与各角色可见清单按合并后全集核对，不写死具体数字；同步更新对话工具清单说明与角色检查脚本中的工具列表与数量断言。

## 取舍

- **新增独立工具，不扩展 `list_provider_balances`**：历史查询与最新快照是不同读端点、不同入参与返回形状；独立工具与页面 `/balance/history` 一一对应，不与 #191 的最新快照自动刷新、#187 的 overview/attentions、#182 的 `quota_windows` 叠加冲突。`list_provider_balances` 的行为与字段以 #191 为准（查询时按规则自动刷新过期支持类接入方、新增 `refresh` 摘要，不再声称只读/零上游/无副作用）；本议题不修改它。代价是工具数加 1、清单断言按合并后全集同步。
- **复用 `provider_balance.history`，不在对话层重写查询**：两线共用校验、时间窗口、错误码、失败投影与趋势聚合，天然逐项一致；对话层只做参数解析、错误文案映射与展示。代价是返回结构跟随接口，因此把 `trend` 放前以适配模型截断。
- **不新增权限动作、不放开组织范围**：两线都只认 `provider_balance.read`；沿用现有矩阵即可满足 AC-3 权限一致，组织角色仍不能看余额历史，与页面一致。
- **趋势用表格不用图表**：余额是各币种字符串，额度单位有百分比与计数，条形图归一会误导或编造换算；表格直显接口数值，与页面文字口径一致。

## 对钱、权限、数据结构、对外协议的影响

- **钱**：无。只读，不改计价、计费、额度、快照写入与保留策略。
- **权限**：无新增或修改动作，矩阵不变；新工具挂既有 `provider_balance.read`，裁剪与执行前复判沿用；有权限的四个内部角色可见清单多 1 项，其他角色不变。
- **数据结构**：无。不建表、不迁移、不写库；只读管理库 v13 快照表与登记库。
- **对外协议**：无 HTTP 路由变更；`/api/chat/info` 工具清单多 1 项，新增对话工具声明（入参与返回字段如上）；A2UI 只增加既有组件的文本与表格，SSE 信封不变；`list_provider_balances` 按 #191 口径变更（查询时按规则自动刷新并新增 `refresh` 摘要），本议题不改它的字段与行为；`GET /api/providers/{id}/balance/history` 的行为、字段与错误码不变；不改环境变量与日志字段。

## 回滚

改动只在管理面后端对话工具声明与处理、权限映射一行、A2UI 分支及文档与检查清单。撤销本次提交即恢复原工具清单与展示；不产生新数据，无库结构或迁移需要回滚；页面、接口与历史快照不受影响，已有对话日志按原机制保留；`list_provider_balances` 的自动刷新变更归 #191，不在本议题回滚范围。

## 验证映射

验证方式与测试名由测试工程师在测试方案中确定；下表只写落点与可观察行为。

| 验收条件 | 落点 | 验证方式 |
| --- | --- | --- |
| AC-1 | 现有页面与历史接口 + 新增对话工具 | 用测试数据构造多时间成功/失败快照：接入方详情页切换 7/30/90 天，对照历史接口同 range 返回；ChatUI 查询同一接入方与范围，核对快照顺序、状态、余额项与额度窗口、趋势与页面及接口逐项一致；页面与接口用现有回归脚本留证。 |
| AC-2 | 现有窗口/留痕/权限 + 新工具权限 | 构造恰在 7/30/90 天边界内外快照、失败查询与无权限账号：越界快照不计入、失败快照只显示状态与错误码且不进趋势；无权限角色页面被拒（`provider_balance.read`）、对话工具不可见且直接调用被拒；查询前后推理、路由与最新快照不变。 |
| AC-3 | 对话工具、A2UI、权限映射与工具清单 | ChatUI 按 7/30/90 天查询并与页面、接口对照快照序列、成功/失败状态与趋势摘要；覆盖越界、失败、无权限与只读；A2UI 摘要、快照表、趋势表渲染正确；核对有权限角色可见新工具、其他角色不可见、越权调用被拒；既有 `list_provider_balances` 按 #191 口径回归（自动刷新与 `refresh` 摘要），历史接口行为不变。 |

## 人话讲解

**一句话**：让管理面对话也能查指定接入方 7/30/90 天的余额历史与趋势，结果和接入方详情页、接口一样。

**打个比方**：接入方详情页的「历史趋势」是一本只读账本，记录每次真查上游余额的成功或失败；以前对话里只拿得到账本最新的一页，现在对话也能翻到 7/30/90 天这几章，用的是同一本账、同一把钥匙。

**具体怎么改**：对话新增一个只读查询，输入接入方、天数和条数，直接调用页面历史接口背后的同一个查询函数，返回同样的快照序列与趋势；面板显示一段摘要、快照表和趋势表。权限仍是原来的余额查询权限，有权限的四个内部角色能用，没权限的看不到也调不动；新增的历史查询本身只读，不会触发上游查询或写快照（查最新快照的工具按 #191 口径会自动刷新过期数据，那是另一条线）。

**容易混淆的地方**：对话线只补「查历史」，不新增「查最新」——最新快照已有工具，并按 #191 口径在查询时自动刷新过期支持类接入方、返回 `refresh` 摘要，本次不改它；失败查询会留状态和错误码，但余额是空的，不算进趋势；7/30/90 天按服务器当前时间往前推，落在边界上的快照算在范围内；余额是全局数据，不按组织过滤，和页面一致。

**总结**：页面与接口线已经满足 AC-1、AC-2，本轮只加一个复用既有查询与权限的只读对话工具和展示，不动钱、权限矩阵、数据结构，也不改页面和接口。

## 检索证据

- gh | `gh issue view 183 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body,comments` | GitHub Issue #183 | 正文（含单尾换行）SHA-256 `aac61b16569d5bd382aee162c76db75d7441f0c461a558342cf5abd6a21fbab7`；story-review 第 2 轮 PASS；双线说明要求补对话线历史趋势；设计文档链接栏占位 | 2026-12-31
- rg | `rg -n "provider_balance_snapshots|RANGE_DAYS|RETENTION_DAYS|def query_history|def build_trend|def record_snapshot" aigateway-admin/server/core/v13_schema.py aigateway-admin/server/system/balance_history.py` | 仓库管理面后端 | v13 快照表与唯一索引（`v13_schema.py:10-27`）；范围 7d/30d/90d 与保留 90 天/2000 条（`balance_history.py:18-22`）；写入（`:240`）、趋势（`:350`）、查询（`:420`） | 2026-12-31
- rg | `rg -n "def _record|def _run_query|def history|def latest_balances|NON_RECORDABLE_ERRORS" aigateway-admin/server/system/provider_balance.py` | 仓库管理面后端 | 仅在真实上游 ok/error 非缓存时写入（`:447`、`:478`、`:528`）；失败只存 error_code（`:545-560`）；`history`（`:845`）校验参数与接入方存在性；`latest_balances`（`:990`）只读管理库 | 2026-12-31
- rg | `rg -n "provider_balance_history|provider_balance.read|ProviderBalanceHistory|ProviderBalancePanel" aigateway-admin/server/system/inventory_routes.py aigateway-admin/server/auth/permissions.py aigateway-admin/src/components/app/ProviderBalanceHistory.tsx aigateway-admin/src/pages/ProviderDetail.tsx` | 仓库与管理面前端 | 历史路由（`inventory_routes.py:184`）；动作矩阵与路由分类（`permissions.py:73`、`:115`、`:490`）；历史组件（`ProviderBalanceHistory.tsx:81`）经摘要面板（`ProviderBalanceSummaryPanel.tsx:646`）嵌入详情（`ProviderDetail.tsx:378`） | 2026-12-31
- rg | `rg -n "list_provider_balances|READ_TOOL_ACTIONS|_tool_schemas|run_tool|blocks_for_tool" aigateway-admin/server/chat/tools.py aigateway-admin/server/chat/routes.py aigateway-admin/server/chat/a2ui.py aigateway-admin/server/auth/permissions.py` | 仓库管理面后端 | 现有余额工具返回最新快照（`tools.py:1202`、`:2595`；`a2ui.py:1511`；`permissions.py:261`）；按同批统一口径 #191 将改为查询时按规则自动刷新并新增 `refresh` 摘要；无历史工具；裁剪与执行前复判（`routes.py:202`、`:336`、`:406`）；工具结果回传模型截断 4000 字符（`routes.py:734`） | 2026-12-31
- rg | `rg -n "redact_value|_bounded_tool_calls" aigateway-admin/server/chat/logs.py` | 仓库管理面后端 | 工具调用与结果经 `redact_value` 递归脱敏后落对话日志（`logs.py:60-108`） | 2026-12-31
- rg | `rg -n "len\(chat_tools.READ_TOOLS\)|_tool_schemas\(\"platform_admin\"\)|internal_readonly" aigateway-admin/tests / aigateway-admin/scripts` | 仓库测试与检查脚本 | 现有断言读工具 54、平台管理员 133、内部只读 50；合并后按全集核对工具计数与角色清单，不写死具体数字 | 2026-12-31
- gh | `gh issue view 191 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body` | GitHub Issue #191 | 已设计，设计文档 `docs/design/191-balance-snapshot-auto-refresh.md`；同批统一口径：`list_provider_balances` 查询时对缺失或超过 5 分钟的支持类接入方按页面同规则分块 `query_balances(refresh=false)` 自动刷新、全部成功后重读、结果新增 `refresh` 摘要、声明改为“查询时按规则自动刷新” | 2026-12-31
- rg | `rg -n "range_filters|retention|error_snapshots|forbidden_roles|history" aigateway-admin/tests` | 仓库测试 | 已有窗口边界、保留清理、失败快照、趋势排除失败、权限拒绝与历史接口校验覆盖，可作 AC-1、AC-2 自动化回归证据 | 2026-12-31
- 读文件 | `docs/conventions/admin-python.md`、`docs/conventions/clean-code.md`、`docs/design/122-chat-read-tools-coverage.md`、`docs/design/242-chat-alerts-usage-events-query.md` | 仓库文档 | 只读工具复用页面读函数与字段白名单、挂既有动作、执行前复判；设计文档结构与双线检查先例 | 2026-12-31
- [references/README.md](../references/README.md) | 参考实现登记 | 本机参考克隆 | 本故事为管理面内部只读工具，不涉及数据面协议或外部库接口，未引用或复制参考实现代码 | 2026-12-31
