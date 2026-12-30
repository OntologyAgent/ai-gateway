# #38 管理面视觉规范与回归守门测试方案

## 基本信息

- 关联议题：#38（需求，P2，v0.2.4）
- 分支：`OntologyAgent/issue-38-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-38-design`
- 设计文档：不需要设计（理由确认 PASS：https://github.com/OntologyAgent/ai-gateway/issues/38#issuecomment-8212368302 ）
- 测试范围：覆盖 AC-1 至 AC-3。浏览器视觉回归在 1280×900 与 1440×900 逐页覆盖概览 `/`、接入方 `/providers`、模型与路由 `/upstreams`、密钥 `/keys`、变更记录 `/changes`、待重载 `/pending`、熔断与失败 `/health`、系统信息 `/system`、UI 视觉手册 `/ui`：页面无横向溢出、表格容器无横向滚动、表头不截断、表头 10.5px、表格正文 11.5px；UI 手册 12 分区、导航对应、复制反馈、只读与无额外后端依赖；运行时状态表达不只靠颜色，文本对比度 WCAG 2.2 AA（普通 4.5:1、大字号 3:1），状态点/控件边界/焦点环非文本对比度 3:1。原有字阶/颜色/圆角静态守卫保持通过。
- 不测范围：不重做业务功能、路由、权限或后端接口；不新增页面与交互；不测暗色/高对比度主题；不替代产品验收手动走查业务功能；不改既有 `check-ui.mjs`、`check-*.mjs` 与后端测试。
- 测试框架与模拟(Mock)策略：
  - `aigateway-admin/scripts/ui-regression-env.mjs`：自包含临时环境（临时 `admin.db` / `keys.db` / `registry.db` / `usage.db` + 本机假网关 HTTP + 真实 uvicorn 管理面 + Vite 预览 dist + Playwright 本机 Chrome），不访问外网、不读写仓库 `.local/`，退出清理。假网关返回固定版本的快照（`in_sync=false` 覆盖待重载态）、版本、熔断（open/half_open/closed）、结构、配置、模板与选路表；余额查询固定 404，页面不外发请求。
  - `aigateway-admin/scripts/check-ui-visual.mjs`：AC-1/AC-2 浏览器回归。1280 关闭默认右侧抽屉后测量与整页截图；1440 保持默认右侧面板展开（`aside`）测量与截图；输出逐页逐宽度 `report.json`（实测值、失败检查项、退出码非 0）和 18 张截图。
  - `aigateway-admin/scripts/check-ui-a11y.mjs` + `ui-a11y-rules.mjs`：AC-3 运行时检查。浏览器采集可见文本、状态指示、控件边界与焦点样式（计算样式、颜色与背景层）；Node 侧按 WCAG 2.2 合成透明/渐变背景并判定。禁用控件按 WCAG 对非活跃组件豁免并核对带 `disabled` 语义；背景取所有候选中最差对比度。纯函数规则单测 `tests/frontend/uiA11yRules.test.mjs` 注册进 `scripts/check-frontend-pure.mjs`；两支浏览器脚本已注册进 `scripts/run-checks.sh`（先执行 `npm run build`）。

