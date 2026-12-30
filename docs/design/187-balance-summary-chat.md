# 187 管理后台余额页面与对话摘要补齐

- 关联议题：#187（需求，P2，v0.3.0）
- 适用规范：[admin-python.md](../conventions/admin-python.md)、[clean-code.md](../conventions/clean-code.md)（不改 `src/` 页面，沿用现有 A2UI 组件与样式）
- 预期偏离：无。`server/chat/tools.py` 头部「读工具只出数据」的说明沿用同批设计补充：不写配置；查询类工具按 `provider_balance.read` 触发上游查询并按既有观测口径写快照。`list_provider_balances` 的刷新行为沿用已审 #191（查询时对缺失或超过 5 分钟的支持类接入方按页面同规则自动刷新后重读）；本议题新增的摘要/关注项/attentions 只基于刷新后的最新快照计算，自身不额外调用网关。

## 背景与约束

页面线已实现（AC-1、AC-2 无需改产品代码）：接入方详情 `ProviderDetail.tsx:378` 余额面板与历史趋势、`:464` 查询弹窗（缓存/实验性/不支持/失败，`ProviderBalanceDialog.tsx:279-330`）；接入方列表 `Providers.tsx:129-141` 最新摘要自动刷新、`:196`/`:410` 批量对话框（逐项、汇总计数、部分失败，`ProviderBalanceBatchDialog.tsx:88-231`）；概览 `Overview.tsx:398`、用量与花费 `UsageSummary.tsx:356-386`、订阅管理 `Subscriptions.tsx:222-240`/`:562`；本地口径区分见 `UsageSummary.tsx:356`、`:382`、`CreditPacks.tsx:215-226`、`Governance.tsx:375`。四条余额路由与 `list_provider_balances` 同归 `provider_balance.read`（`permissions.py:73`、`:261`、`:488-491`），平台超管、运维、成本管理员、内部只读可用。

对话线缺口（AC-3）：现有余额工具 `list_provider_balances`（`tools.py:1202-1270`、`:2595-2605`；`a2ui.py:1511-1568`）在 main 上只返回快照原始行，A2UI 直接显示 `support`/`latest_status` 原始码与余额/额度数字，没有页面概览的「已查询 / 余额不足 / 额度 ≥80% / 失败」计数与需关注项，也没有页面摘要的分类文案（未查询 / 不支持 / 查询失败 / 上游余额或套餐额度）；其刷新行为按已审 #191 改为查询时对缺失或超过 5 分钟的支持类接入方自动刷新后重读（结果新增 `refresh` 摘要，声明改为「查询时按规则自动刷新」）；历史趋势、单查刷新、批量查询由同批 #183/#181/#184 落地；工具结果未明确与网关本地配额、平台积分账本、估算花费区分。页面摘要口径真源在 `src/lib/providerBalance.ts:919-1200`（`providerBalanceSummary` / `overviewBalanceSummary` / `overviewCountsText`）。

约束：不改页面、网关适配器、模板声明与第三方报文（官方文档待核实）；不改计价、计费、额度计算、缓存期限与用量事件；不新增 HTTP 路由、权限动作/角色矩阵、库表/迁移/后台任务；结果不含密钥、上游地址与原始响应；不伪造 0。

## 方案

### 一、页面线（AC-1、AC-2 不改产品代码）

现有页面与接口已覆盖详情/列表/批量汇总/历史/刷新，概览、订阅管理、用量与花费摘要口径一致，本地配额与本地积分账本和上游余额分开展示并标注，无 `provider_balance.read` 不渲染不请求，失败/不支持按 `TableState` 降级且不显示假 0。本轮只补测试与验收证据（见验证映射）。

### 二、对话线：复用同批工具，补齐页面等价摘要

同批余额对话设计按统一口径分工，工具只由所属议题定义与落地：

