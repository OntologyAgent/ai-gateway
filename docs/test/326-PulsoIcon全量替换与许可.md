# #326 管理面图标换成带动效的 PulsoIcon 测试方案

## 基本信息

- 关联议题：#326（技术债，P2，v0.2.3）
- 分支：`OntologyAgent/issue-326-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-326-design`
- 设计文档：不需要设计（需求设计QA 审核 PASS：https://github.com/OntologyAgent/ai-gateway/issues/326#issuecomment-8227321816 ，被审正文 SHA-256 `38e5fed03e…`）
- 测试范围：覆盖 AC-1 至 AC-8。管理面图标从 `lucide-react` 全量替换为 `pulsoicon-react@7.0.0`（动效运行时 `motion@^12.43.0`），源码无旧图标库引入/类型/类名混用；除加载类 `Loader2` 与「新增」加号 `Plus` 外保留 PulsoIcon 自带悬停/键盘聚焦动效并在减少动态时不播放；布局尺寸与点击行为不变；仓库与构建产物/镜像随附完整第三方许可声明。
- 不测范围：不改图标以外界面样式/字阶/颜色/间距（归 #38）；不测新图标库自身动画实现与性能/首屏体积（已接受代价）；不测后端接口、权限、数据结构、配置；不新增 Playwright 浏览器自动化框架改造，动效/布局/点击/减少动态由真实浏览器人工验收 + `verify-app` 页面证据核对。
- 测试框架与模拟(Mock)策略：
  - 纯函数/源码静态契约：`aigateway-admin/tests/frontend/pulsoIconMigration.test.mjs`（已登记进 `scripts/check-frontend-pure.mjs`，随 CI 运行）。扫描 `src/` 全部 `.ts/.tsx/.css` 与 `package.json`、`Dockerfile`、`vite.config.ts`；不硬编码图标总数，按依赖声明、import 来源、JSX 属性与许可文本特征断言，避免其他 PR 新增文件/图标导致易漂移计数返工。
  - 运行态验证：真实浏览器（Playwright Chrome）在测试环境按 `feature-map.md` 与 verify-app 页面核对悬停/键盘聚焦动效、减少动态、布局尺寸、点击/键盘操作与两处例外；证据输出 `aigateway-admin/.local/verify-app/<run-id>/` 与 `manual-326/`，不写入口令/Cookie。

