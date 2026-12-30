# 227 对话流式回答、停止保留部分回答与收尾回归

- 关联议题：#227（需求，P1，v0.3.0；被审故事正文 SHA-256 `6f870bf5db1420c19f3333e706ec1dc2cb907490d57a28067dade6f4549f3d4c`）
- 适用规范：[admin-python.md](../conventions/admin-python.md)、[frontend.md](../conventions/frontend.md)、[clean-code.md](../conventions/clean-code.md)
- 预期偏离：无

## 背景与约束

约束按 AC-1 至 AC-3 与「不做什么」：不改默认非流式与现有流式开关的既有约定，不改模型选择、模型参数与工具调用逻辑，不改历史最近条数、有效期(Time to Live, TTL)与截断提示（#230）、错误映射的既有分类、聊天日志查看页面（#118）与其他页面操作；不新增页面侧流式或停止入口，不增加新重试策略或跨实例会话锁；不改库表或做迁移；不把部分回答误记为正常完成。

已有能力（`origin/main` `9fd79c2c`）：对话面板（ChatUI）经 `POST /api/chat` 走服务端发送事件(Server-Sent Events, SSE)（`aigateway-admin/server/chat/routes.py:720-789`）；默认非流式，`CHAT_LLM_STREAM=1` 才流式（`routes.py:91-95`、`:366-477`），流式与非流式共用错误映射（`:356-363`）与超时参数（连接 5 秒、读 60 秒、写 10 秒、池 5 秒，`:387`）；前端的流式解析与停止按钮（`aigateway-admin/src/components/app/AgentPanel.tsx:97-136`、`:340`，`aigateway-admin/src/lib/chat.ts:35-83`）；服务端在取消时记 `status=cancelled`、`error=client_disconnected`（`routes.py:757-760`），`finally` 统一写 `chat_turn_logs`（`:766-783`，`aigateway-admin/server/chat/logs.py:86-135`），刷新或重启后由内存会话或日志还原（`routes.py:209-235`、`:667-690`，`logs.py:263-277`）；日志已有脱敏与 8000 字符截断（`logs.py:20`、`:48-56`）。

缺口：

1. 取消时 `turn["answer"]` 仍是初始空串，`_reply` 只在错误分支与正常完成时赋值（`routes.py:537`、`:632`），停止后已流出的部分回答不落日志；取消轮也没写入内存会话历史，刷新时 `GET /api/chat/conversation/{id}` 先读内存（`routes.py:676-681`），半截回答丢失。
2. 前端只在 `done` 保存会话编号（`AgentPanel.tsx:114-119`）；首次发起的会话在 `done` 之前停止拿不到编号，刷新后无法取回该会话。
3. 未配置密钥时面板禁用输入与发送（`AgentPanel.tsx:328`、`:337`、`:348`），无法在 ChatUI 完成 AC-3 的「发送、收尾、日志状态、可继续发送」。
4. 流式真实路径、停止后 `cancelled` 落库、401/429/超时/不可达经 SSE 的收尾缺端到端回归：后端单测只覆盖校验、工具与日志还原（`aigateway-admin/tests/backend/test_chat_api.py:145-213`），浏览器回归只起默认非流式（`aigateway-admin/scripts/check-chat.mjs:119-139`），假模型有分片能力但未用于停止与错误状态（`aigateway-admin/scripts/fake-llm.py:1-18`）。

## 方案

### 停止后保留已输出部分回答（AC-1）

