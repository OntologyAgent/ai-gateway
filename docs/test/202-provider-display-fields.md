# #202 接入方展示属性、排序与启停测试方案

## 基本信息

- 关联议题：#202（需求，P1，v0.3.0）
- 分支：`OntologyAgent/issue-202-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-202-design`
- 设计文档：不需要设计（Issue 正文「设计文档链接」栏已确认，基线 main `7ed2c1a0`，当前已快进到 `24942fa6`，含 #243）
- 测试范围：AC-1 页面编辑抽屉与 ChatUI 接入方写表单两线维护名称、模板类型、官网、取 key 链接、排序、启停（图标/品牌色按 #196 口径不重复验收）；非法值字段错误、无权限与取消零变化；对话预填、字段规格与两线同源校验；AC-2 仅展示字段免重载、启停/改名/停用需重载并自动重载、重载失败「已落库、未重载」与 `/api/gateway/reload` 重试、`/api/gateway/status` 同步状态、#243 确认卡三项门禁对 `provider.upsert` 的回归。
- 不测范围：不改接入方线路/密钥/模板内容与选路规则；不验收图标/品牌色细项（#196）；不新增接入方类型；网关侧字段落列、审计差异与重载分类（`touches_only_display_columns`）由既有 Rust 用例 `gateway/src/admin_apply/tests/display_columns_tests.rs` 覆盖，本工作树不新建内置盘 Cargo target，不重复执行。
- 测试框架与模拟(Mock)策略：
  - `aigateway-admin/tests/backend/test_provider_display_fields.py`：`unittest` + `httpx.ASGITransport` 直连管理面 FastAPI 路由；临时 SQLite 管理库、登记库、身份库、用量库（`TemporaryDirectory` 自动清理）。桩 `main._session` / `main._role_of` 切换平台超管、成本管理员与只读角色，桩 `_run_admin`（返回带 `changes`、`reload_required` 的预览/应用报告）、`_gateway_reload`、`_record_reload`、`validate_v12_ops` 与 `_forward`，不访问网络与真实网关；真实 `_estimate_impact` 读用量库与登记库；断言库快照前后一致。网关执行层的 `reload_required` 由桩报告带入，Python 侧验证管理面按报告决定是否调用重载、记录重载审计与失败重试链路。
  - `aigateway-admin/tests/frontend/providerDisplayFields.test.mjs`：`node --test` 源码接线与可达纯函数断言（`buildChatFormOutcome`、`sortProviders`），注册进 `aigateway-admin/scripts/check-frontend-pure.mjs`；不渲染 React 组件，界面行为与截图由人工验收覆盖。
  - #243 回归：`aigateway-admin/tests/backend/test_confirm_card_three_items.py` 与 `tests/frontend/confirmCard.test.mjs` 保持原有用例，另在本议题后端用例中补 `provider.upsert` 的三项门禁场景。

## 逐条验收条件（AC）覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | 后端 `test_ac1_validate_rejects_invalid_display_values_with_field_errors_and_zero_side_effects`、`test_ac1_two_lines_share_validation_and_reject_without_plan_or_side_effects`、`test_ac1_chat_form_prefills_display_values_and_spec_matches_page_fields`、`test_ac1_permission_denied_and_cancel_leave_zero_changes`、`test_ac1_ac2_display_only_change_applies_fields_without_reload`；前端 `AC-1 对话接入方写表单维护展示属性、排序与启停，产出完整 provider.upsert / provider.disable`、`AC-1 页面编辑抽屉开放模板类型字段，并接入既有校验与 provider.upsert`、`AC-1 两线接入方字段同源，列表/详情按排序展示名称、模板类型、官网、取密钥与启停`、`AC-1 取消零变化：页面编辑抽屉与确认框取消只关闭，不提交或应用` | 自动化后端接口测试（`/api/forms/validate` 与 `/api/change/plan` 对非法排序/链接/类型/图标/品牌色返回 422 并指出字段、零落库零计划；对话预填与页面字段一致；无权限 403、取消零变化；合法展示改动带审计上下文进 `provider.upsert`）+ 前端源码接线与纯函数断言（对话 ops、页面字段与校验错误回填、排序展示、取消路径） | 页面「模板类型」字段缺口：前端 `AC-1 页面编辑抽屉开放模板类型字段…` 在 main 上失败（`编辑抽屉应有可编辑的模板类型状态`），见失败证据 1）；其余为既有能力回归与两线一致性守卫，在 main 上通过 | 见人工验收步骤 1（FM-04、FM-05、FM-55；`verify-app --plan docs/test/202-provider-display-fields.md --ac AC-1`，证据 `aigateway-admin/.local/verify-app/<run-id>/FM-xx/`） |
| AC-2 | 后端 `test_ac1_ac2_display_only_change_applies_fields_without_reload`、`test_ac2_enabled_renamed_and_disable_changes_require_reload_and_auto_reload`、`test_ac2_reload_failure_keeps_persisted_result_and_retry_recovers`、`test_ac2_confirm_card_three_items_gate_for_provider_changes`；前端 `AC-2 两线重载口径一致：仅展示字段免重载、启停/改名需重载并走待重载闭环`；回归 `test_confirm_card_three_items.py`、`confirmCard.test.mjs`；既有 Rust `display_only_changes_do_not_require_a_reload`、`only_display_only_changes_spare_the_reload` | 自动化后端接口测试（`reload_required=false` 时 apply 不调重载/不记重载审计；`reload_required=true` 时自动重载并记审计；重载失败保留落库结果、重试 `/api/gateway/reload` 成功记二次审计、`/api/gateway/status` 返回同步；`changes`/`impact.available`/`reload_required` 任一缺失不签发 change_token）+ 前端源码接线（确认卡「需要，应用后会自动重载」/「不需要重载」、取消不应用、重试重载、待重载页 `in_sync`/立即重载、两线与启用整行带回字段）+ #243 回归 | 无独立 RED；属既有能力回归，在 main 上通过（失败证据 1 为同文件 AC-1 缺口，确认新增测试可在 main 上运行）；重载分类由网关既有 Rust 用例覆盖，本工作树未执行 Cargo | 见人工验收步骤 2（FM-04、FM-05、FM-16、FM-17、FM-55；`verify-app --plan docs/test/202-provider-display-fields.md --ac AC-2`，证据 `aigateway-admin/.local/verify-app/<run-id>/FM-xx/`） |

