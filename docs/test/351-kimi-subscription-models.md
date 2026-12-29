# #351 Kimi 订阅可用模型与评级历史稳定测试方案

## 基本信息

- 关联议题：#351（缺陷，P1，v0.2.2）
- 分支：`OntologyAgent/issue-351-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-351-design`
- 设计文档：`docs/design/351-kimi-subscription-models.md`（已审提交 `7f81d1c5`）
- 测试范围：覆盖 AC-1 至 AC-4。后端订阅读取派生可用模型与 `model` 过滤、模板回退；`subscription_binding.upsert` 的 `provider_id` / `endpoint_id` 模型范围校验与失败关闭；既有订阅绑定模板新增模型不新建或改写订阅与套餐版本；Kimi 评级覆盖按套餐版本快照与事件时模板历史并集、模板淘汰后历史评级与历史分摊稳定、上线前事件与历史文件异常回退快照；非 Kimi 订阅保持原快照口径。前端覆盖向导提交校验、空集与通配符、既有订阅只绑定不改套餐、新建订阅模板校验与向导接线。
- 不测范围：不改订阅模板/套餐目录名单与额度、计费单价与分摊算法；不测网关选路与数据面协议；不测生产数据迁移或回填（设计明确不做）；不测非 Kimi 订阅的可用模型派生改动（设计明确不改）。
- 测试框架与模拟(Mock)策略：
  - 管理面后端：`unittest` + 临时 SQLite 管理库、登记库与用量库（`TemporaryDirectory` 自动清理）；模板目录与只读历史文件写入临时 JSON 并通过模块路径常量打桩（`DEFAULT_TEMPLATE_PATH` 与历史文件路径属性），不访问网络与真实库。历史夹具结构为 `{"entries":[{"plan_id","template_version","effective_from","models"}]}`，`effective_from` 用 UTC 秒级 RFC 3339 时间；订阅、套餐、绑定操作走现有服务与变更计划/应用入口。
  - 管理面前端：`node --test` 纯函数测试与源码接线断言；`buildProviderWizardSubmit` 直接导入 `src/lib/providerWizardOps.ts` 验证提交结果，向导组件接线按源文本断言（沿用 `tests/frontend/systemInfo.test.mjs` 做法）；测试文件注册进 `scripts/check-frontend-pure.mjs`。