- 服务端累计已输出文本：`_reply` 在每次发出 `text.delta` 时把文本同步累计到本轮记录的 `answer`（`routes.py:520-523` 与收尾提示出口 `:556`、`:574` 统一走同一累计点），累计的是过完正文工具调用标记(DSML)闸门、已经发到面板的文字，面板显示什么日志就存什么；正常完成仍按既有 `final_text` 口径定稿（`:631-632`），不改变正常与错误轮的回答文本。
- 取消与异常收尾：沿用 `except asyncio.CancelledError` 到 `finally` 落 `record_turn` 的链路（`routes.py:757-760`、`:766-783`）；取消状态保持 `cancelled`、错误保持 `client_disconnected`，`answer` 写已输出部分文本，用户消息、工具调用、诊断照旧落库；上游超时（`:474-475`）与内部异常（`:761-765`）同样保留中断前已输出的部分文本并记 `status=error`。脱敏与 8000 字符截断沿用 `record_turn`（`logs.py:104-108`），不改库表、不改状态取值。
- 会话内存与日志还原一致：取消收尾若 `_reply` 尚未写入会话历史，就把本轮的「用户消息 + 非空部分回答」按正常轮次相同规则补写入 `conversation["messages"]`，裁剪到 `MAX_HISTORY=20` 并更新 `updated_at`；正常完成瞬间断开的（历史已写入）不重复追加。还原函数不改：`conversation_messages` 对任何非空 `answer` 都还原助手消息（`logs.py:275-276`），刷新走内存、管理面重启走日志都看到同一轮。`_inflight` 仍在 `finally` 释放，同会话可继续发下一条，上下文与刷新后一致。
- 前端停止：保留现有 `AbortController` 停止与 `AbortError` 时显示「已停止」（`AgentPanel.tsx:98`、`:126-127`、`:340`），已显示的文本留在当前轮；停止后忽略该流之后到达的事件，确保不再追加文本；「已停止」继续用现有文字加警示样式，不新增颜色、字号或圆角。刷新后该轮按普通历史消息显示用户消息与部分回答，不再额外标「已停止」；取消状态以轮次日志为准（页面展示属 #118）。
- 会话编号提前给出：`POST /api/chat` 每轮第一帧统一发 `text.delta`（空文本）并附加 `conversation_id`（把现在只在 `fresh` 时发送的初始帧 `routes.py:753-754` 推广到所有轮次）；前端收到任一事件的 `conversation_id` 就立即更新内存引用与 `localStorage`（现在只在 `done` 时保存，`AgentPanel.tsx:114-119`），`done` 原有字段与处理不变。停止发生在首帧之前（尚未显示任何文字）时无部分回答可丢，不在 AC-1 场景内。

### 流式与整段输出、日志一致（AC-2）

流式与非流式共用 `_ask_model` 的两条分支、`_reply` 的收尾与同一份日志定稿：`CHAT_LLM_STREAM=1` 时上游分片经正文闸门后按增量发多条 `text.delta`（闸门最多扣住 7 个字符的疑似标记前缀，较长回答仍逐段可见），默认非流式仍一条 `text.delta` 整段返回；正常、上游错误、超时三种情况的最终 `answer` 文本与 `status` 在两种模式下一致，`error` 后 `done` 收尾与固定中文文案不变，不泄漏上游原文与密钥。不改开关默认值、超时值、错误分类与文案（文案归 #233）；本设计只保证两条模式共用同一累计与落库路径并补端到端回归。

### 错误经通道的明确收尾（AC-3）

- 未配置密钥、上游 401/403、429、5xx、连接不可达沿用现有分类与固定中文提示（`routes.py:356-363`、`:374-377`、`:474-477`），每条路径的 SSE 顺序为 `error` 后 `done`，不拼接上游响应体、不出现密钥或堆栈；日志记 `status=error`、固定错误码与脱敏后的错误文本，`answer` 为已输出部分文本（这些场景通常为空），结束后 `_inflight` 释放、面板可继续发送。
- 未配置密钥在 ChatUI 可达：保留「未配置」徽标与顶部说明横幅（`AgentPanel.tsx:223-235`），输入框与发送按钮不再因未配置而禁用（只在 `/api/chat/info` 尚未取回时禁用，`AgentPanel.tsx:328`、`:337`、`:348`），输入提示文案沿用普通文案；发送仍走同一 `POST /api/chat`，由服务端返回 `model_not_configured` 的 `error` 与 `done` 并落一条错误日志，面板显示服务端中文提示后可继续发送。
- 面板收到 `error` 显示服务端文案并保留已输出文本，流结束在 `finally` 复位进行中状态（`AgentPanel.tsx:112-131`），不无限转圈。

### 双线操作设计检查

对话路径：在右侧 ChatUI 输入提问、查看流式或整段回答、点停止或看到错误收尾，全部经既有 `POST /api/chat` 与 `AgentPanel`，本设计不新增入口。

页面路径：**不适用**，同故事双线说明——本故事是对话通道自身的流式输出与停止收尾，管理面页面没有等价的「发送对话/停止回答」入口，其他管理页面不受影响，本设计不改任何页面、不新增页面侧流式或停止入口。

两条线共用同一套登录会话凭证（cookie）、`chat.use` 权限、账号归属过滤（`routes.py:722-737`）、`chat_turn_logs` 写入与脱敏还原（`logs.py`）以及 `GET /api/chat/logs` 查询（#118 页面读同一数据）；不新开写入口、不新增权限动作或审计动作、不另建旁路存储。

### 相邻议题边界

