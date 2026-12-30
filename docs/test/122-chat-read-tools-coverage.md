# #122 已上线模块对话只读工具补齐与双线权限一致测试方案

## 基本信息

- 关联议题：#122（需求，P2，v0.3.0；含并入 #123）
- 分支：`OntologyAgent/issue-122-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-122-design`
- 设计文档：`docs/design/122-chat-read-tools-coverage.md`（已审提交 `6898ba02`，SHA-256 `817733b149e0c17e046339732f9fe0f12c8ed2172623f58d84f5b620ce923bac`）
- 测试范围：覆盖 AC-1 至 AC-3。新增只读动作 `onboarding.read` 的矩阵、路由读写分离与页面/接口双线可达性；8 个新增对话只读工具（入驻邮件配置、模板、策略、投递记录、单点登录(Single Sign-On, SSO) 提供商与外部身份绑定、对外模型目录、被拒请求）的声明、动作映射、角色裁剪、执行前越权拒绝、字段白名单、凭据零返回、只读不改配置与对话面板(ChatUI) 表格展示；既有 45 个只读工具声明、动作映射与入口计数回归；入驻页路由、侧栏与写控件权限门禁。
- 不测范围：不改网关与数据面；不新增接口或库结构；不测入驻/SSO 写操作、重试与二次验证链路；不测未上线的机器令牌列表；不测生产部署或数据迁移；不重复验证既有 45 个工具业务实现的全部字段（由既有后端单测回归覆盖，本方案只核对声明、映射与总数）。
- 测试框架与模拟(Mock)策略：
  - 管理面后端：`unittest`（含 `IsolatedAsyncioTestCase`）+ 临时 SQLite 管理库、身份库、登记库与用量库；复用 `tests/backend/portal_fixture.py` 的 `PortalTestBase`，用 `OnboardingStore` 造入驻邮件配置（含 SMTP 密文哨兵）、模板（含正文哨兵）、策略、投递记录与外部身份绑定，用假 SSO 注册表适配器（带客户端编号/密钥哨兵）验证凭据零返回；工具通过 `chat_tools.dispatch` 传入会话上下文，页面数据通过临时库上的真实接口比对；不联网、不读写真实 `.local/` 或 `keys/`。
  - 管理面前端：`node --test` 源码接线断言（`tests/frontend/chatReadToolsCoverage.test.mjs`，已注册进 `scripts/check-frontend-pure.mjs`），核对路由、侧栏、入驻页门禁与写控件隐藏。

