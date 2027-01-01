# #193 Kimi Coding Plan / MiniMax M Plan 订阅型接入方与套餐额度对话线测试方案

## 基本信息

- 关联议题：#193（需求，P1，v0.3.0，配置 Kimi Coding Plan 与 MiniMax M Plan 订阅型接入方并查询套餐额度）
- 分支：`OntologyAgent/issue-193-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-193-design`；设计提交 `6ea48e63`，已合入 `origin/main`（合并提交 `468e6f7a`，含已合入的 #181 `b96ccd80`、#191 `18335d44`、#183 `52f0cb7f`）；本地提交范围 `6ea48e63..HEAD`（只含测试方案与测试，未推送，未改实现/设计/需求正文/AC）。
- 设计文档：`docs/design/193-kimi-minimax-subscription-quota-chat.md`（design-review 第 2 轮 PASS，设计提交 `6ea48e63`）
- 测试范围：AC-1（页面向导与 ChatUI 写表单创建 `kimi-coding` / `minimax-coding` 订阅型接入方：模板键、协议面、模板默认地址、密钥加密/零回显、确认与审计、非法输入与无权限零变化、取消零变化）与 AC-2（复用 #181 `query_provider_balance`、#191 `list_provider_balances` 自动刷新、#182 `quota_windows`/可读文案/两表、#187 摘要/概览/attentions/需关注与本地口径说明，验收 Kimi 5h/周/月总额度/月编程额度与 MiniMax 5h/周窗口的标签、百分比钳制与缺值「—」、状态优先级、重置时间、刷新后 `fetched_at` 更新且 `cached=false`、页面最新摘要/历史/对话同一快照、不支持/无套餐/解析失败/空额度池原因与无假 0、哨兵零泄露、无 `provider_balance.read` 无权限被拒）。
- 不测范围：不测真实第三方套餐接口与公网调用（智谱/MiniMax/Kimi 官方文档截至 2026-12-31 未公开核实，只按模板声明与可控信封验收）；不改网关适配器、模板目录、页面、HTTP 接口、权限矩阵、库表；不把历史（#183）与批量查询（#184）作为 AC-2 必需路径（由所属议题测试覆盖）；不重复 #181/#182/#187 的完整工具契约测试。
- 测试框架与模拟(Mock)策略：
  - 前端纯函数 `node:test`：`aigateway-admin/tests/frontend/kimiMinimaxSubscriptionQuota.test.mjs`（已登记进 `aigateway-admin/scripts/check-frontend-pure.mjs`），模板数据直接读 `gateway/provider-presets.json`，选中模型从 `template.default_models` 动态取，不写死模型清单；对照 `buildProviderWizardSubmit` 与 `buildChatFormOutcome` 产出同一份 ops。
  - 后端 `unittest`：`aigateway-admin/tests/backend/test_193_subscription_quota_chat.py`；`TemporaryDirectory` 临时登记库/管理库/身份库/用量库，`mock.patch` 替换 `server.main` 路径、`provider_balance.load_gateway_presets`、`_gateway_call`、`query_provider_balance` 与 `latest_balances`/`query_balances`，不联网、不读 `.local/`、不监听端口；工具声明与角色可见性从 `chat_tools.DECLARATIONS` 与 `perm.MATRIX_ZH` 动态推导，不写死工具总数；时间全部相对当前 UTC 锚点生成（`_ts(minutes=±N)`，重置时间 `now+`、抓取时间 `now-`），不写死绝对日期。

