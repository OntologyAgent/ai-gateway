# 351 Kimi 订阅可用模型与评级覆盖随当前模板更新

- 关联议题：#351（缺陷，P1，v0.2.2）
- 适用规范：[admin-python.md](../conventions/admin-python.md)、[frontend.md](../conventions/frontend.md)、[clean-code.md](../conventions/clean-code.md)
- 预期偏离：无

## 背景与约束

新建接入方向导校验所属订阅可用模型时，读的是订阅所引用套餐版本的发布快照 `billing_plans.rate_limits_json.allowed_models`（`aigateway-admin/server/subscriptions/service.py:237`）。Kimi 订阅不变、模板新增或淘汰模型后，旧套餐版本快照仍拦住新增模型；向导加载订阅时还会按旧白名单交集过滤，可能把既有订阅隐藏（`ProviderWizard.tsx:161-164`）。

约束按 AC-1 至 AC-4 与 owner 方案 B：既有 Kimi 订阅、套餐版本、绑定关系保持不变，可用模型随当前模板与套餐目录更新；Kimi 计费评级覆盖调整为覆盖当前模板新增模型，同时历史用量评级与历史分摊结果不因模板淘汰或当前模板变化而改变。只改 Kimi（`preset_id = kimi-coding`、`product_line = kimi_code`），不改非 Kimi 模板、其他接入方、网关数据面、订阅模板名单、计费单价与分摊算法；不新建、升级或更换订阅与套餐版本，不自动改写已有接入方已配置的模型。

## 方案

### 可用模型从当前模板目录读取（AC-1、AC-4）

当前 Kimi 订阅的模型名单取管理面当前订阅模板目录 `aigateway-admin/server/subscriptions/official_subscription_templates.json` 中与订阅 `plan_id` 匹配（接入方类型可定位时同时匹配 `preset_id`）的 Kimi 条目，取该条目的 `models` 字段；模板发布更新后既有订阅立即按新名单生效。不取网关接入方模板 `provider-presets.json` 的 `default_models`，它不区分 Plus、Pro 等档位，只用于协议、地址与 client/upstream 别名映射。

区分两个口径：

- 模板侧可用集：后端 `list_subscriptions`、`get_subscription` 读取时派生，Kimi 订阅返回的 `allowed_models` 即此集合；订阅管理页与 `GET /api/subscriptions`（含 `model` 查询过滤，`service.py:260-261`）使用它。`plan_version` 与计费字段仍取原套餐版本；非 Kimi 订阅保持原快照逻辑。
- 向导可用范围：模板侧可用集与向导本次从上游模型列表接口（`POST /api/provider-models`，按预设 `models_url` 拉取）返回的模型，按预设 `default_models` 的 client/upstream 别名归一后取交集；向导展示、标不可用、勾选与提交校验都按该范围。上游返回但不在模板侧集的模型标不可用、不可选；模板保留但上游已不返回的模型不属于向导可用范围。尚未获取上游模型列表时向导先展示模板侧集，并注明获取后按交集校准。

两处不要求始终相等：模板保留但上游已不返回的模型仍在模板侧集（接口与订阅管理页可能列出），但不进入向导可用范围；验证按各自定义分别核对。

回退与空集口径：模板目录不可读、匹配不到 Kimi 条目或条目 `models` 不合法时，回退套餐版本 `rate_limits_json.allowed_models` 快照；后端读接口与后端绑定校验共用同一派生函数与回退口径，前端直接消费接口结果，保证展示与校验一致。Kimi 订阅最终可用集为空且不含显式 `*` 时按「没有可用模型」处理，前后端都拦截，不当作「不限」；只有显式包含 `*` 才表示不限（沿用现有语义）。模板条目或套餐版本快照缺失、为空、类型异常都走上述失败关闭口径，不跳过校验。

### Kimi 计费评级覆盖与历史稳定（AC-4）

