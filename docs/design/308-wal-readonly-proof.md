# 308 WAL 只读解析证明

- 关联议题：#308（技术债，P1，v0.4.0）
- 需求故事：Issue #308；故事审核 story-review PASS：https://github.com/OntologyAgent/ai-gateway/issues/308#issuecomment-8296515056 ；被审故事正文规范化 SHA-256 `697f5ce3ba2f8d8d3f58a5559dd0e88bee39e20e0e8037efe29feebe43cfa4cd`。
- 适用规范：[clean-code.md](../conventions/clean-code.md)（测试独立、可重复、不用 `sleep` 赌时序、不写绝对时间假设、测试临时目录自清）、[rust.md](../conventions/rust.md)（数据面测试与验收命令）、`test-plan.md`（测试方案落点与临时目录/计数口径）。
- 预期偏离：无。只新增测试、测试夹具与文档，不改 `gateway/src` 产品代码；测试代码内 `expect` 与既有集成测试一致，非测试代码的 `unwrap`/`expect` 数量门不适用。
- 双线操作设计检查：不适用。本故事只补数据面只读解析的自动化证明，不新增管理面页面、ChatUI（对话界面）工具、接口、权限或审计。
- 同批接口边界：与 #284/#285（存储适配器与端口重构）要求行为不变、不改只读打开方式与预写日志(Write-Ahead Logging, WAL)行为（以各自设计为准），本设计以真实网关进程和磁盘库黑盒证明、不依赖内部函数名；与 #309（启动失败归类文案）、#283（启动即失败时机与不监听口径）、#286（配置形状）、#281（身份链失败关闭与 `reason` 词表）、#280（用量身份字段）无冲突。

## 确认与范围记录

- 确认清单评论：https://github.com/OntologyAgent/ai-gateway/issues/308#issuecomment-8296889952 （A–H，无对外契约、权限、数据结构、配置或范围变更项）。
- 产品总监书面确认（2027-01-02T10:37:40+08:00）：https://github.com/OntologyAgent/ai-gateway/issues/308#issuecomment-8297018294 —— 逐项同意 A–H：确认本故事为技术债测试证明、不新增或变更对外契约/权限/数据结构/配置/范围项；同意按技术债测试证明先例写本设计文档并送 design-review，不改 `gateway/src`；同意 AC-1~AC-4 夹具与判定口径、不改内容边界；本确认只解设计阶段 A，不代替 design-review。本设计按该确认执行。
- 范围：只新增 `gateway/tests/` 自动化测试证明、测试夹具、测试方案与设计文档；不改 `gateway/src/`、`aigateway-admin/`、网关依赖与配置、`scripts/`、`.github/`、`.githooks/`。证明过程中发现读取行为缺陷，另开议题或报产品总监，不在本故事夹带实现变更。

## 背景与约束

生产环境的密钥库常以预写日志(Write-Ahead Logging, WAL)模式运行，可能同时存在尚未合并回主库的已提交数据与旁路文件（`-wal`、`-shm`）。当前只读实现依赖 SQLite 默认行为：

- 只读打开为 `read_only(true).create_if_missing(false)`，连接池最多 4 连接；未设置 `journal_mode`、`immutable`、`query_only`、`busy_timeout`，未显式处理 `-wal`/`-shm`、checkpoint 或只读 WAL 恢复（`gateway/src/identity/store_sqlite.rs:178-192`）。
- 启动探测只做 `sqlite_master` + 8 张必需表零行查询与可选列逐列探测，不检查或强制日志模式（`gateway/src/identity/store_sqlite.rs:194-242`）。
- 成功解析经一次联查取密钥与归属关联行交语义层（`gateway/src/identity/mod.rs:260-444`），语义层不感知 WAL；唯一 WAL 感知是启动失败文案（`gateway/src/identity/store_sqlite.rs:38-47`）。
- 现有 WAL 测试只有「缺 `-wal`/`-shm` 且目录只读 → 启动失败拒绝」一条（`gateway/tests/identity_281_startup.rs:432-451`）；身份链集成夹具以默认回滚日志模式建库（`gateway/tests/identity_281_chain.rs:187-234`），没有 WAL 正面证明。

