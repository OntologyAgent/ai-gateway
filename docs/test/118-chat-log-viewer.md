# #118 管理面对话日志查看、筛选与导出测试方案

## 基本信息

- 关联议题：#118（需求，P1，v0.3.0）
- 分支：`OntologyAgent/issue-118-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-118-design`
- 设计文档：`docs/design/118-chat-log-viewer.md`（已审提交 `8d14cbbe`，SHA-256 `01eea767838f75998907e60ef49e3ff528a28f50853b85f05e6f99774a61e7f2`）
- 测试范围：覆盖 AC-1 至 AC-3。管理面后端 `/api/chat/logs` 扩展（筛选、分页、排序、`total`）、新增 `/api/chat/logs/conversations` 与 `/api/chat/logs/export`、`chat.use` 鉴权与按账号可见性、既有脱敏/截断与损坏 JSON 回退、导出 10000 条上限与审计/失败关闭、权限路由登记、库表结构与既有接口兼容守卫；前端 `/chat-logs` 路由、侧栏入口、面包屑、筛选/按会话展开/轮次详情/导出下载/401·403·422 处理接线。
- 不测范围：对话生成/SSE/停止与落库流程、日志保留期清理（未改）；ChatUI 工具（无新增）；10000 条边界内全量导出的流式内存与性能（仅测超限 422）；写/删除/修改日志（不做）。
- 测试框架与模拟(Mock)策略：
  - 管理面后端：`unittest` + `httpx.ASGITransport(main.app)`，临时 SQLite 管理库由 `AuthStore.initialize()` 建结构；打桩 `main._session`、`main._role_of` 模拟平台管理员（`platform_admin`）/内部只读（`internal_readonly`）/机器账号（`machine`）与未登录；用 `chat_logs.record_turn` 造日志，直接用 `sqlite3` 插入损坏 JSON 行与 10001 条超限样本；用 `mock.patch.object(AuthStore, "record_auth_event")` 注入审计失败；不访问网络或真实库。
  - 管理面前端：`node --test` 源码接线断言（沿用 `tests/frontend/systemInfo.test.mjs` 做法），读取 `src/App.tsx`、`src/components/app/AppSidebar.tsx`、`AppShell.tsx`、`src/pages/ChatLogs.tsx`、`src/lib/chatLogs.ts` 核对路由、入口、筛选/展开/导出/无本地存储/只读约束；测试文件注册进 `scripts/check-frontend-pure.mjs`。
- 说明：`docs/feature-map.md` 目前没有「对话日志」功能编号（本议题新增页面），以下人工验收步骤按页面路径与接口命令给出，证据统一保存到 `aigateway-admin/.local/verify-app/<run-id>/chat-logs/`；待实现后由维护方补 FM 条目，再可用 `node aigateway-admin/scripts/verify-app.mjs --plan docs/test/118-chat-log-viewer.md --ac AC-1` 执行。

