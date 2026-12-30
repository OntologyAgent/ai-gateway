# #227 对话流式回答、停止保留部分回答与收尾回归测试方案

## 基本信息

- 关联议题：#227（需求，P1，v0.3.0）
- 分支：`OntologyAgent/issue-227-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-227-design`
- 设计文档：`docs/design/227-chat-stream-stop.md`（设计提交 `b2b41439`，文件 SHA-256 `dc721c76cd5f95ed3acc5c563b9730c603b237ee3fe3408794fc916dfb711f8a`）
- 测试范围：AC-1 至 AC-3。后端覆盖停止/内部异常/超时保留部分回答并落日志、取消轮补写内存会话与 20 条裁剪、首帧携带会话编号、默认非流式与流式增量及日志一致、未配置密钥/401/429/5xx/超时/不可达经 SSE 的收尾与零泄漏、错误后同会话可继续；前端覆盖组件接线（会话编号在事件分发前保存、停止后忽略后续事件、未配置不禁用输入与发送）；浏览器回归覆盖慢速流式点停止、刷新还原部分回答、继续发送、流式正常/错误收尾、未配置发送。
- 不测范围：不改默认非流式与流式开关约定、模型选择/参数/工具调用逻辑、历史最近条数与 TTL/截断提示（#230）、错误映射既有分类与文案（#233）、聊天日志查看页面（#118）；不重复验证其他页面与审计/计费链路；不测生产部署。
- 测试框架与模拟(Mock)策略：
  - 后端 `aigateway-admin/tests/backend/test_chat_stream_stop.py`：`unittest.IsolatedAsyncioTestCase` + 临时 SQLite 管理库；用 `httpx.MockTransport` 模拟可控上游（非流式 JSON、流式 SSE 分片、401/429/5xx、`ReadTimeout`、`ConnectError`、在分片后抛 `asyncio.CancelledError` 模拟停止中断），直接调用真实 `@router.post("/api/chat")` 生成器并收集 SSE 帧；未配置密钥用空环境变量且断言不创建上游客户端；内部异常用替身 `_ask_model` 输出一段文本后抛 `RuntimeError`。
  - 前端 `aigateway-admin/tests/frontend/chatStreamStop.test.mjs`：`node --test` 源码接线断言，注册进 `aigateway-admin/scripts/check-frontend-pure.mjs`；校验 `AgentPanel.tsx` 的事件回调先保存 `conversation_id`、停止后在分发前忽略后续事件、「已停止」文案保留、未配置时 `!configured` 不再禁用输入与发送并保留未配置徽标/横幅。
  - 浏览器回归 `aigateway-admin/scripts/check-chat-stream.mjs`：沿用 Playwright + `scripts/fake-llm.py` + `login-helper.mjs`，自起临时管理库、流式开启的管理面（`CHAT_LLM_STREAM=1`）与未配置密钥管理面，不访问真实上游、不写持久库；`fake-llm.py` 新增「慢速」「分片」「限流」「未授权」剧本；脚本已登记进 `run-checks.sh`。
  - 历史能力（默认非流式、流式分片、错误映射、超时、未配置、错误后继续、取消后继续、正常轮不重复写历史）当前即可通过，均做临时变异验证并还原，恢复后指纹见失败证据。

