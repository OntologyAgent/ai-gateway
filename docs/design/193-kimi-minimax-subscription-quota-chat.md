# 193 Kimi Coding Plan 与 MiniMax M Plan 订阅型接入方与套餐额度对话线

- 关联议题：#193（需求，P1，v0.3.0）
- 适用规范：[admin-python.md](../conventions/admin-python.md)、[clean-code.md](../conventions/clean-code.md)（不改 `src/` 页面、不改 `gateway/` 数据面，沿用现有 A2UI 组件与样式）
- 预期偏离：无。本议题不新增或修改对话工具声明、处理函数、权限映射、A2UI 分支与页面；沿用同批统一口径（#181/#182/#183/#184/#187/#191）。

## 背景与约束

页面线与网关已实现：模板目录包含 `kimi-coding`（Kimi Coding Plan）与 `minimax-coding`（MiniMax M Plan），两者都声明 `balance` 适配器 `kimi_coding_quota` / `minimax_coding_quota` 且 `experimental: true`（`gateway/provider-presets.json:709`、`:856`、`:942`、`:1010`）；网关把 Kimi 的 5h / week / month_total / month_code 与 MiniMax 的 5h / week 窗口归一为 `quota.pools`（`gateway/src/balance/parsers.rs:42`、`:513`、`:570`；30 秒缓存与 `refresh` 绕过见 `gateway/src/balance/mod.rs:23`、`:141`，适配器确认无有效套餐返回 `no_active_plan` 见 `:227`）。管理面已有单查、批量、最新摘要与历史（`server/system/provider_balance.py:590`、`:698`、`:990`；四条路由 `server/system/inventory_routes.py:134`、`:159`、`:184`、`:213`，权限 `provider_balance.read` 见 `server/auth/permissions.py:73`、`:115`、`:488-491`）；页面线已实现新建向导（模板键写入 `provider.upsert.type`、密钥加密存库、按模板协议与默认地址生成线路：`src/lib/providerWizardOps.ts:167-220`；模板勾选与订阅见 `src/components/app/ProviderWizard.tsx:138-199`、`:240-258`、`:287-327`）与接入方详情余额弹窗/摘要/订阅额度列的查询、刷新、窗口展示与原因文案（`src/components/app/ProviderBalanceDialog.tsx:144-176`、`:201-232`、`:279-330`、`:380-387`；`src/lib/providerBalance.ts:267-360`、`:480`、`:619`、`:639`、`:669`、`:693`、`:1201`）。

对话线现状与同批统一口径：main 上余额对话工具只有 `list_provider_balances`（`server/chat/tools.py:1202-1270`、`:2595`，备注 `:1268` 不触发刷新；A2UI 只拼原始窗口/剩余/上限，`server/chat/a2ui.py:1511-1568`），没有单接入方查询/刷新工具。同批已设计/写设计的分工：

- `query_provider_balance` 由 #181 唯一定义并落地（单接入方查询/刷新；不支持原因字段统一为 `unsupported_reason`，与 `reason_text` 并用，不叫 `reason`）；#182 在其白名单上追加 `quota_windows` 与可读文案（`support_label`、`unsupported_reason_text`、`error_text`）。
- `list_provider_balances` 由 #191 扩展：查询时对缺失或超过 5 分钟的支持类接入方按页面同规则分块 `query_balances(refresh=false)` 自动刷新、全部成功后重读，结果新增 `refresh` 摘要；#182 叠加 `quota_windows` 与可读文案；#187 再叠加 `overview`、行内摘要/`attentions` 与需关注表。
- `list_provider_balance_history` 由 #183 落地（7/30/90 天历史与趋势）；`query_provider_balances` 由 #184 落地（批量查询/刷新，逐项含 `preset_id`、`reason_text`/`error_text`）。

