# 281 身份链不成立必须失败关闭

- 关联议题：#281（需求，P1，v0.4.0；`blocked by #280`）
- 适用规范：[rust.md](../conventions/rust.md)、[clean-code.md](../conventions/clean-code.md)
- 预期偏离：无
- 口径依据：产品总监 2027-01-02 书面确认 [8287184139](https://github.com/OntologyAgent/ai-gateway/issues/281#issuecomment-8287184139)（A–L 逐项，确认清单 [8287147395](https://github.com/OntologyAgent/ai-gateway/issues/281#issuecomment-8287147395)）。按确认范围，唯一产品行为改动是 A（服务账号不得同时带 Agent），其余为补端到端验证与本设计。

## 背景与约束

按 `origin/main` `d16e978c85c20c07078ce8ac5abc3c61ba9010be` 核对：

- 已实现：四个数据面入口共用 `request_ctx::authenticate` → `auth::presented_token` / `verify_virtual_key`（`gateway/src/request_ctx.rs:52`、`gateway/src/auth.rs:99,129`），先鉴权后读请求体，401 不碰上游、不产生用量；`identity/mod.rs:235` 的 `validate_chain` 逐环失败关闭，每次请求实时读身份库、无身份缓存；启动时先装配身份解析器再监听（`gateway/src/main.rs:103,114`），失败退出码 2；认证失败统一 401 + `x-request-id`，身份失败日志（`observe.rs:93`）与拒绝记录（`governance.rs:431`）按请求编号可追溯。
- 缺口：归属组合、团队未挂组织、用户状态边界未定；组织类型非法（`identity/mod.rs:296`）只有枚举解析单测，缺校验分支单测与端到端；对话补全与 Responses 入口、`x-api-key` 出示方式及多类断链（项目停用、组织成员缺失、团队成员停用、用户停用、服务账号无团队、团队/项目/Agent 租户不一致）缺端到端；启动失败只测过缺表；服务账号同时带 `agent_id` 被放行且主体解析为 Agent（`identity/mod.rs:253`），与四类互斥归属及 #280 五类分类矛盾。
- 约束（故事「不做什么」与确认 K）：不改管理面密钥状态展示与判定（另题）；不改可选约束（`expires_at`、`blocked` 等列）启动探测时机；不改治理层读取失败放行；不纳入旧共享静态令牌模式；不改用量记录字段（归 #280）；不改认证失败响应、运维日志、拒绝记录字段与写入、`reason` 取值集合、启动错误文案、库结构、权限、钱。

## 方案

### 一、归属组合判定（AC-2）

唯一产品改动：**服务账号不得同时带 Agent**。`identity/mod.rs:253` 的服务账号形状条件加 `agent_id.is_some()`，返回既有 `ServiceAccountInvalid`（`service_account_invalid`），该校验先于归属行存在性判定；签发校验 `admin_apply/keys.rs:350` 与 `admin_apply/validate.rs:707` 同步拒绝，既有「带用户/无团队」错误文案不变，新增一条 `agent_id` 拒绝原因；对应单测补齐。页面与对话签发共用同一网关校验，不新增分支或旁路。

判定口径（网关链校验与签发校验一致）：

| 组合 / 边界 | 判定 |
| --- | --- |
| 个人 `user_id` + `organization_id` | 通过（用户启用且非停用，是有效组织启用成员） |
| 团队成员 `user_id` + `team_id` + `organization_id` | 通过（另须组织与团队两条成员关系启用） |
| 团队 `team_id`（无 `user_id`、非服务账号），组织取团队所属组织 | 通过 |
| 服务账号 `is_service_account` + `team_id`，无 `user_id`、无 `agent_id`，可带 `project_id` | 通过（团队存在且启用；项目存在、启用、属密钥团队、同租户） |
| 服务账号 + `agent_id` | **拒绝** `ServiceAccountInvalid`；签发校验同步拒绝 |
| 用户 + Agent 同时归属 | 允许；全部被引用主体校验；主体优先级 用户 > Agent > 团队（#268 口径） |
| 团队未挂组织 + 密钥显式 `organization_id` | 允许，有效组织取显式组织（用户按有效组织校验组织成员关系，团队关系仍须启用） |
| 团队已挂组织 + 显式不同组织 | 拒绝 `OrganizationTeamMismatch` |
| 团队未挂组织且无显式组织 | 拒绝 `OrganizationMissing` |
| 项目带 `team_id` 但密钥无 `team_id`，或项目属其他团队 | 拒绝 `ProjectTeamMismatch` |
| 用户状态 `users.status` ∈ {`invited`, `active`, `disabled`} | `enabled=1` 且 `status != 'disabled'` 放行（`invited` 且启用视为可用）；`enabled=0` 或 `status='disabled'` 拒绝 `UserDisabled` |
| 组织类型 | 只接受 `internal` / `external`（大小写敏感）；其他拒绝 `OrganizationKindInvalid` |

为什么拒绝服务账号 + Agent：与 #248 四类互斥归属（个人、团队成员、团队服务账号、Agent）及 #280 确认的五类分类冲突；页面与对话表单不产生该组合；拒绝后页面五类组合与归属列一一对应（用户 + Agent 混合按 B 保留、主体用户优先；用量记录五类归类按 #280 的 `key_type_of` 顺序，本设计不改）。

影响面与恢复：既有 `is_service_account=1` 且 `agent_id` 非空的密钥（只能来自直接写库或旧数据）下一次请求起失败关闭：401、`service_account_invalid`、上游零请求、无用量；不能通过轮换重签，管理员需改为服务账号（仅团队，可带项目）或 Agent 归属后重签。排查：只读查身份库 `SELECT id FROM virtual_keys WHERE is_service_account = 1 AND agent_id IS NOT NULL`（空串按已填处理，同现有判定语义）。

### 二、四入口与凭证出示方式（AC-1~AC-5）

| 入口 | 路径 | 认证失败响应 |
| --- | --- | --- |
| Anthropic Messages | `POST /v1/messages` | 401，Anthropic 信封 `{"type":"error","error":{"type":"authentication_error","message":"invalid gateway token"}}` |
| OpenAI Chat 格式入口 | `POST /v1/chat/completions` | 401，OpenAI 信封 `{"error":{"message":"invalid gateway token","type":"authentication_error","param":null,"code":null}}` |
| OpenAI Responses 接口 | `POST /v1/responses` | 同 OpenAI 信封 |
| 模型列表 | `GET /v1/models` | 401；带 `anthropic-version` 头用 Anthropic 信封，否则 OpenAI 信封 |

- 四入口共用 `request_ctx::authenticate` → `auth::presented_token`；均先鉴权，不读请求体、不发上游、不产生用量记录；401 带 `x-request-id`。
- 凭证出示方式：`Authorization: Bearer <key>`；`x-api-key: <key>`；两者同时出现时 `Authorization` 优先且必须是合法 Bearer（合法 Bearer + 不同 `x-api-key` 放行；畸形 `Authorization` 即使 `x-api-key` 正确也拒绝）；缺失或格式错误（`Basic …`、双空格、尾随空格、空 token、空或带首尾空白 `x-api-key`）→ 401 `malformed_authorization`。
- 既有实现不改；补四入口 × 两种出示方式的端到端。

### 三、断链类别与原因值（AC-1~AC-5，取值集合固定）

判定顺序固定；多环节同时不成立记首个原因。

| AC | 断链类别 | `reason` 值 |
| --- | --- | --- |
| AC-1 | 凭据缺失或格式错误 | `malformed_authorization` |
| AC-1 | 密钥不存在 / 吊销 / 封禁 / 已到期 / 到期时间无法解析 | `unknown_key` / `key_disabled` / `key_blocked` / `key_expired` / `key_expiry_invalid` |
| AC-2 | 无归属主体；服务账号形状不合法（带用户、无团队、带 Agent）；用户/团队/项目/Agent/组织缺失 | `key_owner_missing`；`service_account_invalid`；`user_missing` / `team_missing` / `project_missing` / `agent_missing` / `organization_missing` |
| AC-2 | 项目团队不一致；显式组织与团队组织冲突；组织类型无法识别 | `project_team_mismatch` / `organization_team_mismatch` / `organization_kind_invalid` |
| AC-3 | 用户未启用或停用；组织/团队成员关系缺失或停用；团队/项目/Agent/组织停用 | `user_disabled` / `org_member_missing` / `org_member_disabled` / `team_member_missing` / `team_member_disabled` / `team_disabled` / `project_disabled` / `agent_disabled` / `organization_disabled` |
| AC-4 | 密钥租户与组织、团队、项目、用户、Agent 任一行不一致 | `tenant_mismatch` |
| AC-5 边界 | 解析期身份库不可用 | `store_unavailable` |

AC-3 / AC-5：每次请求实时读库、无身份缓存，修复后下一请求立即通过，无关密钥不受影响。同入口同协议形状下所有认证失败响应逐字相同，不区分不存在/停用/封禁/断链原因；响应头 `x-request-id` = 身份失败日志 `request_id` = 拒绝记录 `request_id`；身份失败日志只含 `request_id`、`reason`；请求观测行 8 字段与 `rejected_requests` 既有字段与写入不改，不新增归属主体或组织字段（`organization_id` 认证失败为 NULL；`key_prefix` 仅 `agw-` 开头 Bearer 前 14 字符加省略号，其余 NULL）；不出现密钥明文、哈希、完整凭证、库路径。

### 四、启动失败关闭（AC-6，不改文案与判定）

| 情形 | 现有处理（退出码 2，stderr 只含配置项名或表名，不监听、不降级） |
| --- | --- |
| 身份库无法读取 | 路径不存在/非 SQLite/无权限/目录 → `GATEWAY_KEYS_SQLITE_PATH cannot be opened as a read-only SQLite database`；能打开但读不出（如 WAL 缺 `-wal`/`-shm` 且目录不可写）→ `... cannot be read by a read-only connection (...)` |
| 内容不完整或不兼容 | 8 张必需表（`virtual_keys`、`organizations`、`users`、`organization_memberships`、`teams`、`team_memberships`、`projects`、`agents`）或任一必需列缺失 → `GATEWAY_KEYS_SQLITE_PATH is missing a required table or column in \`<表名>\`` |
| 类型不受支持 / 配置不完整 | `GATEWAY_KEYS_STORE=redis` → `not implemented in this version`；其他非法值 → `must be one of: sqlite, redis`；`sqlite` 缺或空白路径 → `GATEWAY_KEYS_SQLITE_PATH is required...` |
| 合法身份库 | 正常监听、`/healthz` 200 `ok`、正常处理请求 |

兼容口径：只校验结构；可选列（`virtual_keys` 的 `default_project_id` / `default_application_id` / `default_tool_id` / `expires_at` / `allowed_models` / `blocked`，及 `teams.models` / `projects.models` / `organizations.models`）缺失不拒启，按对应约束不存在处理；空库不算启动失败（全部 `unknown_key`）；启动后新增的可选列重启后才识别。

### 五、与 #280 的接口边界（L，同批交叉检查）

- #280 负责成功请求用量记录的身份字段与迁移（已确认：新增 `key_type`、`key_project_id`，用量库 v10；`key_type` 五类按 `key_type_of` 顺序，含用户 + Agent 等非页面组合按同顺序归类）；#281 负责链校验、拒绝、恢复与启动失败关闭。
- 两边共用同一身份解析结果；#281 不改 `usage_events`、`usage_daily` 与用量上报字段；#280 不得放松或绕过链校验。
- #280 若为区分服务账号在 `ResolvedKey` / `VirtualKey` 增加字段（如 `is_service_account`）归 #280 声明，链校验规则以本设计为唯一生效口径；A 拒绝的服务账号 + Agent 组合已纳入 #280 C-5 前提，两边无冲突。

## 取舍

- 只收紧「服务账号 + Agent」，其余混合形态维持 #268 口径：改动最小，兼容迁移与既有密钥，又消除服务账号与 Agent 的类别矛盾；不禁「用户 + Agent」，避免破坏 #268 已审口径与迁移数据。
- 用户状态维持 `enabled=1 && status != 'disabled'`：与 AC-3「未启用或停用」一致，也与现有网关、签发校验、管理面状态判定一致；只有 `active` 才通过会与管理面展示口径冲突。
- 拒绝记录不新增归属主体或组织字段：按故事「不做什么」与确认 G，不改对外记录契约；运维按请求编号 + 原因即可定位。
- 管理面状态一致性、可选约束重启后生效、治理层失败放行不并入：已列在故事「不做什么」与确认 K，避免范围扩大。

## 对钱、权限、数据结构、对外协议的影响

- 钱：无。不改计价、计费、配额与用量汇总；被拒请求本就不产生用量记录。
- 权限：无新增或修改权限动作、角色、矩阵；数据面仅收紧服务账号 + Agent 的接受面（失败关闭）。
- 数据结构：无库表、列、索引或迁移变化，身份库仍为 keys v14（用量库 v10 迁移归 #280）；无新依赖。
- 对外协议：不改 HTTP 路径、状态码、错误信封与消息、响应头、环境变量、启动错误文案、日志字段、`rejected_requests` 字段与写入、`reason` 取值集合；签发校验仅新增一条针对 `agent_id` 的拒绝原因（既有错误文案不变）；不新增外部接口。

## 回滚

- 撤掉归属组合收紧的提交即可恢复旧行为（`identity/mod.rs`、`admin_apply/keys.rs`、`admin_apply/validate.rs` 的判定及对应单测）；无库结构变化，无需数据迁移或数据回滚。
- 回滚后，既有「服务账号 + Agent」密钥重新放行并按 Agent 解析；已被收紧拒绝的密钥恢复可用，回滚说明需写明此口径回退。
- 测试与设计文档改动回滚无运行影响。

## 双线操作设计检查

不适用新增页面或对话线：本议题是数据面鉴权、启动失败关闭与既有签发校验收紧，没有新增管理面操作、表单或路由。页面签发与对话 `key_create` 共用同一网关校验（`admin_apply`），A 上两线同时拒绝「服务账号 + Agent」并返回同一校验原因，无旁路；不改页面与对话字段、权限、审计。

## 验证映射

验证方式与测试名由测试工程师在 `docs/test/281-<短名>.md` 确定；下表只写落点、场景与判定。

| AC | 设计落点 | 验证方式 |
| --- | --- | --- |
| AC-1 密钥不可用或不存在拒绝、上游零请求 | `request_ctx.rs` / `auth.rs` 四入口共用鉴权；`identity/mod.rs` 密钥状态判定 | 四入口（模型列表两种协议头）× `Authorization: Bearer` 与 `x-api-key`：吊销、封禁、已到期、到期不可解析、不存在、缺凭据与畸形凭证；逐例核对 401、统一信封、上游零请求、无用量；健康对照到达上游；响应、日志与拒绝记录不含明文、哈希、完整凭证 |
| AC-2 归属链缺失或不合法拒绝、上游零请求 | `identity/mod.rs` `validate_chain`；A 改动与签发校验（`admin_apply/keys.rs`、`validate.rs`） | 三推理入口逐类断链（无归属、用户/团队/项目/Agent/组织缺失、项目团队不一致、组织团队冲突、组织类型非法、服务账号带用户/无团队/带 Agent）；核对 401、零上游、无用量、原因值正确；服务账号 + Agent 网关 401 `service_account_invalid` 且签发预览与应用均被拒；合法服务账号 + 项目通过；对照密钥正常 |
| AC-3 停用或成员关系异常拒绝、恢复免重载 | `identity/mod.rs` 停用与成员关系判定；每请求实时读库 | 三推理入口逐项停用/缺失（用户未启用、用户停用、组织成员缺失/停用、团队成员缺失/停用、团队/项目/Agent/组织停用、Agent 隔离）；恢复后不重载立即再请求到达上游；无关密钥正常 |
| AC-4 租户不一致拒绝、上游零请求 | `identity/mod.rs` 逐行租户校验 | 三推理入口分别构造密钥租户与组织、团队、项目、用户、Agent 不一致；核对 401、零上游、无用量、`tenant_mismatch`；租户一致对照到达上游 |
| AC-5 统一不泄露、按请求编号追溯、无用量 | `observe.rs` 身份失败日志、`governance.rs` 拒绝记录、四入口 401 响应头 | 多种断链原因与缺失凭证分别请求四入口；同入口响应体逐字一致且 401；响应头 `x-request-id` 对上身份失败日志与拒绝记录并带原因；无用量、零上游、无敏感信息；修复原因后下一请求恢复 |
| AC-6 启动期失败关闭 | `main.rs` 装配、`store_sqlite.rs` 启动探测、`config.rs` | 逐类启动样本（打不开、读不出、缺必需表、缺必需列、`redis`、非法存储类型、`sqlite` 缺路径、合法库）；核对非零退出（2）、stderr 含变量名或表名且不含库路径与密钥、不监听、`/healthz` 不可用、合法库可启动处理请求；缺可选列的旧库可启动 |

人工验收路径：本议题无管理面页面；在测试环境或本机按测试方案启动网关（可配可控假上游），用 `curl` 分别向 `/v1/messages`、`/v1/chat/completions`、`/v1/responses`、`/v1/models` 出示各类密钥与 `x-api-key` 头发起请求，核对响应状态与信封、上游计数、用量库无新记录，并按响应头 `x-request-id` 查网关日志与拒绝记录；恢复环节在管理面重新启用对应对象后不重载再请求；启动类逐类直接启动网关二进制，记录退出码与标准错误。具体命令、样本与证据路径由测试方案给出。

## 人话讲解

**一句话**：只要一把密钥的身份链有任何一环不成立，网关就一律拒绝、不发上游、不留用量；这次把归属组合说清楚，并让「服务账号带 Agent」这种自相矛盾的组合被拒绝，补齐各入口的验证。

**打个比方**：密钥像一张门禁卡，卡上写着「属于谁、哪个团队、哪个组织」。校验员按卡片一个一个环节核对：人还在不在、团队和成员关系有没有停用、组织类型认不认得、租户对不对。以前有一张卡同时写了「服务账号」和「Agent」两个身份，校验员还是让它进了；现在这种自相矛盾的卡直接拦下。其他环节照旧逐一核对，放行前一定把整条链走完。

**具体怎么改**：

1. 服务账号只能归团队（可带项目），不能同时写 Agent；网关在认证时拒绝（原因 `service_account_invalid`），管理面签发（页面和对话共用同一校验）在预览与应用时也拒绝。
2. 已有「服务账号 + Agent」的旧密钥从此失败关闭，需管理员按服务账号或 Agent 重新签发。
3. 其余判定维持不变并写清：用户 + Agent 混合允许且主体按用户优先；团队未挂组织时密钥可显式指定组织；用户状态 `enabled=1` 且非 `disabled` 视为可用。
4. 不动拒绝响应、日志与拒绝记录字段、启动报错文案、库结构、权限与用量记录。

**容易混淆的地方**：

- **不是改管理面密钥状态页面**：管理面显示状态与网关判定仍可能不一致，属另一议题。
- **不是让旧共享静态令牌部署也做身份校验**：未声明密钥库的旧部署不在本议题。
- **不是改可选约束生效时机**：`expires_at`、`blocked` 等列启动后才新增的仍需重启识别。
- **拒绝记录仍不含归属主体或组织**：按请求编号和原因即可追溯，不新增字段。

**总结**：身份链不成立一律失败关闭并已可验证；新增拒绝「服务账号 + Agent」，其余口径与对外契约不变。

## 检索证据

- `gh | gh issue view 281 --repo OntologyAgent/ai-gateway --json title,body,labels,comments` | GitHub Issue #281 | 故事正文规范化 SHA-256 `fc5002e8…`；盘点 8286590070；story-review PASS 8286878987；确认清单 8287147395；产品总监确认 A–L 8287184139 | 2027-01-02
- `gh | gh issue view 280 --repo OntologyAgent/ai-gateway --json title,body,labels,comments` | GitHub Issue #280 | 用量身份字段归 #280；范围确认 8286806740；#280 设计确认清单 8287203937 与确认 8287252818：`key_type` 五类按 `key_type_of` 顺序、用量库 v10、C-5 组合收口归 #281 | 2027-01-02
- `gh | gh issue view 248 / 268 / 144 / 141 / 137 / 99` | GitHub Issues | 四类互斥归属与签发规则（#248/#144）、混合归属用户优先口径（#268）、成员级联与到期规则已合并主线 | 2027-01-02
- `rg | rg -n "validate_chain|presented_token|verify_virtual_key|authenticate" gateway/src` | 仓库 `gateway/src` | 四入口共用 `request_ctx::authenticate`（`request_ctx.rs:52`）；凭证解析 `auth.rs:99,129`；链校验 `identity/mod.rs:235-405` | 2027-01-02
- `rg | rg -n "is_service_account\|ServiceAccountInvalid" gateway/src/identity gateway/src/admin_apply` | 仓库 `gateway/src` | 网关仅校验 user_id/team_id 形状（`identity/mod.rs:253`）；签发校验 `admin_apply/keys.rs:350` 与 `admin_apply/validate.rs:707` 均未拒绝 agent_id | 2027-01-02
- `rg | rg -n "SqliteStartupError\|REQUIRED_QUERIES\|OPTIONAL_KEY_COLUMNS\|probe_optional_columns\|GATEWAY_KEYS_STORE" gateway/src` | 仓库 `gateway/src` | 启动错误文案与必需/可选列清单（`store_sqlite.rs:26,53,136,195,230,487`）；`main.rs:103,114` 先开解析器再监听；`config.rs:439-455` 存储类型解析 | 2027-01-02
- `rg | rg -n "emit_identity_failure\|record_rejection\|rejected_requests\|masked_bearer_prefix" gateway/src` | 仓库 `gateway/src` | 身份失败日志 `observe.rs:93`；拒绝记录 `governance.rs:431` 与 `usage/sink.rs` 的 `rejected_requests` 表 | 2027-01-02
- `rg | rg -n "validate_chain_rejects_each_broken_link\|validate_chain_checks_tenant_across_every_row\|lite_model_broken_ownership" gateway/src/identity/mod.rs gateway/tests/identity.rs` | 仓库 `gateway/` | 单测覆盖多数断链分支、组织类型非法无校验单测；端到端断链只用 `/v1/messages` + Bearer | 2027-01-02
- `rg | rg -n "x-api-key\|presented_token" gateway/tests/auth.rs gateway/tests/identity.rs` | 仓库 `gateway/tests` | `x-api-key` 仅在静态令牌模式测试；虚拟密钥模式断链端到端未覆盖 `x-api-key` | 2027-01-02
- `rg | rg -n "key_type_of\|KEY_STATUSES\|_new_model_key_status" aigateway-admin/server/usage/key_query.py aigateway-admin/server/core/key_status.py` | 仓库管理面后端 | 归属分类顺序（服务账号 → Agent → 纯团队 → 团队成员 → 个人）；管理面状态判定不校租户一致与组织类型（已知不一致，另题） | 2027-01-02
- `rg | rg -n "服务账号密钥必须指定" gateway/src/admin_apply/tests/key_ownership_tests.rs` | 仓库测试 | 既有测试断言旧文案，新增 `agent_id` 拒绝用独立原因可保持旧断言 | 2027-01-02
- `git | git log --oneline -5 origin/main；git diff HEAD origin/main -- gateway/src/identity gateway/src/auth.rs gateway/src/request_ctx.rs` | 仓库 git 历史 | `origin/main` `d16e978c`；身份链、鉴权与四入口代码与盘点基线一致 | 2027-01-02
- 参考实现未核对：本议题沿用仓库既有身份模型与 #248/#268 已审口径，不移植第三方实现，LiteLLM / new-api / cc-switch 仅作机制背景，未据此新增规则 | 2027-01-02

## 设计补充（2027-01-02 COO 新规）：可见行内跨范围归属标识展示口径

- 依据：COO 2027-01-02 `design.md` 同类接口/字段清单新规（#143 D-3 同根因）。本补充不扩大 #281 范围，不改产品总监确认 A–L 与唯一产品行为改动 A（服务账号不得同时带 Agent），不改权限、库结构、计价/配额与对外协议；只一次列全本议题涉及的各输出面是否出现跨范围归属/来源标识。

### 适用性结论：不适用（无新增或改动的管理面可读列表/详情/内嵌行）

本议题只做数据面身份链失败关闭（认证拒绝）与既有签发校验收紧，不新增或改动任何管理面列表、目录、详情、内嵌计数/内嵌密钥或统计口径，也不做可见性裁剪，没有按角色查看的「行」，因此不存在「可见行内跨范围归属标识（如 `team_id`/`project_id`/`owner` 等展示字段）」的新增或变化。逐输出面核对如下：

| #281 涉及输出面 | 是否含归属/来源标识 | 展示口径 |
| --- | --- | --- |
| 四入口认证失败响应（`POST /v1/messages`、`POST /v1/chat/completions`、`POST /v1/responses`、`GET /v1/models`） | 否 | 统一 401 信封与消息 `invalid gateway token`，同入口同协议逐字一致；不含任何归属主体、组织、团队、项目、Agent 标识或断链原因（确认 F 不改） |
| 身份失败运维日志（`identity rejected`） | 否 | 仅 `request_id`、`reason`（27 个固定取值，不新增不改名，确认 H）；不新增归属主体或组织字段（确认 G） |
| 请求观测行与 `rejected_requests` 拒绝记录 | 既有字段不改；认证失败 `organization_id` 为 NULL；`key_prefix` 仅 `agw-` 开头 Bearer 取前 14 字符加省略号，其余 NULL | `path`/`status_code`/`reason`/`detail` 沿用既有写入，不新增归属主体或组织字段（确认 G） |
| 管理面/对话签发预览与应用（`admin apply --plan` / `admin apply` / 对话 `key_create` 共享校验） | 报告与错误信息不新增归属或跨范围标识字段 | 服务账号 + Agent 预览与应用拒绝（exit 2、错误点名 `agent_id`/Agent、零落库、无明文）；合法服务账号 + 项目预览放行；表单/对话不本地拒绝、不吞字段、不改写；管理面密钥列表/详情展示口径不在本议题（确认 K） |
| 启动失败输出 | 否 | 退出码 2，stderr 仅配置项名或表名，不含库路径、密钥或文件内容（确认 I 不改） |

### 统一口径与验证映射

- 本议题无受限角色可见范围裁剪场景；若后续议题新增管理面可读行（密钥/归属展示等），按 #143 可见范围与归属标识脱敏助手（`key_row_visible`、`display_project_ids` / `can_see_project_display`、`attribution_maps` / `mask_key_attribution`）统一处理，本议题不另写第二套口径。
- 验证：AC-1~AC-5 自动化用例逐请求断言统一 401 响应体逐字一致、日志与拒绝记录仅含既有字段、`organization_id` 为 NULL、`key_prefix` 规则与无明文/哈希/完整凭证；AC-2 签发用例断言拒绝报告不含明文、零落库；AC-6 断言启动 stderr 不含路径与敏感信息。对应 `docs/test/281-身份链不成立必须失败关闭.md` 的 AC 覆盖与同类接口/字段一次列全表，不新增测试名。