## 失败证据

工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-202-design`；分支：`OntologyAgent/issue-202-design`；基线 `24942fa6`（含 #243 `258b55f9`）；未推送。

1）前端缺口 RED（实现缺失，预期失败）：在 `aigateway-admin/` 下执行 `node --test tests/frontend/providerDisplayFields.test.mjs`：4 个用例通过、1 个失败；全量 `node --test scripts/check-frontend-pure.mjs`：301 个用例中 300 通过、1 失败（同一 RED 用例）：

- `AC-1 页面编辑抽屉开放模板类型字段，并接入既有校验与 provider.upsert` 失败：`AssertionError [ERR_ASSERTION]: 编辑抽屉应有可编辑的模板类型状态`。当前 `ProviderEditSheet.tsx` 没有模板类型状态，`pv-type` 用 `presetName(presets, provider.type)` 只读回显且 `disabled`，提示文案为「编号与类型建好后不可改」，`op.type` 原样回带 `provider.type`；实现阶段开放该字段并接入既有 `validateForm("provider_upsert", values)` 与 `provider.upsert` 后应转绿。
- 其余 4 个前端用例在基线上通过，作为两线 ops、字段同源/排序展示、取消零变化与重载口径回归。
- 注册文件：`aigateway-admin/scripts/check-frontend-pure.mjs` 已加入 `providerDisplayFields.test.mjs`；实现后全量运行 `node --test scripts/check-frontend-pure.mjs`。

2）后端新增用例（基线直接通过，作为既有能力回归与 #243 回归）：在 `aigateway-admin/` 下执行 `.venv/bin/python -m unittest tests.backend.test_provider_display_fields -v`：8 个用例全部通过；再连同 `test_provider_credential_forms`、`test_form_chat_parity`、`test_chat_config_forms`、`test_confirm_card_three_items`、`test_api_change`、`test_dual_line_write_coverage`、`test_chat_prefills`、`test_chat_tool_permissions` 一起执行：79 个用例 `OK`（378.900s）。

3）网关侧回归（未在本工作树执行）：`gateway/src/admin_apply/tests/display_columns_tests.rs` 的 `provider_catalog_fields_land_in_their_columns`、`display_fields_land_in_their_columns`、`display_only_changes_do_not_require_a_reload`、`only_display_only_changes_spare_the_reload` 覆盖字段落列、审计差异与仅展示字段免重载/改名/停用需重载判定；按任务约束不新建内置盘 Cargo target，待 CI / 实现阶段在有隔离 target 的环境补跑。

## 人工验收步骤

只在测试环境或本机联调执行，禁止验收生产。管理面与网关地址以该 Issue 交付评论写明的 slot 为准（slot1 管理面 `http://127.0.0.1:8790` / 网关 `http://127.0.0.1:18081`；slot2 按交付评论）。验收账号在启动测试环境的同一检出仓库根目录按 `environments.md`「验收账号」明示命令读取后 export `AGW_ADMIN_USER` / `AGW_ADMIN_PASSWORD`，口令不贴评论、日志、截图或提交。先执行只读预检并保存证据：

