# 351 Kimi 订阅可用模型随当前模板更新

- 关联议题：#351（缺陷，P1，v0.2.2）
- 适用规范：[admin-python.md](../conventions/admin-python.md)、[frontend.md](../conventions/frontend.md)、[clean-code.md](../conventions/clean-code.md)
- 预期偏离：无

## 背景与约束

新建接入方向导校验所属订阅可用模型时，读的是订阅所引用套餐版本的发布快照 `billing_plans.rate_limits_json.allowed_models`（`aigateway-admin/server/subscriptions/service.py:237`）。Kimi 订阅不变、模板新增或淘汰模型后，旧套餐版本快照仍拦住新增模型；向导加载订阅时还会按旧白名单交集过滤，可能把既有订阅隐藏（`ProviderWizard.tsx:161-164`）。

约束按 AC-1 至 AC-4 与 owner 口径：既有 Kimi 订阅、套餐版本、计费与分摊、既有绑定保持不变，可用模型随当前模板与套餐目录更新；只改 Kimi（`preset_id = kimi-coding`、`product_line = kimi_code`），不改非 Kimi 模板、其他接入方、网关数据面、计费引擎和订阅模板名单。不新建、升级或更换订阅与套餐版本，不自动改写已有接入方已配置的模型。

## 方案

### 可用模型从当前模板目录读取（AC-1、AC-4）

当前 Kimi 订阅的模型名单取管理面当前订阅模板目录 `aigateway-admin/server/subscriptions/official_subscription_templates.json:2` 中与订阅 `plan_id` 匹配（接入方类型可定位时同时匹配 `preset_id`）的 Kimi 条目（`preset_id = kimi-coding`、`product_line = kimi_code`），取该条目的 `models` 字段（`:272`、`:351`、`:434`、`:517`）。模板随版本发布更新后既有订阅立即按新名单生效。不取网关接入方模板 `gateway/provider-presets.json:709` 的 `default_models`，它不区分 Plus、Pro 等档位，只用于协议、地址与 client/upstream 别名映射。

区分两个口径：

- 模板侧可用集：后端 `list_subscriptions`、`get_subscription` 读取时派生（`server/subscriptions/service.py:230-266`），Kimi 订阅返回的 `allowed_models` 即此集合；订阅管理页、向导与 `GET /api/subscriptions`（含 `model` 查询过滤，`service.py:260-261`）共用。`plan_version` 与计费字段仍取原套餐版本；非 Kimi 订阅保持原快照逻辑。
- 向导可用范围：模板侧可用集与向导本次从上游模型列表接口（`POST /api/provider-models`，按预设 `models_url` 拉取）返回的模型，按预设 `default_models` 的 client/upstream 别名归一后取交集；向导展示、标不可用、勾选与提交校验按该范围。上游返回但不在模板侧集的模型标不可用、不可选；模板保留但上游已不返回的模型不属于向导可用范围。尚未获取上游模型列表时向导先展示模板侧集，并注明获取后按交集校准。

两处不要求始终相等：模板保留但上游已不返回的模型仍在模板侧集（接口与订阅管理页可能列出），但不进入向导可用范围；验证按各自定义分别核对。

回退与空集口径：模板目录不可读、匹配不到 Kimi 条目或条目 `models` 不合法时，回退套餐版本 `rate_limits_json.allowed_models` 快照；后端读接口与后端绑定校验共用同一派生函数与回退口径，前端直接消费接口结果，保证展示与校验一致。Kimi 订阅最终可用集为空且不含显式 `*` 时按「没有可用模型」处理，前后端都拦截，不当作「不限」；只有显式包含 `*` 才表示不限（沿用现有语义）。模板条目或套餐版本快照缺失、为空、类型异常都走上述失败关闭口径，不跳过校验。订阅 API-Key 验证 `server/subscriptions/access.py:219-220` 本就取模板 `models` 并按预设别名匹配上游列表，保持不变。

### 套餐版本与计费解耦（AC-4）

计费与分摊继续按 `billing_plan_holdings.plan_id`、`plan_version` 读取 `billing_plans` 的 `price_json`、`quotas_json`、`credit_charge_json`、`overage_json`、`eligibility_json` 与 `rate_limits_json` 快照；分摊算法 `holding_covers_model`、`compute_weight`、`allocate_amount` 不改（`server/subscriptions/cost.py:121-130`、`:241-260`）。套餐版本的 `rate_limits_json.allowed_models` 保留为发布时的静态快照，仅继续供分摊评级使用，不再作为 Kimi 订阅可用模型的展示与校验来源。