现状：`_rate_usage`（`aigateway-admin/server/subscriptions/service.py:371-502`）按每条用量事件的 `ts` 实时评级，调用 `compute_weight`（`cost.py:241-260`）与 `holding_covers_model`（`cost.py:121-130`），模型覆盖只认订阅套餐版本的 `rate_limits_json.allowed_models`。`read_allocation` 每次读取实时重算（`service.py:742-761`），`run_allocation_draft` 重算并覆盖写 `subscription_usage_daily` 与草稿运行记录（`service.py:621-638`、`:651-680`、`:764-791`）。若直接改用当前模板与套餐快照的并集，模板以后淘汰某个模板新增模型时，该模型过去的事件会重新变成未评级，历史分摊随之改变。

覆盖规则（只改 Kimi）：

- 对 Kimi 订阅（套餐 `product_line = kimi_code` 或 `plan_id` 命中 Kimi 模板条目）的每条用量事件，覆盖集合取该订阅对应档位套餐版本 `rate_limits_json.allowed_models` 与事件发生时刻生效的 Kimi 模板条目 `models` 的并集；当前时刻的用量取最新历史条目（与当前模板条目一致），因此模板新增模型按对应档位的当前 Kimi 模板模型范围被覆盖。套餐版本沿用原有无限制语义（为空或含 `*` 视为覆盖全部）。非 Kimi 订阅仍只用套餐版本快照，判定与权重算法不变。
- 事件时模板版本由新增的只读历史文件 `aigateway-admin/server/subscriptions/official_subscription_template_history.json` 提供：按 Kimi `plan_id`（对应档位）记录 `template_version`、`effective_from`（UTC 秒级）与 `models`；每条事件取 `effective_from <= 事件 ts` 的最新条目；早于首条条目或事件时间无法解析时只按套餐版本快照（与修复前口径一致）。首个条目以当前 Kimi 模板各条目 `models` 为内容，`effective_from` 取本次修复发布生效时间；此后 Kimi 模板 `models` 增删随模板发布追加新条目，`effective_from` 取该次模板变更生效时间。加载时校验文件结构与时间顺序；当前模板中仍存在的每个 Kimi `plan_id` 最新条目 `models` 应与当前模板条目一致，该一致性由模板变更同发布追加历史条目与实现校验保证。运行时若当前模板与最新历史条目不一致，评级仍按历史文件已记录版本判定，不用当前模板改写历史；历史文件缺失或结构损坏时 Kimi 评级回退仅套餐版本快照，不报读取失败。
- 覆盖只决定能否评级：`compute_weight` 的积分/系数/token 回退计算、`allocate_amount` 分摊算法、账单金额与套餐版本 JSON 不变。模板新增模型在事件时模板版本生效后按原套餐版本系数评级并进入分摊分母与分摊行；模板淘汰后旧事件仍按事件时模板版本或套餐版本快照判定，评级与分摊结果不变。历史账期重读或重算使用同一事件时规则，上线前事件仍走快照口径；已落库的历史行不被迁移或回填改写，草稿重算按原逻辑写出同值。

实现落点：`templates.py` 增加历史文件只读加载、校验与按 `plan_id` 和时刻取模型集合；`cost.py` 的 `holding_covers_model`、`compute_weight` 增加可选额外覆盖模型参数（默认空，旧调用与测试兼容）；`service.py` 的 `_compute_state` 每次计算加载一次历史并传给 `_rate_usage`，后者对 Kimi 事件按事件 `ts` 取模板版本传给 `compute_weight`；`subscription_usage_daily`、`cost_allocation_runs`、`cost_allocation_lines` 表结构与 `trace_json` 形状不变。

### 各样本行为