本议题不重复登记或落地任何对话工具，不新增或修改工具声明、处理函数、权限映射与 A2UI 分支；AC-2 引用复用上述已设计工具在 Kimi/MiniMax 场景下做验收，若验收发现缺口，回对应工具议题按各自设计修订。AC-1 对话线创建由现有写表单（`provider_upsert` 的 `type`、`provider_set_secret` 密码框、`endpoint_upsert` 的协议面与地址字段）与同一表单校验、变更计划、确认、审计链路承担（`server/chat/forms/config_forms.py:82`、`:103`、`:132`；`server/chat/validation.py:429`、`:457`、`:471`），本议题不改其定义。

约束：不改模板目录与网关适配器、第三方报文与上游凭证存储（官方文档截至 2026-12-31 未公开核实，只验收已声明模板能力下的行为）；不改计价、计费、额度规则、30 秒缓存与自动刷新期限；不新增 HTTP 接口、权限动作、库表或后台任务；不支持/无套餐/失败不显示伪造 0；不返回密钥、上游地址或原始响应；页面线保持不动，对话不可用时页面照常可用。

## 方案

### AC-1：Kimi / MiniMax 订阅型接入方创建（两线已实现，补测试与验收证据）

页面路径：`/providers` → 新建接入方向导「官方」页签选 `kimi-coding` 或 `minimax-coding` 模板 → 填编号、名称、上游密钥 → 拉取或确认模板默认模型并勾选（Kimi 订阅场景按当前模板可用模型范围校验，沿用既有 `resolveWizardModelScope`）→ 预览确认；`provider.upsert` 写 `type = preset_id`，`provider.set_secret` 加密存库只回掩码/指纹，每条所选模型按模板 `protocols` 与 `base_urls` 生成启用 `endpoint.upsert`，经既有预览/确认/应用/审计/重载链路落库（`providerWizardOps.ts:150-230`；`scripts/check-providers.mjs:170-190` 覆盖模板可见与 Kimi 模板选择）。对话路径：ChatUI 依次出 `provider_upsert`（`type` 填模板键 `kimi-coding` / `minimax-coding`）、`provider_set_secret`（密码框零回显）、`endpoint_upsert`（协议面、上游模型与基础地址按模板声明填写）表单，提交前经 `POST /api/forms/validate` 完整校验，确认卡展示改动/影响面/重载，确认后走同一变更计划与应用；取消、非法输入、无权限零变化。两条线共用同一套字段规则与校验、`config.write` / `key.write` 权限、变更确认与审计，不新开写旁路。本议题不为对话线新增表单 kind、预填或模板读取工具；Kimi 订阅可用模型随当前模板更新（#351）沿用既有页面与后端规则，不在本概念内改动。AC-1 不改产品运行代码，只补测试与验收证据。

### AC-2：套餐额度查询/刷新与窗口展示的对话线（复用同批工具验收，本议题不重复落地）

| 能力 | 工具与落地归属 | 本议题 AC-2 复用口径 |
| --- | --- | --- |
| 单接入方查询/刷新 | `query_provider_balance`（#181 唯一定义/落地；#182 在其白名单追加 `quota_windows` 与可读文案） | 入参 `provider_id` 必填、`refresh` 可选布尔默认假（`true` 强制刷新绕过网关 30 秒缓存）；处理调页面同一 `provider_balance.query_provider_balance`（`server/system/provider_balance.py:590`），权限 `provider_balance.read`，快照经既有 `balance_history.record_snapshot`（unsupported 与参数错误不写）；返回白名单以 #181 为准（不支持原因 `unsupported_reason` 与 `reason_text` 并用，不叫 `reason`），#182 追加 `quota_windows` 与可读文案（`support_label`、`unsupported_reason_text`、`error_text`） |
| 最新快照与自动刷新 | `list_provider_balances`（#191 扩展自动刷新并加 `refresh` 摘要；#182 叠加 `quota_windows` 与可读文案；#187 叠加 `overview`/行内摘要/`attentions`） | 查询时对缺失或超过 5 分钟的支持类接入方按页面同规则分块 `query_balances(refresh=false)` 自动刷新、全部成功后重读；新鲜快照、不支持/未知模板不请求上游；返回结果用于展示 Kimi/MiniMax 额度窗口、原因与刷新摘要 |
| 历史与趋势 | `list_provider_balance_history`（#183 落地） | 本议题 AC-2 不要求历史查询，不修改、不重复登记 |
| 批量查询/刷新 | `query_provider_balances`（#184 落地，逐项含 `preset_id`、`reason_text`/`error_text` 与 `summary`） | 本议题不重复登记，不作为 AC-2 必需路径 |

