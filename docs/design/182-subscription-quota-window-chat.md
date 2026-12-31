# 182 订阅套餐额度窗口的对话线补齐

- 关联议题：#182（需求，P1，v0.3.0）
- 适用规范：[admin-python.md](../conventions/admin-python.md)、[clean-code.md](../conventions/clean-code.md)（不改 `src/` 页面，沿用现有 A2UI 组件与样式）
- 预期偏离：无。`server/chat/tools.py` 头部「只读」说明沿用同批设计对查询类工具的补充口径：不写配置，查询/刷新只按既有余额观测口径写快照。

## 背景与约束

页面线与网关适配器已实现：`zhipu-coding` / `kimi-coding` / `minimax-coding` 模板声明 `balance` 适配器（`gateway/provider-presets.json:624`、`:858`、`:1012`），网关把上游返回归一为 `quota.pools`（窗口 `id` / `window` / `unit` / `limit` / `used` / `remaining` / `reset_at` / `unlimited` / `state`，`gateway/src/balance/parsers.rs:42`），无有效套餐返回 `no_active_plan`（`gateway/src/balance/mod.rs:223`）。管理面 `provider_balance.py` 已有单查、批量、最新摘要与快照记录（`:590`、`:698`、`:990`），四条余额路由归 `provider_balance.read`（`permissions.py:488-491`）。页面接入方详情余额弹窗/面板与订阅管理额度列已展示窗口类型、已用/剩余百分比、重置时间、状态、实验性、缓存与不支持/失败原因（`ProviderBalanceDialog.tsx:144`、`ProviderBalanceSummaryPanel.tsx:372`、`Subscriptions.tsx:77`、`lib/providerBalance.ts:480`、`:619`、`:669`），两项验收条件（AC-1、AC-2）的页面线无需改产品代码。

对话线缺口：`list_provider_balances` 只读最新快照（`tools.py:1202`、`:2595`），A2UI 只把额度池拼成 `id/window remaining/limit`，没有窗口中文名、已用/剩余百分比、重置时间与状态；支持/失败原因只留在 JSON 字段，表格显示原始码；没有发起查询/刷新的对话入口（`a2ui.py:1511`）。同批设计已约定 #181 新增 `query_provider_balance`（单接入方查询/刷新，复用页面同一服务函数与权限动作）、#191 扩展 `list_provider_balances` 的过期自动刷新、#183 补历史查询；本议题复用这些接口，不新增第二个刷新工具。

约束：不改网关适配器、模板声明与第三方报文（官方文档待核实，只验收已声明模板能力）；不改计价、计费、额度与缓存期限；不新增 HTTP 接口、权限动作、库表或后台任务；不支持/未开通/失败不显示伪造的 0 或空面板；不返回上游密钥、地址或原始响应；页面线保持不动，对话不可用时页面照常可用。

## 方案

### 一、共用的额度窗口格式化与原因文案

在 `server/system/provider_balance.py` 增加纯函数，作为对话工具与 A2UI 的唯一格式化来源，规则与页面 `src/lib/providerBalance.ts` 逐项同口径：

- 窗口文案：`5h`/`5_hour` → 5h，`week`/`weekly`/`7d` → 周，`day`/`daily`/`24h` → 日，`month`/`monthly` → 月，`month_total` → 月总额度，`month_code` → 月编程额度，空或未知保留原值/「额度」。
- 已用/剩余百分比：`unit` 为 `%` 时直接取对应值（剩余可由「100 − 已用」推得）；计数型按 `used/limit`、`used/(used+remaining)` 或 `100 − remaining/limit` 计算，钳制 0–100、保留一位小数，缺值返回空并显示「—」，绝不补 0。
- 窗口状态与重置文案：无限 → 「无限」「不设重置」；`remaining ≤ 0`、`used ≥ 100` 或 `state=exhausted` → 「已用尽」；`used ≥ 80` → 「偏高」；无法计算 → 「未知」；其余「正常」。`reset_at` 展示 UTC RFC3339（如 `2030-01-01T05:00:00Z`），缺失显示「重置时间未知」。
- 原因与错误文案：复用并补齐 `provider_balance.ERROR_TEXT`，增加 `unsupported_reason_text(code)` 与 `error_text(code, upstream_status)`，与页面 `UNSUPPORTED_REASON_TEXT`/`ERROR_TEXT` 同词（如 `no_active_plan` → 当前没有有效套餐、`no_adapter` → 这个模板没有声明余额能力、`balance_http_error` 带「HTTP 状态」），未知码带码兜底。
- 结果派生字段：由上述函数生成 `quota_windows`，每项保留原始白名单字段并带 `window_label`、`used_percent`、`remaining_percent`、`state_text`、`reset_text`；对话工具与 A2UI 都读派生字段，不各自重算。

