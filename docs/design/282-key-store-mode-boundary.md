# 282 未知 key 与既有部署都不回退

- 关联议题：#282（需求，P1，v0.4.0）
- 适用规范：[rust.md](../conventions/rust.md)、[clean-code.md](../conventions/clean-code.md)
- 预期偏离：无
- 口径依据：产品总监 2027-01-02 书面确认 A–H https://github.com/OntologyAgent/ai-gateway/issues/282#issuecomment-8297017093 （设计确认清单 8296824278）；故事 story-review PASS 8296512691（正文规范化 SHA-256 `d90c8a21b7f1db770e206834e340efe47c8a101d9edc1628996c8269d829aa2b`）；#280 旧部署口径 https://github.com/OntologyAgent/ai-gateway/issues/280#issuecomment-8286806740 ；#281 失败关闭与原因词表 https://github.com/OntologyAgent/ai-gateway/issues/281#issuecomment-8287184139 。

## 背景与约束

按 `origin/main` `ea8828774f25fcc51a14451f10c8c617ebef287b`（核对日期 2027-01-02）核对：

- 已实现：配置层只有存储类型变量未设置才得到 `None`（未声明密钥库，静态令牌模式）；显式空/空白/不受支持取值/未实现存储/缺或空白路径均在启动时失败退出 2；只填密钥库路径不设类型不读取、不生效（`gateway/src/config.rs:78,439-457`；`gateway/src/main.rs:84-120`）。声明 `sqlite` 才装配身份解析器；鉴权唯一分支在 `request_ctx::authenticate`：有解析器只走虚拟密钥校验，无解析器只走共享静态令牌常量时间比较，无回退（`gateway/src/request_ctx.rs:52-74`；`gateway/src/auth.rs:99-140`）。四个数据面入口（`POST /v1/messages`、`POST /v1/chat/completions`、`POST /v1/responses`、`GET /v1/models`）共用该段鉴权，均先鉴权再读请求体，401 不触上游、不产生用量（`gateway/src/messages.rs:44-89`、`gateway/src/chat/mod.rs:68-110`、`gateway/src/responses/mod.rs:68-110`、`gateway/src/models.rs:159-205`；路由 `gateway/src/main.rs:338-341`）。静态模式 `usage=None`，零 `UsageFact`（`gateway/src/request_ctx.rs:82-100`）；身份失败日志只含 `request_id`、`reason`（`gateway/src/observe.rs:93-95`）；拒绝记录字段与脱敏前缀规则不变（`gateway/src/governance.rs:402-417,436`）。
- 缺口：端到端验证缺——声明密钥库后共享静态令牌在四入口 × 两种出示方式被拒（含空库）且与未知密钥逐字一致、未声明时库密钥形状凭证与缺失/畸形凭证被拒、只填路径对照、静态模式零用量与观测行保留的跨入口覆盖、显式空/空白存储类型的启动失败黑盒覆盖。本设计只补验证与配置边界单测，不改运行时行为。
- 约束（故事「不做什么」与确认 E/H）：不改配置项名称、取值、形状与必填/互斥校验（#286）；不改启动失败原因归类与文案（#309）、不补 WAL 证明（#308）、不改启动即失败时机（#283）、不改链校验规则（#281）、不改用量记录字段与归属（#280）；不改管理面独立鉴权与管理令牌、健康检查匿名口径；不改 HTTP 路径、状态码、错误信封、响应头、日志与拒绝记录字段；不新增存储适配器（#285）。

## 方案

### 一、模式判定与配置声明口径（AC-1、AC-4）

| 配置情形 | 判定 | 结果 |
| --- | --- | --- |
| `GATEWAY_KEYS_STORE` 未设置（变量不存在） | 未声明密钥库 | 静态令牌模式；`GATEWAY_KEYS_SQLITE_PATH` 即使设置（含不存在路径）也不读取、不生效 |
| 显式空串、仅空白（空格/制表符） | 非法取值 | 启动失败，退出码 2，stderr `GATEWAY_KEYS_STORE must be one of: sqlite, redis` |
| 非空不受支持取值（如 `mysql`、`SQLITE`） | 非法取值 | 同上，不回显输入值 |
| `sqlite` 缺或空白 `GATEWAY_KEYS_SQLITE_PATH` | 配置不完整 | 启动失败，退出码 2，stderr `GATEWAY_KEYS_SQLITE_PATH is required but not set` / `... required to be a non-empty value` |
| `redis` | 未实现接缝 | 启动失败，退出码 2，stderr `GATEWAY_KEYS_STORE=redis is not implemented in this version` |
| `sqlite` + 合法路径（库可读、必需表列齐全） | 声明密钥库 | 启动并只走虚拟密钥校验；库打不开、缺表、读不出仍启动失败（现状；归类与文案归 #309） |

