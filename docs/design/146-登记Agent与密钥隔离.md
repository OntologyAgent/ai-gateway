# 146 登记 Agent、管理 Agent 密钥、花费与隔离

- 关联议题：#146（需求，P2，v0.4.0 批次 3；blocked by #248）
- 被审故事正文 SHA-256：`13cd1fe7b1da7c173a5dd429aafd70ed0f4cad0a94da600ee5769737b4306f57`（故事复审第 2 轮 PASS 绑定，审核评论 https://github.com/OntologyAgent/ai-gateway/issues/146#issuecomment-8274852519 ；上一轮绑定 `435fb1c8afc2f819db351137221ec4a7247ad94f5b1737208a7867ada9c0452b` 已失效）
- 适用规范：[admin-python.md](../conventions/admin-python.md)、[frontend.md](../conventions/frontend.md)、[clean-code.md](../conventions/clean-code.md)；[rust.md](../conventions/rust.md) 不适用（不改 `gateway/`，数据面只做验收）
- 预期偏离：无

## 背景与约束

核对基准 `origin/main` `e97497bb100212fb5d90fc91b1808d85a7a4f665`（故事盘点基线 `f360dd54` 之后只有 #199 新建与改名组织，Agent 与密钥相关代码、测试未变）。按当前代码核实，Agent 登记/编辑/停用/启用/隔离、租户与编号不可改、缺失拒绝、详情聚合（名下密钥、本月估算用量、趋势、配额卡、时间线）、Agent 归属密钥签发校验、Agent 配额层级与数据面硬限、隔离/停用失败关闭均已实现：

- 网关写入：`gateway/src/admin_apply/model.rs:539-553`、`validate.rs:505-522,1264-1268`、`plan.rs:820-890`、`apply.rs:854-899`；Agent 归属签发校验 `keys.rs:407-416`。
- 数据面：每请求查身份库并校验 Agent 存在、启用且未隔离（`gateway/src/identity/store_sqlite.rs:351`、`identity/mod.rs:272,353-354`）；失败一律通用 401，原因只进身份错误事件（`identity/mod.rs:203`）；身份库写免重载（`keys.rs:530-539`）。
- 派生状态与配额：`server/core/key_status.py:105-152`（`agent_disabled` 同时覆盖停用与隔离）、`server/system/catalog_governance.py:996-1090,1251-1263`、`gateway/src/governance.rs:148-200`。
- 页面、对话与权限：`pages/Agents.tsx`、`pages/AgentDetail.tsx`、`components/app/AgentFormSheet.tsx`、`components/app/KeyFormSheet.tsx:453-470`、`server/usage/routes.py:1714-1823`、`server/chat/forms/identity_forms.py:301-345`、`server/chat/prefills/identity_prefills.py:399-448`、`server/chat/tools.py:602-643`、`server/auth/permissions.py:179,244,358-360,555-556`。

缺口（对照故事 AC 与盘点评论逐项复核）：

1. AC-2/AC-3：Agent 详情名下密钥只按 `key.enabled` 显示（`AgentDetail.tsx:104`），未体现因 Agent 停用/隔离不可用；列表 `enabled_key_count` 只数密钥自身启用（`routes.py:1741-1761`）；密钥状态文案 `agent_disabled` 只写「Agent 已停用」（`keys.ts:130`、`tools.py:71`）。
2. AC-1/AC-2：页面说明写「重载网关后生效」（`Agents.tsx:66`），与即时失败关闭矛盾；确认卡写身份对象改动「只影响归属与可见性」（`ChangeDiff.tsx:165-170`），未说明停用/隔离立即影响名下密钥认证。
3. AC-3/AC-4：无 `identity.write` 账号在 Agent 列表仍能看到勾选列与批量停用/启用条（`Agents.tsx:83-103,122,141`，对照 #136 已修的 `Users.tsx:92-93,131-134`）；详情 404 未映射为可读「未找到」（`identity.ts:170-185`、`AgentDetail.tsx:40`）；本月估算花费未明说「非账单」（`AgentDetail.tsx:83`）。
4. AC-4：页面签发表单的 Agent 编号仍为手填输入（`KeyFormSheet.tsx:453-470`），未联动已登记 Agent 与状态提示。
5. AC-2/AC-3：缺「隔离→失败→恢复→成功」「停用→失败→启用→成功」真实网关端到端断言与页面-数据面联动回归（既有 Rust 测试只覆盖失败侧 `gateway/tests/identity.rs:302-430`；浏览器脚本只翻状态 `scripts/check-identity-crud.mjs:175-206`）。

