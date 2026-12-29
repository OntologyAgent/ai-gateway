# 351 Kimi 订阅可用模型随当前模板更新

- 关联议题：#351（缺陷，P1，v0.2.2）
- 适用规范：[admin-python.md](../conventions/admin-python.md)、[frontend.md](../conventions/frontend.md)、[clean-code.md](../conventions/clean-code.md)
- 预期偏离：无

## 背景与约束

新建接入方向导校验所属订阅可用模型时，读的是订阅所引用套餐版本的发布快照 `billing_plans.rate_limits_json.allowed_models`（`aigateway-admin/server/subscriptions/service.py:237`）。Kimi 订阅不变、模板新增或淘汰模型后，旧套餐版本快照仍拦住新增模型；向导加载订阅时还会按旧白名单交集过滤，可能把既有订阅隐藏（`ProviderWizard.tsx:161-164`）。

约束按 AC-1 至 AC-4 与 owner 口径：既有 Kimi 订阅、套餐版本、计费与分摊、既有绑定保持不变，可用模型随当前模板与套餐目录更新；只改 Kimi（`preset_id = kimi-coding`、`product_line = kimi_code`），不改非 Kimi 模板、其他接入方、网关数据面、计费引擎和订阅模板名单。不新建、升级或更换订阅与套餐版本，不自动改写已有接入方已配置的模型。

## 方案

### 可用模型从当前模板目录读取（AC-1、AC-4）

当前可用模型取管理面当前订阅模板目录 `aigateway-admin/server/subscriptions/official_subscription_templates.json` 中与订阅 `plan_id` 匹配（接入方类型可定位时同时匹配 `preset_id`）的 Kimi 条目，取该条目的 `models` 字段；条目的 `models` 是套餐档位当前模型名单，模板发布更新后既有订阅立即按新名单生效。不取网关接入方模板 `provider-presets.json` 的 `default_models`，它不区分 Plus、Pro 等档位，只用于协议、地址与 client/upstream 别名映射。

后端在读接口 `list_subscriptions`、`get_subscription` 中读取时派生：Kimi 订阅返回的 `allowed_models` 改为当前模板条目的 `models`，`plan_version` 与计费字段仍取原套餐版本；订阅管理页与向导共用这份结果。模板目录不可读或匹配不到 Kimi 条目时回退套餐版本快照原值，不把空列表当「不限」。非 Kimi 订阅保持原逻辑，仍返回套餐版本快照。

上游模型列表来自向导调用的 `POST /api/provider-models`（按预设 `models_url` 拉取）。选中 Kimi 订阅后，向导展示与可选的可用范围以模板条目 `models` 为准，并与本次上游返回的模型按预设 `default_models` 的 client/upstream 别名取交集：模板保留但上游已不返回的模型不展示为可用，上游返回但不在模板范围的模型标为不可用。

### 套餐版本与计费解耦（AC-4）

计费与分摊继续按 `billing_plan_holdings.plan_id`、`plan_version` 读取 `billing_plans` 的 `price_json`、`quotas_json`、`credit_charge_json`、`overage_json`、`eligibility_json` 与 `rate_limits_json` 快照；分摊算法 `holding_covers_model`、`compute_weight`、`allocate_amount` 不改（`server/subscriptions/cost.py:121-130`、`:241-260`）。套餐版本的 `rate_limits_json.allowed_models` 保留为发布时的静态快照，仅继续供分摊评级使用，不再作为 Kimi 订阅可用模型的展示与校验来源。

套餐版本数据上不新增字段，也不表达「当前可用模型」；当前可用模型只在读取时由模板目录派生，不写入库。因此无新表、无新列、无迁移、无存量数据变化，不改生产数据；订阅行、套餐版本、绑定关系、历史用量与已保存分摊记录都不受影响。

### 各样本行为