## 逐条 AC 覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | 后端 `test_turns_endpoint_returns_redacted_fields_pagination_and_order`、`test_legacy_chat_logs_endpoint_keeps_visibility_and_redaction`；前端 `AC-1 对话日志入口与按会话展开页面接线` | 自动化后端接口测试 + 前端源码接线测试 + 人工验收（页面 `/chat-logs`） | 见失败证据 1）：轮次接口缺 `total`、`offset` 分页与 `ts,id` 升序；前端缺 ChatLogs 页面与路由/侧栏接线 | 人工验收步骤 1（`/chat-logs`：会话筛选、展开会话与轮次、脱敏与字段核对；`docs/feature-map.md` 暂无对话日志 FM 条目，证据存 `aigateway-admin/.local/verify-app/<run-id>/chat-logs/`） |
| AC-2 | 后端 `test_turns_endpoint_filters_and_validation`、`test_conversations_endpoint_summarizes_filters_and_paginates`、`test_export_endpoint_matches_filtered_turns_headers_and_redaction`、`test_export_rejects_over_limit_without_file`、`test_export_records_audit_event_without_body_and_fails_closed`；前端 `AC-2/AC-3 对话日志筛选、导出下载与错误处理接线` | 自动化后端接口测试 + 前端源码接线测试 + 人工验收（筛选、展开、导出与越权拒绝） | 见失败证据 2）：会话汇总与导出路由未登记权限返回 403 `unregistered_route`；旧轮次接口未去空白/未按状态、时间、账号筛选；导出附件、审计与 422 均缺失 | 人工验收步骤 2（平台管理员筛选/展开/导出、导出与筛选一致、审计事件；普通账号越权 403 与无账号筛选；证据存 `aigateway-admin/.local/verify-app/<run-id>/chat-logs/`） |
| AC-3 | 后端 `test_viewer_routes_require_chat_use_permission`、`test_export_endpoint_matches_filtered_turns_headers_and_redaction`、`test_legacy_chat_logs_endpoint_keeps_visibility_and_redaction`、`test_existing_redaction_truncation_and_schema_guard_unchanged`；前端 `AC-2/AC-3 对话日志筛选、导出下载与错误处理接线` | 自动化后端权限/脱敏/截断/结构守卫测试 + 前端源码接线测试 + 人工验收（双账号可见性与敏感串核对） | 见失败证据 3）：`classify_route` 对新路由返回 `None`；新路由返回 403 `unregistered_route`；前端文件缺失。历史守卫初始通过，已做变异验证见失败证据 4） | 人工验收步骤 3（平台管理员与普通内部账号分别查看/导出、敏感占位串零命中、截断标记与 JSON 可解析；证据存 `aigateway-admin/.local/verify-app/<run-id>/chat-logs/`） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-118-design`；分支 `OntologyAgent/issue-118-design`；本地提交范围：`8d14cbbe..HEAD`（仅测试方案、后端/前端测试与前端测试注册，未推送，未改实现、设计或需求正文）。测试均使用临时目录与临时 SQLite 库，用后清理，未占用共享目录。

基线命令与结果（实现缺失，预期失败）：
- `cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_chat_logs_viewer -v`：9 个用例，5 失败、2 错误、2 通过。
- `cd aigateway-admin && node --test scripts/check-frontend-pure.mjs`：202 个用例，2 失败、200 通过（新增 2 个均失败）。

1）AC-1 失败：`test_turns_endpoint_returns_redacted_fields_pagination_and_order` 访问既有 `/api/chat/logs?conversation_id=conv_a` 时响应缺 `total`（`KeyError: 'total'`），且 `limit/offset` 未分页；`test_legacy_chat_logs_endpoint_keeps_visibility_and_redaction` 为历史守卫初始通过。前端 `AC-1 对话日志入口与按会话展开页面接线` 断言 `App.tsx` 缺 `ChatLogs` 导入失败。
2）AC-2 失败：`test_conversations_endpoint_summarizes_filters_and_paginates`、`test_export_records_audit_event_without_body_and_fails_closed` 请求新路由返回 `403 {"error":"forbidden","action":null,"reason":"unregistered_route"}`；`test_export_rejects_over_limit_without_file` 返回 403 而非 `422 export_too_large`；`test_turns_endpoint_filters_and_validation` 查询 `conversation_id="  conv_a  "` 返回空列表（旧接口不去空白、不按新参数筛选）；`test_export_endpoint_matches_filtered_turns_headers_and_redaction` 在列表 `total` 断言失败（`KeyError: 'total'`）。前端 `AC-2/AC-3 对话日志筛选、导出下载与错误处理接线` 报 `缺少文件：src/pages/ChatLogs.tsx`。
3）AC-3 失败：`test_viewer_routes_require_chat_use_permission` 断言 `classify_route("GET", "/api/chat/logs/conversations") == ("action","chat.use")`，实际为 `None`；新路由对平台管理员也被默认拒绝 403 `unregistered_route`；`test_existing_redaction_truncation_and_schema_guard_unchanged` 为历史守卫初始通过。
4）历史守卫临时变异验证（每次用临时备份还原实现文件，还原后 `shasum -a 256` 与基线一致，`git status --short` 只剩本方案测试文件）：
- M1：`aigateway-admin/server/chat/logs.py` 的 `redact_text` 临时提前 `return str(text)` → `test_legacy_chat_logs_endpoint_keeps_visibility_and_redaction` 报原始密钥出现在接口响应，`test_existing_redaction_truncation_and_schema_guard_unchanged` 报 `list_turns` 结果含原始密钥；还原后指纹 `e371e9297c2ec69cbc5f4379bf19d4c48d8fc30be18510d6cd359da8802adf84`。
- M2：`aigateway-admin/server/chat/routes.py` 的 `chat_log_list` 临时删除 `account_id = ctx.get("account_id")` → `test_legacy_chat_logs_endpoint_keeps_visibility_and_redaction` 断言普通账号只返回本人日志失败；还原后指纹 `38fc47848092fbd726fff4160cc3458e9854714c06e9183c17d9438b95182567`。
- M3：`aigateway-admin/server/auth/store.py` 临时令 `SCHEMA_VERSION = 16` → `test_existing_redaction_truncation_and_schema_guard_unchanged` 报 `16 != 15`；还原后指纹 `a4a3a5c3eec1a003d28d04f472c4d82e4a2de288da762fac978b6a92e315dcaa`。

## 人工验收步骤

需要的验收账号与环境：以运维交付评论写明的测试环境 slot 为准（slot1 管理面 `http://127.0.0.1:8790`/网关 `18081`，slot2 管理面 `http://127.0.0.1:8792`/网关 `18091`）；先确认 `curl -fsS http://127.0.0.1:<slot 管理面端口>/api/health` 返回 200 且 `admin_db_ready=true`。平台管理员账号在启动测试环境的同一工作树仓库根执行 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 取得 `UAT_ADMIN_LOGIN`/`UAT_ADMIN_PASSWORD` 后登录；另准备一个普通内部账号（角色「内部只读」，具备 `chat.use`），通过现有账号入驻/邀请流程在测试环境创建并记录到安全位置；口令、Cookie、令牌不写入证据、日志、截图或 Issue 评论。前置数据由测试工程师在 UAT 前用平台管理员与普通账号在 ChatUI 生成（若交付环境使用可控假上游，可用 `CALL list_keys {}` 触发工具调用、发送含「失败」的消息生成错误状态、回答中途停止生成生成取消状态；消息、工具结果与回答中放入测试用密钥/密码/令牌样式占位串，不得使用真实密钥）：至少两个账号、多个会话、多个时间点，状态覆盖正常/错误/已取消，至少一轮含工具调用与诊断，至少一轮含超大工具结果或诊断，并记录各会话编号与账号归属。

