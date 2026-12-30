# 237 表单与对话一一对应

- 关联议题：#237（需求，P3，v0.3.0）
- 适用规范：[admin-python.md](../conventions/admin-python.md)、[frontend.md](../conventions/frontend.md)、[clean-code.md](../conventions/clean-code.md)
- 预期偏离：无

## 背景与约束

74 类写表单定义在 `aigateway-admin/server/chat/forms/`（`WRITE_KIND_ORDER` 74 项，字段名与 op 同名）；`write.py:203-251` 的 `propose()` 出表单时调用 `validate_values(..., partial=True)`，`validation.py:720` 的完整校验函数只被 `propose()`、包装函数与单测调用，没有任何 HTTP 路由调用。对话表单提交由 `A2uiSurface.tsx:195` 只做必填非空，再经 `chatFormOps.ts:1151` 按 kind 手写校验拼 ops 或动作；页面表单（如 `PriceFormSheet.tsx:124`、`EndpointFormSheet.tsx:162`）与 `formValidation.ts` 另写一套规则；告警等写表单直接调独立 API（`Alerts.tsx:66` 起）。`/api/change/plan`（`change_routes.py:25-70`）只做权限、`validate_v12_ops`、价格/订阅服务与网关 `admin apply` 的 op 级校验。缺口是表单提交链路没有服务端完整校验，两线各一套口径，绕过前端时非法值到计划或网关才被拒且提示不一致。

约束按 AC-1 至 AC-3：非法输入在进入预览/确认前被服务端按同一套字段规则拒绝，指出字段与原因，不落库、不生成计划/变更、不触发重载；页面与对话对同一输入结果一致，对话不可用时页面仍能独立完成；出表单阶段允许草稿不完整，提交阶段要求完整；不改最终执行层业务与安全校验、不改表单字段定义与整行预填、不新增写操作、不改页面布局样式、不改权限与二次验证边界。

## 方案

### 服务端唯一校验源与错误形状

- `WRITE_KINDS` 的字段定义（名称、标签、必填、类型、枚举、选项、帮助）与 `validation.py` 的规则是唯一来源。把 `validate_values` 改为产出带字段的错误 `{field, label, message}`，保留现有字符串输出给 `propose` 与旧调用兼容；补齐 74 类中只有通用字段循环的语义、数字、长度、日期、JSON 与范围规则，使提交态（`partial=False`）完整覆盖必填、枚举、数字、JSON、范围及条件必填。`partial=True` 只保留在 `propose` 出表单阶段，跳过必填让草稿可补全；所有提交入口一律 `partial=False`。
- 提交与页面用到的值统一为表单字段的扁平表示（复选框 `true`/`false`、列表逗号分隔、JSON 文本）；服务端对布尔、数字、数组、对象做等价归一，避免两线表示差异。
- 新增只读接口 `GET /api/forms/{kind}`，返回与 `form_spec` 同源的字段规格，页面表单取标签、必填、枚举选项，不再存第二份；新增 `POST /api/forms/validate`，请求 `{kind, values}`，通过返回 `{ok:true}`，不通过返回 422 `{error:"form_validation_failed", detail, errors:[{field, label, message}]}`。两接口要求会话并按该 kind 现有写动作（`WRITE_KIND_ACTIONS` 与 `WRITE_KIND_EXTRA_ACTIONS`）判权，不新增权限动作；不写库、不生成计划或变更、不调用网关、不触发重载，错误不回显密钥/密码值。
- 校验失败关闭：未知 kind、模板目录不可读等返回明确 422，不跳过校验、不静默放行。

### 提交与预览入口强制执行（防绕过）

- 计划类写表单：`POST /api/change/plan` 在会话、权限检查之后与 `validate_v12_ops`、价格/订阅服务、网关调用之前，先按同一定义完整校验。请求可带 `form:{kind, values}`（两条线统一携带）；服务端同时按 op 字段还原的字段值校验，op 字段与表单字段同名，不因没带 `form` 而跳过（`billing_plan_holding.upsert`、密钥轮换这类多 op 编排在声明了 `form` 时按声明值校验，op 本身仍由订阅服务与网关既有校验把关）。失败返回上面的 422，不生成 `change_id`/`change_token`、不写 `_plans`、不调 Rust、不记审计；成功响应与现有计划完全一致。
- 独立 API 类写表单共 20 个 kind：告警 6 个（`server/system/alerts.py:1450-1614`）、账号 6 个（`server/auth/routes.py:579-977`）、备份（`server/system/routes.py:97`）、重载（`server/system/gateway_routes.py:90`）、跟踪运行与提案忽略/驳回（`server/tracking/api.py:560,743,748`）、订阅生命周期（`server/pricing/routes.py:667`）、成本分摊（`server/pricing/routes.py:902`）、模型同步（`server/system/inventory_routes.py:97`）。各路由在原有权限检查后、执行前把请求体与路径参数归一为表单值并调用同一校验函数，失败返回同一 422 形状，成功与其他错误形状不变。因此直接调 `validate`、`change/plan` 或独立路由都绕不过同一套规则，没有跳过完整校验的写入口。
- 表单校验只负责字段规则；引用存在性、冲突、去重、最后管理员等跨库与业务规则仍由现有服务层、`validate_v12_ops` 与网关 `admin apply` 承担，不重复实现、不放宽。