## 逐条 AC 覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | 后端：`test_ac1_chat_forms_accept_kimi_minimax_values_and_reject_illegal_input`、`test_ac1_forms_validate_route_accepts_template_values_rejects_illegal_and_denies_roles`、`test_ac1_plan_apply_masks_secret_cancel_and_no_permission_zero_change`；前端：`AC-1 页面向导：kimi-coding 模板生成 provider.upsert type=模板键、加密密钥 op 与按模板协议/地址的启用线路`、`AC-1 页面向导：minimax-coding 模板生成两条协议线路且地址取模板声明`、`AC-1 页面向导：非法输入与模板缺默认地址被拦截且不产出 ops`、`AC-1 双线一致：对话表单与页面向导对 kimi-coding/minimax-coding 产出同一份 provider/secret/endpoint ops` | 自动化单测（后端表单校验/422 形状/权限与零变化/变更计划掩码与二次验证/应用与日志零泄露 + 前端两线 ops 一致性、模板协议与地址）+ 人工验收（向导与 ChatUI 写表单、确认卡、重载与审计） | 现有能力已实现：基线通过并经 M1a/M1b/M2/M3/M6/M7 变异验证（见失败证据 2） | 见人工验收步骤 1（`FM-06`/`FM-07`/`FM-08` 与 ChatUI 写表单） |
| AC-2 | 后端：`test_ac2_query_tool_declared_permission_mapping_role_visibility_and_guard`、`test_ac2_query_tool_kimi_windows_percent_state_reset_and_clamping`、`test_ac2_query_tool_minimax_windows_experimental_and_refresh_flag`、`test_ac2_query_tool_unsupported_reasons_no_fake_zero`、`test_ac2_query_tool_parse_failed_and_empty_quota_pool`、`test_ac2_refresh_updates_fetched_at_cached_false_and_same_snapshot_everywhere`、`test_ac2_list_tool_kimi_minimax_auto_refresh_summary_and_enriched_fields`、`test_ac2_list_tool_fresh_and_unsupported_do_not_request_upstream`、`test_ac2_list_tool_refresh_failure_keeps_first_snapshot_and_reports_error`、`test_ac2_list_tool_no_permission_rejected_before_snapshot_read` | 自动化单测（复用 #181/#191 已合入能力 + 待 #182/#187 合入的派生字段/A2UI/摘要）+ 人工验收（页面与 ChatUI 逐项对照、可控上游记录、快照与权限） | 依赖缺口 RED（见失败证据 1）：#182 `quota_windows`/`support_label`/`unsupported_reason_text`/两表/无套餐额度与 #187 `overview`/`summary_kind`/`attentions`/需关注/本地口径说明尚未合入；#181/#191 已通过项经 M4a/M4b 变异验证（见失败证据 2） | 见人工验收步骤 2（`FM-05`/`FM-37` 与 ChatUI 查询/刷新） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-193-design`；分支 `OntologyAgent/issue-193-design`；本地提交范围 `6ea48e63..HEAD`（设计 → 合入 `origin/main` 合并提交 `468e6f7a` → 测试提交；未推送、未改产品代码）。

1. **依赖未合入的 RED（实现缺失）**：`cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_193_subscription_quota_chat -v`，结果 `Ran 13 tests ... FAILED (failures=10, errors=1)`：5 个用例通过（AC-1 三个 + `test_ac2_query_tool_declared_permission_mapping_role_visibility_and_guard` + `test_ac2_list_tool_no_permission_rejected_before_snapshot_read`），其余失败均指向尚未合入的 #182 / #187 契约字段：
   - `test_ac2_query_tool_kimi_windows_percent_state_reset_and_clamping`、`test_ac2_query_tool_minimax_windows_experimental_and_refresh_flag`、`test_ac2_list_tool_kimi_minimax_auto_refresh_summary_and_enriched_fields`、`test_ac2_list_tool_fresh_and_unsupported_do_not_request_upstream`：`AssertionError: None != '实验性支持'`（#182 `support_label`/`quota_windows` 未落地）。
   - `test_ac2_query_tool_unsupported_reasons_no_fake_zero`（4 个子用例）：`None != '当前没有有效套餐'` / `'这个模板没有声明余额能力'` / `'接入方模板不存在'` / `'暂时读不到网关模板目录'`（#182 `unsupported_reason_text` 未落地）。
   - `test_ac2_query_tool_parse_failed_and_empty_quota_pool`：`None != []`（`quota_windows` 未落地）；失败响应文案/无假 0 部分已通过。
   - `test_ac2_refresh_updates_fetched_at_cached_false_and_same_snapshot_everywhere`：`KeyError: 'window-5h'`（取 `quota_windows` 派生字段；其前 `cached=true` 不写快照、`refresh=true` 写快照 `fetched_at` 更新且 `cached=false` 已按 #181 通过，另以临时脚本核对 `latest_balances` 与 `query_history` 读到同一快照）。
   - `test_ac2_list_tool_refresh_failure_keeps_first_snapshot_and_reports_error`：`AssertionError: None is not true : 刷新失败保留首读快照`（`quota_windows` 属 #182；#191 `refresh` 失败摘要与首读保留已通过）。
   - 说明：本议题自身不改产品代码（设计「本议题改动范围」），AC-2 依赖的 #182/#187 由所属议题落地；合入后本测试不改断言即应转绿；若发现 Kimi/MiniMax 场景缺口，回对应工具/展示议题修订，不放宽 AC 或断言。