约束：在现有实现上增量收口，不推倒重写；不改四类归属模型与通用归属校验（#248）、密钥筛选/详情/编辑（#144/#145）、项目与项目密钥约束（#143）、组织/团队/项目归属规则（#140/#141/#143）；不改库结构、权限矩阵、网关二进制与数据面协议；不实现访问组/对象权限，不新增 Agent 详情对话工具。

## 方案

### 一、AC-1 登记、编辑、停用与启用：补文案、入口门控与口径

- 写链路全部沿用：页面 `AgentFormSheet` 与对话 `propose_agent_upsert/agent_disable/agent_enable` 产出同一 `agent.upsert/agent.disable/agent.enable`，经共享计划、确认、应用、审计；编号规则（小写字母、数字、`-`、`_`，最长 64）与名称最长 64 字由页面、对话校验与网关 `validate_agent` 三层一致把关（`AgentFormSheet.tsx:11-58`、`validation.py:1174-1185`、`validate.rs:505-522`）；新登记默认启用且未隔离，对话预填带出已有行现状；编号与租户建后不可改由网关拒绝（`plan.rs:831`、`apply.rs:865`）。
- 重复编号口径：按修改处理（网关同租户 upsert 更新展示名、启用、隔离；预览显示改前改后，不产生重复行；跨租户被拒）。页面新建表单的帮助文字写明「编号已登记时按修改处理，不会新建重复 Agent」；对话预填本就走整行回填，口径一致。不新增拒绝分支。
- 页面说明 `Agents.tsx:66` 改为「停用或隔离后名下密钥立即认证失败，不需要重载网关」；确认卡对含 `agent.` 的变更说明改为「Agent 的停用或隔离立即影响名下密钥认证，不删除密钥，不需要重载网关」（`ChangeDiff.tsx:165-170`）。
- 无 `identity.write` 账号隐藏 Agent 列表勾选列与批量条（沿用 `Users.tsx` 做法），行内写按钮与详情写按钮维持现有 `canWrite` 门控；只读角色仍可浏览列表与详情。审计沿用网关写前/写后快照（仅编号、租户、名称、启停、隔离），不含密钥信息。

### 二、AC-2 隔离与停用失败关闭、恢复即时生效：行为沿用，补派生展示与正向证据

- 行为不改：`agent.upsert(kill_switch)` 与 `agent.disable/enable` 只改 `agents` 行，不改写或删除 `virtual_keys`；数据面每请求直读身份库，下一请求即失败关闭或恢复，无需重载；认证失败对外统一 401、不泄露原因；失败原因仅写身份错误事件（`identity/mod.rs:203,272,353-354`、`store_sqlite.rs:351`、`keys.rs:530-539`）。
- Agent 详情派生可用状态：名下密钥改由页面读取既有 `/api/keys?agent=<id>`（复用 `_new_model_key_status`，与密钥列表/详情同一状态口径；Agent 详情可见的四个角色都有 `key.read`），状态展示为：密钥自身未启用 →「已停用」；否则 Agent 已隔离 →「因 Agent 隔离不可用」；Agent 已停用 →「因 Agent 停用不可用」；其余沿用既有状态文案。指标卡「启用中密钥」改「当前可用密钥」，按派生状态为 `active` 计数。不向 `/api/agents/{id}` 增字段。
- 密钥状态共享文案：`agent_disabled` 的枚举与判定不变，中文文案由「Agent 已停用」改为「Agent 已停用或已隔离」，在 `src/lib/keys.ts:130`、`server/chat/tools.py:71` 与 `src/lib/playgroundTrace.ts:48` 三处同一映射同步；Agent 详情在 Agent 态已知时仍显示更具体的「因 Agent 隔离/停用不可用」。
- Agent 列表与对话 `list_agents`：返回字段与取值不变；页面列头改「密钥数（可用/合计）」，Agent 停用或隔离时可用数显示 0，否则显示现有 `enabled_key_count`；A2UI `list_agents` 表（`server/chat/a2ui.py:1398-1411`）把「启用密钥数」改「可用密钥数」并按同一规则从 `enabled/kill_switch/enabled_key_count` 派生。密钥的到期、封禁、组织停用等其他不可用原因仍以密钥列表/详情为准，本故事不扩展其口径。
- 产品总监确认（2027-01-01 14:21 +08:00，https://github.com/OntologyAgent/ai-gateway/issues/146#issuecomment-8274775772 ）：允许对话只读工具 `list_agents` 的呈现层增量（同 #144 先例）——`status_text` 由「Agent 已停用」改为「Agent 已停用或已隔离」（枚举与取值不变）；A2UI `list_agents` 表「启用密钥数」改为「可用密钥数」并按现有 `enabled/kill_switch/enabled_key_count` 派生展示；页面 `keys.ts` 文案与 Agent 详情派生状态属页面展示，同样允许。条件：仅呈现层文案/列名/派生展示；返回字段名与取值、工具名、动作映射、错误格式不变；不改权限矩阵与数据面；不新增返回字段、无敏感信息；派生展示口径与现有字段一致（不改变判定）。
- 证据补齐：真实网关上验证隔离→下一请求 401 且上游零请求→恢复隔离→下一次 200；停用→启用同理；其他 Agent 与非 Agent 密钥不受影响；隔离/停用前后密钥行、归属与明文不变；审计无明文；页面状态与接口、数据面联动纳入浏览器回归与人工验收步骤。