### 二、对话路径（ChatUI）

- 查询/刷新入口复用同批 #181 的 `query_provider_balance`（`provider_id` 必填、`refresh` 可选布尔，默认查询、`true` 强制刷新绕过网关 30 秒缓存）；处理函数直接调页面路由同一个 `provider_balance.query_provider_balance`，权限仍 `provider_balance.read`，快照仍经既有 `record_snapshot`。本议题不重复定义工具；若实施时 #181 尚未合入，按同一契约落地该工具一次。该工具返回在 #181 白名单上补 `quota_windows` 与可读原因文案，`balance` 与 `quota` 分开保留。
- `list_provider_balances` 的触发/自动刷新沿用 #191；本议题在现有行上补 `support_label`、`unsupported_reason_text`、`error_text`、`quota_windows`，保留原有字段与 5 条额度池上限；表格列顺序不变（接入方、支持、快照状态、余额、套餐额度、查询时间），与 #191 的列不变约定兼容。
- A2UI 展示：`query_provider_balance` 分支输出接入方摘要（支持/实验性标记、抓取时间、缓存/实时、是否写快照），再分别用两张表展示「余额项」（币种、类型、剩余/已用/总额、无限）与「套餐额度窗口」（窗口、状态、已用百分比、剩余百分比、重置时间）；成功但无额度池时明确显示「无套餐额度」。`list_provider_balances` 表格的套餐额度列改为逐项「窗口 已用 X% 剩余 Y% 重置时间 状态」，支持列带不支持原因，快照状态列带失败原因或「未查询」，余额列保持独立。
- 不支持、无套餐、失败：模板不支持/未知模板/目录不可用显示「不支持：原因」，上游返回无有效套餐显示「当前没有有效套餐」，查询失败显示可读错误原因；均为文本提示，不渲染 0 值或空进度条。失败只影响本次工具结果，不改路由、熔断、接入方启停与其他接入方数据。
- 权限与记录：沿用 `_tool_schemas(role)` 按 `provider_balance.read` 裁剪和 `run_tool` 执行前复判（`routes.py:336`、`:406`）；无权限角色看不到工具，直接调用在触达服务与上游前被拒。成功/失败查询按页面同一规则写快照，unsupported、参数错误不写；对话轮次日志沿用 `chat/logs.py:86` 的脱敏记录，不新增审计表或日志字段。`routes.py` 的 `SYSTEM_PROMPT` 补一句：查余额/套餐额度快照用 `list_provider_balances`，主动查询或刷新单个接入方用 `query_provider_balance`。

### 三、双线操作设计检查

- 页面路径：接入方详情「查询余额」弹窗（查询/刷新）、余额面板、订阅管理额度列，走现有四条余额 HTTP 路由与 `provider_balance.read`；本议题不改页面。
- 对话路径：用户在 ChatUI 说出接入方与「查/刷新套餐额度」，模型调用 `query_provider_balance`（查询或 `refresh=true` 刷新）；结果用 A2UI 表格展示。这是只读查询加缓存刷新，不写业务配置、不改钱，不需要 A2UI 表单与确认落库，与页面点击即查及 `probe_endpoint` 既有读类工具先例一致。
- 共用口径：两条线共用 `provider_balance.read` 权限、同一 `query_provider_balance` / `latest_balances` 函数与模板能力判定、同一网关信封与字段白名单、同一 `provider_balance_snapshots` 记录与清理、同一原因文案与百分比/状态规则；对话日志脱敏沿用既有实现。对话不可用时页面仍可完成全部查询与刷新。

## 取舍

- 复用 #181 的 `query_provider_balance`，不另建刷新工具：同一能力只定义一次，权限、快照与结果字段不会出现两套口径；代价是实施顺序依赖 #181 的契约，需按同一契约落地一次。
- 格式化放后端纯函数、A2UI 只读派生字段：工具结果给模型与 A2UI 的窗口文案、百分比、状态、原因完全一致，避免两处重算漂移；代价是 Python 与前端 TS 各有一份同规则实现，需交叉核对。
- 不改页面与 HTTP 接口补派生字段：页面已满足 AC 且接口形状保持稳定；只扩展对话工具结果与 A2UI。`list_provider_balances` 保持列顺序不变，便于兼容 #191 与既有表格断言。
- 不新增网关适配器或第三方报文解析：智谱、MiniMax、Kimi 套餐接口官方文档截至 2026-12-31 未公开核实，本议题只消费既有模板声明与适配器输出；需变更适配器时另按设计阶段核对官方行为。
- 不把余额与额度合并：`balance` 与 `quota` 分列分表展示，百分比的窗口不与货币金额混算。