- #233：错误分类与文案、并发 409 与 422 提示、空正文/工具轮次到顶/正文标记收尾、内部异常文案归它；本设计不改这些映射与文案，只复用同一 `text.delta` 累计出口与 `finally` 落库链路，异常与超时保留部分回答与它的收尾兼容。
- #230：裁剪提示、TTL 与过期重置归它；本设计首帧提前携带 `conversation_id`，不改 `done` 的 `reset`/`truncated` 语义，会话历史仍按 `MAX_HISTORY` 裁剪；带过期编号发送时首帧会带服务端新编号，前端以 `done` 的编号与重置标记收敛。
- #118：对话日志页面、筛选、分页与导出归它；本设计不改 `chat_turn_logs` 表、`/api/chat/logs` 响应与脱敏截断，`cancelled` 沿用既有状态值；AC-1 的日志核对在 #118 页面未上线前走现有 `GET /api/chat/logs?conversation_id=...`。

## 取舍

- 半截回答由服务端在发出文本增量时持续累计，并在既有取消/收尾落库链路写入，不由前端停止后再发一次保存请求：前端中止后二次请求不保证可达，还会多一个写入口和重复计数风险；代价是累计必须覆盖全部 `text.delta` 出口，正常完成仍按现有 `final_text` 定稿，保持正常日志文本不变。
- 日志不改字段、状态取值、库表或迁移：部分回答写既有 `answer`，取消状态沿用 `cancelled` 与 `error=client_disconnected`，日志接口与 #118 完全兼容；代价是「是否完整」要靠状态判断，日志里不额外加「未完成」标记。
- 刷新可见靠首帧 `text.delta` 增加 `conversation_id`，而不是新事件、响应头或前端生成编号：复用现有空增量首帧，旧前端忽略空文本与新增字段；代价是每轮多一帧空增量，且旧前端配新后端时首次会话停止刷新仍不保存编号（新前端才受益）。放弃新增 `start` 事件（改动事件序列与文档更大）和响应头（要改前端取数封装）。
- 取消轮同时补写会话内存历史并防重复追加：只落日志不够，刷新读内存接口仍会丢（`routes.py:676-681`）；代价是收尾要判断是否已写入历史。放弃把 `GET /api/chat/conversation/{id}` 改为总是读日志（改动面大且与 #230 冲突）。
- 未配置密钥放开 ChatUI 输入与发送，而不是继续禁用：保证 AC-3 的发送、错误提示、日志状态与继续发送都能在 ChatUI 验证，并与 401 等场景体验一致；代价是未配置时用户仍可发送且每次得到同一提示（横幅与徽标继续提示）。放弃继续禁用（那样无法在 ChatUI 完成 AC-3，也不会产生错误日志）。
- 回归沿用现有后端接口层模拟上游、前端纯逻辑与组件断言、浏览器回归入口，流式另起一轮开启开关的管理面，不新增测试框架；代价是浏览器回归多一个开关组合。

## 对钱、权限、数据结构、对外协议的影响

- 钱：无；对话通道不经过被管理网关，不改计价、计费、额度与用量。
- 权限：不改权限动作、权限矩阵、`chat.use` 校验与账号归属规则；未配置放开只影响已登录且有 `chat.use` 的 ChatUI 输入，不扩大任何数据可见范围。
- 数据结构：不改库表、列、索引、迁移与 `SCHEMA_VERSION`；`chat_turn_logs` 复用 `status`（含既有 `cancelled`）、`answer`、`error` 字段；脱敏与 8000 字符截断不变。
- 对外协议：SSE 事件名与其余字段不变；`POST /api/chat` 每轮首帧 `text.delta` 的 `data` 新增 `conversation_id` 字段（`text` 为空串），`done`/`error`/`a2ui`/`tool.*` 不变；`GET /api/chat/conversation/{id}`、`GET /api/chat/logs`、`GET /api/chat/info` 响应不变；环境变量不变；未配置时可发送属于前端行为变化。兼容性：旧前端忽略首帧空增量与新增字段，停止保存部分回答由服务端生效；新前端在未带该字段的旧后端上退化为只在 `done` 保存编号，行为回到现状；同步更新 `aigateway-admin/README.md` 的对话通道首帧与停止保存说明。

## 回滚

撤回提交并重新部署上一版管理面镜像即可恢复原行为；无库表结构、迁移与存量数据需回滚，已写入的部分回答与 `cancelled` 日志是正常历史数据。前端与后端可分别回退：只回退后端时新前端照常工作，但停止后不再保存部分回答；只回退前端时旧前端忽略首帧新增字段并与新后端兼容。无部署顺序要求。

## 验证映射