### 双线操作设计检查

两条线共用同一套字段定义与校验规则（`WRITE_KINDS` + `validation.py`）、同一校验/规格接口、同一权限动作、同一确认与落库链路：计划类仍走 `/api/change/plan` → `/api/change/apply` → 网关二进制 `admin apply`，独立类仍走原管理面路由；不新开写旁路，二次验证与审计口径不变。

- 对话路径（ChatUI）：`propose` 出表单与整行预填不变；A2UI 表单提交不再只做本地必填检查，`AgentPanel.onAction`（`AgentPanel.tsx:180`）先调 `POST /api/forms/validate`。422 时把 `errors[].field` 映射回对应字段显示字段与原因，保留输入，不调用 `buildChatFormOutcome`、不打开预览或确认；通过后再走现有 `chatFormOps.ts` 做取值转换（不再判规则）与确认卡/对话框，计划类提交给 `PlanApplyDialog`（`PlanApplyDialog.tsx:72`）与 `planChange`（`changes.ts:175`）时携带 `form`。合法值正常进入既有预览、确认与落库。
- 页面路径：页面表单保留布局与控件，字段名对齐服务端字段名，标签、必填、枚举选项从 `GET /api/forms/{kind}` 取；提交时把控件状态归一为表单值调 `POST /api/forms/validate`，422 时按 `errors[].field` 写入对应 `FormField` 错误（不新增样式），留在表单不打开预览；通过后机械转换生成 ops 或请求，走现有 `PlanApplyDialog`（携带 `form`）或独立路由。删除页面表单、`formValidation.ts`、`chatFormOps.ts` 中与服务端重复的规则判定，只留取值与格式化转换。页面只依赖管理面 HTTP API，不依赖对话或模型服务，对话不可用时正常完成。
- 整行预填：提交与校验只用表单当前值（含预填的 `enabled` 等现状），服务端校验不补默认值；合法提交保持停用对象的停用状态，除非显式启用。

### 边界

不改网关数据面、公开 API、环境变量与日志字段；不改 `propose` 的字段与预填输出。非表单 op（如 `endpoint.delete`、`user.merge`）与多步编排页（接入方向导、官方计价草案、批量操作）不属于 74 类单 kind 提交，保留现有 op 级、服务层与 Rust 校验，不作为旁路。与 #122 只读工具裁剪无关；沿用 #124 的轮换、重载、统计时区表单定义与预填，只接入提交校验；#230/#233 的续聊与错误收尾不受影响，校验失败是同步 422，不走对话 SSE；不改 #235 统一确认链路与 #240 二次验证范围。

## 取舍

- 服务端单一校验源加前端错误映射，不在两套前端各写规则或生成第二份规则：两线结果天然一致、不漂移；代价是提交多一次 `validate` 调用，页面要把错误按服务端字段名映射到 `FormField`。
- 服务端返回字段级结构化错误并保留 `detail` 文本，不只回错误码或单串：页面与对话都能逐字段提示，旧消费者仍能按 `detail` 展示；代价是给 `validation.py` 每条规则标注字段并保持旧字符串兼容。
- 提交前调 `validate` 做交互拦截，同时在计划与独立路由入口强制完整校验：既在预览/确认前给出字段错误，又让绕过前端直接调入口同样被拒；代价是合法路径校验两次，同一纯函数幂等、开销可忽略。
- 保留 `propose` 的 `partial=True` 只做草稿校验：出表单可只填一部分，提交才要求完整；代价是草稿与提交两条分支共用字段规则、不能各写一套。
- 保留现有 ops 组装与执行路径，不改写 `chatFormOps` 与页面 ops 结构、不新增落库入口：改动面限于校验接线，权限、审计、确认、二次验证不变；代价是两套前端仍保留取值转换，由服务端校验与既有 op 级、网关校验兜底。
- 独立 API 类 kind 在原路由内校验，不强迁到 `/api/change/plan`：不改变执行路径与 #235/#240 边界；代价是 20 个 kind 各加一处请求体到表单值的归一映射。

