# 124 统计时区修改后自动重载并重建用量日汇总

- 关联议题：#124（需求，P2，v0.3.0）
- 适用规范：[admin-python.md](../conventions/admin-python.md)、[frontend.md](../conventions/frontend.md)、[clean-code.md](../conventions/clean-code.md)
- 预期偏离：无；只复用既有写入路径、组件与命令，不新增依赖、库表或权限动作。

## 背景与约束

现状：保存统计时区走既有变更链路 `POST /api/change/plan` → `POST /api/change/apply`（`aigateway-admin/server/system/change_routes.py:315-329`），`setting.upsert` 报告 `reload_required` 后只自动调 `/admin/reload` 并记重载审计。新配置写进登记库，网关内存偏移随重载更新（`gateway/src/admin.rs:1010-1013`、`gateway/src/usage/sink.rs:303-306`），但用量库 `usage_meta.day_offset_minutes` 仍是旧偏移，汇总查询 `_check_meta`（`aigateway-admin/server/usage/summary.py:169-199`）一律返回 `usage_summary_rebuild_required`，概览、用量汇总、健康与对话汇总工具持续不可用，直到人工执行 `admin rebuild-usage-daily`（`gateway/src/migrate/usage_rebuild.rs:135-308`）。页面（`aigateway-admin/src/pages/System.tsx:225-322`）与管理面对话(ChatUI，右侧对话面板)的表单（`aigateway-admin/server/chat/forms/config_forms.py:275-291`、`aigateway-admin/src/lib/chatFormOps.ts:858-865`）都只到重载为止；管理面对话已有 `setting_upsert` 表单、预填、服务端格式校验（`aigateway-admin/server/chat/validation.py:102-106`）与共用确认框 `PlanApplyDialog`。

约束（AC-1 至 AC-3 及「不做什么」）：统计时区允许格式、校验规则、日汇总计算口径与计费规则不变；网关重载既有确认与失败语义不变（不改 #186 指纹与 #188 清空保护）；系统信息页其他操作与表单字段不变；不替换命令行重建工具用于其他场景；取消零变化。两条线共用同一套校验、权限、审计与重建逻辑，不新开旁路；对话不可用时页面仍可完成同一操作。

## 方案

### 顺序与执行归属

固定顺序：校验/确认 → 保存时区（既有 `admin apply`）→ 自动重载网关（既有 `/admin/reload`）→ 自动重建用量日汇总。重建由管理面后端在重载成功后调用既有网关二进制命令 `admin rebuild-usage-daily --registry <REGISTRY_DB> --usage <USAGE_DB>` 完成，不新增网关子命令或接口，也不由 Python 直接写用量库（遵循 admin-python「管理面不直接写网关库；需要写网关库时交给网关二进制」；命令自带备份、单事务全量重建、明细与汇总条数核对及失败还原）。先重载后重建的原因：网关写入端按内存当前偏移归日，只有先重载让新事件按新时区写入，再重建才能保证结果与后续增量一致；重建事务提交前 `usage_meta` 仍是旧偏移，查询层失败关闭(Fail Closed)，不展示新旧口径混合数据。

新增管理面模块 `aigateway-admin/server/system/usage_rebuild.py`（单一职责）：

- `is_usage_timezone_ops(ops)`：判断变更文档是否含 `setting.upsert` 且 `key = usage.day_offset`。
- `run_timezone_followup(actor, ip, change_id)`：调既有 `_gateway_reload()` 并按现有 `_record_reload` 记重载审计（`server/system/change_flow.py:152-175`、`server/main.py:475-510`）；重载成功且 `USAGE_DB` 已配置时，用 `asyncio.to_thread` 启动子进程运行重建命令（模式同 `server/system/routes.py:120-127` 备份子进程），超时 300 秒，解析标准输出 JSON；不传 `--backup-dir`，沿用命令默认备份位置（用量库同目录），与手工命令一致。返回 `rebuild` 对象：`{required, attempted, ok, detail, offset_minutes, timezone_label, events}`；`ok` 仅在已尝试且成功时为真。
- 重建审计：经既有审计写入路径（`_record_reload` 同形的 `_record_usage_rebuild`，网关 `admin apply` 写 `admin_changes`），空 `ops`、`kind = "config"`（`gateway/src/admin_apply/audit.rs:56-95` 已支持，不扩审计分类）、`reason` 写「统计时区变更后自动重建用量日汇总（<change_id>）」或「重试重建用量日汇总」、`detail` 记偏移/条数或失败原因、`outcome` 记 `ok` 或 `failed`；审计写失败只记日志，不影响重建结果。
- 进程内互斥与状态：模块级 `asyncio.Lock` 保护「统计时区保存 + 重载 + 重建」整段与重试入口，`rebuilding` 标志在重建子进程运行期间为真。管理面按架构是单实例，不建任务表、不做跨进程锁；新请求拿不到锁立即返回 409 `usage_change_in_progress`，不排队。

