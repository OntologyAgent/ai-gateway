# #233 对话通道异常、轮次到顶与并发消息收尾测试方案

## 基本信息

- 关联议题：#233（需求，P2，v0.3.0）
- 分支：`OntologyAgent/issue-233-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-233-design`
- 设计文档：`docs/design/233-chat-error-closing.md`（设计提交 `299b5e049e7bff84bffc3ea3031a104b71afc75e`，SHA-256 `2f5eff3b9c33e7546d5b268f8027a931e34cc8ae71d6d95b41131f46358bce61`）
- 测试范围：覆盖 AC-1 至 AC-3。
  - 后端：并发 409 与中文 `message`、不调模型、不写历史、结束后可重试；超长/空消息/非法 JSON/无权限的中文 `message` 与既有长度上限；未配置密钥、401/403、429、5xx、其它状态、非 JSON、超时、不可达与内部异常在流式与非流式下的固定错误码/中文文案、`error`→`done` 唯一结束、零泄露与日志脱敏；错误轮不进模型历史；工具轮次上限（6 轮后第 7 轮不给工具、不执行最后一轮工具调用）；空正文只催一次、再次为空及无工具轮次直接为空时的空正文收尾；DSML 正文标记 V4/V4.1 代解析执行、不可解析时提醒一次、重试成功或最终 `LEAK_NOTE` 收尾、标记不泄漏且流式跨块不泄漏；收尾提示随 `answer` 进入会话历史与对话日志。
  - 前端：`chat.ts` 错误文案映射（优先服务端/事件 `message`，按错误码兜底，未知码统一「对话失败，请稍后重试」，非 JSON 按状态码给中文，网络异常「对话服务不可达，请检查网络后重试」）；SSE 错误事件文案映射；流未收到 `done` 且非停止无错误时显示「连接意外中断，请重新发送」；`postChat` 非 2xx/网络异常抛中文；面板接线与主动停止仍显示「已停止」、结束后可继续发送。
  - 人工验收：在测试环境用可控假上游走真实 `POST /api/chat` SSE 与右侧 Agent 面板（默认非流式与 `CHAT_LLM_STREAM=1` 流式各一轮）。
- 不测范围：不改工具轮次上限(6)、历史保留(20)、默认非流式与流式开关、工具语义、模型接口协议、密钥配置方式、管理面其它页面与对话日志页（#118）；不测停止按钮与半截回答（#227）、会话续聊与历史/过期策略（#230）、跨实例分布式并发锁；不连真实 DeepSeek 上游（只用假上游/传输 Mock）；不测计费、权限动作新增或库表迁移。
- 测试框架与模拟(Mock)策略：
  - `aigateway-admin/tests/backend/test_chat_error_closing.py`：`unittest` + `httpx.MockTransport` 模拟上游传输（按 `CHAT_LLM_STREAM` 返回 JSON 或 SSE，或抛 `ReadTimeout`/`ConnectError`），临时 SQLite 管理/身份/登记/用量库与补丁会话/权限；断言 SSE 事件序列、会话历史与 `chat_turn_logs` 落库脱敏。每条流式相关用例在 `CHAT_LLM_STREAM=0/1` 下各跑一遍。
  - `aigateway-admin/tests/frontend/chatErrorClosing.test.mjs`：`node --test` 纯函数与 `postChat` 行为测试，注册进 `scripts/check-frontend-pure.mjs`；装载 `src/lib/chat.ts` 时把浏览器专用 `import.meta.env` 替换为空对象，用内存 `Response`/`fetch` 模拟接口返回。实现契约：`src/lib/chat.ts` 导出 `chatErrorText(status, body)`、`chatEventErrorText(data)`、`chatStreamEndNotice({ receivedDone, stopped, hasError })`；`postChat` 使用 `chatErrorText` 并把网络异常转成「对话服务不可达，请检查网络后重试」；`AgentPanel.tsx` 使用 `chatEventErrorText` 与 `chatStreamEndNotice`。
  - 历史守卫用例（当前即通过）做临时破坏变异并还原，记录恢复后文件指纹；新增行为用例实现前必须失败。

