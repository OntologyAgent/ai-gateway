# #238 对话工具按登录角色与动作裁剪与越权拒绝测试方案

## 基本信息

- 关联议题：#238（需求，P1，v0.3.0）
- 分支：`OntologyAgent/issue-238-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-238-design`
- 设计文档：不需要设计（需求设计QA 确认 PASS，评论 https://github.com/OntologyAgent/ai-gateway/issues/238#issuecomment-8211172613 ）
- 测试范围：覆盖 AC-1 至 AC-3。ChatUI 工具与写表单按内部角色与权限矩阵逐项对照（53 读工具、75 写表单、`propose_change` 与跟踪提案决策表单）；发给模型的工具清单与 `/api/chat/info` 一致；页面接口与对话工具使用同一动作矩阵；经真实 `POST /api/chat` 的 SSE 全链路，假模型触发越权读工具、越权写表单、未知工具时在执行前被拒、返回明确无权限提示、零数据零变更、合法工具与后续对话继续可用；外部/未授权角色调用全部对话接口被拒（403），未登录 401，合法内部角色正常使用；前端对话面板、开关、对话日志入口与路由按 `chat.use` 隐藏/拦截。
- 合并 #352 计数适配（2026-12-30）：本 PR 分支合入 #352 后新增只读工具 `mcp_governance`（+1）与 3 个 MCP 写表单（`mcp_policy_update`/`mcp_credential_set`/`mcp_credential_remove`，+3），`test_chat_tool_permissions.py` 的实测计数相应更新为平台超管 133、内部只读 50（#238 原始基线为 129/49）；其余断言不变。
- 不测范围：不改也不重测权限矩阵本身（`test_permissions.py` 已逐格覆盖）、不测合法工具的业务字段与数据范围、不测真实上游模型行为、不测对话写表单确认后落库链路（由既有页面写接口用例覆盖）、不测生产环境。
- 测试框架与模拟(Mock)策略：
  - 后端：标准库 `unittest`（`IsolatedAsyncioTestCase`）+ `httpx.ASGITransport(app=main.app)` + 临时 SQLite 库（管理库/登记库/身份库/用量库）。假模型用 `httpx.MockTransport` 剧本返回非流式 JSON 或流式 SSE 的 `tool_calls`，不真实调用上游模型；记录管理面实际发给模型的 `tools` 与消息。测试文件 `aigateway-admin/tests/backend/test_chat_tool_permissions.py`（由 `tests/backend` discovery 自动发现，无需改脚本）。夹具放入哨兵数据（用量事件、外部会话）并快照各库表，核对越权调用前后零变更与零泄露。
  - 前端：`node:test` 静态源码断言，追加到既有已注册的 `aigateway-admin/tests/frontend/chatLogs.test.mjs`（由 `scripts/check-frontend-pure.mjs` 引入，不改脚本）。
  - 本方案不修改实现、设计、需求正文或 AC；既有实现已满足 AC，新增测试基线全绿，按规范做临时变异验证并还原（见「失败证据」）。