### 三、AC-3 详情、估算口径与权限边界

- 详情区块沿用现有实现：基础信息、启停与隔离状态、名下密钥（编号、团队、项目、当前可用状态）、本月估算花费与调用数、未计价令牌、近 7 天趋势（`EntityUsageTrend kind="agent"`）、Agent 配额卡（`EntityQuotaCard`）、活动时间线。估算卡片保持「估算」标签并补「估算口径，非账单」提示（`AgentDetail.tsx:83`），不写成计费或账单。
- 读取权限与失败关闭沿用：Agent 列表与详情只对不受组织范围限制角色可见，绑定组织管理员列表为空、详情 404（`routes.py:1726-1728,1775-1777`）；为 `agent_not_found` 补可读中文错误映射（对照 `user_not_found` 做法），Agents 与 AgentDetail 错误态统一使用映射，不渲染空列表/空详情、不泄露存在性。
- 配额配置：入口按现有 `quota.write` 独立门控（平台超管、成本管理员可见），成本管理员可从 Agent 详情配置 Agent 作用域配额；写入沿用 `quota.upsert` 及 Agent 存在且启用校验、层级校验与 `quota` 审计分类；配额变更按既有链路提示并在应用后自动重载，验收时等重载完成后发请求验证硬限拒绝与上游零请求。Agent 管理写入口仍归 `identity.write`，两者互不牵连。

### 四、AC-4 Agent 归属签发约束、配额层级与权限边界

- 约束与配额沿用：网关预览与应用均校验 Agent 存在、启用且未隔离（`keys.rs:407-416`），错误文案保持「Agent 不存在：…」「Agent 已停用或被隔离，不能签发密钥：…」；一次性明文只出现一次、二次验证与即时认证沿用既有链路（#244/#249/#248）；密钥配额不超过 Agent 层上限由 `_check_quota_hierarchy` 的 key→agent 与 agent→keys 双向校验在预览拒绝并指明冲突；Agent 作用域配额在数据面与组织/团队/用户/团队成员/项目/密钥层共同判定，硬限拒绝且上游零请求（`governance.rs:148-200`）。Agent 是租户级实体、没有上级组织列，Agent 配额没有上级层，只约束其下层密钥配额。
- 页面签发表单（`KeyFormSheet`）：Agent 归属字段改为选择已登记 Agent。仅 `permissions.scope === "tenant"` 的账号（能签发 Agent 密钥的平台超管）读取 `/api/agents` 生成选项，选项显示名称、编号与状态：启用中 / 已停用，不可签发 / 已隔离，不可签发；停用、隔离的 Agent 仍可选中提交，不在表单提前拦掉，由预览/应用阶段网关拒绝并给出原因、零落库、不返回明文（沿用 #143「不提前拦、保证可验证预览拒绝」）。不存在编号由对话平铺填写或直接提交触发同一预览拒绝。Agent 清单读取失败时该字段退回手填输入，不阻断表单与预览校验。
- 对话线保持 #248 已审口径：`key_create` 平铺字段不变，`propose_key_create` 的 Agent 编号仍手填；预览与应用共用同一网关校验与错误文案，不新增联动字段或工具。
- 权限边界（按需求设计QA 判定与修订后 AC-4）：签发归 `key.write`，Agent 管理写归 `identity.write`；无任何 Agent 或密钥写权限的账号（既无 `key.write` 也无 `identity.write`，如运维、成本管理员、内部只读、内部成员、无绑定组织成员等）页面看不到 Agent 登记/编辑/停用/隔离入口与 Agent 归属签发入口，对话无 `propose_key_create` 写表单，直接提交由权限矩阵拒绝且零变化。具备既有密钥写权限的绑定组织管理员按 #248 已审口径与 `change_flow.py:338` 在本绑定组织内可签发 Agent 归属密钥（必须指定所属组织），本故事不收紧该权限；因 Agent 清单只对不受限角色可见（AC-3），其 Agent 字段保持手填并经受预览校验。
- 同批共享契约：#248 的四类归属、字段形状、通用校验与对话平铺字段不变；#144 的密钥筛选/详情/状态共用同一状态映射与文案；#143 在 `KeyFormSheet` 的团队/项目/模型分支不动，本设计仅改 Agent 归属分支并保留 `key-agent` 标识与既有校验文案，避免既有断言漂移；#145/#140/#141/#137/#138/#139 不在本设计内。

