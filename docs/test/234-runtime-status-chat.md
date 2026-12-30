# #234 用对话查清运行现状测试方案

## 基本信息

- 关联议题：#234（需求，P1，v0.3.0）
- 分支：`OntologyAgent/issue-234-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-234-design`
- 设计文档：不需要设计（需求设计QA 确认 PASS：https://github.com/OntologyAgent/ai-gateway/issues/234#issuecomment-8211107944 ；状态变更评论 8211112848）
- 测试范围：覆盖 AC-1 至 AC-3。
  - AC-1：网关状态（正常、快照不同步、库探测失败、不可达、未配管理令牌）的版本/运行时长/快照两侧条数与哈希/待重载、运行配置缺必填项与值不泄露、库结构缺列、已加载选路、熔断快照、备份清单、统计时区待重算、用量通道健康；对话工具结果与对应页面接口（`/api/gateway/version`、`/api/gateway/status`、`/api/gateway/config`、`/api/gateway/schema`、`/api/gateway/routes`、`/api/gateway/circuits`、`/api/system/backups`、`/api/system/usage-timezone`、`/api/system/usage-health`）逐项一致（#124 起统计时区对话工具结果比页面接口 `/api/system/usage-timezone` 多一个 `note` 提示字段：页面不返回该字段，测试逐字段比较两侧共有字段，并单独断言待重算时 `note` 等于 `server.system.usage_rebuild.RETRY_HINT`；正常态提示可按当前时区全量重算），A2UI 表格与页面标签一致，网关与数据库只读（仅 GET、无重载、库文件 SHA-256 不变）。
  - AC-2：最近变更（与 `/api/changes` 同源同序，四个内部角色按 `audit_filter_for` 裁剪：运维仅配置/重载、成本管理员仅价格/配额、平台超管/内部只读全量）；密钥状态与到期（与 `/api/keys` 一致，已过期「已过期」、已吊销「已吊销」、即将到期可见到期时间，结果与 A2UI 不含哈希/明文）；待重载快照与登记库/已加载线路差异（未加载端点 `e3` 可见）；两处只读提示/字段小缺口按 RED 交实现阶段:
    1. 密钥条数上限提示（缺口①）：不改上限（仍先取 200 条再过滤、最多返回 50 条）与返回字段；实现契约：`list_keys` 工具说明含「50」「页面」「完整列表」，`blocks_for_tool("list_keys")` 结果除密钥表外增加 Text 块含「50」「页面」「完整列表」。
    2. 快照原因字段（缺口②）：`tool_gateway_status` 的 `snapshot` 透传 `/admin/snapshot` 的 `changed_categories`（已同步或库探测失败为 `[]`），不改网关接口与权限。
  - AC-3：四个内部角色（平台管理员、运维、成本管理员、内部只读）的对话工具清单与权限矩阵/页面动作逐一对照；成本管理员页面无权限的 `usage_events`（`/api/usage/events` 403）在对话里不可见且执行前被拒；外部账号（内部成员、组织管理员、组织成员）与机器账号访问 `/api/chat`、`/api/chat/info`、`/api/chat/conversation/*`、`/api/chat/logs*` 全部 403 `chat.use`，页面现状接口同样被拒；直接 `run_tool` 越权调用被拒，既有只读工具清单（45 个声明、只读角色无 `propose_*`）保持不变。