| 样本 | 行为 |
| --- | --- |
| 模板新增模型 | 当前模板条目 `models` 含新模型，既有订阅派生范围立即包含；上游返回时可勾选并成功创建接入方，订阅与套餐版本不变 |
| 模板淘汰模型 | 当前模板不再含该模型，派生范围不含；上游仍返回时在向导标为不可用、不可新选；已选的保留并列出、阻止继续 |
| 上游淘汰模型 | 上游列表不再返回，不进可选列表与当前范围；刷新后已选但上游不再返回的模型标不可用并阻止，不静默丢弃 |
| 只选部分可用模型 | 允许，只为所选模型创建接入点与线路，不自动补全其余可用模型 |
| 旧套餐版本订阅 | 可用模型仍按当前模板条目派生；`plan_version` 与计费字段保留旧版本，不升级、不换版本 |
| 切换订阅 | 按新选订阅各自的当前模板条目派生；不在新范围的原已选模型保留并标不可用、阻止提交，不静默丢弃 |
| 非 Kimi 模板 | 保持套餐版本快照白名单与原有过滤、校验，不受本次改动 |

### 向导展示与前后端拦截（AC-1、AC-2、AC-3）

- 展示：`ProviderWizard.tsx` 加载订阅时，Kimi 只按生效中、未开始状态筛选，不再按旧白名单与模板的交集隐藏既有订阅；`WizardSubscriptionSection.tsx` 在选中订阅后立即展示该订阅当前可用模型范围（模型列表已获取时同步排除上游未返回的模型），不必等到预览。
- 模型勾选：`WizardModelsSection.tsx` 与 `ProviderWizard.tsx` 按所选订阅当前可用范围把模型标为不可用并禁用新勾选，同时给出文字说明，不只靠颜色；切换订阅或刷新模型列表时保留原选择集，已选但不可用的模型单独列出并提示，不自动取消或丢弃。
- 提交拦截：`providerWizardOps.ts` 校验所选模型都在当前可用范围内（Kimi 既有订阅用派生 `allowed_models`，新建订阅沿用当前模板条目的 `models`）；存在不可用模型时不生成任何变更操作，列出不可用模型并阻止进入预览；管理员显式取消不可用模型、只选可用模型后放行。既有订阅路径仍只生成 `subscription_binding.upsert`，不生成 `billing_plan.publish` 或 `billing_plan_holding.upsert`。
- 后端拦截：订阅服务的 `subscription_binding.upsert` 计划与应用校验（`server/subscriptions/service.py` 的 `_validate_ops`）对 Kimi 订阅、`scope_kind` 为 `provider_id` 或 `endpoint_id` 的绑定，读取登记库对应接入方或接入点的 `model_name`，要求全部在当前可用模型内，否则拒绝并列出超范围模型；沿用现有变更文档错误报告与错误通道，不新增错误码，登记库不可读时按失败关闭(Fail Closed)拒绝。非 Kimi 订阅及其他 `scope_kind` 保持原校验。

### 不做什么与接口边界

不修改订阅模板与套餐目录的模型名单、额度定义，不做模板编辑或模型淘汰审批；不改网关选路、凭证、数据面协议；不改计费单价、规则、分摊算法与历史记录；不自动停用或改写已有接入方、接入点与绑定。涉及多条关联议题：无；不依赖其他订阅议题，与网关数据面、计费引擎的接口不变。

## 取舍

- 读取时派生，不回写套餐版本或同步快照：回写需要修改订阅与套餐版本、为模型增删发版或迁移存量，违反 AC-4 且会触发订阅变更与分摊重算；派生让旧套餐版本订阅自动跟随模板，代价是每次读取多加载一次只读模板目录。
- 计费评级继续用套餐版本快照，不改用当前模板：分摊重算依赖当前模板时，被淘汰模型的历史用量会从已评级变成模型不在白名单而未评级，历史记录会变；解耦后计费口径稳定，新模型用量仍按原套餐版本覆盖判定。
- 后端口径只认模板目录，不把上游实时模型列表写进后端校验：后端无上游密钥且不应在变更校验里访问外部网络；上游淘汰由向导获取的模型列表拦截，模板淘汰由后端校验兜底。
- 只改 Kimi：其他厂商订阅仍有既有校验契约，一起改会扩大影响面，不在本议题范围。