| 样本 | 行为 |
| --- | --- |
| 模板新增模型 | 模板侧集与向导可用范围包含（上游返回时）；评级覆盖在模板版本 `effective_from` 后包含该模型，新用量按原套餐版本系数评级并计入分摊，评级不是未评级且进入分摊结果；订阅与套餐版本不变 |
| 模板淘汰模型 | 当前模板侧集与向导范围都不含，后端绑定校验拒绝；历史事件按事件时模板版本与套餐快照并集判定，评级与历史分摊不变；淘汰后新事件若无套餐快照覆盖则为未评级 |
| 上游淘汰模型 | 模板侧集仍可能含该模型，接口与订阅管理页按模板侧集展示；向导可用范围不含，刷新模型列表后已选模型保留、标不可用并列出、阻止提交；不影响历史评级与分摊 |
| 上线前历史用量 | 事件 `ts` 早于首条模板历史 `effective_from` 时只按套餐版本快照，与修复前评级、分摊一致 |
| 空集或异常 | 模板条目与套餐版本快照均缺失、为空、类型异常且无 `*` 时，前后端按无可用模型拒绝；评级侧历史文件异常回退仅套餐版本快照，不当作不限 |
| 只选部分可用模型 | 允许，只为所选模型创建接入点与线路，不自动补全其余可用模型 |
| 旧套餐版本订阅 | 可用模型按当前模板条目；评级覆盖为旧套餐版本快照与事件时模板版本的并集；`plan_version`、计费字段与计费系数、权重计算规则保留旧版本，不升级、不换版本 |
| 切换订阅 | 按新选订阅各自的当前模板条目派生可用范围；不在新范围的原已选模型保留并标不可用、阻止提交，不静默丢弃 |
| 非 Kimi 模板 | 保持套餐版本快照的可用模型、评级与原有过滤、校验，不受本次改动 |

### 向导展示与前后端拦截（AC-1、AC-2、AC-3）

- 展示：`ProviderWizard.tsx` 加载订阅时，Kimi 只按生效中、未开始状态筛选，不再按旧白名单与模板的交集隐藏既有订阅；`WizardSubscriptionSection.tsx` 在选中订阅后立即展示向导可用范围（模型列表已获取时为模板侧集与上游返回模型的交集，未获取时先展示模板侧集并注明获取后校准），不必等到预览。
- 模型勾选：`WizardModelsSection.tsx` 与 `ProviderWizard.tsx` 按向导可用范围把模型标为不可用并禁用新勾选，同时给出文字说明，不只靠颜色；首次获取模型列表可沿用现有默认推荐勾选，刷新模型列表不得覆盖或静默删除已选集合，已选但不在新列表或不在向导范围内的模型保留并标为不可用、单独列出提示，由管理员显式取消。
- 提交拦截：`providerWizardOps.ts` 提交时校验 `selectedModels` 全集，不沿用只遍历当前 `models` 数组的 `chosen` 过滤（`providerWizardOps.ts:112` 会漏掉刷新后不在列表的已选项）：按别名归一后每个已选模型都须在向导可用范围内，包括不在当前上游列表或不在模板侧集的模型；存在不可用模型时不生成任何变更操作，列出并阻止进入预览；管理员显式取消后放行。既有订阅路径仍只生成 `subscription_binding.upsert`，不生成 `billing_plan.publish` 或 `billing_plan_holding.upsert`；新建订阅沿用当前模板条目 `models` 并同样经过后端绑定校验。
- 后端拦截：订阅服务的 `subscription_binding.upsert` 计划与应用校验（`server/subscriptions/service.py` 的 `_validate_ops`）对 Kimi 订阅、`scope_kind` 为 `provider_id` 或 `endpoint_id` 的绑定做模型校验：这两个范围指向登记库 `endpoints` 表（`providers` 表没有 `model_name`）——`provider_id` 读取 `endpoints.provider_id = scope_value` 的全部线路 `model_name`（含停用线路，不按 `enabled` 过滤），`endpoint_id` 读取 `endpoints.id = scope_value` 对应行的 `model_name`。全部模型须在 Kimi 订阅模板侧可用集内（与读接口共用派生与回退函数）；存在超范围模型、provider/endpoint 不存在、provider 名下无线路、`model_name` 缺失或登记库不可读时按失败关闭(Fail Closed)拒绝并给出模型或原因。沿用现有变更文档错误报告与错误通道，不新增错误码；非 Kimi 订阅及其他 `scope_kind` 保持原校验。

