# 235 写操作统一确认卡与确认层

- 关联议题：#235（需求，P1，v0.3.0）
- 适用规范：[admin-python.md](../conventions/admin-python.md)、[frontend.md](../conventions/frontend.md)、[clean-code.md](../conventions/clean-code.md)
- 预期偏离：19 类独立写操作沿用各自既有管理面执行路径，不并入 `/api/change/*`；其确认前预览是只读投影而不是网关 dry-run。其余无偏离。

## 背景与约束

结论：保留每条写操作的既有受控执行路径，在其前加一层服务端只读确认投影、两条线共用的确认卡、执行前一次性确认令牌与统一确认审计。三项信息由服务端单点生成，缺项时页面、对话与直接调用接口都不可确认；取消零变化。

- 按 AC-1 至 AC-3。计划链路（54 类写表单）已有 `PlanApplyDialog.tsx:163-175,299-334` 的三项确认卡、缺项禁用、敏感操作二次验证、重载失败区分与重试、取消零变化；三项取自 `report.changes`、`_estimate_impact`（`impact.py:235-300`）与 `reload_required`。
- 盘点列出的 20 类独立确认写操作（`forms/__init__.py:7-82`、`chatFormOps.ts:360-385`）：账号 6（`account_create/disable/enable/role/invite/reset_password`）、`backup`、`reload`、`tracking_run`、`tracking_proposal_ignore/reject`、告警 6（`alert_channel_upsert/rule_upsert/silence_add/silence_end/event_ack/evaluate`）、`cost_allocation_run`、`subscription_lifecycle_run`、`model_sync`。其中 19 类调管理面独立 API（`alerts.py:1450-1630`、`auth/routes.py:579-1040`、`system/routes.py:97`、`gateway_routes.py:90`、`tracking/api.py:560/598/743/748`、`pricing/routes.py:667/902`）；`model_sync` 的检测接口只读，实际新增线路仍走 `/api/change/plan → apply` 与计划卡。
- 缺口：19 类没有三项确认信息与统一确认规则；ChatUI 中告警、成本分摊、跟踪运行在表单提交后直接执行（`AgentPanel.tsx:136-206`）；页面告警保存/确认、立即备份、重载、成本重算等直接调 API，账号/备份/重载/生命周期对话框只写操作说明；计划链路缺项只靠前端禁用确认按钮（`PlanApplyDialog.tsx:320`），`/api/change/plan` 仍签发 `change_token`（`change_routes.py:144-170`）；告警、备份、成本分摊缺少统一确认留痕。
- 约束：不改各写操作底层业务规则与既有执行逻辑；不把账号、备份等强行改网关落库；不改敏感操作清单（#240 另行扩充）；不改价格/订阅/密钥确认卡已有字段与文案；不新增写操作种类、不直接写库、不新增旁路。

## 方案

### 1. 统一确认模型（三项信息，服务端单点生成）

统一返回 `confirm = {what, model_groups, reload, confirmable, missing}`，两条线原样渲染、不自造文案：