## 取舍

- 不改网关、库表、管理面 HTTP 响应字段与对话工具返回字段形状：数据面失败关闭、归属校验与配额层级已满足 AC-2/AC-4，缺口集中在派生展示、文案、表单联动、入口隐藏与端到端证据；新增字段或改返回形状会扩大协议面并需跨批统一，对话只读 Agent 列表仅做产品总监确认的呈现层增量。
- Agent 详情复用 `/api/keys?agent=` 而非给 `/api/agents/{id}` 增状态字段：沿用 `_new_model_key_status` 单一来源，页面、接口与数据面一致；Agent 列表因没有逐键状态，只用现有字段派生 Agent 视角可用数。
- 页面 Agent 选项不预拦停用/隔离 Agent：保证预览能验证网关拒绝原因与零落库（沿用 #143 先例），表单只消除盲猜；对话保持平铺字段，避免与 #248 冲突。
- 绑定组织管理员签发入口不按 `identity.write` 收紧：保持 #248 已审口径与现有权限行为，避免在本故事内改权限契约；无任何 Agent 或密钥写权限账号的隐藏与拒绝仍完整覆盖。
- 重复编号按现有 upsert 修改处理：与对话预填与网关语义一致，预览呈现改前改后；如需改为拒绝另报产品口径。
- 不改权限矩阵、不新增 Agent 写操作敏感二次验证、不新增 Agent 详情对话工具：与故事「不做什么」一致。

## 对钱、权限、数据结构、对外协议的影响

- 钱：不改计价、计费、额度算法与配额层级；Agent 作用域配额与密钥≤Agent 层级校验、硬限拒绝沿用现有实现；不改账单、成本重算或导出；花费仍按最新模型价格估算，非账单。
- 权限：不改 8 角色 × 动作矩阵、路由动作映射、绑定范围规则与敏感操作清单；仅页面按现有 `identity.write` 补隐藏 Agent 批量选择入口，配额写入口继续按 `quota.write` 独立门控；绑定组织管理员签发 Agent 归属密钥的既有范围规则不变。
- 数据结构：无库表、列、迁移与存量数据变化；只读既有 `agents`、`virtual_keys`、配额与审计数据。
- 对外协议：不改 HTTP 路由、参数、响应字段名与取值（含对话工具返回字段）、错误码、op 字段、工具名、动作映射、错误格式、环境变量与日志字段；不新增返回字段、不含敏感信息。经产品总监确认（2027-01-01 14:21 +08:00，https://github.com/OntologyAgent/ai-gateway/issues/146#issuecomment-8274775772 ），允许对话只读工具 `list_agents` 的呈现层增量：`status_text` 文案由「Agent 已停用」改为「Agent 已停用或已隔离」（枚举与取值不变）；A2UI `list_agents` 表「启用密钥数」改为「可用密钥数」并按现有 `enabled/kill_switch/enabled_key_count` 派生展示；页面 `keys.ts` 文案与 Agent 详情派生状态同样允许。确认条件：仅呈现层文案/列名/派生展示；返回字段名与取值、工具名、动作映射、错误格式不变；不改权限矩阵与数据面；不新增返回字段、无敏感信息；派生展示口径与现有字段一致（不改变判定）。其余展示变化仅限已审 AC：Agent 详情名下密钥与可用数改用现有 `/api/keys?agent=` 与既有派生状态；Agent 列表可用密钥数按现有字段派生；页面签发表单 Agent 字段由手填改选择但提交的 `agent_id` 与 `key.create` 形状不变；无 `identity.write` 账号隐藏批量选择入口。不改库结构与权限契约。

