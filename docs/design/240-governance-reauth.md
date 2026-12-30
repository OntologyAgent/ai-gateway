# 240 治理写操作接入统一敏感操作二次验证

- 关联议题：#240（被审故事正文 SHA-256 `116a6e7a3d444395ef5faa79351a2addada719210f00f92584858696ebf5ce4e`）
- 适用规范：[admin-python.md](../conventions/admin-python.md)、[frontend.md](../conventions/frontend.md)、[clean-code.md](../conventions/clean-code.md)
- 预期偏离：无。沿用既有写入唯一入口、权限矩阵、审计口径与 `PlanApplyDialog` 交互，不新增接口、组件、库表或权限动作。

## 背景与约束

现有二次验证机制：`SENSITIVE_CHANGE_OPS`（`aigateway-admin/server/main.py:326`）列出 22 个敏感写操作，`_sensitive_ops`（`aigateway-admin/server/system/change_flow.py:176`）是唯一判定函数；`POST /api/change/plan`（`server/system/change_routes.py:149-156`）在响应里返回 `reauth.required/ops/ttl_seconds`；`POST /api/change/apply`（`:250-278`）在分派落库前核销 `X-Reauth-Token`，未通过返回 403 且不落库、不重载；`POST /api/auth/reauth`（`server/auth/routes.py:279-424`）校验当前账号密码并签发绑定账号、会话、scope `change.apply` 与 `sha256(change_token)` 的一次性凭证（`admin_reauth_tokens` 只存哈希、300 秒、一次有效、独立限流）；前端 `PlanApplyDialog`（`aigateway-admin/src/components/app/PlanApplyDialog.tsx`）在 `reauth.required` 时显示当前密码框，空密码禁用确认、错密码停留预览可重试、取消关闭不调用 apply、密码只在输入状态且在成功后清空，ChatUI 与页面均复用它。

缺口：`SENSITIVE_CHANGE_OPS` 未包含 `subscription_binding.upsert/remove`、`quota.upsert/remove`、`model_group.upsert`；这些操作经同一计划/应用链路出确认卡，但计划返回 `reauth.required=false`，不要求当前密码，与价格/套餐等敏感操作口径不一致。约束（AC-1、AC-2）：两条线与直接执行入口对同一治理写操作执行同一判定、校验、权限与审计；未填/错误密码拒绝且不落库、不重载；取消零变化；凭据不回显；不改业务规则、既有敏感操作、密码/会话策略、确认卡三项与取消规则，不新增写操作种类或旁路。

## 方案

### 敏感操作判定（AC-1、AC-2）

在 `SENSITIVE_CHANGE_OPS` 增加 5 项，既有 22 项不变：`subscription_binding.upsert`、`subscription_binding.remove`、`quota.upsert`、`quota.remove`、`model_group.upsert`。`_sensitive_ops` 继续作为唯一判定函数，供计划响应、`/api/auth/reauth` 签发资格与 `/api/change/apply` 强制校验共用；前端不维护第二份清单，只消费计划响应。

逐项落点：

| 范围 | 操作 / op | 落点 |
| --- | --- | --- |
| 价格与计费 | `price.publish`、`price_rule.publish`、`provider_fee.publish`、`credit_pack.publish`、`credit_ledger.append`、`billing_plan.publish`、`model_alias.upsert`、`endpoint_price_binding.upsert/remove` | 已在清单，保持原验证，回归不退化 |
| 订阅写表单 | `subscription_create`（`billing_plan_holding.upsert`）、`subscription_cost_record`（`subscription_cost.record`） | 已在清单，保持 |
| 订阅绑定增删 | `subscription_binding.upsert`、`subscription_binding.remove` | 本次加入清单；经 `subscription_service` 计划/应用 |
| 配额增删 | `quota.upsert`、`quota.remove` | 本次加入清单；经 `_run_admin` 计划/应用 |
| 模型组发布/修改 | `model_group.upsert`（`published` 与属性同一 op） | 本次加入清单；经 `_run_admin` 计划/应用 |
| 订阅生命周期检查 | `subscription_lifecycle_run` → `POST /api/subscriptions/lifecycle/run` | 既有独立写路由，自带 `purpose=subscription_lifecycle` 二次验证，保持 |
| 跟踪提案忽略/驳回 | `tracking_proposal_ignore/reject` → `POST /api/tracking/proposals/{id}/ignore`、`/reject` | 只改提案状态与事件，不写任何配置、不重载；不在盘点缺口与本次清单，保持既有独立确认与权限 |

