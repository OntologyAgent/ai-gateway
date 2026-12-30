# 239 身份模型与密钥写表单整行预填补齐

- 关联议题：#239（需求，P1，v0.3.0）
- 适用规范：[admin-python.md](../conventions/admin-python.md)、[frontend.md](../conventions/frontend.md)、[clean-code.md](../conventions/clean-code.md)
- 预期偏离：无

## 背景与约束

#239 在已实现的身份模型与密钥生命周期写表单上补双线验收。按 `origin/main`（`21448251f773bc68f0120cd9a7fecec8e97b4860`）核对，故事要求的「已有对象整行预填现状」在密钥可用模型表单上有一处实现缺口：

- 页面线「模型」弹窗与密钥编辑抽屉打开时带出当前可用模型（`aigateway-admin/src/pages/Keys.tsx:431`、`aigateway-admin/src/components/app/KeyEditSheet.tsx:38`），提交 `key.set_allowed_models`。
- 对话线 `key_set_allowed_models` 的预填只回显调用参数，不读身份库（`aigateway-admin/server/chat/prefills/v12_prefills.py:97-103`）；对已有密钥出表时 `allowed_models` 恒为空，与同族的 `key_set_note` / `key_set_alias` / `key_set_expiry` / `key_block` 回读现状不一致（`server/chat/prefills/identity_prefills.py:465-524`），也不校验密钥是否存在。用户按表单原样确认会把「不限制」写回去，可能误清已有模型限制。

其余范围已实现：身份对象与成员关系、密钥签发/吊销/轮换/封禁/改备注/别名/到期写表单（`server/chat/forms/identity_forms.py:12-448`、`config_forms.py:14-45,171-243`）、停用对象按行回读 `enabled`（`identity_prefills.py:97-120,226-256,288-303,335-368,403-422`）、表单未带 `enabled` 时按启用处理的边界注释（`server/chat/write.py:6-7`）、对话与页面共用变更计划与应用链路（`src/components/app/PlanApplyDialog.tsx:72-150`、`server/system/change_routes.py:25-172,228-330`）、权限矩阵（`server/auth/permissions.py:280-355`）与敏感操作二次验证（`server/main.py:326-335`、`change_routes.py:252-277`）、一次性明文与对话日志脱敏（`server/chat/logs.py:39-108`）。

约束按故事「不做什么」：不改数据模型与归属规则，不改权限矩阵与角色，不新增写操作或字段，不改页面表单布局与确认卡样式，不改敏感二次验证策略（治理类补齐按 #240），不改「主体」旧术语归档文档。

## 方案

### 对话表单预填补齐

修改 `server/chat/prefills/v12_prefills.py` 的 `prefill_key_set_allowed_models`，按 `id` 用既有管理面只读连接读身份库 `virtual_keys` 的现状，沿用 `identity_prefills.py` 的读行、列探测与失败关闭口径：

- 未给 `id`：保持「要给密钥编号」。
- 密钥不存在：拒绝出表「没有这把密钥：<id>」，与 `key_set_note` / `key_set_alias` / `key_set_expiry` / `key_block` 一致。
- 身份库未接、不可读或读取出错：返回明确中文原因，失败关闭。
- `allowed_models` 列不存在：提示先运行 `admin migrate --keys <path>` 补齐（沿用别名、封禁、到期列的缺列口径），不静默当作不限，也不自动迁移。
- 列值为 NULL 或空串：预填空串（不限）。合法 JSON 字符串数组：按 `, ` 连接成表单文本，与现有模型文本格式化口径一致（`identity_prefills.py:76-87`、`server/usage/routes.py:41-51`）。坏 JSON 或非字符串数组：返回明确格式错误，失败关闭，不把坏值显示为「不限」。
- 调用参数显式带 `allowed_models`（列表或字符串）时仍以参数为准；未带时回读现状。保留现有工具调用与预填测试的参数透传语义。

表单字段、文案与前端动作构建不改：`server/chat/forms/v12_forms.py:81-92` 已有 `allowed_models` 字段，`src/lib/chatFormOps.ts:913-918,1079` 已把逗号分隔文本拼成 `key.set_allowed_models`，预填值经现有表单规格回显。

### 其余范围不改

身份模型、权限、停用状态保留、二次验证、一次性明文与日志脱敏均按现状验收。停用对象预填已经回读布尔值，缺口只在测试断言，由测试方案补强。文档与少量界面文案残留「主体」等旧术语，按故事不做什么不改归档文档；测试与实现按当前用户/团队/项目/Agent 模型命名，不触发设计。

## 取舍

