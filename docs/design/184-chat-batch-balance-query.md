# 184 对话批量查询接入方余额

- 关联议题：#184（需求，P2，v0.3.0）
- 适用规范：[admin-python.md](../conventions/admin-python.md)、[frontend.md](../conventions/frontend.md)、[clean-code.md](../conventions/clean-code.md)
- 预期偏离：无。不改数据面、权限矩阵、库结构与计费链路。

## 背景与约束

被审故事正文 SHA-256 `cfbc929ab850412519644f847bfce40191264b65b8e280d095d944a206e95d0c`（与 story-review PASS 一致）。验收条件(Acceptance Criteria, AC)中 AC-1 走页面线，AC-2 补对话线。

页面线已有「查询全部余额」按钮与批量对话框（`aigateway-admin/src/pages/Providers.tsx:190-196`、`:410`；`aigateway-admin/src/components/app/ProviderBalanceBatchDialog.tsx:24-31`、`:89-124`、`:166-231`）。对话框经 `POST /api/providers/balances/query`（`aigateway-admin/server/system/inventory_routes.py:158-180`）调用 `provider_balance.query_balances`（`aigateway-admin/server/system/provider_balance.py:698-840`）：不支持的接入方直接生成项、不调网关；支持的最多 4 个并发、单项超时 20 秒；逐项返回白名单字段与汇总 `total/ok/unsupported/error`；每个真实上游成功或失败各写一条快照；权限动作 `provider_balance.read`（`aigateway-admin/server/auth/permissions.py:488-491`），四个内部只读角色可用，其余 403（`aigateway-admin/tests/backend/test_provider_balance.py:1046-1085`）。后端单测、前端纯函数单测与浏览器回归脚本已覆盖批量查询（`aigateway-admin/tests/backend/test_provider_balance.py:526-680`、`aigateway-admin/tests/frontend/providerBalance.test.mjs:414`、`aigateway-admin/scripts/check-provider-balance.mjs:1572-1680`）。

对照 AC 的差距：

1. AC-1 要求选择全部或子集接入方执行批量查询。批量对话框目前只查全部：组件已支持 `providerIds` 入参（`ProviderBalanceBatchDialog.tsx:24-31`、`:98-109`），页面调用没有传入（`Providers.tsx:410`），对话框内也没有接入方选择。失败项与不支持项没有逐项最近查询时间（响应顶层有 `queried_at`，成功项有 `fetched_at`，失败项没有）。
2. AC-2 要求对话线能发起批量余额查询或刷新并返回逐项结果与汇总。main 上对话只有 `list_provider_balances`（`aigateway-admin/server/chat/tools.py:1202-1270`，声明在 `:2595-2605`），它调用 `latest_balances` 读管理库快照，返回行里没有汇总计数，也没有触发批量查询或刷新的工具；A2UI 只有快照表格（`aigateway-admin/server/chat/a2ui.py:1511-1561`）；权限映射只有 `list_provider_balances → provider_balance.read`（`permissions.py:261`）。按同批已审 #191 设计，`list_provider_balances` 将扩展为查询时对缺失或超过 5 分钟的支持类接入方按页面同一 5 分钟规则分块 `query_balances(refresh=false)` 自动刷新、全部成功后重读，结果新增 `refresh` 摘要，不提供强制刷新参数；#182 叠加 `quota_windows` 等派生字段，#187 叠加 `overview`/行内摘要/`attentions`。本设计沿用该口径，不再把 `list_provider_balances` 当只读零上游工具；对话缺的是显式批量查询与强制刷新能力，`query_balances` 的不支持跳过、并发、部分失败隔离与汇总没有接到对话线。

约束：不改余额适配器、推理转发、计费与用量事件；不新增自动定时任务；不改上游适配器与模板（外部套餐接口待核实，本故事不碰）；不新增权限动作或角色；不改库表与迁移；响应与日志不泄露密钥、上游地址和原始正文；页面线在对话不可用时仍能完成全部操作；`list_provider_balances` 的行为、字段与声明按 #191（#182/#187 叠加），本议题不改。

## 方案

### 一、同批余额对话工具统一契约与落地归属

同批余额对话工具只定义一次，各设计按此表引用：

