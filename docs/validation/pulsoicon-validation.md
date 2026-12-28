# PulsoIcon 7.0.0 管理面前端小验证报告

- 日期：2026-12-28
- 试验分支：`OntologyAgent/pulsoicon-validation`（从最新 `main` `afa350b` 创建，仅试验，不创建 PR）
- 范围：只在 `aigateway-admin` 安装 `pulsoicon-react@7.0.0` 与 `motion@^12.43.0`，在 4 个常用位置替换图标；未改 `gateway/`、生产配置、lint 门槛、口令、本机配置
- 替换位置：侧栏菜单（`AppSidebar.tsx`）、页面标题操作按钮（`Providers.tsx`）、待重载提示（`Pending.tsx`）、表格行操作（`Upstreams.tsx`）

## 结论

安装、构建、纯函数测试、lint 门都通过；当前从 `lucide-react` 引入的 75 个图标名在 `pulsoicon-react@7.0.0` 中全部有同名导出，缺口为 0；4 个替换位置的布局尺寸与替换前一致，悬停和键盘聚焦都能触发动画，系统开启减少动态后不播放，点击功能正常。

主要代价：首屏单包原始大小从 1,615.83 kB 增到 1,710.44 kB，gzip 从 415.80 kB 增到 448.51 kB（+32.71 kB，+7.87%）；应用没有代码分割，首屏和登录页都会加载 motion 运行时。构建转换模块数从 2,525 涨到 23,578，Vite 构建耗时从 353 ms 到 2.44 s。全量迁移时还需处理 `LucideIcon` 类型替换和许可声明入仓、随产物分发；`Plus` 图标的悬停动画是旋转 90°，中途外观像「×」，需要产品确认。

---

## 1. 首包大小

替换前后都在 `aigateway-admin` 执行 `npm run build`（`tsc -b && vite build`），构建产物均为单个 JS chunk。

| 项目 | 替换前 | 替换后 | 变化 |
| --- | --- | --- | --- |
| JS 总量（Vite 报告） | 1,615.83 kB | 1,710.44 kB | +94.61 kB（+5.86%） |
| JS gzip（Vite 报告） | 415.80 kB | 448.51 kB | +32.71 kB（+7.87%） |
| JS 实际字节（`wc -c`） | 1,615,838 B | 1,710,446 B | +94,608 B |
| JS 实际 gzip（`gzip -9`） | 408,678 B | 440,756 B | +32,078 B（+7.85%） |
| JS chunk 数 | 1 个 `index-gNhqsxMe.js` | 1 个 `index-2K1TJs5Y.js` | 不变 |
| CSS | 121.10 kB / gzip 19.66 kB | 121.10 kB / gzip 19.66 kB | 不变 |
| 转换模块数 | 2,525 | 23,578 | +21,053 |
| Vite 构建耗时 | 353 ms | 2.44 s | +约 2.1 s |

替换后最大的几个 chunk：

| 文件 | 原始大小 | gzip |
| --- | --- | --- |
| `dist/assets/index-2K1TJs5Y.js` | 1,710.44 kB | 448.51 kB |
| `dist/assets/index-DaSLLKi2.css` | 121.10 kB | 19.66 kB |
| `dist/assets/geist-latin-wght-normal-BgDaEnEv.woff2` | 29.40 kB | — |
| `dist/assets/geist-latin-ext-wght-normal-DC-KSUi6.woff2` | 16.51 kB | — |
| `dist/assets/geist-cyrillic-wght-normal-BEAKL7Jp.woff2` | 15.08 kB | — |

用带源码映射(source map)的临时构建做了字节归属，替换后新增依赖的生成代码大致如下（未压缩字节，gzip 是单独切片压缩，仅作量级参考）：

| 来源 | 生成代码原始大小 | 单独 gzip |
| --- | --- | --- |
| `motion-dom` | 54,955 B | 18,821 B |
| `pulsoicon-core` | 36,176 B | 12,095 B |
| `framer-motion` | 4,696 B | 2,184 B |
| `pulsoicon-react` | 2,794 B | 1,309 B |
| `motion-utils` | 1,784 B | 948 B |
| 合计 | 100,405 B | 33,992 B（合并切片） |