套餐版本数据上不新增字段，也不表达「当前可用模型」；当前可用模型只在读取时由模板目录派生，不写入库。因此无新表、无新列、无迁移、无存量数据变化，不改生产数据；订阅行、套餐版本、绑定关系、历史用量与已保存分摊记录都不受影响。

### 各样本行为

| 样本 | 行为 |
| --- | --- |
| 模板新增模型 | 当前模板条目 `models` 含新模型，模板侧集与向导可用范围都包含（上游返回时）；可勾选并成功创建接入方，订阅与套餐版本不变 |
| 模板淘汰模型 | 当前模板不含该模型，模板侧集与向导范围都不含；上游仍返回时在向导标为不可用、不可新选；已选的保留并列出、阻止继续 |
| 上游淘汰模型 | 模板侧集仍可能含该模型，接口与订阅管理页按模板侧集展示；向导可用范围不含，刷新模型列表后已选模型保留、标不可用并列出、阻止提交，不静默删除 |
| 空集或异常 | 模板条目与套餐版本快照均缺失、为空、类型异常且无 `*` 时，前后端都按无可用模型拒绝，不当作不限 |
| 只选部分可用模型 | 允许，只为所选模型创建接入点与线路，不自动补全其余可用模型 |
| 旧套餐版本订阅 | 可用模型仍按当前模板条目派生；`plan_version` 与计费字段保留旧版本，不升级、不换版本 |
| 切换订阅 | 按新选订阅各自的当前模板条目派生；不在新范围的原已选模型保留并标不可用、阻止提交，不静默丢弃 |
| 非 Kimi 模板 | 保持套餐版本快照白名单与原有过滤、校验，不受本次改动 |

### 向导展示与前后端拦截（AC-1、AC-2、AC-3）

- 展示：`ProviderWizard.tsx` 加载订阅时，Kimi 只按生效中、未开始状态筛选，不再按旧白名单与模板的交集隐藏既有订阅；`WizardSubscriptionSection.tsx` 在选中订阅后立即展示向导可用范围（模型列表已获取时为模板侧集与上游返回模型的交集，未获取时先展示模板侧集并注明获取后校准），不必等到预览。
- 模型勾选：`WizardModelsSection.tsx` 与 `ProviderWizard.tsx` 按向导可用范围把模型标为不可用并禁用新勾选，同时给出文字说明，不只靠颜色；首次获取模型列表可沿用现有默认推荐勾选，刷新模型列表不得覆盖或静默删除已选集合，已选但不在新列表或不在向导范围内的模型保留并标为不可用、单独列出提示，由管理员显式取消。
- 提交拦截：`providerWizardOps.ts` 提交时校验 `selectedModels` 全集，不沿用只遍历当前 `models` 数组的 `chosen` 过滤（`providerWizardOps.ts:112` 会漏掉刷新后不在列表的已选项）：按别名归一后每个已选模型都须在向导可用范围内，包括不在当前上游列表或不在模板侧集的模型；存在不可用模型时不生成任何变更操作，列出并阻止进入预览；管理员显式取消后放行。既有订阅路径仍只生成 `subscription_binding.upsert`，不生成 `billing_plan.publish` 或 `billing_plan_holding.upsert`；新建订阅沿用当前模板条目 `models` 并同样经过后端绑定校验。
- 后端拦截：订阅服务的 `subscription_binding.upsert` 计划与应用校验（`server/subscriptions/service.py:888` 的 `_validate_ops`）对 Kimi 订阅、`scope_kind` 为 `provider_id` 或 `endpoint_id` 的绑定做模型校验：这两个范围指向登记库 `endpoints` 表（`providers` 表没有 `model_name`）——`provider_id` 读取 `endpoints.provider_id = scope_value` 的全部线路 `model_name`（含停用线路，不按 `enabled` 过滤），`endpoint_id` 读取 `endpoints.id = scope_value` 对应行的 `model_name`。全部模型须在 Kimi 订阅模板侧可用集内（与读接口共用派生与回退函数）；存在超范围模型、provider/endpoint 不存在、provider 名下无线路、`model_name` 缺失或登记库不可读时按失败关闭(Fail Closed)拒绝并给出模型或原因。沿用现有变更文档错误报告与错误通道（`server/system/change_routes.py:117-120`），不新增错误码；非 Kimi 订阅及其他 `scope_kind` 保持原校验。

### 不做什么与接口边界