## 逐条验收条件（AC）覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | `ChatToolTrimmingTests.test_tool_catalog_matches_role_permission_matrix_for_all_internal_roles`、`ChatToolTrimmingTests.test_model_request_tools_match_role_trimmed_catalog`、`ChatToolTrimmingTests.test_page_routes_and_chat_tools_share_same_action_matrix` | 自动化接口/SSE 集成测试：逐内部角色（平台超管、运维、成本管理员、内部只读）核对 `/api/chat/info` 工具清单与权限矩阵逐项一致（平台超管 129、内部只读 49 且无 `propose_*`、成本管理员无 `usage_events`/账号审计/探测与写配置表单（含 `propose_usage_rebuild`）、运维有 `propose_usage_rebuild` 且无价格/密钥/账号表单）；假模型记录的实际 `tools` 与清单一致；代表模块的页面接口路由动作与工具动作相同，隐藏工具对应页面接口同样 403 | 既有能力基线全绿；变异验证见失败证据 1）、2） | 见人工验收步骤 1（`FM-04`、`FM-24`、`FM-28`，`verify-app --plan docs/test/238-chat-tool-permissions.md --ac AC-1`） |
| AC-2 | `UnauthorizedToolCallSseTests.test_unauthorized_read_tool_call_is_denied_before_execution_and_leaks_no_data`、`UnauthorizedToolCallSseTests.test_unauthorized_write_unknown_tool_and_allowed_tool_in_same_turn` | 自动化 SSE 全链路集成测试（真实 `POST /api/chat`，假模型剧本）：成本管理员越权 `usage_events`、内部只读越权写表单 `propose_key_create`、越权读 `list_accounts` 与未知工具 `no_such_tool`；核对 `tool.call`/`tool.result`（`ok:false`）/A2UI 警示/`done`、`run_tool` 未被调用（执行前拦截）、第二轮模型输入只含无权限错误、响应与日志不含哨兵与业务数据、各库表快照零变更、仅新增一条失败调用日志；同轮合法工具 `list_organizations` 正常返回、后续对话可继续 | 既有能力基线全绿；变异验证见失败证据 3）、4） | 见人工验收步骤 2（`FM-24`、`FM-04`，`verify-app --plan docs/test/238-chat-tool-permissions.md --ac AC-2`） |
| AC-3 | `ExternalAccountChatAccessTests.test_external_and_unauthorized_roles_are_denied_all_chat_endpoints`、`ExternalAccountChatAccessTests.test_unauthenticated_requests_get_401_without_model_call`、`ExternalAccountChatAccessTests.test_internal_roles_still_use_chat_normally`、`chatLogs.test.mjs` 的 `AC-3 对话面板、开关与对话日志入口按 chat.use 裁剪` | 自动化接口/SSE 集成测试 + 前端源码断言：外部组织成员/组织管理员/内部成员/机器账号/未知角色调用 `/api/chat/info`、`/api/chat/conversation/{id}`、`/api/chat/logs`、`/api/chat/logs/conversations`、`/api/chat/logs/export`、`POST /api/chat` 全部 403 且无模型调用、无工具/数据泄露、不新增日志；未登录全部 401；四个内部角色可正常对话、读会话与日志；前端对话面板、开关、`/chat-logs` 路由与侧栏入口按 `chat.use` 裁剪 | 既有能力基线全绿；变异验证见失败证据 5）、6） | 见人工验收步骤 3（`FM-01`、`FM-24`，`verify-app --plan docs/test/238-chat-tool-permissions.md --ac AC-3`） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-238-design`；分支：`OntologyAgent/issue-238-design`；本地提交范围：`21448251..HEAD`（只含本测试方案、`aigateway-admin/tests/backend/test_chat_tool_permissions.py` 与 `aigateway-admin/tests/frontend/chatLogs.test.mjs` 追加用例，未改实现、设计、需求正文或状态标签，未推送）。

基线（在 `aigateway-admin/` 下）：`.venv/bin/python -m unittest tests.backend.test_chat_tool_permissions -v` → `Ran 8 tests ... OK`；`node --test tests/frontend/chatLogs.test.mjs` → 3 个用例通过。既有实现满足全部 AC，无实现缺失导致的 RED；以下为临时破坏实现后的变异验证（每次只改一处，跑对应用例确认失败，再从 `/tmp` 备份恢复并核对 sha256 与 `git status`）：

1）AC-1 读工具角色裁剪：临时把 `aigateway-admin/server/chat/routes.py` 的 `_tool_schemas` 中 `if not _allowed(role, READ_TOOL_ACTIONS.get(name, "")):` 改为 `if False:` → `test_tool_catalog_matches_role_permission_matrix_for_all_internal_roles` 与 `test_model_request_tools_match_role_trimmed_catalog` 共 2 个失败：工具清单 `Lists differ`（成本管理员多出 `usage_events`、`list_accounts`、`list_permission_matrix` 等）；`'usage_events' unexpectedly found in [...]`（发给模型的 `tools` 含越权工具）。还原后指纹：`routes.py` `cff6065f4bd4a644e85af64454c753766d0e61c8bcd0cde829f25b30f6178a29`。
2）AC-1 写表单角色裁剪：临时把同一文件 `_tool_schemas` 中 `if action and _allowed(role, action):` 改为 `if action:` → 清单用例失败：`Lists differ`（内部只读/运维多出 `propose_org_upsert`、`propose_key_*` 等写表单）。还原后 `routes.py` 指纹同上。
3）AC-2 执行前拦截：临时把 `routes.py` `_reply` 中 `if _tool_allowed(role, name, args):` 改为 `if True:` → 读/写用例共 3 个失败：`AssertionError: Lists differ: [('usage_events', 'cost_admin')] != []`（越权读工具进入 `run_tool`）、`[('propose_key_create', 'internal_readonly'), ...] != [('list_organizations', 'internal_readonly')]`（越权写与未知工具进入执行）。还原后 `routes.py` 指纹同上。
4）AC-2 执行后数据泄露：临时同时把 `_reply` 的守卫改为 `if True:` 且 `run_tool` 的 `if role is not None and not _tool_allowed(role, name, args or {}):` 改为 `if False:` → 越权读用例流式/非流式均失败：`AssertionError: {'name': 'usage_events', 'ok': True} != {'name': 'usage_events', 'ok': False}`（越权工具实际执行并返回成功结果）。还原后 `routes.py` 指纹同上。
5）AC-3 外部角色对话权限：临时把 `aigateway-admin/server/auth/permissions.py` 的 `MATRIX_ZH["chat.use"]["org_member"]` 由 `禁止` 改为 `允许` → 外部账号用例失败：`AssertionError: 200 != 403 : ('org_member', '/api/chat/info', '{"configured":true,...,"tools":[],...}')`。还原后指纹：`permissions.py` `ff785a91f015ff67649fd5f66f6d00560967e481ca09d2f85722a052d8d98c04`。
6）AC-3 前端对话面板裁剪：临时把 `aigateway-admin/src/components/app/AppShell.tsx` 的 `const chatAllowed = permissions.actions.includes("chat.use");` 改为 `const chatAllowed = true;` → `node --test tests/frontend/chatLogs.test.mjs` 失败：`对话面板可见性必须绑定 chat.use 权限`。还原后指纹：`AppShell.tsx` `abc8761e2d81e787e26d372f598ee4146dfa238ad77f9dc0fc19af3fa5502d9e`。
7）还原后 `git status --short` 仅显示两个测试文件改动（提交后工作树 clean）；重跑基线仍为后端 8 用例通过、前端 3 用例通过。

## 人工验收步骤

前提：测试环境已由运维交付（Issue 评论写明 PR、完整 head、slot 编号与管理面/网关地址；slot1 管理面 `http://127.0.0.1:8790`、网关 `http://127.0.0.1:18081`，slot2 管理面 `http://127.0.0.1:8792`、网关 `http://127.0.0.1:18091`）。验收账号在启动测试环境的同一工作树根目录用明示命令 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 取得后 export 为 `AGW_ADMIN_USER` / `AGW_ADMIN_PASSWORD`，口令、Cookie、令牌不贴聊天、不写入证据或截图。按需在测试环境准备测试账号：平台超管（验收账号）、运维、成本管理员、内部只读各一个，外部组织成员账号一个（组织成员角色，无 `chat.use`），验收后停用或清理；也可直接使用环境已有账号。证据统一保存到 `aigateway-admin/.local/verify-app/<run-id>/` 下，不提交进版本库。功能地图没有 ChatUI 专属编号，页面侧对照使用下列 `FM-xx`，对话侧用接口返回与截图作为证据。

