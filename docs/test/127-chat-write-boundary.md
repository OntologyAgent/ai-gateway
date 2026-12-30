# #127 对话写覆盖与敏感操作页面边界测试方案

## 基本信息

- 关联议题：#127（需求，P3，v0.3.0）
- 分支：`OntologyAgent/issue-127-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-127-design`
- 设计文档：`docs/design/127-对话写覆盖与敏感操作页面边界.md`（设计提交 `be6e012267d34c752d2745991070777a739f0caf`，SHA-256 `d4debc660a9ccc1984808e50ad576ff1c86aace2b95cdee5c7c0f87698f9652d`）
- 测试范围：覆盖 AC-1 与 AC-2。
  - 后端：
    - AC-1：11 类写操作（告警渠道/规则/静默添加/静默结束/事件确认/立即评估、跟踪运行含单源重试、密钥到期、订阅生命周期、成本分摊重算、模型同步）的写表单注册、动作映射与页面路由权限一致；对话工具按角色可见性与页面动作一致；密钥到期走敏感操作再验证；订阅生命周期路由无再验证凭证返回 403。
    - AC-2：系统提示词（`SYSTEM_PROMPT`）与发给模型的 system 消息包含入驻、组织/团队邀请、SSO 页面边界与引导入口（实现前必须失败）；`aigateway-admin/README.md` 对话通道一节补齐同一口径（实现前必须失败）；对话工具清单、`run_tool`、写表单注册不含上述页面专属写操作，`account_invite` 仍为账号「重发邀请」；页面写路由与权限动作不变。
  - 前端：
    - AC-1：11 类写表单项的分派结果；对话与页面共用同一组接口函数/操作类型（告警 6 个写函数、跟踪运行与单源重试、`key.set_expiry`、订阅再验证与生命周期执行、成本分摊重算、模型同步对话框）。
    - AC-2：对话对入驻/组织邀请/团队邀请/SSO 写动作给未知动作提示、不调用页面专属写接口；账号重发邀请仍为账号动作；`/onboarding`、`/organizations/:id`、`/teams/:id`、`/security` 页面入口保留；`/onboarding` 按 #122 改挂 `onboarding.read` 只读放行（页内写控件仍由 `onboarding.write` 控制），其余页面权限包装不变。
  - 人工验收：测试环境按功能地图走双线成功、取消、无权限、二次验证与审计；对话请求三类敏感操作不落库并引导到页面；页面代表操作正常。
- 不测范围：不改 11 类写的业务逻辑、权限矩阵、敏感二次验证策略、字段、接口与审计口径；不新增读写工具；不连真实 DeepSeek 上游（对话引导文案措辞由人工验收核对，自动化只断言提示词边界规则、页面入口与工具清单）；不测入驻邮件真实投递、SSO 真实 IdP 回调与组织/团队邀请邮件投递，仅验证权限与审计；不测生产环境。
- 测试框架与模拟(Mock)策略：
  - `aigateway-admin/tests/backend/test_chat_write_boundary.py`：标准库 `unittest`；`IsolatedAsyncioTestCase` 用自定义 `httpx.AsyncClient` 假上游截获 `_ask_model` 请求体（非流式 JSON 响应），断言 system 消息与工具清单；订阅生命周期路由用 `httpx.ASGITransport` + 临时 `AuthStore` 管理库，断言缺 `x-reauth-token` 返回 403 `reauth_required`。
  - `aigateway-admin/tests/frontend/chatWriteBoundary.test.mjs`：`node --test`；用 `node:module` 的 `registerHooks` 直接装载 `src/lib/chatFormOps.ts` 的 `buildChatFormOutcome`；读取 `src/pages/*`、`src/components/app/*`、`src/App.tsx` 源码核对两线共用接口与页面入口接线；已注册进 `scripts/check-frontend-pure.mjs`。
  - 实现契约：`SYSTEM_PROMPT` 增加三类操作不在对话提供、不调用工具/不尝试落库/不索要凭据、到对应页面操作的规则，并给出「账号入驻」`/onboarding`、组织/团队详情「邀请成员」、「安全设置」`/security`；README 对话通道一节写明同一口径。
  - 历史守卫用例（当前即通过）做临时破坏变异并还原，记录恢复后文件指纹；新增行为用例实现前必须失败。