外部行为依据：SQLite 官方文档 WAL「Read-Only Databases」（https://www.sqlite.org/wal.html ，页面更新 2026-08-25 19:42:39Z，核对日期 2027-01-02）说明：自 SQLite 3.22.0（2018-01-22）起，只读介质或无写权限的 WAL 模式库在满足以下任一条件时仍可读：① `-shm` 与 `-wal` 已存在且可读；② 库所在目录可写，能创建 `-shm`/`-wal`；③ 以 `immutable` 参数打开。本仓库内置 SQLite 3.54.1（`sqlx 0.9.1` → `libsqlite3-sys 0.40.0`，`gateway/Cargo.lock`），满足版本前提；本设计不使用 `immutable`（不改只读打开方式）。AC-1 对应条件②，AC-2 对应①+②，AC-3 对应①。

约束（故事「不做什么」与确认清单 G）：只补自动化证明，不改只读打开方式、读取语义、依赖版本与重试/并发策略；不做 checkpoint 管理或写入 WAL 库；不改启动失败原因归类与文案（#309）、启动即失败时机与不监听口径（#283）、配置项与配置形状（#286）；不改身份语义规则、失败原因词表、统一认证失败响应与请求编号、用量字段；不新增依赖、缓存或配置项；不新增管理面页面、对话线、接口或权限。

## 方案

### 1. 测试落点与 WAL 夹具口径（AC-1~AC-4 共用）

- 落点：在 `gateway/tests/` 新增 WAL 证明集成测试与集中的夹具支持（具体文件名与测试名由测试工程师在 `docs/test/308-<短名>.md` 确定）；复用 `gateway/tests/common` 的子进程网关、动态端口、模拟(Mock)上游与日志读取，不修改既有 `identity_281_*` 测试断言，不改 `gateway/src`。测试文件由 Cargo 自动发现进入既有 `cargo test --locked`，不新增 CI 步骤。
- 临时资源：每个用例独立临时目录（唯一前缀），覆盖 `TMPDIR` 或系统临时目录，不写固定 `/tmp` 路径；退出路径（正常、断言失败、权限恢复）都恢复目录权限、关闭写入方并删除库与 `-wal`/`-shm`/`-journal`；不改共享夹具；不写绝对时间假设；不硬编码易漂移的全局计数，上游请求数与用量条数用请求前后差值；不用 `sleep` 赌时序。用量库与网关日志放独立的可写临时目录（AC-3 只读目录只约束密钥库）。
- WAL 形态制备：以 sqlx 单连接读写池建 8 张必需表（含测试所需可选列）与种子数据，执行 `PRAGMA journal_mode=WAL` 并断言返回 `wal`。
  - 干净关闭型（AC-1）：关闭最后一个写入连接后断言 `-wal`/`-shm` 不存在、库仍为 WAL 持久模式、目录可写。
  - 持有型（AC-2、AC-3、AC-4）：写入方连接独立于网关、全程保持打开不关闭、不执行 checkpoint；在该连接上设 `PRAGMA wal_autocheckpoint=0`；每次提交后断言 `-wal` 文件存在且非空/有增长，证明已提交数据尚未合并回主库。测试侧检查库内容只用只读连接，不另开读写连接后关闭触发 checkpoint。
- 请求与断言：经真实网关二进制和数据面推理入口请求，模拟上游记录请求数；用量按请求编号从 `usage_events` 读取并核对身份字段（`tenant_id`、`virtual_key_id`、`subject_kind`、`subject_id`、`user_id`、`team_id`、`agent_id`、`org_id`、`org_kind`、`key_type`）；响应、日志、用量与拒绝记录不含密钥明文、哈希、完整凭证或库路径。
- 写入节奏：写入方在一次短事务提交完成后才发请求，不构造长事务与读取并发抢锁，不依赖忙等待；并发写入与 checkpoint 吞吐不在本故事。