判定细化（确认 A）：只有变量不存在才算「未设置」；设置后去首尾空白，再精确匹配小写 `sqlite`/`redis`，大小写敏感（` sqlite ` 按现行接受，trim 后为空判非法取值）；路径配置 `GATEWAY_KEYS_SQLITE_PATH` 只去首尾空白，是否可读由启动装配点判断（#283）。`GATEWAY_TOKEN`、`DEEPSEEK_API_KEY` 两模式仍必填；声明密钥库后 `GATEWAY_TOKEN` 不参与鉴权，但不取消必填。不改配置项名称、取值、形状与必填/互斥校验（#286）。

### 二、四入口与两种凭证出示方式（AC-1~AC-3，同类接口一次列全）

| 入口 | 路径 | 认证失败对外响应 | 覆盖 AC |
| --- | --- | --- | --- |
| Anthropic Messages | `POST /v1/messages` | 401，`{"type":"error","error":{"type":"authentication_error","message":"invalid gateway token"}}`，响应头 `x-request-id` | AC-1~AC-3 |
| OpenAI Chat 格式入口 | `POST /v1/chat/completions` | 401，`{"error":{"message":"invalid gateway token","type":"authentication_error","param":null,"code":null}}`，响应头 `x-request-id` | AC-1~AC-3 |
| OpenAI Responses 接口 | `POST /v1/responses` | 同 OpenAI Chat 信封，响应头 `x-request-id` | AC-1~AC-3 |
| 模型列表 | `GET /v1/models` | 401；带 `anthropic-version` 头用 Anthropic 信封，否则 OpenAI 信封；响应头 `x-request-id` | AC-1~AC-3 |

- 两模式共用 `presented_token`：`Authorization: Bearer <key>`（scheme 大小写不敏感、恰好一个空格、无尾随空格、token 非空）与 `x-api-key: <key>`（非空、首尾无空白）。两者同时出现时 `Authorization` 优先且必须合法，`x-api-key` 被忽略；缺失或畸形（`Basic …`、双空格、尾随空格、空 token、空或带空白 `x-api-key`）→ 401；已给出畸形 `Authorization` 时不回退 `x-api-key`，即 AC-3「不会改用另一种凭证出示方式重试」（确认 B）。
- 四入口均先鉴权后读请求体：401 不解析请求体、不触上游、不产生用量记录。响应形状、文案、状态码、响应头不改。

### 三、两种模式的判定口径（AC-1~AC-3）

| 场景 | 模式 | 判定 | 对外响应 | 运维记录 `reason` | 上游与用量 |
| --- | --- | --- | --- | --- | --- |
| 正确共享静态令牌 | 未声明 | 通过 | 200（三推理入口转发上游；模型列表返回列表） | 无拒绝记录 | 推理入口触上游；零用量事件 |
| 错误令牌、缺失/畸形凭证、库密钥形状凭证（如 `agw-<租户编号>-<64 位十六进制>`） | 未声明 | 拒绝 | 401 统一信封；同入口所有认证失败逐字相同 | `invalid_static_token`（缺失/畸形同值），不发身份失败日志 | 零上游、零用量 |
| 库内有效密钥 | 声明 | 通过 | 200 | — | 正常处理与用量 |
| 共享静态令牌（与库内任何密钥明文不同） | 声明 | 按普通候选密钥查库 → 不存在 → 拒绝 | 401；同入口与未知密钥逐字相同 | `unknown_key`（身份失败日志 + 拒绝记录） | 零上游、零用量、不读请求体 |
| 必需表齐全的空库 / 未知密钥 / 伪造库密钥形状密钥 | 声明 | 拒绝 | 同上 | `unknown_key` | 同上 |
| 停用、到期、封禁、断链等无效密钥 | 声明 | 拒绝（#281 规则不变） | 同上 | 各自既有值（#281 词表） | 同上 |
| 缺失/畸形凭证 | 声明 | 拒绝 | 同上 | `malformed_authorization` | 同上 |