## 对钱、权限、数据结构、对外协议的影响

- 钱：无。不改计价、计费、额度计算、配额与结算；只读已返回的余额/额度快照，查询不产生用量事件、不扣费、不自动充值。
- 权限：无新增或修改动作与角色矩阵；对话工具仍挂 `provider_balance.read`，平台超管/运维/成本管理员/内部只读可读可查，内部成员、组织角色、机器账号等无权限调用在触达数据前被拒，与页面一致。
- 数据结构：无库表、列、索引与迁移变化；复用 `provider_balance_snapshots` 既有写入与 90 天 / 2000 条保留清理，不新增存储字段。
- 对外协议：无 HTTP 路由、响应形状与错误码变化，网关协议、模板与环境变量不变；本议题不新增对话工具（工具清单增量来自 #181/#183），仅给 `query_provider_balance`、`list_provider_balances` 结果加派生字段并更新 A2UI 表格；SSE 信封、A2UI 组件类型与日志字段不变。

## 回滚

改动集中在 `server/system/provider_balance.py` 的格式化/文案纯函数、`server/chat/tools.py` 的派生字段、`server/chat/a2ui.py` 的展示分支、`routes.py` 的系统提示及对应测试/清单。撤销本次提交即恢复原表格与原始字段；页面、网关、HTTP 接口、权限与库结构不受影响。查询写入的快照与页面同表同格式，属有效历史，无需清理。

## 验证映射

验证方式与测试名由测试工程师在测试方案确定；下表只写落点与可观察行为。

| 验收条件 | 落点 | 验证方式与可观察行为 |
| --- | --- | --- |
| AC-1 | 页面现有额度窗口展示；对话 `query_provider_balance`（#181）与 `list_provider_balances` 的 `quota_windows`、A2UI 两张表/富化列 | 准备订阅型模板接入方与可控上游返回 5 小时/周/月/月总额度/月编程额度窗口：在接入方详情页查询/刷新并核对页面接口；在 ChatUI 发起同接入方查询与刷新（`refresh=true`），核对窗口文案、已用/剩余百分比、状态、重置时间、余额与额度分列、抓取时间、缓存/实验性标记与页面逐项一致，刷新后 `fetched_at` 更新且 `cached=false`、页面/最新/历史读到同一快照；响应与界面不含密钥、上游地址或原始正文。人工路径：测试环境 `/providers/:id` 查询余额弹窗 + ChatUI 输入「查/刷新某接入方套餐额度」，留存截图、接口与工具结果。 |
| AC-2 | 原因与错误文案纯函数；两工具 A2UI 的不支持/无套餐/失败/未查询展示；权限映射与快照写入 | 分别构造模板不支持、未知模板、上游返回无有效套餐、上游错误/超时与无权限账号：两线均显示可读原因（无套餐为「当前没有有效套餐」），不出现伪造 0 或空进度条；不支持/参数错误不发上游且不写快照，失败只留错误快照且不影响推理、路由、熔断与其他接入方；无 `provider_balance.read` 账号在页面被拒、在对话看不到工具且直接调用被拒、无上游请求；核对对话日志脱敏。人工路径：测试环境逐场景在页面与 ChatUI 复核并留存接口、快照与请求记录。 |

## 人话讲解

**一句话**：让 ChatUI 查或刷新订阅型接入方时，能像页面一样把「5 小时 / 周 / 月 / 月总额度 / 月编程额度」窗口的已用、剩余、重置时间和状态说清楚，不支持或失败时给出明确原因。

**打个比方**：页面上的额度窗口像一张有进度条和到期时间的小票，对话里以前只打印了「某窗口 剩下几格 / 总共几格」的原始数字；现在把同一套换算和中文标签交给对话，并且对话里也能按同一个查询按钮去刷新，两边看的是同一本账。

**具体怎么改**：后端加一组纯函数，把窗口名、百分比、状态、重置时间和错误原因翻成和页面一致的中文；对话查询/刷新复用同批 #181 的查询工具（不另开第二个入口），快照列表工具也补上这些展示信息；A2UI 把余额项和套餐额度窗口分开成两张表，支持/失败原因直接显示；系统提示补一句引导模型用哪个工具。页面和接口不改。

**容易混淆的地方**：对话查询/刷新不会改配置、扣费或产生用量，只复用页面同一查询和快照记录；不支持、无套餐、失败时显示原因，不会显示 0；窗口百分比只在有数据时计算，缺数据显示「—」；「月总额度」「月编程额度」是两类不同窗口，不合并。