## 回滚

回退本次提交即恢复原页面文案、入口显隐、Agent 选择控件与状态展示；无库表、迁移、配置或网关改动，无数据清理；已登记 Agent、密钥、配额与审计不受影响。

## 双线操作设计检查

- 页面路径：`/agents`（FM-30）登记、编辑、停用/启用、隔离/恢复与批量启停；`/agents/:id`（FM-31）详情、名下密钥派生可用状态、估算花费、趋势、配额卡与时间线；`/keys`（FM-20）签发时选择 Agent 归属。写操作统一走 `PlanApplyDialog` → `/api/change/plan` → 二次验证（敏感操作时）→ `/api/change/apply` → 网关二进制；Agent 状态写免重载，配额写自动重载。
- 对话路径：ChatUI `list_agents` 查列表；`propose_agent_upsert/agent_disable/agent_enable` 出表单登记、改名、停用/启用、隔离/恢复；`propose_key_create` 平铺字段填写 Agent 编号签发；同样经共享预览、确认、权限、审计与落库，不新开旁路。
- 共用与边界：两线共用同一组 op、网关校验、权限矩阵、变更计划/应用、审计与状态推导；页面表单与选择控件只是展示增量；页面可完成全部操作，是兜底入口；Agent 详情、花费、趋势、配额与时间线为页面能力，不新增对话详情工具（与故事「不做什么」一致）。

## 验证映射

验证方式与测试名由测试工程师在 `docs/test/146-*.md` 中确定；下表只写落点与可观察行为。

| 验收条件 | 落点与可观察行为 |
| --- | --- |
| AC-1 | 页面 FM-30 与 ChatUI `propose_agent_upsert/agent_disable/agent_enable` 对照：新建（默认启用未隔离）、改名、停用/启用、隔离/恢复；编号与名称规则、非法编号/超长名称/不存在对象预览拒绝且零落库；重复编号按修改处理且无重复行；编号与租户不可改；取消预览零变化；页面与对话结果一致；无 `identity.write` 账号看不到新建/编辑/停用/隔离与批量入口，直接提交被拒零变化；审计可查且无敏感信息。 |
| AC-2 | 真实网关端到端与页面/接口对照：隔离后名下全部密钥下一请求 401、上游零请求、响应不泄露原因；其他 Agent 与非 Agent 密钥不受影响；Agent 列表/详情显示已隔离，详情名下启用密钥显示「因 Agent 隔离不可用」、可用数正确；恢复隔离后下一次请求 200；停用→启用同理；全程不需要重载；隔离/停用前后密钥行、归属与可用明文不变；审计无明文；对话 `list_agents` 的 `status_text` 文案「Agent 已停用或已隔离」与 A2UI「可用密钥数」列（停用/隔离时为 0、恢复后还原）与页面一致，工具名、返回字段名与取值不变。 |
| AC-3 | 页面 FM-31 与接口对照：基础信息、启停与隔离状态、名下密钥及当前可用状态（含因 Agent 停用/隔离不可用）、本月估算花费/调用数明确标注估算非账单并含未计价令牌、近 7 天趋势、Agent 配额用量与时间线；有 `quota.write` 账号配置 Agent 配额并留审计，硬限后下一请求被拒且上游零请求（配额变更按既有链路自动重载后验证）；绑定组织管理员列表为空、详情显示可读未找到且不泄露存在性；无身份写权限账号无写入口且直接提交被拒零变化；响应与页面无密钥明文或敏感凭据。 |
| AC-4 | 页面 FM-20 与 ChatUI `propose_key_create`：Agent 选项列出已登记 Agent 并标注状态；启用未隔离可签发并落库 Agent 归属，明文只出现一次且可立即认证；停用、隔离、不存在 Agent 在预览被拒并给原因、零落库、不返回明文；密钥配额超过 Agent 层上限在预览被拒并说明冲突；Agent 配额层级生效，硬限拒绝且上游零请求；无任何 Agent 或密钥写权限账号无签发入口、直接提交被拒零变化；具备既有密钥写权限的绑定组织管理员按 #248 仍可在绑定组织内签发 Agent 归属密钥；成功操作审计可查且无敏感信息。 |
| 独立验收 | 汇总 AC-1 至 AC-4 证据：两线完成 Agent 登记与维护、隔离/停用与恢复的即时失败关闭、详情与估算/趋势/配额/时间线展示、Agent 归属签发约束与配额层级、权限与可见性边界。 |