### 二次验证校验与入口落点（AC-1、AC-2）

- 计划：`POST /api/change/plan` 对含新增 op 的文档返回 `reauth.required=true`、`reauth.ops=[...]`，响应形状不变；权限检查（`_check_ops_permission`）先于二次验证，无对应动作（`quota.write`、`config.write`、`model_catalog.write`）仍返回既有 403，不进入密码校验。
- 签发：`POST /api/auth/reauth`（`change_token` + 当前密码）在含新增 op 的计划上由 422 `reauth_not_required` 变为可签发；参数缺失 400 `invalid_parameters`，密码错误 401 `invalid_credentials`，限流 429 `too_many_attempts` 带 `Retry-After`，计划无效/过期 422 `change_token_invalid`；成功返回 `{ok, reauth_token, expires_in}`。凭证绑定当前账号、会话、scope `change.apply`、`sha256(change_token)`，只存哈希、300 秒、一次有效；失败与成功写既有 `reauth_failed`/`reauth_success` 审计，不记密码与凭证。
- 应用（唯一强制点）：`POST /api/change/apply` 从服务端保存的计划文档重算 `_sensitive_ops`，在调 `subscription_service.apply_change`、`pricing_service.apply_price_change` 或 `_run_admin` 之前校验 `X-Reauth-Token`；缺失 403 `reauth_required`，无效/过期/跨计划/已用分别 403 `reauth_invalid`/`reauth_expired`/`reauth_scope_mismatch`/`reauth_consumed`，响应带 `error`、`ops`、`message`。校验失败不进入落库与重载，计划不被消耗；同一会话再次提交或换计划需重新输入密码（凭证一次性且绑定计划），不放宽复用。
- 直接调用执行入口：绕过页面直接调 `/api/change/plan` 与 `/api/change/apply` 走同一函数与同一校验；三类治理写操作只经这条链路落库（`subscription_service.apply_change` 仅由 `change_routes.py` 调用，配额与模型组只由 `_run_admin` 调网关二进制），无独立写路由可绕过。订阅生命周期独立路由保持自带二次验证；其他独立写路由（跟踪配置、成本分摊草稿重算、告警等）不在本条范围，保持现状，不新增旁路。
- 前端确认交互：沿用 `PlanApplyDialog`，不新增组件。ChatUI 表单（`AgentPanel` 收到 `pending`）与页面表单（`Governance`、`Subscriptions`、`ProviderWizard`、`EntityQuotaCard`、`Keys` 等）都打开同一对话框：计划返回 `reauth.required` 即显示当前密码输入与敏感 op 说明；空密码不可确认；错误密码按服务端提示留预览可重试；成功后清空密码再带 `X-Reauth-Token` 应用；取消或关闭不调用 apply。密码只存在于该输入框状态与 `/api/auth/reauth` 请求体，不进对话、确认卡文案、响应、localStorage/sessionStorage 或日志；`changeFormat.ts` 已有新增 op 的中文标签。
- 审计：两条线与直接调用共用 `/api/auth/reauth` 的 `reauth_success`/`reauth_failed` 与 `change_apply` 的变更审计（操作者、来源 IP、变更原因、ops 与改前改后一致）；验证失败只留认证审计，不产生变更审计；不新增审计事件类别。

### 双线操作设计检查

对话路径：ChatUI 的 A2UI 写表单（`server/chat/forms` 与 `src/lib/chatFormOps.ts` 拼 op）→ `AgentPanel` 的待应用计划 → `PlanApplyDialog` → `/api/change/plan` → `/api/auth/reauth` → `/api/change/apply`。页面路径：`Governance`（模型组、配额）、`Subscriptions`（绑定增删）、`ProviderWizard`/`Providers`（绑定）、`EntityQuotaCard`/`QuotaFormSheet`/`Keys`（配额）→ 同一 `PlanApplyDialog` → 同一三个接口。两条线共用 `SENSITIVE_CHANGE_OPS` 判定、当前密码校验与一次性凭证、`_check_ops_permission` 权限判定、审计与 `PlanApplyDialog` 交互，不新开旁路；页面路径不依赖对话通道，对话未配置或不可用时页面仍可完成同样操作。订阅生命周期与跟踪提案决策两条线各自沿用既有确认/验证，不变。