## 对钱、权限、数据结构、对外协议的影响

- 钱：无。不改计价、计费、额度、分摊逻辑；非法输入不产生计划、变更或落库，合法路径结果不变。
- 权限：无新增或修改权限动作、角色与二次验证范围；新接口复用 kind 现有写动作与额外动作并需会话，路由按现有权限分类登记。
- 数据结构：无库表、列变更，无迁移与回填，不新增审计表；校验失败不写任何行。
- 对外协议：管理面内部接口新增 `GET /api/forms/{kind}` 与 `POST /api/forms/validate`；`POST /api/change/plan` 新增可选请求字段 `form:{kind, values}`；表单校验失败新增 422 `{error:"form_validation_failed", detail, errors:[{field, label, message}]}`，独立写路由校验失败同形状；成功响应与既有错误码、字段不变。不带 `form` 的旧调用保持原有行为与校验；新前端依赖新接口，前后端随同一管理面版本发布。网关公开 API、环境变量、日志字段不变，错误与日志不输出密钥或密码值。

## 回滚

只改管理面后端、前端与测试，无库结构、迁移、存量数据或网关改动。撤回提交并发布上一版管理面镜像即可恢复旧行为，旧前端不依赖新接口，原 op 级与网关校验一直在；管理面单进程同时服务前端与 API，回滚整套镜像也不存在新旧混跑。已落库数据与审计记录不变，无数据回滚，内存中的未应用计划随重启清空。

## 验证映射

| 验收条件 | 验证方式与可观察行为 |
| --- | --- |
| AC-1 | ChatUI 写表单向必填缺失、非法枚举、非数字或越界数字、非法 JSON 等样本提交：服务端在预览/确认前返回 422 与逐字段原因，页面留在表单显示字段错误，未出现预览/确认；核对无计划生成、无变更记录、库与网关前后一致、无重载；合法样本正常进入既有预览/确认并落库。绕过前端直接调用校验接口、计划接口（带或不带表单声明）与独立写接口提交同一批样本：非法均被同一规则拒绝且零变化，合法可进入既有预览。 |
| AC-2 | 同一账号选取 ChatUI 与页面共有的代表写操作（身份对象、密钥、价格或订阅、告警或成本分摊等），分别从两条线提交相同合法/非法样本：字段标签与含义一致，必填、枚举、数字、JSON、范围校验的接受/拒绝与原因类别一致，合法路径结果与审计一致；关闭对话或未配置模型时，页面仍可完成合法操作并进入既有确认与落库。 |
| AC-3 | 按服务端声明的 74 类写表单全量清单逐类（枚举全部表单，不抽样）提交非法样本（空值、错误枚举、越界或非数字、非法 JSON、停用对象预填边界）与合法样本：非法全部在服务端被拒，不生成计划或变更、不改库、不重载，对话、页面、校验接口、计划接口与独立路由不存在跳过完整校验的例外；合法提交保留整行现状（停用对象不被默认启用）并进入既有确认与落库；非表单 op 与既有执行层校验不回归。 |

## 人话讲解

**一句话**：所有写表单在提交时都交给服务端按同一套规则先查一遍，页面和对话给出的字段与拒绝理由一致，查不过就不进预览、不落库。

**打个比方**：以前对话表单和页面表单各有一份手写检查清单，服务端那份最全的清单只在出草稿时翻了一半；现在把服务端清单当成唯一的正式标准，两条线提交前都来对照，计划接口和独立接口也再对一遍，谁都不能跳过。

**具体怎么改**：服务端补齐 74 类表单的完整字段规则，新增只读的字段规格与校验接口，页面表单从规格取字段含义、选项，提交时拿校验结果标到具体输入框；对话表单提交也先调校验，失败就停在表单上提示字段与原因，通过才走原来的预览确认。计划类入口和告警、账号等独立入口在原有权限检查之后、执行之前也调用同一校验，所以绕过前端直接调接口也一样被拒，失败时不生成计划、不改库、不重载，成功走原来的落库和审计链路。页面只依赖管理面接口，对话不可用时照常能用。

**容易混淆的地方**：出表单阶段仍允许草稿不完整，只有提交才要求填全；服务端管的是字段规则，引用是否存在、冲突、最后管理员等业务和最终落库校验仍留在原来的服务层与网关；预填的现状值原样参与提交，停用对象不会因为没填某个字段被默认启用；多步编排页和非表单 op 不在本议题改动范围，原有校验不放宽；没有新增写入口或权限动作。

**总结**：服务端一套字段规则，两条线共用，提交前和入口处各查一次，非法零变化，合法照常预览确认。

## 检索证据