- `what`（改了什么）：计划类由 `report.changes` 与既有操作名称按现有格式拼接；独立类由按 kind 的动作描述符依据目标与非敏感参数生成（如「停用告警规则 r1：启用 → 停用」「执行一轮订阅生命周期检查：检查 N 个订阅」）。目标或现状读不到、无法组成描述时为空并记入 `missing`。
- `model_groups`（影响哪些模型组）：计划类复用 `_estimate_impact` 与 `impact.ts:19-51` 的「不涉及」分类规则，把分类收敛到服务端统一产出模型组名单或「不涉及（原因）」；用量库/登记库不可读时为空并记入 `missing`。独立类按操作语义取可信来源：账号、备份、重载、跟踪、告警、成本分摊只触达管理库或只读探测，不改登记库选路 →「不涉及（原因）」；订阅生命周期只读读取 `list_subscriptions`、登记库快照与 `disable_ops_for_holding`（`lifecycle.py:271-340`），列出本轮候选订阅绑定线路对应的模型组并注明「仅在上游判定失效并停用线路时」，无候选或未绑定线路 →「不涉及（原因）」，读取失败 → 空 + `missing`。
- `reload`（是否需要重载）：计划类取 `report.reload_required`；独立类按动作描述符：重载 →「需要（本次即执行重载）」；订阅生命周期 → 候选订阅存在已启用的可停用线路时「需要（执行时若有订阅失效停用线路会自动重载）」否则「不需要重载」；其余 →「不需要重载（不涉及网关快照）」；无法判定 → 空 + `missing`。
- 缺项与取消：任一项缺失或 `confirmable=false` 时确认按钮禁用并显示 `missing` 原因，服务端不签发确认令牌；预览与令牌仅存内存，不落库、不写审计、不调网关；取消或关闭不调用执行接口，零变化。
- 二次验证：沿用现有判定与流程，不改 `SENSITIVE_CHANGE_OPS`（`main.py:326`）。计划类继续 `/api/auth/reauth` + `change_token` 绑定；独立类沿用路由既有二次验证（生命周期 scope、重置密码管理员口令）。确认卡按 `reauth.required` 显示当前密码输入，未填或错误时禁用/服务端 403，未验证零变化。

### 2. 独立确认类接入（19 类独立 API + 模型同步）

| 分组（kind 数） | 页面入口 | ChatUI 入口 | 执行路径（不变） | 三项投影 | 二次验证 |
| --- | --- | --- | --- | --- | --- |
| 账号 6 | 账号卡片 / 用户详情 | `AccountActionDialog` 替换为统一确认卡 | `/api/auth/accounts*`（管理库） | 改了什么=账号动作与目标；模型组=不涉及（登录账号不改模型组）；重载=不需要 | 重置密码沿用管理员口令校验 |
| 备份 1 | 系统信息·数据库备份 | `BackupConfirmDialog` 替换 | `/api/system/backups`（网关 `admin backup`） | 改了什么=立即备份四个库；模型组=不涉及；重载=不需要 | 无 |
| 重载 1 | 网关状态卡 | `ReloadConfirmDialog` 替换 | `/api/gateway/reload`（网关重载） | 改了什么=让网关重载当前登记库快照；模型组=不涉及（不改配置）；重载=需要（本次即执行） | 无 |
| 跟踪运行 1（含单源重试） | 上游跟踪页 | 表单提交改为统一确认卡 | `/api/tracking/run`、`.../sources/{s}/retry` | 改了什么=运行范围；模型组=不涉及（只生成运行与提案）；重载=不需要 | 无 |
| 跟踪提案 2 | 提案面板 | `TrackingDecisionDialog` 替换 | `/api/tracking/proposals/{id}/ignore|reject` | 改了什么=忽略/驳回提案与理由；模型组=不涉及；重载=不需要 | 无 |
| 告警 6 | 告警与通知页 | 表单提交改为统一确认卡（不再直接执行） | `/api/alerts/*`（管理库） | 改了什么=渠道/规则/静默/确认/评估动作与目标；模型组=不涉及（告警配置不影响选路）；重载=不需要 | 无 |
| 成本分摊 1 | 成本分摊页 | 表单提交改为统一确认卡（不再直接执行） | `/api/costs/allocation/run` | 改了什么=重算账期分摊草稿；模型组=不涉及；重载=不需要 | 无 |
| 订阅生命周期 1 | 订阅页 | `ChatLifecycleDialog` 改为统一确认卡 | `/api/subscriptions/lifecycle/run` | 改了什么=本轮检查候选数与动作语义；模型组=候选绑定线路的模型组（可能影响）或不涉及；重载=按候选线路判定 | 沿用生命周期二次验证 |
| 模型同步 1 | 接入方详情 | `ProviderModelSyncDialog` 选择后转计划卡 | 检测只读；写入走 `/api/change/plan → apply` | 由计划投影给出三项（计划卡改用共享确认组件） | 沿用计划链路 |