- `query_provider_balance`（单接入方查询/刷新）：#181 唯一定义并落地；#182 在其白名单追加 `quota_windows` 与可读文案（`support_label`、`unsupported_reason_text`、`error_text`）；不支持原因字段为 `unsupported_reason` 与 `reason_text` 并用，不叫 `reason`。
- `query_provider_balances`（批量查询/刷新）：本议题 #184 唯一定义并落地，契约见下。
- `list_provider_balance_history`（7/30/90 天历史与趋势）：#183 落地。
- `list_provider_balances`（最新快照）：#191 扩展查询时按规则自动刷新并加 `refresh` 摘要；#182 叠加 `quota_windows` 等派生字段；#187 叠加 `overview`/行内摘要/`attentions`。
- #185、#193 只复用上述工具并做验收，不重复定义或落地。

`query_provider_balances` 契约（本议题唯一定义，供 #185/#187/#193 逐字段引用）：

- 入参：`provider_ids` 可选，编号数组或英文逗号分隔文本；省略或空串为登记库全部，1–100 个、重复去重保序；空数组、非法编号或超限返回 `invalid_provider_ids`。`refresh` 可选布尔，默认假；真为强制刷新，绕过网关 30 秒缓存。
- 处理：直调 `provider_balance.query_balances`（`provider_balance.py:698-840`），不另写查询、校验或快照逻辑。
- 成功返回：`ok: true`、`queried_at`、`refresh`、`summary{total,ok,unsupported,error}`、`results`。逐项沿用批量接口现有字段（成功/不支持项含 `provider_id/provider_name/enabled/preset_id/ok/status/adapter/parser_version/experimental/fetched_at/cached/balance/quota/reason/upstream_status/history_recorded`，失败项含 `provider_id/provider_name/enabled/ok/status/error/upstream_status/gateway_status/history_recorded`），另补 `reason_text`（不支持原因）与 `error_text`（失败原因）。文案取后端 `ERROR_TEXT`，兜底与页面 `src/lib/providerBalance.ts:333-368` 一致：不支持项未收录码为「不支持查询上游余额（码）」，失败项为「余额查询失败（码）」。
- 错误：查询函数返回非 200 时转 `{ok: false, error}`（`ERROR_TEXT` 中文文案，如 `invalid_provider_ids`、`registry_unreadable`、`admin_token_not_configured`），不触发上游。
- 权限：`provider_balance.read`，不新增动作、角色或矩阵行。工具数量与清单按合并后全集/相对断言核对，不写死绝对计数。

### 二、两线共用同一个查询函数

页面线与对话线都调用 `provider_balance.query_balances`，不新开查询旁路。编号校验（1–100 个合法编号、重复去重保序）、模板能力判定、不支持项零上游调用、最多 4 并发、单项 20 秒超时、白名单信封、汇总计数、真实上游成功或失败写快照，全部沿用现有实现（`provider_balance.py:698-840`）。`refresh=false` 走网关 30 秒缓存，`refresh=true` 强制刷新；单项失败或超时只落在对应项。

### 三、对话路径（管理面对话界面(ChatUI)）