- gh | `gh issue view 237 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body,comments` | GitHub Issue #237 正文、评论与标签 | 当前正文 SHA-256（去末尾换行，与 story-review 同口径）`eb578cce903b955283780a880d898a60b6441a18801ab5b97e43fe6c23fea6b7` 与被审版本一致；盘点评论 8208680769 确认 `validate_values` 仅 propose 阶段 partial 调用、提交链路未接线、两线手写校验 | 2026-12-30
- git | `git log --oneline 0171294b..HEAD -- aigateway-admin/server/chat aigateway-admin/server/system/change_routes.py aigateway-admin/src/lib/chatFormOps.ts aigateway-admin/src/components/app/a2ui aigateway-admin/src/components/app/AgentPanel.tsx aigateway-admin/src/components/app/PlanApplyDialog.tsx` | origin/main `9fd79c2c` | 无相关变更，盘点代码位置与当前 main 一致 | 2026-12-30
- rg | `rg -n "validate_values|partial=True|propose" aigateway-admin/server aigateway-admin/tests` | 仓库管理面后端与测试 | `validate_values` 只被 `write.propose`（partial=True）、`write.validate_values` 包装与单测调用，无 HTTP 路由调用 | 2026-12-30
- 读文件 | `aigateway-admin/server/chat/validation.py:26,561-681,717-732`、`aigateway-admin/server/chat/write.py:203-251`、`aigateway-admin/server/chat/forms/__init__.py` | 仓库管理面后端 | `_field_errors` 做必填、枚举与 3 个整数字段；`KIND_VALIDATORS` 32 项；`WRITE_KIND_ORDER` 74 类；`propose` 用 `partial=True`，`validate_values` 默认完整校验 | 2026-12-30
- 读文件 | `aigateway-admin/server/system/change_routes.py:25-160`、`aigateway-admin/server/auth/permissions.py:280-368` | 仓库管理面后端 | `/api/change/plan` 顺序为会话、权限、`validate_v12_ops`、价格/订阅服务、网关 apply，无表单校验调用；`WRITE_KIND_ACTIONS` 含 74 类权限映射与 `WRITE_KIND_EXTRA_ACTIONS` | 2026-12-30
- 读文件 | `aigateway-admin/src/components/app/a2ui/A2uiSurface.tsx:195-211`、`aigateway-admin/src/lib/chatFormOps.ts:1151`、`aigateway-admin/src/components/app/AgentPanel.tsx:180-186`、`aigateway-admin/src/components/app/PlanApplyDialog.tsx:72`、`aigateway-admin/src/lib/changes.ts:175` | 仓库管理面前端 | A2UI 表单仅做本地必填非空；`chatFormOps` 按 kind 手写校验并拼 ops 或独立动作；`AgentPanel` 与 `PlanApplyDialog` 经 `planChange` 调 `/api/change/plan` | 2026-12-30
- 读文件 | `aigateway-admin/src/components/app/PriceFormSheet.tsx:124-166`、`aigateway-admin/src/components/app/EndpointFormSheet.tsx:162-226`、`aigateway-admin/src/lib/formValidation.ts:1-95`、`aigateway-admin/src/pages/Alerts.tsx:66-111` | 仓库管理面前端 | 页面表单各自手写规则与字段错误；`formValidation.ts` 仅覆盖部分发布类规则；告警页直接调用 `/api/alerts/*` | 2026-12-30
- rg | `rg -n "@router.post\\(\"/api/(alerts|auth/accounts|system/backups|gateway/reload|tracking|subscriptions/lifecycle|costs/allocation|providers/.*/model-sync)" aigateway-admin/server` | 仓库管理面后端 | 20 个独立 API 类写表单对应路由位置：`alerts.py:1450-1614`、`auth/routes.py:579-977`、`routes.py:97`、`gateway_routes.py:90`、`tracking/api.py:560,743,748`、`pricing/routes.py:667,902`、`inventory_routes.py:97` | 2026-12-30
- 读文件 | `aigateway-admin/tests/backend/test_chat_ops_coverage.py:372-564`、`aigateway-admin/tests/backend/test_chat_prefills.py` | 仓库管理面测试 | 已有 `validate_values` 边界单测与整行预填用例，无提交入口全量校验用例 | 2026-12-30
- 参考实现 | 仅核对主检出 `reference/litellm`、`reference/new-api`、`../cc-switch` 目录存在，未读取代码 | 本机参考克隆 | 本议题为管理面内部表单校验接线，无数据面算法或外部协议移植，未引用参考实现 | 2026-12-30
- 外部文档 | 未调用 Context7 或官方文档 | — | 无新增或升级外部库、无第三方协议，只使用仓库现有 FastAPI 与 React | 2026-12-30