接入点：

- `POST /api/change/apply`（`change_routes.py:315-329`）：计划操作含统计时区时先非阻塞取锁（拿不到返回 409，不落库）；落库成功后走 `run_timezone_followup`，响应顶层新增可选 `rebuild` 字段（其他变更响应不变，旧前端忽略该字段）。重载失败时跳过重建（`attempted: false`，原因写明网关未重载、避免新旧口径混合），时区已保存但停在待重载；已有 `reload` 失败展示保留。
- 新增 `POST /api/system/usage-rebuild`：页面与对话共用的重试入口，权限动作复用既有 `config.write`（与 `setting.upsert` 相同角色矩阵，不新增权限动作、不改二次认证范围；`main.py:326` 的 `SENSITIVE_CHANGE_OPS` 不变）。同样非阻塞取锁，执行 `run_timezone_followup`（先幂等重载再重建，确保网关写入偏移与当前配置一致，同时覆盖「重载失败」与「重建失败」两种断点）；缺 `GATEWAY_BIN`/`REGISTRY_DB`/`USAGE_DB` 返回 503（`apply_binary_not_configured` / `registry_not_configured` / `usage_db_not_configured`）。响应 200 `{ok, reload, rebuild}`，执行失败时 `ok=false`、`error="usage_rebuild_failed"` 并带原因。
- `GET /api/system/usage-timezone`（`system/routes.py:197-221`）新增 `rebuilding` 布尔字段；对话 `usage_timezone_status` 工具返回同步带该字段。
- 权限路由表（`server/auth/permissions.py:450-465` 同一张表）登记 `POST /api/system/usage-rebuild → config.write`，对话工具 `propose_usage_rebuild` 映射 `WRITE_KIND_ACTIONS["usage_rebuild"] = "config.write"`。

### 失败、幂等、并发与耗时

- 幂等：同一计划重复应用被既有一次性 `change_token` 拦截（`change_token_used`）；重试重建按当前登记库偏移全量重算，重复执行同偏移结果一致（命令内单事务 `DELETE + INSERT + 写 usage_meta`，`usage_rebuild.rs:48-113`）。
- 并发：同一时刻只允许一个统计时区保存或重试在跑，第二个请求返回 409 `usage_change_in_progress`，不写入、不重载、不重建；非统计时区变更不受此锁影响。重复点击由按钮禁用与一次性 token 双重拦截。
- 与网关写入并发：重建前已重载新偏移；重建事务封锁写入期间，网关写入沿用既有 SQLite 忙等与 sink 失败计数行为（不改 sink：等到的写入在提交后按新偏移落 `usage_daily`，超时失败只计数，不产生混合口径）。重建事务失败或超时被杀由事务回滚与命令自带备份还原兜底，`usage_meta` 保持旧值，查询继续失败关闭（`usage_summary_rebuild_required`），可重试。
- 耗时：同步等待，上限 300 秒，无后台任务与进度轮询接口；发起方确认框显示进行中文案，其他会话经 `rebuilding` 与 `rebuild_required` 识别进行中/待重试，不展示旧口径数据。代价是超大用量库超过 300 秒会超时失败（事务回滚、可重试；清理明细或调高超时不在本故事）。

### 页面路径