```bash
export AGW_ADMIN_BASE=http://127.0.0.1:<slot管理面端口>
export AGW_GATEWAY_BASE=http://127.0.0.1:<slot网关端口>
node aigateway-admin/scripts/verify-app.mjs --feature FM-04,FM-05,FM-16,FM-17,FM-55
# 或按 AC 批量：
node aigateway-admin/scripts/verify-app.mjs --plan docs/test/202-provider-display-fields.md --ac AC-1
node aigateway-admin/scripts/verify-app.mjs --plan docs/test/202-provider-display-fields.md --ac AC-2
```

证据统一放 `aigateway-admin/.local/verify-app/<run-id>/FM-xx/`（截图 `screenshot-1280.png`、接口返回 JSON、`log.txt`）或同一次运行目录下的人工补充文件（如 `manual-*.png`、`api-*.json`），不提交进版本库；口令、Cookie、密钥明文不进证据。写操作先用测试专用值，事后按功能地图恢复原值并重载。

1. **AC-1 两线维护展示属性、排序与启停**（FM-04、FM-05、FM-55）：记录目标接入方原值（名称、模板类型、官网、取 key 链接、排序、启停、图标、品牌色）。页面线：以平台运维管理员登录，打开接入方清单确认按「排序」升序展示名称、模板类型、官网、取密钥入口与停用文字；进入详情点「编辑」打开抽屉，确认「模板类型」可编辑（实现后）且字段回显当前值；依次提交非法值——排序 `abc`、官网 `http://example.com`、取 key 链接 `not-a-url`、模板类型 `Bad Type!`——期望停在抽屉、对应字段旁出现服务端字段错误、不出现确认框、计划与库零变化；修改名称/模板类型/官网/取 key 链接/图标/品牌色/排序后点「预览变更」，期望确认卡列出「改了什么/影响哪些模型组/是否需要重载」，取消则零变化；再确认应用，期望结果提示「已落库」，清单与详情展示与输入一致，变更记录/审计含本次字段差异；把启停改为停用并确认，期望状态变为已停用。对话线：在 ChatUI 触发 `propose_provider_upsert` 修改同一接入方同组字段并提交，期望进入同一确认卡，确认后清单/详情与审计一致。无权限：用只读账号（无 `config.write`）从详情页尝试提交（或直接调 `/api/forms/validate`、`/api/change/plan`），期望 403 拒绝且清单、库、审计零变化。证据：两线确认卡与结果截图、非法值字段错误截图/422 响应 JSON、变更前后 `GET /api/providers` 与 `/api/changes` 对照、只读账号 403 响应、恢复原值后的对照。

2. **AC-2 展示字段与选路字段的重载口径**（FM-04、FM-05、FM-16、FM-17、FM-55）：先记录 `GET /api/gateway/status` 的 `in_sync` 与接入方原值。对照 A（仅展示字段）：在编辑抽屉或对话表单只改图标/品牌色/模板类型/官网/取 key 链接/排序（不改名称、启停），点「预览变更」，期望确认卡显示「不需要重载」；确认应用后结果卡无重载提示，`/api/gateway/status` 保持 `in_sync=true`，变更记录无新增重载审计。对照 B（启停/改名）：把启停改为停用（或改名称）并确认，期望确认卡显示「需要，应用后会自动重载」，应用后自动重载成功、待重载页显示「已同步」；停用后再启用（整行带回展示字段）确认展示字段未被清空。若重载失败，结果卡显示「已落库、未重载」并可点「重试重载」，待重载页显示「待重载」与「立即重载」，点击重试/立即重载后变为「已同步」；对话线对同类变更显示相同重载提示。证据：两类变更确认卡与结果卡截图、`/api/gateway/status` 前后 JSON、`GET /api/changes` 中变更与重载审计记录、待重载页截图；验收后把接入方恢复到原值并重载到已同步。

## 适配说明（2026-12-31 合 main b96ccd80 / #235 契约测试维护）

- `test_provider_display_fields.py` 两处按 #235 新契约修订（只改测试，不改产品代码/前端测试，保持断言强度与意图）：
  1. 仅展示字段应用后的零变化快照：`db_snapshots(include_write_confirmed=False)` 排除 `admin_auth_events` 的 `write_confirmed` 确认审计行后再与 `before` 比较（业务数据表 registry/keys/usage 与其余管理表零变化）；另显式断言成功应用新增且仅新增 1 条 `write_confirmed` 确认审计（`method=change_plan`、`result=success`、detail 含本次 `change_id`）。
  2. 重载失败后重试：按 #235 `confirm_gate` 先 `POST /api/confirm/preview {"kind":"reload","target":"gateway"}` 取一次性 `confirm_token`，再带 `X-Confirm-Token` 调 `POST /api/gateway/reload`；保留 `record_reload` 第二次成功重载审计（actor/入参/不绑 change_id）与待重载页已同步断言。
- 复跑：`cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_provider_display_fields -v` → Ran 8 tests OK。