不修改订阅模板与套餐目录的模型名单、额度定义，不做模板编辑或模型淘汰审批；不改网关选路、凭证、数据面协议；不改计费单价、规则、分摊算法与历史记录；不自动停用或改写已有接入方、接入点与绑定。涉及多条关联议题：无；不依赖其他订阅议题，与网关数据面、计费引擎的接口不变。

## 取舍

- 读取时派生，不回写套餐版本或同步快照：回写需要修改订阅与套餐版本、为模型增删发版或迁移存量，违反 AC-4 且会触发订阅变更与分摊重算；派生让旧套餐版本订阅自动跟随模板，代价是每次读取多加载一次只读模板目录。
- 计费评级继续用套餐版本快照，不改用当前模板：分摊重算依赖当前模板时，被淘汰模型的历史用量会从已评级变成模型不在白名单而未评级，历史记录会变；解耦后计费口径稳定，代价是旧套餐版本快照未包含的新模型用量按 `model_not_covered` 记为未评级；若要让新模型参与分摊，应另开议题调整计费口径或发布套餐版本，本议题不改。
- 后端口径只认模板目录，不把上游实时模型列表写进后端校验：后端无上游密钥且不应在变更校验里访问外部网络；上游淘汰由向导获取的模型列表拦截，模板淘汰由后端校验兜底。
- 只改 Kimi：其他厂商订阅仍有既有校验契约，一起改会扩大影响面，不在本议题范围。

## 对钱、权限、数据结构、对外协议的影响

- 钱：无。不改计价、额度、套餐版本与分摊算法；不产生新订阅、套餐版本、账单或分摊调整。
- 权限：无新增或修改权限动作与二次认证；沿用现有读取会话与变更权限（`config.write`、`price.write`）。
- 数据结构：无表、无列、无迁移、无存量数据写入；不改 `billing_plans`、`billing_plan_holdings`、`subscription_bindings`、`subscription_usage_daily`、分摊表与注册表。
- 对外协议：管理面 `GET /api/subscriptions` 与 `GET /api/subscriptions/{id}` 形状不变，Kimi 订阅的 `allowed_models` 取模板侧可用集，`model` 查询过滤同步按该集合生效；`POST /api/provider-models` 形状不变，仅由向导按当前范围与别名匹配结果展示；`subscription_binding.upsert` 增加 Kimi 模型范围校验，拒绝走既有变更文档错误报告；网关接口、数据面协议、环境变量与日志字段不变。

## 回滚

无数据结构、迁移与存量状态，撤回提交即恢复原行为：Kimi 订阅重新按套餐版本快照展示与校验；无需数据回滚与部署顺序要求，新旧前端兼容同一接口字段。

## 验证映射

| 验收条件 | 验证方式与可观察行为 |
| --- | --- |
| AC-1 | 隔离环境准备旧套餐版本快照与当前 Kimi 模板存在差异的既有订阅，模板新增 C、淘汰 B，并构造模板保留但上游不返回的 D：分别核对（1）`GET /api/subscriptions`、详情与订阅管理页按模板侧可用集展示，含 C、不含 B，`?model=C` 包含该订阅、`?model=B` 不包含，`plan_version` 不变；（2）向导选 Kimi 模板并获取模型列表后选该订阅，所属订阅区立即显示向导可用范围（模板侧集与上游返回模型的交集），含 C、不含 B 与 D；接口可能含 D 而向导不含，两处分别符合各自口径，不要求始终相等 |
| AC-2 | 向导中向导可用范围外模型标不可用且不能新勾选；先选旧模型再选或切换订阅，旧模型保留并列出为不可用，预览被阻止且不生成变更；已选 D 后刷新模型列表（模板保留、上游不再返回），已选集合保留 D、标不可用并列出、阻止预览与提交，显式取消后可继续；直接调变更接口提交越界 `subscription_binding.upsert`，`provider_id`（含停用线路）与 `endpoint_id` 两种范围均被拒并指出模型；provider/endpoint 不存在、provider 名下无线路、`model_name` 缺失、登记库不可读、可用集为空且无 `*` 时前后端均按失败关闭拒绝；改选仅当前可用模型后可继续到预览并提交 |
| AC-3 | 既有订阅与新建订阅两种模式分别勾选当前可用模型提交：两种模式都经过后端 Kimi 绑定校验，新订阅模式按当前模板新建可通过，越界绑定被拒；预览无旧白名单错误，应用后接入方出现在管理面列表且所选模型线路启用；既有订阅路径只读库断言只新增接入方、对应线路与一条 `subscription_bindings`，`billing_plans` 无新增行或版本号变化（无 `billing_plan.publish`）、`billing_plan_holdings` 无新增或字段变化且 `plan_version` 不变 |
| AC-4 | 操作前后对照订阅管理展示与只读库记录：订阅行、`plan_version`、对应 `billing_plans` 各计费 JSON、已有绑定、历史用量与分摊记录均不变；模板新增模型在模板侧集与向导可用范围可选、模板淘汰模型两处均不可选、上游淘汰模型仅在向导刷新后标不可用并阻止且不改接口模板侧口径；模板更新后旧订阅模板侧集随之变化且无订阅写入。生产核对只读查询现有 Kimi 订阅的 `plan_id`、`plan_version`、套餐版本允许模型与当前模板差异，不写生产数据 |