- 不测范围：不新增写操作、告警或修复动作；不改页面已有展示、筛选与权限；不新增对外模型目录/被拒请求查询（#122）；不改条数上限或返回字段；不测网关 Rust 侧 `changed_categories` 计算与 `#186` 既有测试；不连真实上游模型（对话工具用假网关与临时 SQLite 库，ChatUI 交互按人工验收步骤走测试环境）；不测前端布局样式；不改实现、设计、需求正文/AC 或优先级。
- 测试框架与模拟(Mock)策略：`aigateway-admin/tests/backend/test_chat_runtime_status.py`，`unittest.IsolatedAsyncioTestCase` + `httpx.ASGITransport` 直连 `server.main.app`；临时 SQLite 管理/登记/身份/用量库与临时备份目录（含 `manifest.json`）；对话侧 patch `server.chat.tools._gateway_json` 记录并返回假网关响应，页面侧 patch `server.main._gateway_client` 用 `httpx.MockTransport` 返回同一份假网关响应，逐项对照两侧结果；A2UI 组件用 `server.chat.a2ui.blocks_for_tool` 断言；只读用网关方法/路径记录与四个库文件 SHA-256 比对；角色用 `_role_of` 补丁切换并对照 `server.auth.permissions.evaluate/audit_filter_for/classify_route`。
- 既有实现用例（8 个）基线通过并做临时变异验证（见失败证据 3）；两处缺口用例（2 个测试、3 处 subTest）当前失败（RED），交开发在实现阶段补齐后转绿，不改测试断言。