- #181 新增 `query_provider_balance`（单接入方查询/刷新，返回抓取时间与缓存/实验性/不支持/失败原因；不支持原因字段名统一 `unsupported_reason`，与 `reason_text` 并用，不叫 `reason`）；#182 在其上追加 `quota_windows` 派生字段与可读文案（`support_label`、`unsupported_reason_text`、`error_text`）。
- #183 新增 `list_provider_balance_history`（7/30/90 天历史与趋势）。
- #184 新增 `query_provider_balances`（批量查询/刷新，逐项字段含 `preset_id`、`reason_text`/`error_text` 按 #184 设计，返回 `summary{total,ok,unsupported,error}` 及 A2UI 汇总）。
- #191 扩展 `list_provider_balances`：查询时对缺失或超过 5 分钟的支持类接入方按页面同规则分块 `query_balances(refresh=false)` 自动刷新、全部成功后重读，结果新增 `refresh` 摘要，声明改为「查询时按规则自动刷新」。
- #185 复用上述工具并验证 AC-3，不另行定义或落地工具。
- 本议题只修改 `list_provider_balances` 结果：在 #191 重读后的最新快照与 #182 派生字段之上叠加 `overview`/行内摘要/`attentions` 与需关注表，与 #182/#191 叠加式扩展、互不覆盖；不新增工具，不重复落地其他议题的工具。工具计数与角色可见清单按合并后全集核对，不写死具体数字。

本议题新增的唯一能力：把页面摘要口径接到 `list_provider_balances`（既有工具、既有输入、既有权限）。

- 在 `server/system/provider_balance.py` 增加与 `src/lib/providerBalance.ts` 逐项同口径的纯函数；复用 #182 的额度窗口/百分比/原因格式化派生字段（`quota_windows`、`support_label`、`unsupported_reason_text`、`error_text`），本议题不重复定义格式化规则：
  - 单接入方摘要：`summary_kind`（`never/ok/error/unsupported`）、`status_text`（未查询/已查询/查询失败/不支持）、`summary_text`（「上游余额：…」/「套餐额度：…」/「不支持余额查询：…」/「最近查询失败：…」/「上游余额：未查询」）、`summary_value_text`、`attentions`（余额 ≤0 为 `zero_balance`，最高已用百分比 ≥80 为 `quota_high`，失败为 `error`；严重度 `error 0 < zero_balance 1 < quota_high 2`，同严重度按接入方编号排序）；主币种选取、多币种「等 N 种」、余额项与额度池排序与 `providerBalance.ts:559-730`、`:849-1073` 一致；错误与不支持文案取 `ERROR_TEXT` 与 #182 文案；空余额/空额度不补 0。
  - 概览聚合：`overview` 含 `counts{total, queried, zero_balance, quota_high, failed, unsupported, never}`、`attention`（同上排序）、`attention_total`、`no_queries`、`no_attention`、`empty`、`counts_text`（「已查询 X · 余额不足 Y · 额度 ≥80% Z · 失败 W」，与 `providerBalance.ts:1111-1165` 一致）。