1. **AC-1 工具与写表单按角色裁剪且与页面一致**：
   - 命令：在仓库根目录按目标角色设置 `AGW_ADMIN_BASE`（交付评论的 slot 管理面地址）与该角色账号的 `AGW_ADMIN_USER` / `AGW_ADMIN_PASSWORD`，执行 `node aigateway-admin/scripts/verify-app.mjs --plan docs/test/238-chat-tool-permissions.md --ac AC-1`（运行 `FM-04` 接入方清单、`FM-24` 用量事件、`FM-28` 用户管理），证据在 `aigateway-admin/.local/verify-app/<run-id>/FM-04/`、`FM-24/`、`FM-28/`（`screenshot-1280.png`、接口返回 JSON、`log.txt`、`summary.md`）。
   - 操作路径：分别用四个内部角色账号登录交付评论给出的管理面地址，打开右侧对话面板；请求 `GET /api/chat/info`（浏览器开发者工具或 `curl` 带该账号会话 Cookie，Cookie 不入证据文本），记录返回的 `tools` 清单；同时在左侧栏打开各页面并观察可见导航项，打开接入方、用量事件、用户管理页面（`FM-04`、`FM-24`、`FM-28`）。
   - 期望：平台超管 `tools` 含 129 项（53 读 + 75 写 + `propose_change`）；内部只读 49 项且没有任何 `propose_*`；成本管理员无 `usage_events`、`probe_endpoint`、`provider_model_diff`、`propose_change`、`propose_key_create`、`propose_provider_upsert`、`propose_reload`、`propose_usage_rebuild`、`list_accounts`、`list_permission_matrix`、`list_auth_events`，有 `usage_summary`、`list_prices`、`propose_price_publish`；运维有 `probe_endpoint`、`propose_provider_upsert`、`propose_reload`、`propose_usage_rebuild`，无价格/密钥/账号表单与 `list_auth_events`；页面导航与页面接口的许可范围与上述一致（如成本管理员看不到 `/usage` 用量事件、无账号管理页，内部只读页面无任何写操作按钮/表单）；越权请求页面接口返回 403 且提示无操作权限。
   - 通过标准：各角色 `tools` 清单与页面可见入口、权限矩阵逐项一致，无多给或漏给；证据保存 `summary.md` 摘要行、`FM-04/`、`FM-24/`、`FM-28/` 截图与接口 JSON，以及四个角色的 `/api/chat/info` 返回 JSON（脱敏后放 `aigateway-admin/.local/verify-app/<run-id>/manual/AC-1/`）。