- 新增读工具 `query_provider_balances`（`aigateway-admin/server/chat/tools.py` 的 `READ_TOOLS` 与声明表，处理函数直调 `provider_balance.query_balances`）：参数与返回按上节契约。`provider_ids` 类型非法或 `refresh` 非布尔时在调用查询前返回中文错误；`provider_not_found` 项同样补 `error_text`（「没有这个接入方」）。汇总与 `queried_at` 排在 `results` 前面，模型侧 4000 字截断时仍保留汇总。
- 权限：`READ_TOOL_ACTIONS["query_provider_balances"] = "provider_balance.read"`（`permissions.py:236-285`），沿用工具清单按角色裁剪与 `run_tool` 执行前复判（`aigateway-admin/server/chat/routes.py:336-401`、`:406-429`）；不新增动作、角色与矩阵行。对话入口仍需 `chat.use`。无权限角色两条线都在入口拒绝，到不了查询函数，上游请求与快照写入均为零。
- A2UI：`aigateway-admin/server/chat/a2ui.py` 增加 `query_provider_balances` 分支：一个汇总文本块（「共 N 项 · 成功 X · 不支持 Y · 失败 Z」，与页面 `batchSummaryText` 同词）加一张表格（接入方、状态、结果或原因、最近查询时间）。成功项按余额或套餐额度摘要展示，实验性项标「实验性支持」；套餐额度窗口复用 #182 设计的后端格式化纯函数（与页面同口径），不自写第二套；失败项显示 `error_text`，不支持项显示 `reason_text` 并注明没有调用上游；行数沿用 50 行上限与截断诊断。
- `list_provider_balances`：行为、字段与声明按已审 #191（#182/#187 叠加），本议题不改：查看最新快照，查询范围内缺失或超过 5 分钟的支持类接入方按页面同一规则按 100 分块 `query_balances(refresh=false)` 自动刷新，全部成功后重读并返回 `refresh` 摘要；新鲜快照、不支持/未知模板不发上游请求；不提供强制刷新参数。分工：看最新快照并按 5 分钟规则补查过期项用 `list_provider_balances`，显式批量查询或强制刷新所选/全部接入方用 `query_provider_balances`。
- `SYSTEM_PROMPT`（`routes.py:49-63`）按同批 #187 设计的统一句补工具分工：查上游接入方余额/套餐额度用 `list_provider_balances`（查询最新快照并按规则刷新缺失/过期支持类）、`query_provider_balance`（单个查询/刷新）、`query_provider_balances`（批量查询/刷新）、`list_provider_balance_history`（历史趋势）。
- 查询不是写操作：页面批量查询同样不确认、不写业务审计，只写余额快照；对话工具因此不出表单、不要求二次确认，工具结果沿用对话轮次日志的脱敏与截断。对话产生的记录口径与页面一致：同一快照写入、同一错误码文案、同一脱敏白名单，对话轮次日志另记工具名、入参与结果。

### 四、页面路径

- `ProviderBalanceBatchDialog` 增加接入方多选：接入方列表把已加载的接入方清单（编号与名称）传入，不额外请求；打开默认全选并按现有行为立即查询全部，勾选子集后可点「查询所选」（缓存优先）或「刷新」（对当前所选强制刷新）；空选禁用执行并提示。查询仍走 `fetchProviderBalances` 到 `POST /api/providers/balances/query` 的 `provider_ids` 校验与并发逻辑，接口不改。固定 `providerIds` 入参保留，供只在指定子集内使用的调用方。
- 逐项最近查询时间：成功项显示 `fetched_at`（缓存与实验性标注沿用现有文案）；失败项与不支持项显示本次批量 `queried_at`，不支持项另注「没有调用上游」。汇总计数、部分失败提示与完成后刷新最新摘要不变。
- 页面线不依赖对话线；对话不可用时页面照常完成全部查询与刷新。

### 双线操作设计检查

- 页面路径：接入方列表「查询全部余额」→ 对话框选全部或子集 → `POST /api/providers/balances/query` → 逐项结果与汇总。
- 对话路径：ChatUI 输入查询或刷新余额 → 模型调 `query_provider_balances`（可带 `provider_ids` 与 `refresh`）→ 同一 `query_balances` → A2UI 汇总与表格；查看最新快照并按规则刷新过期项用 `list_provider_balances`（#191）。
- 共用校验、权限、数据与记录：同一编号校验与顺序、同一 `provider_balance.read` 动作（对话另需 `chat.use`）、同一快照表与错误码文案、同一脱敏白名单；`list_provider_balances` 的自动刷新同样走 `query_balances(refresh=false)` 与同一 5 分钟规则；对话轮次日志沿用现有脱敏。无权限两线均拒且零上游请求；对话走同一查询函数，不新开旁路，不落业务配置。
- 兜底：本功能为只读查询加快照，没有对话表单与配置落库；对话不可用时页面线仍承担全部查询与刷新入口。

## 取舍