### 2. AC-1：干净关闭、无旁路、目录可写

以 WAL 建库并干净关闭（无 `-wal`/`-shm`），目录可写；准备五类归属（个人、团队成员、团队、服务账号、Agent）的有效密钥与对照，另备同构回滚日志模式对照库；分别启动网关，经推理入口用五类密钥请求。判定：均 200 并到达上游（每推理请求上游计数 +1）、有用量记录；五类的归属类别、主体、组织（含类型）、租户与用量身份字段和回滚日志模式同组请求逐项一致；无敏感信息。

### 3. AC-2：带旁路、目录可写、写入方持有未 checkpoint 提交

用持有型 WAL 夹具，网关先于后续写入启动并全程不重启（同一进程、进程号不变，无重载动作）。写入方提交后立即请求：

- 新签发密钥与新启用密钥（停用 → 启用）：下一请求立即 200、上游 +1、有用量，无需重启或重载。
- 停用某成员关系或团队并提交：下一请求立即 401、统一认证失败响应、上游零新增、无该请求用量。
- 恢复该成员关系或团队并提交：下一请求立即 200、上游 +1、有用量。

全程不关闭写入方、不 checkpoint、不重启网关；写入方保持 `-wal` 非空/增长；无敏感信息。

### 4. AC-3：带旁路、目录只读

用持有型 WAL 夹具，写入方保持打开持有 `-wal`/`-shm` 且在断言窗口内不再写入（不复制 `-shm`，避免复制不一致；如测试方案改为复制，必须在写入方仍持有且无进行中事务时复制，并核对库、`-wal`、`-shm` 三文件复制前后大小一致）；用量库与网关日志放另一可写临时目录。先确认 `-wal`/`-shm` 存在且可读，再把密钥库所在目录设为 0555。

- 权限生效自检：锁定目录后在目录内尝试创建探针文件。创建成功说明以 root 或特权运行、权限位不生效：删除探针、恢复目录权限、打印可见 `SKIP` 行并提前返回，不判失败也不假通过；创建失败才执行断言。
- 断言：启动网关并用有效密钥请求 → 200、上游 +1、有用量、无敏感信息。
- 缺旁路且只读目录的启动失败按既有口径归 #283/#309，本故事不重复断言，也不与「旁路齐全」前提混为成功路径。

### 5. AC-4：断链失败关闭与回滚日志模式一致

WAL 库（持有型，后续写入含恢复写入）与同构回滚日志模式对照库（显式断言日志模式为非 WAL 的回滚日志模式）同 schema 同种子。断链样本覆盖 #281 既有失败原因类别：归属缺失/不合法（`key_owner_missing`、`service_account_invalid`、`user_missing`、`team_missing`、`project_missing`、`project_team_mismatch`、`agent_missing`、`organization_missing`、`organization_team_mismatch`、`organization_kind_invalid`）、停用与成员关系异常（`user_disabled`、`org_member_missing`、`org_member_disabled`、`team_member_missing`、`team_member_disabled`、`team_disabled`、`project_disabled`、`agent_disabled`、`organization_disabled`）、租户不一致（`tenant_mismatch`）及五类归属有效对照。两库分别启动网关，经同一推理入口对同组样本请求并逐项对照：

- 断链样本两库均 401、对外响应体逐字一致、`x-request-id` 非空、上游零新增、无用量；以既有被拒记录/身份失败日志的 `reason` 作为原因分类，两库逐项相等（词表不变）。
- 有效对照两库均 200、上游 +1、有用量且身份字段一致。
- 停用与成员关系缺失类样本逐个恢复提交后，WAL 库下一请求立即 200（不重启、不重载）、与回滚日志库恢复结果一致，上游 +1、有用量；无敏感信息。