- 系统信息页 `UsageTimezoneCard`（`System.tsx:225-322`）：更新提示文案，不再指引手工命令；`info.rebuilding` 或本地重建中显示进行中状态（文字 + 加载图标，不只靠颜色），期间禁用保存与重试按钮。`rebuild_required` 时展示「重试重建日汇总」按钮（需 `config.write`），复用新增共用确认框 `UsageRebuildConfirmDialog`：确认卡写清当前配置、已生成偏移、影响（按新时区全量重建日汇总，期间汇总查询不可用，先备份用量库）→ 确认 → 加载态 → 结果卡；失败留在卡内显示原因与「重试重建」，关闭不发请求。样式只走既有令牌与 `Dialog`，Esc 可关、加载中禁用并保留按钮宽度。
- 保存流程仍走 `PlanApplyDialog`：确认卡「是否需要重载」行对统计时区写明「需要，应用后会自动重载并重建用量日汇总」；应用中文案改为「正在保存时区、重载网关并重建用量日汇总…」；结果卡按 `reload`/`rebuild` 分别展示：成功「已保存统计时区、网关已重载、日汇总已按 UTC±HH:MM 重建（N 条）」；重载失败保留「已落库、未重载」并提供「重试重载并重建」（调重试接口）；重建失败显示「已保存时区并已重载网关，但日汇总重建失败：<原因>」并提供「重试重建」，不把失败显示成成功。
- 概览、用量汇总、健康、密钥页面对 `usage_summary_rebuild_required` 的文案（`Overview.tsx:39`、`UsageSummary.tsx:76`、`Health.tsx:15`、`keys.ts:235`）与 `summary.py:196-198`、对话汇总工具文案改为「统计时区已变更，日汇总正在重建或需重试，请在系统信息页或对话里重试重建」；错误码不变。

### 对话路径

- 触发与落库：自然语言触发既有 `propose_setting_upsert` 表单（`config_forms.py:275-291`、`prefill_setting_upsert` 展示当前配置/日汇总实况/新值；格式校验沿用服务端 `validation.py:102-106` 与网关同一套规则，不改）。对话表单(A2UI，服务端下发组件、前端渲染)提交后 `chatFormOps.ts` 产出变更文档进入共用 `PlanApplyDialog`，预览、确认、落库走与页面完全相同的 `/api/change/plan`、`/api/change/apply`，权限 `config.write`，审计同页面；结果卡与重试按钮也共用，展示与页面一致。取消（不提交表单或确认框点取消）不发应用请求、不写库、不重载、不重建；预览只做只读试跑(dry-run)。
- 对话侧重试入口：新增只读表单 `propose_usage_rebuild`（表单 kind `usage_rebuild`，预填当前配置、已生成偏移、`rebuilding`、待重建状态，说明「先重载网关再按当前统计时区重建，不改时区」），提交走 `chatFormOps` 直连结果路由打开共用 `UsageRebuildConfirmDialog`，调用同一 `POST /api/system/usage-rebuild`；权限映射到既有 `config.write`。对话工具 `usage_timezone_status` 增补 `rebuilding` 与重试提示，汇总工具错误文案同步更新。
- 取消关闭确认框不调用接口，零变化。

### 双线操作设计检查

| 环节 | 页面路径 | 对话路径 | 共用的校验 / 权限 / 审计 |
| --- | --- | --- | --- |
| 触发 | 系统信息页统计时区区块 → 保存统计时区 | 自然语言 → `propose_setting_upsert` 对话表单 | 字段与格式同一套服务端校验；`setting.upsert` 同一变更计划校验 |
| 确认与落库 | `PlanApplyDialog` → `/api/change/plan`、`/api/change/apply` | 同左，经 `chatFormOps` 产出相同 ops 后进入同一对话框 | 同一接口、同一 `config.write`、同一审计（`setting.upsert` 行 + 重载行 + 重建行） |
| 重载与重建 | `run_timezone_followup` | 同左 | 同一 `_gateway_reload`、同一重建子进程与互斥锁、同一审计 |
| 失败重试 | 结果卡「重试重建/重试重载并重建」与页内「重试重建日汇总」 | 结果卡同上 + `propose_usage_rebuild` 确认框 | 同一 `POST /api/system/usage-rebuild`、同一 `config.write` 与审计 |
| 取消 | 确认框取消，无请求 | 表单不提交或确认框取消，无请求 | 零变化 |