## 逐条 AC 覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | `check-ui-visual.mjs :: AC-1 主要页面 1280/1440 视觉回归`（逐页测量、18 张截图与失败定位） | 自动化浏览器视觉回归：1280×900/1440×900 逐页断言页面横向溢出、内容区溢出、表格容器横向滚动、表头截断、表头/表格正文/单元格字号；失败指出页面、宽度与检查项 | 见失败证据 1）：`/health`@1440 表格容器横向滚动 `729 > 692`；其余 17 组页面×宽度通过；变异验证表头/表格字号回归被拦住 | 见人工验收步骤 1（FM-03、FM-04、FM-09、FM-18、FM-15、FM-16、FM-46、FM-44、FM-54；`verify-app --plan docs/test/38-ui-visual-regression.md --ac AC-1`，证据 `aigateway-admin/.local/verify-app/<run-id>/FM-xx/`） |
| AC-2 | `check-ui-visual.mjs :: AC-2 UI 视觉手册分区、复制反馈与只读回归` | 自动化浏览器回归：1280/1440 断言 12 个分区与导航顺序/文字/锚点对应、分区可见、页面无溢出；点击复制按钮出现「已复制」且剪贴板与代码块一致；仅 GET 且只允许壳层接口、无本地存储变化、无 contenteditable | 基线通过；变异验证（导航文字、已复制反馈、额外接口请求）均被拦住，见失败证据 2） | 见人工验收步骤 2（FM-54；`verify-app --feature FM-54`，证据 `aigateway-admin/.local/verify-app/<run-id>/FM-54/`） |
| AC-3 | `check-ui-a11y.mjs :: AC-3 运行时状态表达与 WCAG AA 对比度检查`；规则单测 `对比度公式：黑白 21:1，常见令牌在白色背景上的判定`、`WCAG 2.2 大字号阈值：24px 或 18.66px 且 >=700；普通文本需 4.5:1`、`透明前景与元素透明度按实际合成色计算对比度`、`渐变与玻璃背景逐层合成，取最差候选背景`、`颜色解析：rgb/rgba/#hex/transparent/color(srgb)/oklab/oklch 与非法值` | 自动化运行时检查 + 规则单测：9 页 1280 采集文本/状态点/控件边界/焦点环计算样式与截图，按 WCAG 2.2 AA 判定非颜色提示、文本 4.5:1（大字号 3:1）、非文本 3:1；失败定位页面与元素；`node --test scripts/check-frontend-pure.mjs` 覆盖规则算法并核对既有静态守卫 | 见失败证据 3）：基线 611 处文本对比度、19 处非文本对比度不达标，页面/元素/比值/样本见报告；变异验证状态点缺文字提示被拦住 | 见人工验收步骤 3（FM-03、FM-04、FM-09、FM-18、FM-15、FM-16、FM-46、FM-44、FM-54；`verify-app --plan docs/test/38-ui-visual-regression.md --ac AC-3`，证据 `aigateway-admin/.local/verify-app/<run-id>/FM-xx/`） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-38-design`；分支 `OntologyAgent/issue-38-design`；本地提交范围：`b54459ac..HEAD`（只含测试方案、浏览器回归与运行时检查脚本、规则与纯函数测试、测试注册；未改实现/设计/需求正文，未推送）。

基线命令（在 `aigateway-admin/` 下，先 `npm run build`）与结果：

1）**AC-1 / AC-2（`AGW_UI_VISUAL_OUT=/tmp/agw-ui-visual-final node scripts/check-ui-visual.mjs`，退出码 1）**：
- AC-1 失败 1 项：`/health` @ 1440（右侧面板默认展开，主区 750px）表格容器横向滚动，`scrollWidth 729 > clientWidth 692`，检查项「表格容器横向滚动」；其余 8 页 × 2 宽度及 `/health`@1280 全部通过。18 张逐页逐宽度截图与逐项测量在 `/tmp/agw-ui-visual-final/report.json`（不入库；证据形式为 `report.json` + `1280-*.png`/`1440-*.png`）。
- AC-2 基线通过：1280/1440 均 12 个分区与导航顺序一致、标题对应、无溢出；点击复制出现「已复制」且剪贴板 432 字符与代码块一致；请求仅 `GET /api/auth/session`、`/api/gateway/status`、`/api/endpoints`、`/api/chat/info`，无写请求、无额外接口、本地存储与地址不变。
- 变异验证（先临时改源码，重新 `npm run build` 后运行，随后 `git checkout --` 还原并重跑确认；`shasum -a 256 -c /tmp/ui-regress-original.sha256` 全部 OK）：
  - `aigateway-admin/src/components/ui/table.tsx` 把 Table 与 TableHead 的字阶临时改为 `--text-control`：AC-1 失败 31 项，含 `/upstreams`、`/keys`、`/changes`、`/health`、`/ui` 的「表头字号 期望 10.5px 实际 12.5px」「表格正文字号/单元格字号 期望 11.5px 实际 12.5px」（两个宽度）；恢复后指纹 `542aca646bdd30251aeb9a115932ecec309bd4da4da1a6de4b182d2c59dab871`。
  - `aigateway-admin/src/pages/UiGuide.tsx` 临时把导航「原则」改「规范」、「已复制」改「复制完成」并在模块加载时 `fetch("/api/ui-guide-extra")`：AC-2 在 1280 与 1440 各失败 3 项（「导航文字不一致 #principles」、「复制交互 未出现已复制」、「后端接口依赖 GET /api/ui-guide-extra」）；恢复后指纹 `4cc156e7fff4347c6795b25a964f383a4388860575cecccf9da19b94c1f00115`。

2）**AC-3 基线（`AGW_UI_A11Y_OUT=/tmp/agw-ui-a11y-final node scripts/check-ui-a11y.mjs`，退出码 1）**：1350 个文本样本中 611 处文本对比度不达标、19 处非文本对比度不达标、0 处颜色唯一表达；13 个禁用控件按 WCAG 豁免且均有 `disabled` 语义。逐页（文本/状态点/控件边界/焦点环）：`/` 51/0/0/0、`/providers` 37/3/0/0、`/upstreams` 43/0/0/0、`/keys` 75/1/6/0、`/changes` 49/0/0/0、`/pending` 26/0/0/0、`/health` 46/0/0/0、`/system` 88/0/1/0、`/ui` 196/3/4/1。主要根因：
- 文本色 `--faint` `#98a3ad` 在玻璃/卡片/侧栏/页面底上 2.21–2.50（需 4.5）、`--muted-foreground` `#78848f` 3.28–3.69（需 4.5）、`--warn` `#a9762a` 3.40–3.95（需 4.5）、`--ok` `#2c7a5a` 在页面底 4.47 及浅绿底 4.06（需 4.5）；涉及侧栏、面包屑、表头、页面说明、状态文字与提示文案。
- 禁用接入方卡片 `opacity-70` 使卡片内文本对比度降到 1.79–3.24（10 处中 9 处）；UiGuide 页签计数 `opacity-70` 降到 2.25（1 处）。
- 非文本：7 个 `--off` `#aab3bc` 状态点 1.98–2.07（需 3）；11 个输入框/下拉/日期选择器边框 `rgba(22,32,43,0.09)` 1.19（需 3）；UiGuide「危险操作」按钮焦点环 `border-destructive/40` 2.06（需 3）。
- 颜色唯一表达基线为 0（状态点均带文字/图标）；变异验证：临时把 `StatusBadge.tsx` 默认标签渲染为空（仅留圆点），重跑退出码 1，`colorOnlyViolations` 从 0 变 3，定位到 `/ui` 状态与徽标分区的 3 个圆点（`bg-ok`/`bg-warn`/`bg-off` 缺文字）；恢复后指纹 `f1076d8fe9f3a5605a71f373c80b1ab6a609df543149b332a12a9aef195f1d80`。