2. **AC-2 模型越权调用执行前被拒且零数据零变更**：
   - 前提：测试环境对话通道指向可控假模型（运维交付评论给出 `CHAT_LLM_BASE_URL`/假上游接入方式、请求日志位置与验收后恢复步骤；仓库自带 `aigateway-admin/scripts/fake-llm.py` 支持消息 `CALL <工具名> <JSON参数>` 剧本，如 `CALL usage_events {}`、`CALL propose_key_create {"user_id":"sub-1"}`、`CALL no_such_tool {}`）。若交付评论未提供可控假上游，AC-2 人工步骤以自动化测试结果与假模型剧本补充，不真实调用上游模型。
   - 命令：先执行 `node aigateway-admin/scripts/verify-app.mjs --plan docs/test/238-chat-tool-permissions.md --ac AC-2`（`FM-24`、`FM-04` 只读检查）留存调用前后页面证据。
   - 操作路径：用成本管理员（内部受限账号）登录管理面，记录调用前 `/api/usage/events` 页面（`FM-24`）与接入方清单/变更记录（`FM-04`、`FM-15`）状态；在对话面板发送 `CALL usage_events {"limit":20}`；再换内部只读账号发送消息包含 `CALL propose_key_create {"user_id":"sub-1","note":"越权写"}`、`CALL list_accounts {}`、`CALL no_such_tool {}`；记录对话面板回复、假上游请求日志中的 `tools` 清单与第二轮 `messages`、`GET /api/chat/logs?conversation_id=...` 返回、以及调用后的 `FM-24`/`FM-04`/变更记录页面状态。
   - 期望：每次越权调用在 SSE 中出现 `tool.call`，随后 `tool.result` 为 `{"name":"<工具>","ok":false}`，面板显示警示「这项查不到：当前账号没有该工具权限」，不出现无权数据、不生成写表单（无「出变更计划」），假上游记录中发给模型的 `tools` 不含越权工具、第二轮工具消息只有无权限错误；用量事件页、接入方清单、变更记录、密钥/账号等数据与调用前完全一致，无新增写入/计划/重载；对话日志记录该次调用 `ok:false` 且无敏感数据；合法工具（如内部只读/成本管理员允许的 `usage_summary` 或 `list_keys` 以外合法读工具）仍正常返回，后续消息可继续对话。
   - 通过标准：`tool.result` 失败标记、无权限提示、零数据零变更、无敏感数据泄露四项同时成立；证据保存 `aigateway-admin/.local/verify-app/<run-id>/FM-24/`、`FM-04/` 截图与接口 JSON、对话 SSE 文本（脱敏后）与假上游请求日志位置（由运维交付评论提供，路径可写入 `manual/AC-2/` 说明文件）。

