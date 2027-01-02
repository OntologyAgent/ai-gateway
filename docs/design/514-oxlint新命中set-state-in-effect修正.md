# 514 oxlint 新命中 set-state-in-effect 修正

- 关联议题：#514（技术债，P2，v0.4.0）；被审故事正文规范化 SHA-256 `21c43fbca2d1939b0e43ea33119044c0cc000a4f164ca30ea6849bb3391332a7`（story-review PASS [8308964464](https://github.com/OntologyAgent/ai-gateway/issues/514#issuecomment-8308964464)，状态评论 8308984870）。
- 设计确认：清单 [issuecomment-8309520055](https://github.com/OntologyAgent/ai-gateway/issues/514#issuecomment-8309520055)，产品总监 2027-01-02 22:54:14 +08:00 逐项同意 1~7（[issuecomment-8309533213](https://github.com/OntologyAgent/ai-gateway/issues/514#issuecomment-8309533213)）。
- 核对基准：`origin/main` `808c6281136e910bf6baa5528c83c32f1792a5bd`；三个改动文件自 #513 基础提交 `d16e978c` 起无差异。在途 PR #546（#545，只改 `Keys.tsx` 等）与三个文件无重叠。
- 适用规范：[frontend.md](../conventions/frontend.md)、[clean-code.md](../conventions/clean-code.md)、[README](../conventions/README.md)。
- 预期偏离：无。只调整 React 状态重置与取数拆分，不改样式、令牌、组件、文案和权限判断。

## 背景与约束

按基准只读复现：`aigateway-admin` 用 oxlint 1.97.0 时 `react(set-state-in-effect)` 94 条、`quality_gate.py lint` 通过；升到 oxlint 1.98.0 后 98 条，超过 `scripts/quality-gate.conf` 的 `LINT_REACT_SET_STATE_IN_EFFECT_MAX=94` 而门禁失败。其他规则计数不变（`react(only-export-components)` 10、`react(purity)` 5、`react-hooks(exhaustive-deps)` 4）。1.98 新增命中恰好 4 处，同类清单一次列全：

| # | 文件:行（effect 行） | 触发代码 | 1.98 新命中原因 |
| --- | --- | --- | --- |
| 1 | `aigateway-admin/src/components/app/ProviderProbeDialog.tsx:31`（29–33） | effect 内同步 `setRows(...)`、`setRunning(false)` | `open` 变为 true 或 `endpoints` 变化时在 effect 同步重置 |
| 2 | `aigateway-admin/src/pages/ProviderDetail.tsx:107`（106–108） | effect 调 `load()` | `load` 开头同步 `setLoading(true)`、`setProbes({})`，1.98 跟踪到被调函数内同步 setState |
| 3 | `aigateway-admin/src/pages/ProviderDetail.tsx:133`（131–147） | 提前返回分支同步 `setPricingDrafts([])` | 无权限/无接入方/无线路模型时在 effect 同步清空 |
| 4 | `aigateway-admin/src/pages/Upstreams.tsx:177`（176–178） | effect 调 `load()` | 同 #2，`load` 开头同步 `setLoading(true)`、`setProbes({})` |

四行源码均由初始提交 `52426daa`（2026-12-19）引入；#250/#251/#101/#270 未改这三个文件。约束（不改）：门禁上限 `LINT_REACT_SET_STATE_IN_EFFECT_MAX=94`、`scripts/quality-gate.conf`、`aigateway-admin/.oxlintrc.json`、lint 规则与禁用面、其他 CI 脚本；不加 `oxlint-disable`/eslint 豁免（豁免 0）；不改 `package.json`/`package-lock.json`；不改既有前端测试断言；净差异仅限三文件 4 处及必要测试/说明；不涉及 `Keys.tsx`/`TeamDetail.tsx`/`OrganizationDetail.tsx`。

## 方案

### 1 `ProviderProbeDialog.tsx:31`（命中 1）

删除该 `useEffect` 与未用的 `useEffect` 导入，改为渲染阶段按 props 变化重置：用 state 记录上一次 `{ open, endpoints }`；与当前值不同时更新记录，且仅当 `open` 为真时把 `rows` 重置为等待态、`running` 置 `false`。

行为等价：触发条件与旧 effect 相同（`open` 变 true 或 `endpoints` 变化）；首次 `open=true` 同样重置，`open=false` 不重置；`stream` 不重置，关闭再打开保持原测法；重置发生在提交前而非 effect 后，可见结果不变。调用方（`ProviderDetail.tsx`、`Providers.tsx`）不变。现有源码断言（`useState(false)`、`probeEndpoint(endpoint.id, stream)`、`for (const endpoint of endpoints)`、`probeVerdict(row.result)`）保持成立，无需改断言。

### 2 `ProviderDetail.tsx:107` 与 `Upstreams.tsx:177`（命中 2、4）

把纯取数拆为 `fetchData`：只保留请求及 `.then/.finally/.catch` 中的异步 setState；`load` 保留同步 `setLoading(true)`、`setProbes({})` 后调用 `fetchData`，事件调用方（`onRefresh`、确认框与草案 Sheet 的 `onApplied` 等）继续调 `load()`；挂载 effect 改调 `fetchData()`。

行为等价：挂载时 `loading` 初始为 `true`、`probes` 初始为 `{}`，旧实现挂载时的同步重置只多做一次同值 `setLoading(true)` 与一次空对象 `setProbes({})` 重渲染，去掉后初始状态、请求时机与错误处理（`setError`、`finally` 结束 loading）不变；刷新与落库后重载路径不变。现有源码断言不涉及 `load` 写法，无需改断言。

### 3 `ProviderDetail.tsx:133`（命中 3）

把草案结果状态改为带请求键的 `{ key, list }`；渲染时按 `canReadPricing && provider?.id && modelNames 非空` 计算 `draftsKey`（条件不成立为空串）；effect 在 `draftsKey` 为空时直接 `return`，成立时把结果按 `draftsKey` 写回；渲染派生 `pricingDrafts = draftsKey && loaded.key === draftsKey ? loaded.list : []`；`OfficialPricingDraftSheet` 的 `onApplied` 手动刷新改为按 `draftsKey` 写回。

行为等价与接受的行为收紧：条件不成立时不再同步 `setPricingDrafts([])`，派生值为 `[]`，草案入口按钮显隐（`canReadPricing && pricingDrafts.length > 0`）与空态不变；`canReadPricing` 与 `can()`/`RequireAction` 判定不动。唯一差异（设计确认第 4 项接受）：切换接入方或线路模型集合时、新草案返回前显示空，不再短暂显示上一请求键的旧草案。

### 同类清单与边界

- 1.98 新增命中仅上表 4 处；`quality-gate.conf`、`.oxlintrc.json`、CI 与豁免配置零 diff；三文件不在 1.97 的 94 条命中文件内，改动不会顺带减少存量 94 条（`quality_gate.py` 实测低于上限会要求改小 conf，须保持正好 94）。
- 双线操作设计检查：不适用。本议题为前端工程门禁技术债，不新增或修改管理面页面操作与对话工具，页面与 ChatUI 行为、权限、审计不变；页面路径（接入方详情、接入方清单、模型与路由）行为与改前一致。
- 页面判权/能力探测：不涉及。不改 `can()`、`RequireAction`、`canReadPricing`、`canProbe`、`canReadBalance` 判定、角色入口/按钮显隐、权限矩阵与 403/能力探测降级文案。
- 关联议题接口边界：#513（dependabot npm 分组升级）在本议题修复合入后重新升级/rebase 完成升级，本议题不改 `package.json`/`package-lock.json`，PR 说明与关闭记录引用 #513；#545/#546（密钥列表过期响应）只改 `Keys.tsx` 与对应测试，与三文件无重叠。

## 取舍

- 不调整基线、不加豁免：调高上限或加禁用违反 AC-1 且 `quality_gate.py compare` 会判基线变坏；若实施中发现某处无法在保持行为下消除，按故事停下报产品经理与产品总监，不自行放宽。
- 第 1 处不在父组件加 `key` 重挂对话框：会重置 `stream`（旧行为关闭重开保留测法）并把改动扩大到两个调用方；不提升状态到父组件，保持单文件最小改动。
- 第 2、4 处不把同步 `setState` 包进微任务或条件短路绕过规则：只消除挂载时的冗余同步重置，保留事件刷新语义与可读性。
- 第 3 处接受按请求键派生的收紧：用当前键结果替代旧键残留展示，比保留短暂旧值更安全；不改权限条件。

## 对钱、权限、数据结构、对外协议的影响

- 钱：无。不涉及计价、计费、额度、配额或账单展示。
- 权限：无。不改 `can()`、`RequireAction`、`canReadPricing`、`canProbe`、`canReadBalance` 等判定、角色矩阵、403/能力探测降级文案与入口可见性；页面权限行为与改前一致。
- 数据结构：无。不涉及库表、迁移、存储与配置数据。
- 对外协议：无。不改接口路径、请求/响应字段、错误码、环境变量、日志字段或页面契约；前端 lint 门禁从 1.98 的 98 条恢复到 94 条，lint 规则与上限不变。

## 回滚

回退本次提交即可恢复：还原 `ProviderProbeDialog.tsx` 的 `useEffect` 重置与 `useEffect` 导入、`ProviderDetail.tsx`/`Upstreams.tsx` 的合并 `load`、`ProviderDetail.tsx` 的 `pricingDrafts` 原状态与 effect、`onApplied` 写回。改动不触数据、权限、配置、依赖与 lint 配置，无迁移或数据清理；回退后 oxlint 1.98 下门禁回到 98>94 失败（1.97 下仍 94 通过），不影响其他页面与主分支。

## 验证映射

验证方式与测试名由测试工程师在 `docs/test/514-*.md` 测试方案中确定；本表只写落点与可观察行为。

| 验收条件 | 落点与验证方式 |
| --- | --- |
| AC-1 | 在含 oxlint 1.98 的依赖树（#513 升级后分支或等价的本地 1.98 验证环境）运行 `npm run lint:gate`：`react(set-state-in-effect)` 从 98 降为 94（不高于改动前上限 94），4 个原命中位置（`ProviderProbeDialog.tsx:31`、`ProviderDetail.tsx:107`、`ProviderDetail.tsx:133`、`Upstreams.tsx:177`）不再出现，无新增规则命中；核对 `scripts/quality-gate.conf`、`aigateway-admin/.oxlintrc.json`、禁用/忽略配置与 CI 脚本无 diff。保存修复前后门禁结果与命中数对比（98→94）、4 处消除记录与源码修改说明。 |
| AC-2 | 在本议题修复与 #513 升级依赖合并后的同 head 上运行前端 lint 门禁、前端纯函数单测、`npm run build` 与三项必需 CI（管理面、数据面、依赖漏洞扫描），全部通过；按 `verify-app --feature FM-04`（接入方清单）、`FM-05`（接入方详情，含「测试全部线路」弹窗重开重置等待态且保留测法、线路行测试、草案入口显隐）、`FM-09`（模型与路由，加载/刷新/探测/待重载提示）回归受影响页面并留存证据；确认既有断言未删减未跳过。 |
| AC-3 | 审阅修复分支相对 `origin/main` 的净差异：仅 `ProviderProbeDialog.tsx`、`ProviderDetail.tsx`、`Upstreams.tsx` 三个文件 4 处及必要测试/说明，无无关前端代码、无 lint 规则/上限/CI 脚本改动、无 `package.json`/`package-lock.json` 改动；PR 说明与议题关闭记录引用 #513 说明升级恢复条件。 |
| 独立验收 | 汇总 AC-1~AC-3 证据：升级依赖后门禁 94≤94 且 4 处消除、配置零 diff、三项必需检查与前端测试/build 全绿、页面回归无变化、净差异范围受限并引用 #513。 |

## 人话讲解

**一句话**：新版前端检查工具多认出 4 处「页面刚打开就多余地重新设一遍状态」的旧写法，导致检查数量超过门槛；这次把这 4 处改成不触发告警的正常 React 写法，门槛和规则一点不放宽。

**打个比方**：像新装的安检仪比旧机器灵敏，多报了 4 个包裹里其实没问题的旧式包装；规定不许调低安检灵敏度，也不许在名单里划掉它们，只能把这 4 个包装换成新式包装，机器自然不再报，灵敏度还是原来那样。

**具体怎么改**：用户看不到界面变化。一个弹窗打开时不再用副作用重置列表，而是在渲染时按打开状态重置；两个页面首次加载时不再重复清一遍本来就是空的加载态和探测态；接入方详情的「官方计价草案」按钮在条件不满足时直接按空结果展示，切换接入方时也不会短暂闪出上一个接入方的旧草案。

**容易混淆的地方**：不是把检查门槛从 94 调到 98，也不是给规则加忽略注释；4 处改动都在既有页面内部，权限判断、接口、数据、对话线和界面文案都没动；「旧草案短暂显示」原本就是旧实现的小瑕疵，设计确认第 4 项接受改为显示空；#513 依赖升级不在本议题里改，修完后由升级 PR 重新跑检查。

**总结**：修正 4 处旧状态写法让 oxlint 1.98 命中数回到上限 94 内，lint 强度、规则与页面可见行为保持不变。

## 检索证据

- gh | `gh issue view 514 --repo OntologyAgent/ai-gateway --json title,body,labels,comments`；`gh api repos/OntologyAgent/ai-gateway/issues/comments/8308964464,8308984870,8309520055,8309533213` | GitHub Issue #514 | 故事正文规范化 SHA-256 `21c43fbca2d1939b0e43ea33119044c0cc000a4f164ca30ea6849bb3391332a7`；story-review 复审 PASS 8308964464；设计确认清单 8309520055；产品总监 2027-01-02 22:54:14 +08:00 逐项确认 1~7（8309533213） | 2027-01-02
- git | `git fetch origin main`；`git diff d16e978c origin/main -- aigateway-admin/src/components/app/ProviderProbeDialog.tsx aigateway-admin/src/pages/ProviderDetail.tsx aigateway-admin/src/pages/Upstreams.tsx`；`git blame`、`git log --reverse` | `origin/main` `808c6281136e910bf6baa5528c83c32f1792a5bd` | 三文件自 #513 基础提交 `d16e978c` 至 `808c6281` 无差异；4 处源码行来自初始提交 `52426daa`（2026-12-19）；#250/#251/#101/#270 未改三文件 | 2027-01-02
- 命令行 | 临时 `mktemp -d` 副本中运行 oxlint 1.98.0 / 1.97.0 + `python3 scripts/quality_gate.py lint` | `origin/main` `808c6281` 的 `aigateway-admin` | 1.97 命中 94（门禁通过）；1.98 命中 98（超上限 94，新增 4 处：ProviderProbeDialog.tsx:31、ProviderDetail.tsx:107、ProviderDetail.tsx:133、Upstreams.tsx:177）；其他规则计数 10/5/4 不变 | 2027-01-02
- 命令行 | 临时副本应用最小改法后运行 oxlint 1.98.0/1.97.0、`python3 scripts/quality_gate.py lint` 与相关前端测试 | `aigateway-admin` | 1.98 与 1.97 均 94 条、`quality_gate.py lint` 通过；引用三文件的 20 个前端测试文件（108 条）全过 | 2027-01-02
- 读文件 | `aigateway-admin/package.json`、`aigateway-admin/package-lock.json`、`scripts/quality_gate.py`、`scripts/quality-gate.conf`、`aigateway-admin/.oxlintrc.json`、`aigateway-admin/tests/frontend/*.mjs` | 仓库 main `808c6281` | `lint:gate = oxlint -f json . \| python3 ../scripts/quality_gate.py lint`；上限 `LINT_REACT_SET_STATE_IN_EFFECT_MAX=94`；`quality_gate.py` 对新规则按 0 计且低于上限需改小 conf；现有 4 处 `eslint-disable-next-line react-hooks/exhaustive-deps`，无 `oxlint-disable` 或 set-state-in-effect 豁免先例；引用三文件的 20 个测试不锁定 4 处 effect/load 写法 | 2027-01-02
- 读文件 | `/Users/luofisher/.orca/process-rules/design.md`、`workflow.md`、`requirements.md` | 本机流程规则真源 | 设计五件事结构、确认前置、同类清单一次列全、双线检查、人话讲解、验证映射不写测试名、正文 SHA-256 归一化口径 | 2027-01-02
- 读文件 | `docs/conventions/README.md`、`frontend.md`、`clean-code.md`、`docs/references/README.md` | 仓库工程规范与参考实现登记 | 改法沿用既有组件与令牌、不做无关重构；未移植参考实现代码，无需参考克隆 | 2027-01-02