## 取舍

- 服务端统一清单 + `change_apply` 单点强制，不做前端单独校验：前端校验可被直接调接口绕过且两线会漂移；单一清单让计划响应、签发、应用三处自动一致。代价是直接调用的脚本/工具须按现有两步流程先换凭证，不能只带会话调 apply。
- 校验放在 `change_apply` 分派前，不放进各领域服务：三类操作分派到订阅服务、价格服务与网关二进制三条路径，放分派前一次覆盖全部路径与未来同链路 op，且不使领域服务感知账号与会话。代价是未来若新增不经 `change_apply` 的写路由，须自行接同一二次验证（订阅生命周期已是先例）；本设计不为此预建通用中间件，保持最小改动。
- 复用一次性计划绑定凭证，不传密码到 apply、不做会话级「最近已验证」窗口：凭证只存哈希、绑定账号+会话+计划上下文、300 秒过期、一次有效，跨计划或重复使用被拒，符合「同一会话再次提交仍要求验证」；页面不保存密码明文。代价是每次敏感 apply 都要输一次密码，应用失败后重试需重新输入（凭证已核销，计划令牌仍可复用）。
- 只扩盘点确认的三类五个 op，不把跟踪提案、成本分摊、其他独立写路由一并纳入：保持故事范围与「不新增或修改写操作种类」；跟踪提案仅改状态不写配置，生命周期已有二次验证。代价是治理敏感范围仍由显式清单维护，后续纳入需逐项评估并重新审核。

## 对钱、权限、数据结构、对外协议的影响

- 钱：不改价格、套餐、订阅成本、配额限流、分摊与计费规则，不改变任何金额与额度结果；新增三类写操作落库前多一道当前密码验证，合法变更的金额与计费结果不变。
- 权限：不新增或修改权限动作与矩阵；`subscription_binding.*` 仍需 `config.write`（平台超管、运维允许，成本管理员按既有矩阵拒绝），`quota.*` 仍需 `quota.write`（平台超管、成本管理员允许），`model_group.upsert` 仍需 `model_catalog.write`（平台超管、运维允许）；权限拒绝先于二次验证，无权限不提示输入密码。
- 数据结构：不改库表、列、索引与迁移，不新增表；复用 `admin_reauth_tokens`（只存哈希）与内存计划表结构。
- 对外协议：无新增端点、字段、环境变量或日志字段；行为变化为 `POST /api/change/plan` 对新增 op 返回 `reauth.required=true` 并列出 `reauth.ops`，`POST /api/auth/reauth` 对含新增 op 的计划可签发（不再 422 `reauth_not_required`），`POST /api/change/apply` 对这些计划缺凭证或凭证无效返回既有 403 错误码；页面/ChatUI 交互与响应字段不变，直接调用方需按现有流程先 reauth。网关数据面与管理面其他接口不变。

## 回滚

回退加入 5 个 op 的提交并重新发布管理面即可回到原状态：这些操作回到确认卡但不再要求当前密码；无库表、迁移或存量数据需回滚，已落库变更、审计与已签发的短时凭证（300 秒内自然过期）不受影响，网关数据面无需变更。回滚后若需重新启用，再合入同一改动即可。

## 验证映射

| 验收条件 | 验证方式与可观察行为 |
| --- | --- |
| AC-1 | 测试环境准备订阅绑定增删、配额增删、模型组发布/修改对象，按操作选有权限账号（平台管理员三类均可，成本管理员可写配额，订阅绑定与模型组按既有矩阵无权限）；从 ChatUI 发起并打开确认卡：不填密码时确认不可提交/被拒，错误密码提示验证失败且停留可重试，两种情况下数据库与审计无变化、不触发重载；输入正确当前密码后操作成功、数据库前后状态与审计记录正确；取消或关闭确认卡零变化；核对对话、确认卡、接口响应、页面存储与日志均无密码或凭证明文；价格/套餐/密钥等既有敏感操作仍要求密码 |
| AC-2 | 对同一组三类操作分别走页面表单、ChatUI 与直接调用 `/api/change/plan` + `/api/change/apply`（不填凭证、错误凭证、正确密码换凭证后应用、取消不应用）：三者对四种场景的接受/拒绝与落库结果一致，直接调用缺凭证返回 403 且零变化，跨计划/重复使用凭证被拒；页面在对话未配置或不可用时仍可用正确密码完成；核对审计记录（操作者、来源 IP、原因、ops）一致；无对应权限角色在进入密码验证前被 403 拒绝；同一会话第二次提交需重新验证 |