- **Kimi / MiniMax 窗口映射与展示（按 #182 口径验收）**：`kimi-coding` 的 5h / week / month_total（月总额度）/ month_code（月编程额度）与 `minimax-coding` 的 5h / week 均通过 `quota_windows` 展示：窗口文案、已用/剩余百分比（`%` 单位直接取值或按 `used/limit` 等计算，钳制 0–100、缺值显示「—」不补 0）、状态（正常 / 偏高 / 已用尽 / 无限 / 未知）与重置时间（UTC RFC3339，缺失显示「重置时间未知」）；`balance` 与 `quota` 分列保留，不合并为同一字段；实验性按模板声明 `experimental: true` 标注。不支持、无有效套餐、空额度池、解析失败与查询失败展示与页面同词原因（`no_active_plan`「当前没有有效套餐」、`unknown_preset`「接入方模板不存在」、`no_adapter`「这个模板没有声明余额能力」、`presets_unavailable`、`balance_parse_failed`「上游余额响应解析失败」等），不伪造 0；失败只影响本次结果，不改路由、熔断、接入方启停与其他接入方。A2UI 的 `query_provider_balance` 两表与 `list_provider_balances` 富化列由 #181/#182 落地，本议题不重复实现。
- **权限与记录**：沿用 #181/#182/#191 的工具声明裁剪与执行前复判（`server/chat/routes.py:336`、`:406`，动作 `provider_balance.read`）；无权限角色看不到工具，直接调用在触达服务、快照与上游前被拒。成功/失败查询按页面同一规则写 `provider_balance_snapshots`（v13，`server/core/v13_schema.py:10-25`；90 天 / 单接入方 2000 条保留见 `server/system/balance_history.py:18-19`、`:212-224`）；对话轮次日志沿用 `server/chat/logs.py` 既有脱敏与截断，不新增审计表或日志字段。
- **本议题改动范围**：不新增或修改产品运行代码、工具清单、权限映射、A2UI 分支、页面、接口与库结构，只补测试与验收证据（与 AC-1 相同）；AC-2 的对话线能力由上述已设计工具在合入后承担。

### 双线操作设计检查

- 页面路径 AC-1：新建接入方向导（`/providers` →「新增接入方」）两步确认落库；AC-2：接入方详情「查询余额」弹窗（查询/刷新，`ProviderBalanceDialog.tsx:201-232`、`:380-387`）与摘要面板、订阅管理额度列。
- 对话路径 AC-1：`propose_provider_upsert` / `propose_provider_set_secret` / `propose_endpoint_upsert` 表单 → 服务端完整校验 → 确认卡 → 同一变更计划/应用/审计；AC-2：用户在 ChatUI 说出接入方与「查 / 刷新套餐额度」，模型复用 #181 `query_provider_balance`（查询或 `refresh=true` 刷新）与 #191 `list_provider_balances`（按规则自动刷新过期快照），结果按 #182 派生字段与 A2UI 展示。这是只读查询加缓存/快照刷新，不写业务配置、不改钱，不需要 A2UI 表单与确认落库，与页面点击即查及 `probe_endpoint` 等读类工具先例一致。
- 共用口径：AC-1 共用 `WRITE_KINDS` + `validation.py` 校验、`config.write` / `key.write` 权限、确认与审计链路；AC-2 共用 `provider_balance.read` 权限、页面同一 `query_provider_balance` / `latest_balances` / `query_balances` 函数与模板能力判定、同一网关信封与字段白名单、同一快照表与保留清理、同一原因文案与百分比/状态规则。对话不可用时页面仍可完成全部创建与查询/刷新，无排除项。

## 取舍