## 逐条验收条件（AC）覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | 后端 `test_kimi_subscription_allowed_models_follow_current_template_and_model_filter`、`test_kimi_subscription_falls_back_to_plan_snapshot_when_template_unavailable`；前端 `AC-1/AC-2 向导接线：不从订阅列表隐藏旧订阅、选中即展示可用范围、模型区禁用不可用项并保留已选` | 自动化后端接口测试 + 前端源码接线测试 | 见失败证据 1）：接口仍返回旧快照 `['kimi-k3.1-pro','k3-old-b']`，缺模板新增 `kimi-k3.2-flash`、`kimi-k3.3-new`；前端订阅候选仍按 `allowed_models` 交集过滤 | 见人工验收步骤 1 |
| AC-2 | 后端 `test_kimi_binding_rejects_out_of_range_and_fail_closed_cases`、`test_kimi_binding_empty_set_fails_closed_and_wildcard_allows`、`test_kimi_binding_accepts_template_new_model_and_validates_scope_kinds`；前端 `AC-2 刷新后已不在上游返回列表的模型保留并阻止提交，不静默丢弃`、`AC-2 已选模型不在模板侧可用集时列出并阻止提交`、`AC-2 空可用集且无通配符按没有可用模型拦截，显式通配符才放行`、`AC-1/AC-2 向导接线：…` | 自动化后端变更校验测试 + 前端纯函数与源码接线测试 | 见失败证据 2）：越界模型绑定计划返回 `code=0` 放行；空可用集返回 `code=0`；前端刷新后不在列表的已选模型被静默丢弃、空可用集未拦截 | 见人工验收步骤 2 |
| AC-3 | 后端 `test_existing_subscription_binding_new_model_keeps_subscription_and_plan_rows`、`test_kimi_binding_accepts_template_new_model_and_validates_scope_kinds`；前端 `AC-1/AC-3 既有 Kimi 订阅勾选模板新增模型提交成功，只生成绑定操作`、`AC-3 新建订阅模式按当前模板模型校验，越界模型阻止` | 自动化后端绑定与只读库前后对照测试 + 前端提交构建测试 | 见失败证据 3）：绑定后订阅 `allowed_models` 仍为旧快照 `['kimi-k3.1-pro']`，缺 `kimi-k3.3-new` | 见人工验收步骤 3 |
| AC-4 | 后端 `test_new_template_model_is_rated_and_included_in_allocation`、`test_template_removal_keeps_history_rating_and_allocation_unchanged`、`test_current_template_mismatch_uses_recorded_history_for_rating`、`test_history_missing_or_corrupt_falls_back_to_plan_snapshot`、`test_non_kimi_rating_stays_plan_snapshot_only`、`test_non_kimi_subscription_keeps_plan_snapshot_allowed_models`、`test_non_kimi_binding_keeps_existing_behavior` | 自动化后端评级/分摊/只读库前后对照测试 | 见失败证据 4）：模板新增模型未进入分摊行；模板淘汰旧模型无历史评级行；当前模板与历史不一致时未按历史判定 | 见人工验收步骤 4 |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-351-design`；分支 `OntologyAgent/issue-351-design`；本地提交范围：`7f81d1c5..HEAD`（仅测试方案、后端测试、前端测试与前端测试注册，未推送，未改实现、设计或需求正文）。测试均在各自临时目录运行，未占用共享 `target` 目录，临时文件用后删除。

基线命令与结果（实现缺失，预期失败）：
- `cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_kimi_subscription_models -v`：13 个用例，8 失败、0 错误、5 通过。
- `cd aigateway-admin && node --test scripts/check-frontend-pure.mjs`：200 个用例，3 失败、197 通过（新增 6 个中 3 失败 3 通过）。
- 既有订阅回归：`.venv/bin/python -m unittest tests.backend.test_subscription_cost tests.backend.test_subscription_lifecycle`：39 个通过。

1）AC-1 失败：`test_kimi_subscription_allowed_models_follow_current_template_and_model_filter` 断言 `allowed_models` 等于模板 `['kimi-k3.1-pro','k3.2-flash','kimi-k3.3-new']`，实际为旧快照 `['kimi-k3.1-pro','k3-old-b']`。前端接线用例断言订阅候选过滤块不再出现 `allowed_models`，实际 `eligible` 仍按旧白名单交集过滤。
2）AC-2 失败：`test_kimi_binding_rejects_out_of_range_and_fail_closed_cases` 对含停用线路旧模型 `k3-old-b` 的 `provider_id` 绑定计划返回 `code=0`；`test_kimi_binding_empty_set_fails_closed_and_wildcard_allows` 空可用集绑定计划返回 `code=0`。前端“刷新后不在上游列表的已选模型”与“空可用集”两用例均未返回 `notice`，仍生成变更；接线用例在模型复选框禁用与不可用文字断言处失败。
3）AC-3 失败：`test_existing_subscription_binding_new_model_keeps_subscription_and_plan_rows` 绑定报告通过但读回 `allowed_models` 缺 `kimi-k3.3-new`；`test_kimi_binding_accepts_template_new_model_and_validates_scope_kinds` 同样在模板新增模型读回断言失败。
4）AC-4 失败：`test_new_template_model_is_rated_and_included_in_allocation` 分摊行只有 `kimi-k3.1-pro`，不含模板新增 `kimi-k3.3-new`；`test_template_removal_keeps_history_rating_and_allocation_unchanged` 历史账期没有 `k3-old-b` 评级行；`test_current_template_mismatch_uses_recorded_history_for_rating` 未按历史条目评级 `k3-old-b`。

历史能力临时变异验证（验证后均用 `git checkout -- <实现文件>` 还原，`sha256sum -c` 全部 OK，`git status --short` 只剩本方案测试文件）：
- `aigateway-admin/server/subscriptions/cost.py` 的 `holding_covers_model` 临时固定返回 `True` → `test_history_missing_or_corrupt_falls_back_to_plan_snapshot` 4 个子用例与 `test_non_kimi_rating_stays_plan_snapshot_only` 失败；恢复后指纹 `c5e3867a9cedf62f7729b69152e94ce0a11eb4eac7f19287e8a83327745b0fdb`。
- `aigateway-admin/server/subscriptions/service.py` 的 `list_subscriptions` 临时令 `allowed_models = []` → 回退快照与非 Kimi 快照读用例失败；恢复后指纹 `0fac427b0cb01eb3fdb7a14400a84a01812591a6ef8b59c33649cfe6f12d01c5`。
- `aigateway-admin/src/lib/providerWizardOps.ts` 临时删掉既有订阅模型白名单校验块 → 前端 `AC-2 已选模型不在模板侧可用集时列出并阻止提交` 失败；恢复后指纹 `7c0ec0d718f661baec70feebd8ff365ed6c43eb469f3750c9624798855d61a79`。
- 同文件临时在既有订阅 `postSteps` 加入 `billing_plan.publish` → 前端 `AC-1/AC-3 既有 Kimi 订阅勾选模板新增模型提交成功，只生成绑定操作` 失败；恢复后指纹同上。

## 人工验收步骤

需要的验收账号：在启动测试环境的同一检出（工作树）仓库根目录按 `docs/environments.md`「验收账号」命令 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 读取 `UAT_ADMIN_LOGIN` 与 `UAT_ADMIN_PASSWORD`，登录 `http://127.0.0.1:8790`；口令不贴聊天、评论或提交。测试环境验收地址 `http://127.0.0.1:8790`，网关 `http://127.0.0.1:18081`；先确认 `curl -fsS http://127.0.0.1:8790/api/health` 返回 200 且 `admin_db_ready=true`。前提数据：按 Issue「独立验收」准备隔离环境，存在既有 Kimi 订阅（订阅、套餐版本、绑定保持原样），其套餐版本快照 `allowed_models` 与当前 `aigateway-admin/server/subscriptions/official_subscription_templates.json` 的对应 Kimi 档位条目存在差异（模板新增 C、模板淘汰或上游不返回 B/D）；模板侧可用集与向导交集口径分别核对，不要求两处始终相等。