## 逐条验收条件（AC）覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | 后端 `test_eleven_kinds_share_page_action_and_routes`、`test_chat_tool_visibility_matches_page_action_roles`、`test_sensitive_operations_require_reauth_on_both_lines`、`test_lifecycle_route_requires_reauth_token`；前端 `AC-1 对话 11 类写操作有前端分派且与页面共用接口与二次验证` | 自动化后端单测（11 类写 kind 与页面路由动作映射一致、角色裁剪一致、`key.set_expiry` 属敏感操作、生命周期路由无再验证凭证 403）+ 前端纯函数与源码接线断言（11 类分派、两线共用函数/操作）；历史守卫经变异验证 | 基线通过（历史守卫）；变异见失败证据 3）M1、M3、M5、M6、M8；设计明确不改 11 类写实现，按既有能力验收 | 见人工验收步骤 1（`FM-01` 登录；页面 `FM-49`、`FM-51`、`FM-19`、`FM-37`、`FM-39`、`FM-57`；ChatUI 无对应功能地图编号）；证据在 `aigateway-admin/.local/verify-app/<run-id>/FM-xx/` 与 `chat-127/AC-1/` |
| AC-2 | 后端 `test_prompt_guides_onboarding_invite_and_sso_to_pages`、`test_model_request_carries_boundary_prompt_and_no_page_only_tools`、`test_readme_documents_chat_page_boundary`（实现前失败）；历史守卫 `test_chat_info_tools_exclude_page_only_writes_for_all_roles`、`test_run_tool_rejects_page_only_writes`、`test_write_registry_excludes_page_only_kinds_and_keeps_account_invite`、`test_page_entries_routes_and_permissions_unchanged`；前端 `AC-2 对话不提供入驻、组织/团队邀请与 SSO 写表单动作，账号重发邀请仍保留`、`AC-2 入驻、邀请、SSO 页面入口与权限保持不变` | 自动化后端单测（`SYSTEM_PROMPT` 与发给模型 system 消息含边界规则与页面入口、README 含口径、工具清单与 `run_tool` 拒绝页面专属写、`account_invite` 仍为重发邀请、页面路由/权限未变）+ 前端未知动作提示、不调用页面专属接口与页面入口接线断言；历史守卫经变异验证 | 见失败证据 1）、2）：提示词缺「入驻」等边界与页面入口、发给模型的 system 消息同缺、README 对话通道一节缺边界口径；历史守卫见 3）M1、M2、M4、M7、M9 | 见人工验收步骤 2（`FM-01` 登录；页面 `FM-53`、`FM-27`、`FM-33`、`FM-47`、`FM-29`；ChatUI 无对应功能地图编号）；证据在 `aigateway-admin/.local/verify-app/<run-id>/FM-xx/` 与 `chat-127/AC-2/` |