2. **已通过用例的临时变异验证（每次只改实现文件→跑对应用例失败→立即还原→核对 SHA-256）**：
   - M1a（表单非法模板类型）：`server/chat/validation.py` 的 `if kind and not _SIMPLE_ID_RE.fullmatch(kind):` 改为恒假 → `Ac1FormValidationTests` 失败 `False is not true : []`（无「接入方类型」错误）；还原后 SHA-256 `04785246ee694c3dcea26e275aac7d806425fc7b424cc361e5d5312b7f784fcf`。
   - M1b（非法基础地址 422）：`validation.py` 的 `if base_url and not _valid_base_url(base_url):` 改为恒假 → `Ac1RouteTests.test_ac1_forms_validate_route...` 失败 `200 != 422`；还原后指纹同 M1a。
   - M2（密钥密码框零回显）：`server/chat/forms/config_forms.py` 的 `provider_set_secret` 字段 `kind="password"` 改为 `"text"` → `Ac1FormValidationTests` 失败 `'text' != 'password'`；还原后 `0480d55ae993d8117cdae7640c6d6ed27bf473767ef1e92bc3966a805b189557`。
   - M3（敏感操作二次验证）：`server/system/change_flow.py` 的 `op in main.SENSITIVE_CHANGE_OPS` 判定改为恒假 → `Ac1RouteTests.test_ac1_plan_apply...` 失败 `reauth.required False is not true`；还原后 `d9d535739e15df3b3c616e7b4a6383f78d4bed6d037f516ebf0b370ce8857135`。
   - M4a（余额工具动作映射）：`server/auth/permissions.py` 的 `READ_TOOL_ACTIONS["list_provider_balances"]` 改为 `config.read` → `test_ac2_list_tool_no_permission_rejected_before_snapshot_read` 失败 `'config.read' != 'provider_balance.read'`；还原后 `480404b57d59f34824120642761b1404fa70a1c49958d4e75f3c8513a77c7da7`。
   - M4b：同一文件 `READ_TOOL_ACTIONS["query_provider_balance"]` 改为 `config.read` → `test_ac2_query_tool_declared_permission_mapping_role_visibility_and_guard` 失败 `'config.read' != 'provider_balance.read'`；还原后指纹同 M4a。
   - M6（向导模板键与协议线路）：`src/lib/providerWizardOps.ts` 的 `type: template.preset_id` 改为 `"wrong-type"` → 前端测试 3 例失败；还原后 `fd590914f3bbb94b3506826ff7be32ac1e7f4b693435fa152ac4085d3a70e48b`。
   - M7（对话表单协议面一致）：`src/lib/chatFormOps.ts` 的 `native_format: ctx.pick("native_format") || "anthropic_messages"` 改为 `"openai_chat"` → 双线一致用例失败 `kimi-coding ...-anthropic`；还原后 `43fa23452c6e8109bbd04e11e31c8d5fd3b18611de9e696a6d1ac9bf06182262`。
   - 还原核对：`git status --short` 仅显示 `aigateway-admin/tests/backend/test_193_subscription_quota_chat.py`、`aigateway-admin/tests/frontend/kimiMinimaxSubscriptionQuota.test.mjs`（及本测试方案）。
3. **基线通过与范围核对**：
   - 前端纯函数：`node --test aigateway-admin/tests/frontend/kimiMinimaxSubscriptionQuota.test.mjs` → `4 passed / 0 failed`；全注册表 `node --test aigateway-admin/scripts/check-frontend-pure.mjs`（合入 `origin/main` 后）→ `365 passed / 0 failed`。
   - 后端：见 1）的 13 个用例结果。