对话不可用时（模型未配置等）页面完整可用，不依赖对话通道。本故事各环节均适合对话线，无排除项。

### 与既有命令、相邻议题边界

复用 `admin rebuild-usage-daily` 现有参数、报告、退出码、备份与还原语义，不改命令行契约；命令行重建工具用于其他场景的方式不变。相邻议题：#262 负责该重建命令与规则本身；#209/#239 负责对话密钥轮换等，不在本故事；#118/#230 不直接耦合。本故事只补统计时区修改后的自动重载、自动重建与双线状态/失败/重试。

## 取舍

- 同步等待而非异步任务表：复用请求内完成与现有确认框状态，不新增任务表、轮询接口与后台生命周期；代价是重建超过 300 秒会超时失败，进度只有进行中标志与失败关闭查询，没有细粒度百分比。
- 管理面调用网关二进制而非 Python 直写用量库：满足 admin-python 写入约束并复用命令的备份、事务、校验与还原；代价是每次重建多一次子进程与文件锁竞争（与手工命令相同）。
- 重试接口先幂等重载再重建：覆盖重载失败与重建失败两种断点，保证网关写入偏移与重建口径一致；代价是重建失败重试时多一次轻量重载与一行重载审计。
- 复用审计分类 `config` 而不新增审计类别：无需改网关审计枚举与对外契约；代价是变更记录中重建审计与普通配置变更同分类，由 `reason`/`detail` 区分。
- 并发立即 409 而非排队：避免长重建期间请求堆积与超时雪崩，行为可判定；代价是第二个操作者需稍后重试。不自动后台重试：避免隐藏长时间任务与写入竞争，统一走显式重试入口。

## 对钱、权限、数据结构、对外协议的影响

- 钱：不变计价、额度、账单与分摊规则；统计时区变更后日汇总按新时区归日属既有口径。
- 权限：不新增或修改权限动作、角色矩阵与二次认证范围；保存与重试均用既有 `config.write`；自动重载与现有统计时区保存一致，不额外要求 `reload.run`；`SENSITIVE_CHANGE_OPS` 不变。
- 数据结构：无库表、列或迁移变更，不新增任务表；沿用既有 `usage_daily`、`usage_meta` 与 `admin_changes`，写入由既有网关二进制完成；仅新增进程内锁与状态标志。
- 对外协议：网关 HTTP、命令行参数/报告/退出码与环境变量不变。管理面 `POST /api/change/apply` 响应新增可选 `rebuild` 对象，`GET /api/system/usage-timezone` 新增 `rebuilding` 字段，新增 `POST /api/system/usage-rebuild` 与错误码 `usage_change_in_progress`（409）、`usage_rebuild_failed`、`usage_db_not_configured`、`registry_not_configured`（503）；`usage_summary_rebuild_required` 错误码不变，仅改提示文案；对话工具新增 `propose_usage_rebuild`、`usage_timezone_status` 增 `rebuilding`；审计新增 `admin_changes` 记录（`category=config`、空 `ops`、`reason`/`detail`/`outcome` 见上），日志新增重建成功/失败事件行；新旧前后端兼容（缺省字段按未重建/非进行中处理）。

## 回滚

纯管理面变更，无库结构与迁移，无需部署顺序。撤回提交并发布上一版即恢复「只重载不重建」：已完成的 `usage_daily` 重建与 `usage_meta` 仍与当前配置一致，不回滚数据；已生成的备份与审计记录保留为历史；进行中的重建由事务回滚，进程内锁与 `rebuilding` 标志随进程消失。回滚后若存在未重建的时区配置，页面回到原 `usage_summary_rebuild_required` 提示，仍可用既有命令行 `admin rebuild-usage-daily` 处理。

## 验证映射