### 不做什么与接口边界

不修改订阅模板与套餐目录的模型名单、额度定义，不做模板编辑或模型淘汰审批；不改网关选路、凭证、数据面协议；不改计费单价、配额、套餐版本与分摊权重算法；按 owner 方案 B 只调整 Kimi 评级覆盖判定，不改写历史用量评级与历史分摊结果；不自动停用或改写已有接入方、接入点与绑定。涉及多条关联议题：无；不依赖其他订阅议题，与网关数据面、计费引擎的接口不变。

## 取舍

- 保留 Kimi 模板版本历史并按事件时间判定覆盖，不采用当前模板与套餐快照的并集：后者在模板淘汰模板新增模型时会改变该模型历史事件的评级与分摊；代价是新增并维护只读历史文件，模板 `models` 变更需随发布追加条目并在加载时校验一致。
- 历史版本放只读文件，不建库表、不做迁移：无需数据库结构变更、迁移与存量回填，也不在读路径写库；代价是历史不在数据库内审计，依赖随代码发布的历史文件与发布校验。
- 评级覆盖取套餐版本快照与事件时模板的并集，只扩张不收缩：保留旧套餐版本已覆盖模型及旧数据兼容，历史口径稳定；代价是套餐快照中已有模型即使模板淘汰仍可评级，被淘汰的仅是可选范围。
- 首条历史 `effective_from` 取本次修复发布生效时间：上线前事件仍走旧口径，修复上线本身不改变任何历史评级与分摊；代价是上线前模板已新增但未评级的旧事件不追溯改判。
- 只扩覆盖判定，不改计费单价、权重与分摊算法：满足 owner B 与不做什么，模板新增模型用量按原套餐版本系数计入分摊；需要分摊包含新模型用量，故订阅内分摊权重与金额会随新模型用量变化。
- 后端口径只认模板目录与历史，不把上游实时模型列表写进后端校验：后端无上游密钥且不在变更校验里访问外部网络；上游淘汰由向导模型列表拦截。
- 只改 Kimi：其他厂商订阅仍有既有校验与评级契约，一起改会扩大影响面，不在本议题范围。

## 对钱、权限、数据结构、对外协议的影响

- 钱：计费单价、额度、套餐版本与分摊算法不变；按方案 B 调整 Kimi 评级覆盖后，当前模板（事件时版本）新增模型的用量由原先未评级、不进分摊分母，变为按原套餐版本系数评级并计入该订阅分摊；账单金额不变，同一账单在各用量行之间的分摊按新权重分配。模板淘汰不改变历史评级与历史分摊结果。
- 权限：无新增或修改权限动作与二次认证；沿用现有读取会话与变更权限（`config.write`、`price.write`）及用量汇总读取权限。
- 数据结构：无数据库表、列变更，无迁移，无存量数据写入或回填；新增只读历史文件 `official_subscription_template_history.json` 随管理面代码发布，不改 `official_subscription_templates.json` 现有名单与额度，不触碰订阅、套餐版本、绑定、历史用量与分摊表。
- 对外协议：管理面 `GET /api/subscriptions`、`GET /api/subscriptions/{id}` 与分摊接口形状不变，Kimi 订阅 `allowed_models` 取模板侧可用集，`model` 查询过滤同步按该集合生效；分摊结果的数值口径按方案 B 对新模型用量评级计入，字段不变；`subscription_binding.upsert` 增加 Kimi 模型范围校验，拒绝走既有变更文档错误报告；网关接口、数据面协议、环境变量与日志字段不变。