`pulsoicon-core` 里还包含了 9,239 B 的 `solid.js`，本应用没有使用 `solid` 属性，它随 `frame.js` 一起被带入。

首屏是否加载 motion：**是，实测**。用 Playwright 打开构建后的登录页 `/`，唯一加载的 JS 是 `/assets/index-2K1TJs5Y.js`，响应内容包含 `prefers-reduced-motion`（2 处）、`startAnimation`（4 处）、`pulsoicon`（4 处）；替换前同一位置只加载 `index-gNhqsxMe.js`，不含这些标记。登录后的概览等页面也仍然只加载这一个 JS 文件。

---

## 2. 图标覆盖

替换前 `src/` 共有 74 个文件从 `lucide-react` 引入，去重后 76 个名字：75 个图标组件 + 1 个类型 `LucideIcon`。逐个核对 `pulsoicon-react@7.0.0` 的 `dist/index.d.ts` 导出：

- 75 个图标名全部有同名导出，**缺口 0**。
- 75 个名字对应 70 个规范图标文件，其余是别名（如 `Loader2` → `LoaderCircle`、`MoreHorizontal` / `MoreHorizontalIcon` → `Ellipsis`、`CheckCircle2` → `CircleCheck`、`AlertTriangle` → `TriangleAlert`、`BarChart3` → `ChartColumn`、`XIcon` → `X`、`CheckIcon` → `Check` 等）。
- 类型缺口：`LucideIcon` 没有导出，需要用 `PulsoIcon` 或 `IconProps` 替代。当前只有 `ProviderLogo.tsx` 使用 `type LucideIcon`；`AppSidebar.tsx` 的 `icon: typeof Server` 改成 `pulsoicon-react` 的 `Server` 后编译通过。
- 包说明写明支持到 Lucide 1.68 的名称；仓库当前 `lucide-react` 是 1.89.0，这次 75 个名字全部命中，但以后升级 `lucide-react` 新增的图标需要再核对。

全部 75 个图标名（替换前统计）：

```
Activity, AlertTriangle, ArrowLeft, ArrowUp, Ban, BarChart3, Bell, BookOpen, Bot, Box,
Brain, CalendarDays, Check, CheckCircle2, CheckIcon, ChevronDown, ChevronDownIcon,
ChevronLeft, ChevronRight, ChevronRightIcon, ChevronUp, ChevronUpIcon, CircleDollarSign,
Cloud, Coins, Copy, Cpu, CreditCard, ExternalLink, Eye, EyeOff, Feather, FlaskConical,
Gauge, Globe, Hexagon, IdCard, Info, KeyRound, LayoutDashboard, Loader2, Lock,
LockKeyhole, LogOut, Mail, MoreHorizontal, MoreHorizontalIcon, Orbit, Palette,
PanelLeftIcon, PanelRightClose, PanelRightOpen, Percent, Play, Plus, Radar, RefreshCw,
RotateCcw, Scale, ScrollText, Send, Server, Settings, Settings2, ShieldCheck, Sparkles,
Square, Unplug, UserPlus, UserRound, Users, Wallet, Wifi, XIcon, Zap
```

---

## 3. 用法兼容

扫描了当前 74 个引入点的写法：

- 实际传给图标的属性只有 `className`（如 `size-3.5`、`mr-1.5`、`opacity-70`、`animate-spin`）和 `strokeWidth`（侧栏 `1.75`、`ProviderLogo` `2`）。
- 没有发现图标上的 `ref`、`size={...}`、`color={...}`、`absoluteStrokeWidth`、`nonScalingStroke`、`aria-label` / `role` / `title` 直接属性；没有使用 `Lucide` 前缀名称、`createLucideIcon`、`LucideProvider`、`icons` 对象。
- `Loader2` 在 38 个文件里使用，其中很多带 `animate-spin` 类；这次只替换了 `Providers.tsx` 与 `Pending.tsx` 里的 `Loader2`，其余仍是 `lucide-react`。