声明模式没有「共享静态令牌特判」分支，也没有回退静态令牌的路径；共享静态令牌按普通候选密钥处理，因此与未知密钥在对外响应、日志与拒绝记录上不可区分（确认 C）。不新增、不改名 `reason` 取值（沿用 #281 固定词表）。

### 四、用量与可观测记录字段（AC-1~AC-3，同类字段一次列全）

| 记录 | 字段（不改） | 未声明（静态）模式 | 声明模式 |
| --- | --- | --- | --- |
| 用量事件 `usage_events` / `UsageFact` | #280 已确认字段与写入 | 成功、失败、模型列表均零条 | 拒绝零条；有效密钥正常 |
| 请求观测行 | `request_id`、`path`（不含查询串）、`stream`、`status`、`upstream_ms`、`total_ms`、`first_byte_ms`、`outcome` | 每次请求一条（成功与 401） | 同左 |
| 身份失败日志 | `request_id`、`reason` | 不发 | 每次身份失败一条 |
| 拒绝记录 `rejected_requests` | `request_id`、`path`、`status_code`、`reason`、`detail`、`key_prefix`、`source_ip`、`client_id`、`organization_id`、`ts` | 401 写一行，`reason=invalid_static_token` | 401 写一行，`reason` 按第三节表 |

`key_prefix` 仍只对 `agw-` 开头 Bearer 保留前 14 字符加省略号，其它为 NULL；认证失败 `organization_id` 为 NULL；响应头 `x-request-id` = 身份失败日志 `request_id` = 拒绝记录 `request_id`。静态模式不产生用量事件、保留观测行（沿用 #280 确认 8286806740；确认 D）。响应、日志与记录不含密钥明文、哈希或完整凭证。

### 五、启动失败输出与边界（AC-4）

只验配置校验类与未实现存储：退出码 2，stderr 只含配置项名、支持取值或未实现说明（`GATEWAY_KEYS_STORE must be one of: sqlite, redis`、`GATEWAY_KEYS_SQLITE_PATH is required but not set` / `... required to be a non-empty value`、`GATEWAY_KEYS_STORE=redis is not implemented in this version`），不含路径、连接串或密钥材料。库读失败、缺表、读不出的归类与文案归 #309，不重复细化；不改启动时机（#283）、不补 WAL 证明（#308）、不新增错误码或结构化字段（确认 E）。启动摘要日志不加鉴权模式字段，生效模式以请求行为判定（确认 F）。不新增「共享静态令牌不得等于库内密钥」启动校验，按故事前提（同值已排除）验收，后续要加另立议题（确认 G）。

### 六、同类接口/字段与可见性/归属标识适用性（COO 2027-01-02）

- 本故事涉及面已一次列全：四数据面入口与两种出示方式（第二节）、两模式失败响应与 `reason`（第三节）、用量/观测/身份日志/拒绝记录字段（第四节）、配置项与启动输出（第一、五节）。
- 管理面列表/详情/计数/内嵌密钥与可见性裁剪不适用：本故事不改管理面读写、页面、对话工具或任何管理面可读行，不改计数与统计口径，无受限角色可见范围场景，因此也不涉及「可见行内跨范围归属标识（如 `team_id`/`project_id`/`owner` 等展示字段）」。管理面独立鉴权与管理令牌、健康检查匿名口径不变（`gateway/src/admin.rs:875`、`gateway/src/observe.rs:114-123`）。
- 双线操作不适用：无管理面功能、表单或写操作改动，页面线与对话线均不受影响。

## 取舍

- **只补验证，不改运行时行为**：main 已满足 AC-1~AC-4 的运行时口径；按确认 H，实现范围限端到端测试与配置边界单测。发现必须改产品行为时停下回产品总监确认，不自行扩大。
- **不在声明模式增加「共享静态令牌识别」分支**：单独识别后再拒绝会引入第二套判定与日志原因，与 AC-2/AC-3「与未知密钥不可区分」冲突；按普通候选密钥查库天然满足。
- **启动日志不加模式字段**：启动摘要字段属对外日志契约；生效模式用请求行为判定即可，避免改日志契约（确认 F）。
- **不新增令牌与库内密钥同值的启动校验**：故事前提已排除同值；启动扫描库会改变启动行为与错误归类（关联 #283/#286）（确认 G）。
- **不改启动失败文案与归类**：文案与原因细分归 #309、库不可用启动时机归 #283、WAL 只读证明归 #308；本故事只验现有配置校验类失败。