1. **AC-1 当前可用模型展示**：用验收管理员登录管理面 → 打开「新建接入方」向导 → 选 Kimi 模板 → 填密钥并点「获取模型列表」→ 在「所属订阅」选择既有 Kimi 订阅。期望：选中订阅后立即在订阅区或模型区显示当前可用模型范围，包含模板新增模型 C，不包含模板已淘汰模型 B 与上游不返回模型 D；订阅管理页与 `GET /api/subscriptions`、`GET /api/subscriptions/{id}` 的 `allowed_models` 为模板侧可用集（含 C、不含 B，可能含 D），`?model=C` 能筛出该订阅、`?model=B` 不包含，`plan_version` 不变。通过标准：页面与接口按各自口径逐项一致，未改订阅与套餐版本。
2. **AC-2 不可用模型提前拦截**：在向导模型区核对模板侧集外或上游不返回的模型被标为不可用并可看到文字说明，不能新勾选；先勾选旧模型再切换订阅或刷新模型列表（保留旧模型、上游不再返回 D），已选集合不被静默删除，D 保留并标不可用且单独提示，点「预览变更」被阻止并列出不可用模型、不生成任何变更；显式取消 D 后可继续。再直接调用变更预览接口提交越界 `subscription_binding.upsert`（`provider_id` 与 `endpoint_id` 两种范围，含停用线路），期望均被拒绝并指出越界模型；provider/endpoint 不存在、provider 名下无线路、`model_name` 缺失、登记库不可读、可用集为空且无 `*` 时均失败关闭拒绝；只选当前可用模型时可继续。通过标准：不可选、提前阻止、不静默丢弃、越界均被前后端拒绝。
3. **AC-3 既有订阅创建接入方**：在向导选择既有 Kimi 订阅，勾选模板新增模型 C 与其他当前可用模型，完成预览并提交创建。期望：预览不再出现旧白名单错误；提交后接入方出现在管理面列表，所选模型线路处于启用状态；操作前后对照订阅管理页与只读库记录，未新建、升级或更换订阅与套餐版本，`billing_plans` 无新增行或版本号变化（无 `billing_plan.publish`）、`billing_plan_holdings` 无新增或字段变化且 `plan_version` 不变，既有订阅路径只新增接入方、对应线路与一条 `subscription_bindings`。通过标准：创建成功且订阅/套餐版本保持不变。
4. **AC-4 订阅不变、新增模型可评级、历史分摊稳定**：对照操作前后的订阅管理展示与只读库记录，确认订阅行、`plan_version`、`billing_plans` 各计费 JSON、`billing_plan_holdings`、已有绑定均未变化；对模板新增模型 C 在模板版本 `effective_from` 后产生可评级用量，查看分摊接口或页面（`GET /api/costs/allocation?period=<账期>&group_by=model`，必要时执行草稿重算）：C 用量评级不为未评级、不出现 `model_not_covered`，其权重与 tokens 计入已分摊行与汇总，草稿重算后 `subscription_usage_daily` 中 C 为 `rated` 且出现在 `cost_allocation_lines`；模板淘汰模型 B 在淘汰前的历史用量记录评级与分摊结果后，更新当前模板移除 B，重读历史账期与重跑草稿，B 的评级、分摊行金额、权重与汇总逐项不变，早于首条历史 `effective_from` 的历史事件结果也不变；B 淘汰后不可选；模板侧集含 C，模板与上游淘汰模型按前述口径不可选；非 Kimi 订阅评级仍只按套餐版本快照。生产核对只读查询现有 Kimi 订阅的 `plan_id`、`plan_version`、套餐版本允许模型与当前模板差异，不写生产数据。通过标准：订阅与历史记录不变，C 可评级并进入分摊，B 淘汰不影响历史。