### 6. 同类接口/字段清单（一次列全，均不改）

| 面 | 接口/字段 | 本故事处理 |
| --- | --- | --- |
| 数据面入口 | `POST /v1/messages`、`POST /v1/chat/completions`、`POST /v1/responses`、`GET /v1/models` | 路径、方法、行为不变；证明经推理入口请求 |
| 认证失败响应 | 401 统一信封与消息 `invalid gateway token`、`x-request-id`、`content-type` | 不变；AC-2、AC-4 校验 401 与逐字一致 |
| 身份失败日志 | `identity rejected`：`request_id`、`reason` | 不变；AC-4 用作原因分类对照 |
| 拒绝记录 `rejected_requests` | `request_id`、`path`、`status_code`、`reason`、`detail`、`key_prefix`、`organization_id`、`ts` 等既有字段 | 不变；AC-4 原因分类对照 |
| 请求观测行 | 既有 8 字段（`request_id`、`path`、`stream`、`status`、`upstream_ms`、`total_ms`、`first_byte_ms`、`outcome`） | 不变 |
| 用量记录 `usage_fact` / `usage_events` | 既有身份字段 `tenant_id`、`virtual_key_id`、`subject_kind`、`subject_id`、`user_id`、`team_id`、`agent_id`、`org_id`、`org_kind`、`key_type`、`key_project_id` | 不变；AC-1、AC-2、AC-4 校验身份字段与对照一致 |
| 启动输出 | 退出码、stderr 文案（`Open` / `Unreadable` / `Schema` 等） | 不变；本故事不验收启动失败归类（归 #309）、不改启动时机（归 #283） |
| 配置 | 环境变量名与形状（`GATEWAY_KEYS_STORE`、`GATEWAY_KEYS_SQLITE_PATH`、`GATEWAY_LISTEN_ADDR`、上游与令牌配置等） | 不变（配置形状归 #286） |
| 身份库/用量库结构 | 8 张必需表、可选列、身份库 keys v14、用量库 usage v10 迁移与索引 | 不变；WAL 是 SQLite 既有持久日志模式，`-wal`/`-shm` 是引擎旁路文件 |
| 钱/权限/管理面/对话线 | 计价、计费、配额、权限动作与矩阵、数据范围、页面、ChatUI 工具 | 不变；本故事无管理面与对话线改动 |

### 7. 取舍

- 不改产品代码或读取策略：本故事只固化证明，验证现有 SQLite 默认只读行为；不为测试方便调整连接池、忙等待或加 `immutable`/`query_only`。
- AC-3 不复制旁路文件：同目录写入方保持打开持有 `-wal`/`-shm` 再设目录只读，即可覆盖 SQLite 条件①且避免 `-shm` 复制不一致；测试方案若改为复制，须遵守第 4 节一致复制约束。
- 不把「缺旁路且只读目录启动失败」并入 AC-3 成功路径：该失败口径归 #283/#309，避免与「旁路文件齐全」前提混淆。
- 黑盒证明：只依赖网关二进制、磁盘 WAL 行为、数据面 HTTP 与用量/拒绝记录，不绑定 `SqliteKeyStore` 内部函数名，适配 #284/#285 重构。
- 不测并发写入/checkpoint 吞吐与争锁：故事不承诺性能指标，写入方提交完成后再请求即可，不依赖忙等待；若出现忙错按读取缺陷上报。
- 发现读取缺陷（只读目录+旁路齐全仍失败、最新提交免重启不可见、断链原因分类不一致）：停止并另开议题或报产品总监，不夹带实现变更。

## 对钱、权限、数据结构、对外协议的影响

- 钱：无。不改计价、计费、配额与用量汇总。
- 权限：无。不改角色、动作、矩阵与数据范围；不新增页面、对话线或接口。
- 数据结构：无库表、列、索引、迁移或持久化数据变化；WAL 与旁路文件是 SQLite 引擎既有存储形态，身份库 keys v14、用量库 usage v10 不变。
- 对外协议：无接口路径、状态码、错误信封与消息、响应头、环境变量、日志字段、拒绝记录字段、用量字段变化；WAL 与回滚日志模式的对外响应逐字一致。

