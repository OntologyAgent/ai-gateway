# 管理面前端与用户界面(UI)规范

适用于 `aigateway-admin/src/`（React + shadcn/ui + Tailwind v4）。整合自归档的用户界面(UI)交互与视觉规范与前端约束，删除历史过程记录。唯一事实来源是 `src/index.css` 与 `src/components/ui/*`。

## 设计原则

1. 颜色只表达三件事：动作、状态、层级。不用紫色、纯黑纯白、高饱和渐变。
2. 1280px 宽是验收基线：表格一屏放下，不横向滚动、不截断表头。1440px 时右侧面板可展开与收起。
3. 一致性高于局部好看：默认样式由 `src/components/ui/*` 与 `src/index.css` 承载，页面不覆写排版。
4. 密度：主区内边距 26–28（`px-4 md:px-7 pt-6`），卡片内 14–18，表格行高 44，表头 40。
5. 写操作固定三段：计划卡 → 确认 → 结果卡。危险操作用文字按钮加原地二次确认。

## 设计令牌(Token)

### 颜色

唯一来源是 `src/index.css` 的 `:root` 与服务端主题映射。

| 语义 | 变量 | 值 | 用途 |
| --- | --- | --- | --- |
| 页面底色 | `--background` | `#eaeef4` | 雾蓝灰底 |
| 正文 | `--foreground` | `#16202b` | 主文字 |
| 次要文字 | `--ink-2` | `#3c4956` | 次级正文 |
| 弱化文字 | `--muted-foreground` / `--faint` | `#78848f` / `#98a3ad` | 说明文字 / 表头与辅助信息 |
| 卡片 | `--card` | `#ffffff` | 面板与弹层底 |
| 强调 | `--primary` | `#1f5fa8` | 主按钮、焦点环、链接 |
| 成功 | `--ok` | `#2c7a5a` | 启用、在线 |
| 警示 | `--warn` | `#a9762a` | 待重载、注意 |
| 停用弱态 | `--off` | `#aab3bc` | 停用、关闭 |
| 危险 | `--destructive` | `#b91c1c` | 错误、危险操作 |
| 分隔与边框 | `--border` / `--input` | `rgba(22,32,43,0.09)` | 边框与分隔 |
| 焦点环 | `--ring` | `#1f5fa8` | `focus-visible:ring-3 ring-ring/50` |
| 图表 | `--chart-1..5` | `#1f5fa8 #2c7a5a #a9762a #78848f #c9d3dd` | 图表占位色序 |

规则：状态色只通过令牌引用，不新增十六进制颜色。状态不只靠颜色，必须同时有文字或图标。对比度达到无障碍指南(Web Content Accessibility Guidelines, WCAG)的 AA 级。危险色只用于危险与错误。

### 圆角、材质与字体

| 项 | 规则 |
| --- | --- |
| 圆角 | 控件 `rounded-lg`（11px）；自定义卡片 `rounded-card`（20px）；shadcn `Card` 默认 `rounded-xl`；标签 `rounded-tag`（7px）；行内小片 `rounded-chip`（5px）；小标记 `rounded-mark`（4px）；胶囊 `rounded-full`。不新增任意 `rounded-[Npx]` |
| 磨砂 | 主面板 `glass`，次级 `glass-soft`；不支持背景模糊时有纯色兜底 |
| 侧栏与遮罩 | 侧栏 50% 白加模糊；激活项白底、边框、内高光、字重 500；抽屉遮罩只压暗，不模糊 |
| 字体 | 正文使用 `--font-sans`，等宽使用 `--font-mono`；正文 13px / 行高 1.55；数字 `tabular-nums`；编号用等宽 |
| 按钮字号 | 全站按钮与控件 12.5px，由样式统一消费，组件不另写字号 |

### 字阶

| 令牌 | 值 | 用途 |
| --- | --- | --- |
| `--text-table-head` | 10.5px + `--tracking-table-head: 0.09em` + `uppercase` + `text-faint` | 表头 |
| `--text-page-title` | 22px / 600 / -0.02em | 页面标题 |
| `--text-page-desc` | 12.5px | 页面说明 |
| `--text-sheet-title` | 14.5px | 抽屉标题 |
| `--text-dialog-title` | 15px | 对话框标题 |
| `--text-section-title` | 12px / 500 | 区块标题 |
| `--text-body` | 13px / 1.55 | 正文基准 |
| `--text-control` | 12.5px | 按钮、输入控件、标签 |
| `--text-table` | 11.5px | 表格单元格正文 |
| `--text-caption` | 10.5px | 辅助说明、时间戳、次级行 |
| `--text-mono` | 11–11.5px | 编号、标识 |

规则：新增界面文字只用上述令牌或组件默认值。禁止新增 `text-[Npx]`。仅有展示型白名单允许保留内联像素值，不得扩大。

## 组件规范

### 表格

- 表头 `TableHead` 默认消费表头令牌。页面不得覆写字号、字距、大小写、颜色；只保留宽度、对齐、高度、内边距等布局类。
- 行高 44；数字列右对齐并 `tabular-nums`；编号列等宽；空值统一为「—」。
- 加载、空、错误（带重试）、无权限四态统一走 `src/components/app/TableState.tsx`；分页走 `TablePagination.tsx`。
- 排序与筛选入口与表格同区，不藏进二级弹层。
- 1280px 宽验收：`[data-slot="table-container"]` 与表头无横向溢出、无截断。