| 验收条件 | 验证方式与可观察行为 |
| --- | --- |
| AC-1 | 自动化断言：用可控慢速流式上游在输出若干片段后中断，核对本轮日志为 `status=cancelled`、`error=client_disconnected`、`answer` 等于已发出的片段文本、`user_message` 为用户提问，脱敏与截断仍生效；首帧带 `conversation_id`；会话内存与模拟管理面重启后的日志还原都返回「用户消息 + 部分回答」；同会话再发下一条不被 409 拒绝。界面自动化断言：点停止后面板显示「已停止」、文本不再增长，刷新后仍显示部分回答并可继续发送；日志走现有 `GET /api/chat/logs?conversation_id=...` 核对。人工验收：测试环境用可控慢速流式模型在右侧 Agent 面板提问，回答未结束时点击「停止」，保存停止前后与刷新后的面板截图与日志接口返回，再发下一条确认可继续 |
| AC-2 | 自动化断言：默认开关与 `CHAT_LLM_STREAM=1` 各跑正常多片段、上游错误、超时场景，核对流式收到多条按序拼接的 `text.delta`、非流式一条整段 `text.delta`，错误与超时为 `error` 后 `done` 且文案固定、无密钥与上游原文，两种模式日志的 `answer` 与 `status` 一致，默认模式既有行为不回归。人工验收：测试环境切换流式开关，在右侧 Agent 面板分别发送正常、错误、超时问题，保存回答过程截图、最终状态与日志摘要 |
| AC-3 | 自动化断言：未配置密钥、上游 401、429、5xx、连接不可达逐项触发，核对 SSE 为 `error` 后 `done`、中文提示不含密钥/上游原文/堆栈、日志 `status=error` 且脱敏、下一请求正常受理；未配置时 ChatUI 输入可发送并显示错误后可继续发送。人工验收：测试环境用可控假模型与未配置密钥逐一在右侧 Agent 面板发送，保存面板截图、结束事件与服务端日志摘要，核对无泄漏且可继续使用 |
| 既有行为保持 | 默认非流式整段返回、流式开关约定、工具调用与错误分类、历史 20 条与有效期、表单与图表渲染、日志脱敏、`/api/chat/logs` 与 `/api/chat/conversation` 响应结构按现状回归；其他页面不受影响 |

## 人话讲解

**一句话**：在对话面板点「停止」时，面板上已经显示出来的半截回答会留在那轮日志和会话里，刷新也不会消失；流式/整段输出、停止和各类上游出错的收尾补齐验证，不再靠碰运气。

**打个比方**：模型像一位边想边说的顾问，对话面板是速记员。以前用户喊停，速记员只在本子上写了「被打断」，却没抄下顾问已经说出口的半句话；本子一翻页（刷新）那半句就没了。有的新对话连本子编号都要等顾问说完才记上，一停就找不回来。现在速记员每记一句就同步写进本轮草稿，编号在第一句话之前先写上，停下时把已经说完的半句留在本子里，出错时也照规矩写清原因。

**具体怎么改**：

1. 后端每发一段文字就同步累计到本轮日志的回答字段，取消、超时、内部异常都保留中断前已输出的部分；取消轮同时写回会话记忆，和从日志还原保持一样，刷新和续聊都看得到，状态仍是已取消。
2. 每轮第一帧 SSE 带上会话编号，前端收到就记住，不再等正常结束才保存；点停止后忽略后续事件，保留已显示文本并显示「已停止」。
3. 没配置模型密钥时不再锁死输入框，保留提示横幅；发送后走同一通道收到中文错误提示并落一条错误日志，之后还能继续发送。
4. 补齐流式增量、整段返回、停止、未配置密钥、401、429、5xx、超时与不可达的自动化与人工验证，确认日志与提示不出现密钥或上游原文。

**容易混淆的地方**：

- 刷新后只保证半截回答还在，不会额外显示「已停止」标签；取消状态以该轮日志为准，日志页面归 #118。
- 点停止时如果一句都还没显示，就没有部分回答可保存，不在本故事范围。
- 不改流式开关默认值、错误分类文案与工具调用逻辑；错误文案归 #233，会话裁剪与有效期归 #230，日志页面归 #118。
- 未配置时可发送不等于能对话，每次发送都会得到未配置提示并记错误日志，顶部横幅和「未配置」徽标仍在。

**总结**：停止时保留已显示的部分回答并让刷新可见，流式、整段与各类上游错误都有明确收尾和端到端回归，日志一致且不泄密。

## 检索证据