## 逐条 AC 覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | 后端 `test_onboarding_mail_settings_matches_page_and_hides_credentials`、`test_onboarding_templates_list_compact_and_single_body_on_demand`、`test_onboarding_policy_matches_page_and_validation`、`test_onboarding_deliveries_filters_failed_pending_and_matches_page`、`test_sso_providers_and_identities_whitelist_and_scope`、`test_all_new_tools_read_only_and_a2ui_tables`、`test_onboarding_read_routes_classification_and_http_matrix` | 自动化后端接口与工具测试：同一账号比对入驻/安全页接口与对话工具数据一致，核对 SMTP 密码/密文与 SSO 客户端密钥零返回、投递失败/待重试筛选、操作前后表数据不变、ChatUI 表格分支；人工验收步骤 1（`FM-53`、`FM-47`） | 见失败证据 1）：6 个工具均未声明，`chat_tools.dispatch` 报缺少工具；`onboarding_mail_settings`、`list_onboarding_templates`、`onboarding_policy`、`list_onboarding_deliveries`、`list_sso_providers`、`list_sso_identities` 失败，`onboarding.read` 动作缺失 | 见人工验收步骤 1：`verify-app --plan docs/test/122-chat-read-tools-coverage.md --ac AC-1`（`FM-53` 账号入驻、`FM-47` 安全设置）+ ChatUI 逐项提问对照 |
| AC-2 | 后端 `test_catalog_models_tool_matches_page_and_hides_cost_fields`、`test_denied_requests_tool_matches_page_and_role_filters`、`test_new_read_tools_declared_mapped_and_role_filtered`、`test_chat_info_visibility_and_external_or_member_blocked`；回归 `CatalogRouteMatrixTests.test_catalog_http_role_matrix`、`DeniedRequestsTests.test_internal_roles_see_all_and_cost_admin_filters_before_limit` | 自动化后端接口与工具测试：四内部角色模型目录与被拒请求结果与页面接口逐项一致、`public_price` 为 `null` 且无成本/路由/凭据字段；成本管理员只返回 `quota_exceeded`/`rate_limited` 且先过滤后限条；无权限角色工具不可见且执行前拒绝；人工验收步骤 2（`FM-14`、`FM-25`） | 见失败证据 2）：`list_catalog_models`、`list_denied_requests` 未声明，`list_denied_requests` 工具缺失；`/api/chat/info` 工具数仍为 120（内部只读 41），缺少 8 个新工具 | 见人工验收步骤 2：`verify-app --plan docs/test/122-chat-read-tools-coverage.md --ac AC-2`（`FM-14` 模型目录、`FM-25` 被拒请求）+ ChatUI 有权限/无权限角色对照 |
| AC-3 | 后端 `test_onboarding_read_action_matrix_and_permission_payload`、`test_onboarding_read_routes_classification_and_http_matrix`、`test_list_sso_identities_account_id_extra_action_rejected_before_read`、`test_chat_info_visibility_and_external_or_member_blocked`、`test_existing_45_read_tool_mapping_and_declarations_unchanged`、`test_onboarding_write_routes_stay_platform_admin_only`、`test_new_read_tools_declared_mapped_and_role_filtered`；前端 `AC-3 页面线：入驻页路由与侧栏入口改挂 onboarding.read 只读动作`、`AC-3 页面线：入驻页按 onboarding.read 放行，写控件按 onboarding.write 控制`；回归 `test_matrix_shape_and_action_coverage`、`test_matrix_payload_has_eight_roles_and_thirty_five_actions`、`test_public_and_action_routes_are_registered`、`test_public_and_protected_onboarding_routes`、`test_chat_routes_info_logs_and_validation`、`test_tool_dispatch_read_tools`、`test_new_read_tools_role_matrix_and_direct_run_tool_guard` | 自动化后端权限/路由/工具守卫测试 + 前端源码接线测试 + 既有 45 工具回归；脚本回归 `scripts/check-permissions.mjs`、`scripts/check-onboarding.mjs` 已同步新权限口径；人工验收步骤 3（`FM-53`、`FM-47`、`FM-14`、`FM-25`、`FM-48`） | 见失败证据 3）：动作数仍为 34、入驻 GET 仍挂 `onboarding.write`、内部只读/运维/成本管理员读入驻被拒、越权动作守卫缺失；前端入驻路由与页面门禁仍按 `onboarding.write`、写控件未按 `onboarding.write` 隐藏 | 见人工验收步骤 3：`verify-app --plan docs/test/122-chat-read-tools-coverage.md --ac AC-3`（`FM-53`、`FM-47`、`FM-14`、`FM-25`、`FM-48`）+ 多角色页面/接口/ChatUI 对照 |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-122-design`；分支 `OntologyAgent/issue-122-design`（基于 `6898ba02`）；本地提交范围：`6898ba02..HEAD`（仅测试方案、测试、前端测试注册与回归检查脚本，未推送，未改实现、设计或需求正文）。测试均使用临时目录与临时数据库，未触碰共享目标目录或本机口令。

实现前基线命令与结果（预期失败）：
- `cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_chat_read_tools_coverage -v`：15 个用例，13 失败、0 错误、2 通过（2 个历史守卫用例）。
- 受影响既有测试：`.venv/bin/python -m unittest tests.backend.test_chat_read_tools_coverage tests.backend.test_permissions tests.backend.test_onboarding_permissions tests.backend.test_onboarding_api tests.backend.test_chat_api tests.backend.test_chat_ops_coverage`：109 个用例，21 失败（13 个新用例 + 8 个既有断言按新权限/工具口径更新后失败）。
- `cd aigateway-admin && node --test scripts/check-frontend-pure.mjs`：202 个用例，2 失败、200 通过（新增 2 个前端用例均失败）。

1）AC-1 失败：6 个入驻/SSO 工具未声明，`_dispatch` 触发 `AssertionError: 'onboarding_mail_settings' not found ... : 缺少对话只读工具：onboarding_mail_settings`；`test_onboarding_read_action_matrix_and_permission_payload` 报 `len(perm.ACTIONS)` 为 34 而非 35；`test_onboarding_read_routes_classification_and_http_matrix` 报 `GET /api/onboarding/mail` 为 `('action', 'onboarding.write')` 而非 `onboarding.read`，运维/成本管理员/内部只读读取四个入驻 GET 均 403。
2）AC-2 失败：`list_catalog_models`、`list_denied_requests` 未声明；`test_chat_info_visibility_and_external_or_member_blocked` 报 `/api/chat/info` 工具数为 120（内部只读 41），缺少 8 个新工具；`test_new_read_tools_declared_mapped_and_role_filtered` 报声明表 45 而非 53。
3）AC-3 失败：`test_list_sso_identities_account_id_extra_action_rejected_before_read` 失败于绑定管理工具未声明；既有权限与路由测试在 `35 != 34`、`('action','onboarding.write') != ('action','onboarding.read')` 处失败；前端两条用例分别报入驻页路由仍为 `action="onboarding.write"`、`Onboarding()` 页面门禁未检查 `onboarding.read`。

历史守卫用例临时变异验证（验证期间临时改动实现文件，随后写回原文、清理字节码缓存并重新运行；恢复后 `sha256sum` 一致、`git status` 无实现改动）：
- `aigateway-admin/server/auth/permissions.py` 临时把 `list_prices` 的映射由 `config.read` 改为 `config.write` → `test_existing_45_read_tool_mapping_and_declarations_unchanged` 失败（`AssertionError: 'config.write' != 'config.read'`）；恢复后用例通过，文件 SHA-256 `5482ff083aa28493e63d98d4520c4f2229da760be1504f37dc4792f8912ad256`。
- 同文件临时把 `onboarding.write` 的运维规则由「禁止」改为「允许」→ `test_onboarding_write_routes_stay_platform_admin_only` 失败（`AssertionError: True is not false : ops`）；恢复后用例通过，文件 SHA-256 同上。

## 人工验收步骤

需要的账号与环境：测试环境以运维在本 Issue 评论交付的 slot 地址为准（slot1 管理面 `http://127.0.0.1:8790`/网关 `http://127.0.0.1:18081`，或 slot2 `http://127.0.0.1:8792`/`http://127.0.0.1:18091`）；验收管理员账号在启动测试环境的同一检出（工作树）仓库根目录执行 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 取得 `UAT_ADMIN_LOGIN`/`UAT_ADMIN_PASSWORD`，口令不贴评论、日志或证据。受限内部角色用平台管理员在账号管理页/接口创建的测试内部账号（运维 `ops`、成本管理员 `cost_admin`、内部只读 `internal_readonly`、内部成员 `internal_member`）与外部测试账号（external）。ChatUI 需要交付评论写明的可控对话模型/工具调用环境（或有效对话模型凭证）；缺该条件或 SSO 提供商未配置时记录环境阻塞并交运维，不编造结果。证据保存在 `aigateway-admin/.local/verify-app/<run-id>/`（不提交版本库；口令、Cookie、令牌与明文密钥不写入证据、日志或截图）。`verify-app` 执行前按 `environments.md` 设置 `AGW_ADMIN_BASE` 与 `AGW_ADMIN_USER`/`AGW_ADMIN_PASSWORD`。