### 按钮

- 变体：`default` 主操作、`outline` 次操作、`secondary` 次级实心、`ghost` 图标与弱操作、`destructive` 浅红底红字、`link`。
- 尺寸：`default h-8`、`sm h-7`、`lg h-9`、`icon size-8` 等。表格行内操作用 `sm` 或文字按钮。
- 每个区域至多一个 `default` 主按钮。危险操作用文字按钮或原地二次确认，不用红色实心大按钮。加载中禁用并保留宽度。

### 表单与弹层

- 表单字段统一走 `FormField`：标签、必填、帮助、字段级错误、`aria-invalid`、`aria-describedby`、`aria-required`。
- 校验在失焦或提交时触发，不在每次按键时触发。错误不只变色，要带文本说明。
- 表单抽屉统一走 `FormSheetContent`：单列 460px，复杂 640px；Esc 与关闭按钮关闭后焦点归还触发元素。
- 短表单与确认框用 `Dialog`；不要和 `Sheet` 混用。写操作沿用计划卡 → 确认 → 结果卡，确认卡写清改了什么、影响范围、是否需要重载。
- 有未保存改动时先确认：用 `FormSheet` 与 `ConfirmDiscardDialog`。提交成功后的程序化关闭不拦截。

### 状态徽标、卡片、页签与导航

- 状态四态：启用用成功色，待重载用警示色，停用用危险色或弱化态，熔断用危险色。同一含义全站同色，且同时有文字。
- 卡片：同页不混用 `glass rounded-card` 与 shadcn `Card` 两种外观。
- 页签：唯一实现是 `src/components/ui/tabs.tsx` 的 `default` 变体。禁止手写 `role="tab"`、激活态按钮组、页面覆写页签字号或底色。
- 列表筛选用胶囊，不冒充页签；表单单选用 `Select` 或 `Checkbox`；侧栏导航用 `Sidebar` 自带激活态。
- 导航：侧栏分组加激活态；顶栏面包屑「运行 / 页面名」加右侧面板开关；页面标题统一「标题 + 说明 + 右侧主操作」。

### 对话面板

- 入口：右侧 `aside w-[440px]`（≥1440）或 `Sheet`（<1440）。顶栏开关按权限 `chat.use` 显示。
- 写操作按风险分三条确认链路：计划型走计划卡与二次认证；独立确认框走对应对话框；低风险直连动作表单确认后直接调用并显示结果。取消或关闭均不落库。
- 一次性密钥用单独卡片、等宽、虚线框，写明“立即复制，关掉就看不到”，配「复制并关闭」「吊销这个 Key」。

## 交互与可达性

- 全站 `C` 聚焦对话输入框；`Esc` 关闭抽屉或弹窗；表格行 `Enter` 进入详情。
- 所有交互元素有可见焦点环；状态不只靠颜色；语义元素优先使用。
- 响应基线：1280×900 无横向溢出与表头截断；1440×900 支持右侧面板折叠。
- 数据视图具备加载、空、错误、无权限四态。按钮提交时禁用并显示进行中。失败留在当前上下文给出原因与重试，不用仅靠提示条承载关键结果。

## 文案与格式

- 中文界面，领域术语与页面一致：接入方、接入点、虚拟 Key、组织、主体、归属字典、订阅分摊。
- 金额用既有格式化函数，原币直显，人民币与美元不混算。时间用统一格式化助手。
- 表格数字 `tabular-nums`，编号与密钥等宽，空值用「—」。

## 验收清单

每次前端改动对照勾选：

- [ ] 未新增 `text-[Npx]`、任意颜色值、任意圆角值；使用 `src/index.css` 令牌或 `components/ui/*` 默认值。
- [ ] `TableHead` 无页面级排版覆写；1280px 宽表格容器与表头无溢出、无截断。
- [ ] 数据视图具备加载、空、错误、无权限四态（按页面需要）。
- [ ] 写操作走「计划卡 → 确认 → 结果卡」；危险操作原地确认；敏感操作走二次验证。
- [ ] `Esc`、`Enter`、焦点环、对比度、状态不只靠颜色均满足。
- [ ] 页签使用 `@/components/ui/tabs` 的 `default` 变体；无手写 `role="tab"` 或激活态按钮组；筛选胶囊沿用 `Changes.tsx` 样式。
- [ ] `npm run lint:gate && npm run build` 通过；交互改动补跑相关 `scripts/check-*.mjs`；1280px 宽截图核对。
- [ ] 涉及页面改动的，按功能地图编号用统一验证工具自测并留证据：`node aigateway-admin/scripts/verify-app.mjs --feature FM-xx`（先按 `/Users/luofisher/.orca/process-rules/environments.md`「verify-app（统一验证工具）」设置目标地址与验收账号环境变量；证据在 `aigateway-admin/.local/verify-app/<run>/`，不入库；截图 1280px 宽核对；失败非零退出并指向失败步骤与证据）；现有 `scripts/check-*.mjs` 与 `run-checks.sh` 用法不变。