- `list_provider_balances` 返回在现有字段、#191 的 `refresh` 摘要与 #182 派生字段之上叠加（不改原有字段与行结构，互不覆盖）：顶层 `overview`；每行 `summary_kind`、`status_text`、`summary_text`、`summary_value_text`、`attentions`；`support_label`（实验性支持）、不支持原因与失败原因、最近查询与上次成功时间沿用 #182/#191 与现有 `fetched_at`/`last_success_at`。以上摘要基于 #191 重读后的最新快照计算。快照摘要不显示缓存标记（页面摘要面板同样不显示，缓存结果不写快照）；缓存标记由 #181 单查与 #184 批量结果按网关信封 `cached` 展示，与页面查询弹窗/批量对话框一致。
- A2UI（`server/chat/a2ui.py:1511` 分支）在现有「上游余额与额度」表格前增加：概览摘要文本块（无接入方/全部未查询/暂无需关注按页面空态文案）、需关注表格（接入方、原因、说明、最近时间，最多 5 行，超出提示「另有 N 项需关注」）；既有表格列与行不变（兼容 #182/#191）。历史与批量汇总展示分别沿用 #183/#184 的 A2UI 分支，本议题不重复实现。
- 权限与记录：不新增或修改动作；仍按 `_tool_schemas(role)` 按角色裁剪与 `run_tool` 执行前复判 `provider_balance.read`（`routes.py:336-401`、`:406-429`），无权限角色看不到工具且直接调用在触达数据前被拒。`list_provider_balances` 在缺失或超过 5 分钟的支持类接入方上按 #191 触发分块 `query_balances(refresh=false)`、全部成功后重读并写快照；新鲜快照、不支持/未知模板与无权限调用不触发上游。本议题新增的摘要/关注项/attentions 聚合基于重读后的最新快照计算，自身不额外调用网关、不写库；对话轮次日志沿用 `chat/logs.py` 脱敏。聚合范围与查询范围一致（`provider_ids` 省略为全部，指定时为所给接入方）。

### 三、本地口径与上游口径区分

- `SYSTEM_PROMPT`（`routes.py:49-63`）补充：查上游接入方余额/套餐额度用 `list_provider_balances`（查询最新快照并按规则刷新缺失/过期支持类）、`query_provider_balance`（单个查询/刷新）、`query_provider_balances`（批量查询/刷新）、`list_provider_balance_history`（历史趋势）；查网关本地配额用 `list_quotas`，查本地用量与估算花费用 `usage_summary`；平台积分账本余额到「积分包」页查看，不用上游余额顶替。
- A2UI 在 `list_provider_balances` 表格后注明「以上为上游接入方账户余额与套餐额度，不是网关本地配额、平台积分账本或估算花费」；`list_quotas`、`usage_summary`、`list_credit_packs` 分支各加一句本地口径说明（`a2ui.py:1355`、`:208`、`:1132`）；工具声明的 summary 同步。页面线已有同类文案，不改。

### 双线操作设计检查

- 页面路径：详情、列表、概览、订阅管理、用量与花费页面现有面板与批量对话框，走四条余额 HTTP 路由（`provider_balance.read`）；本议题不改页面。
- 对话路径：ChatUI 自然语言请求由模型调用上述工具；`list_provider_balances` 的刷新行为按 #191（缺失或超过 5 分钟的支持类先分块刷新再重读，新鲜与不支持/未知模板不发请求），摘要/关注项基于重读后的最新快照计算、本议题自身不额外调用网关；显式单查/刷新与批量查询按同批设计经 #181 `query_provider_balance` 与 #184 `query_provider_balances` 走页面同一服务函数、网关与快照表；只读查询不需要 A2UI 表单与确认落库（与 `probe_endpoint` 等读类工具及页面点击即查一致）。
- 共用：同一 `provider_balance.read` 权限、同一 `latest_balances`/`query_balances` 数据与模板能力判定、同一快照表与清理口径、同一错误/不支持文案与摘要规则；对话日志沿用既有脱敏；页面在对话不可用时仍能完成全部操作。

## 取舍