## 对钱、权限、数据结构、对外协议的影响

- 钱：无。不改计价、额度、套餐版本与分摊算法；不产生新订阅、套餐版本、账单或分摊调整。
- 权限：无新增或修改权限动作与二次认证；沿用现有读取会话与变更权限（`config.write`、`price.write`）。
- 数据结构：无表、无列、无迁移、无存量数据写入；不改 `billing_plans`、`billing_plan_holdings`、`subscription_bindings`、`subscription_usage_daily`、分摊表与注册表。
- 对外协议：管理面 `GET /api/subscriptions` 与 `GET /api/subscriptions/{id}` 形状不变，Kimi 订阅的 `allowed_models` 取值改为当前模板可用模型；`subscription_binding.upsert` 增加 Kimi 模型范围校验，拒绝走既有变更文档错误报告；网关接口、数据面协议、环境变量与日志字段不变。

## 回滚

无数据结构、迁移与存量状态，撤回提交即恢复原行为：Kimi 订阅重新按套餐版本快照展示与校验；无需数据回滚与部署顺序要求，新旧前端兼容同一接口字段。

## 验证映射

| 验收条件 | 验证方式与可观察行为 |
| --- | --- |
| AC-1 | 隔离环境准备旧套餐版本快照与当前 Kimi 模板存在差异的既有订阅：打开新建接入方向导选 Kimi 模板并获取模型列表，选该订阅后所属订阅区立即显示当前可用范围，含模板新增模型，不含模板淘汰与上游未返回模型；订阅管理页与 `GET /api/subscriptions` 返回同一范围且 `plan_version` 不变 |
| AC-2 | 向导中范围外模型标不可用且不能新勾选；先选旧模型再选或切换订阅，旧模型保留并列出为不可用，预览被阻止且不生成变更；直接用变更接口提交越界 `subscription_binding.upsert` 被拒并指出模型；改选仅当前可用模型后可继续到预览并提交 |
| AC-3 | 使用既有订阅勾选模板新增模型与其他可用模型并提交：预览无旧白名单错误，应用后接入方出现在管理面列表且所选模型线路启用；只新增接入方、线路与一条绑定，不新建订阅、不发布套餐版本、不改 `plan_version` |
| AC-4 | 操作前后对照订阅管理展示与只读库记录：订阅行、`plan_version`、对应 `billing_plans` 各计费 JSON、已有绑定、历史用量与分摊记录均不变；模板新增模型立即可选、淘汰模型不可选；模板更新后旧订阅范围随之变化且无订阅写入。生产核对只读查询现有 Kimi 订阅的 `plan_id`、`plan_version`、套餐版本允许模型与当前模板差异，不写生产数据 |

## 人话讲解

**一句话**：Kimi 订阅的可用模型改成跟着当前模板和套餐目录走，订阅本身和计费保持原样。

**打个比方**：会员卡（订阅）的价钱和额度没变，但「这张卡能选哪些型号」改看店里今天挂出的 Kimi 档位菜单（当前模板目录），不再照办卡当天打印的旧清单；老卡马上认新菜，也不再认下架的菜。

**具体怎么改**：后端读订阅时直接从当前模板对应的 Kimi 条目取模型名单，作为可用模型返回；向导选中订阅就把名单显示出来，把名单外的模型标灰、禁止勾选，已经选中的旧模型不悄悄删掉，而是列出来拦住，等管理员自己取消；提交时前端再校验，后端在绑定订阅时也校验，绕过界面同样会被拒；计费分摊仍按原来的套餐版本快照，历史记录和存量数据都不动。

**容易混淆的地方**：可用模型范围和计费评级是两套口径，分开走；非 Kimi 订阅保持原逻辑；已有接入方里已经配置的模型和绑定不会被自动改动；上游已经下架的模型由向导的实时模型列表拦住，模板淘汰的模型由模板名单和后端校验拦住。