与 `lucide-react` 的差异核对：

| 项目 | 结论 | 依据 |
| --- | --- | --- |
| `size`、`color`、`strokeWidth`、`absoluteStrokeWidth`、`className` 及其他 SVG 属性 | 支持；本次 `strokeWidth={1.75}` / `{2}` 与类名写法均正常渲染 | 本地 `dist/runtime/createIcon.js` 与 `README.md` |
| `ref` | 行为不同：`lucide-react` 指向 `<svg>`，`pulsoicon-react` 指向图标句柄 `IconHandle`（`startAnimation()` / `stopAnimation()`）。当前代码库没有给图标传 `ref`，不受影响；若以后有用 `ref` 操作 SVG 元素的代码会坏 | `dist/runtime/createIcon.js:23`、`createIcon.js:39`；`rg` 检查 `ref=` 未命中图标 |
| `nonScalingStroke` | 不支持，改用 `absoluteStrokeWidth`；当前项目未使用 | `README.md` |
| `Lucide` 前缀名称、Lucide 1.68 之后新增图标、Lucide 辅助函数 | 不提供；当前 75 个名称全部覆盖，未使用辅助函数 | `pulsoicon-react@7.0.0` 导出列表核对 |
| 无障碍属性 | 两者默认都输出 `aria-hidden="true"`；区别是传了 `aria-label` / `role` / `title` 时，Lucide 会去掉 `aria-hidden`，PulsoIcon 仍保留 `aria-hidden="true"`，除非显式传 `aria-hidden={false}`。当前图标都是装饰性用法，未直接传无障碍属性，兼容；以后若给图标配 `aria-label` 需注意 | `createIcon.js:61`、`lucide-react/.../buildLucideIconNode.mjs:45` |
| 类名与样式标记 | SVG 类名从 `lucide lucide-<name>` 变为 `pulsoicon pulsoicon-<name>`，并带内联 `overflow:visible` 和子元素 `transform-origin`。依赖 `.lucide` 选择器或精确 SVG 属性的 CSS/测试会受影响；仓库内检索未发现 `.lucide` 选择器（只有 `check-display-and-org.mjs:197` 统计 `svg` 数量） | 运行时 `frame.js` 与 `rg` |
| 悬停/聚焦触发 | PulsoIcon 会把事件挂到最近的 `button`、`a`、`label`、`summary`、`[role=button]`、`[role=link]`、`[role=tab]`、`[role=menuitem]` 或自身上，悬停整个按钮也会播放；`className="pointer-events-none"` 的图标仍由父级触发 | `pulsoicon-core/dist/dom.js:68`、`frame.js:4` |
| `animate-spin` 写法 | 类名仍会作用在 SVG 上，CSS 旋转可用；但 `Loader2` 在 PulsoIcon 里映射为 `LoaderCircle`，自带旋转动作，悬停时可能与 CSS 旋转叠加（读代码观察，本次未测到功能破坏） | `pulsoicon-core/dist/icons/loader-circle.js` |
| 新增属性 | `solid`、`animated`、`autoAnimated`、`play` 为 PulsoIcon 新增，不传时行为为默认（`animated` 与 `autoAnimated` 都开启，`solid` 关闭） | `README.md` |

---

## 4. 质量门

| 检查 | 替换前 | 替换后 | 结果 |
| --- | --- | --- | --- |
| `npm run lint:gate` | 退出码 0；117 条存量告警 | 退出码 0；117 条存量告警 | 通过，告警数未增加（117 → 117） |
| `npm run test:pure` | 176 通过 / 0 失败 | 176 通过 / 0 失败 | 通过 |
| `npm run build` | 退出码 0 | 退出码 0（`tsc -b` 与 `vite build` 均通过） | 通过 |

补充：替换后构建模块数从 2,525 增到 23,578，Vite 构建时间从 353 ms 增到 2.44 s；原因是 `pulsoicon-react` 根入口重新导出全部图标模块，打包器需要遍历但最终只保留实际使用的图标。

---

## 5. 减少动态