## 修订记录

- 2026-12-29（实现阶段发现测试夹具与已审设计矛盾，测试工程师修订；测试变化重新送测试代码QA 覆盖审核）：
  - 矛盾：设计（提交 `7f81d1c5`）要求 Kimi 的 `provider_id` / `endpoint_id` 绑定校验读取登记库该范围全部线路（含停用）的 `model_name`，全部须在模板侧可用集内、超范围失败关闭；但 `KimiRatingAndHistoryTests._seed_kimi` 在 `_template_env` 之外用默认官方模板建 `provider_id` 绑定，而默认登记库 `kimi-coding` 含 `kimi-ep-c`（模型 `kimi-k3.3-new`），默认官方模板四个 Kimi 档位均不含该模型，按设计实现后 3 个 AC-4 评级用例会在 seed 阶段被拒绝，与 `test_kimi_binding_rejects_out_of_range_and_fail_closed_cases` 的拒绝口径自相矛盾。
  - 修法：`_seed_kimi` 增加必填 `catalog_doc` 参数，建绑定时置于 `_template_env(catalog_doc=...)` 内，使用含默认登记库 `kimi-coding` 线路模型（`kimi-k3.1-pro`、`kimi-k3.3-new`）的模板目录；4 个调用点分别传入各自评级场景的模板文档（模板淘汰用例单独构造含两模型的 `seed_catalog` 作为建绑定时的模板，之后按 `template_v1` / `template_v2` 核对评级历史，既有绑定不被改写）。未改设计、实现、测试名与断言。
  - 重跑（实现缺失，基线不变）：`cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_kimi_subscription_models -v` → 13 个用例，8 失败、0 错误、5 通过；3 个 AC-4 评级用例失败位置回到 AC 断言（`test_new_template_model_is_rated_and_included_in_allocation` 分摊行缺 `kimi-k3.3-new`、`test_template_removal_keeps_history_rating_and_allocation_unchanged` 历史账期无 `k3-old-b` 评级行、`test_current_template_mismatch_uses_recorded_history_for_rating` 未按历史条目评级 `k3-old-b`），与「失败证据 4）」一致。