## 人话讲解

**一句话**：Kimi 订阅的可用模型改成跟着当前模板和套餐目录走，订阅本身和计费保持原样。

**打个比方**：会员卡（订阅）的价钱和额度没变，但「这张卡能选哪些型号」改看店里今天挂出的 Kimi 档位菜单（当前模板目录），不再照办卡当天打印的旧清单；老卡马上认新菜，也不再认下架的菜。管理页照菜单展示，向导还会再核对一遍今天后厨实际能做的菜（上游实时列表）。

**具体怎么改**：后端读订阅时直接从当前模板对应的 Kimi 条目取模型名单，作为「模板侧可用集」返回，订阅管理页和接口都看它；向导拿到这份名单后，再和这次从上游取回的模型列表取交集，作为向导可用范围，选中订阅就显示，把范围外模型标灰、禁止勾选，已经选中的旧模型（包括刷新后上游不再返回的）不悄悄删掉，而是列出来拦住，等管理员自己取消；提交时前端按选中全集校验，后端在绑定订阅时也按模板侧集校验，绕过界面同样会被拒；计费分摊仍按原来的套餐版本快照，历史记录和存量数据都不动。

**容易混淆的地方**：管理页和接口只按模板名单，向导还多看一层上游当前列表，所以上游已下架但模板还在的模型管理页可能仍列出，向导里不可选；名单为空且没有 `*` 时按无可用模型拦截，不当作不限；非 Kimi 订阅保持原逻辑；已有接入方里已经配置的模型和绑定不会被自动改动。

**总结**：只把 Kimi 订阅可用模型的来源从旧快照换成当前模板，并区分模板侧集与向导交集口径，由前后端共同拦截；订阅、套餐版本、计费与历史都不动。

## 检索证据

