# #237 表单与对话一一对应测试方案

## 基本信息

- 关联议题：#237（需求，P3，v0.3.0）
- 分支：`OntologyAgent/issue-237-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-237-design`
- 设计文档：`docs/design/237-form-chat-parity.md`（设计提交 `91c12620`，设计文件 SHA-256 `78737dc5921e01696e24d4e78eb2e3503b26136310116ad5af0c7fab3bd23cc8`）
- 测试范围：覆盖 AC-1 至 AC-3。服务端字段规格与校验接口、`POST /api/change/plan`（带与不带 `form`）、20 个独立 API 类写表单路由、74 类写表单全量枚举、停用对象整行预填、既有请求与草稿行为不回归；前端共享校验客户端、字段规格接线、计划提交 `form:{kind, values}` 载荷；人工验收覆盖 ChatUI 与页面双线、对话不可用时页面独立完成。
- 不测范围：不重复验证执行层业务规则与网关 `admin apply` 既有校验（只保留非表单入口不回归守卫）；不改权限/二次验证边界、表单字段定义、整行预填输出与页面样式；不测 #235/#240/#230/#233；多步编排页与非表单 op 按设计边界不进入 74 类单 kind 提交校验；不测计费、额度、配额规则本身。
- 测试框架与模拟(Mock)策略：
  - `aigateway-admin/tests/backend/test_form_chat_parity.py`：`unittest` + `httpx.ASGITransport` 直连管理面 FastAPI 路由；临时 SQLite 管理库、登记库、身份库与用量库（`TemporaryDirectory` 自动清理）。用桩 `main._session` / `main._role_of` 切换平台超管、运维、成本管理员，桩 `_run_admin`、网关重载、`validate_v12_ops`、订阅计划/分摊、跟踪运行、模型同步，不访问网络与真实库；校验接口与独立路由断言库快照前后一致。
  - `aigateway-admin/tests/frontend/formChatParity.test.mjs`：`node --test` 源码接线与可达模块断言，注册进 `aigateway-admin/scripts/check-frontend-pure.mjs`；不渲染 React 组件，界面行为与截图由人工验收覆盖，接口行为由后端测试覆盖。
  - 历史能力用例（`HistoricalGuardTests`）当前通过，已做临时变异并还原，记录恢复后文件指纹；失败测试为 `/api/forms/*` 缺失、`change/plan` 未接校验、独立路由未统一 422、前端未接共享校验客户端与 `form` 载荷。