## 逐条验收条件（AC）覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | 后端 `test_cancel_keeps_partial_answer_in_log_and_memory`、`test_cancel_redacts_and_truncates_partial_answer_in_log`、`test_first_frame_carries_conversation_id_every_turn`、`test_cancel_writes_history_and_trims_to_max_history`、`test_internal_exception_keeps_emitted_partial_answer`、`test_conversation_continues_after_cancel`、`test_normal_completion_does_not_duplicate_history`；前端 `AC-1 任意事件的会话编号立即保存到内存与本地存储`、`AC-1 停止后在事件分发前忽略后续事件并显示已停止`；浏览器 `check-chat-stream.mjs` 的 `stopShown`、`stopFreezesText`、`cancelLogKeepsPartial`、`refreshRestoresPartial`、`continueAfterCancel` | 自动化后端接口层模拟慢速流式上游中断 + 前端组件接线断言 + 浏览器回归（慢速流式点停止、刷新、续聊） | 见失败证据 1）2）3）：后端取消轮日志 `answer` 为空且内存会话缺该轮、首帧无 `conversation_id`、内部异常 `answer` 为空；前端缺少事件分发前编号保存与停止守卫；浏览器 `cidSaved=false`、`answer=""`、刷新丢部分回答 | 见人工验收步骤 1 |
| AC-2 | 后端 `test_non_stream_default_returns_whole_answer_and_consistent_log`、`test_stream_mode_incremental_and_log_matches_non_stream`、`test_timeout_keeps_emitted_partial_answer_and_fixed_message`；浏览器 `check-chat-stream.mjs` 的 `streamNormal`、`streamErrorsReadable` | 自动化后端接口层分别用默认开关与 `CHAT_LLM_STREAM=1` 模拟正常分片/错误/超时，核对 `text.delta` 拼接、`error` 后 `done`、固定文案与两种模式日志 `answer`/`status` 一致；浏览器流式正常分片与 5xx 收尾 | 历史守卫能力当前通过，变异验证见失败证据 4）；浏览器新脚本整体见失败证据 3） | 见人工验收步骤 2 |
| AC-3 | 后端 `test_unconfigured_key_returns_fixed_error_and_allows_continue`、`test_upstream_errors_over_channel_close_with_fixed_message_and_no_leak`、`test_upstream_unreachable_closes_cleanly_without_leak`；前端 `AC-3 未配置密钥时输入与发送可用且保留未配置提示`；浏览器 `check-chat-stream.mjs` 的 `streamErrorsReadable`、`streamErrorsNoLeak`、`noKeyInputUsable`、`noKeySendAndLog` | 自动化后端接口层逐项模拟未配置密钥、401、429、5xx、不可达（流式与非流式），断言 `error`→`done`、固定中文提示、无密钥/上游原文/堆栈、日志 `status=error` 脱敏且下一请求可受理；前端接线断言未配置禁用的移除；浏览器未配置实例发送与日志核对 | 前端未配置断言失败（`disabled={!configured}` 仍存在）；浏览器 `noKeyInputUsable`、`noKeySendAndLog` 失败（输入框仍禁用、占位符为「对话通道未配置」）；后端错误场景为历史守卫，变异验证见失败证据 4） | 见人工验收步骤 3 |

## 失败证据