## 对钱、权限、数据结构、对外协议的影响

- 钱：无。不改计价、计费、配额与用量汇总。
- 权限：无新增或修改权限动作、角色、矩阵；数据面两模式边界按现状固定；管理面独立鉴权与管理令牌、健康检查匿名不变。
- 数据结构：无库表、列、索引或迁移变化；身份库 keys v14、用量库 v10 不变；无新依赖。
- 对外协议：不改 HTTP 路径、状态码、错误信封与文案、响应头、环境变量名与形状、启动失败文案、启动摘要、日志字段、拒绝记录字段与 `reason` 词表；`GATEWAY_TOKEN`、`DEEPSEEK_API_KEY` 两模式仍必填。

## 回滚

实现只含测试与配置边界单测，无运行时行为、数据结构与部署顺序变化；撤掉测试提交即可回到现状，无数据回滚。若实现中确需改产品代码（按确认 H 先报产品总监），对应方案须在本设计重新审核后再实施。设计文档与测试方案变更不回滚运行环境。

## 验证映射

验证方式与测试名由测试工程师在 `docs/test/282-<短名>.md` 确定；下表写落点、场景与判定。

| AC | 设计落点 | 验证方式 |
| --- | --- | --- |
| AC-1 未声明时既有静态令牌行为不变 | `config.rs:439-457`、`request_ctx.rs:52-74,82-100`、`auth.rs:99-140`、四入口鉴权 | 未声明密钥库且配置共享静态令牌的网关；另备仅填 `GATEWAY_KEYS_SQLITE_PATH`（含不存在路径）不设类型的对照部署；四入口用正确共享静态令牌（Bearer 与 `x-api-key`）请求：三推理入口到达上游、模型列表 200；用错误凭证、缺失凭证、库密钥形状凭证请求：全部 401 统一信封、零上游、无用量；对照部署仍为静态模式且路径不生效；记录与日志无敏感信息、无用量事件、观测行仍在 |
| AC-2 声明后共享静态令牌不再通过 | `request_ctx.rs:52-74`、`auth.rs:129-140`、`identity/mod.rs:474-493`、`main.rs:102-120` | 声明合法密钥库（含有效密钥库与表齐全空库），共享静态令牌与库内明文不同；四入口 × 两种出示方式请求共享静态令牌：401、与同入口未知密钥响应逐字相同、零上游、零用量、不读请求体（非法或超限请求体仍 401）；空库同样拒绝、不回退静态模式；对照库内有效密钥正常到达上游 |
| AC-3 未知密钥一律被拒且不可区分、可追溯 | `request_ctx.rs:52-74`、`observe.rs:93-95`、`governance.rs:402-417,436`、四入口 401 响应头 | 声明密钥库（含有效密钥与停用/到期/封禁对照），用未知密钥与伪造库密钥形状密钥经四入口 × 两种出示方式请求：401、零上游、无用量；与停用/到期/封禁及共享静态令牌被拒响应逐字对照一致；缺失/畸形凭证（含畸形 `Authorization` + 合法 `x-api-key`）拒绝且不重试另一方式；按响应头 `x-request-id` 在身份失败日志与拒绝记录定位，原因为密钥不存在（`unknown_key`）或对应既有原因，不记录明文/哈希 |
| AC-4 配置与启动边界 | `config.rs:78,439-457`、`main.rs:84-120`、四入口请求行为 | 逐情形黑盒启动：未设置类型（静态令牌模式行为）；显式空串、仅空白、不受支持取值、`sqlite` 缺/空白路径、`redis` → 退出码 2、stderr 只含配置项名与支持取值或未实现说明、不含路径与密钥、不监听；合法声明 → 正常启动并按 AC-2/AC-3 行为处理请求 |

人工验收路径：本议题无管理面页面；在测试环境或本机按测试方案启动网关（配可控假上游并说明静态或虚拟密钥库模式），用 `curl` 分别向 `/v1/messages`、`/v1/chat/completions`、`/v1/responses`、`/v1/models` 以 `Authorization: Bearer` 与 `x-api-key` 出示共享静态令牌、未知密钥与库密钥形状凭证，核对 401 信封逐字一致、上游计数、用量库无新记录，并按响应头 `x-request-id` 查拒绝记录与日志；启动类逐情形直接启动网关二进制并记录退出码与标准错误。具体命令、样本与证据路径由测试方案给出。