## 人工验收步骤

环境与账号：按运维在本 Issue 评论交付的 slot 地址设置 `AGW_ADMIN_BASE`/`AGW_GATEWAY_BASE`（slot1 管理面 `http://127.0.0.1:8790`/网关 `http://127.0.0.1:18081`，或交付评论给出的其他 slot；不同工作树/slot 用各自地址与独立 Cookie jar，`verify-app` 不写死主机与端口，不共用临时路径）；管理员账号在启动测试环境的同一检出仓库根目录运行 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 取得 `UAT_ADMIN_LOGIN`/`UAT_ADMIN_PASSWORD`，口令与上游密钥只放环境变量或页面输入，不写入证据、日志、截图或评论。证据保存到 `aigateway-admin/.local/verify-app/<run-id>/FM-xx/`（截图、`api-*.json`、`log.txt`，不提交版本库）。ChatUI 需要交付评论写明的可控对话模型/工具环境与可控假上游（能返回 Kimi 5h/week/month_total/month_code 与 MiniMax 5h/week 窗口、`no_active_plan`、超时/错误与空额度池，并给出请求日志位置与恢复步骤）；缺该条件时记录环境阻塞并交运维。

1. **AC-1 两线创建 Kimi / MiniMax 订阅型接入方**（`FM-06`、`FM-07`、`FM-08`）
   - 命令：`AGW_ADMIN_BASE=http://127.0.0.1:8790 node aigateway-admin/scripts/verify-app.mjs --plan docs/test/193-kimi-minimax-subscription-quota-chat.md --ac AC-1`（等价 `--feature FM-06,FM-07,FM-08`）。
   - 页面路径：`/providers` →「新增接入方」，分别在「官方」页签选 `kimi-coding` 与 `minimax-coding` 模板，填测试编号（如 `verify-193-kimi`/`verify-193-minimax`）、展示名与测试密钥（不截图明文），确认模板默认模型并勾选、预览变更后在确认卡核对改动/影响面/重载、填写原因并完成二次验证与应用；核对落库接入方 `type` 为模板键、密钥只显示掩码/指纹、线路启用且协议面与基础地址等于模板声明值、审计与变更记录可查，重载后路由接口生效；再用非法编号/非法地址、取消、无 `config.write` 账号分别核对被拒或零变化。
   - 对话路径：在 ChatUI 用 `provider_upsert`（`type` 填模板键）、`provider_set_secret`（密码框零回显）、`endpoint_upsert`（协议面与模板基础地址）表单创建同类接入方，核对表单校验、确认卡、落库结果与页面一致；取消/非法/无权限零变化。
   - 期望：两线均成功创建对应模板接入方与启用线路，密钥零回显且加密存库，确认卡展示改动/影响面/重载，审计可查；非法输入/无权限/取消零变化。恢复：验收后在详情停用并按测试环境清理流程处理测试接入方与线路。
   - 证据：`FM-06/`、`FM-07/`、`FM-08/` 下页面截图、接口 JSON、确认卡与变更记录截图，ChatUI 写表单截图与脱敏记录，可控上游/路由对照记录。