- 新增独立批量工具，不把批量/强制刷新塞进 `list_provider_balances`：`list_provider_balances` 按 #191 已定为查看最新快照加缺失/过期支持类按 5 分钟规则自动刷新，不提供强制刷新参数；显式批量查询与强制刷新（`refresh=true`）由 `query_provider_balances` 承担，对应页面的「最新摘要」与「批量查询/刷新」两条路由。代价是读工具多一个，`/api/chat/info`、`aigateway-admin/README.md` 与工具清单断言按合并后全集同步更新（不写死数量）。
- 直接复用 `provider_balance.query_balances`，不在对话侧重写：不支持跳上游、并发上限、单项超时、部分失败隔离、汇总与快照写入两线天然一致。代价是对话工具同样依赖管理面网关令牌与登记库配置，缺配置时返回现有明确错误。
- 不新建对话专用存储：复用现有快照表与最新摘要接口，页面、对话与订阅生命周期共用一份数据；保留期与清理策略沿用现状。
- 页面补多选与逐项时间一并设计：AC-1 写明「选择全部或子集」与「逐项展示……最近查询时间」，现有对话框只查全部、失败与不支持项无时间；复用已有 `provider_ids` 与 `queried_at`，不改接口、权限与并发逻辑。
- 上限保持 100 项、不自动分块：手动批量查询在页面与对话同口径，超限返回现有 `invalid_provider_ids`；页面自动刷新仍按 100 分块，不在本故事范围。
- 不新增定时任务，`refresh` 默认保持假：保留网关 30 秒缓存与手动强制刷新语义，符合「不做什么」；`list_provider_balances` 的自动刷新沿用 #191 的 `refresh=false` 与 30 秒缓存，不因本议题改变。

## 对钱、权限、数据结构、对外协议的影响

- 钱：无。不改计价、计费、额度、积分与用量统计；余额查询结果只展示并写快照，不用于结算，不自动停用接入方；批量失败不写用量事件。
- 权限：无新增或修改动作、角色与矩阵。新对话工具复用 `provider_balance.read`；`list_provider_balances` 映射不变；对话入口仍判 `chat.use`，工具清单按角色裁剪、执行前复判；页面路由动作不变。无权限角色两条线均拒绝，不触达上游、不写快照。
- 数据结构：无表、列、索引与迁移变化；沿用 `provider_balance_snapshots` 快照写入与保留清理；对话轮次日志结构不变，仅在工具记录里多一种工具名。
- 对外协议：管理面对话新增一个读工具 `query_provider_balances`（`/api/chat/info` 工具清单加一、模型工具声明新增入参与返回形状、A2UI 新增汇总文本与余额表格块，组件都在现有目录白名单内）；`list_provider_balances` 的行为、声明与返回以已审 #191（#182/#187 叠加）为准，本议题不改；`SYSTEM_PROMPT` 按同批 #187 统一句补工具分工；`POST /api/providers/balances/query` 的请求、响应与错误码不变（页面按所选传 `provider_ids`）；对话工具错误沿用现有错误码中文文案；不改环境变量、日志字段与网关数据面接口。

## 回滚

撤回提交即可：新工具从 `/api/chat/info` 与模型工具声明消失，页面对话框恢复只查全部与旧展示；`list_provider_balances` 的 #191 行为不受本议题影响。无库结构、迁移、配置或网关改动；对话产生的余额快照属于既有只读历史数据，保留不影响旧版本；管理面重启加载旧代码即可，无数据需要清理。

## 验证映射

| 验收条件 | 验证方式与可观察行为 |
| --- | --- |
| AC-1 | 准备可控上游与登记库夹具：支持类（部分成功、部分失败、缓存与刷新）、不支持类与不存在客户。四个有权限角色在接入方列表点「查询全部余额」，分别选全部与子集执行查询与刷新。核对对话框逐项状态、成功结果、失败与不支持原因、最近查询时间与汇总计数；部分失败不阻塞其他项；不支持类上游请求数为零；结果与最新快照、历史记录一致；响应、页面与日志无密钥或上游地址；无权限角色接口 403 且上游零请求。保存对话框、接口返回、可控上游请求记录与脱敏检查。 |
| AC-2 | 同一夹具下在 ChatUI 对全部与指定接入方发起批量余额查询与刷新（`refresh=false` 与 `refresh=true` 强制刷新）。与页面同一批接入方的逐项状态、原因文案、余额或额度、时间与汇总逐项对照一致；不支持类上游请求为零，部分失败只影响对应项；核对 A2UI 汇总与表格、工具结果与对话日志脱敏；核对 `list_provider_balances` 按 #191 只对缺失或超过 5 分钟的支持类自动刷新（新鲜与不支持上游零请求），与 `query_provider_balances` 的显式查询/强制刷新分工一致；无权限账号页面与对话入口均被拒且上游零请求；批量失败前后接入方配置、路由、推理请求与用量事件数不变。 |