**总结**：复用同批对话查询与自动刷新接口，补齐订阅套餐额度窗口的中文展示、百分比/重置/状态与原因口径，两线同权限、同数据、同记录，不改页面、接口、权限与库结构。

## 检索证据

- gh | `gh issue view 182 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body,comments` | GitHub Issue #182 | 正文与 story-review PASS；被审正文 SHA-256 `d544276bd970388b7635635bf62384e5ca79edd62d10b03f0881d14ec0e2ef04`；缺口为对话线额度查询/刷新与窗口展示 | 2026-12-31
- gh | `gh issue view 181/183/191/193/189 --repo OntologyAgent/ai-gateway` | 相邻议题 | #181 新增 `query_provider_balance` 并约定 #182 复用；#191 扩展快照自动刷新；#183 补历史；#193 同批订阅额度；#189 记录对话 A2UI 原因展示缺口 | 2026-12-31
- git | `git show 29ed6c17:'docs/design/181-查询单个接入方上游余额.md'`、`git show 26b23740:docs/design/191-balance-snapshot-auto-refresh.md`、`git show a9e8f995:docs/design/183-balance-history-chat-query.md` | 同批设计分支 | 工具 `query_provider_balance` 契约、权限、快照口径；#191 保持表格列不变；#183 只补历史 | 2026-12-31
- rg | `rg -n "zhipu_coding_quota\|kimi_coding_quota\|minimax_coding_quota\|experimental" gateway/provider-presets.json gateway/src/balance/parsers.rs` | 仓库数据面 | 三个订阅模板声明额度适配器（presets `:624`/`:858`/`:1012`，均 `experimental: true`）；解析器 `parsers.rs:399`/`:513`/`:570`；`QuotaPool` 字段 `:42-52` | 2026-12-31
- 读文件 | `gateway/src/balance/mod.rs:23`、`:141`、`:174`、`:223`、`:369`；`gateway/src/admin.rs:759-785` | 仓库数据面 | 30 秒缓存与 `refresh` 绕过；`no_active_plan` 返回 unsupported 信封；错误只带稳定码 | 2026-12-31
- 读文件 | `aigateway-admin/server/system/provider_balance.py:39-74`、`:130-171`、`:308-375`、`:478-628`、`:698-1035` | 仓库管理面后端 | 能力判定、信封白名单、单查/批量/最新与快照记录；`ERROR_TEXT` 已有原因文案；无对话格式化函数 | 2026-12-31
- 读文件 | `aigateway-admin/server/chat/tools.py:1202-1270`、`:2595-2605`；`aigateway-admin/server/chat/a2ui.py:36`、`:1511-1568`；`aigateway-admin/server/chat/routes.py:202-204`、`:336-360`、`:406-424`、`:700-734` | 仓库管理面后端 | 现有 `list_provider_balances` 白名单与表格列；无查询/刷新工具；A2UI 仅拼原始窗口/剩余/上限；工具按动作裁剪、执行前复判、结果回传模型截断 4000 字符 | 2026-12-31
- 读文件 | `aigateway-admin/server/auth/permissions.py:73`、`:115`、`:261`、`:488-491`；`aigateway-admin/server/chat/logs.py:60-108` | 仓库管理面后端 | `provider_balance.read` 矩阵与四条路由分类；`list_provider_balances` 映射；对话日志递归脱敏 | 2026-12-31
- 读文件 | `aigateway-admin/src/lib/providerBalance.ts:260-360`、`:480-560`、`:589-730`、`:1228-1250`；`ProviderBalanceDialog.tsx:149-176`、`:279-330`；`ProviderBalanceSummaryPanel.tsx:385-470`；`Subscriptions.tsx:77-140` | 仓库管理面前端 | 页面窗口标签、百分比公式、状态阈值、重置时间、缓存/实验性、不支持/失败原因与订阅额度列已实现；页面线无需改动 | 2026-12-31
- rg | `rg -n "def provider_balance_query\|def provider_balances_query\|def provider_balances_latest" aigateway-admin/server/system/inventory_routes.py` | 仓库管理面后端 | 单查 `:134`、批量 `:159`、历史 `:184`、最新 `:213`；对话复用服务函数不新增 HTTP 接口 | 2026-12-31
- 读文件 | `docs/conventions/admin-python.md`、`docs/conventions/frontend.md`、`docs/conventions/clean-code.md`、`docs/feature-map.md:101-115` | 仓库文档 | 管理面后端约束、对话展示与状态文案规范、FM-05 接入方详情路径 | 2026-12-31
- 未核对 | 参考实现（LiteLLM / new-api / cc-switch） | 本机参考克隆不在当前工作树 | 本设计只复用本仓库既有查询与展示口径，无参考实现借鉴点，未核对 | 2026-12-31
