# #230 对话上下文裁剪与有效期重置提示测试方案

## 基本信息

- 关联议题：#230（需求，P2，v0.3.0）
- 分支：`OntologyAgent/issue-230-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-230-design`
- 设计文档：`docs/design/230-chat-session-continue.md`（设计提交 `dbcee2fb37d7418d826f0d9e4cb8a498a664feb3`，SHA-256 `b8244b5f6c72bf04f865873f53334160d4c541ecb068b1d93235234c44d2dffd`）
- 测试范围：覆盖 AC-1、AC-2 的后端会话状态、会话接口与 `done` 事件语义（裁剪标记、真实 `truncated`、20 条上限、有效期判定与过期重置、重置只出现一次、旧日志保留、账号隔离、日志时间缺失/不可解析按未过期处理、`CHAT_CONVERSATION_TTL_SECONDS` 最小 60 秒下限），以及前端 `fetchConversation` 取数与会话面板提示文案/接线。另加既有行为守卫用例（有效期内清内存后从日志还原、最近 20 条、账号隔离）。
- 不测范围：不改也不重测对话生成、工具调用、错误收尾与 A2UI 行为（#227、#233）；不改 #118 的日志页面、筛选、导出与保留期；不测超管续聊他人会话的既有归属异常（设计明确不修）；不测模型真实回答质量与界面像素级样式（视觉核对放人工步骤）。`docs/feature-map.md` 没有对话面板的功能编号（FM-01~FM-61 无对应条目），因此不适用 `verify-app --feature`，界面步骤按人工验收执行并留证据。
- 测试框架与模拟(Mock)策略：
  - `aigateway-admin/tests/backend/test_chat_session_continue.py`：`unittest`（`IsolatedAsyncioTestCase`）+ httpx ASGI 客户端 + `TemporaryDirectory` 临时管理库；只替换 `server.chat.routes._ask_model` 为本地假模型生成器（可返回正常文本或模型错误），记录每次发给模型的 `messages`；通过 `record_turn` 预置日志时间戳，不联网、不碰真实库、不读 `.local`。
  - `aigateway-admin/tests/frontend/chatSessionNotice.test.mjs`：`node --test` 纯函数/源码接线测试，注册进 `aigateway-admin/scripts/check-frontend-pure.mjs`。`fetchConversation` 用例把 `src/lib/chat.ts` 复制到临时目录替换 Vite 的 `import.meta.env` 后导入，用假 `fetch` 验证返回的 `messages`、`truncated`、`reset` 与 404/500 空历史兜底；面板提示用例读取 `AgentPanel.tsx` 源码断言文案、`history_limit`、`done.reset`/`done.truncated` 接线与旧底部裁剪文案移除。