## 回滚

全部改动只在测试代码、测试夹具、测试方案与设计文档内，无运行时行为与持久化状态变化；回滚即撤回提交，无数据迁移或部署顺序。

## 验证映射

验证方式与测试名由测试工程师在 `docs/test/308-<短名>.md` 确定；下表只写落点、场景与判定。

| 验收条件 | 设计落点 | 验证方式（可复现观察点） |
| --- | --- | --- |
| AC-1 | 第 1、2 节；`gateway/tests/` WAL 集成测试与 WAL 夹具；回滚日志模式对照库 | 运行 `cargo test --locked` 对应集成测试；核对干净关闭后无 `-wal`/`-shm`、目录可写；五类归属密钥经推理入口均 200、上游请求计数逐请求 +1、用量身份字段与回滚日志模式同组请求逐项一致、无敏感信息 |
| AC-2 | 第 1、3 节；持有型 WAL 夹具 | 运行对应集成测试；核对写入方连接未关闭且 `-wal` 非空/增长、网关进程号全程不变；新签发/新启用立即可用；成员关系或团队停用后立即 401、上游零新增、无用量；恢复后立即 200、上游 +1、有用量；无敏感信息 |
| AC-3 | 第 1、4 节；0555 目录 + 旁路齐全夹具 | 非 root 环境实跑并核对 200、上游 +1、有用量、无敏感信息；root/特权环境核对打印可见 `SKIP` 行并跳过断言不假失败；缺旁路只读目录启动失败由既有 #281 启动用例断言，不在本故事重复 |
| AC-4 | 第 1、5 节；WAL 与回滚日志模式配对库 | 运行对应集成测试；核对断链样本两库均 401、响应体逐字一致、`reason` 一致、上游零新增、无用量；有效对照与恢复后两库一致 200、上游 +1、有用量；无敏感信息 |

## 人话讲解

**一句话**：给已有的 WAL 模式密钥库只读读取能力补上自动化证明——证明网关能读到尚未合并回主库的最新提交、库目录只读时旁路文件齐全仍能读、断链照样失败关闭且恢复免重启。

**打个比方**：密钥库像一本账本。WAL 模式下，新记的账先写在旁边一张「未合并流水单」（`-wal`）上，主账本暂时看不到。之前我们只测过主账本模式，没测过「流水单还没合并」时会计（网关）能不能正常查账。这次补三组验收：账本摊在桌上且没流水单时能查；写账的人一直拿着流水单时，新记的账会计马上能看到、停用的人马上被拦、恢复马上又能用；如果把文件夹锁上但流水单还放在桌上，会计照样能查（如果有管理员权限锁文件夹对管理员不起作用，测试会明说跳过）。

**具体会怎么改**：

1. 只在 `gateway/tests/` 新增集成测试和测试夹具，产品代码、接口、权限、数据结构和配置都不改。
2. 测试用真实网关进程和临时 SQLite 库：分别构造干净关闭的 WAL 库、写入方一直持有未合并提交的 WAL 库、目录只读但旁路文件齐全的 WAL 库，以及回滚日志模式对照库。
3. 覆盖五类密钥归属、最新提交免重启可见、成员关系停用立即失败关闭与恢复立即生效、断链原因分类与回滚日志模式逐项一致、无敏感信息泄露。
4. 临时目录和库文件测试结束自清；不写绝对时间假设；root 下只读目录权限场景显式跳过并打印可见标记。

**容易混淆的地方**：