## 人话讲解

**一句话**：把订阅绑定、配额、模型组这三类治理写入也纳入现有的「输入当前密码再确认」清单，页面、对话和直接调接口都走同一道闸门。

**打个比方**：管理面原来给价格发布、签发密钥这些操作装了一道「本人确认锁」，确认时要在确认框里再输一次当前密码；订阅绑定、配额和模型组虽然也有确认弹窗，但只按了一下按钮，锁没装。这次把这三类挂到同一把锁上，不新做钥匙也不换锁，页面、对话和绕过页面直接敲门都会先问密码，答错或没答就不开门。

**具体怎么改**：服务端那份敏感操作清单加上五个操作名（订阅绑定增删、配额增删、模型组修改/发布）。计划接口会自动标记这些计划需要二次验证，确认框随之出现当前密码框；密码由现有的二次验证接口核对并换一张只对这份计划有效的一次性凭证，应用时带上凭证才落库，凭证缺失、错误、过期或跨计划都会被拒。对话和页面本来就共用同一个确认框和同一套计划/应用接口，所以两条线自动一致；订阅生命周期检查本来就有自己的密码确认，跟踪提案忽略/驳回不改配置，保持原样。

**容易混淆的地方**：改的是敏感操作清单，不是校验逻辑；页面没有新增密码框，是原确认框在这个清单命中时自然显示。密码只在二次验证请求里提交，不会进对话、确认卡、日志和存储；验证失败不会消耗原计划，输对密码还能继续同一份计划，但凭证只能用一次，换计划或再来一次都要重新输。模型组「发布」和「修改」是同一个操作，配额增删与订阅绑定增删各自是单独操作；直接调接口绕不过去。

**总结**：新增五类治理写操作进现有二次验证清单，页面、对话、直接接口统一要求当前密码，未通过不落库，不改计费、权限、库表和业务规则。

## 检索证据