## 人话讲解

**一句话**：Agent 的登记、隔离、详情和 Agent 密钥的大部分能力已经在，这次把「停用或隔离后名下密钥到底还能不能用」在页面上说清楚、把签发时的 Agent 编号从手填改成可选的登记清单，并补上失败关闭与恢复的端到端证据。

**打个比方**：Agent 像公司里一个独立工位，密钥是发出去的钥匙。以前工位被贴封条（隔离）或关门（停用）后，钥匙实际已经刷不开门，但工位详情页还只显示「钥匙本身没吊销」，列表也照样写「启用中」，签发新钥匙时还得靠人手敲工位编号去猜。这次把页面改成如实显示：钥匙本身停用就是「已停用」，工位被封条封着就是「因 Agent 隔离不可用」，工位关门就是「因 Agent 停用不可用」；钥匙页和对话里也统一写「Agent 已停用或已隔离」。签发钥匙时，平台超管直接从已登记工位清单里挑，清单上标明哪些停用或隔离（选了也会在预览被拦下并说明原因）。

**具体怎么改**：Agent 列表页去掉「重载网关后生效」的错误提示，改成「立即认证失败，不需要重载」；确认卡写明停用/隔离会立刻影响名下密钥认证，不删钥匙。列表的密钥数改成「可用/合计」，隔离或停用时可用显示 0；详情页的「启用中密钥」改成「当前可用密钥」，名下密钥表格直接按真实可用状态显示。没有身份写权限的账号不再在列表里看到勾选和批量停用/启用按钮；访问不存在或无权的 Agent 详情时显示「未找到该 Agent」而不是英文错误码；本月花费卡补一句「估算口径，非账单」。签发密钥选 Agent 归属时，平台超管看到的是已登记 Agent 下拉清单和状态标注，停用/隔离的 Agent 仍能选中提交，由预览阶段拒绝并给原因、零落库；绑定范围的组织管理员看不到 Agent 清单，仍手填编号并同样经预览校验。Agent 登记/改名/启停/隔离、网关校验、配额配置和硬限拦截、权限矩阵、库表与接口字段都不改。

**容易混淆的地方**：隔离和停用只改 Agent 自己的开关，不会去逐把停用密钥，恢复后原来那批钥匙立刻能用，不需要重启或重载网关；配额配置不一样，它按现有链路需要网关重载，应用后会自动重载。Agent 列表的「可用密钥数」只看密钥自身启用且 Agent 启用未隔离；密钥过期、封禁等其他不可用原因仍看密钥列表和详情页。重复编号新建不是拒绝，而是按修改处理（同租户更新展示名、启用、隔离，预览里能看到改前改后）。绑定组织管理员仍可按 #248 已审口径在本组织内签发 Agent 归属密钥，本故事没有收紧这个权限；没有任何 Agent 或密钥写权限的账号才完全看不到相关入口。对话只读 Agent 列表的状态文案与「可用密钥数」列是经产品总监确认的呈现层增量，返回字段与取值、工具名、动作映射都不变。

**总结**：在现有已实现能力上补页面派生状态、文案、无写权限入口隐藏、签发 Agent 选择、对话只读 Agent 列表经确认的呈现层增量与端到端验证，不动网关、库结构、权限矩阵与接口返回字段。

## 检索证据