## 逐条验收条件（AC）覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | 后端 `test_ac1_validate_endpoint_rejects_invalid_samples_with_field_errors`、`test_ac1_validate_endpoint_accepts_valid_values_and_normalizes_without_side_effects`、`test_ac1_validate_endpoint_requires_session_permission_and_rejects_unknown_kind`、`test_ac1_validate_errors_do_not_echo_secret_values`、`test_ac1_change_plan_validates_form_and_op_values_before_plan_flow`；前端 `AC-1 ChatUI 表单提交先调用 /api/forms/validate，失败按字段回填并停在表单`、`AC-1 计划提交携带 form 并保留现有预览确认链路` | 自动化后端接口测试（`POST /api/forms/validate` 合法/非法样本、逐字段 `{field,label,message}`、归一化、权限、未知 kind 失败关闭、不写库/不生成计划/不重载、错误不回显密钥；`/api/change/plan` 带与不带 `form` 校验先于 `validate_v12_ops` 与订阅/网关调用）+ 前端源码接线（先校验再 `buildChatFormOutcome`、字段错误、计划带 `form`） | 见失败证据 1）、2） | 见人工验收步骤 1（FM-04、FM-05、FM-13、FM-18、FM-20、FM-40、FM-49；`verify-app --plan docs/test/237-form-chat-parity.md --ac AC-1`，证据 `aigateway-admin/.local/verify-app/<run-id>/FM-xx/`） |
| AC-2 | 后端 `test_ac2_form_spec_matches_field_definitions_for_all_kinds`、`test_ac2_same_samples_consistent_between_validate_spec_and_plan`；前端 `AC-2 代表性页面表单从 /api/forms/{kind} 取字段规格并调用 /api/forms/validate`、`AC-2 页面表单与对话表单共用同一校验客户端，且页面不依赖对话服务` | 自动化后端接口测试（74 类 `GET /api/forms/{kind}` 与 `WRITE_KINDS` 定义逐字段比对标签/必填/选项/枚举、只读；同一组样本经校验接口与计划接口得到一致错误字段、标签与消息）+ 前端源码接线（代表页面表单读规格与调校验、与对话共用校验客户端、页面不依赖 `lib/chat` 或对话面板） | 见失败证据 1）、2） | 见人工验收步骤 2（FM-04、FM-05、FM-20、FM-40、FM-49、FM-55；`verify-app --plan docs/test/237-form-chat-parity.md --ac AC-2`，证据 `aigateway-admin/.local/verify-app/<run-id>/FM-xx/`） |
| AC-3 | 后端 `test_ac3_all_74_kinds_reject_missing_required_and_invalid_enum`、`test_ac3_independent_api_routes_reject_invalid_with_same_422_shape`、`test_ac3_prefilled_disabled_object_and_non_form_plan_rejections_not_regressed`、`test_hist_change_plan_existing_rejections_preserved`、`test_hist_propose_partial_draft_skips_required`、`test_hist_prefill_disabled_row_keeps_disabled_in_form` | 自动化后端接口测试（74 类全量必填与枚举、20 个独立路由中 16 个非法样本统一返回 422 且库零变化、4 个无字段 kind 走校验空值合法；停用对象整行预填合法通过且不改库；非表单/旧请求拒绝形状不回归）+ 静态守卫（`alert_evaluate`、`backup`、`reload`、`subscription_lifecycle_run` 无用户可填字段，校验空值通过，不构成跳过一个校验入口的缺口）+ 历史能力变异验证 | 见失败证据 1）、2）、3） | 见人工验收步骤 3（FM-04、FM-13、FM-20、FM-39、FM-49、FM-55；`verify-app --plan docs/test/237-form-chat-parity.md --ac AC-3`，证据 `aigateway-admin/.local/verify-app/<run-id>/FM-xx/`） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-237-design`；分支：`OntologyAgent/issue-237-design`；本地提交范围：`91c12620..HEAD`（只含测试方案、失败测试与测试注册，未改实现、设计或需求正文，未推送）。

1）管理面后端（实现缺失，预期失败）：在 `aigateway-admin/` 下执行 `.venv/bin/python -m unittest tests.backend.test_form_chat_parity -v`：14 个测试中 4 个历史守卫通过、10 个新增测试失败（共 263 个子用例失败）：

- `/api/forms/validate`、`GET /api/forms/{kind}` 路由未登记：已登录调用返回 `403 {"error":"forbidden","action":null,"reason":"unregistered_route"}`，期望 200/422/401；`test_ac1_validate_*`、`test_ac2_form_spec_*`、`test_ac3_all_74_kinds_*` 均在此失败。
- `/api/change/plan` 忽略 `form` 且不按 op 字段完整校验：`org.upsert` 缺 `id` 返回 `200` 并生成 `change_id`/`change_token`（如 `{"change_id":"c_de9113b265a74282ab63",...}`），期望 `422 form_validation_failed`；订阅编排在 v12 校验阶段才报 `change_document_rejected`（未知字段 `template_id`），未先走统一 `form_validation_failed`。
- 独立路由未统一校验：告警路由返回 `422 {"error":"invalid_parameters"}` 或 `404`（`silence_not_found`、`alert_event_not_found`），账号创建返回 `400 invalid_login_name` 等，均非 `422 {"error":"form_validation_failed",...}`。

2）管理面前端（实现缺失，预期失败）：在 `aigateway-admin/` 下执行 `node --test scripts/check-frontend-pure.mjs`：210 个原有用例通过，4 个新增用例全部失败：

- `AC-1 ChatUI 表单提交先调用 /api/forms/validate…`：`AgentPanel.tsx` 可达模块无 `/api/forms/validate`、`onAction` 中 `buildChatFormOutcome` 前无校验调用。
- `AC-1 计划提交携带 form…`：`changes.ts` 的 `planChange` 无 `form` 载荷；`PlanApplyDialog` 无 `form` 属性与转发。
- `AC-2 代表性页面表单…`：`PriceFormSheet.tsx`（以及 `EndpointFormSheet`、`KeyFormSheet`、`OrganizationFormSheet`、`BillingPlanFormSheet`、`ProviderEditSheet`、`Alerts`、`CostAllocation`）可达模块无 `/api/forms/validate` 与 `/api/forms/{kind}`。
- `AC-2 页面表单与对话表单共用同一校验客户端…`：两者可达模块中不含同一校验客户端文件。

3）历史能力守卫（当前通过，临时变异验证并已还原）：
在 `aigateway-admin/` 下执行 `.venv/bin/python -m unittest tests.backend.test_form_chat_parity.HistoricalGuardTests -v`，4 个用例全部通过。逐项临时变异后运行对应用例并恢复原文件，`shasum -a 256` 核对一致：

- `server/chat/write.py` 把 `propose` 的 `partial=True` 改为 `partial=False` → `test_hist_propose_partial_draft_skips_required` 失败：`{'ok': False, 'error': '渠道编号 必填；渠道名称 必填；回调地址环境变量名 …'}`；恢复后指纹 `5df0c2cbfbd145e810a9f6f70f22b51b8f2ec88ba809d1eb4efecdc782dc0421`。
- `server/chat/validation.py` 的 `_field_errors` 跳过必填追加 → `test_hist_validate_values_legacy_string_output` 失败：`AssertionError: [] is not true`；恢复后指纹 `2ac3fada89888fd31d7b1aa27f7d120a62a120ef4e8c348e540c937ab58353a3`。
- `server/chat/write.py` 的 `form_spec` 复选框恒为 `"true"` → `test_hist_prefill_disabled_row_keeps_disabled_in_form` 失败：`AssertionError: 'true' != 'false'`；恢复后指纹 `5df0c2cbfbd145e810a9f6f70f22b51b8f2ec88ba809d1eb4efecdc782dc0421`。
- `server/system/change_routes.py` 的 ops 校验放行空列表 → `test_hist_change_plan_existing_rejections_preserved` 失败：`AssertionError: 200 != 422`；恢复后指纹 `940353e8bf6bc90bdebdeb552b7cb265cb8700de75268be315ec776cacde9efa`。

## 人工验收步骤

只在测试环境或本机联调执行，禁止验收生产。管理面与网关地址以该 Issue 交付评论写明的 slot 为准（slot1 管理面 `http://127.0.0.1:8790` / 网关 `http://127.0.0.1:18081`；slot2 按交付评论，如 `8792` / `18091`）。验收账号在启动测试环境的同一检出仓库根目录按 `environments.md`「验收账号」明示命令 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 读取后 export `AGW_ADMIN_USER` / `AGW_ADMIN_PASSWORD`，口令不贴评论、日志、截图或提交。先执行只读预检并保存证据：