## 逐条验收条件（AC）覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | 后端 `test_ac1_done_truncated_true_when_conversation_exceeds_history_limit`、`test_ac1_restore_from_log_reports_truncated_before_slicing`、`test_ac1_error_and_internal_done_exits_carry_real_truncated_state`；前端 `AC-1/AC-2 fetchConversation 返回 messages/truncated/reset 且 404 或失败按空历史处理`、`AC-1 对话面板裁剪提示含保留条数并读取 history_limit，旧底部裁剪文案已移除` | 自动化后端接口测试（11 轮后 `done.truncated=true`、发给模型为最近 20 条历史加本轮、刷新取回 20 条与真实标记、日志还原按截取前数量判断、模型错误与内部异常三个出口同一状态）+ 前端纯函数/源码接线测试 + 人工验收步骤 1（界面常驻提示、滚动/刷新保持、模型请求观测） | 见失败证据 1）、2）：后端 3 个用例缺 `truncated`/`reset` 或裁剪状态失败；前端 2 个用例因 `fetchConversation` 仍返回数组、面板缺文案与 `history_limit` 失败 | 见人工验收步骤 1（`feature-map.md` 无对话面板编号，人工按右侧 Agent 面板操作，证据存 `aigateway-admin/.local/verify-app/<run-id>/manual-230/`） |
| AC-2 | 后端 `test_ac2_get_expired_conversation_returns_reset_without_messages_or_memory_write`、`test_ac2_post_with_expired_conversation_id_starts_new_session_and_keeps_old_logs`、`test_ac2_ttl_minimum_and_invalid_log_timestamp_restore_without_reset`、`test_ac2_missing_and_other_account_conversation_ids_never_report_reset`；前端 `AC-2 对话面板重置提示文案、读取 done.reset 与刷新取回的 reset/truncated`；既有行为守卫 `test_legacy_within_ttl_restore_limit_and_account_isolation_guard` | 自动化后端接口测试（过期 GET 返回空消息与 `reset=true` 且不写内存、过期 POST 新建编号且旧日志保留、TTL 最小 60 秒、时间缺失/不可解析按未过期还原、不存在/他人编号不带 `reset`、有效期内还原守卫）+ 前端纯函数/源码接线测试 + 人工验收步骤 2（短 TTL 空闲到期、刷新与续发、旧日志查询、正常重启对照与其他账号隔离） | 见失败证据 1）、2）：后端 4 个用例仍还原旧消息、沿用旧编号或缺 `reset` 字段；前端 1 个用例缺重置文案与 `event.data.reset` 接线；守卫用例当前通过，变异验证见失败证据 3） | 见人工验收步骤 2（同一人工验收路径与证据目录；测试环境需运维交付时配置 `CHAT_CONVERSATION_TTL_SECONDS=60`） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-230-design`；分支：`OntologyAgent/issue-230-design`；本地提交范围：`dbcee2fb..HEAD`（仅新增测试方案、测试与测试注册，未改实现、设计或需求正文，未推送）。

1）后端测试（实现缺失，预期失败）：在 `aigateway-admin/` 下执行 `.venv/bin/python -m unittest tests.backend.test_chat_session_continue -v`，8 个用例中 3 失败、4 错误、1 通过：

- `test_ac1_done_truncated_true_when_conversation_exceeds_history_limit`：`KeyError: 'reset'`（`done` 事件尚未带 `reset`，`truncated` 仍写死 `false`）。
- `test_ac1_error_and_internal_done_exits_carry_real_truncated_state`：`KeyError: 'reset'`。
- `test_ac1_restore_from_log_reports_truncated_before_slicing`：`KeyError: 'truncated'`（会话接口未返回裁剪标记）。
- `test_ac2_missing_and_other_account_conversation_ids_never_report_reset`：`KeyError: 'reset'`。
- `test_ac2_get_expired_conversation_returns_reset_without_messages_or_memory_write`：`AssertionError: Lists differ: [{'role': 'user', 'content': '问1'} ...] != []`（过期编号仍从日志还原旧消息）。
- `test_ac2_post_with_expired_conversation_id_starts_new_session_and_keeps_old_logs`：`AssertionError: 'conv_expired_post' == 'conv_expired_post'`（过期编号仍复用旧编号继续会话）。
- `test_ac2_ttl_minimum_and_invalid_log_timestamp_restore_without_reset`：`AssertionError: Lists differ: [...] != []`（TTL 下限过期后仍还原旧消息）。
- `test_legacy_within_ttl_restore_limit_and_account_isolation_guard`：通过（实现前历史守卫）。

2）前端测试（实现缺失，预期失败）：在 `aigateway-admin/` 下执行 `node --test scripts/check-frontend-pure.mjs`，213 个测试中 210 个通过、3 个新增测试全部失败：

- `AC-1/AC-2 fetchConversation 返回 messages/truncated/reset 且 404 或失败按空历史处理`：`fetchConversation` 仍返回消息数组，`ok.messages` 为 `undefined`，缺少 `truncated`、`reset`。
- `AC-1 对话面板裁剪提示含保留条数并读取 history_limit，旧底部裁剪文案已移除`：`AgentPanel.tsx` 未匹配 `/已省略更早内容，仅保留最近/`，仍保留旧底部文案「上下文太长，已只保留最近几轮」且未读取 `history_limit`。
- `AC-2 对话面板重置提示文案、读取 done.reset 与刷新取回的 reset/truncated`：`AgentPanel.tsx` 未匹配 `/上下文已重置，已开始新会话，之前的内容不再发送给模型/` 与 `event.data.reset`。

3）历史守卫变异验证（实现前通过，临时破坏后运行同命令并恢复原文件，`shasum -a 256` 核对一致）：

- `aigateway-admin/server/chat/logs.py` 把 `conversation_messages` 的截取 `messages[-max(1, int(max_messages)):]` 改为少留一条（`-(max - 1)`）后，`test_legacy_within_ttl_restore_limit_and_account_isolation_guard` 失败：`AssertionError: 19 != 20`；恢复后指纹 `e371e9297c2ec69cbc5f4379bf19d4c48d8fc30be18510d6cd359da8802adf84`。
- `aigateway-admin/server/chat/routes.py` 的 `_conversation` 从日志还原时把 `account_id=account_id` 改为 `account_id=None` 后，同一守卫用例失败：`AssertionError: 'conv_guard_restore' == 'conv_guard_restore'`（别的账号恢复了对方的会话）；恢复后指纹 `38fc47848092fbd726fff4160cc3458e9854714c06e9183c17d9438b95182567`。

## 人工验收步骤

只在测试环境执行：管理面与网关地址以该 Issue 运维交付评论写明的 slot 为准（slot1 `http://127.0.0.1:8790` / `http://127.0.0.1:18081`，slot2 `http://127.0.0.1:8792` / `http://127.0.0.1:18091`）；验收账号按本机流程真源 `/Users/luofisher/.orca/process-rules/environments.md`「验收账号」明示 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 在该工作树仓库根取得后登录，口令不贴聊天、评论或提交。`docs/feature-map.md` 无对话面板条目，不执行 `verify-app --feature`；本议题人工证据统一存 `aigateway-admin/.local/verify-app/<run-id>/manual-230/`（已忽略、不提交），口令、Cookie、令牌不写入证据、日志或截图。**前提**：交付评论写明测试环境 `CHAT_LLM_BASE_URL`/`CHAT_LLM_API_KEY` 指向的可控假上游、其请求日志位置与验收后恢复步骤；AC-2 另需管理面环境变量 `CHAT_CONVERSATION_TTL_SECONDS=60` 已生效（未配置或假上游不可用时停下找运维重交付，不编造结果）。操作前用 `GET /api/chat/info` 核对 `configured=true`、`history_limit=20`。