- 这不是改网关读取方式：只证明现有行为；如果证明过程中发现读不到或行为不一致，另开议题或报产品总监处理，不在这条故事里改实现。
- 目录只读但旁路文件齐全（应能成功）与目录只读且缺旁路文件（既有启动失败口径，归 #283/#309）是两种情况，不混在一起测。
- 「免重启可见」不是缓存刷新：网关本就每次请求实时读库，测试用固定进程证明不需要重启或重载。
- 写入方保持打开且关闭自动 checkpoint 是夹具要求，避免测试在不知情的情况下把数据合并回主库，造成假阳性。

**总结**：用自动化测试把 WAL 模式密钥库只读解析、最新提交免重启可见、只读目录成功与断链一致性的既有行为固定下来，后续改读取实现时不会静默漏读。

## 检索证据

- gh | `gh issue view 308 --repo OntologyAgent/ai-gateway --json title,body,labels,comments` | GitHub Issues | 故事、AC-1~AC-4、不做什么、依赖与风险；story-review PASS 8296515056；状态评论 8296544859；只读盘点 8296394604；标签 技术债/已写故事/P1 | 2027-01-02
- gh | `gh issue view 280/281/282/283/286/309 --repo OntologyAgent/ai-gateway --json title,body,comments` | GitHub Issues | #280 五类身份字段与用量字段；#281 失败关闭与 `reason` 词表；#282 配置模式边界；#283 启动失败时机；#286 配置形状；#309 启动失败归类文案边界 | 2027-01-02
- git | `git diff 56e58de2 ea882877 -- gateway/src/identity/store_sqlite.rs gateway/src/identity/mod.rs gateway/src/usage/mod.rs gateway/tests/identity_281_chain.rs gateway/tests/identity_281_startup.rs gateway/tests/common/mod.rs gateway/Cargo.lock` | 仓库历史 | 相关文件在盘点基线到当前 main 间无差异；当前 `origin/main` `ea8828774f25fcc51a14451f10c8c617ebef287b` | 2027-01-02
- git show | `gateway/src/identity/store_sqlite.rs` | 仓库 `gateway/` | `open_read_only` 178-192：`read_only(true).create_if_missing(false)`、`max_connections(4)`、未设 journal/immutable/busy_timeout/query_only；启动探测 194-242；成功解析 443-479；WAL 文案 38-47 | 2027-01-02
- git show | `gateway/tests/identity_281_startup.rs`、`gateway/tests/identity_281_chain.rs`、`gateway/tests/common/mod.rs` | 仓库 `gateway/tests/` | 唯一 `PRAGMA journal_mode=WAL` 在 `identity_281_startup.rs:206`，缺旁路只读目录启动失败用例 432-451；身份链夹具 `build_db` 187-234 未设 WAL（默认回滚日志）；公共夹具 `mock_upstream` 56、`spawn_gateway` 65 | 2027-01-02
- git show | `gateway/src/identity/mod.rs`、`gateway/src/usage/mod.rs`、`gateway/src/usage/sink.rs` | 仓库 `gateway/` | 五类 `key_type` 57-72、`validate_chain` 260-444；用量身份字段 230-252；`usage_events` 列 77-115 与插入列 152 | 2027-01-02
- WebFetch | https://www.sqlite.org/wal.html 「Read-Only Databases」 | SQLite 官方文档 | 页面更新 2026-08-25 19:42:39Z；SQLite 3.22.0 起只读 WAL 库可读条件：`-shm`/`-wal` 已存在且可读、目录可写可创建、或 `immutable` 参数 | 2027-01-02
- 本机文件 | `/Users/luofisher/.orca/process-rules/design.md`、`workflow.md`、`test-plan.md` | 流程规则 | 确认前置、判定口径、同类接口/字段一次列全、检索证据格式、测试临时目录自清、不写绝对时间假设、不硬编码全局计数 | 2027-01-02
- 本机依赖 | `gateway/Cargo.lock` `libsqlite3-sys 0.40.0` 源码 `sqlite3/sqlite3.h` | 本机 cargo 注册表 | 内置 SQLite 版本 `3.54.1`（`sqlx 0.9.1`），满足 ≥3.22.0 | 2027-01-02