**结论：系统开启减少动态时图标不播放，实测与读代码都成立。**

- 实测：Playwright 使用 `reducedMotion: 'reduce'` 打开 4 个替换位置，确认 `matchMedia('(prefers-reduced-motion: reduce)').matches === true`；悬停后 SVG 子元素样式无变化（`hoverMoved: false`），键盘 Tab 聚焦后也无变化（`focusMoved: false`），每个位置都实际聚焦到了目标控件。关闭减少动态时，同样的悬停和键盘聚焦都能观察到动画样式变化。
- 读代码：`pulsoicon-core/dist/dom.js:19` 用 `window.matchMedia("(prefers-reduced-motion: reduce)").matches` 判断；`dom.js:55-56` 的 `startAnimation` 在 `animated && !prefersReducedMotion()` 时才播放；`stopAnimation` 只把元素恢复为静止帧，不产生动画。

---

## 6. 许可

- `pulsoicon-react@7.0.0` 与 `pulsoicon-core@7.0.0` 均为 ISC，两个包内的 `LICENSE` 文件内容相同（SHA-256 都是 `ea18dfd4bf100fbf8e1455548912fc61466437942b31e26a129de5d7e1214eaa`）。
- 这份 `LICENSE` 除 ISC 正文外还包含 `THIRD-PARTY NOTICES`：Lucide（ISC，部分源自 Feather MIT）、Hugeicons（MIT）、Iconoir（MIT）、Tabler Icons（MIT）、Phosphor Icons（MIT）、Simple Icons（CC0 1.0）及品牌商标说明；文件明确要求“分发 PulsoIcon 或包含它的软件（例如应用或网站 bundle）时，保留整份文件，例如放入第三方声明或开源许可说明页”。本次用到的部分图标（如 `plus`、`check`、`chevron-*`、`cloud`、`settings`、`x`、`zap` 等）的实心/衍生图形来自 Tabler 或 Phosphor，已在对应源文件注释和这份 `LICENSE` 中署名。
- `motion@12.43.0`、`framer-motion@12.43.0`、`motion-dom@12.43.0`、`motion-utils@12.39.0` 均为 MIT，需要保留各自的版权与许可全文。
- **LICENSE 需要入仓库**：建议按仓库惯例放 `THIRD_PARTY_NOTICES.md`（或 `licenses/` 目录），原样保留 `pulsoicon-react` 的整份 `LICENSE`（不要截断第三方声明），并加入 motion 系 MIT 文本。本次只做验证，没有新增许可文件。
- **构建产物需要带**：分发物（静态 bundle 或管理面镜像）需要附带这份声明的可获取副本，例如随 `dist` 放许可文件或在应用内提供许可说明页。当前仓库根目录没有 `THIRD_PARTY_NOTICES.md`，`aigateway-admin/Dockerfile` 也只拷贝 `dist` 和 `server/`；正式迁移时需要把声明文件一起打进产物或镜像。
- 当前 `lucide-react@1.89.0` 仍是 ISC，部分文件还在使用；全量迁移删除 `lucide-react` 后仍需保留 PulsoIcon 声明。

---

## 7. 外观、悬停、聚焦与点击

布局实测对比（替换前基线 vs 替换后，1440×900，同一套临时后端数据）：

- 侧栏全部 33 个导航项：链接矩形和 SVG 矩形**逐项完全一致**。
- 接入方页头「新增接入方」「查询全部余额」按钮：矩形与 SVG 矩形完全一致（按钮 110.5×34 / 123×34，图标 14×14）。
- 接入方卡片「更多操作」按钮：28×28，图标 16×16，完全一致。
- 待重载「立即重载」按钮：98×34，图标 14×14，完全一致。
- 模型与路由页头「新增接入点」与表格行「上移/下移」按钮：矩形、禁用态、图标尺寸完全一致。
- 悬停时侧栏链接和 SVG 的矩形也不变，没有布局跳动或遮挡点击。

悬停与键盘聚焦触发（Playwright 实测，键盘聚焦用真实 Tab 键走到目标元素）：