- #235 统一确认层适配（2026-12-30，合并 main 4b9ac4bc 后）：对话独立写操作（告警 6 类、跟踪运行、订阅生命周期、成本分摊）前端分派由旧 apiAction 统一为 `type:"confirm"` 动作描述符（kind/target/params；订阅生命周期带 `reauth:true`），由 `AgentPanel` 经 `lib/writeActions.ts` 的 `executeConfirmAction` + `ActionConfirmDialog` 执行，并与页面共用同一组写接口；`chatWriteBoundary.test.mjs` 断言同步为新描述符与共享执行器接线，11 类覆盖强度不变；`account_invite` 重发邀请断言改为 `confirm {kind:"account_invite",target,params}`。

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-127-design`；分支：`OntologyAgent/issue-127-design`；本地提交范围：`be6e012267d34c752d2745991070777a739f0caf..HEAD`（只含测试方案、测试与前端测试注册，未改实现、设计、需求正文或优先级，未推送）。

1）管理面后端新增测试（实现缺失，预期失败）：在 `aigateway-admin/` 下执行 `.venv/bin/python -m unittest tests.backend.test_chat_write_boundary -v`，11 个用例中 3 个失败、8 个历史守卫通过：

- `test_prompt_guides_onboarding_invite_and_sso_to_pages`：`AssertionError: '入驻' not found in '你是 AiGateway 管理面的助手。……'`（现有 `SYSTEM_PROMPT` 没有三类页面边界与引导入口）。
- `test_model_request_carries_boundary_prompt_and_no_page_only_tools`：`AssertionError: '入驻' not found in ...`（发给模型的 `messages[0].content` 与 `SYSTEM_PROMPT` 相同，同样缺边界引导）。
- `test_readme_documents_chat_page_boundary`：`AssertionError: '入驻' not found in '## 对话通道（M12.1）……'`（README 对话通道一节没有边界口径）。

2）管理面前端新增测试（历史守卫基线通过，待变异验证）：在 `aigateway-admin/` 下执行 `node --test tests/frontend/chatWriteBoundary.test.mjs`，3 个用例全部通过；执行 `node --test scripts/check-frontend-pure.mjs`，222 个测试全部通过（含新注册的 3 个用例）。

3）历史守卫能力与变异验证（基线通过，临时改实现后失败，已还原，恢复后指纹与变异前一致）：

- M1 `server/chat/routes.py`：把 `_tool_allowed` 的 `return bool(actions) and all(_allowed(role, action) for action in actions)` 改为 `return True` → `test_chat_info_tools_exclude_page_only_writes_for_all_roles`、`test_chat_tool_visibility_matches_page_action_roles` 失败：`True != False : ('propose_alert_channel_upsert', 'internal_readonly')`。
- M2 `server/chat/routes.py`：向 `TOOLS` 临时注入 `propose_onboarding_mail_upsert` → `test_run_tool_rejects_page_only_writes` 失败：`AssertionError: 'propose_onboarding_mail_upsert' unexpectedly found in {...}`。
- M3 `server/auth/permissions.py`：把 `"alert_evaluate": "alert.write"` 改为 `"config.write"` → `test_eleven_kinds_share_page_action_and_routes` 失败：`AssertionError: 'config.write' != 'alert.write' : alert_evaluate`。
- M4 `server/chat/forms/account_forms.py`：把 `account_invite` 标题 `"重发邀请"` 改为 `"邀请成员"` → `test_write_registry_excludes_page_only_kinds_and_keeps_account_invite` 失败：`AssertionError: '重发邀请' not found in '邀请成员'`。
- M5 `server/main.py`：从 `SENSITIVE_CHANGE_OPS` 临时移除 `"key.set_expiry"` → `test_sensitive_operations_require_reauth_on_both_lines` 失败：`AssertionError: Lists differ: [] != ['key.set_expiry']`。
- M6 `server/pricing/routes.py`：把生命周期路由的 `store.consume_reauth_token(...)` 临时替换为 `ok, reason = True, None` → `test_lifecycle_route_requires_reauth_token` 失败：`AssertionError: 200 != 403 : {"ok":false,"status":"failed",...}`。
- M7 `src/lib/chatFormOps.ts`：在 `DIRECT_HANDLERS` 临时加入 `onboarding_mail_upsert` → 前端 `AC-2 对话不提供入驻、组织/团队邀请与 SSO 写表单动作，账号重发邀请仍保留` 失败：`actual: { type: 'notice', text: 'ok' }`，期望未知动作提示。
- M8 `src/pages/Alerts.tsx`：把 `saveAlertChannel` 临时全部改为 `saveAlertRule` → 前端 `AC-1 对话 11 类写操作有前端分派且与页面共用接口与二次验证` 失败：`Alerts.tsx 应调用 saveAlertChannel`。
- M9 `src/App.tsx`：把 `/onboarding` 路由的 `action="onboarding.read"`（#122 后）临时改为 `action="config.write"` → 前端 `AC-2 入驻、邀请、SSO 页面入口与权限保持不变` 失败：路由正则不匹配。

还原后 `git diff` 对实现文件为空，文件指纹（SHA-256，与变异前一致）：

- `aigateway-admin/server/chat/routes.py` `cff6065f4bd4a644e85af64454c753766d0e61c8bcd0cde829f25b30f6178a29`
- `aigateway-admin/server/auth/permissions.py` `ff785a91f015ff67649fd5f66f6d00560967e481ca09d2f85722a052d8d98c04`
- `aigateway-admin/server/chat/forms/account_forms.py` `fb057549541996cbc56789843155006e77c8696a40d46d73e28f2453d45483a0`
- `aigateway-admin/server/main.py` `a0cdd79c8d98526cc07e9e88673adae226eb852826ab88864ddb59286e3334cc`
- `aigateway-admin/server/pricing/routes.py` `c2a7f8dcab1625aaa26186b7c02625b1f538e1914fa34edd9aa10882245b819c`
- `aigateway-admin/src/lib/chatFormOps.ts` `dd521dac749fc91c5d43185a21524bc0c10f092a794abf0ce0b3a5b40ba3ede2`
- `aigateway-admin/src/pages/Alerts.tsx` `1b2c6cd071492fbadb3beae4fd7a5bf6c127af04145dfb0e8a4ba4d86627167a`
- `aigateway-admin/src/App.tsx` `89a9ee59a9a6ac0a9eda7ea774c5e1b2ecbd7a2610614298242f417ea7b8904a`

4）既有相关回归基线：在 `aigateway-admin/` 下执行 `.venv/bin/python -m unittest tests.backend.test_chat_ops_coverage tests.backend.test_chat_api tests.backend.test_permissions tests.backend.test_reauth tests.backend.test_subscription_lifecycle tests.backend.test_model_sync tests.backend.test_tracking_api -q`，83 个用例通过。

## 人工验收步骤

只在测试环境执行。管理面地址、网关地址、slot 编号、镜像、完整提交、上游依赖凭证是否有效，以及对话模型配置（真实模型或可控假上游的接入方式、请求日志位置、验收后恢复步骤），一律以运维交付评论为准，不默认测试环境地址；功能验收或集成验证前先核对环境构建提交等于 PR 当前完整 head。

验收账号在执行验收的同一检出根目录执行只读命令 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 取得，经环境变量 `AGW_ADMIN_USER` / `AGW_ADMIN_PASSWORD`（以及 `verify-app` 所需的 `AGW_ADMIN_BASE` / `AGW_GATEWAY_BASE`）提供；口令、Cookie、令牌、密钥明文不贴聊天、评论、截图或提交。登录证据按 `FM-01` 执行 `node aigateway-admin/scripts/verify-app.mjs --feature FM-01`，证据保存在 `aigateway-admin/.local/verify-app/<run-id>/FM-01/`。对话面板操作在登录后的右侧 Agent 面板完成；功能地图没有 ChatUI 条目，对话证据保存到 `aigateway-admin/.local/verify-app/<run-id>/chat-127/AC-1/` 或 `AC-2/`（表单/确认卡/引导回复截图、脱敏后的接口返回与 SSE/对话日志、数据与审计前后对照）。写操作验收后按对应功能地图的恢复/清理步骤还原测试数据，不在生产环境执行。

1. **AC-1 11 类写操作在 ChatUI 与页面双线成功、取消、无权限与二次验证**

   页面证据先按功能地图留底：`node aigateway-admin/scripts/verify-app.mjs --feature FM-49,FM-51,FM-19,FM-37,FM-39,FM-57`（证据分别在 `aigateway-admin/.local/verify-app/<run-id>/FM-49/`、`FM-51/`、`FM-19/`、`FM-37/`、`FM-39/`、`FM-57/`）。每类操作都记录操作前数据/状态与审计基线，操作后核对一致，取消场景核对零变化。

   - **告警 6 类（渠道新增/修改、规则新增/修改、静默添加/结束、事件确认、立即评估）**：在 `/alerts`（`FM-49`）分别完成 6 类操作并确认结果提示、列表刷新与变更/审计记录；在 ChatUI 用对话请求同类操作（如「新建/修改通知渠道」「新建/修改告警规则」「添加静默窗口」「结束静默窗口」「确认告警事件」「立即评估告警」），确认先出 A2UI 表单与确认卡（显示改动内容、影响范围、是否需要重载），点确认后才生效。期望两线字段、结果与审计一致；确认前取消则列表、数据与审计零变化。用无 `alert.write` 权限的测试账号（如内部只读角色；由测试环境准备，现场不改他人账号）验证页面写按钮不可用/隐藏、直接调用写接口返回 403、ChatUI 不提供对应 `propose_alert_*` 表单且强行调用被拒、数据无变化。
   - **跟踪运行（全量与单源重试）**：在 `/tracking`（`FM-51`）点击手动触发运行与单源重试；在 ChatUI 请求触发上游跟踪（全量、仅接入方、接入方+数据源三种）出表单确认后执行；核对两线结果提示与运行记录、单源重试落点一致。取消零变化；无 `config.write` 权限账号两线均被拒。
   - **密钥到期调整**：在 `/keys/:id`（`FM-19`）打开编辑，改到期时间并预览确认，确认框要求当前密码二次验证；在 ChatUI 请求「修改密钥到期时间」出表单并走同一预览确认与再验证。核对正确密码可提交、错误密码被拒并有中文提示、成功后密钥到期一致且审计记录一致；取消零变化；无 `key.write` 权限账号两线均被拒。
   - **订阅生命周期检查**：在 `/subscriptions`（`FM-37`）点击「检查续费与失效」；在 ChatUI 请求检查订阅续费与失效出确认表单后进入二次验证对话框。两线都要求当前密码，错误密码不能执行，确认后返回检查/续期/失效/跳过/失败计数与状态，核对审计一致；取消零变化；仅平台超管可见/可执行（`price.write` + `config.write` + `reload.run`）。
   - **成本分摊重算**：在 `/cost-allocation`（`FM-39`）选择账期点击重算草稿；在 ChatUI 请求重算指定账期分摊草稿出表单确认后执行。核对两线账期、汇总与行数结果一致、审计一致；取消零变化；仅平台超管/成本管理员可用。
   - **模型同步**：在 `/providers/:id`（`FM-57`）点击「同步模型」；在 ChatUI 请求同步某接入方模型，确认后打开同一模型同步对话框。核对两线检测到的新增/仅本地模型列表与确认后的线路变更/审计一致；取消不新增线路；仅具备 `probe.run` 的平台超管/运维可用。
   - 通过标准：11 类操作两线都可成功完成，确认前取消零变化，无权限两线都被拒，敏感操作按既有二次验证执行，字段/结果/审计一致。证据：逐类页面与 ChatUI 截图、脱敏接口返回、`/api/changes`/审计记录、操作前后数据对照、无权限 403 返回。

2. **AC-2 入驻、组织/团队邀请与 SSO 保留页面边界，不新增对话写表单**

   - **对话可用写表单清单**：平台超管登录后查看右侧 Agent 面板可出表单清单或调用 `GET /api/chat/info`（证据保存到 `chat-127/AC-2/chat-info.json`，脱敏）。期望写表单为既有 74 类，不含入驻邮件/模板/策略、组织/团队邀请、SSO 绑定/解绑的写表单或工具；账号「重发邀请」仍在清单中且属于账号操作。核对工具清单与 `GET /api/chat/info` 返回。
   - **对话请求三类敏感操作**：在 ChatUI 分别发送配置入驻邮件/模板/策略、邀请成员加入组织/团队、绑定或解绑 SSO 的请求（测试用文案，不提供真实凭据）。期望助手不调用任何写工具、不落库、不索要凭据，直接说明这些操作不在对话提供并引导到对应页面：入驻到「账号入驻」页 `/onboarding`；组织邀请到组织详情页「邀请成员」；团队邀请到团队详情页「邀请成员」；SSO 绑定/解绑到「安全设置」页 `/security` 外部身份区（管理员也可在用户详情页查看/解绑）。核对操作前后数据与审计列表零变化；证据：对话截图、脱敏的对话日志接口返回、模型/假上游请求日志摘要（无写工具调用与写请求）。
   - **页面入口与权限**：按功能地图检查 `/onboarding`（`FM-53`）、组织详情（`FM-27`）、团队详情（`FM-33`）、安全设置（`FM-47`）、用户详情（`FM-29`）。在 `/onboarding` 保存一条代表性入驻策略或模板（使用测试值，验收后恢复原值）；在组织详情与团队详情各完成一次代表性「邀请成员」（测试邮箱，验收后撤销/清理）；在 `/security` 查看外部身份并核对绑定入口可用（解绑受至少保留一种登录方式约束，按测试环境数据谨慎操作并恢复或说明）；管理员在用户详情查看外部身份。期望页面入口与权限按最新契约：`/onboarding` 由 `onboarding.read` 放行（平台管理员/运维/成本管理员/内部只读可查看；无 `onboarding.read` 账号打开被拒/重定向且直接接口 403）；页内写控件按 `onboarding.write` 控制（仅平台超管可保存/测试/重试，无写权限时只读展示且写接口 403）；`org.invite` 按组织范围；`team.invite` 按团队/绑定范围；`sso.write` 仅平台超管；审计保持不变。证据：各页面截图、接口返回、审计记录、权限拒绝截图/状态码。
   - **账号重发邀请不混淆**：在账号管理页或 ChatUI 对测试用待激活/已停用账号执行「重发邀请」，确认仍属账号操作（新邀请链接一次性显示、旧链接失效），与组织/团队邀请分开；证据：截图与脱敏接口返回，不记录邀请链接明文。
   - 通过标准：对话写表单清单不含三类操作，对话请求不越权调用或落库并按规则引导到页面；页面入口、权限与审计正常；账号重发邀请保持原样。证据保存到 `aigateway-admin/.local/verify-app/<run-id>/chat-127/AC-2/` 与对应 `FM-xx/` 目录。

## 检索证据

- `rg | rg -n "SYSTEM_PROMPT|WRITE_KIND_ORDER|PAGE_ONLY|run_tool|_tool_allowed|account_invite" aigateway-admin/server/chat aigateway-admin/tests/backend aigateway-admin/README.md` | 管理面后端与测试 | 现有 `SYSTEM_PROMPT` 无入驻/邀请/SSO 边界引导；写表单注册表 74 项无三类页面专属写 kind；README 对话通道一节缺口径；已有 `test_chat_ops_coverage.py`、`test_permissions.py`、`test_reauth.py` 覆盖 11 类写与权限基线 | 2026-12-30
- 读文件 | `aigateway-admin/server/chat/routes.py:48-58,193-198,351-361,394`、`server/chat/forms/__init__.py:7-91`、`server/auth/permissions.py:280-384,347-359,427-437,467,495,501,508-527`、`server/pricing/routes.py:667-700`、`aigateway-admin/src/lib/chatFormOps.ts`、`src/components/app/AgentPanel.tsx`、`src/pages/Alerts.tsx`、`Tracking.tsx`、`KeyDetail.tsx`、`Subscriptions.tsx`、`CostAllocation.tsx`、`ProviderDetail.tsx`、`Onboarding.tsx`、`OrganizationDetail.tsx`、`TeamDetail.tsx`、`Security.tsx`、`src/App.tsx` | 仓库实现（设计基准 `be6e0122` 前为 `21448251`） | 确认 AC-1 11 类双线共用接口/动作/再验证与 AC-2 页面入口/权限基线，确定 RED 目标为 `SYSTEM_PROMPT` 与 README 口径 | 2026-12-30
- `rg | rg -n "FM-19|FM-27|FM-29|FM-33|FM-37|FM-39|FM-47|FM-49|FM-51|FM-53|FM-57|ChatUI|对话" /Users/luofisher/.orca/process-rules/feature-map.md` | 本机功能地图 | 页面功能编号与 `verify-app` 操作；功能地图无 ChatUI 对话面板条目，对话证据单列目录 | 2026-12-30
- 参考实现 | 本机未引用参考实现代码 | 参考实现目录 | 未核对；本测试方案仅依据本仓库代码与已审设计 | 2026-12-30