1. **AC-1 超长历史裁剪提示与模型历史长度**：在浏览器用验收账号登录管理面（1280px 宽），打开右侧 Agent 面板，清掉本页 `localStorage` 的 `agw.chat.conversation` 后刷新，建立新会话。依次发送 10 条简短消息（如「第1条」…「第10条」）并等每条回答完成，确认对话面板无裁剪提示、无重置提示，`GET /api/chat/conversation/<会话编号>` 返回 20 条消息且 `truncated: false`。再发送第 11 条并等待完成：回答正常、当前会话消息一条不丢、消息区上方（滚动容器之外、输入框可用）出现常驻提示「已省略更早内容，仅保留最近 20 条消息作为上下文」；核对浏览器网络或服务端事件里的 `done` 为 `conversation_id` 不变、`truncated: true`、`reset: false`。再发送第 12 条，核对交付评论给出的假上游请求日志：本轮发给模型的 `messages` 历史只有最近 20 条（不含最早的「第1条」及其回答），且 `done.truncated` 仍为 `true`。滚动消息区并刷新页面：提示条不随滚动移出、刷新后仍显示，`GET /api/chat/conversation/<会话编号>` 返回 20 条消息与 `truncated: true`、无 `reset`。另开新会话发 1~2 条并刷新，确认不出现裁剪提示。**通过标准**：裁剪标记在 `done` 与刷新取回均为真，模型历史不超过最近 20 条加本轮，常驻提示标明保留条数、不阻断输入、不丢当前消息、滚动与刷新后仍在；短历史不误报。证据：面板滚动前后与刷新前后截图、`done` 事件与 `GET /api/chat/conversation/<id>` 返回 JSON（脱敏）、假上游请求日志摘录。