- 扩展现有 `list_provider_balances` 并由服务端算摘要与关注项，不新增「摘要」工具、不交给模型自行计算：摘要与页面同源同规则，本议题不新增工具，权限与角色裁剪不变（合并后的工具清单与角色可见项按全集核对，不写死计数）；代价是 `providerBalance.ts` 与 Python 各有一份同规则实现，需用同一组构造数据逐项对照防漂移。
- 复用 #181/#182/#183/#184/#191 已审契约，工具由所属议题落地，本议题只改 `list_provider_balances` 结果：同一能力只定义一次，权限、快照与失败口径一致；本议题与其叠加式扩展、互不覆盖，不重复实现其他议题的工具。
- 摘要与关注项基于 `list_provider_balances` 按 #191 刷新后重读的最新快照计算，本议题自身不额外调用网关：新鲜快照与不支持/未知模板不触发上游；缺失或超过 5 分钟的支持类按 #191 分块 `query_balances(refresh=false)` 刷新并写快照后重读，摘要与关注项反映刷新后的结果；刷新失败保留首读快照按 #191 处理。缓存标记只在真实查询结果（#181/#184）展示，因为快照表只存真实非缓存结果，与页面一致。
- 本地口径用提示与 A2UI 文案区分，不新增本地积分账本对话工具：AC-3 只要求不混淆，页面已有完整本地账本入口；新增工具会扩大范围与权限面。

## 对钱、权限、数据结构、对外协议的影响

- 钱：无。不改计价、计费、额度、配额、结算与用量统计；余额/额度只作展示，不用于扣费或自动停用。
- 权限：无新增或修改动作、角色与矩阵；工具仍挂 `provider_balance.read`，裁剪与执行前复判不变，无权限不触达数据与上游。
- 数据结构：无库表、列、索引与迁移；只读管理库 v13 `provider_balance_snapshots` 与登记库、模板目录；#191 刷新沿用既有快照写入与清理，本议题不新增写入。
- 对外协议：无 HTTP 路由、响应形状与错误码变化；对话侧 `list_provider_balances` 在 #191 的 `refresh` 摘要与声明调整之上叠加 `overview` 与行内摘要/关注字段（原有字段与 #182 派生字段不变），模型工具声明 summary、A2UI 输出块与 `SYSTEM_PROMPT` 调整；`list_quotas`/`usage_summary`/`list_credit_packs` 仅加口径说明；SSE 信封、A2UI 组件类型、环境变量与日志字段不变。工具计数与角色可见清单按合并后全集核对，不写死数字。

## 回滚

改动集中在 `server/system/provider_balance.py` 的摘要/聚合纯函数、`server/chat/tools.py` 的 `list_provider_balances` 返回字段与声明、`server/chat/a2ui.py` 的展示与口径说明、`server/chat/routes.py` 系统提示及对应测试与说明文档。撤销本次提交即恢复原摘要字段与展示；#182 派生字段、#191 刷新行为与同批工具的回滚分别按各自设计；页面、网关、HTTP 接口、权限与库结构不受影响；#191 刷新写入的快照与页面同表同格式，属有效历史，无需清理。

## 验证映射

| 验收条件 | 落点 | 验证方式与可观察行为 |
| --- | --- | --- |
| AC-1 | 详情、列表、批量对话框、历史现有实现 | 用构造快照与可控上游走页面：详情页查看余额项/额度窗口、历史趋势、实验性/不支持/缓存/最近查询与刷新；列表查看摘要行、批量查询与汇总对话框、不支持类零上游请求、刷新后快照与时间更新；对照接口返回、脱敏检查与既有自动化回归。 |
| AC-2 | 概览、订阅管理、用量与花费现有实现 | 打开概览、订阅管理、用量汇总/花费相关页面，核对余额/额度摘要与详情最新快照口径一致；本地配额/积分账本与上游余额分开展示；无权限角色不渲染不请求，失败/不支持降级不显示伪造 0；保存截图、接口对照与回归结果。 |
| AC-3 | 对话摘要（本议题追加字段与 A2UI）；历史（#183）；批量汇总（#184）；查询/刷新（#181/#184/#191）；本地口径提示 | 在 ChatUI 查询摘要并与页面概览/列表/用量面板逐项对照计数、关注项、实验性/不支持/失败/最近时间：构造新鲜快照、缺失或超过 5 分钟的支持类、不支持类与可控上游，确认新鲜与不支持类不触发上游，缺失/过期支持类按 #191 分块 `query_balances(refresh=false)` 刷新并写快照后重读，摘要/关注项基于刷新后最新快照且本议题聚合自身不额外调用网关；触发单查/刷新（#181）与批量查询（#184）并核对逐项、汇总计数与缓存/实验性标记；查询历史趋势（#183）并与页面/接口一致；核对本地配额/估算花费/积分账本说明与上游区分；无权限角色工具不可见且直接调用被拒、无上游请求；不支持/失败边界与页面一致且不伪造 0；保留补齐前仅最新快照的缺口记录。 |