## 确认记录（产品总监 A–H）

- 设计确认清单：https://github.com/OntologyAgent/ai-gateway/issues/282#issuecomment-8296824278
- 产品总监书面确认（2027-01-02T10:37:40+08:00）：https://github.com/OntologyAgent/ai-gateway/issues/282#issuecomment-8297017093
- A 配置声明口径：同意维持现行（仅未设置视为未声明；显式空/空白按非法取值启动失败；trim 后大小写敏感；只填路径不生效；两模式 `GATEWAY_TOKEN`、`DEEPSEEK_API_KEY` 仍必填；配置形状归 #286）。
- B 四入口与出示方式：同意四入口 × 两方式；`Authorization` 优先，畸形不回退 `x-api-key`；响应形状、文案、状态码与响应头不变。
- C 声明模式共享静态令牌判定：同意按普通候选密钥查库，`reason=unknown_key`，无特判、无回退，与未知密钥响应逐字一致。
- D 用量与记录：同意静态模式成功与失败均零用量事件、保留观测行（沿用 #280 确认 8286806740）；身份失败日志、拒绝记录、观测行字段与写入不变。
- E 启动失败边界：同意只验配置校验类与未实现存储，现有文案不改；读失败/缺表归类与文案归 #309，启动时机归 #283，WAL 证明归 #308。
- F 启动日志：同意维持不改，不加「当前鉴权模式」字段；生效模式以请求行为判定为准。
- G 令牌同值校验：同意不新增「共享静态令牌不得等于库内密钥」启动校验，按故事前提验收；后续要加另立议题。
- H 范围与实现边界：同意预计不改产品运行时行为，实现范围限端到端测试与配置边界单测；发现需改产品行为先回产品总监。

## 人话讲解

**一句话**：没配密钥库的旧部署继续用原来的共享静态令牌，配了密钥库的部署只认库里的有效密钥，共享静态令牌从此不再好使；这次把两种模式的边界、配置口径和证据补齐。

**打个比方**：网关像一栋楼的门禁。没启用门禁名册（未声明密钥库）的旧楼，继续用原来那把共用钥匙开门；一旦启用了门禁名册（声明密钥库），看门人只查名册里登记过的钥匙，你拿原来那把共用钥匙来刷，他只当「名册里没有这把钥匙」，回一句和陌生卡一样的话，不告诉你为什么。配置上只有「根本没填名册类型」才算没启用；填了空值、空格或乱写，启动时就明确报错，不会悄悄退回共用钥匙。

**具体怎么改**：

1. 产品运行时行为不变：上述判定在 main 已经实现，这次不改代码行为。
2. 补齐验证证据：四入口 × 两种递钥匙方式（`Authorization: Bearer` 与 `x-api-key`）逐一验证旧部署正常、启用名册后共用钥匙和陌生钥匙被拒、响应逐字一致、上游零请求、不产生用量、不读请求体。
3. 配置边界逐情形起进程验证：只有不设类型才是旧部署；显式空、空白、乱写、缺路径、空白路径、未实现的存储都启动失败并只报配置项名，能启动的合法名册按启用后规则处理。
4. 启动日志不加模式字段，生效模式看请求行为；不在启动时扫描名册里有没有和共用钥匙相同的密钥，按故事前提验收。

**容易混淆的地方**：

- **「旧部署不变」不等于「启用后再加一把备用钥匙」**：启用名册后共用钥匙只是名册外的普通字符串，没有后门。
- **「显式空值」不是「未设置」**：只有变量完全没设才算旧部署，留空的变量会启动失败。
- **畸形凭证不会换个头重试**：带了畸形 `Authorization` 就拒绝，不会回头去认 `x-api-key`。
- **静态模式本来就没有用量记录**：没有身份就不产生按密钥归属的用量事件，不是这次改掉的。
- **失败时不退静态令牌**：配置非法或名册不可用都会失败关闭，不悄悄退回共用钥匙。

**总结**：两种模式的门槛已经正确，这次用端到端和配置边界验证把它固定下来，并明确只有未设置存储类型才是旧部署。

## 检索证据