- 服务端预填补齐，不在前端补读：与其余密钥与身份写表单一致，两条线读同一身份库同一列，避免两套读取口径。代价是对话表单多一次本地只读查询。
- 缺密钥、缺列、坏值失败关闭，不按空串（不限）处理：空串在 `key.set_allowed_models` 表示清除限制；静默回退会让人误以为现状是不限，确认后改掉密钥可用范围。
- 参数优先于库现状：保留工具显式指定值的语义与既有调用兼容；只在省略时回填现状。
- 不新增只读 `key_prefix` 字段，不改表单文案与布局：遵守故事「不新增写操作或字段」「不改页面表单布局」；现有 `id` 字段足以识别目标密钥。

## 对钱、权限、数据结构、对外协议的影响

- 钱：无计价、计费、配额与额度变化。
- 权限：无新增或修改动作、角色与数据范围；`key_set_allowed_models` 仍归 `key.write`，计划与应用仍走同一权限矩阵与数据范围校验（`server/system/change_flow.py:418-442`）。预填只读身份库，沿用既有管理面只读连接。敏感操作二次验证策略不变（`key.set_allowed_models` 不在 `SENSITIVE_CHANGE_OPS`，维持现状）。
- 数据结构：无库表、列、迁移与存量数据变化；只读现有 `virtual_keys.allowed_models`，缺列时报迁移提示，不自动迁移。
- 对外协议：管理面 HTTP 接口、变更计划与应用请求/响应形状、错误码、环境变量与日志字段不变。对话工具 `propose_key_set_allowed_models` 响应形状不变，预填值为当前可用模型；缺密钥、缺列、坏值时走既有工具错误结果（`ok: false` 与中文原因），不新增字段与错误码。

## 回滚

撤回本提交即可恢复旧预填行为：对话表单不再回读可用模型，缺密钥时仍出空表。预填只读不写库，无数据库变更、迁移与部署顺序要求；已落库的密钥与审计不受影响。

## 双线操作设计检查

- 对话路径：管理面对话(ChatUI) 调 `propose_key_set_allowed_models` → `server/chat/write.py:226-246` 的 `propose` → 预填读身份库当前 `allowed_models` → 智能体界面协议(A2UI) 表单回显现状 → 提交由 `src/lib/chatFormOps.ts:913-918` 组装 `key.set_allowed_models` → 共用 `PlanApplyDialog` 调 `/api/change/plan` 与 `/api/change/apply` → 网关二进制 `admin apply` 落库与审计。
- 页面路径：密钥页「模型」弹窗（`Keys.tsx:431,540-565`）与密钥编辑抽屉（`KeyEditSheet.tsx:38,76-80`）已回填当前 `allowed_models`，提交相同操作到同一 `PlanApplyDialog` 与 `/api/change/plan`、`/api/change/apply`。
- 共用校验、权限、审计：两条线共用操作形状、`server/system/catalog_governance.py:1344-1356` 的可用模型存在性校验、`change_flow.py:418-442` 的权限与范围判定、`change_routes.py:252-277` 的二次验证与落库审计；不新开旁路。对话不可用时页面照常可完成。本次只把对话线预填读库口径对齐页面线，不改页面交互、字段与布局。

## 验证映射

验证方式与测试名由测试工程师在 `docs/test/239-*.md` 测试方案确定；本表只写落点与可观察行为。

| 验收条件 | 验证方式与可观察行为 |
| --- | --- |
| AC-1 | 不改实现。双线分别新建、修改、停用、启用、删除用户/团队/项目/Agent/组织及成员关系；编辑已有停用对象时验证表单回显停用状态，仅改展示名提交后仍停用，显式启用才启用；删除与约束冲突由后端拒绝并在确认界面显示原因；对照页面与对话结果、落库前后数据与审计。 |
| AC-2 | 对话表单打开已有密钥的可用模型操作时回显当前 `allowed_models`（与页面一致）；不存在密钥、缺 `allowed_models` 列、坏值显式拒绝且不出空表；显式传入 `allowed_models` 仍按参数预填。双线完成签发、吊销、轮换并设宽限期、封禁/解封、改备注/别名/到期/可用模型；停用、封禁、已过期密钥轮换被拒；敏感操作二次验证按现状；一次性明文只在当次结果展示且历史与日志检索无命中；取消零变化、审计一致。 |
| AC-3 | 按各内部角色核对页面与对话写表单可见性及直接调用拒绝；对照页面与对话的停用对象预填、密钥可用模型预填；验证敏感操作二次验证不被绕过；既有身份与密钥读工具、页面行为不回归。 |

## 人话讲解

**一句话**：在对话里改密钥可用模型时，表单原来不会带出这把密钥现在的模型名单，补上后和页面一样先显示现状，避免用户没填就确认把限制清空。

**打个比方**：页面像编辑一张已经写好内容的表格，打开就能看到原来的值；对话表单原来像一张空白表格，只写了个编号，用户直接点确认，就等于把「可用模型」改成了「不限制」。现在对话表单也会先去查当前值再填进表里。