```bash
export AGW_ADMIN_BASE=http://127.0.0.1:<slot管理面端口>
export AGW_GATEWAY_BASE=http://127.0.0.1:<slot网关端口>
node aigateway-admin/scripts/verify-app.mjs --feature FM-04,FM-05,FM-13,FM-18,FM-20,FM-40,FM-49
# 或按 AC 批量（本表已引用功能编号）：
node aigateway-admin/scripts/verify-app.mjs --plan docs/test/237-form-chat-parity.md --ac AC-1
```

证据统一放 `aigateway-admin/.local/verify-app/<run-id>/FM-xx/`（截图 `screenshot-1280.png`、接口返回 JSON、`log.txt`）或同一次运行目录下的人工补充文件（如 `manual-*.png`、`api-*.json`），不提交进版本库；口令、Cookie、密钥明文不进证据。写操作先用测试专用编号/数据，事后按功能地图恢复或清理。

1. **AC-1 ChatUI 表单提交经服务端完整校验**（FM-04、FM-05、FM-13、FM-18、FM-20、FM-40、FM-49）：登录管理面，准备已具备写权限账号与合法/非法样本。打开对话面板让模型出写表单（如修改价格条目、接入方、接入点或告警渠道），分别提交必填缺失（清空必填项）、非法枚举（如渠道类型/币种选择异常值或经接口构造）、非数字或越界数字（如价格/优先级填 `abc` 或 `10001`）、非法 JSON（告警规则配置 `{bad`）样本：期望页面停在表单、对应字段旁显示服务端字段标签与原因，不出现预览/确认，无待确认计划；再提交合法样本，期望正常进入既有计划卡→确认→结果卡并落库。另绕过前端直接调用管理面接口（使用同一登录会话）：`POST /api/forms/validate`、`POST /api/change/plan`（分别带与不带 `form:{kind,values}`）、独立路由（如 `POST /api/alerts/channels`）提交同一批非法样本，期望返回 `422 {"error":"form_validation_failed","detail":...,"errors":[{"field","label","message"}]}`，且响应不含密钥/口令值；对比 `GET /api/changes`、库行与 `/api/gateway/status` 前后无变化、未重载；合法样本进入既有预览。证据：ChatUI 停留表单与字段错误截图、合法样本预览/结果截图、各接口 422/200 响应 JSON、变更记录与网关状态前后 JSON。