工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-227-design`；分支 `OntologyAgent/issue-227-design`；测试方案、失败测试、Mock 与回归脚本在本地提交中，未推送；未改实现、设计或需求正文。

1）后端（实现缺失，预期失败）：在 `aigateway-admin/` 下执行 `.venv/bin/python -m unittest tests.backend.test_chat_stream_stop -v`，13 个用例中 5 个失败、8 个通过：

- `test_cancel_keeps_partial_answer_in_log_and_memory`：`AssertionError: '' != '第一段已经显示出来的内容。第二段马上要' : 日志应保存取消前已输出的部分回答`（第二次取消轮日志 `answer` 为空，内存会话也缺该轮）。
- `test_cancel_redacts_and_truncates_partial_answer_in_log`：`AssertionError: '' is not true : 取消轮日志应保存非空的部分回答`。
- `test_cancel_writes_history_and_trims_to_max_history`：取消轮未补写会话历史，末尾仍是 `第 10 问` / `正常回答`，期望 `最后一问` / 部分回答。
- `test_first_frame_carries_conversation_id_every_turn`：`AssertionError: '回答内容' != ''`（已有会话首帧不是带 `conversation_id` 的空 `text.delta`；新会话首帧也缺编号）。
- `test_internal_exception_keeps_emitted_partial_answer`：`AssertionError: '' != '中断前已经输出的部分回答' : 内部异常也应保留已输出的部分回答`。

2）前端（实现缺失，预期失败）：在 `aigateway-admin/` 下执行 `node --test scripts/check-frontend-pure.mjs`，213 个测试中 210 个通过、3 个新增测试失败：

- `AC-1 任意事件的会话编号立即保存到内存与本地存储`：`conversation_id 必须在事件分发之前统一处理，不能只在 done 分支里保存`。
- `AC-1 停止后在事件分发前忽略后续事件并显示已停止`：`停止后回调须在分发事件前忽略该流后续到达的事件`。
- `AC-3 未配置密钥时输入与发送可用且保留未配置提示`：`未配置密钥时不应禁用输入框与发送按钮`（实现仍含 `disabled={!configured}` 与「对话通道未配置」占位符）。

3）浏览器回归（实现缺失，预期失败）：在 `aigateway-admin/` 下执行 `node scripts/check-chat-stream.mjs`（先 `npm run build` 生成前端产物，脚本自起临时服务，跑完清理），`ok=false`，失败检查 `cancelLogKeepsPartial`、`refreshRestoresPartial`、`noKeyInputUsable`、`noKeySendAndLog`：

- 停止场景：`cidSaved=false`、`conversationId=""`、日志 `status=cancelled`/`error=client_disconnected` 但 `answer=""`；刷新后 `userShown=false`、`partialShown=false`、`restoredCid=false`。
- 未配置场景：`placeholder="对话通道未配置"`、`inputDisabled=true`，无法发送与产生日志。
- 已通过的既有行为：`stopShown`、`stopFreezesText`、`continueAfterCancel`、`streamNormal`、`streamErrorsNoLeak`、`streamErrorsReadable`。

4）历史守卫变异验证（变异后运行对应单测，还原文件并核对 `shasum -a 256` 一致；`server/chat/routes.py` 原始与每次恢复后指纹均为 `38fc47848092fbd726fff4160cc3458e9854714c06e9183c17d9438b95182567`）：

- `_stream_enabled` 恒返回 `True` → `test_non_stream_default_returns_whole_answer_and_consistent_log` 失败：`True is not false : 默认不应向上游要求 stream=true`。
- `_ask_model` 强制 `stream = False` → `test_stream_mode_incremental_and_log_matches_non_stream` 失败：`2 not greater than 2 : 流式分多次增量，非流式整段一次放行`。
- `_error_message(429)` 改为 `model_failed` → `test_upstream_errors_over_channel_close_with_fixed_message_and_no_leak` 失败：`'model_failed' != 'model_rate_limited'`。
- `model_unreachable` 文案去掉检查提示 → `test_upstream_unreachable_closes_cleanly_without_leak` 失败：`'模型不可达' != '模型不可达（检查 CHAT_LLM_BASE_URL 与网络）'`。
- 未配置文案缩短 → `test_unconfigured_key_returns_fixed_error_and_allows_continue` 失败：`'对话通道未配置' != '对话通道未配置：设 CHAT_LLM_API_KEY（或 DEEPSEEK_API_KEY）'`。
- `_reply` 错误分支 `turn["answer"]` 置空 → `test_timeout_keeps_emitted_partial_answer_and_fixed_message` 失败：`'' != '超时前已'`。
- 去掉 `_inflight.discard(cid)` → `test_conversation_continues_after_cancel` 失败（后续请求返回非 200）。
- 正常完成轮重复追加 assistant 历史 → `test_normal_completion_does_not_duplicate_history` 失败：多出一条 `{'role': 'assistant', 'content': '正常回答'}`。

## 人工验收步骤

前提与账号：只在测试环境执行，管理面地址与 slot 编号以运维交付评论为准（`AGW_ADMIN_BASE`/`AGW_GATEWAY_BASE`）；验收账号在启动测试环境的同一工作树根目录运行 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 取得（只用于登录，口令不贴聊天、评论、证据或提交）。可控假上游按运维交付评论给出的接入方式与请求日志位置使用（假模型剧本见 `aigateway-admin/scripts/fake-llm.py` 头部：慢速/分片/失败/限流/未授权；或按交付评论替换为等价可控上游）。`feature-map.md` 当前没有对话面板条目（设计已注明），本议题不引用 FM 编号、不运行 `verify-app`；证据在 `aigateway-admin/.local/verify-app/<run-id>/chat-227/` 下按 AC 建子目录手工留存（截图至少 1280px 宽核对，不提交版本库，口令/Cookie/令牌/模型密钥不进截图与日志）。

1. **AC-1 停止后保留部分回答并标记已停止**（需开启 `CHAT_LLM_STREAM=1` 的管理面与慢速流式假上游）：打开管理面 `/`，登录后打开右侧 Agent 面板（1280px 宽经顶栏开关打开 Sheet），发送触发慢速分片回答的问题，等待面板出现部分文本后点击「停止」。期望：面板显示「已停止」，已显示的部分回答保留且 2 秒内不再追加后续文本；通过浏览器本地存储 `agw.chat.conversation` 取得会话编号，请求 `GET /api/chat/logs?conversation_id=<编号>`，核对本轮 `status=cancelled`、`error=client_disconnected`、`answer` 等于面板已显示的部分回答、`user_message` 为本次提问（长文本/密钥样本按脱敏与 8000 字符截断）；刷新页面后期望用户消息与部分回答仍可见（不额外显示「已停止」标签），再发送一条普通问题期望正常收到回答。保存：停止前、停止后、刷新后的面板截图与日志接口返回 JSON，放 `chat-227/ac-1/`。

2. **AC-2 流式增量、错误收尾与默认整段一致**（需流式开启实例、默认非流式实例与可控假上游）：先在不带 `CHAT_LLM_STREAM` 的默认实例发送普通问题，确认整段返回正常；再在流式实例发送分片问题，观察回答分段逐步出现并正常结束；在流式实例分别发送触发 500、429 与超时的假上游问题（超时若交付环境不便触发，记录环境限制并以自动化结果补充），期望错误/超时停止转圈、先显示人话错误再正常结束，不泄漏上游原文、模型密钥或堆栈。分别查询 `GET /api/chat/logs?conversation_id=<编号>` 核对流式与非流式正常回答的 `answer` 与 `status=ok` 一致，错误/超时日志 `status=error` 且 `error` 为固定错误码与文案；默认非流式行为与既有错误收尾不变。保存：过程与最终面板截图、日志接口返回 JSON，放 `chat-227/ac-2/`。

3. **AC-3 未配置与 401/429/5xx/不可达明确收尾**（需可控假上游可触发 401/429/5xx/连接不可达，以及未配置模型密钥的管理面实例；单一实例无法切换时注明交付环境限制，对应项以自动化结果补充）：在未配置密钥实例登录并打开右侧 Agent 面板，确认「未配置」徽标与顶部说明横幅仍在、输入框与发送按钮可用（占位符为普通提示），发送消息后收到「对话通道未配置：设 CHAT_LLM_API_KEY（或 DEEPSEEK_API_KEY）」并正常结束，再发一条仍可受理。在流式实例逐一触发 401、429、5xx 与不可达，期望每次都先给固定中文错误提示再正常结束、不泄漏密钥/上游原文/堆栈、同一会话可继续发送；`GET /api/chat/logs?conversation_id=<编号>` 核对对应日志 `status=error`、错误码与固定文案、日志不含密钥明文。保存：每次的面板截图、结束状态与日志摘要 JSON，放 `chat-227/ac-3/`。

## 检索证据

- rg | `rg -n "CHAT_LLM_STREAM|_stream_enabled|CancelledError|record_turn" aigateway-admin/server/chat` | 仓库管理面对话实现 | 确认 `routes.py` 默认非流式与 `CHAT_LLM_STREAM=1` 分支、SSE 生成器与 `finally` 落日志位置 | 2026-12-30
- rg | `rg -n "AgentPanel|agw.chat.conversation|已停止|postChat|fetchConversation" aigateway-admin/src aigateway-admin/tests aigateway-admin/scripts`；`rg -n "conversation_id" aigateway-admin/src aigateway-admin/scripts/check-chat.mjs` | 仓库前端与现有测试 | 前端接线点集中在 `AgentPanel.tsx:97-136,324-352` 与 `lib/chat.ts:35-83`，此前无停止/未配置自动化断言 | 2026-12-30
- rg | `rg -n "MockTransport|ASGITransport" aigateway-admin/tests/backend` | 后端测试夹具 | 既有测试用 `httpx.MockTransport` 模拟上游、`ASGITransport` 调接口，本方案沿用 | 2026-12-30
- 读文件 | `aigateway-admin/tests/backend/test_chat_api.py`、`test_chat_logs.py`、`aigateway-admin/scripts/check-chat.mjs`、`fake-llm.py` | 现有对话测试与夹具 | 后端仅覆盖校验/工具/日志还原；浏览器回归只起默认非流式；假模型有分片能力但无慢速/401/429/限流剧本 | 2026-12-30
- 读文件 | `/Users/luofisher/.orca/process-rules/test-plan.md`、`workflow.md`、`feature-map.md`；`docs/conventions/README.md`、`admin-python.md`、`frontend.md`、`clean-code.md` | 流程与工程规范 | 测试方案格式、AC 覆盖检查、前端源码接线断言与后端单测命令沿用仓库现行方式 | 2026-12-30
- 参考实现 | 无；本议题不移植外部参考代码，未读取参考克隆与 `.env` | — | 仅使用仓库现有框架与依赖 | 2026-12-30