## 回滚

撤回本提交并发布上一版管理面即可回到 `e05ce12d` 行为：可用模型模板派生与前后端拦截保留，Kimi 评级恢复仅按套餐版本快照；无数据库结构、迁移与存量数据需要回滚，历史文件随代码回退。注意回滚前已按新覆盖评级并计入分摊的账期，回滚后重新读取或重算会按旧快照口径回到未评级，已落库的草稿与结果行不自动改写；如需完全回到本议题修复前，再回退可用模型派生提交。

## 验证映射

| 验收条件 | 验证方式与可观察行为 |
| --- | --- |
| AC-1 | 隔离环境准备旧套餐版本快照与当前 Kimi 模板存在差异的既有订阅，模板新增 C、淘汰 B，并构造模板保留但上游不返回的 D：分别核对（1）`GET /api/subscriptions`、详情与订阅管理页按模板侧可用集展示，含 C、不含 B，`?model=C` 包含该订阅、`?model=B` 不包含，`plan_version` 不变；（2）向导选 Kimi 模板并获取模型列表后选该订阅，所属订阅区立即显示向导可用范围（模板侧集与上游返回模型的交集），含 C、不含 B 与 D；接口可能含 D 而向导不含，两处分别符合各自口径，不要求始终相等 |
| AC-2 | 向导中向导可用范围外模型标不可用且不能新勾选；先选旧模型再选或切换订阅，旧模型保留并列出为不可用，预览被阻止且不生成变更；已选 D 后刷新模型列表（模板保留、上游不再返回），`selectedModels` 保留 D、标不可用并列出、阻止预览与提交，显式取消后可继续；直接调变更接口提交越界 `subscription_binding.upsert`，`provider_id`（含停用线路）与 `endpoint_id` 两种范围均被拒并指出模型；provider/endpoint 不存在、provider 名下无线路、`model_name` 缺失、登记库不可读、可用集为空且无 `*` 时前后端均按失败关闭拒绝；改选仅当前可用模型后可继续到预览并提交 |
| AC-3 | 既有订阅与新建订阅两种模式分别勾选当前可用模型提交：两种模式都经过后端 Kimi 绑定校验，新订阅模式按当前模板新建可通过，越界绑定被拒；预览无旧白名单错误，应用后接入方出现在管理面列表且所选模型线路启用；既有订阅路径只读库断言只新增接入方、对应线路与一条 `subscription_bindings`，`billing_plans` 无新增行或版本号变化（无 `billing_plan.publish`）、`billing_plan_holdings` 无新增或字段变化且 `plan_version` 不变 |
| AC-4 | 隔离环境准备既有 Kimi 订阅（旧套餐版本快照含 B、不含 C，模板历史版本含新增模型 C 与淘汰模型 B）：（1）C 在对应档位模板版本 `effective_from` 后有可产生用量的请求，读取分摊时 C 用量为已评级、不出现 `model_not_covered`，其权重与 tokens 计入已分摊行与汇总，`summary.unrated` 无 C；执行草稿后 `subscription_usage_daily` 中 C 为 rated，C 出现在 `cost_allocation_lines`；（2）B 在模板淘汰生效前有历史用量，记录评级与分摊结果后追加移除 B 的模板历史版本并更新当前模板：重读历史账期与重跑草稿，B 仍按事件时模板版本/套餐快照评级，历史用量评级与分摊行金额、权重、汇总逐项不变；早于首条历史 `effective_from` 的历史事件结果同样不变；B 淘汰后不可选；（3）订阅行、`plan_version`、`billing_plans` 各计费 JSON、`billing_plan_holdings`、已有绑定、历史用量与分摊记录均不变；新增模型在模板侧集与向导可用范围可选、模板与上游淘汰模型按前述口径不可选；非 Kimi 订阅评级仍只按套餐版本快照；生产核对只读查询现有 Kimi 订阅的 `plan_id`、`plan_version`、套餐版本允许模型与当前模板差异，不写生产数据 |