- 复用同批已设计工具，不在本议题重复登记或落地：`query_provider_balance`、`list_provider_balance_history`、`query_provider_balances` 分别由 #181、#183、#184 唯一定义/落地，`list_provider_balances` 的自动刷新与派生字段由 #191/#182/#187 各自扩展；同一能力只定义一次，避免重复声明、合并冲突与计数断言互斥；代价是 AC-2 验收依赖这些设计合入，在合并后全集上核对工具清单与角色可见性（按全集/相对断言，不写死具体数量），`README.md` 与检查脚本由落地各工具的议题同步。
- 对话用读工具触发查询/刷新，不加 `propose_*` 写表单：余额与套餐额度查询归只读权限、页面点击即查，`probe_endpoint`、`provider_model_diff` 已有读类工具触发上游查询的先例；套用写表单会额外增加表单、预填、校验与确认链路。代价是查询类工具会按页面同口径写快照，需在说明与文档中如实写明。
- 不改网关适配器、模板声明与第三方报文解析：智谱、MiniMax、Kimi 套餐接口官方一手文档截至 2026-12-31 未公开核实；本议题只消费既有模板声明与适配器输出，无有效套餐、业务码失败与空额度池按既有信封展示明确原因，不新增猜测性检测。代价是若上游真实无套餐响应与现有适配器不符，需另按官方文档立设计。
- 不改页面与 HTTP 接口补派生字段：页面已满足 AC 且接口形状保持稳定；对话侧派生字段与展示由 #182 等所属议题按各自设计落地。`list_provider_balances` 保持列顺序不变，兼容 #191/#182/#187 的叠加约定。
- 不为对话建接入方新增模板读取/自动填充工具：AC-1 对话线沿用现有写表单，模板键与模板声明的协议/地址由表单字段值承载；新增工具会扩大范围并与其他创建类议题重叠。代价是对话表单需显式给出协议面与地址。

## 对钱、权限、数据结构、对外协议的影响

- 钱：无。不改计价、计费、额度规则、配额与结算；只读上游返回的余额/套餐额度并按既有观测口径写快照，查询不产生用量事件、不扣费、不影响推理路由与熔断、不自动充值。
- 权限：无新增或修改动作、角色矩阵与二次验证范围；本议题不新增或修改工具映射；复用工具（#181/#182/#191）均挂既有 `provider_balance.read`，平台超管/运维/成本管理员/内部只读可见可用，内部成员、组织角色、机器账号等不出现且直接调用在触达数据前被拒，与页面一致。
- 数据结构：无库表、列、索引与迁移变化；复用 `provider_balance_snapshots` 既有写入与保留清理，不新增存储字段或审计表。
- 对外协议：本议题不新增或修改任何工具声明、HTTP 路由、响应形状、错误码、网关协议、模板、环境变量与日志字段；对话侧变化来自同批 #181（新增 `query_provider_balance`）、#182（叠加 `quota_windows` 与可读文案）、#183（新增 `list_provider_balance_history`）、#184（新增 `query_provider_balances`）、#187（叠加 `overview`/行内摘要/`attentions`）与 #191（`list_provider_balances` 自动刷新与 `refresh` 摘要）；合并后按全集核对 `/api/chat/info` 工具清单、权限映射与角色可见数量，不写死具体数字。

## 回滚

本议题自身不改产品运行代码、工具声明、权限、接口或库结构；若仅有验收所需文档或说明改动，撤销本次提交即恢复原样。复用工具的变更与回滚按所属议题（#181/#182/#183/#184/#187/#191）各自设计执行；页面线、网关、HTTP 接口、权限与库结构不受影响。查询写入的快照与页面同表同格式，属有效历史，无需清理。

## 验证映射