- gh | `gh issue view 146 --repo OntologyAgent/ai-gateway --json title,body,labels,comments` | GitHub Issue #146 | 故事首审 PASS 正文 SHA-256 `435fb1c8afc2f819db351137221ec4a7247ad94f5b1737208a7867ada9c0452b`（已被第 2 轮复审取代）；盘点评论 8274190014 列出缺口；首审 PASS 评论 8274311335 | 2027-01-01
- gh | `gh api repos/OntologyAgent/ai-gateway/issues/comments/8274764344`；`gh api repos/OntologyAgent/ai-gateway/issues/comments/8274775772` | GitHub Issue #146 评论 | design-review 首审 FAIL（问题 1：对话只读 `list_agents` 呈现增量未取得产品总监确认）；待裁决点 1 认可 AC-4 按「无任何 Agent 或密钥写权限账号」口径、绑定组织管理员按 #248 不收紧；产品总监 2027-01-01 14:21 +08:00 确认 8274775772 允许对话只读工具 `list_agents` 呈现层增量及全部条件（仅呈现层文案/列名/派生展示；返回字段名与取值、工具名、动作映射、错误格式不变；不改权限矩阵与数据面；不新增返回字段、无敏感信息；派生口径与现有字段一致） | 2027-01-01
- gh | `gh issue view 146 --repo OntologyAgent/ai-gateway --json body`；`gh api repos/OntologyAgent/ai-gateway/issues/comments/8274852519` | GitHub Issue #146 | 产品经理按产品总监确认修订故事（AC-4 措辞对齐「无任何 Agent 或密钥写权限账号」并写明绑定组织管理员按 #248 保持；补记对话呈现层增量）；修订后规范化正文 SHA-256 `13cd1fe7b1da7c173a5dd429aafd70ed0f4cad0a94da600ee5769737b4306f57`；story-review 复审第 2 轮 PASS 绑定该哈希（原 435fb1c8 失效）；正文末尾设计文档链接栏随本次提交更新 | 2027-01-01
- gh | `gh issue view 248 --repo OntologyAgent/ai-gateway --json title,body,labels,comments`；`gh pr view 473 --repo OntologyAgent/ai-gateway --json files` | GitHub Issues/PR | #248 设计「不需要设计」PASS 评论 8270359965：四类归属、对话保持平铺字段、纯团队不收口；#248 PR #473 仍 OPEN，改动只含测试与前端小修 | 2027-01-01
- git | `git fetch origin main && git rev-parse origin/main && git log --oneline f360dd54..origin/main` | 仓库主线 | 核对基线 `e97497bb100212fb5d90fc91b1808d85a7a4f665`；`f360dd54` 之后仅 #199 组织新建改名 | 2027-01-01
- 读文件 | `/Users/luofisher/.orca/process-rules/design.md`、`workflow.md`、`requirements.md`、`test-plan.md` | 本机流程规则真源 | 设计触发条件、结构、双线检查、人话讲解、验证映射不写测试名、送审前判定口径与契约确认、流程与文档边界 | 2027-01-01
- 读文件 | `docs/conventions/README.md`、`admin-python.md`、`frontend.md`、`rust.md`、`clean-code.md` | 仓库工程规范 | 写操作只走计划/应用/审计、失败关闭、页面四态与写入口门控、简单克制；本设计不改 `gateway/` | 2027-01-01
- 读文件 | `docs/design/136-内部用户目录与用户详情.md`、`137-内部用户新建编辑停用与启用.md`、`138-用户详情管理登录账号与认证动作.md`、`139-管理组织成员关系与最后管理员保护.md`、`143-维护项目与项目密钥约束.md`、`144-按归属类型管理密钥.md`（137/138/139/143/144 读自同批工作树待审稿） | 同批设计先例与共享契约 | #136 只读账号隐藏批量入口与 `*_not_found` 文案映射；#143 `KeyFormSheet` 不提前拦、保证可验证预览拒绝；#144 共享状态映射与 `list_keys` 文案口径；#248 四类归属与平铺字段 | 2027-01-01
- rg | `rg -n "重载网关后生效|BatchActionBar|enabled_key_count|密钥数（启用中" aigateway-admin/src/pages/Agents.tsx` | 管理面前端 | `Agents.tsx:66` 文案错误；`:83-103,122,141` 勾选与批量条未按 `canWrite` 隐藏；`:128` 列头「启用中/合计」 | 2027-01-01
- rg | `rg -n "启用中密钥|本月估算花费|StatusBadge tone|fetchAgentDetail" aigateway-admin/src/pages/AgentDetail.tsx` | 管理面前端 | `AgentDetail.tsx:80,83,104` 只数/显示 `key.enabled`，估算提示未写非账单；`:40` 错误态直接显示原始错误 | 2027-01-01
- rg | `rg -n "IDENTITY_ERRORS|user_not_found|agentStatusText" aigateway-admin/src/lib/identity.ts`；`rg -n "agent_disabled" aigateway-admin/src/lib/keys.ts aigateway-admin/src/lib/playgroundTrace.ts aigateway-admin/server/chat/tools.py aigateway-admin/server/core/key_status.py` | 管理面前后端 | `identity.ts:170-185` 无 `agent_not_found`；`key_status.py:151-152` 停用与隔离同判 `agent_disabled`；三处文案均为「Agent 已停用」 | 2027-01-01
- rg | `rg -n "agent|Agent" aigateway-admin/src/components/app/KeyFormSheet.tsx` | 管理面前端 | `KeyFormSheet.tsx:40-46,219-299,453-470` Agent 归属为手填输入，未取 Agent 清单；`fetchUsers/fetchTeams/fetchProjects` 已按范围加载 | 2027-01-01
- rg | `rg -n "def agents|def agent_detail|scope.get\\(\"unrestricted\"\\)|WHERE agent_id" aigateway-admin/server/usage/routes.py` | 管理面后端 | `routes.py:1715-1763` 列表计数只数 `enabled`；`:1767-1823` 详情密钥行无派生状态；非不受限范围返回空列表/404 | 2027-01-01
- rg | `rg -n "agent_upsert|agent_disable|agent_enable|prefill_agent" aigateway-admin/server/chat/forms/identity_forms.py aigateway-admin/server/chat/prefills/identity_prefills.py aigateway-admin/server/chat/validation.py` | 管理面后端 | 对话 Agent 写表单、整行预填、新对象默认启用未隔离、编号/名称校验已实现（`identity_forms.py:301-345`、`identity_prefills.py:399-448`、`validation.py:1174-1185`） | 2027-01-01
- rg | `rg -n "Agent 不存在|Agent 已停用或被隔离|reload_required = false|kill_switch" gateway/src/admin_apply/keys.rs gateway/src/admin_apply/plan.rs gateway/src/admin_apply/apply.rs gateway/src/identity/mod.rs gateway/src/identity/store_sqlite.rs` | 数据面 | Agent 写入与不可改/不存在校验（`plan.rs:820-890`、`apply.rs:854-899`）；签发校验（`keys.rs:407-416`）；免重载（`keys.rs:530-539`）；每请求查库与失败关闭（`store_sqlite.rs:351`、`identity/mod.rs:272,353-354`） | 2027-01-01
- rg | `rg -n "_check_quota_hierarchy|配额对象 Agent|registry.quota\\(\"agent\"|agent_quota_layer" aigateway-admin/server/system/catalog_governance.py gateway/src/governance.rs gateway/tests/governance.rs` | 钱与配额 | 密钥≤Agent 与 Agent 改配查下层（`catalog_governance.py:996-1090,1251-1263`）；Agent 配额对象校验（`:1361-1370`）；数据面 Agent 层与硬限（`governance.rs:148-200`、`tests/governance.rs:287-310`） | 2027-01-01
- rg | `rg -n "Agent\\\\.upsert|agent\\\\." aigateway-admin/server/auth/permissions.py`；`rg -n "is_org_admin|explicit_org" -C 3 aigateway-admin/server/system/change_flow.py` | 管理面权限 | `agent.*` 归 `identity.write`、`key.create` 归 `key.write`、`quota.upsert` 归 `quota.write`（`permissions.py:179,307,338,358-360`）；组织管理员签发个人或 Agent 密钥须指定所属组织（`change_flow.py:331-345`） | 2027-01-01
- 读文件 | `aigateway-admin/scripts/check-identity-crud.mjs:175-206`；`gateway/tests/identity.rs:302-430`；`gateway/src/admin_apply/tests/agent_write_tests.rs:44`、`key_ownership_tests.rs:193`；`aigateway-admin/tests/backend/test_identity_model_api.py:188`、`test_identity_key_write_forms.py:380` | 既有测试 | 页面/接口状态翻与 Agent 写落库已有覆盖；Rust 身份测试只覆盖 Agent 失败侧，恢复正向与页面-数据面联动缺证据 | 2027-01-01
- 参考实现 | 未读取主检出 `reference/litellm`、`reference/new-api`、`../cc-switch` | 本机参考克隆 | 本设计只调整本仓库既有展示、文案、表单接线与验收证据，不改数据面算法或外部协议，未引用参考实现 | 2027-01-01