**总结**：只把 Kimi 订阅可用模型的来源从旧快照换成当前模板并由前后端共同拦截，订阅、套餐版本、计费与历史都不动。

## 检索证据

- gh | `gh issue view 351 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body,comments` | GitHub Issues | #351 正文 SHA-256 `44d156b0940bda44f5282fb9c571f2122cbbd69aa6fabbe639e8b92841746daa`，与 02:30Z story-review PASS 被审版本一致；owner 10:27 口径与 AC-1 至 AC-4 | 2026-12-29
- 读文件 | `aigateway-admin/server/subscriptions/service.py:230-266`、`:860-1010` | 仓库管理面后端 | `list_subscriptions` 的 `allowed_models` 取自套餐版本 `rate_limits_json.allowed_models`；`subscription_binding.upsert` 经订阅服务计划/应用校验，可加 Kimi 模型范围拦截 | 2026-12-29
- 读文件 | `aigateway-admin/server/subscriptions/official_subscription_templates.json:272`、`:351`、`:434`、`:517` | 仓库管理面订阅模板 | `template_version` `2026-12-23.2`；Kimi Plus 的 `models` 5 个，Pro/Max/Ultra 7 个，`preset_id = kimi-coding`、`product_line = kimi_code` | 2026-12-29
- 读文件 | `gateway/provider-presets.json:709`；`aigateway-admin/server/system/inventory_routes.py:220-289`；`aigateway-admin/server/subscriptions/templates.py:82-96`、`:301-320` | 仓库网关与管理面 | `kimi-coding` 预设提供协议、地址、models_url 与 default_models 别名；向导经 `/api/provider-models` 拉上游列表；订阅模板校验 `models` 非空并支持按 preset_id、model 匹配 | 2026-12-29
- 读文件 | `aigateway-admin/server/pricing/plan.py:31-48`、`:686-760`；`aigateway-admin/server/pricing/routes.py:634-664`、`:721-734` | 仓库管理面后端 | 套餐版本 JSON 字段与持有不可变字段；`GET /api/subscriptions` 与详情为现有读接口 | 2026-12-29
- 读文件 | `aigateway-admin/server/subscriptions/cost.py:121-130`、`:241-260`；`aigateway-admin/server/subscriptions/service.py:371-502` | 仓库管理面后端 | 分摊评级按套餐版本 `allowed_models` 判断模型覆盖；历史分摊由用量事件与套餐版本重算，故保持快照来源不动 | 2026-12-29
- 读文件 | `aigateway-admin/src/components/app/ProviderWizard.tsx:143-179`、`:235-258`、`:322-361`；`aigateway-admin/src/components/app/provider-wizard/WizardSubscriptionSection.tsx:113-130`、`:225-227`；`aigateway-admin/src/components/app/provider-wizard/WizardModelsSection.tsx:79-121`；`aigateway-admin/src/lib/providerWizardOps.ts:153-220`；`aigateway-admin/src/lib/subscriptions.ts:285-434` | 仓库管理面前端 | 现有订阅筛选、模型获取、勾选与提交校验；旧白名单在既有订阅路径与新建订阅路径各校验一处；新订阅发布套餐版本，既有订阅只生成绑定 | 2026-12-29
- 读文件 | `aigateway-admin/src/pages/Subscriptions.tsx:577`；`aigateway-admin/server/system/change_routes.py:65-70`、`:117-120` | 仓库管理面 | 订阅管理展示直接读接口 `allowed_models`；订阅类操作必须单独成变更文档并经计划/应用链路 | 2026-12-29
- 参考实现 | 主检出 `reference/litellm`、`reference/new-api` | 本机参考克隆 | 本议题只调整管理面订阅可用模型读取口径与校验，不涉及数据面、计费算法或对外协议移植，未引用或复制参考实现代码；本机无 cc-switch 克隆 | 2026-12-29
- 外部库 | 无新增或升级外部库；未调用外部文档 | — | 实现只使用仓库现有 Python FastAPI、React 代码与 JSON 模板 | 2026-12-29