## 逐条 AC 覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | `AC-1 全量替换不混用：依赖切到 pulsoicon-react@7.0.0 与 motion，源码无 lucide-react 引入或 LucideIcon 类型` | 自动化纯函数/源码静态测试（`node --test tests/frontend/pulsoIconMigration.test.mjs`，CI `scripts/check-frontend-pure.mjs` 运行） | 见失败证据 1） | 见人工验收步骤 1（`FM-01`、`FM-04`、`FM-11`、`FM-24`、`FM-44`；`verify-app --feature FM-01,FM-04,FM-11,FM-24,FM-44`） |
| AC-2 | `AC-2/AC-5 动效默认保留：除 Loader 与 Plus 例外外，图标 JSX 不得关闭自带动效，依赖含 motion 运行时` | 自动化源码静态测试 + 真实浏览器悬停/键盘聚焦人工验收 | 见失败证据 1） | 见人工验收步骤 2（`FM-01`、`FM-04`、`FM-11`） |
| AC-3 | `AC-3/AC-4 布局与点击 guard：图标沿用 className/strokeWidth，不新增内联尺寸/定位样式或事件拦截` | 自动化源码静态测试 + 真实浏览器矩形测量对照人工验收 | 见失败证据 1） | 见人工验收步骤 2（`FM-04`、`FM-11`、`FM-24`） |
| AC-4 | `AC-3/AC-4 布局与点击 guard：图标沿用 className/strokeWidth，不新增内联尺寸/定位样式或事件拦截` | 自动化源码静态测试 + 真实浏览器点击/键盘激活人工验收 | 见失败证据 1） | 见人工验收步骤 2（`FM-01`、`FM-04`、`FM-11`、`FM-44`） |
| AC-5 | `AC-2/AC-5 动效默认保留：除 Loader 与 Plus 例外外，图标 JSX 不得关闭自带动效，依赖含 motion 运行时` | 自动化源码静态测试（不全局禁用自带动效）+ 真实浏览器 `reducedMotion=reduce` 人工验收 | 见失败证据 1） | 见人工验收步骤 3（`FM-01`、`FM-04`、`FM-11`） |
| AC-6 | `AC-6 加载类图标关闭自带动效：所有 Loader2/LoaderCircle JSX 必须传 animated={false} 或 autoAnimated={false}` | 自动化源码静态测试 + 真实浏览器加载态悬停/聚焦人工验收 | 见失败证据 1） | 见人工验收步骤 4（`FM-01`、`FM-11`） |
| AC-7 | `AC-7 「新增/新建」加号关闭自带动效：Plus JSX 必须传 animated={false} 或 autoAnimated={false}` | 自动化源码静态测试 + 真实浏览器新增/新建按钮悬停/聚焦人工验收 | 见失败证据 1） | 见人工验收步骤 4（`FM-04`、`FM-11`、`FM-01`） |
| AC-8 | `AC-8 第三方许可声明完整入仓：含 PulsoIcon 与 motion 系依赖及完整 MIT 文本`、`AC-8 许可声明随构建产物或镜像分发：Dockerfile/Vite/静态目录至少一处打包，dist 存在时须随附副本` | 自动化源码/仓库文件测试 + `npm run build` 产物与镜像人工核对 | 见失败证据 1） | 见人工验收步骤 5（`FM-44` 系统信息页作为管理面可用性核对；许可以仓库/产物/镜像命令证据为准） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-326-design`；分支：`OntologyAgent/issue-326-design`；本地提交范围：`7ed2c1a0..HEAD`（只含测试方案、失败测试与 `scripts/check-frontend-pure.mjs` 登记行，未改实现、未推送）。

1）实现缺失导致的失败（新行为断言）：

- 命令（在 `aigateway-admin/` 下）：`node --test tests/frontend/pulsoIconMigration.test.mjs`（或 `node --test scripts/check-frontend-pure.mjs` 全量纯函数单测）。
- 基线结果：7 个用例全失败（0 passed / 7 failed）：
  - `AC-1 全量替换不混用…`：`package.json` dependencies 缺 `pulsoicon-react@7.0.0` 与 `motion`，且 `src/` 仍有 77 个文件从 `lucide-react` 引入并有 `LucideIcon` 类型（断言报 `AssertionError: package.json dependencies 应声明 pulsoicon-react@7.0.0`）。
  - `AC-2/AC-5 动效默认保留…`：`AssertionError: 应声明 motion 动效运行时依赖`（同时无 `pulsoicon-react` 图标 JSX）。
  - `AC-6 加载类图标关闭自带动效…`：`AssertionError: 应存在从 pulsoicon-react 引入的加载类图标（Loader2/LoaderCircle）`。
  - `AC-7 「新增/新建」加号关闭自带动效…`：`AssertionError: 应存在从 pulsoicon-react 引入的 Plus 图标`。
  - `AC-3/AC-4 布局与点击 guard…`：`AssertionError: 应存在 pulsoicon-react 图标 JSX`。
  - `AC-8 第三方许可声明完整入仓…`：`AssertionError: 仓库应新增 THIRD_PARTY_NOTICES.md（或 public/ 下同名文件）`。
  - `AC-8 许可声明随构建产物或镜像分发…`：`AssertionError: 仓库应新增 THIRD_PARTY_NOTICES.md`。
- 说明：`scripts/check-frontend-pure.mjs` 登记行使 CI 纯函数单测在实现前按上述 7 项失败；实现完成后应转 0 失败，且 `npm run build` 后本地补跑 `dist/THIRD_PARTY_NOTICES.md` 检查。

## 人工验收步骤

前提：测试环境已按交付评论部署新 head（`AGW_ADMIN_BASE`、`AGW_GATEWAY_BASE` 以交付评论为准）；验收账号从工作树 `aigateway-admin/.local/test.env` 只读取登录名口令并只放入环境变量 `AGW_ADMIN_USER` / `AGW_ADMIN_PASSWORD` 与浏览器登录框，不写入证据/日志/截图。页面验收使用 Chrome（Playwright）1440×900 与 1280×900，证据保存到 `aigateway-admin/.local/verify-app/<run-id>/` 与 `manual-326/`；先执行 `AGW_ADMIN_BASE=… AGW_GATEWAY_BASE=… node aigateway-admin/scripts/verify-app.mjs --feature FM-01,FM-04,FM-11,FM-24,FM-44`，确认登录与页面可用。对 AC-1~AC-7 另记录实现前基线截图（同一浏览器宽度与页面，可从候选/上一版环境或实现前 commit 构建取得）用于对照。

1. **AC-1 全量替换不混用**（`FM-01` 登录、`FM-04` 接入方、`FM-11` 模型与路由、`FM-24` 用量事件、`FM-44` 系统信息）
   - 操作：登录后依次打开侧栏导航、接入方、模型与路由、用量事件、接入方详情/抽屉、提示与对话框等含图标位置；每页检查 DOM 中所有图标 `svg` 的类名均为 `pulsoicon`（无 `lucide`/`lucide-react` 类名或静态旧图标），同屏无两套图标混用；同时对照源码扫描结果（`AC-1` 自动化测试）。
   - 期望：全站图标统一为新图标库外观与静止状态；无旧图标库静态图标、无混用。
   - 通过标准与证据：`manual-326/ac1-*.png` 截图（覆盖导航/标题按钮/表格行操作/提示）与 `verify-app` 的 `FM-01`、`FM-04`、`FM-11`、`FM-24`、`FM-44` 目录证据；自动化 AC-1 通过。

2. **AC-2/AC-3/AC-4 悬停与键盘聚焦动效、布局不变与点击/键盘操作**（`FM-01`、`FM-04`、`FM-11`、`FM-24`、`FM-44`）
   - 操作：在正常动效环境（未开启减少动态）下，对①侧栏导航项、②页面标题操作按钮（如「新增接入方」「新增接入点」）、③表格行操作按钮、④提示按钮（悬停/聚焦）执行真实鼠标悬停与 Tab 键盘聚焦，记录图标/控件在静止、悬停、聚焦、移开/失焦时的矩形（`getBoundingClientRect`）；随后点击导航项与页面按钮、并用键盘 Tab 聚焦后按 Enter/Space 触发抽屉/对话框/菜单/确认。
   - 期望：除加载图标与 Plus 外图标在悬停/聚焦时播放自带动效、离开/失焦恢复静止且不出现毫无反应的图标；控件与图标尺寸位置前后一致（位移 ≤0.5px、页面无横向溢出/遮挡）；点击/键盘操作与替换前一致（跳转、打开抽屉/对话框、展开菜单、触发确认均正常，图标不拦截事件）。
   - 通过标准与证据：`manual-326/ac2-hover-focus-*.png`、`manual-326/ac3-rects.json`（前后矩形对照，与基线截图/数据对照）、`manual-326/ac4-click-*.png`；无 pageerror；交互与基线一致。

3. **AC-5 减少动态不播放图标自带动效**（`FM-01`、`FM-04`、`FM-11`）
   - 操作：用浏览器上下文开启 `prefers-reduced-motion: reduce`（或系统开启减少动态）重新登录；对步骤 2 相同控件执行悬停与键盘 Tab 聚焦并点击。
   - 期望：图标不播放新图标库自带动效保持静止；布局与点击行为与正常运行一致，页面操作照常可用。
   - 通过标准与证据：`manual-326/ac5-reduced-motion-*.png`（悬停/聚焦静止对照），交互正常、无 pageerror。

4. **AC-6/AC-7 两处例外：加载类图标与「新增」按钮加号**（`FM-01`、`FM-04`、`FM-11`）
   - 操作：在正常动效环境下：①触发页面加载态（如保存/预览/查询按钮显示 `Loader2` 图标）并悬停/键盘聚焦加载图标及所在控件；②在接入方/模型与路由页悬停与键盘聚焦「新增接入方」「新增接入点」等带 `Plus` 的按钮及加号图标，并实际点击。
   - 期望：加载类图标不叠加新图标库自带动效、只保留页面原有加载提示（`animate-spin` 等）；加号不播放旋转自带动效、动效中途不呈类似「×」形状；两处布局与点击行为正常。
   - 通过标准与证据：`manual-326/ac6-loader-*.png`、`manual-326/ac7-plus-*.png`（静止/悬停/聚焦对照），按钮点击功能正常；自动化 AC-6/AC-7 通过。

5. **AC-8 第三方许可声明完整入仓并随构建产物/镜像分发**
   - 操作：查看仓库 `aigateway-admin/THIRD_PARTY_NOTICES.md`（或 `public/THIRD_PARTY_NOTICES.md`），核对包含 PulsoIcon 整份许可与第三方声明及 motion/framer-motion/motion-dom/motion-utils 等依赖的完整 MIT 许可正文（无截断/删改）；在管理面工作树执行 `npm run build` 后核对 `aigateway-admin/dist/THIRD_PARTY_NOTICES.md` 与源文件一致；若已构建/部署管理面镜像，核对镜像内 `/app/dist/THIRD_PARTY_NOTICES.md` 存在且内容一致（如 `docker run --rm --entrypoint cat <管理面镜像> /app/dist/THIRD_PARTY_NOTICES.md` 或 `docker cp` 比对 sha256）。
   - 期望：仓库与构建产物/镜像均随附完整覆盖上述内容的许可声明副本，可供使用或分发核对。
   - 通过标准与证据：`manual-326/ac8-notices-sha256.txt`（源文件、`dist`、镜像副本哈希一致）、命令输出与文件清单；自动化 AC-8 两项通过。