- 新增只读 `POST /api/confirm/preview`：会话必需；按 kind 复用执行路由的权限动作判定（`permissions.py:280-360`、`_check_ops_permission`，不新增动作）；把请求归一为动作描述符（kind + target + 非敏感规范化参数），字段级校验复用 #237 的定义（未合入前由执行层既有校验兜底，本层只拒未知 kind 与缺目标）；仅在 `confirmable=true` 时签发内存一次性 `confirm_token`（TTL 600s，绑定账号、会话、kind、target 与参数摘要）；不写库、不写审计、不调网关。
- 19 条独立写路由在会话与权限检查之后、执行之前统一调用确认门禁：校验并消费请求头 `X-Confirm-Token`，失败返回 403/422（`confirm_required`、`confirm_invalid`、`confirm_expired`、`confirm_scope_mismatch`、`confirm_consumed`），不进入执行；通过后原路由逻辑、事务、返回不变。令牌一次性使用，失败重试重新预览；口令、密钥等敏感字段不进令牌摘要与审计。
- 计划链路：`/api/change/plan` 响应新增 `confirm`，`confirmable=false` 时不再生成 `change_token`、不写入待应用计划，`/api/change/apply` 无法执行，补上缺项只靠前端禁用的缺口；`report.ok=false`、变更原因必填等既有规则不变。

### 3. 两条线共用同一套确认、权限、校验与审计

- 对话路径（ChatUI）：A2UI 表单 → `POST /api/confirm/preview`（计划类 `POST /api/change/plan`）→ 共享确认卡 → 按需 `/api/auth/reauth` 或既有二次验证 → 带 `X-Confirm-Token` 调既有独立路由（计划类 `POST /api/change/apply`）→ 结果卡。`chatFormOps.ts` 20 个独立 kind 不再返回直接执行结果，统一产出动作描述符；`AgentPanel` 删除表单提交后直接执行告警/成本/跟踪运行与各自手写确认框文案。计划类仍走 `PlanApplyDialog`，改用共享确认组件与服务端 `confirm`。
- 页面路径：告警页、系统备份/重载、账号卡片/用户详情、上游跟踪页、成本分摊页、订阅页、接入方详情在提交或点击后调同一 preview，打开同一 `ActionConfirmDialog`/确认卡，确认后带令牌调同一执行接口；页面只依赖管理面 HTTP API，对话未配置或不可用时全部写操作照常完成。
- 共用项：同一预览与字段规则（归 #237）、同一权限判定与执行复核、同一三项文案、同一二次验证、同一执行接口、同一确认审计与既有领域审计；两条线只差触发入口，不写两套规则、不新增写旁路。

### 4. 统一确认审计

- 共享门禁在确认执行后向既有 `admin_auth_events` 写一条 `write_confirmed` 事件（沿用 #118 用该表记管理操作审计的做法，`store.py:2323-2370`）：`actor_id`、`source_ip`、`user_agent`、`method=kind`、`result`、`detail={kind,target,what,model_groups,reload,execution_ref,reload_ok}`；不记口令、密钥、令牌与密文。计划类由 `/api/change/apply` 写，独立类由确认门禁写；两条线走同一执行入口，记录一致。
- 既有领域审计不变：`admin_changes`（含重载）、`pricing_changes`、`tracking_events/runs`、账号/权限事件、告警与成本表操作者字段继续写入。`GET /api/changes` 按现有 `permission_changes` 方式合并该事件只读投影（按 kind 映射到既有分类并遵守 `audit_filter`），`GET /api/auth/events` 也可查；不新增审计接口。

### 5. 与相邻议题边界

- #243（并入 #236）：三项定义、缺项禁用、重载失败区分与身份「不涉及」沿用现有；本设计补服务端缺项拦截与 19 类独立操作接入，三项投影由本层单点提供，#243 按同一投影验收，不各写一套。
- #237：字段规则、表单规格与校验接口归 #237；确认预览与门禁复用其入口，不重复实现字段校验，也不依赖其先合入。
- #240：敏感清单扩充由 #240 改 `SENSITIVE_CHANGE_OPS`；本设计只读取既有判定并展示，不改清单。
- #233/#227/#118：对话通道流式、错误收尾、日志查看不受影响，不改 `/api/chat` SSE 与日志写入。