## 人话讲解

**一句话**：Kimi 订阅的可用模型和计费评级覆盖都改成跟着模板走，订阅和套餐版本不动，历史用量和分摊也不会被模板变化改写。

**打个比方**：会员卡（订阅）的价钱和额度没变，但「这张卡能选哪些型号」和「记账时认哪些型号」改看店里今天挂出的 Kimi 档位菜单（当前模板目录），不再照办卡当天打印的旧清单；管理页照菜单展示，向导还会再核对一遍今天后厨实际能做的菜（上游实时列表）。记账用的历史菜单每一版都留底并写明生效时间，所以菜下架后，过去按当时菜单记过的账不会重算。

**具体怎么改**：可用模型部分和原来一样，后端读订阅时从当前模板取名单，向导再和上游当前列表取交集；某款新菜上架后，新模型用量按「旧套餐版本清单 ∪ 这条请求发生时生效的模板菜单」判断覆盖，能正常评级并计入分摊；每版 Kimi 模板的模型名单与生效时间记在只读历史文件里，旧菜下架不影响它生效期间的历史事件，修复上线前的老事件仍只按旧套餐版本快照；套餐版本、单价、分摊算法与已落库的草稿和历史记录都不迁移、不手改。

**容易混淆的地方**：可用模型展示看当前模板，向导再和上游当前列表取交集，计费评级看事件发生时的模板历史与套餐版本快照并集，三套口径用途不同；模板淘汰只会让以后不能新选，不会把过去已评级的用量改成未评级；套餐快照里原有的模型即使模板淘汰仍可评级；非 Kimi 订阅保持原逻辑；已有接入方里已经配置的模型和绑定不会被自动改动。

**总结**：订阅、套餐版本与历史分摊不动；当前模板新增模型可评级并计入分摊，模板或上游淘汰不影响历史。

## 检索证据