| 验收条件 | 验证方式与可观察行为 |
| --- | --- |
| AC-1 | 隔离环境准备跨日期/跨时区用量数据，在系统信息页（`/system` 统计时区区块，参照 `FM-60` 路径）改时区并确认：`/api/change/apply` 返回 `exit_code=0`、`reload.ok=true`、`rebuild.ok=true` 与重建条数；审计记录含 `setting.upsert`、自动重载与重建三行；`usage_meta.day_offset_minutes` 等于新配置；概览、用量汇总、健康页面不再出现 `usage_summary_rebuild_required`，按新时区汇总结果与明细按新偏移重算一致；全程未执行手工重建命令 |
| AC-2 | 在管理面对话用自然语言得到 `propose_setting_upsert` 表单，填写并确认应用：表单提交经 `/api/change/plan`、`/api/change/apply`，结果卡显示与页面一致的重载与重建完成信息；对照页面路径的时区配置、`usage_meta`、重载与重建审计、按新时区汇总结果一致；另执行一次表单或确认框取消：登记库配置、`usage_meta`、变更/重载/重建审计、用量数据均无变化 |
| AC-3 | 隔离环境模拟重建失败（不改真实配置与生产数据）：通过页面与对话线分别触发修改统计时区，应用请求返回 `reload.ok=true` 但 `rebuild.ok=false` 与失败原因，结果卡与对话明确提示已保存时区、已重载但重建失败并可重试；重建进行中（慢样本或并发观察）确认框显示进行中、`GET /api/system/usage-timezone` 的 `rebuilding=true`，概览/用量汇总/健康只返回 `usage_summary_rebuild_required` 错误而非旧口径数据；并发第二个统计时区请求返回 409 `usage_change_in_progress` 且无写入/重载/重建；恢复条件后通过页面「重试重建日汇总」或对话 `propose_usage_rebuild` 确认框重试成功，结果卡显示重建成功、页面恢复可用、汇总数据按当前时区正确，重复重试结果一致 |

## 人话讲解

**一句话**：改完统计时区后，系统除了重载网关，还会自动把用量日汇总按新时区重算一遍；失败了页面和对话都能看到原因并重试，不用再登机器敲命令。

**打个比方**：网关像按当地日期记流水账的出纳，日汇总表是月底装订的账本。以前改时区只通知出纳换时区（重载网关），账本却还是按旧时区装订的，于是查账一律报「账本和时区对不上」，只能人工重新装订（跑命令行）。现在改完时区会自动通知出纳再重新装订账本，装订期间查账暂时关闭，绝不拿旧账本应付。

**具体怎么改**：

1. 保存统计时区的请求成功后，管理面先重载网关，再调用既有的重建命令重算日汇总，并把结果和原因回给界面。
2. 系统信息页的保存结果卡显示重载与重建是否完成；失败时提供重试按钮，页里的统计时区区块也能发起重试。
3. 对话线表单和页面走同一套计划、确认、落库与重建逻辑；对话里也能再说一句「重试重建日汇总」打开确认框重试。
4. 重建失败或进行中时，各用量页面只提示「正在重建或需重试」，不展示新旧时区混算的数据；重复或并发操作会被挡住并说明原因。

**容易混淆的地方**：

- **失败的是重建，不是保存**：时区已经保存、网关也已重载，只是日汇总没重算完；重试只补重建，不改时区。
- **先重载再重建**：先让网关后续事件按新时区写入，再全量重算，才能和新写入对齐。
- **重建审计记在「配置」分类**：复用既有审计分类，记录里写明是自动重建还是重试，不新增分类。
- **没有后台任务表**：请求里同步等待，超时按失败回滚；管理面重启后只保留数据库里的真实状态。

**总结**：改时区 = 保存 + 自动重载 + 自动重建；两条线同一套逻辑，失败不伪装成功，可重试，不留手工命令行门槛。

## 检索证据

