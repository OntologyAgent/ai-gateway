# #195 新建接入方向导模板分页签测试方案

## 基本信息

- 关联议题：#195（需求，P2，v0.3.0；已实现补验收）
- 分支：`OntologyAgent/issue-195-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-195-design`
- 设计文档：不需要设计（Issue 正文已写明理由）
- 测试范围：AC-1、AC-2。前端模板分组纯函数与真实内置模板目录核对（官方 / 云厂商 / 聚合网关分页签、数量、「其他模板」、每个模板只出现一次、`custom` 与缺分类/未知分类兜底、`kimi-coding`/`minimax-coding` 可选）；向导第一步页签与「其他模板」渲染、点选进入第二步、既有预览确认链路与返回/关闭接线；`config.write` 权限门控；`/api/presets` 空目录、空分类、加载失败（网络异常、404、401、500、502、503）的可读提示、自定义模板回退与可继续操作；管理面 provider 写权限与管理面权限矩阵回归；数据面内置模板目录校验回归。
- 不测范围：不改模板内容、模板校验、服务端创建规则与权限，不改向导第二步的模型/订阅/确认流程（AC 明确不做）；不测数据面选路、计费、额度与对话线；不重复验证 #351 订阅模型范围、#352 MCP 桥接治理、#120 表单与对话一致性；不测真实外部网络与生产环境。
- 测试框架与模拟(Mock)策略：
  - `aigateway-admin/tests/frontend/providerWizardTabs.test.mjs`：`node --test` 纯函数测试 + 源码接线断言，注册进 `scripts/check-frontend-pure.mjs`。纯函数直接导入 `src/lib/presets.ts` 的 `groupPresetsForWizard` 与 `fetchPresets`；内置模板目录直接读取 `gateway/provider-presets.json` 动态推导期望分类，不硬编码全局模板总数；`fetchPresets` 通过临时替换 `globalThis.fetch`（网络异常与 401/404/500/502/503 响应）与临时 `globalThis.window.dispatchEvent` 验证，用例结束恢复；React 组件不在本进程渲染，页签/空态/权限/第二步接线按 `WizardTemplateStep.tsx`、`ProviderWizard.tsx`、`Providers.tsx` 源码断言（沿用 `tests/frontend/presets.test.mjs`、`formChatParity.test.mjs` 做法），页面交互与截图由人工验收步骤覆盖。
  - 管理面后端回归（不改测试）：`aigateway-admin/tests/backend/test_provider_credential_forms.py` 使用临时库与路由测试，核对 `provider.upsert`/`provider.set_secret` 要求 `config.write`、无权限角色变更计划被拒绝。
  - 数据面网关回归（不改测试）：`gateway/src/presets.rs` 内置模板目录校验与 14 个模板声明，使用独立 `CARGO_TARGET_DIR=/tmp/uat195-target`，不与共享构建目录或其他工作树互相覆盖。
  - 浏览器回归脚本（既有，不修改）：`scripts/check-providers.mjs`（三页签、分类归属、`custom` 在「其他模板」、`kimi-coding` 点选进第二步）、`scripts/check-permissions.mjs`（无 `config.write` 账号看不到「新增接入方」）；`verify-app` 的 `FM-06`/`FM-07` 提供页面预检与截图。