验证方式与测试名由测试工程师在测试方案中确定。

## 人话讲解

**一句话**：在对话里也能像在接入方页点「查询全部余额」一样，选全部或指定接入方去查上游余额和额度，拿到逐项结果和成功、不支持、失败汇总。

**打个比方**：接入方页已经有一台「去各家上游柜员机查余额」的机器，能挑柜台、并发跑、不支持的跳过、失败的不连累别人；对话窗口以前只能翻看上次查完的存根，现在把同一台机器接到对话窗口，并且把页面上没摆出来的「选哪几家」和「什么时候查的」补齐。

**具体怎么改**：对话新增一个批量查询工具，模型收到「查一下这几家余额」或「全部刷新余额」就调用它，返回成功、不支持、失败逐项明细和汇总，对话面板用汇总文字加表格展示；它和页面批量查询调用同一个后端查询函数，权限、脱敏、快照与失败隔离都沿用现成规则。页面批量对话框加接入方多选和失败项查询时间；聊天里看最新快照的工具按同批 #191 的规则，对缺失或超过 5 分钟的接入方自动补查一次，显式批量查询或强制刷新则用新工具。

**容易混淆的地方**：对话里「批量查余额」会真的访问上游并写余额快照（和页面批量查询一样）；`list_provider_balances` 不是纯只读，快照缺失或超过 5 分钟时它会按页面同一 5 分钟规则自动补查一次，新鲜快照与不支持的模板不发请求；强制刷新新鲜快照用 `query_provider_balances` 的 `refresh=true` 或页面「刷新」；查询不收费、不改接入方配置与路由、不产生用量事件；无权限账号在页面和对话两边都被拒，不会发出上游请求；单家失败只显示在那一项，不影响其他项。

**总结**：对话线补上显式批量查询与强制刷新工具，页面线补子集选择和逐项时间，两条线共用同一个查询函数与权限、脱敏、快照口径；看快照工具沿用 #191 的自动刷新口径。

## 检索证据