- gh | `gh issue view 124 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body,comments` | GitHub Issues | 正文 SHA-256 `30e29ef9b09f4526f24f1fd8a2fd63405b59490f3769752ab57081f34a999e1c`，与 story-review PASS 被审版本一致；AC-1 至 AC-3、双线说明、盘点评论缺口与不做什么 | 2026-12-30
- gh | `gh issue view 262/269/209/239 --repo OntologyAgent/ai-gateway`；`gh issue list --search '重建 in:title'` | GitHub Issues | #262 负责命令行重建命令与规则本身；#269 已并入 #262 关闭；#209/#239 为密钥轮换等相邻议题；无其他自动重建议题 | 2026-12-30
- rg | `rg -n "rebuild_usage|rebuild-usage|usage_summary_rebuild_required|statistics_timezone|统计时区" aigateway-admin/server gateway/src docs` | 仓库管理面与网关 | 重建命令入口 `migrate/engine.rs:82`、失败关闭在 `usage/summary.py:169-199`、错误码在概览/用量汇总/健康/对话工具与 `keys.ts` 多处提示 | 2026-12-30
- 读文件 | `aigateway-admin/server/system/change_routes.py:315-329`、`change_flow.py:59-100,152-175`、`main.py:297-303,326,475-510` | 仓库管理面后端 | 应用成功后按 `reload_required` 自动重载并记重载审计；`_run_admin` 子进程契约；`GATEWAY_BIN`/`REGISTRY_DB`/`USAGE_DB`/`BACKUP_DIRS` 环境变量；`SENSITIVE_CHANGE_OPS` 位置 | 2026-12-30
- 读文件 | `aigateway-admin/server/system/routes.py:97-155,197-221`、`system/backups.py:35-57`、`server/usage/summary.py:143-199`、`usage/health.py:36-69` | 仓库管理面后端 | 立即备份经 `asyncio.to_thread` 调网关二进制子进程（超时 120 秒）；统计时区读接口返回配置/实况/`rebuild_required`；`_check_meta` 偏移不一致抛 `usage_summary_rebuild_required` | 2026-12-30
- 读文件 | `gateway/src/migrate/usage_rebuild.rs:48-308`、`migrate/engine.rs:82`、`migrate/store.rs:122-159` | 仓库 gateway/ | 重建命令读登记库偏移、先备份、单事务清空并重算 `usage_daily`、校验明细与汇总条数、写 `usage_meta`，失败按备份还原并输出 JSON 报告 | 2026-12-30
- 读文件 | `gateway/src/admin.rs:1010-1013`、`usage/sink.rs:303-306`、`admin_apply/audit.rs:48-95`、`admin_apply/tests/setting_tests.rs:38-58` | 仓库 gateway/ | 重载原子更新内存统计时区；sink 按当前内存偏移归日并增量写 `usage_daily`；审计 `KINDS` 含 `config` 且空 `ops` 可带 `kind`；同值时区保存仍要求重载 | 2026-12-30
- 读文件 | `aigateway-admin/server/chat/forms/config_forms.py:275-291`、`prefills/config_prefills.py:483-511`、`validation.py:102-106`、`src/lib/chatFormOps.ts:360-363,858-865`、`src/components/app/AgentPanel.tsx:179-210,356-380`、`PlanApplyDialog.tsx:29-130,270-335` | 仓库管理面与前端 | 对话已有 `setting_upsert` 表单/prefill/校验并走共用 `PlanApplyDialog`；重载与备份用独立确认框直连接口；结果卡已有重试重载模式 | 2026-12-30
- 读文件 | `aigateway-admin/src/pages/System.tsx:225-322`、`Overview.tsx:39`、`UsageSummary.tsx:76`、`Health.tsx:15`、`src/lib/keys.ts:235` | 仓库管理面前端 | 统计时区卡片用 `PlanApplyDialog` 且提示手工重建命令；各页面与密钥库对 `usage_summary_rebuild_required` 有独立文案 | 2026-12-30
- 读文件 | `aigateway-admin/server/auth/permissions.py:280-360,430-540` | 仓库管理面后端 | `setting_upsert → config.write`、`reload → reload.run`、`backup → ops.run`；路由分类表逐条登记权限动作，测试覆盖逐条核对 | 2026-12-30
- 参考实现 | 本机 `reference/litellm`、`reference/new-api`、`../cc-switch` 未查阅 | 外部参考 | 本设计只复用仓库既有命令与组件，不涉及外部协议或库移植，未引用或复制参考实现 | 2026-12-30
- 外部库 | 无新增或升级外部库；未调用外部文档 | — | 实现只用仓库现有 Python FastAPI、React 与网关二进制代码 | 2026-12-30