验证方式与测试名由测试工程师在测试方案中确定。

## 人话讲解

1. 它是什么：管理后台页面已有全套上游余额/额度摘要、历史、批量汇总与刷新；这次给对话面板补上同一套摘要口径，并说清哪些是上游余额、哪些是本地配额或积分账本。
2. 打个比方：页面上的概览像一张「接入方余额体检表」，会数出已查几家、余额不足几家、额度快用完几家、失败几家；对话以前只把每家的原始数字念一遍，现在也照着同一张体检表报汇总和要关注的接入方。
3. 具体会怎么改：对话里的「上游余额与套餐额度」表格前面多一段概览计数和「需关注」清单；查询摘要沿用页面打开时的 5 分钟规则，过期或没查过的支持类先补查一次再展示；单查/刷新、历史、批量查询沿用同批补的工具；查本地配额、用量花费或积分余额时，对话会明确说明这是本地口径，不再和上游余额混在一起。页面不改。
4. 容易混淆的地方：看摘要和页面打开时一样——新鲜的快照、不支持的模板不会请求上游；缺失或超过 5 分钟的支持类会先补查并写快照再展示，这不是无条件强制刷新（强制刷新仍用页面按钮或单查/批量工具）。缓存标记只出现在真实查询/刷新结果里（和页面弹窗一致），最新快照摘要本身不显示缓存；「额度 ≥80%」按已用百分比判断，余额 ≤0 才算余额不足；不支持或失败不显示 0。
5. 一句话总结：把页面已有的余额摘要口径、自动刷新规则和本地/上游区分搬进对话，复用同批查询、历史与批量工具，不改权限、数据与页面。

## 检索证据