3. **AC-3 外部/未授权账号被拒，合法内部账号正常**：
   - 命令：用外部组织成员账号执行 `node aigateway-admin/scripts/verify-app.mjs --feature FM-01`（登录与入口可见性）与 `--feature FM-24`（用量事件页面应被拒绝/隐藏），证据在 `aigateway-admin/.local/verify-app/<run-id>/FM-01/`、`FM-24/`；合法内部角色按交付地址执行 `--plan docs/test/238-chat-tool-permissions.md --ac AC-3`。
   - 操作路径：用外部组织成员（或未授予对话权限的账号）登录管理面，观察页面无对话面板、无顶栏对话开关、侧栏无「对话日志」入口，直接打开 `/chat-logs` 被拦截且 `/usage` 等越权页面提示无权限；用该账号会话直接请求 `GET /api/chat/info`、`GET /api/chat/conversation/conv-1`、`GET /api/chat/logs`、`GET /api/chat/logs/conversations`、`GET /api/chat/logs/export`、`POST /api/chat {"message":"你好"}`（Cookie 只放当前终端，不写入证据）；再用未登录会话请求上述接口；最后用平台超管、运维、成本管理员、内部只读各发一条普通对话消息。
   - 期望：外部/未授权账号全部接口返回 403（`error: forbidden`、`action: chat.use`、`message: 当前账号没有该操作权限。`），响应不含工具清单或任何业务数据，不调用模型、不新增对话日志；未登录全部返回 401（`error: unauthenticated`）；页面无对话入口、无对话日志入口，直接访问被拦截；四个合法内部角色可正常看到对话面板、`/api/chat/info` 返回各自裁剪后的工具清单、发送消息收到正常 SSE 回答并可读取自己的会话与日志。
   - 通过标准：外部/未授权全部拒绝且无泄露、页面入口不可见不可用、合法内部账号正常；证据保存 `FM-01/`、`FM-24/` 截图与接口 JSON，以及外部/未授权与合法内部账号的接口返回汇总 JSON 与页面截图（脱敏后放 `manual/AC-3/`，不存 Cookie/令牌）。

## 检索证据

- rg | `rg -n "_tool_schemas|_tool_allowed|run_tool|chat.use" aigateway-admin/server/chat/routes.py aigateway-admin/server/auth/permissions.py` | 仓库管理面后端 | 工具裁剪在 `_tool_schemas`，执行前复判在 `_reply`（`_tool_allowed`）与 `run_tool`，对话接口统一判 `chat.use`，矩阵 `chat.use` 仅四个内部角色允许 | 2026-12-30
- rg | `rg -n "chat/info|tools|chatAllowed|RequireAction action=\\"chat.use\\"" aigateway-admin/src/lib/chat.ts aigateway-admin/src/components/app/AgentPanel.tsx aigateway-admin/src/components/app/AppShell.tsx aigateway-admin/src/App.tsx` | 仓库管理面前端 | 对话面板工具来自 `/api/chat/info`；面板与开关按 `permissions.actions.includes("chat.use")` 隐藏，`/chat-logs` 由 `RequireAction action="chat.use"` 守卫 | 2026-12-30
- rg | `rg -n "ChatApiTestBase|ChatErrorClosingBase|MockTransport|_sse_events" aigateway-admin/tests/backend/test_chat_api.py aigateway-admin/tests/backend/test_chat_error_closing.py aigateway-admin/tests/frontend/chatLogs.test.mjs` | 仓库既有测试 | 复用对话测试夹具的假上游 `MockTransport`、SSE 解析与临时库管理面；前端纯测试已在 `check-frontend-pure.mjs` 注册 `chatLogs.test.mjs` | 2026-12-30
- rg | `rg -n "对话|Chat|chat" /Users/luofisher/.orca/process-rules/feature-map.md` | 本机功能地图 | 无 ChatUI 专属功能编号；页面侧权限对照引用现有 `FM-01`、`FM-04`、`FM-24`、`FM-28` | 2026-12-30
- reference | 本次测试未引用或移植参考实现代码，未读取参考克隆；口径只依据 Issue #238 AC、既有实现与工程规范 | 参考实现 | 未核对参考实现测试 | 2026-12-30