| 验收条件 | 验证方式与可观察行为 |
| --- | --- |
| AC-1 | 页面线：测试环境 `/providers` →「新增接入方」选择 `kimi-coding` 与 `minimax-coding` 模板分别完成新建（需上游模型列表或模板默认模型、测试密钥），核对预览确认卡展示改动/影响面/重载，应用后接入方 `type` 为对应模板键、密钥只显示掩码/指纹、所选模型线路启用且协议面/地址等于模板声明值，变更记录与审计可查；取消、非法输入、无权限账号分别尝试确认零变化/被拒。对话线：ChatUI 分别用 `provider_upsert`（type=模板键）、`provider_set_secret`、`endpoint_upsert` 表单完成同类创建，核对表单校验、确认卡、落库结果与页面一致、密钥零回显、取消/非法/无权限零变化；人工路径按 FM-06/FM-07/FM-08 及对话面板操作留存截图、接口、库前后对照与自动化回归结果。 |
| AC-2 | 页面线：测试环境准备 `kimi-coding` 与 `minimax-coding` 接入方，可控上游返回 5 小时/周/月总额度/月编程额度（Kimi）与 5 小时/周（MiniMax）窗口，在接入方详情「查询余额」与「刷新」核对窗口文案、已用/剩余百分比、重置时间、状态、实验性标记、抓取时间与缓存标记，与接口对照；另构造模板不支持（不支持余额的模板）、无有效套餐/空额度池、上游错误与无权限账号，核对明确原因、不出现伪造 0、失败不影响推理与其他接入方。对话线：在 ChatUI 输入「查询/刷新某 Kimi 或 MiniMax 接入方的套餐额度」，复用 #181 `query_provider_balance`（含 `refresh=false/true`，返回 `unsupported_reason`/`reason_text` 与 #182 `quota_windows` 等派生字段）与 #191 `list_provider_balances`（缺失或超过 5 分钟的支持类按页面同规则自动刷新并返回 `refresh` 摘要，#182/#187 叠加字段），核对 Kimi 5 小时/周/月总额度/月编程额度与 MiniMax 5 小时/周窗口的窗口文案、已用/剩余百分比、重置时间、状态、实验性标记、抓取时间与缓存标记与页面逐项一致；刷新后 `fetched_at` 更新且 `cached=false`、页面/最新摘要/历史读到同一快照；不支持/无套餐/解析失败/空额度池展示与页面同词原因、无假 0；无 `provider_balance.read` 账号在对话看不到工具且直接调用被拒、页面被拒且无上游请求；响应与界面不含密钥、上游地址或原始响应哨兵值；合并后按全集核对工具清单与角色可见性（不写死数量）；留存接口、工具结果、快照与自动化回归结果。 |

## 人话讲解

**一句话**：让管理员在 ChatUI 里也能像页面一样，为 Kimi Coding Plan 和 MiniMax M Plan 这类订阅型接入方查询或刷新套餐额度，并把「5 小时 / 周 / 月总额度 / 月编程额度」等窗口的已用、剩余、重置时间和状态说清楚，不支持或失败时给出明确原因。

**打个比方**：页面上的「查询余额 / 刷新」是一个办事窗口，能查的人、查的上游和记的账本都是同一套；对话面板以前只能翻看上一次记下的账本快照，现在同批议题已经把对话这边的查询、刷新、窗口换算和过期自动补查都接到同一个后台办事员和同一本账本上，本议题负责核对 Kimi / MiniMax 这两家在这套窗口里显示对不对。

**具体会怎么改**：本议题不新增工具、不改页面：单接入方的查询/刷新用同批 #181 已设计的 `query_provider_balance`，最新快照查询用 #191 按页面同规则自动补查缺失或超过 5 分钟的接入方，额度的窗口名、已用/剩余百分比、状态、重置时间和原因文案用 #182 追加的派生字段；对话里余额项与套餐额度窗口分开两张表展示，刷新后页面、最新摘要和历史记录看到同一条快照。新建 Kimi / MiniMax 接入方两条线原本都走既有向导/表单、加密存密钥、确认与审计，本议题不改这部分。以上能力补齐后，本议题补测试与验收证据。