**具体怎么改**：对话表单出表前按密钥编号查身份库，把 `allowed_models` 当前名单按逗号填进表单；密钥不存在、身份库没接、缺这一列或列里的值损坏时直接说明原因，不出一张看起来像「不限制」的空表。调用时明确传入名单的，仍以传入值为准。页面、权限、二次验证、写库和审计链路都不动。

**容易混淆的地方**：空字符串本来就表示「不限制」，所以「查不到」不能当成空字符串返回；缺密钥和缺列要报错。显式传参是工具预填的既有用法，保留参数优先。停用对象的预填本来就正确，缺的只是测试断言；文档里残留的「主体」字样不在本故事改。

**总结**：只补齐对话表单的可用模型预填读现状与失败关闭，让两条线预填一致，不碰权限、数据结构、写库与页面样式。

## 检索证据

- gh | `gh issue view 239 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body,comments` | GitHub Issues | #239 正文 SHA-256 `bbc03955f8112b98d98ac95e6d2435c7eba286e34e254004ad9d26c917d32c77`（与 story-review 绑定一致；`gh` 原样响应无尾换行 `a4a127ea3fcc9ad0cfa598083dcd5c538807c62cd268af8c02d8cb977eb1f8e1`）；盘点评论 `8208682023` 结论为已实现，仅有旧术语残留与少量预填断言缺口；审核评论 `8208982412` 为 story-review PASS | 2026-12-30
- git | `git fetch origin main && git rev-parse origin/main` | 仓库主线 | `origin/main` = `21448251f773bc68f0120cd9a7fecec8e97b4860`（本次核对基线） | 2026-12-30
- 读文件 | `aigateway-admin/server/chat/prefills/v12_prefills.py:97-103`；`aigateway-admin/server/chat/forms/v12_forms.py:81-92` | 管理面后端 | `prefill_key_set_allowed_models` 只回显参数，不读身份库、不校验密钥存在；表单已有 `allowed_models` 字段 | 2026-12-30
- 读文件 | `aigateway-admin/src/pages/Keys.tsx:431,540-565`；`aigateway-admin/src/components/app/KeyEditSheet.tsx:38,76-80` | 管理面前端 | 页面密钥「模型」弹窗与编辑抽屉打开时带出 `row.allowed_models` 并提交 `key.set_allowed_models`，与对话预填不一致 | 2026-12-30
- 读文件 | `aigateway-admin/server/chat/prefills/identity_prefills.py:39-87,97-120,226-256,288-303,335-368,403-422,465-524`；`aigateway-admin/server/usage/routes.py:41-51` | 管理面后端 | 身份写表单整行预填回读当前行与 `enabled`；密钥后缀表单回读现状并失败关闭；`allowed_models` 列存 JSON 数组文本、NULL 或坏值按不限；密钥状态预填回读现状 | 2026-12-30
- 读文件 | `aigateway-admin/server/chat/write.py:6-7,226-246`；`aigateway-admin/src/lib/chatFormOps.ts:85-86,929-1073` | 管理面后端与前端 | 注释写明整行替换必须带出整行，否则停用对象会被默认值重新启用；`propose` 只出表单与预填；对话表单按字段组装操作，`enabled` 取表单值 | 2026-12-30
- 读文件 | `aigateway-admin/src/components/app/PlanApplyDialog.tsx:72-150`；`aigateway-admin/server/system/change_routes.py:25-172,228-330`；`aigateway-admin/server/system/change_flow.py:418-442`；`aigateway-admin/server/auth/permissions.py:280-355,525-542`；`aigateway-admin/server/main.py:326-335` | 管理面后端与前端 | 页面与对话共用计划/应用链路、权限矩阵、敏感操作二次验证与审计；`key_set_allowed_models` 归 `key.write` | 2026-12-30
- 读文件 | `aigateway-admin/server/system/catalog_governance.py:1344-1356`；`aigateway-admin/server/chat/logs.py:39-108` | 管理面后端 | `key.set_allowed_models` 的模型存在性校验与失败关闭；对话日志敏感键与密钥明文模式统一脱敏 | 2026-12-30
- 读文件 | `aigateway-admin/README.md:464,486,541-542,578-587`；`aigateway-admin/server/chat/forms/config_forms.py:35`；`aigateway-admin/server/chat/tools.py:50-62`；`aigateway-admin/server/chat/a2ui.py:153-160` | 管理面文档与展示 | 「主体」旧术语残留于说明、表单文案与密钥表列头；按故事不做什么不改归档文档，测试与实现按当前模型命名 | 2026-12-30
- git | `git log -S 'prefill_key_set_allowed_models' --oneline origin/main -- aigateway-admin` | 仓库历史 | 该预填随 V1.2.1 引入并延续至今，无回读现状的实现或约定 | 2026-12-30
- 参考实现 | 主检出 `reference/litellm`、`reference/new-api` | 本机参考克隆 | 未核对：本设计只补管理面表单预填读库，不移植或引用参考实现代码 | 2026-12-30