## 取舍

- 保留 19 类既有执行路径并加统一确认层，不把账号、备份等并入 `/api/change/plan → apply`：故事明确不许强行改网关落库，避免为管理库操作新增网关 op 或改业务规则；代价是多一次只读预览调用，20 类动作描述符与路由门禁需随语义维护。
- 三项信息由服务端单点投影，不在对话与页面各写一套：两线文案与缺项判定天然一致，服务端可据同一结果拒发令牌；代价是独立类描述符与生命周期候选投影要随操作同步维护。
- 执行路由强制一次性确认令牌，不只前端禁用：绕过界面直接调接口也无法跳过确认，缺项时拿不到令牌；代价是所有调用方（页面、对话、校验脚本、验证工具）需先预览再执行，服务重启后未用令牌失效需重新预览。
- 确认审计复用 `admin_auth_events` 而不新建表：无库结构、迁移、版本与回滚兼容风险，复用现有审计权限与筛选；代价是 `/api/changes` 需增加一层只读投影。
- 订阅生命周期三项取候选订阅与绑定线路的只读投影，不写死「不涉及」：不编造假信息，能说明可能影响与重载条件；代价是文案是「可能/若失效」而非确定差异，实际以执行结果与审计为准。

## 对钱、权限、数据结构、对外协议的影响

- 钱：无。不改计价、计费、额度、分摊与订阅续期规则；价格/订阅计划链路仍走原服务。
- 权限：不新增或修改权限动作、角色矩阵与敏感清单；预览与执行用同一判权，执行路由保留原判权复核；令牌绑定账号与会话。
- 数据结构：不改任何库表、列、索引、迁移与 `SCHEMA_VERSION`；不写登记库；唯一新增写入是既有 `admin_auth_events` 的 `write_confirmed` 行。
- 对外协议（管理面内部接口）：新增 `POST /api/confirm/preview`、`X-Confirm-Token` 请求头与错误码 `confirm_required/confirm_invalid/confirm_expired/confirm_scope_mismatch/confirm_consumed`；19 条独立写路由除缺令牌新错误外成功与错误形状不变；`/api/change/plan` 响应新增 `confirm`，不可确认时 `change_token=null`；`/api/changes`、`/api/auth/events` 增加确认审计投影/事件；管理面单进程同版本发布前后端。网关公开接口、环境变量、日志字段不变。

## 回滚

只改管理面后端、前端与测试，无库结构、迁移、存量数据或网关改动。撤回提交并发布上一版管理面镜像即恢复旧行为；已写入的 `write_confirmed` 审计事件留在 `admin_auth_events`，旧代码忽略，无害；内存中的确认令牌与待应用计划随重启清空；已落库业务数据与既有审计不受影响。

## 验证映射

| 验收条件 | 验证方式与可观察行为 |
| --- | --- |
| AC-1 | ChatUI 对 54 类计划写操作与 20 类独立写操作全量（不抽样）出确认卡：均展示「改了什么、影响哪些模型组、是否需要重载」，不涉及时显示「不涉及（原因）」；模拟任一项缺失（用量库未接、登记库/管理库读取失败、无差异的 `what`）时卡片显示原因、确认按钮禁用且服务端不发令牌；绕过界面直接调执行接口（无令牌或使用缺项场景）被 403/422 拒绝，库与网关状态零变化；预览后取消或关闭不调执行接口，前后状态与审计无新增。 |
| AC-2 | 同一账号对代表写操作（账号、备份、告警、订阅生命周期、成本分摊、模型同步）分别经页面与 ChatUI 走完整流程：两次预览返回与卡片截图的三项文案、缺项状态一致；取消前后库与审计一致；确认后两边调用同一执行接口，结果与审计记录（`write_confirmed` 与既有领域审计）形状一致；关闭或未配置对话通道时，页面仍可完成全部代表写操作的预览、确认与落库。 |
| AC-3 | 一个走网关落库且需重载的计划类操作与一个独立确认类操作：确认后分别经网关二进制与既有管理面路由执行（核对调用路径，非直接写库）；模拟重载失败时结果卡区分「已落库、未重载」并可重试重载，不需要重载的独立操作不出现重试入口；敏感操作不输入或输入错误当前密码时确认禁用/服务端 403，取消与未验证前后库、网关、审计零变化；两线审计记录字段一致（三项快照、操作者、来源地址、结果、执行引用）且可在变更/审计查询中追溯。 |