3）**回归与纯函数**：`node --test scripts/check-frontend-pure.mjs` 230 个用例全部通过（含新增 5 个规则用例与既有 `uiTypography`/`uiColorTokens`/`uiRadii` 13 个静态守卫）；新增/修改 JS 经 `oxlint` 无告警。

## 人工验收步骤

只在测试环境或本机联调执行，禁止验收生产。测试环境地址与 slot 以该 Issue 交付评论为准（slot1 管理面 `http://127.0.0.1:8790` / 网关 `http://127.0.0.1:18081`；slot2 按交付评论如 `8792`/`18091`）。验收账号在启动测试环境的同一检出仓库根目录按 `environments.md`「验收账号」明示命令 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 读取后 export `AGW_ADMIN_USER` / `AGW_ADMIN_PASSWORD`，口令不贴评论、日志、截图或提交。先只读预检并保存证据：

```bash
export AGW_ADMIN_BASE=http://127.0.0.1:<slot管理面端口>
export AGW_GATEWAY_BASE=http://127.0.0.1:<slot网关端口>
node aigateway-admin/scripts/verify-app.mjs --feature FM-03,FM-04,FM-09,FM-18,FM-15,FM-16,FM-46,FM-44,FM-54
node aigateway-admin/scripts/verify-app.mjs --plan docs/test/38-ui-visual-regression.md --ac AC-1
```

`verify-app` 证据在 `aigateway-admin/.local/verify-app/<run-id>/FM-xx/`（1280 截图、接口返回、日志，不入库）；浏览器回归脚本在已构建并部署当前 head 的测试环境/本机临时环境上执行，`AGW_UI_VISUAL_OUT` / `AGW_UI_A11Y_OUT` 指定证据目录（不入库），报告 `report.json` 与 `1280-*.png`/`1440-*.png` 为逐页逐宽度证据；失败时退出码非 0 并列出页面、宽度、元素与检查项。口令、Cookie、令牌不写入证据或日志。