- gh | `gh issue view 351 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body,comments` | GitHub Issues | #351 正文 SHA-256 `075a39cb000ae143cde84ad7076d95530b64932ac15b93ed5de353c9574f4bc4`（前 10 位 `075a39cb00`）；AC-4 与来源注明 owner 方案 B，评级按订阅对应档位的当前 Kimi 模板模型范围且结果不是未评级并计入分摊，模板淘汰不改历史用量与历史分摊 | 2026-12-29
- 读文件 | `aigateway-admin/server/subscriptions/service.py:230-266`、`:860-1010` | 仓库管理面后端 | `list_subscriptions` 的 `allowed_models` 取自套餐版本 `rate_limits_json.allowed_models`；`:260-261` 的 `model` 查询过滤复用 `allowed_models`；`subscription_binding.upsert` 经订阅服务计划/应用校验，可加 Kimi 模型范围拦截 | 2026-12-29
- 读文件 | `aigateway-admin/server/subscriptions/official_subscription_templates.json:272-276`、`:351-355`、`:434-438`、`:517-521` | 仓库管理面订阅模板 | `template_version` `2026-12-23.2`；Kimi Plus/Pro/Max/Ultra 的 `template_id` 在 272/351/434/517 行、`preset_id` 在 273/352/435/518 行、`plan_id` 在 276/355/438/521 行；Plus 的 `models` 5 个，Pro/Max/Ultra 7 个，`preset_id = kimi-coding`、`product_line = kimi_code`；模板文件无生效时间与历史版本 | 2026-12-29
- 读文件 | `aigateway-admin/server/subscriptions/templates.py:16`、`:82-96`、`:286-298`、`:301-320` | 仓库管理面后端 | 订阅模板默认路径与只读加载校验，`models` 非空去重，支持按 preset_id、model 匹配；无模板模型历史文件或生效时间字段，为新增历史加载与校验的落点 | 2026-12-29
- 读文件 | `aigateway-admin/server/subscriptions/cost.py:121-130`、`:241-260`；`aigateway-admin/server/subscriptions/service.py:371-502`、`:596-648`、`:651-680`、`:742-791` | 仓库管理面后端 | `holding_covers_model` 按套餐版本 `allowed_models` 判覆盖（空或含 `*` 为不限）；`compute_weight` 调用它后按系数/token 算权重；`_rate_usage` 按事件 `ts` 绑定持有与套餐版本；`_compute_state` 实时计算，`read_allocation` 只读重算，`run_allocation_draft` 覆盖写 `subscription_usage_daily` 与草稿 run，历史分摊依赖事件时覆盖稳定 | 2026-12-29
- 读文件 | `aigateway-admin/server/auth/store.py:513-582`、`:1437-1466` | 仓库管理面后端 | 订阅用量日表、分摊 run/lines 表结构与管理库 schema 校验/迁移入口；当前无模板模型版本表，方案 B 采用只读历史文件，不动库表与迁移 | 2026-12-29
- 读文件 | `gateway/provider-presets.json:709`；`aigateway-admin/server/system/inventory_routes.py:220-289`；`aigateway-admin/server/subscriptions/templates.py:82-96`、`:301-320` | 仓库网关与管理面 | `kimi-coding` 预设提供协议、地址、models_url 与 default_models 别名；向导经 `/api/provider-models` 拉上游列表；订阅模板校验 `models` 非空并支持按 preset_id、model 匹配 | 2026-12-29
- 读文件 | `gateway/src/migrate/spec.rs:52-73`；`aigateway-admin/server/pricing/bindings.py:49-65` | 仓库网关与管理面 | `providers` 表无 `model_name`，`endpoints` 表有 `provider_id`、`model_name`、`enabled`；按 provider_id 或 endpoint_id 查线路模型的依据 | 2026-12-29
- 读文件 | `aigateway-admin/server/pricing/plan.py:31-48`、`:686-760`；`aigateway-admin/server/pricing/routes.py:634-664`、`:721-734`、`:880-917` | 仓库管理面后端 | 套餐版本 JSON 字段与持有不可变字段；`GET /api/subscriptions`、详情、分摊读取与草稿重算为现有接口 | 2026-12-29
- 读文件 | `aigateway-admin/src/components/app/ProviderWizard.tsx:143-179`、`:235-258`、`:322-361`；`aigateway-admin/src/components/app/provider-wizard/WizardSubscriptionSection.tsx:113-130`、`:225-227`；`aigateway-admin/src/components/app/provider-wizard/WizardModelsSection.tsx:79-121`；`aigateway-admin/src/lib/providerWizardOps.ts:112-114`、`:153-220`；`aigateway-admin/src/lib/subscriptions.ts:285-434` | 仓库管理面前端 | 现有订阅筛选、模型获取、勾选与提交校验；`providerWizardOps.ts:112` 只遍历当前 `models`，已选但不在列表的计算需改为校验 `selectedModels` 全集；新订阅发布套餐版本，既有订阅只生成绑定 | 2026-12-29
- 读文件 | `aigateway-admin/src/pages/Subscriptions.tsx:577`；`aigateway-admin/server/system/change_routes.py:65-70`、`:117-120` | 仓库管理面 | 订阅管理展示直接读接口 `allowed_models`；订阅类操作必须单独成变更文档并经计划/应用链路 | 2026-12-29
- 参考实现 | 主检出 `reference/litellm`、`reference/new-api` | 本机参考克隆 | 本议题只调整管理面订阅可用模型读取口径、校验与 Kimi 评级覆盖判定，不涉及数据面或对外协议移植，未引用或复制参考实现代码；本机无 cc-switch 克隆 | 2026-12-29
- 外部库 | 无新增或升级外部库；未调用外部文档 | — | 实现只使用仓库现有 Python FastAPI、React 代码与 JSON 模板 | 2026-12-29