- gh | `gh issue view 227 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body,comments` | GitHub Issue #227 正文、评论与标签 | 原正文 SHA-256 `6f870bf5db1420c19f3333e706ec1dc2cb907490d57a28067dade6f4549f3d4c` 与 story-review PASS 一致；盘点评论 8208677338 确认 SSE、流式开关、停止按钮、取消状态已有，缺口为停止后部分回答不落日志且刷新丢失、流式/停止/401/429/超时/不可达缺端到端回归；设计文档链接栏为占位 | 2026-12-30
- 读文件 | `aigateway-admin/server/chat/routes.py:57-103`、`:209-235`、`:352-477`、`:500-636`、`:667-789` | 管理面后端对话路由 | 默认非流式与 `CHAT_LLM_STREAM=1` 分支、错误映射与超时参数、`text.delta` 出口、`turn.answer` 仅在错误与正常完成赋值、取消只改状态、`finally` 落库、会话内存优先于日志还原、`fresh` 才发空首帧 | 2026-12-30
- 读文件 | `aigateway-admin/server/chat/logs.py:20-135`、`:263-277`；`aigateway-admin/server/auth/store.py:456-470` | 对话日志落库与还原 | `record_turn` 脱敏与 8000 字符截断、`chat_turn_logs` 无状态约束、`conversation_messages` 对非空 `answer` 或 `ok` 状态还原助手消息 | 2026-12-30
- 读文件 | `aigateway-admin/src/components/app/AgentPanel.tsx:37-136`、`:211-235`、`:324-352`；`aigateway-admin/src/lib/chat.ts:27-83` | 管理面前端对话面板 | 只在 `done` 保存会话编号；`AbortError` 显示「已停止」；未配置时禁用输入与发送；SSE 帧解析与事件分发；无停止后忽略事件、无首帧编号处理 | 2026-12-30
- 读文件 | `aigateway-admin/tests/backend/test_chat_api.py:140-213`；`aigateway-admin/tests/backend/test_chat_logs.py:27-160`；`aigateway-admin/scripts/check-chat.mjs:1-140`、`:1088-1230`；`aigateway-admin/scripts/fake-llm.py:1-18` | 现有对话测试、回归脚本与假模型 | 后端单测覆盖校验、工具、日志脱敏与还原；浏览器回归以默认非流式启动，覆盖 500 文案与日志脱敏；无停止落库、无流式开关跑批、无 401/429/超时/不可达经 SSE 的端到端断言 | 2026-12-30
- rg | `rg -n "CHAT_LLM_STREAM" aigateway-admin scripts docs` | 仓库对话流式开关 | `routes.py:91-95` 默认非流式，README 与自检说明；`scripts/check-chat.mjs` 环境未设该变量 | 2026-12-30
- rg | `rg -n "已停止\|AbortController\|AbortError" aigateway-admin/src aigateway-admin/scripts`（排除 node_modules） | 前端停止实现 | 仅 `AgentPanel.tsx` 一处 `AbortController` 与「已停止」，无停止相关自动化断言 | 2026-12-30
- git | `git log --follow -S "client_disconnected" --oneline -- aigateway-admin/server/chat/routes.py`；`git log --follow -S "已停止" --oneline -- aigateway-admin/src/components/app/AgentPanel.tsx` | 仓库提交历史 | 两项均在初始提交 `52426daa` 引入，无后续行为演进记录 | 2026-12-30
- gh / git | `gh issue view 233`、`gh issue view 230`、`gh issue view 118 --repo OntologyAgent/ai-gateway`；`git show 299b5e04:docs/design/233-chat-error-closing.md`、`dbcee2fb:docs/design/230-chat-session-continue.md`、`origin/OntologyAgent/issue-118-design:docs/design/118-chat-log-viewer.md` | 相邻议题正文与设计分支 | #233 错误收尾/文案/并发/轮次、#230 裁剪/TTL/重置、#118 日志页面/筛选/导出；均不负责停止后部分回答落库，边界可分开 | 2026-12-30
- 读文件 | `docs/conventions/admin-python.md`、`docs/conventions/frontend.md`、`docs/conventions/clean-code.md`、`docs/architecture.md`、`docs/feature-map.md` | 项目规范、架构与功能地图 | 管理面不改旁路写入口、凭据只从环境变量、同步更新测试与回归；前端中文文案、状态不只靠颜色、不新增令牌；日志旁路；功能地图暂无对话面板条目，人工步骤按右侧 Agent 面板写 | 2026-12-30
- 参考实现 | 只读核对主检出 `reference/` 目录存在 `litellm`、`new-api`（未读 `reference/litellm-runtime/.env`） | 本机参考克隆 | 本故事只改管理面对话停止收尾与回归，不移植参考实现代码；未使用商业许可目录；未核对 `cc-switch` | 2026-12-30
- 外部库 | 无新增或升级外部依赖；未联网查询外部文档 | — | 只使用仓库现有 Python FastAPI、httpx 与 React 代码；上游协议依据沿用议题来源 | 2026-12-30