## 人话讲解

**一句话**：所有写操作落库前都先出一张统一的确认卡——改了什么、影响哪些模型组、要不要重载，三项缺一不可；确认后才走原来的执行路径，页面和对话看到、记下的都一样。

**打个比方**：管理面像一排办事窗口，有的窗口先给你看填好的申请单再盖章（计划链路），有的窗口交材料就直接办（告警、备份、账号等）。现在保留每个窗口原来的办事规矩，只在窗口前加一张统一的「办前确认单」：办事员先写清要做的事、牵动哪些模型、要不要重载，少写一项就不盖章；盖章凭一次性回执去办理，取消就什么都不发生。

**具体怎么改**：管理面加一个只读预览入口，按操作类型算出三项信息；计划类沿用现有 dry-run 与影响面，账号、告警、备份、跟踪、成本分摊等按操作性质写明「不涉及」与原因，订阅生命周期按本轮候选订阅与绑定线路列出可能影响的模型组。前端从计划卡抽出共用确认卡，对话和页面都用它：先预览、看三项、必要时输入当前密码，点确认才带一次性确认令牌调原接口；表单提交后直接执行的告警、成本分摊、跟踪运行也改成先确认。每次确认执行往既有审计表记一条统一确认记录（三项快照、谁、从哪来、结果、对应哪次执行），原来的变更审计与账号审计照旧；页面不依赖对话服务，对话没配置也照常能办。

**容易混淆的地方**：不是把所有操作改成网关落库，账号、备份、告警仍走原管理面接口，只统一确认信息与规则；「不涉及」不是假装没有影响，而是按操作语义不改模型组或不需要重载，订阅生命周期这类可能间接停用线路的操作会如实写「可能影响」和重载条件；缺项不只是按钮变灰，服务端在缺项时不发确认令牌，直接调接口也过不去；取消和二次验证不通过都不调用执行接口，所以零变化；价格、订阅、密钥原有确认卡字段与文案不改。

**总结**：一套服务端三项投影、一张两线共用的确认卡、一道执行前令牌门禁、一条统一确认审计，执行路径仍各走各的，页面与对话口径一致，缺项不能确认。

## 检索证据