1. **AC-1 按会话查看每轮日志**：用平台管理员登录管理面，从侧栏「观测与系统 → 对话日志」打开 `/chat-logs`，在「会话编号」输入预置会话编号筛选并刷新。逐项核对：会话表显示会话编号、账号、轮次数、时间范围、模型、状态摘要与展开按钮；点会话展开后按时间顺序完整列出该会话每轮的时间、用户消息、模型回答、模型与状态（错误/取消有文字标识）；再展开某轮，显示完整用户消息、脱敏工具调用（名称、入参、结果）、诊断列表与错误信息；含超大内容的轮次显示截断标记且页面不溢出（1280px 无横向滚动）。期望：字段齐全、顺序正确、敏感占位串在页面无明文且显示 `[已脱敏]`。证据：`aigateway-admin/.local/verify-app/<run-id>/chat-logs/AC-1-list.png`、`AC-1-session-expanded.png`、`AC-1-turn-expanded.png`（1280px 截图）与 `/api/chat/logs?conversation_id=<会话编号>` 响应 JSON；通过标准：截图与接口响应逐轮满足上述字段与脱敏要求。
2. **AC-2 筛选、展开与导出**：平台管理员在 `/chat-logs` 依次按会话编号、账号、时间范围、状态（全部/正常/错误/已取消）筛选，确认结果只含命中轮次、总数与展示一致；展开会话确认按时间顺序完整展示全部命中轮次；点击「导出」下载 JSON 文件。用文本/脚本核对导出文件：响应头为附件 `chat-logs-*.json`，文件内容可解析，`redacted=true`、`count` 与筛选命中总数一致、`turns` 与筛选结果逐条一致（含超出当前页分页的全部轮次），字段、脱敏与截断标记同列表，敏感占位串零命中。再用普通内部账号登录：页面不显示「账号」筛选，列表与导出只含本人日志；直接请求 `/api/chat/logs/export?account_id=<平台管理员账号 ID>`（可用浏览器会话请求或 `curl` 携带该账号会话 Cookie，不记录 Cookie）应返回 403 `{"error":"forbidden","action":"chat.use"}` 且响应无他人数据、无附件头。平台管理员请求 `/api/auth/events?event=chat_logs_exported`，核对出现导出审计事件，含操作者、来源 IP、筛选条件、命中条数与 `scope`（平台管理员 `all`、普通账号 `own`），且事件中无日志正文。超 10000 条筛选返回 `422 export_too_large`、不生成附件以自动化用例为证，不要求手工造 10001 条。期望：筛选/展开/导出一致，越权被拒，审计可查。证据：`AC-2-filter-*.png`、`AC-2-export.json`、`AC-2-export-response.headers.txt`、`AC-2-403.json`、`AC-2-audit-events.json` 与敏感串检索结果；通过标准：以上每项一致且无明文与越权数据。
3. **AC-3 账号可见性与脱敏规则一致生效**：平台管理员在 `/chat-logs` 不填账号筛选可看到平台管理员与普通账号的会话，按账号筛选可分别查看并导出全部账号日志；普通内部账号只看到并只能导出本人日志，无法通过页面或接口拿到他人日志。对 AC-1 预置的含测试用密钥/密码/令牌样式占位串样本（消息、工具结果、回答、诊断、错误各至少一处），分别用两个账号检查页面截图文本、接口返回与导出文件，敏感占位串均应 0 命中且出现 `[已脱敏]`；含超大工具结果与诊断的轮次在页面显示截断标记、导出 JSON 可解析且结构完整，页面展开不报错。期望：可见性符合「平台管理员全量、其他内部账号仅本人」，页面/接口/导出脱敏一致，既有截断保持有效。证据：`AC-3-admin-all.png`、`AC-3-member-own.png`、`AC-3-member-export.json`、`AC-3-truncated-turn.png`、`AC-3-export.json` 与逐文件敏感串检索结果（0 命中）；通过标准：全部检查项通过。