1. **AC-1 视觉回归（FM-03、FM-04、FM-09、FM-18、FM-15、FM-16、FM-46、FM-44、FM-54）**：在最新 head 的测试环境（或按上文起临时环境）执行 `cd aigateway-admin && npm run build && AGW_UI_VISUAL_OUT=<证据目录> node scripts/check-ui-visual.mjs`。期望退出码 0，`report.json` 中 9 页 × 2 宽度均 `docOverflow=false`、`scrollContainerOverflow=false`、表格页 `tableCount>0`、`tableContainerOverflow=0`、`clippedHeads=[]`、`tableFonts/headFonts/cellFonts` 分别为 11.5px/10.5px/11.5px；1280 关闭默认右侧抽屉后截图、1440 保持默认右侧面板展开截图，共 18 张。按功能地图逐页人工复核：登录管理面在 1280 与 1440 宽度打开概览、接入方、模型与路由、密钥、变更记录、待重载、熔断与失败、系统信息、UI 视觉手册，确认无页面横向滚动条、表格容器无横向滚动且表头完整（重点复核 1440 右侧面板展开时的熔断与失败表格）；用浏览器开发者工具抽查表格表头 10.5px、单元格 11.5px。通过标准：脚本退出码 0 且上述测量全满足；证据为脚本 `report.json`、18 张截图与 `verify-app` 的 `FM-xx/screenshot-1280.png`、结果 JSON。当前基线 `/health`@1440 失败，修复后需复跑全绿。
2. **AC-2 UI 视觉手册（FM-54）**：同一命令的 AC-2 部分与 `verify-app --feature FM-54`。期望 1280/1440 下 `navCount=12`、`sections` 12 个均可见且顺序/标题与导航一致；点击示例代码「复制」按钮出现「已复制」，剪贴板内容与对应代码块一致（如「页面级页签参考写法」）；无写请求、无额外后端接口依赖（仅壳层 GET）、点击复制不触发请求、页面不跳转且本地存储不变。人工登录管理面打开「UI 手册」（FM-54），按导航逐项点击 12 个分区、点击至少一个「复制」按钮确认反馈与粘贴内容、确认页面只读无保存操作。通过标准：脚本 AC-2 全绿且人工复核 12 分区与复制反馈一致；证据为 `report.json` 的 `ac2.pages`、UI 手册 1280/1440 截图与 `verify-app` 的 `FM-54/` 截图/结果。
3. **AC-3 运行时状态表达与对比度（FM-03、FM-04、FM-09、FM-18、FM-15、FM-16、FM-46、FM-44、FM-54）**：执行 `cd aigateway-admin && npm run build && AGW_UI_A11Y_OUT=<证据目录> node scripts/check-ui-a11y.mjs`。期望退出码 0，`report.json` 的 `failures=[]`、`totals` 中文本/非文本/颜色唯一表达违规均为 0，并包含 9 页计算样式采样计数、禁用控件豁免计数与各页 1280 截图。人工打开概览、接入方、模型与路由、密钥、变更记录、待重载、熔断与失败、系统信息与 UI 视觉手册（FM 同上），核对成功/警告/错误/停用等状态均同时有文字或图标、不仅靠颜色；状态点、输入框/下拉/日期控件边界与按钮/输入框焦点环清晰可辨；对当前基线的不达标项（`--faint`/`--muted-foreground`/`--warn`/`--ok` 文本对比度、禁用卡片 `opacity-70`、`--off` 状态点、控件边框 `rgba(22,32,43,0.09)`、危险按钮焦点环）修复后复跑全绿，并对照修复前后截图与 `report.json` 记录变化，不得放宽阈值。通过标准：脚本退出码 0、报告无违规、人工复核状态与对比度达标；证据为 `report.json`、9 张 1280 截图与 `verify-app` 的 `FM-xx/` 截图/接口返回；同时保留纯函数测试结果（230 通过）与静态守卫（13 通过）。

## 检索证据

- `gh | gh issue view 38 --repo OntologyAgent/ai-gateway --json title,body,labels,comments | Issue #38 正文/AC/审核评论 | 确认 AC-1~AC-3、不需要设计 PASS 与 handoff 重点（补齐浏览器视觉回归、UiGuide 回归、运行时非颜色/对比度检查） | 2026-12-30`
- `rg | rg -n "check-ui|check-frontend-pure|data-slot=\"table|UiGuide|getComputedStyle|StatusBadge" aigateway-admin/scripts aigateway-admin/src aigateway-admin/tests/frontend docs/conventions/frontend.md docs/feature-map.md | 仓库管理面 | 既有 check-ui.mjs 仅覆盖 /upstreams 1280 与 1440 侧栏/菜单；无 /ui 回归与运行时对比度检查；静态守卫 uiTypography/uiColorTokens/uiRadii 已接入 check-frontend-pure；UiGuide 12 分区与复制按钮已实现；前端规范要求状态不只靠颜色、对比度 WCAG AA | 2026-12-30`
- `rg | rg -n "CREATE TABLE IF NOT EXISTS usage_|usage_daily|admin_changes" gateway/src/usage/sink.rs gateway/src/migrate/spec.rs aigateway-admin/scripts/check-onboarding.mjs | 仓库测试夹具与 schema | 确认临时环境建库结构、admin_changes 与 usage 日汇总列，沿用 check-onboarding.mjs 自包含模式 | 2026-12-30`