| 位置 | 目标 | 悬停触发动画 | 键盘聚焦触发动画 | 减少动态时 |
| --- | --- | --- | --- | --- |
| 侧栏菜单 | 接入方导航项 `a[href="/providers"]` | 是（云朵图标上移，样式变化） | 是（Tab 3 次到达） | 否（不播放） |
| 页面标题操作按钮 | 接入方页「新增接入方」 | 是（加号旋转） | 是（Tab 35 次到达，有焦点环） | 否（不播放） |
| 页面标题操作按钮 | 接入方页「查询全部余额」 | 是（钱包图标动画） | 是（Tab 37 次到达） | 未单独测（同一运行时开关，其他 4 处已验证不播放） |
| 待重载提示 | 待重载页「立即重载」 | 是（刷新图标旋转） | 是（Tab 38 次到达） | 否（不播放） |
| 表格行操作 | 模型与路由表格行「上移」 | 是（箭头动画） | 是（Tab 6 次到达，有焦点环） | 否（不播放） |
| 接入方卡片行操作 | 「更多操作」 | 是（省略号动画） | 是（Tab 3 次到达） | 否（不播放） |

补充观察：

- 指针移开后元素回到静止姿态（`transform: none`，只有 `transform-box` / `transform-origin` 内联样式保留，无视觉差异）。
- `Plus` 图标的动作是旋转 90°，悬停/聚焦中途会短暂呈现「×」形状（见悬停与聚焦截图），功能正常但不是无感动效，需产品确认是否接受。
- `RefreshCw` 悬停时也会旋转；侧栏 `Cloud` 上移约 1.5 px，幅度小。

点击与交互实测：

| 位置 | 操作 | 结果 |
| --- | --- | --- |
| 侧栏菜单 | 点击「虚拟 Key」 | 跳转 `/keys`，标题为「虚拟 Key」 |
| 接入方页头按钮 | 点击「新增接入方」 | 打开「新建接入方」向导抽屉，Esc 可关闭 |
| 接入方卡片行操作 | 点击「更多操作」 | 展开下拉菜单，4 项（编辑、测试全部线路、录入密钥、停用），Esc 关闭 |
| 模型与路由表格行 | 点击「上移」 | 打开变更确认对话框，取消/关闭后恢复 |
| 待重载提示 | 点击「立即重载」 | 状态从「待重载」变为「已同步」，提示「重载完成，网关已加载 9 个接入点」 |

截图（都在 `docs/validation/pulsoicon/` 下）：

替换前后整页对比：

![替换前 接入方页](pulsoicon/01-替换前-接入方页.png)
![替换后 接入方页](pulsoicon/02-替换后-接入方页.png)

侧栏：替换前 / 静止 / 悬停 / 键盘聚焦：

![替换前 侧栏](pulsoicon/03-替换前-侧栏.png)
![替换后 侧栏静止](pulsoicon/04-替换后-侧栏-静止.png)
![替换后 侧栏悬停](pulsoicon/05-替换后-侧栏-悬停.png)
![替换后 侧栏键盘聚焦](pulsoicon/06-替换后-侧栏-键盘聚焦.png)

接入方页头按钮：替换前 / 静止 / 悬停 / 键盘聚焦：

![替换前 接入方页头按钮](pulsoicon/07-替换前-接入方页头按钮.png)
![替换后 接入方页头按钮静止](pulsoicon/08-替换后-接入方页头按钮-静止.png)
![替换后 接入方页头按钮悬停](pulsoicon/09-替换后-接入方页头按钮-悬停.png)
![替换后 接入方页头按钮键盘聚焦](pulsoicon/10-替换后-接入方页头按钮-键盘聚焦.png)

接入方卡片行操作：悬停 / 键盘聚焦 / 点击展开菜单 / 点击标题按钮打开向导：

![替换后 行操作悬停](pulsoicon/11-替换后-行操作-悬停.png)
![替换后 行操作键盘聚焦](pulsoicon/12-替换后-行操作-键盘聚焦.png)
![替换后 行操作菜单](pulsoicon/13-替换后-行操作-点击展开菜单.png)
![替换后 新增接入方向导](pulsoicon/14-替换后-新增接入方-点击打开向导.png)