1. **AC-1 入驻与单点登录对话查询一致且零凭据**
   - 前提：测试环境已有入驻邮件配置、模板、策略、投递记录（含 `failed` 与 `pending` 待重试）以及至少一个 SSO 提供商与外部身份绑定；ChatUI 可控模型环境可用。
   - 操作：执行 `node aigateway-admin/scripts/verify-app.mjs --plan docs/test/122-chat-read-tools-coverage.md --ac AC-1`，保存 `FM-53`（账号入驻）与 `FM-47`（安全设置）证据；用管理员登录左侧「账号入驻」页逐页签记录邮件配置、模板列表与正文、策略、投递记录，打开「安全设置」记录 SSO 提供商与本人绑定；再用同一账号打开右侧 ChatUI 依次询问：入驻邮件配置现状、邀请模板列表（并指定一个模板键查正文）、自助注册与默认开通策略、失败/待重试投递任务、已配置的 SSO 提供商、本人外部身份绑定。
   - 期望：ChatUI 回答/表格内容与入驻页、安全页逐项一致（字段、值、状态、时间、错误次数、下次重试时间）；回答与表格、`GET /api/chat/logs` 对话日志中不含 SMTP 密码/密文、SSO 客户端编号/密钥/授权地址；操作前后邮件配置、模板版本、策略与投递记录状态无变化；页面中运维/成本管理员/内部只读可只读查看，保存/测试发送/重试等写控件不显示。
   - 通过标准与证据：页面与对话数据逐项一致、零凭据、操作前后无变化；证据为 `verify-app` 摘要/接口返回 JSON、页面截图、ChatUI 截图或对话事件摘录、脱敏后的对话日志摘录。