2. **AC-2 页面与对话查看订阅型接入方额度池与不支持原因**（`FM-05`、`FM-37`）
   - 命令：`AGW_ADMIN_BASE=http://127.0.0.1:8790 node aigateway-admin/scripts/verify-app.mjs --plan docs/test/193-kimi-minimax-subscription-quota-chat.md --ac AC-2`（等价 `--feature FM-05,FM-37`）。
   - 页面路径：在 `/providers/:id` 打开「查询余额」弹窗与刷新，核对 Kimi 的 5h/周/月总额度/月编程额度与 MiniMax 的 5h/周窗口文案、已用/剩余百分比（钳制 0–100、缺值「—」不补 0）、状态（正常/偏高/已用尽/无限/未知）、重置时间（UTC RFC3339，缺失「重置时间未知」）、余额与额度分列、实验性/抓取时间/缓存标记，并对照 `GET /api/providers/{id}/balance` 与历史/最新摘要；另准备不支持模板、无有效套餐、解析失败与空额度池场景，核对原因文案与不伪造 0；无权限账号页面与接口被拒。
   - 对话路径：在 ChatUI 输入「查询 / 刷新某 Kimi 或 MiniMax 接入方的套餐额度」，核对工具调用（`query_provider_balance`，刷新带 `refresh=true`；`list_provider_balances` 按 5 分钟规则对缺失/过期支持类自动刷新并返回 `refresh` 摘要），逐项对照窗口标签/百分比/状态/重置时间/原因与页面一致；刷新后 `fetched_at` 更新、`cached=false`，页面、最新摘要、历史读到同一快照；不支持/无套餐/解析失败/空额度池显示与页面同词原因；无 `provider_balance.read` 账号看不到工具、直接调用被拒且无上游请求；核对响应、界面与日志不含密钥/上游地址/原始正文哨兵值。
   - 期望：两线额度结果逐项一致、刷新写同一快照、不支持/失败原因明确且无假 0、失败不影响推理与其他接入方、无权限两线均拒、零泄露。
   - 证据：`FM-05/`、`FM-37/` 的页面截图与接口 JSON、ChatUI 查询/刷新截图与脱敏工具结果、可控上游请求日志摘要与快照记录。

## 检索证据

- gh | `gh issue view 193 --repo OntologyAgent/ai-gateway --comments` | GitHub Issue #193 | AC-1/AC-2、双线说明、设计文档链接与 design-review 第 2 轮 PASS（设计提交 `6ea48e63`，本议题不改产品代码、复用同批工具验收） | 2027-01-01
- 读文件 | `docs/design/193-kimi-minimax-subscription-quota-chat.md`、同批 `docs/design/182-subscription-quota-window-chat.md`、`docs/design/187-balance-summary-chat.md`、`docs/test/182-subscription-quota-window.md`、`docs/test/187-balance-summary-chat.md` | 仓库/同批工作树文档 | 统一口径：`query_provider_balance`、`quota_windows`/`support_label`/`unsupported_reason_text`/`error_text`、A2UI 两表与无套餐额度；`list_provider_balances` 的 `refresh`、`overview`、`summary_*`、`attentions`、需关注表与本地口径说明 | 2027-01-01
- 读文件 | `aigateway-admin/server/chat/tools.py`、`server/chat/a2ui.py`、`server/system/provider_balance.py`、`server/system/balance_history.py`、`server/chat/validation.py`、`server/chat/forms/config_forms.py`、`server/system/change_flow.py`、`server/auth/permissions.py`、`src/lib/providerWizardOps.ts`、`src/lib/chatFormOps.ts` | 仓库代码（合入 `origin/main` 后） | 核对 #181/#191 已合入实现、`provider_balance.read` 映射、表单校验与变更确认/二次验证链路、前端两线 ops 构造与变异点 | 2027-01-01
- git | `git log --oneline 7ed2c1a0..origin/main`、`git merge origin/main`（合并提交 `468e6f7a`） | 仓库历史 | 确认 #181 `b96ccd80`、#191 `18335d44`、#183 `52f0cb7f` 已合入 main；#182/#187 尚未合入，作为 AC-2 RED 依赖 | 2027-01-01
- 读文件 | `gateway/provider-presets.json` | 仓库模板目录 | `kimi-coding` 协议面 `anthropic_messages`/`openai_chat`/`openai_responses`、`minimax-coding` 协议面 `anthropic_messages`/`openai_chat` 与默认模型/地址；测试从目录动态取模板与模型，不写死全集 | 2027-01-01
- 读文件 | `docs/feature-map.md` FM-05、FM-06、FM-07、FM-08、FM-37 | 功能地图 | 人工验收入口与 `verify-app` 命令/证据目录口径 | 2027-01-01
- 未核对 | 参考实现（LiteLLM / new-api / cc-switch） | 本机无参考克隆 | 仅复用本仓库既有表单、工具与展示口径，无参考实现借鉴点，未核对 | 2027-01-01