- `gh | gh issue view 282 --repo OntologyAgent/ai-gateway --json title,body,labels,comments` | GitHub Issue #282 | 故事正文规范化 SHA-256 `d90c8a21…`；盘点 8296415323；story-review PASS 8296512691；状态评论 8296542905；设计确认清单 8296824278；产品总监确认 A–H 8297017093 | 2027-01-02
- `gh | gh issue view 280 / 281 / 283 / 285 / 286 / 308 / 309 --repo OntologyAgent/ai-gateway --json title,body,comments` | GitHub Issues | 相邻边界：#280 旧部署口径 8286806740 与用量字段；#281 失败关闭、统一响应与原因词表 8287184139；#283 启动时机；#285 适配器；#286 配置形状；#308 WAL 证明；#309 启动失败归类文案 | 2027-01-02
- `rg | rg -n "GATEWAY_KEYS_STORE|keys_store|InvalidChoice|read_optional" gateway/src/config.rs` | 仓库 `gateway/src` | 仅未设置返回 `None`；显式空/空白/非法取值 `InvalidChoice`（`config.rs:78,439-457`）；单测覆盖未设置、sqlite 路径、缺/空路径、redis、非法值（`1240-1304`） | 2027-01-02
- `rg | rg -n "KeysStoreConfig|identity|process::exit" gateway/src/main.rs` | 仓库 `gateway/src` | 声明 `sqlite` 才装配解析器，打不开退出 2；`redis` 退出 2 并说明未实现；未声明不建解析器（`main.rs:84-120`）；数据面四路由（`main.rs:338-341`） | 2027-01-02
- `rg | rg -n "authenticate|verify_virtual_key|verify_static_token|presented_token|AUTH_ERROR_BODY" gateway/src` | 仓库 `gateway/src` | 唯一鉴权分支 `request_ctx.rs:52-74`；静态模式 `usage=None`（`82-100`）；出示方式与畸形不回退 `auth.rs:99-140`；统一失败体 `auth.rs:28-29` | 2027-01-02
- `rg | rg -n "handle_messages|handle_chat_completions|handle_responses|handle_models|read_request_body" gateway/src` | 仓库 `gateway/src` | 四入口先鉴权后读体，401 写拒绝记录与观测行；模型列表 401 按 `anthropic-version` 选信封（`messages.rs:44-89`、`chat/mod.rs:68-110`、`responses/mod.rs:68-110`、`models.rs:159-205`） | 2027-01-02
- `rg | rg -n "emit_identity_failure|startup_summary|masked_bearer_prefix|record_rejection" gateway/src` | 仓库 `gateway/src` | 身份失败日志仅 `request_id`/`reason`（`observe.rs:93-95`）；启动摘要无模式字段（`observe.rs:126-150`）；脱敏前缀 `agw-`（`governance.rs:402-417`）；拒绝记录写入（`governance.rs:436`） | 2027-01-02
- `rg | rg -n "impl<S: KeyStore> VirtualKeyResolver|rows.key|unknown_key" gateway/src/identity gateway/src/auth.rs` | 仓库 `gateway/src` | 解析器按哈希查库，未命中返回 `Ok(None)` → `unknown_key`（`identity/mod.rs:474-493`、`auth.rs:135-136`）；每次请求实时读库 | 2027-01-02
- `rg | rg -n "static_token_mode|GATEWAY_KEYS_STORE|agw-" gateway/tests gateway/src/config.rs` | 仓库 `gateway/tests` | 静态模式正向与零用量在 messages/chat/responses 有覆盖；缺声明模式共享静态令牌四入口 × 两出示方式、空库、逐字对照、仅路径对照、显式空/空白存储类型黑盒等端到端 | 2027-01-02
- `git | git log --oneline -3 origin/main；git diff 56e58de2 origin/main -- gateway/src/config.rs gateway/src/main.rs gateway/src/request_ctx.rs gateway/src/auth.rs gateway/src/observe.rs gateway/src/identity` | 仓库 git 历史 | `origin/main` `ea882877`；与盘点基线 `56e58de2` 在鉴权、配置与身份相关文件上无差异；分支 `OntologyAgent/issue-282-design` 已快进到该提交 | 2027-01-02
- 参考实现未核对：本议题沿用仓库既有鉴权、身份解析与记录契约，不移植第三方实现，LiteLLM / new-api / cc-switch 仅作机制背景，未据此新增规则 | 2027-01-02