- gh | `gh issue view 235 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body,comments` | GitHub Issue #235 正文、评论与标签 | 正文 SHA-256 `c3c05018a507e6f11df91aabb78a0296e4fb710aff661d291fcf33c8d0a26623` 与 story-review PASS 一致；盘点评论列 20 类独立确认表单与代码位置 | 2026-12-30
- gh | `gh issue view 236/237/243/240/233/227 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body` | 相邻议题 | #236 已作为重复关闭并入 #243；#237 已设计（表单校验接口）；#240 已写故事（二次验证补齐）；#233/#227 在开发中 | 2026-12-30
- git | `git merge-base --is-ancestor dac874f1 origin/main && git log --oneline dac874f1..origin/main` | origin/main | 最新 main `d2be25de`（#118 对话日志、#353 接入方模型管理、#312、#374），盘点之后无影响确认链路的变更 | 2026-12-30
- 读文件 | `aigateway-admin/server/chat/forms/__init__.py:7-82`、`server/chat/write.py:203-251`、`src/lib/chatFormOps.ts:360-385`、`src/components/app/AgentPanel.tsx:136-206` | 仓库管理面 | `WRITE_KIND_ORDER` 74 类；20 类独立确认 kind；告警/成本/跟踪运行表单提交后直接调 API | 2026-12-30
- 读文件 | `aigateway-admin/src/components/app/PlanApplyDialog.tsx:163-175,299-334`、`src/lib/impact.ts:19-58`、`server/system/change_routes.py:144-170,229-280`、`server/usage/impact.py:235-300` | 仓库管理面 | 三项来自 `report.changes`/`impact`/`reload_required`，`confirmCardReady` 缺项禁确认；`/api/change/plan` 在 `report.ok` 时即签发 `change_token`（不校验三项）；apply 校验令牌与二次验证 | 2026-12-30
- 读文件 | `aigateway-admin/server/main.py:324-336`、`server/system/change_flow.py:176-192,418-440`、`server/auth/routes.py:279-425,977-1040`、`server/auth/permissions.py:280-360,401-510` | 仓库管理面 | `SENSITIVE_CHANGE_OPS`；二次验证 scope（change.apply/lifecycle/onboarding）；权限动作与路由映射（含独立写路由与重置密码管理员口令校验） | 2026-12-30
- 读文件 | `aigateway-admin/server/system/alerts.py:1450-1630`、`server/system/routes.py:97-160`、`server/system/gateway_routes.py:90-101`、`server/tracking/api.py:560-625,713-750`、`server/pricing/routes.py:667-730,902-920`、`server/system/inventory_routes.py:97-115`、`server/system/change_records.py:44-125`、`server/auth/permission_audit.py:182-240` | 仓库管理面 | 独立写路由与现有审计：告警写管理库仅记操作者字段，备份走网关仅日志，重载写 `admin_changes`，跟踪写 `tracking_runs/events`，成本分摊写 `cost_allocation_runs`；`/api/changes` 合并 `admin_changes` 与权限/价格/跟踪投影 | 2026-12-30
- 读文件 | `aigateway-admin/server/subscriptions/lifecycle.py:271-340,388-470,503-740`、`server/subscriptions/service.py:798-815` | 仓库管理面 | 生命周期按订阅绑定算 `disable_ops_for_holding`、停用后重载并记 `change_id`；`list_subscriptions` 与登记库快照只读，可做候选投影；运行含上游查询与内存失效计数 | 2026-12-30
- 读文件 | `aigateway-admin/src/pages/Alerts.tsx:66-115,150-245`、`src/pages/System.tsx:486-580`、`src/components/app/UserAuthCard.tsx:160-270`、`src/pages/Tracking.tsx:123-170`、`src/pages/CostAllocation.tsx:100-115`、`src/pages/Subscriptions.tsx:315-345`、`src/pages/ProviderDetail.tsx:440`、`src/components/app/ProviderModelSyncDialog.tsx` | 仓库管理面前端 | 页面侧独立操作多为直接调 API 或仅说明性确认框，未展示三项；模型同步选择后转计划卡 | 2026-12-30
- 读文件 | `aigateway-admin/server/auth/store.py:36,1195-1208,2323-2370`、`docs/design/118-chat-log-viewer.md:24`、`aigateway-admin/scripts/check-chat.mjs:1285-1288` | 仓库管理面与既有设计 | `admin_auth_events` 可经 `record_auth_event` 记录管理操作审计（#118 先例），`SCHEMA_VERSION=15`；既有回归断言三项文案与取消零变化 | 2026-12-30
- 参考实现 | 核对主检出 `reference/litellm`、`reference/new-api`、`../cc-switch` 目录存在，未读代码 | 本机参考克隆 | 未核对：本议题为管理面内部确认与审计链路，不涉数据面算法或外部协议移植，未引用或复制 | 2026-12-30
- 外部库 | 未调用 Context7 或官方文档 | — | 无新增或升级外部库，只用仓库现有 FastAPI、SQLite、React 与 shadcn/ui | 2026-12-30