**容易混淆的地方**：对话查询不走配置写入和确认卡，它和页面点击查询一样属于只读查询加缓存/快照刷新，不扣费、不记用量、不改路由和熔断；`list_provider_balances` 按 #191 会在快照缺失或超过 5 分钟时自动访问上游并写快照，不是无条件强制刷新；能查的人仍只限原本有余额读取权限的内部角色，无权限者在对话里看不到工具，直接调用也会在碰数据前被拒；窗口百分比只在有数据时计算，缺失显示「—」，不会补 0；「月总额度」和「月编程额度」是两种不同窗口，不和货币余额混算；Kimi/MiniMax 的套餐接口官方文档尚未核实，本议题只按模板已声明能力和现有适配器输出展示，不新增猜测性解析；工具只由所属议题落地一次，本议题不重复登记，也不写死工具总数。

**总结**：复用同批已设计的对话查询工具、过期自动刷新与额度窗口格式化口径，在 Kimi/MiniMax 订阅接入方下验收 AC-1/AC-2，权限、数据、记录与页面一致，不改页面、工具、接口、权限、计费与库结构。

## 检索证据

- gh | `gh issue view 193 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body,comments` | GitHub Issue #193 | 被审故事正文 SHA-256 `11a477c30a840a21c07327c4939b2114b5c7a4891b560632c02107f62125e7fa`（与 story-review PASS 一致）；来源与双线说明注明「已实现 + 需补对话线」，需补 ChatUI 套餐额度查询/刷新与窗口展示；AC-1 两线创建、AC-2 两线查询展示；design-review 首审 FAIL（工具契约命名、重复落地与工具计数）已按统一口径修订 | 2026-12-31
- gh / git | `gh issue view 181/182/183/184/185/187/191 --repo OntologyAgent/ai-gateway`；各 `OntologyAgent/issue-*-design` 分支提交 | 同批已设计/已写设计 | 统一口径：#181 `29ed6c17` 唯一定义/落地 `query_provider_balance`（`unsupported_reason` 与 `reason_text` 并用，不叫 `reason`）；#182 `a779ddea` 在其白名单追加 `quota_windows` 与可读文案（`support_label`、`unsupported_reason_text`、`error_text`）；#183 `5f5c0fd4` 落地 `list_provider_balance_history`；#184 `c87c6e8d` 定义 `query_provider_balances`（`preset_id`、`reason_text`/`error_text`）；#185 `6d49b286` 只复用并验证 AC-3；#187 `538a0a04` 在 `list_provider_balances` 叠加 `overview`/行内摘要/`attentions`；#191 `26b23740` 扩展 `list_provider_balances` 查询时按 5 分钟规则自动刷新并加 `refresh` 摘要 | 2026-12-31
- git | `git show --stat 18f9d623`、`git log --oneline -- gateway/provider-presets.json gateway/src/balance/parsers.rs` | 仓库历史 | `18f9d623`（2026-12-23）新增 `kimi-coding`/`minimax-coding` 模板与额度适配器、向导模板页签；`19ca4285` 新增余额查询；无对话查询/刷新工具历史 | 2026-12-31
- rg | `rg -n "kimi-coding|minimax-coding|kimi_coding_quota|minimax_coding_quota" gateway/provider-presets.json gateway/src/balance/parsers.rs` | 仓库数据面 | 两模板位于 `:709`/`:942`，`balance` 声明 `:856`/`:1010`（`status=supported`、`experimental=true`、固定 url）；解析器 `parsers.rs:513`（MiniMax 5h/week）、`:570`（Kimi 5h/week/month_total/month_code）；`QuotaPool` 字段 `:42-52` | 2026-12-31
- 读文件 | `gateway/src/balance/mod.rs:23`、`:141`、`:227`、`:337`；`gateway/src/admin.rs:759-785` | 仓库数据面 | 30 秒缓存与 `refresh` 绕过；适配器确认无有效套餐返回 `status=unsupported`、`reason=no_active_plan` 且不缓存；不支持模板不出站；余额查询独立路由不进熔断 | 2026-12-31
- 读文件 | `aigateway-admin/server/system/provider_balance.py:39`、`:130`、`:161`、`:308`、`:478`、`:590`、`:698`、`:990`；`server/system/inventory_routes.py:134`、`:159`、`:184`、`:213`；`server/auth/permissions.py:73`、`:115`、`:261`、`:488-491` | 仓库管理面后端 | 能力判定与原因文案、单查/批量/最新/历史、四条余额路由与 `provider_balance.read`；main 上对话仅 `list_provider_balances` 只读快照 | 2026-12-31
- 读文件 | `aigateway-admin/server/chat/tools.py:1202-1270`、`:1268`、`:2595`、`:2889`；`server/chat/a2ui.py:1511-1568`；`server/chat/routes.py:49-64`、`:191`、`:202`、`:336`、`:406`；`server/chat/logs.py:60-108` | 仓库管理面后端 | `list_provider_balances` 白名单与「不触发上游刷新」备注；A2UI 仅拼原始窗口/剩余/上限；工具按动作裁剪、执行前复判、结果回传模型截断 4000 字符；对话日志递归脱敏 | 2026-12-31
- 读文件 | `aigateway-admin/src/lib/providerBalance.ts:267-360`、`:480`、`:619`、`:639`、`:669`、`:693`、`:1201-1240`；`src/components/app/ProviderBalanceDialog.tsx:144-176`、`:201-232`、`:279-330`、`:380-387`；`src/components/app/ProviderBalanceSummaryPanel.tsx:385-470`；`src/pages/ProviderDetail.tsx:76`、`:233-241`；`src/pages/Subscriptions.tsx:150`、`:222-242` | 仓库管理面前端 | 页面窗口文案、百分比公式、状态阈值、重置时间、缓存/实验性、不支持/失败原因、无权限不请求与订阅额度列均已实现；页面线无需改动 | 2026-12-31
- 读文件 | `aigateway-admin/src/lib/providerWizardOps.ts:150-230`；`src/components/app/ProviderWizard.tsx:138-199`、`:240-258`、`:287-327`；`aigateway-admin/server/chat/forms/config_forms.py:82`、`:103`、`:132`；`server/chat/validation.py:429`、`:457`、`:471`；`server/chat/prefills/config_prefills.py:250`、`:279`、`:311` | 仓库管理面两端 | 页面向导按模板 `preset_id` 写 `provider.upsert.type`、按模板协议/地址生成 `endpoint.upsert`；对话已有 `provider_upsert`/`provider_set_secret`/`endpoint_upsert` 表单与完整校验/预填，AC-1 创建两线现状已实现 | 2026-12-31
- rg | `rg -n "kimi-coding|minimax-coding" aigateway-admin/scripts aigateway-admin/tests` | 仓库测试与回归脚本 | `check-providers.mjs:170-190` 覆盖官方模板含两模板及 Kimi 模板选择；`check-provider-balance.mjs` 含 `minimax-coding` 样本与订阅未查询/不支持/无套餐额度/失败文案；`dualLineWriteCoverage.test.mjs:94-97`、`:179-182` 覆盖三类写表单页面入口 | 2026-12-31
- rg | `rg -n "READ_TOOLS|len\(chat_tools.READ_TOOLS\)|list_provider_balances" aigateway-admin/tests/backend aigateway-admin/scripts/check-chat.mjs aigateway-admin/scripts/check-permissions.mjs aigateway-admin/README.md` | 仓库测试与文档 | main 上读工具 54 项且多处断言计数；合并后新增工具来自 #78/#79/#181/#183/#184 等同批议题，验收按合并后全集/相对断言核对，不写死具体数字，清单与脚本由落地各工具的议题同步 | 2026-12-31
- 未核对 | 参考实现（LiteLLM / new-api / cc-switch） | 当前工作树无参考克隆 | 本设计只复用本仓库既有查询、表单与展示口径，无参考实现借鉴点，未核对 | 2026-12-31
- 外部文档 | 未调用 Context7 或官方文档 | — | 智谱 Coding Plan、MiniMax M Plan、Kimi Coding Plan 套餐额度接口官方一手文档截至 2026-12-31 未公开核实，本设计不改适配器与第三方报文 | 2026-12-31