2. **AC-2 有效期过期重置、日志保留与对照**：确认 `CHAT_CONVERSATION_TTL_SECONDS=60` 已生效（交付评论说明或管理面容器环境配置）。在右侧 Agent 面板新建会话（清 `localStorage` 的 `agw.chat.conversation` 后刷新），发送 2 条消息并记下会话编号 `<旧编号>`（`localStorage` 或 `done.conversation_id`）；记录 `GET /api/chat/conversation/<旧编号>` 返回 4 条消息、`reset` 非真，记录 `GET /api/chat/logs?conversation_id=<旧编号>` 的轮次数与内容。空闲超过 60 秒（例如 70 秒）后刷新页面：面板按空会话显示并出现常驻重置提示「上下文已重置，已开始新会话，之前的内容不再发送给模型」；`GET /api/chat/conversation/<旧编号>` 返回 200，`conversation_id` 仍为 `<旧编号>`、`messages: []`、`reset: true`、`truncated: false`，不带 `from_log`。此时本地存储仍保留旧编号（页面未发送前）；发送下一条消息并等待完成：`done` 返回新的 `conversation_id`（`<新编号>`，与旧编号不同）与 `reset: true`、`truncated: false`，面板保留本轮问答并显示重置提示，本地存储更新为 `<新编号>`；假上游请求日志里本轮只有当前消息，不含过期旧消息。再发送一条消息：沿用 `<新编号>`，`done.reset: false`，模型历史只含新会话轮次。查询日志：`GET /api/chat/logs?conversation_id=<旧编号>` 仍能查到原来的 2 轮且内容/脱敏不变，`<新编号>` 下记录新轮次；刷新页面后按新编号还原、只显示新会话消息且不再带原重置提示（`GET /api/chat/conversation/<新编号>` 的 `reset` 非真、`truncated: false`）。**对照**：有效期内新建会话并发送 1 条后（60 秒内）由运维重启管理面或清内存，刷新仍从日志还原同一编号、`GET` 带 `from_log: true`、无重置提示；用另一个具备 `chat.use` 的账号（独立浏览器/无痕窗口，凭证按交付评论取得）用 `<旧编号>` 刷新得到 404、发送消息得到新编号且 `reset` 非真、看不到原账号消息。**通过标准**：过期刷新与续发均明确提示重置并换新编号，旧消息不进入模型请求，旧日志完整可查，新会话后续不再标 `reset`，有效期内重启还原与其他账号隔离不回归。证据：空闲前/到期刷新/发送后/新会话截图、`done` 事件与 `GET /api/chat/conversation/<旧编号>`、`GET /api/chat/conversation/<新编号>` 返回 JSON、`GET /api/chat/logs` 旧/新编号查询结果、假上游请求日志摘录、其他账号 404 与 `reset` 非真记录。

## 检索证据

- 读文件 | `aigateway-admin/server/chat/routes.py`、`server/chat/logs.py`、`src/components/app/AgentPanel.tsx`、`src/lib/chat.ts`、`tests/backend/test_chat_api.py`、`tests/backend/test_chat_logs.py` | 仓库管理面对话实现与测试 | 三个 `done` 出口写死 `truncated: False`；`_conversation` 与 GET 无条件从日志还原；`fetchConversation` 只返回消息数组，旧底部裁剪文案在 `AgentPanel.tsx:120` | 2026-12-30
- rg | `rg -n "truncated\|history_limit\|上下文太长\|上下文已重置\|已省略更早内容" aigateway-admin/server/chat aigateway-admin/src aigateway-admin/tests` | 仓库代码与测试 | 仅见三个 `done` 硬编码、`/api/chat/info` 的 `history_limit` 与旧底部文案；无重置文案与常驻提示 | 2026-12-30
- rg | `rg -n "对话面板\|ChatUI\|Agent 面板\|对话" docs/feature-map.md` | 仓库功能地图 | 无对话面板功能编号，FM-01~FM-61 不覆盖本议题界面，人工验收按右侧 Agent 面板执行 | 2026-12-30
- 读文件 | `/Users/luofisher/.orca/process-rules/test-plan.md`、`workflow.md`、`feature-map.md`、`environments.md` | 本机流程规则真源 | 测试方案格式、AC 覆盖映射、验收账号明示命令与 2 套 slot 地址 | 2026-12-30