- gh | `gh issue view 351 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body,comments` | GitHub Issues | owner 10:27 范围决定为订阅不变、可用模型随模板更新；当前正文 AC-1 至 AC-4；story-review PASS 被审故事正文 SHA-256 `44d156b0940bda44f5282fb9c571f2122cbbd69aa6fabbe639e8b92841746daa`（补入设计链接前） | 2026-12-29
- gh | `gh api repos/OntologyAgent/ai-gateway/issues/351/dependencies/blocked_by` | GitHub Issues | 返回空列表，无原生 blocked by 依赖 | 2026-12-29
- gh | `gh issue view 310 --repo OntologyAgent/ai-gateway --json body` | GitHub Issues | 设计文档链接栏用反引号包裹 `docs/design/<议题号>-<短名>.md` | 2026-12-29
- rg | `rg -n "allowed_models|plan_version|subscription_binding" aigateway-admin/server aigateway-admin/src` | 仓库管理面 | `list_subscriptions` 的 `allowed_models` 取自套餐版本 `rate_limits_json.allowed_models`（`server/subscriptions/service.py:237`）；`_validate_ops`（`:888`）可加 Kimi 模型范围拦截；`ProviderWizard.tsx:161-164`、`providerWizardOps.ts:207-218` 使用该字段过滤与校验 | 2026-12-29
- rg | `rg -n '"template_version"|"template_id": "kimi-code' aigateway-admin/server/subscriptions/official_subscription_templates.json` | 仓库管理面订阅模板 | `template_version` `2026-12-23.2`；Kimi Plus 的 `models` 5 个，Pro/Max/Ultra 7 个，`preset_id = kimi-coding`、`product_line = kimi_code`；条目行号 `:272`、`:351`、`:434`、`:517` | 2026-12-29
- rg | `rg -n "models|preset_id|default_models" aigateway-admin/server/subscriptions/templates.py gateway/provider-presets.json aigateway-admin/server/subscriptions/access.py` | 仓库管理面与网关 | 订阅模板校验 `models` 非空（`templates.py:82-96`）并按 `preset_id`/`model` 匹配（`:301-320`）；`kimi-coding` 预设提供协议、地址、`models_url` 与 client/upstream 别名（`gateway/provider-presets.json:709`）；`verify_key` 按模板 `models` 与别名匹配上游列表（`access.py:219-220`） | 2026-12-29
- rg | `rg -n "provider_models|PROVIDER_MODELS|provider-models" aigateway-admin/server/system/inventory_routes.py aigateway-admin/src/lib/presets.ts` | 仓库管理面 | 向导经 `POST /api/provider-models` 按预设 `models_url` 拉上游模型列表，返回 `models[].id` 作为勾选项 | 2026-12-29
- rg | `rg -n "PLAN_COLUMNS|PLAN_JSON_FIELDS|eval_billing_plan_holding_upsert" aigateway-admin/server/pricing/plan.py`；`rg -n "def subscriptions_list|def subscription_detail" aigateway-admin/server/pricing/routes.py` | 仓库管理面后端 | 套餐版本 JSON 字段与持有不可变字段（`plan.py:31-48`、`:686-760`）；`GET /api/subscriptions` 与详情为现有读接口（`routes.py:634-664`、`:721-734`） | 2026-12-29
- rg | `rg -n "holding_covers_model|compute_weight|def _rate_usage" aigateway-admin/server/subscriptions/cost.py aigateway-admin/server/subscriptions/service.py` | 仓库管理面后端 | 分摊评级按套餐版本 `rate_limits_json.allowed_models` 判断模型覆盖（`cost.py:121-130`、`:241-260`）；历史分摊由用量事件与套餐版本重算（`service.py:371-502`），故保持快照来源不动 | 2026-12-29
- rg | `rg -n "CREATE TABLE IF NOT EXISTS providers|CREATE TABLE IF NOT EXISTS endpoints|model_name" gateway/src/migrate/spec.rs` | 仓库网关迁移规格 | `providers` 表无 `model_name`；`endpoints` 表有 `provider_id`、`model_name`、`enabled` 列（`spec.rs:52-73`），是绑定校验按 provider_id / endpoint_id 读取模型名的依据 | 2026-12-29
- rg | `rg -n "WizardModelsSection|WizardSubscriptionSection|buildProviderWizardSubmit|fetchSubscriptions" aigateway-admin/src/components/app aigateway-admin/src/lib aigateway-admin/src/pages/Subscriptions.tsx` | 仓库管理面前端 | 现有订阅筛选、模型获取、勾选与提交校验（`ProviderWizard.tsx:143-179`、`:235-258`、`:322-361`；`WizardSubscriptionSection.tsx:113-130`、`216-220`；`WizardModelsSection.tsx:79-121`；`providerWizardOps.ts:112-114`、`:153-220`；`subscriptions.ts:285-434`）；`providerWizardOps.ts:112` 只遍历当前 `models`，已选但不在列表的计算需改为校验 `selectedModels` 全集；订阅管理展示 `allowed_models`（`Subscriptions.tsx:577`） | 2026-12-29
- rg | `rg -n "subscription_service|has_subscription_ops|is_subscription_only_ops" aigateway-admin/server/system/change_routes.py` | 仓库管理面 | 订阅类操作必须单独成变更文档并经计划/应用链路（`change_routes.py:65-70`、`:117-120`） | 2026-12-29
- git | `git log --all --oneline -- aigateway-admin/server/subscriptions/official_subscription_templates.json aigateway-admin/src/lib/providerWizardOps.ts` | 仓库历史 | `de27915a` 为 Kimi Code 模板模型白名单、Key 验证模型名映射与向导内联订阅的引入点，旧套餐快照与模板白名单的耦合来自该实现 | 2026-12-29
- git | `git -C <主检出>/reference/litellm rev-parse --short HEAD`、`git -C <主检出>/reference/new-api rev-parse --short HEAD`、`git -C <主检出>/../cc-switch rev-parse --short HEAD` | 本机参考克隆（以主检出为基准） | LiteLLM `1ff4875f`、new-api `6e40d9a`、cc-switch `2773c2fee` 均存在；本议题只调整管理面订阅可用模型读取口径与校验，不涉及数据面、计费算法或对外协议移植，未引用或复制参考实现代码 | 2026-12-29
- Context7 | 未调用（无新增或升级外部库，无外部接口变更） | — | 实现只使用仓库现有 Python FastAPI、React 代码与 JSON 模板 | 2026-12-29