2. **AC-2 页面表单与对话表单同一套字段与校验结果**（FM-04、FM-05、FM-20、FM-40、FM-49、FM-55）：以同一管理员账号，选取代表性写操作（身份对象如组织/接入方编辑、虚拟 Key 签发或备注、价格版本或订阅套餐表单、告警渠道/规则、成本分摊账期等），分别在 ChatUI 表单与对应页面表单提交同一组合法与非法输入（必填缺失、非法枚举、非数字/越界、非法 JSON）。期望两条线展示的字段标签与含义一致，接受相同合法值、拒绝相同非法值并指出同类字段与原因。再模拟对话不可用（不配置对话模型或关闭对话面板，仅使用页面）：在页面表单提交合法操作，期望页面仍独立从 `GET /api/forms/{kind}` 取字段规格、完成校验并进入既有预览确认与落库。证据：两条线同一样本的页面/响应截图、字段标签与错误对照表（字段名、标签、必填/枚举、接受/拒绝与原因）、对话不可用时页面合法操作成功截图与接口返回。

3. **AC-3 非法输入零变化且各写操作类别无校验缺口**（FM-04、FM-13、FM-20、FM-39、FM-49、FM-55）：覆盖多个写操作类别（接入方/接入点、虚拟 Key、价格/订阅、告警、成本分摊等），先记录基线：`GET /api/changes`、`GET /api/gateway/status` 与关键库表行数/关键行字段。经 ChatUI 表单、页面表单、校验接口、计划接口（带与不带 `form`）及独立 API 路由分别提交非法输入（空值、错误枚举、越界数值、非法 JSON、停用对象预填边界）；期望全部由服务端拒绝并指出字段，不生成计划/变更、不改库、不触发重载，响应与审计无明文密钥。对停用对象做整行预填合法提交（例如编辑已停用接入方/接入点并保存其他字段），期望预填值保留 `enabled=false`，合法提交后对象仍为停用而不会被默认启用；合法提交进入确认并落库。核对非表单 op（如既有 `endpoint.delete` 等）仍按原规则拒绝、不回归。证据：每类的非法/合法响应或页面提示、库与网关基线前后对照、停用对象预填与提交后状态截图/接口返回、`GET /api/changes` 与 `/api/gateway/status` 对照。