2. **AC-2 对外模型目录与被拒请求对话查询按权限裁剪**
   - 前提：模型目录有已发布模型（含上下文/输出上限，对外单价为空并附说明）；被拒请求列表有配额/限流与其他原因记录。
   - 操作：执行 `node aigateway-admin/scripts/verify-app.mjs --plan docs/test/122-chat-read-tools-coverage.md --ac AC-2` 保存 `FM-14`（模型目录）与 `FM-25`（被拒请求）证据；用管理员与成本管理员（分别有权限）在 ChatUI 询问对外发布的模型及上下文/输出上限/对外单价，再询问最近被拒请求；对照模型目录页与被拒请求页；再用内部成员或外部无权限账号尝试 ChatUI 询问及直接调用工具（如经 `GET /api/chat/info` 与对话调用）验证不可见或执行前拒绝。
   - 期望：有权限角色的对话结果与页面/接口一致，模型目录不返回成本价/路由/凭据且 `public_price` 为 `null` 并带说明；成本管理员被拒请求只看到 `quota_exceeded`/`rate_limited` 且限条前过滤；无权限角色工具不在可用清单、直接调用返回无权限且不触达数据。
   - 通过标准与证据：数据与权限裁剪双线一致；证据为 `verify-app` 摘要/接口返回 JSON、页面与 ChatUI 截图、越权拒绝响应或脱敏日志。

3. **AC-3 新工具与页面权限、动作裁剪一致且既有能力无回归**
   - 前提：各内部角色与外部测试账号可按权限矩阵登录；管理员可在权限对照页查看矩阵。
   - 操作：执行 `node aigateway-admin/scripts/verify-app.mjs --plan docs/test/122-chat-read-tools-coverage.md --ac AC-3` 保存 `FM-53`、`FM-47`、`FM-14`、`FM-25`、`FM-48`（权限对照）证据；分别以平台管理员、运维、成本管理员、内部只读、内部成员与外部账号登录：查看侧栏与入驻页（读写控件）、调用四个入驻 GET 与写接口、查看模型目录/被拒请求页、打开 ChatUI（`GET /api/chat/info` 工具清单）并询问新模块查询；用内部成员与外部账号确认进入 ChatUI 被拒、越权调用与指定他人账号查身份绑定被拒；对照权限对照页 `onboarding.read` 规则与既有 45 个工具可见性。
   - 期望：四个内部角色页面与 ChatUI 都能看到并按同一权限返回入驻/SSO/模型目录/被拒请求数据，写接口仍只平台管理员且返回 `onboarding.write` 拒绝；内部成员/组织角色/外部/机器账号页面与对话均被拒；权限矩阵共 35 个动作且 `onboarding.read` 为四内部角色允许、内部成员/组织角色禁止、机器账号永不授予；既有 45 个只读工具声明、动作映射与权限不变。
   - 通过标准与证据：按角色列出的页面/接口/ChatUI 可用范围一致、越权均在前置拒绝；证据为权限矩阵与 `/api/chat/info` 清单、403 响应 JSON、各角色页面与 ChatUI 截图、`verify-app` 输出目录。