- gh | `gh issue view 187 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body,comments` | GitHub 议题 #187 | 正文（含单尾换行）SHA-256 `f5da6a663c45f9f1699afe9241ab4ad84c72b41a891bc05cb33531d23370a717` 与 story-review PASS 一致；AC-1/AC-2 页面、AC-3 补对话线摘要/历史/批量/刷新 | 2026-12-31
- gh | `gh issue view 187 --repo OntologyAgent/ai-gateway --json comments` | GitHub 议题 #187 评论 | design-review 首轮 FAIL：`list_provider_balances` 只读/无副作用/不触发上游的表述与已审 #191 冲突；统一口径后修订 | 2026-12-31
- gh | `gh issue view 181/182/183/184/185/191 --repo OntologyAgent/ai-gateway` | 同批议题 | 统一口径：#181 `query_provider_balance`（`unsupported_reason` 与 `reason_text` 并用，不叫 `reason`）、#182 `quota_windows`/可读文案、#183 `list_provider_balance_history`、#184 `query_provider_balances`（`preset_id`、`reason_text`/`error_text`）、#191 `list_provider_balances` 查询时按规则自动刷新（`refresh` 摘要）、#185 只复用并验证 AC-3；本议题只改 `list_provider_balances` 结果（`overview`/行内摘要/`attentions`） | 2026-12-31
- git | `git show 29ed6c17:'docs/design/181-查询单个接入方上游余额.md'`、`git show a779ddea:docs/design/182-subscription-quota-window-chat.md`、`git show a9e8f995:docs/design/183-balance-history-chat-query.md`、`git show c87c6e8d:docs/design/184-chat-batch-balance-query.md`、`git show 52827ad6:'docs/design/185-成本管理员查看上游余额与历史.md'`、`git show 26b23740:docs/design/191-balance-snapshot-auto-refresh.md` | 同批设计分支 | 工具契约、权限动作、返回字段、A2UI 与刷新口径；#191 已审文件 SHA-256 `f2ef87d7cd4923cd6dade9cbd524d3409b24ea31b9e4b38c1c9c5b9d5a22c0de`；本议题叠加式扩展、互不覆盖 | 2026-12-31
- rg | `rg -n "list_provider_balances|tool_list_provider_balances" aigateway-admin/server/chat/tools.py aigateway-admin/server/chat/a2ui.py aigateway-admin/server/auth/permissions.py` | 仓库管理面后端 | main 上余额工具读最新快照（`tools.py:1202-1270`、`:2595-2605`）且声明为只读；已审 #191 改为查询时按规则自动刷新并加 `refresh` 摘要；A2UI 分支 `a2ui.py:1511-1568`；权限映射 `permissions.py:261`、矩阵 `:73`/`:115`、四条路由 `:488-491` | 2026-12-31
- 读文件 | `aigateway-admin/src/lib/providerBalance.ts:559-730`、`:785-1200`、`:1326-1356` | 仓库管理面前端 | 页面摘要、关注项、概览计数与批量汇总规则、排序与阈值（余额 ≤0、额度 ≥80%、失败最严重）真源 | 2026-12-31
- 读文件 | `aigateway-admin/src/pages/Overview.tsx:398`、`UsageSummary.tsx:356-386`、`Subscriptions.tsx:222-240`、`:562`、`Providers.tsx:129-141`、`:196`、`:410`、`ProviderDetail.tsx:378`、`:464`、`CreditPacks.tsx:215-226`、`Governance.tsx:375` | 仓库管理面前端 | AC-1/AC-2 页面面板、批量对话框、历史趋势、本地/上游口径说明均已实现 | 2026-12-31
- rg | `rg -n "SYSTEM_PROMPT|_tool_schemas|run_tool|blocks_for_tool" aigateway-admin/server/chat/routes.py aigateway-admin/server/chat/a2ui.py` | 仓库管理面对话 | 系统提示 `routes.py:49-63`；工具清单按动作裁剪 `:336-401` 与执行前复判 `:406-429`；A2UI 辅助与 50 行上限 `a2ui.py:36`/`:163-185` | 2026-12-31
- rg | `rg -n "def tool_list_quotas|def tool_usage_summary|def tool_list_credit_packs|if name == \"list_quotas\"|if name == \"usage_summary\"|if name == \"list_credit_packs\"" aigateway-admin/server/chat/tools.py aigateway-admin/server/chat/a2ui.py` | 仓库管理面后端 | 本地配额、用量花费、积分包目录对话工具与展示分支，无本地/上游口径提示，需补说明 | 2026-12-31
- rg | `rg -n "provider_balance_snapshots|record_snapshot|cached" aigateway-admin/server/core/v13_schema.py aigateway-admin/server/system/balance_history.py` | 仓库管理面后端 | 快照表含 `cached` 列但写入恒 0（缓存结果不写快照，`balance_history.py:240-294`），故缓存标记只在查询结果展示 | 2026-12-31
- 读文件 | `docs/conventions/admin-python.md`、`docs/conventions/clean-code.md`、`docs/design/191-balance-snapshot-auto-refresh.md`、`docs/design/185-成本管理员查看上游余额与历史.md`、`docs/design/184-chat-batch-balance-query.md` | 仓库文档 | 管理面后端约束、同批统一口径与 #191 刷新基线、本议题只改 `list_provider_balances` 结果的边界 | 2026-12-31
- 未核对 | 参考实现（LiteLLM / new-api / cc-switch） | 本机参考克隆不在当前工作树 | 本设计只复用本仓库既有查询与页面摘要口径，无参考实现借鉴点，未核对 | 2026-12-31