- gh | `gh issue view 240 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body,comments` | GitHub Issues | 被审故事正文 SHA-256 `116a6e7a3d444395ef5faa79351a2addada719210f00f92584858696ebf5ce4e`；AC-1、AC-2 与盘点评论 8208682615 列出缺口为订阅绑定增删、配额增删、模型组发布/修改 | 2026-12-30
- gh | `gh issue view 235/237/126/233 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body` | GitHub Issues | #235 统一确认卡三项与独立确认框迁移、#237 表单服务端校验、#126 写表单覆盖范围、#233 对话收尾；与本条边界按共用确认链路、不改字段校验与对话收尾 | 2026-12-30
- 读文件 | `aigateway-admin/server/main.py:323-338`；`aigateway-admin/server/system/change_flow.py:176-190` | 仓库管理面后端 | `REAUTH_SCOPE=change.apply`、`REAUTH_TTL_SECONDS=300`；`SENSITIVE_CHANGE_OPS` 共 22 项，不含订阅绑定、配额、模型组；`_sensitive_ops` 遍历 ops 去重排序 | 2026-12-30
- 读文件 | `aigateway-admin/server/system/change_routes.py:149-156`、`:228-313` | 仓库管理面后端 | 计划响应返回 `reauth{required,ops,ttl_seconds}`；应用时权限检查后、分派 `subscription_service.apply_change`/`pricing_service.apply_price_change`/`_run_admin` 前校验 `X-Reauth-Token` 与 403 错误码 | 2026-12-30
- 读文件 | `aigateway-admin/server/auth/routes.py:279-424`；`aigateway-admin/server/auth/store.py:437-451`、`:1767-1813` | 仓库管理面后端 | `/api/auth/reauth` 校验当前密码、限流、写 `reauth_failed/success` 审计；凭证绑定账号+会话+scope+context、只存哈希、一次核销、300 秒过期 | 2026-12-30
- 读文件 | `aigateway-admin/src/components/app/PlanApplyDialog.tsx:50-150`、`:205-231`、`:315-325`；`aigateway-admin/src/lib/changes.ts:117-140`、`:175-220` | 仓库管理面前端 | 确认框按 `reauth.required` 显示当前密码框、空密码禁用、错误留在预览、成功后清空密码、取消不调用 apply；`PlanReauth` 响应结构与错误码文本 | 2026-12-30
- 读文件 | `aigateway-admin/src/components/app/AgentPanel.tsx:179-199`、`:358-376`；`aigateway-admin/src/pages/Governance.tsx:105-165`、`:507`；`aigateway-admin/src/pages/Subscriptions.tsx:460-485`、`:926`；`aigateway-admin/src/lib/chatFormOps.ts:195-205`、`:870-900`、`:1070-1080`；`aigateway-admin/src/components/app/changeFormat.ts:127-129`、`:177-178` | 仓库管理面前端 | ChatUI 与页面表单的订阅绑定、配额、模型组操作都产 op 并打开同一 `PlanApplyDialog`；新增 op 已有中文标签；页面路径不依赖对话组件 | 2026-12-30
- 读文件 | `aigateway-admin/server/chat/forms/subscription_forms.py:43-80`；`aigateway-admin/server/chat/forms/v12_forms.py:5-77`；`aigateway-admin/server/subscriptions/service.py:37-40`、`:1143-1205` | 仓库管理面后端 | 订阅绑定表单元数据、配额/模型组表单与 op 名；`subscription_binding.*` 经订阅服务计划/应用，仅由 `change_routes.py:309` 调用 | 2026-12-30
- 读文件 | `aigateway-admin/server/auth/permissions.py:48-96`、`:170-195`、`:304-319`、`:442-509` | 仓库管理面后端 | `subscription_binding.*`→`config.write`（平台超管/运维）、`quota.*`→`quota.write`（平台超管/成本管理员）、`model_group.upsert`→`model_catalog.write`（平台超管/运维）；权限矩阵与角色不变 | 2026-12-30
- 读文件 | `aigateway-admin/server/pricing/routes.py:667-708`；`aigateway-admin/server/tracking/api.py:713-750`；`aigateway-admin/server/system/catalog_governance.py:1704-1745` | 仓库管理面后端 | 订阅生命周期路由已有 `purpose=subscription_lifecycle` 二次验证；跟踪提案忽略/驳回只改提案状态；配额 sync-spend 只同步花费计数不改策略；无其他治理写旁路 | 2026-12-30
- rg | `rg -n "subscription_binding\.\|quota\.upsert\|quota\.remove\|model_group\.upsert\|SENSITIVE_CHANGE_OPS" aigateway-admin/server aigateway-admin/src aigateway-admin/tests gateway/src` | 仓库代码与测试 | 治理 op 的生成、表单、权限、校验与测试位置；`SENSITIVE_CHANGE_OPS` 仅 main.py 定义、change_flow.py 判定，无第二份清单 | 2026-12-30
- git | `git log --oneline -S "SENSITIVE_CHANGE_OPS" -- aigateway-admin/server/main.py`；`git log --oneline -S "reauth" -- aigateway-admin/server/system/change_routes.py aigateway-admin/src/components/app/PlanApplyDialog.tsx` | 仓库历史 | 敏感操作清单随 V1.2.1 引入，再认证接入见 `c4906d10`、`52426daa`；无单独管理面二次验证设计文档在本仓库 | 2026-12-30
- 读文件 | `aigateway-admin/tests/backend/test_reauth.py:1-150`；`aigateway-admin/tests/backend/test_api_change.py:224-256`；`aigateway-admin/scripts/check-reauth.mjs:1-240` | 仓库测试与回归脚本 | 既有断言覆盖一次性凭证、scope/context/过期绑定、应用前 403 与重放、确认框空密码禁用/错密码留预览/对密码落库/凭据不落明文，扩展须保持兼容 | 2026-12-30
- 参考实现 | 主检出 `reference/litellm`、`reference/new-api`、`../cc-switch` | 本机参考克隆 | 未核对：本议题只扩展管理面既有二次验证清单与复用既有确认交互，不涉及数据面、协议转换或参考实现移植，未引用或复制 | 2026-12-30