## 逐条验收条件（AC）覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | 后端 `test_concurrent_second_message_returns_409_without_model_call_and_recovers`、`test_concurrent_second_message_is_rejected_without_model_call`、`test_validation_and_forbidden_errors_include_chinese_message`；前端 `AC-1 前端错误文案优先使用服务端中文 message，并发与超长不显示英文错误码`、`AC-1 前端旧后端无 message 时按错误码兜底翻译并发、超长与校验错误`、`AC-2 postChat 非 2xx 抛出中文说明，网络异常显示对话服务不可达而非英文异常`、`AC-1/AC-2 面板与 postChat 接线：使用中文错误映射、处理流意外结束并保留已停止文案` | 自动化后端单测（`httpx.MockTransport`，并发在途 409 返回中文 `message`、不调用模型、不改历史、结束后重试成功；422 超长/空消息/非法 JSON 与 403 中文 `message`、4000 字边界可用）+ 前端纯函数与 `postChat` 行为测试（服务端/事件 `message` 优先、错误码兜底、不出现英文错误码） | 见失败证据 1）、2）：并发 409 缺 `message`；422 缺 `message`；前端缺导出且 `postChat` 抛 `conversation_busy` | 见人工验收步骤 1（FM-01 登录；ChatUI 无对应功能地图编号） |
| AC-2 | 后端 `test_error_message_texts_match_design`、`test_upstream_http_errors_map_to_chinese_text_and_single_done_in_both_modes`、`test_non_json_timeout_unreachable_and_unconfigured_map_to_chinese_text`、`test_internal_error_hides_exception_details_and_logs_without_leak`、`test_error_turn_does_not_pollute_history_and_can_retry`；前端 `AC-2 前端错误事件映射优先用 message，按错误码兜底翻译且未知码统一为对话失败`、`AC-2 前端非 JSON 错误体按状态码给中文提示，不展示原始文本或 HTTP 码`、`AC-2 前端流未收到结束事件且非停止无错误时显示连接意外中断提示`、`AC-2 postChat 非 2xx 抛出中文说明，网络异常显示对话服务不可达而非英文异常` | 自动化后端单测（流式/非流式下未配置、401/403、429、5xx、其它状态、非 JSON、超时、不可达、内部异常的固定文案与单次 `done`、上游原文/密钥零泄露、错误轮不进历史且可重试、日志脱敏）+ 前端纯函数与 `postChat` 行为测试（错误事件/非 JSON/网络异常/流意外结束/主动停止） | 见失败证据 1）、2）：401/403/5xx/418/非 JSON/不可达/未配置旧文案不符；流式非 JSON 未映射；内部错误带异常类名；前端缺导出与接线 | 见人工验收步骤 2（FM-01 登录；ChatUI 无对应功能地图编号） |
| AC-3 | 后端 `test_tool_round_limit_stops_tools_and_closes_at_max_rounds`、`test_round_limit_note_is_persisted_in_history_and_turn_logs`、`test_empty_body_after_tool_result_reasks_once`、`test_empty_body_twice_or_without_tools_ends_with_empty_note`、`test_dsml_body_markers_v4_and_v41_are_executed_and_never_leak`、`test_unparseable_dsml_retries_once_and_succeeds_with_structured_call`、`test_unparseable_dsml_final_failure_ends_with_leak_note_without_leak`、`test_closing_note_constants_do_not_contain_markup_or_key`；前端流中断提示与面板接线用例（同上） | 自动化后端单测（流式/非流式：7 次请求、前 6 轮带工具、末轮无工具且不执行；空正文首次提醒一次、再次为空或无工具直接为空的 `（模型没有返回内容，请换个说法再试）` 收尾；V4/V4.1 标记代解析、跨块闸门、标记不进入增量/历史/日志；不可解析提醒一次后成功或最终 `LEAK_NOTE`）；历史守卫用例通过变异验证 | 见失败证据 1）、2）、3）：空正文无收尾、收尾提示未进入历史/日志、最终 `LEAK_NOTE` 未入历史；历史守卫变异见 3） | 见人工验收步骤 3（FM-01 登录；ChatUI 无对应功能地图编号） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-233-design`；分支：`OntologyAgent/issue-233-design`；本地提交范围：`299b5e049e7bff84bffc3ea3031a104b71afc75e..HEAD`（只含测试方案、测试与测试注册，未改实现、设计、需求正文或优先级，未推送）。

1）管理面后端新增测试（实现缺失，预期失败）：在 `aigateway-admin/` 下执行 `.venv/bin/python -m unittest tests.backend.test_chat_error_closing -v`，16 个用例共 25 处子用例失败、6 个历史守卫用例通过：

- `test_concurrent_second_message_returns_409_without_model_call_and_recovers`：`None != '上一条消息还在处理中，请稍候再试'`（409 响应缺 `message`）。
- `test_validation_and_forbidden_errors_include_chinese_message`：`None != '请求格式不正确，请刷新页面后重试'`（422 响应缺 `message`）。
- `test_error_message_texts_match_design`：401/403 仍为 `模型拒绝了这个密钥（检查 CHAT_LLM_API_KEY）`，500 为 `模型服务出错了（500），稍后再试`，418 为 `模型返回了 418`。
- `test_upstream_http_errors_map_to_chinese_text_and_single_done_in_both_modes`：流式与非流式下 401/403/500/418 文案与设计不符（同上的旧文案）。
- `test_non_json_timeout_unreachable_and_unconfigured_map_to_chinese_text`：非 JSON 旧文案 `模型返回的不是 JSON`，流式非 JSON 未产生 `error`；不可达文案仍提 `CHAT_LLM_BASE_URL`；未配置文案仍提 `CHAT_LLM_API_KEY`，均与设计固定文案不符。
- `test_internal_error_hides_exception_details_and_logs_without_leak`：`error.message` 为 `服务端出错了（RuntimeError）`，泄露异常类名，期望 `服务端内部出错了，请稍后再试`。
- `test_empty_body_twice_or_without_tools_ends_with_empty_note`：流式/非流式、工具后连续空正文与直接空正文 4 个子用例失败，事件与历史均无「（模型没有返回内容，请换个说法再试）」。
- `test_round_limit_note_is_persisted_in_history_and_turn_logs`：会话历史最后一条回答为空串，未包含「（工具轮次已到上限，先给到这里）」（日志同样缺失）。
- `test_unparseable_dsml_final_failure_ends_with_leak_note_without_leak`：流式/非流式历史回答未包含 `LEAK_NOTE`（`AssertionError: '\n\n（模型把工具调用写成了文本，没能执行；请换个说法再试）' not found in '先看看先看看'`）。

2）管理面前端新增测试（实现缺失，预期失败）：在 `aigateway-admin/` 下执行 `node --test scripts/check-frontend-pure.mjs`，217 个测试中 210 个通过、7 个新增测试全部失败：

- 5 个纯函数用例均报 `src/lib/chat.ts 尚未导出纯函数 chatErrorText` / `chatEventErrorText` / `chatStreamEndNotice`。
- `AC-2 postChat 非 2xx 抛出中文说明，网络异常显示对话服务不可达而非英文异常`：409 时 `error.message` 实际为 `conversation_busy`，期望「上一条消息还在处理中，请稍候再试」。
- `AC-1/AC-2 面板与 postChat 接线…`：`postChat 应使用 chatErrorText 映射非 2xx 文案`，`AgentPanel.tsx` 仍把 `event.data.message` 原样渲染且未处理流意外结束。

3）历史守卫能力与变异验证（基线通过，临时改实现后失败，已还原）：

基线新增通过用例：`test_concurrent_second_message_is_rejected_without_model_call`、`test_dsml_body_markers_v4_and_v41_are_executed_and_never_leak`、`test_tool_round_limit_stops_tools_and_closes_at_max_rounds`、`test_empty_body_after_tool_result_reasks_once`、`test_unparseable_dsml_retries_once_and_succeeds_with_structured_call`、`test_error_turn_does_not_pollute_history_and_can_retry`、`test_closing_note_constants_do_not_contain_markup_or_key`。逐项临时改 `aigateway-admin/server/chat/routes.py`、运行对应单测、还原后核对哈希：

- M1 正文标记代解析：把 `parsed = chat_dsml.parse_dsml_calls(leaked)` 改为 `parsed = None` → `test_dsml_body_markers_v4_and_v41_are_executed_and_never_leak` 失败：`Lists differ: [] != ['list_organizations']`。
- M2 工具轮次上限：把 `allow_tools=round_index < MAX_TOOL_ROUNDS` 改为 `allow_tools=True` → `test_tool_round_limit_stops_tools_and_closes_at_max_rounds` 失败：`True is not false : 最后一轮不应再给工具`。
- M3 空正文只催一次：去掉 `not reasked` 与 `working[-1].get("role") == "tool"` 两个条件 → `test_empty_body_after_tool_result_reasks_once` 失败：`7 != 3`。
- M4 正文标记提醒一次：把 `if leaked and not nudged and round_index + 1 < MAX_TOOL_ROUNDS:` 改为 `if leaked and False and round_index + 1 < MAX_TOOL_ROUNDS:` → `test_unparseable_dsml_retries_once_and_succeeds_with_structured_call` 失败：`1 != 3`。
- M5 并发 409 保护：把 `if cid in _inflight:` 改为 `if False and cid in _inflight:` → `test_concurrent_second_message_is_rejected_without_model_call` 失败：`200 != 409`。
- M6 错误轮不写历史：在 `_reply` 错误分支插入 `conversation["messages"] = history + [{"role": "user", "content": message}]` → `test_error_turn_does_not_pollute_history_and_can_retry` 失败：`Lists differ: [{'role': 'user', 'content': '第一问会失败'}] != []`。

还原后 `git diff` 对实现文件为空，文件指纹（SHA-256，与变异前一致）：`aigateway-admin/server/chat/routes.py` `38fc47848092fbd726fff4160cc3458e9854714c06e9183c17d9438b95182567`；`aigateway-admin/server/chat/dsml.py` `2c597444557b0579f9e307d6f5a5fcbe7e3972270cd7c17a4a2659a932b88e7c`；`aigateway-admin/server/chat/logs.py` `e371e9297c2ec69cbc5f4379bf19d4c48d8fc30be18510d6cd359da8802adf84`；`aigateway-admin/src/lib/chat.ts` `d711c85ad13c24556c5e40033dffb579531a7b13f8306499b9772bc4a7b9fd46`；`aigateway-admin/src/components/app/AgentPanel.tsx` `18db6a0b40cbcf35404a011f8d0af7484de2bf7c2c8d7857ea4e708a64370c12`。

4）既有回归基线：`aigateway-admin/` 下 `.venv/bin/python -m unittest tests.backend.test_chat_api tests.backend.test_chat_logs tests.backend.test_chat_prefills tests.backend.test_chat_tracking tests.backend.test_chat_ops_coverage` 48 个用例通过；`node --test scripts/check-frontend-pure.mjs` 210 个既有测试通过。浏览器回归脚本 `scripts/check-chat.mjs` 依赖本机联调数据与网关二进制，本阶段未改造该脚本；浏览器侧按人工验收步骤在测试环境验证。

## 人工验收步骤

只在测试环境执行（管理面地址、网关地址、slot 编号、镜像、可控假上游接入方式、假上游请求日志位置与验收后恢复步骤，一律以运维交付评论为准，不默认 8790/18081）。验收账号在执行验收的同一检出根目录按 [docs/environments.md](../environments.md)「验收账号」的只读命令 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 取得，经环境变量提供，不贴聊天、评论、截图或提交。管理面功能地图没有 ChatUI 对话面板条目（议题双线说明已写明页面路径不适用），以下操作都在登录后的右侧 Agent 面板（登录对应 `FM-01`，可用 `node aigateway-admin/scripts/verify-app.mjs --feature FM-01` 留登录证据）；`verify-app` 不覆盖 ChatUI，对话证据保存到 `aigateway-admin/.local/verify-app/<run-id>/chat-233/<AC>/`（截图、脱敏后的接口返回/SSE 事件、假上游日志摘要、对话日志接口返回；口令、Cookie、令牌、明文密钥不写入证据，证据不提交版本库）。

**前提**：运维按交付评论把管理面的 `CHAT_LLM_BASE_URL` 指向可控假上游并配置测试用 `CHAT_LLM_API_KEY`；假上游可按消息关键词返回指定状态码、非 JSON 文本、延迟、断流、结构化工具调用、空正文、正文工具标记，并记录每次请求的 `messages` 与是否带 `tools`。默认 `CHAT_LLM_STREAM` 未设（非流式）；流式轮按交付方式以 `CHAT_LLM_STREAM=1` 重启或另行交付后执行。验收后用同一交付评论的恢复步骤还原环境变量与假上游。

1. **AC-1 并发消息与超长消息的人话收尾**
   - 并发：假上游对首条请求延迟 3–5 秒。登录管理面打开右侧 Agent 面板，发送「延迟测试」并确认显示「正在想…」；在另一个管理面标签页（同源共享 `agw.chat.conversation` 会话编号；如会话编号不同，用第二个浏览器窗口打开同一管理面并在首轮完成后先取得同一会话，或直接带同一 `conversation_id` 调 `POST /api/chat`）立即发送第二条消息。期望：第二个 `POST /api/chat` 返回 HTTP 409，JSON 含 `error=conversation_busy` 与 `message=上一条消息还在处理中，请稍候再试`；对话面板显示该中文提示，不出现 `conversation_busy`；假上游日志只收到第一条请求；第一条结束后在同一会话再发消息可正常回复。
   - 超长：在输入框粘贴 4001 字文本发送。期望：HTTP 422，JSON 含 `error=message_too_long` 与 `message=消息太长了（最多 4000 字），请缩短后再发送`；面板显示该中文提示，不出现 `message_too_long` 或 `HTTP 422`，等待状态结束；改为一句正常消息可继续对话。另可用 4000 字确认边界可发送。
   - 通过标准：提示为中文人话、无英文错误码、无模型密钥或上游原文、并发第二条未调模型且不改历史、结束后均可继续对话。证据：两页/接口返回截图或 JSON、假上游日志摘要、`GET /api/chat/conversation/<id>` 返回。

2. **AC-2 上游异常与超时/限流/非 JSON 的明确收尾**
   - 默认非流式逐场景发送消息并观察面板结束状态（期望文案逐字核对）：
     1. 未配置密钥（按交付方式清空 `CHAT_LLM_API_KEY` 与 `DEEPSEEK_API_KEY` 后重启，或用假上游/配置开关模拟）→「对话通道未配置模型密钥（请管理员配置后重启）」；恢复后重发可正常。
     2. 401/403（响应体带测试标记 `upstream-raw-body-secret`）→「模型拒绝了访问（检查模型密钥配置），请稍后再试」。
     3. 429 →「模型那边限流了，稍后再试」。
     4. 500/503 →「模型服务出错了（HTTP 500），稍后再试」（按实际状态码）。
     5. 超时（假上游延迟超过 60 秒或按交付方式模拟读超时）→「模型超时了（60 秒没回完），可以重发」。
     6. 连接失败（假上游停止/端口不可达）→「模型不可达（检查模型地址配置与网络）」。
     7. 非 JSON（假上游 200 返回 `<html>` 文本，非 JSON 也非 SSE）→「模型返回的内容无法解析，稍后再试」。
     8. 流中断：流式响应中途断开且不发 `done` 事件 → 面板显示「连接意外中断，请重新发送」并结束等待；在流式输出中点击「停止」则显示「已停止」。
   - 每个场景核对：面板不再转圈、`POST /api/chat` 返回事件以 `error` 后 `done` 收尾且只有一个 `done`（非 2xx 为 JSON 含 `error` 与 `message`）、页面与 `GET /api/chat/logs` 不含测试密钥、`sk-` 前缀密钥或 `upstream-raw-body-secret`、上游原文，结束后重新发送普通消息成功。证据：每场景面板截图、脱敏的 SSE 事件/接口返回、假上游日志摘要、对话日志返回。
   - 流式轮：以 `CHAT_LLM_STREAM=1` 重跑 2–7（假上游返回 SSE 或非 SSE 非 JSON 文本，并按需在流中返回 SSE `error` 事件），期望文案与收尾与非流式一致。证据同上。
   - 通过标准：所有场景都结束等待并给出中文原因类别与可否重试，流式/非流式一致，零泄露，之后可重新发起对话。

3. **AC-3 工具轮次到顶、空正文与正文标记异常的统一收尾**
   - 轮次到顶：假上游剧本对任意请求都返回结构化工具调用（如 `list_organizations`，含 `id`/`type`/`function.name`/`function.arguments`）。发送消息。期望：面板「查了：list_organizations」共 6 次，共 7 次模型请求，前 6 次带 `tools`、第 7 次不带 `tools` 且其工具调用不执行；随后面板出现「（工具轮次已到上限，先给到这里）」并结束；`GET /api/chat/conversation/<id>` 最后一条 assistant 回答与 `GET /api/chat/logs` 的 `answer` 含该收尾，日志 `status=ok`。
   - 空正文：剧本第 1 次返回工具调用、第 2 次返回空 `content`、收到「请根据已经查到的结果，直接给出结论，不要再调用工具。」后第 3 次仍为空。期望：模型只被提醒一次（假上游日志第 3 次请求只含一条该提醒），面板出现「（模型没有返回内容，请换个说法再试）」并结束，历史与日志包含该收尾；另测无工具轮次直接空正文：只请求模型 1 次、不追加提醒，同样出现该收尾并正常结束。
   - 正文工具标记可解析：分别用 V4 写法 `<｜｜DSML｜｜ calls>` / `<｜｜DSML｜｜ invoke name="list_organizations">` / `parameter` 与 V4.1 写法 `<｜DSML｜ calls>` / `<｜DSML｜ invoke>` / `<｜DSML｜ parameter>`（带前导空格）把工具调用写进正文；流式时把标记切碎跨块。期望：服务端代为执行工具（面板「查了：list_organizations」）、回答正常收尾；面板、历史、`GET /api/chat/logs` 与库内记录均不出现 `DSML` 标记原文。
   - 不可解析标记：剧本正文返回损坏标记（有 `<｜｜DSML｜｜ calls>` 开头但 `invoke` 缺失或畸形）。期望：服务端追加一次提醒「刚才的工具调用没有被识别成工具调用，没有执行。请直接用工具调用来完成，不要把调用写成文本。」；若模型随后重发结构化工具调用则正常执行并回答；若再次损坏或已无带工具轮次，则输出「（模型把工具调用写成了文本，没能执行；请换个说法再试）」并结束，面板/历史/日志不含标记原文与密钥。
   - 流式轮：以 `CHAT_LLM_STREAM=1` 重复轮次、空正文、可解析与不可解析标记四项；期望结果与非流式一致，`text.delta` 增量文本中不出现标记。
   - 清理：验收结束按交付评论恢复假上游与管理面环境变量并重启，清理本次测试会话与临时数据，不删除他人数据。证据：各场景面板截图、假上游请求日志摘要（含发给模型的 `messages` 与 `tools` 有无）、`GET /api/chat/conversation/<id>` 与 `GET /api/chat/logs` 返回。

## 检索证据

- `rg | rg -n "postChat|AgentPanel|REASK|LEAK_NOTE|conversation_busy|message_too_long|DSML" aigateway-admin/tests aigateway-admin/scripts aigateway-admin/src/lib aigateway-admin/src/components/app` | 仓库管理面前后端、测试与脚本 | 现有后端测试仅有 test_chat_api.py（DSML 解析/闸门/路由校验/工具自检），浏览器回归 check-chat.mjs 只覆盖 500 文案、DSML 可解析与提醒成功、空正文催结论；无 409、轮次到顶、最终放弃、401/429/超时/不可达/非 JSON 与流式 DSML 断言；前端无错误码映射与流意外结束处理 | 2026-12-30
- `rg | rg -n "FM-.*对话|ChatUI|Agent 面板|Playground" /Users/luofisher/.orca/process-rules/feature-map.md` | 本机功能地图 | 无 ChatUI 对话面板条目，登录为 FM-01、Playground 为 FM-52；本议题对话操作只能按议题双线说明走人工验收 | 2026-12-30
- 读文件 | `aigateway-admin/server/chat/routes.py`、`aigateway-admin/server/chat/dsml.py`、`aigateway-admin/server/chat/logs.py`、`aigateway-admin/src/lib/chat.ts`、`aigateway-admin/src/components/app/AgentPanel.tsx`、`aigateway-admin/scripts/fake-llm.py`、`aigateway-admin/scripts/check-chat.mjs`、`aigateway-admin/tests/backend/test_chat_api.py` | 仓库 | 对照已审设计与现有实现确认 RED 目标（中文 `message`、固定错误文案、`EMPTY_NOTE`、收尾入历史/日志、前端纯映射与流中断提示）和历史守卫（DSML 代解析与闸门、轮次上限、空正文催一次、提醒重发、并发 409、错误轮不写历史、日志脱敏） | 2026-12-30
- 读文件 | `/Users/luofisher/.orca/process-rules/test-plan.md`、`workflow.md`、`feature-map.md`、`docs/conventions/admin-python.md`、`docs/conventions/frontend.md`、`docs/design/233-chat-error-closing.md` | 本机流程真源、仓库规范与已审设计 | 确认测试方案结构、AC 覆盖表、RED/变异证据、人工步骤、verify-app 与功能地图引用要求，以及设计固定文案与边界 | 2026-12-30