待重载按钮：替换前 / 替换后整页 / 悬停 / 键盘聚焦：

![替换前 待重载按钮](pulsoicon/15-替换前-待重载按钮.png)
![替换后 待重载页](pulsoicon/16-替换后-待重载页.png)
![替换后 待重载按钮悬停](pulsoicon/17-替换后-待重载按钮-悬停.png)
![替换后 待重载按钮键盘聚焦](pulsoicon/18-替换后-待重载按钮-键盘聚焦.png)

模型与路由：替换前 / 替换后整页 / 表格行悬停 / 表格行键盘聚焦 / 点击打开确认：

![替换前 模型与路由页](pulsoicon/19-替换前-模型与路由页.png)
![替换后 模型与路由页](pulsoicon/20-替换后-模型与路由页.png)
![替换后 表格行悬停](pulsoicon/21-替换后-表格行操作-悬停.png)
![替换后 表格行键盘聚焦](pulsoicon/22-替换后-表格行操作-键盘聚焦.png)
![替换后 表格行点击确认](pulsoicon/23-替换后-表格行操作-点击打开确认.png)

---

## 8. 风险与建议

- 安装与构建没有阻塞；4 个位置没有发现影响点击或布局的问题。
- 体积：首屏单包 gzip 增加 32.71 kB，主要来自 motion 运行时；当前单 chunk 架构下登录页也会加载 motion。若全量迁移，预计会移除 `lucide-react` 的剩余代码（本次部分替换后，替换后包里仍有 `lucide-react` 约 14,920 B 原始 / 5,357 B gzip，因为其他 70 个文件还在用），但 motion 成本会保留。
- 构建性能：转换模块数从 2,525 增到 23,578，Vite 构建从 353 ms 到 2.44 s；开发模式冷启动和依赖预构建可能变慢，未单独测开发服务。
- 类型：全量迁移需把 `ProviderLogo.tsx` 的 `type LucideIcon` 改为 `PulsoIcon` / `IconProps`。
- 许可：正式迁移需新增 `THIRD_PARTY_NOTICES.md`（或等价许可文件），完整保留 PulsoIcon `LICENSE` 与 motion 系 MIT 文本，并确保随 `dist` / 镜像分发。
- 外观：`Plus` 旋转动画中途像「×」，`Loader2` 的 `animate-spin` 与图标自身旋转可能叠加；建议产品确认是否对加载类图标关闭自带动效，或接受当前行为。
- 本次未提交任何生产迁移或 PR，只保留试验分支与报告供复核。

## 检索证据

- `npm view pulsoicon-react@7.0.0 --json`：确认版本 7.0.0、ISC、peerDependencies `react >=18.0.0`、`motion >=12.0.8`、依赖 `pulsoicon-core@7.0.0`（2026-12-28）。
- Context7 查询 `/citypulso/pulsoicon`：核对 props、ref 行为、减少动态与许可证说明（2026-12-28）。
- 本地包源码核对：`aigateway-admin/node_modules/pulsoicon-react/README.md`、`dist/runtime/createIcon.js`、`dist/index.d.ts`、`LICENSE`；`node_modules/pulsoicon-core/dist/dom.js`、`frame.js`、`dist/icons/*.js`；`node_modules/motion/package.json`、`LICENSE.md`（2026-12-28）。
- 实测命令：`npm run build`、`npm run lint:gate`、`npm run test:pure` 替换前后各一次；Playwright 1.66 使用本机 Chrome，对接临时网关 `127.0.0.1:18199` 与临时管理面 `127.0.0.1:8799`（独立 `/tmp` 数据库，未改动 `.local/` 配置）完成尺寸、悬停、键盘聚焦、减少动态、点击与截图验证（2026-12-28）。
- 源码统计：`rg` 扫描 `aigateway-admin/src` 中 `lucide-react` 引入与用法；`node` 脚本解析 `pulsoicon-react/dist/index.d.ts` 导出逐个核对（2026-12-28）。