## 逐条验收条件（AC）覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | 前端 `AC-1 模板目录按官方 / 云厂商 / 聚合网关分页签且每个模板只归入一个分类`、`AC-1 向导第一步渲染三个页签、数量与其他模板区域，点模板卡片进入第二步并保留预览确认链路`、`AC-1 无 config.write 权限不显示新增接入方入口，向导只从权限门控按钮打开`；既有回归 `check-providers.mjs`（三页签、分类归属、`custom` 归类、订阅模板进第二步）、`check-permissions.mjs`（无权限看不到「新增接入方」）、后端 `test_ac3_set_secret_permission_matrix_sensitive_op_and_chat_tool_guard`、`test_ac3_unprivileged_roles_cannot_plan_provider_writes` | 自动化前端纯函数与源码接线（真实模板目录动态分桶、唯一归类、页签与数量渲染、其他模板区域与卡片点选、`setStep(2)` 与预览确认链路、`canWrite` 门控）+ 既有后端权限矩阵与浏览器回归 | 见失败证据 1）2）：三条新增用例基线通过，5 处临时变异均被对应断言拦住；无权限入口与权限拒绝另有既有脚本与后端用例守卫 | 见人工验收步骤 1（`FM-06`、`FM-07`；`node aigateway-admin/scripts/verify-app.mjs --plan docs/test/195-wizard-template-tabs.md --ac AC-1`，或 `--feature FM-06,FM-07`；证据 `aigateway-admin/.local/verify-app/<run-id>/FM-06/`、`FM-07/`） |
| AC-2 | 前端 `AC-2 空分类页签显示明确空态而不渲染空卡片，其他分类仍可切换`、`AC-2 模板目录为空时第一步显示明确空态而不误导为空白`（当前预期 RED，空态实现阶段补齐）、`AC-2 模板目录加载失败给出可读提示并回退自定义模板，不阻断进入第二步与关闭返回`；既有 `presets.test.mjs` 分组与容错用例 | 自动化前端纯函数与 `fetchPresets` mock（空分类/全空分类分桶、空目录 `kind:"ok"`、网络异常与 404/401/500/502/503 可读提示及未授权事件、`custom` 回退、关闭与返回接线）+ 空态源码断言 + 人工验收 | 见失败证据 1）：模板目录为空用例当前 RED（缺独立空态分支与文案）；其余两条基线通过，变异 2/4/5 均被对应断言拦住 | 见人工验收步骤 2（`FM-06`；`node aigateway-admin/scripts/verify-app.mjs --plan docs/test/195-wizard-template-tabs.md --ac AC-2`，或 `--feature FM-06`；证据 `aigateway-admin/.local/verify-app/<run-id>/FM-06/` 截图与接口返回） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-195-design`；分支：`OntologyAgent/issue-195-design`；本地提交范围：`7ed2c1a0..HEAD`（只含测试方案、失败测试与测试注册，未改产品代码、设计或需求正文，未推送）。

1）前端测试（新增 6 个用例，`aigateway-admin/tests/frontend/providerWizardTabs.test.mjs`）：

- 基线：`cd aigateway-admin && node --test scripts/check-frontend-pure.mjs`：新增前 290 个用例全部通过；加入本文件后 296 个用例，295 通过、1 失败。
- 预期 RED：`AC-2 模板目录为空时第一步显示明确空态而不误导为空白` 失败于 `aigateway-admin/tests/frontend/providerWizardTabs.test.mjs:183`，`AssertionError [ERR_ASSERTION]: 模板目录为空（kind=ok 且无模板）时需有独立空态分支`。`fetchPresets` 对 `200 {"presets":[]}` 已正确返回 `{kind:"ok",presets:[]}`；缺口在 `WizardTemplateStep.tsx` 对 `presetsState.kind === "ok"` 且无模板时只显示底部说明，没有明确空态。实现补齐约定：空目录时展示 `data-testid="wizard-template-empty"` 且文案包含「模板目录为空」，不渲染模板卡片，可正常关闭/返回。其余 5 个新增用例基线通过。
- 运行命令：`cd aigateway-admin && node --test --test-name-pattern="AC-2 模板目录为空" tests/frontend/providerWizardTabs.test.mjs`（退出码 1）。

2）变异验证（临时改产品源码后运行 `cd aigateway-admin && node --test --test-name-pattern=<对应用例> tests/frontend/providerWizardTabs.test.mjs`，随后从备份还原并核对 `sha256sum`，产品源文件全部与修改前一致）：

- `aigateway-admin/src/lib/presets.ts` 把 `buckets[key].push(preset);` 改为 `buckets.official.push(preset);` → `AC-1 模板目录按官方 / 云厂商 / 聚合网关分页签且每个模板只归入一个分类` 失败：`AssertionError: dashscope 应归入 cloud`；恢复后指纹 `050254094fc84b242a9048423d3f2612da443a227cca4aac101ffe352522b3a7`。
- `aigateway-admin/src/components/app/provider-wizard/WizardTemplateStep.tsx` 把「这个分类还没有模板」改为「暂无模板」 → `AC-2 空分类页签显示明确空态而不渲染空卡片，其他分类仍可切换` 失败：`空分类展示明确空态而不是空卡片网格`；恢复后指纹 `0eef6ad693585901680cda592d2ec8710c12e251ad9b626948fface33b8ec061`。
- `aigateway-admin/src/pages/Providers.tsx` 把第一个 `{canWrite ? (` 改为 `{true ? (` → `AC-1 无 config.write 权限不显示新增接入方入口，向导只从权限门控按钮打开` 失败：`所有打开向导的按钮都位于 canWrite 条件内`；恢复后指纹 `c62dec1584a71f1be49efa58044d77331817dde64d142b6e6c03aba0e6016354`。
- `aigateway-admin/src/lib/presets.ts` 把 404 提示「这版网关还没有模板目录，升级网关后出现；现在只能走自定义」改为「模板不可用」 → `AC-2 模板目录加载失败给出可读提示并回退自定义模板，不阻断进入第二步与关闭返回` 失败：`actual: { kind: 'unavailable', detail: '模板不可用' }` 与期望不一致；恢复后指纹 `050254094fc84b242a9048423d3f2612da443a227cca4aac101ffe352522b3a7`。
- `aigateway-admin/src/components/app/ProviderWizard.tsx` 把回退 `[CUSTOM]` 改为 `[]` → 同一条加载失败用例失败：`模板目录加载失败时回退自定义模板`；恢复后指纹 `3dcae2860556ffaaddadc82e5727de70efe1ec3141076e7c8b2771820a7e2ec0`。

3）管理面后端权限回归（历史能力守卫，当前通过）：`cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_provider_credential_forms`，7 个用例通过（17.562s）；覆盖 `provider_upsert`/`provider_set_secret` 映射 `config.write`、`cost_admin`/`internal_readonly` 变更计划被 403 `config.write` 拒绝、`ops` 允许。

4）数据面网关回归（历史能力守卫，当前通过）：`cd gateway && CARGO_TARGET_DIR=/tmp/uat195-target cargo test --locked --bin ai-gateway-passthrough presets::tests`，21 个用例全部通过（`presets::tests`，776 个被过滤；编译耗时 15m42s，独立 target 目录未复用共享构建产物）；含 `the_shipped_catalog_is_valid`、`shipped_catalog_declares_balance_for_every_preset`、`shipped_catalog_labels_every_vendor` 等内置模板目录与 14 个模板校验。

## 人工验收步骤

只在测试环境或本机联调执行，禁止验收生产。管理面地址、网关地址、slot 编号与镜像以运维交付评论为准（slot1 管理面 `http://127.0.0.1:8790` / 网关 `http://127.0.0.1:18081`；slot2 按交付评论如 `8792`/`18091`）。验收账号在启动测试环境的同一检出（工作树）仓库根目录按 `docs/environments.md`「验收账号」命令 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 读取 `UAT_ADMIN_LOGIN`/`UAT_ADMIN_PASSWORD`（口令不贴聊天、评论、截图或提交）；另准备一个无 `config.write` 权限的账号（内部只读或成本管理员，由测试工程师用既有账号流程在测试环境准备）。证据保存在 `aigateway-admin/.local/verify-app/<run-id>/FM-06/`、`FM-07/`（截图、接口返回、日志，不入库；口令、Cookie、令牌不写入证据或日志）。**前提数据**：测试环境网关模板目录可读，先记录 `GET /api/presets` 返回作为分类对照基线。

1. **AC-1 页签分组、其他模板、进入第二步、权限与既有流程（FM-06、FM-07）**：先在仓库根目录执行 `node aigateway-admin/scripts/verify-app.mjs --plan docs/test/195-wizard-template-tabs.md --ac AC-1`（或 `--feature FM-06,FM-07`）保存向导第一步/第二步预检截图与结果（`FM-06/`、`FM-07/`）。用平台管理员或运维账号登录管理面 → `/providers` → 点「新增接入方」打开向导第一步。期望：抽屉标题「新建接入方」与「（1/2）」；显示「官方」「云厂商」「聚合网关」三个页签及各自数量，数量与 `GET /api/presets` 中对应 `category` 的模板数一致；依次切换三个页签，各面板卡片只包含对应分类模板且同一模板不在其他页签重复出现；「其他模板」区域包含 `custom` 以及任何缺分类/未知分类模板，且不在三个分类页签内；官方页签可直接点选 `kimi-coding`、`minimax-coding` 卡片。点击任一模板卡片（含 `kimi-coding` 或 `minimax-coding`）期望进入第二步并显示「（2/2）」、编号/展示名/密钥字段、「所属订阅」「要开通的模型」与「预览变更」入口；点「换个模板」返回第一步；验证不提交，直接关闭抽屉可正常关闭。保存各页签、其他模板、第二步与返回后的截图，保存 `GET /api/presets` 响应 JSON（脱敏）与页签/卡片对照表。权限：用无 `config.write` 权限账号登录 → `/providers` 看不到「新增接入方」按钮，不能打开写向导（截图）；如直接调变更计划/应用接口写入 provider，返回 403 且 `action` 为 `config.write`（保存脱敏响应，或引用自动化权限用例结果）。如环境允许，再执行既有 `scripts/check-providers.mjs` 与 `scripts/check-permissions.mjs` 作回归。通过标准：三页签分类、数量与 `GET /api/presets` 对照一致，每个模板只出现一次，`custom` 在「其他模板」，订阅模板可选入第二步，无权限账号看不到入口且服务端拒绝，既有预览确认流程无变化；证据为上述截图、接口返回与 `FM-06/`、`FM-07/` 预检产物。

2. **AC-2 空分类、模板目录为空与加载失败（FM-06）**：执行 `node aigateway-admin/scripts/verify-app.mjs --plan docs/test/195-wizard-template-tabs.md --ac AC-2`（或 `--feature FM-06`）保存正常目录预检证据。在测试环境用 Playwright 对 `/api/presets` 做请求拦截（参考 `scripts/check-providers.mjs` 的 `page.route` 做法，或由运维提供可控假网关），不改产品代码与生产数据，逐场景打开向导第一步并保存截图与拦截响应：
   - 空分类：返回只含部分分类的模板（例如仅云厂商模板，或仅 `custom`），切换到无模板页签期望显示「这个分类还没有模板」且不渲染空卡片；其他有模板页签仍可切换与点选；关闭与返回正常。证据 `FM-06/AC-2-empty-category.png` 与 `FM-06/presets-partial.json`。
   - 模板目录为空：返回 `200 {"presets":[]}`。期望（实现补齐后）：第一步显示明确空态 `data-testid="wizard-template-empty"` 且文案包含「模板目录为空」，不渲染模板卡片，不显示误导性的空页签卡片，仍可关闭与返回。证据 `FM-06/AC-2-empty-catalog.png` 与 `FM-06/presets-empty.json`。**当前实现此场景只有底部说明，属实现阶段补齐缺口，补齐前判不通过。**
   - 加载失败：分别返回 `404`、`500 {"error":"gateway_unreachable"}`、`502` 与网络中断（请求被中止），期望第一步顶部出现可读提示（分别如「这版网关还没有模板目录，升级网关后出现；现在只能走自定义」「网关不可达，模板目录读不到」「管理面不可达，模板目录读不到」），「其他模板」中出现并可选「自定义」模板进入第二步，向导关闭与返回不受分类状态阻断。证据 `FM-06/AC-2-load-failure-*.png` 与对应响应 JSON。
   - 通过标准：空分类不出现空卡片且给出明确空态，空目录有明确空态文案，加载失败提示可读且自定义回退可选、可继续进入第二步与关闭返回；证据为各场景截图与响应 JSON。验证完成后清除请求拦截，恢复测试环境原始模板目录。