- gh | `gh issue view 184 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body,comments` | GitHub 议题 #184 | 正文 SHA-256 `cfbc929ab850412519644f847bfce40191264b65b8e280d095d944a206e95d0c` 与 story-review PASS 一致；AC-1 页面批量查询、AC-2 补对话线；design-review 首审 FAIL（`list_provider_balances` 只读前提与 #191 冲突、`query_provider_balances` 契约与 #185 冲突），本轮按同批统一口径修订 | 2026-12-31
- git | `git show origin/OntologyAgent/issue-181/182/183/185/187/191/193-design` 设计文档 | 同批设计分支 | 统一口径：#181 `29ed6c17` 唯一定义并落地 `query_provider_balance`（`unsupported_reason` 与 `reason_text` 并用，不叫 `reason`）；#182 `a779ddea` 在其上及 `list_provider_balances` 追加 `quota_windows` 与可读文案；#183 `5f5c0fd4` 落地 `list_provider_balance_history`；#185 `6d49b286` 改为只复用并验证 AC-3，引用 #184 的 `query_provider_balances`（`preset_id`、`reason_text`/`error_text`、`summary`）；#187 `538a0a04` 在 `list_provider_balances` 叠加 `overview`/行内摘要/`attentions` 并给出 `SYSTEM_PROMPT` 统一句；#191 `26b23740` 扩展 `list_provider_balances` 查询时按 5 分钟规则自动刷新并加 `refresh` 摘要；#193 `6ea48e63` 只复用并引用 #184 落地 | 2026-12-31
- rg | `rg -n "查询全部余额|批量查询|batch" aigateway-admin/src aigateway-admin/server aigateway-admin/tests aigateway-admin/scripts` | 仓库管理面前端、后端、测试与脚本 | 页面入口 `Providers.tsx:190-196`、对话框 `ProviderBalanceBatchDialog.tsx:24-31`、批量接口 `inventory_routes.py:158-180`、查询函数 `provider_balance.py:698-840`；测试与回归脚本已覆盖批量与部分失败 | 2026-12-31
- rg | `rg -n "list_provider_balances|READ_TOOL_ACTIONS|READ_TOOLS" aigateway-admin/server aigateway-admin/tests aigateway-admin/scripts` | 仓库管理面对话与权限 | `tools.py:1202-1270` 当前只读快照工具（调用 `latest_balances`）、声明 `:2595-2605`；权限映射 `permissions.py:261`；A2UI 分支 `a2ui.py:1511-1561`；对话线无批量查询或刷新工具；已审 #191 将扩展自动刷新与 `refresh` 摘要 | 2026-12-31
- 读文件 | `aigateway-admin/server/system/provider_balance.py:260-380`、`:629-840`、`:940-1020`；`aigateway-admin/server/system/inventory_routes.py:128-260`；`aigateway-admin/server/auth/permissions.py:236-285`、`:469-495` | 仓库管理面后端 | `query_balances` 不支持的接入方不调网关、最多 4 并发、单项超时 20 秒、白名单信封（含 `preset_id`、`reason`、`error`、`upstream_status`、`history_recorded`）、汇总与快照写入已实现；`_to_batch_item` 失败项不含 `preset_id`；批量路由挂 `provider_balance.read` | 2026-12-31
- 读文件 | `aigateway-admin/src/components/app/ProviderBalanceBatchDialog.tsx:24-246`、`aigateway-admin/src/pages/Providers.tsx:188-240`、`:405-416`、`aigateway-admin/src/lib/providerBalance.ts:333-368`、`:1326-1361`、`:1628-1668` | 仓库管理面前端 | 批量对话框默认查全部、无子集选择、`providerIds` 入参未从页面传入；失败项无最近查询时间；响应含顶层 `queried_at`；页面错误/不支持文案兜底与 `batchSummaryText` 口径 | 2026-12-31
- 读文件 | `aigateway-admin/server/chat/routes.py:49-63`、`:336-401`、`:406-429`、`:700-740`；`aigateway-admin/server/chat/logs.py:1-85`；`aigateway-admin/server/chat/a2ui.py:36`、`:163-180` | 仓库管理面对话 | 工具清单按角色裁剪、`run_tool` 执行前复判；模型侧工具结果截断 4000 字；对话日志递归脱敏并截断；A2UI 表格上限 50 行 | 2026-12-31
- rg | `rg -n "def test_|UT-E2E|test\\(" aigateway-admin/tests/backend/test_provider_balance.py aigateway-admin/tests/frontend/providerBalance.test.mjs aigateway-admin/scripts/check-provider-balance.mjs` | 仓库既有测试与回归脚本 | 已有批量汇总、部分失败、快照、并发上限、四项路由角色允许与 403、页面批量汇总与部分失败、列表入口权限等覆盖；缺口为子集选择、失败项时间与对话批量工具 | 2026-12-31
- git | `git log --oneline --all -S "ProviderBalanceBatchDialog" -- aigateway-admin/src`；`git log --oneline -15 -- aigateway-admin/src/components/app/ProviderBalanceBatchDialog.tsx aigateway-admin/src/pages/Providers.tsx aigateway-admin/server/system/provider_balance.py` | 仓库历史 | 批量对话框由 `19ca4285`（V1.6.2）引入，后续 `028a4fe9`、`b54459ac`、`864e7f7a` 修改；引入时即只查全部并保留 `providerIds` 入参 | 2026-12-31
- 归档 | 只读 `/Volumes/AI ToolsChain/AI-Gateway-archive/design/ai-gateway-管理面上游余额与额度查询设计.md`（现行对话对齐一节 2026-12-24） | 历史设计 | 原设计只列 `list_provider_balances` 快照工具、不做对话批量查询；批量接口约定与本次复用一致；自动刷新口径以已审 #191 为准 | 2026-12-31
- 参考实现 | 未读取主检出 `reference/litellm`、`reference/new-api`、`../cc-switch` | 本机参考克隆 | 本议题为管理面内部查询与对话工具接线，无数据面算法或外部协议移植，未引用参考实现 | 2026-12-31
- 外部文档 | 未调用 Context7 或官方文档 | — | 不改上游适配器与模板、无新增外部库或第三方协议 | 2026-12-31