## 逐条验收条件（AC）覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | `test_ac1_gateway_status_and_pages_reflect_normal_and_pending_states`、`test_ac1_snapshot_changed_categories_exposed_for_pending_reason`、`test_ac1_runtime_config_schema_routes_circuits_backups_and_health_match_pages`、`test_ac1_read_tools_are_read_only_and_report_unreachable_states` | 自动化后端单测（假网关 + 临时库 + ASGI 页面接口）：正常/已同步/库探测失败/不可达/未配令牌状态下工具与页面字段一致；配置缺项与值零泄露；库结构、选路、熔断、备份、时区待重算、用量健康与 A2UI 表格一致；只发 GET、不重载、库文件不变。`changed_categories` 透传为缺口② RED | 见失败证据 1）、3）：`snapshot.changed_categories` 未透传（`None != ['endpoints', 'routing']`）；既有能力变异 M1/M2 失败后已还原 | 见人工验收步骤 1（FM-01 登录；页面 FM-03、FM-44、FM-16、FM-46；ChatUI 无对应功能地图编号） |
| AC-2 | `test_ac2_changes_and_keys_match_pages_with_role_trimming`、`test_ac2_list_keys_truncation_hint_present_in_tool_summary_and_result`、`test_ac2_pending_endpoints_and_loaded_routes_match_page` | 自动化后端单测：变更记录与 `/api/changes` 同源同序并按四个内部角色裁剪；密钥状态/到期/前缀与 `/api/keys` 一致且零泄露；未加载端点与待重载差异两侧一致；密钥上限提示（工具说明与 A2UI 文本）为缺口① RED | 见失败证据 2）、3）：`list_keys` 工具说明与对话结果均无上限提示（3 处 subTest 失败）；既有能力变异 M3/M4 失败后已还原 | 见人工验收步骤 2（FM-01 登录；页面 FM-15、FM-18、FM-16、FM-09/FM-10；ChatUI 无对应功能地图编号） |
| AC-3 | `test_ac3_tool_visibility_matches_permission_matrix_for_internal_roles`、`test_ac3_external_and_machine_accounts_cannot_enter_chat`、`test_ac3_denied_tool_calls_rejected_and_read_tool_inventory_unchanged` | 自动化后端单测（ASGI 权限中间件 + 工具清单/执行前守卫）：四个内部角色工具清单与权限矩阵/页面动作一致且页面 200；成本管理员 `usage_events` 不可见/被拒且页面 403；外部与机器账号全部对话路由 403 `chat.use`、页面现状接口 403；直接越权调用被拒，只读工具清单不变 | 见失败证据 3）：历史守卫基线通过；变异 M5/M6 失败后已还原 | 见人工验收步骤 3（FM-01 登录；FM-48 权限对照；页面 FM-03、FM-44、FM-16、FM-46、FM-15、FM-18、FM-24；ChatUI 无对应功能地图编号） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-234-design`；分支：`OntologyAgent/issue-234-design`；本地提交范围：`21448251..HEAD`（只含 `docs/test/234-runtime-status-chat.md` 与 `aigateway-admin/tests/backend/test_chat_runtime_status.py`，未改实现、设计、需求正文或优先级，未推送）。

运行命令（在 `aigateway-admin/` 下）：`.venv/bin/python -m unittest tests.backend.test_chat_runtime_status -v`。当前基线：10 个测试，8 个通过、2 个失败（共 3 处 subTest 失败，均为缺口①/②的新行为断言）。

1）缺口② 快照原因字段未透传（RED）：

- `test_ac1_snapshot_changed_categories_exposed_for_pending_reason`：`AssertionError: None != ['endpoints', 'routing'] : 待重载时对话工具结果应透传网关 changed_categories 作为分类原因`。期望 `tool_gateway_status` 的 `snapshot.changed_categories` 原样透传 `/admin/snapshot` 的类别键（已同步与库探测失败为 `[]`），当前实现未包含该字段。需开发在实现阶段补齐，不改网关接口与权限。

2）缺口① 密钥条数上限提示缺失（RED）：

- `test_ac2_list_keys_truncation_hint_present_in_tool_summary_and_result`（夹具 64 把密钥，当前仍返回 50 条、`total=64`，上限未变）：
  - `[工具说明上限提示]`：`AssertionError: '50' not found in '虚拟密钥清单：脱敏前缀、主体、组织、状态、到期。不含哈希与明文。' : list_keys 工具说明应写明条数上限 50`。
  - `[对话结果上限提示]`：`AssertionError: [] is not true : list_keys 对话结果应带条数上限提示文本块`。
  需开发在实现阶段为 `list_keys` 工具说明和对话结果各补上限提示（含 50、页面、完整列表），不改返回字段与上限。

3）历史能力守卫的临时变异验证（基线通过，临时改实现后失败，已还原并核对 SHA-256）：

- M1 AC-1 网关待重载：把 `aigateway-admin/server/chat/tools.py` 的 `"needs_reload": not bool(snapshot.get("in_sync"))` 改为 `False` → `test_ac1_gateway_status_and_pages_reflect_normal_and_pending_states` 失败：`AssertionError: False is not true`（`snapshot["needs_reload"]`）。还原后 `tools.py` 指纹 `7f0f34fbd6bc0ee6e60f8d12221f9d525696627c957d0539ab7026108752a8bd`。
- M2 AC-1 A2UI 熔断标签：把 `aigateway-admin/server/chat/a2ui.py` 的 `state_labels = {"closed": "正常", "open": "熔断", "half_open": "半开"}` 三个值改为 `"在线"` → `test_ac1_runtime_config_schema_routes_circuits_backups_and_health_match_pages` 失败：`Lists differ: ['在线', '在线'] != ['正常', '熔断']`。还原后 `a2ui.py` 指纹 `1d6814690dd8316beb53fc05cbdf051c422641732e365f7acc8c4b87d668ace2`。
- M3 AC-2 变更按角色裁剪：把 `tools.py` 的 `main._load_changes(limit, category, audit_filter_for(role))` 改为 `main._load_changes(limit, category, None)` → `test_ac2_changes_and_keys_match_pages_with_role_trimming` 失败：运维角色返回全部 6 条（`['c-permission', 'c-key', 'c-quota', 'c-price', 'c-reload', 'c-config']`）而期望仅 `['c-reload', 'c-config']`。还原后 `tools.py` 指纹同上。
- M4 AC-2 密钥零泄露：在 `tools.py` 的 `tool_list_keys` 查询列与输出中临时加入 `key_hash` → `test_ac2_changes_and_keys_match_pages_with_role_trimming` 失败：`AssertionError: 'key_hash' unexpectedly found in {... 'key_hash': 'HASH-SENTINEL-ACTIVE-111' ...}`。还原后 `tools.py` 指纹同上。
- M5 AC-3 外部账号拒绝：把 `aigateway-admin/server/auth/permissions.py` 的 `chat.use` 对 `internal_member`/`org_admin`/`org_member`/`machine` 改为 `"允许"` → `test_ac3_external_and_machine_accounts_cannot_enter_chat` 4 个角色子用例失败：`AssertionError: 200 != 403 : ('machine', '/api/chat/info', ...)`。还原后 `permissions.py` 指纹 `ff785a91f015ff67649fd5f66f6d00560967e481ca09d2f85722a052d8d98c04`。
- M6 AC-3 工具执行前拒绝：把 `aigateway-admin/server/chat/routes.py` 的 `_tool_allowed` 改为恒 `True` → `test_ac3_denied_tool_calls_rejected_and_read_tool_inventory_unchanged` 失败：`AssertionError: '权限' not found in '网关不可达' : ('gateway_status', 'internal_member')`。还原后 `routes.py` 指纹 `cff6065f4bd4a644e85af64454c753766d0e61c8bcd0cde829f25b30f6178a29`。
- 全部还原后 `git status --short` 仅剩测试文件（提交后 clean），重跑基线仍为 8 通过、2 失败（3 处 subTest）。

4）既有回归基线：`aigateway-admin/` 下 `.venv/bin/python -m unittest tests.backend.test_chat_api tests.backend.test_chat_ops_coverage tests.backend.test_chat_logs tests.backend.test_chat_prefills tests.backend.test_chat_tracking tests.backend.test_changes_tracking tests.backend.test_identity_model_api tests.backend.test_permissions tests.backend.test_gateway_version` 共 91 个用例通过。

## 人工验收步骤

只在测试环境执行（管理面地址、网关地址、slot 编号、镜像、ChatUI 模型上游/可控假上游接入方式、假上游请求日志位置与验收后恢复步骤，一律以运维交付评论为准，不默认 8790/18081）。验收账号在执行验收的同一检出根目录按 [docs/environments.md](../environments.md)「验收账号」的只读命令 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 取得（不同角色账号由运维按测试环境权限矩阵准备，口令只走环境变量，不贴聊天、评论、截图或提交）。管理面功能地图没有 ChatUI 对话面板条目（议题双线说明已写明页面路径不适用），登录用 `node aigateway-admin/scripts/verify-app.mjs --feature FM-01` 留证据，现状页面按功能编号留证据到 `aigateway-admin/.local/verify-app/<run-id>/FM-xx/`；对话证据保存到 `aigateway-admin/.local/verify-app/<run-id>/chat-234/<AC>/`（面板截图、`GET /api/chat/conversation/<id>` 返回、脱敏的 `/api/chat` 响应、假上游请求日志摘要、页面截图/接口返回；口令、Cookie、令牌、明文密钥、密钥哈希不写入证据，证据不提交版本库）。

**前提**：测试环境已按交付评论部署并健康；ChatUI 的模型上游可用（真实测试凭证或可控假上游，能触发工具调用）；准备正常与异常状态：快照待重载（登记库改一项配置不重载，或用交付评论约定的可控状态）、运行配置缺必填项、熔断/备份/时区/用量通道健康样本。所有页面证据可用 `node aigateway-admin/scripts/verify-app.mjs --feature FM-03,FM-44,FM-16,FM-46`（AC-1）等批量跑。验收后按交付评论恢复环境变量与数据，不删他人数据。

1. **AC-1 对话查清网关运行状态、快照与配置健康**
   - 正常状态：登录管理面打开右侧 Agent 面板（ChatUI），依次问「网关什么版本、运行多久、快照是否同步」「运行配置有没有缺必填项」「已加载哪些模型和路由」「熔断器状态」「最近备份」「用量统计时区和用量通道健康」。期望每轮返回结构化表格或摘要：版本/构建提交/启动时间/运行时长、快照同步或待重载及两侧条数/哈希、缺必填项名称（不返回配置值）、已加载线路顺序、熔断状态/连续失败/冷却、备份名/时间/校验、时区当前/已生成偏移/是否待重算、队列容量/排队/丢弃/写库耗时。打开对应页面核对：概览 FM-03、系统信息 FM-44、待重载 FM-16、熔断与失败 FM-46，逐项与对话结果一致。
   - 异常状态（逐项）：(a) 快照不同步时问「快照需要重载吗？为什么？」，期望看出「待重载」与分类原因（如接入点/选路/统计时区等，与待重载页 FM-16 的原因句一致）；(b) 运行配置缺必填项时对话列出缺失项名称，不显示「正常」；(c) 网关不可达或用量通道不健康时明确显示不可用/异常原因，不伪装正常；(d) 只读核对：查询前后页面状态（待重载状态、熔断、备份份数、时区、变更记录无新增重载）不变。
   - 通过标准：正常与异常状态下对话结果与对应页面逐项一致，异常不伪装正常，全程只读无状态变化。证据：ChatUI 每问截图或会话接口返回、`verify-app` FM-03/FM-44/FM-16/FM-46 目录、假上游请求日志摘要（如使用假上游）、查询前后 `/api/gateway/status` 与 `/api/changes` 对比。

2. **AC-2 对话查最近变更、密钥到期与未加载上游**
   - 准备代表数据：近期变更记录（覆盖配置/重载/价格/配额/密钥/权限分类，可通过测试环境已有记录或测试操作生成）、不同到期时间与状态的测试密钥（启用中、即将过期、已过期、已吊销；可用 FM-20 签发测试密钥并在测试环境设置到期时间，明文不截图不记录）、登记库存在但网关未加载的测试接入点（新增测试线路不重载，或使用既有待重载差异）。
   - 平台管理员/内部只读：问「最近改了哪些东西」，核对变更时间、操作/结果、分类、来源与变更记录页 FM-15 一致；问「哪把密钥快过期/已过期」，核对状态与到期时间与虚拟 Key 列表页 FM-18 一致，且在返回范围内能看出已过期/即将过期；核对对话结果末尾有「最多 50 条，可能不全，请回虚拟 Key 页面核对完整列表」类上限提示（含 50、页面、完整列表）；问「哪些上游还没加载/待重载」，核对未加载端点与待重载差异与待重载页 FM-16、模型与路由页 FM-09/FM-10 一致。
   - 角色裁剪：切换运维账号与成本管理员账号重复查变更，期望运维只看到配置/重载类、成本管理员只看到价格/配额类，与各自打开变更记录页 FM-15 的可见范围一致；密钥查询同样对照 FM-18。
   - 零泄露：在对话面板文字、`GET /api/chat/conversation/<id>`、页面接口返回与证据文件中搜索测试密钥明文、`key_hash` 或哈希哨兵，应均不出现，只显示脱敏前缀。
   - 通过标准：三项查询与对应页面一致，角色裁剪一致，上限提示可见，无密钥明文/哈希泄露。证据：ChatUI 截图/会话接口返回、`verify-app --feature FM-15,FM-18,FM-16,FM-09,FM-10` 目录、各角色 `/api/changes` 与 `/api/keys` 返回、脱敏检查记录。

3. **AC-3 双线查询权限与既有只读范围一致**
   - 权限矩阵对照：用平台管理员、运维、成本管理员、内部只读四个内部账号分别登录，在 ChatUI 询问运行现状（网关状态、配置、熔断、备份、时区、通道健康、最近变更、密钥、待重载端点）并打开对应页面 FM-03/FM-44/FM-16/FM-46/FM-15/FM-18/FM-09；期望有权限时两线结果一致。用成本管理员账号核对页面 `/usage`（FM-24，页面无权限/被拒）与 ChatUI 询问用量事件：页面与对话均不可见/越权查询被拒；用 `curl`/接口记录 `/api/usage/events` 403 `usage.events.read`（使用该账号会话，不打印 Cookie/口令）。参照权限对照页 FM-48 核对矩阵。
   - 外部账号与机器账号：用内部成员、组织管理员、组织成员或机器账号尝试进入管理面/调用对话接口（`/api/chat/info`、`POST /api/chat`、`/api/chat/conversation/<id>`、`/api/chat/logs`），期望页面不显示对话面板入口，接口返回 403 `{"error":"forbidden","action":"chat.use"}`；未登录访问返回 401。外部账号访问 `/api/gateway/status`、`/api/changes` 等页面现状接口同样 403（`system.read`/`audit.read`）。
   - 既有只读范围：核对只读账号的对话工具清单不含 `propose_*` 写工具，现有其他只读查询（如组织、接入方、价格等）行为与本议题前一致；附本次自动化用例结果作为辅助证据。
   - 通过标准：四个内部角色两线可见范围与结果一致，无权限模块两线均拒绝，外部/机器账号不能进入 ChatUI，既有只读工具行为不变。证据：各角色 ChatUI 截图/会话接口返回、页面截图与接口返回（`verify-app` 对应 FM 目录）、`/api/auth/permissions` 返回、403/401 响应摘录（脱敏，不含 Cookie/令牌）、自动化测试结果摘要。

## 检索证据

- `gh | gh issue view 234 --repo OntologyAgent/ai-gateway --json title,body,labels,comments`｜GitHub Issue #234 正文、AC-1~AC-3 与不需要设计理由｜2026-12-30
- `rg | rg -n "def tool_|DECLARATIONS|ROLE_AWARE|changed_categories|上限" aigateway-admin/server/chat/tools.py`｜仓库管理面对话工具｜网关状态/配置/库结构/选路/熔断/备份/时区/健康/变更/密钥读工具位置与字段；`list_changes` 经 `audit_filter_for(role)`，`list_keys` 先 `LIMIT 200` 再过滤取前 50，`tool_gateway_status` 未透传 `changed_categories`｜2026-12-30
- `rg | rg -n "blocks_for_tool|list_keys|gateway_status|list_changes" aigateway-admin/server/chat/a2ui.py aigateway-admin/server/chat/routes.py`｜仓库管理面对话呈现与权限｜`list_keys` A2UI 表格无上限提示；`gateway_status`/`list_changes` 返回结构化工具结果供模型摘要；对话路由按 `_tool_schemas`/`_tool_allowed` 按权限矩阵裁剪与执行前判权｜2026-12-30
- `rg | rg -n "gateway/status|/api/changes|/api/keys|usage-health|usage-timezone" aigateway-admin/server/system aigateway-admin/server/usage aigateway-admin/server/auth/permissions.py`｜仓库管理面页面接口与权限｜页面与对话工具共用网关只读接口、`_load_changes` 与密钥状态判定；`READ_TOOL_ACTIONS` 与 `_ACTION_ROUTES` 同动作｜2026-12-30
- `rg | rg -n "FM-.*对话|ChatUI|Agent 面板" /Users/luofisher/.orca/process-rules/feature-map.md`｜本机功能地图｜无 ChatUI 对话面板条目；本议题对话操作走人工验收，页面引用 FM-01/03/09/10/15/16/18/24/44/46/48｜2026-12-30
- `读文件 | /Users/luofisher/.orca/process-rules/test-plan.md、workflow.md、feature-map.md、aigateway-admin/server/chat/tools.py、a2ui.py、routes.py、server/auth/permissions.py、server/system/change_records.py、tests/backend/test_chat_api.py、test_chat_ops_coverage.py`｜本机流程真源与仓库实现/测试｜确认测试方案结构、AC 覆盖映射、人工验收引用要求与既有 Mock/夹具方式｜2026-12-30
