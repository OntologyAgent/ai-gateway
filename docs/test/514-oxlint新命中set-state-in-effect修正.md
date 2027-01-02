# #514 oxlint 1.98 set-state-in-effect 4 处修正测试方案

## 基本信息

- 关联议题：#514（技术债，P2，v0.4.0）；故事正文规范化 SHA-256 `21c43fbca2d1939b0e43ea33119044c0cc000a4f164ca30ea6849bb3391332a7`；设计文档 `docs/design/514-oxlint新命中set-state-in-effect修正.md`（设计审核 PASS 8309804302/状态 8309806921；产品总监确认 1~7 评论 8309533213、清单 8309520055）。
- 分支与工作树：`OntologyAgent/issue-514-design`；`/Users/luofisher/orca/workspaces/AI-Gateway/issue-514-design`；基线提交 `8de2ace3dc3d92068dddec5db71be453d1de92e4`。
- 测试范围：
  - AC-1：`ProviderProbeDialog.tsx` 渲染期重置（删除 `useEffect`、按 `{open,endpoints}` 内容/稳定键变化重置且仅 `open` 为真重置、新数组引用不循环置状态）；`ProviderDetail.tsx`/`Upstreams.tsx` 拆 `fetchData`（仅异步 setState）与 `load`（同步 `setLoading(true)`/`setProbes({})` 后调 `fetchData`），挂载 effect 只调 `fetchData`；`ProviderDetail.tsx` 官方计价草案改 `{key,list}` 请求键状态与渲染派生、`onApplied` 按 `draftsKey` 写回；lint 门禁上限 94、`.oxlintrc.json`、`quality_gate.py`、CI、`package.json`/`package-lock.json` 不变、无 `oxlint-disable`/豁免。
  - AC-2：既有前端测试/纯函数测试/行为不回归（三文件既有断言不删改、调用方不变、权限矩阵与能力探测降级不变）；升级 oxlint 1.98 后 lint 门禁、前端单测、构建与三项必需 CI 全绿。
  - AC-3：净差异仅三文件 4 处与必要测试/说明，无无关前端/规则/配置/依赖改动；PR 与关闭记录引用 #513。
  - 不测范围：后端/Rust、接口形状、库结构与迁移、权限矩阵真值（只做逐角色一致性核对）、真实上游与生产环境；不把 1.98 安装进 `package.json`/`package-lock.json`。
- 测试框架与模拟(Mock)策略：
  - 前端 `aigateway-admin/tests/frontend/oxlintSetState514.test.mjs`，沿用仓库 `node:test` 方式，在 `aigateway-admin/scripts/check-frontend-pure.mjs` 追加一行 `import "../tests/frontend/oxlintSetState514.test.mjs";`。
  - 仓库无 jsdom/组件渲染环境。用**源码抽取 + `new Function` 执行实现源码本身**（参考 #545 做法）：`ProviderProbeDialog` 抽取 `rows/running/stream` 到 `switchMode` 之间的顶部片段，模拟 React 渲染期 hook 与 setState 重渲染收敛（50 轮上限检测循环置状态）；`ProviderDetail`/`Upstreams` 抽取 `fetchData`/`load` 的 `useCallback` 声明，用可控延迟(deferred)模拟 `fetchProviders`/`fetchEndpoints`/`fetchPresets`/`fetchGatewayConfig` 并记录每次 setter 与请求发起处的 setter 数；`ProviderDetail` 草案抽取 `draftsKey`、`pricingDrafts`、草案 `useEffect` 回调与 `OfficialPricingDraftSheet.onApplied` 箭头函数执行。另做源码结构断言与配置/文件守卫。
  - 权限夹具从 `aigateway-admin/server/auth/permissions.py` 的 `MATRIX_ZH` 解析真实矩阵生成逐角色动作集合，不配只放行顺路径：系统超管、内部成员、绑定组织管理员、团队管理员、独立团队管理员，并覆盖成本管理员、内部只读、运维。
  - 测试数据只用合成对象/哨兵字符串，不读 `.local/`、`keys/`，不写磁盘、不建临时目录、不占端口、不依赖绝对日期/当前时间；全量扫描用 `node aigateway-admin/scripts/check-time-assumptions.mjs` 验证 0 违规。
- 实现契约（开发者对齐；测试按此抽取执行，契约在交付说明同步）：
  1. `ProviderProbeDialog.tsx`：删除 `useEffect` 导入与调用；在 `rows`/`running`/`stream` 三个 `useState` 之后、`switchMode` 之前声明一个 `useState` 记录上一次 `{ open, endpoints }`，初始值不得等于首次 `open=true` 的 props（推荐 `{ open: false, endpoints: [] as Endpoint[] }`）；当前 props 与记录不同时更新记录，且仅当 `open` 为真时 `setRows(endpoints.map((endpoint) => ({ endpoint, state: "wait" })))` 与 `setRunning(false)`；比较按端点 id 内容或稳定键，不按数组引用比较；`stream` 不重置。重置片段只使用 `useState`、`open`、`endpoints` 及上述状态，不依赖外部 helper。
  2. `ProviderDetail.tsx`/`Upstreams.tsx`：新增 `const fetchData = useCallback(() => { ... }, []);`，只放请求与 `.then/.catch/.finally` 内异步 setState，不含同步 `setLoading(true)`/`setProbes({})`，不调用 `load()`；`load` 保留 `setLoading(true)`、`setProbes({})` 后调用 `fetchData()`；挂载 `useEffect(() => { fetchData(); }, [fetchData]);` 只调 `fetchData()`；`ProviderDetail.tsx` 的 `ProviderModelManageDialog onRefresh`、`PlanApplyDialog onApplied`、`OfficialPricingDraftSheet onApplied` 与 `Upstreams.tsx` 的两个 `onApplied` 继续调 `load()`（`Upstreams.tsx` 草案 Sheet 保持 `onApplied={load}`）；初始 `loading=true`、`probes={}` 不变。
  3. `ProviderDetail.tsx` 草案：`const [loadedDrafts, setLoadedDrafts] = useState<{ key: string; list: PricingDraft[] }>({ key: "", list: [] });`；`const draftsKey = canReadPricing && provider?.id && modelNames.length > 0 ? provider.id + "|" + modelsKey : "";`（键随接入方 id 与模型集合变化、同输入稳定）；`const pricingDrafts = draftsKey && loadedDrafts.key === draftsKey ? loadedDrafts.list : [];`；草案 `useEffect` 依赖含 `draftsKey`（推荐只写 `[draftsKey]`；不要同时列出 `provider` 与 `modelNames`，否则 `react-hooks(exhaustive-deps)` 从 4 降到 3，`quality_gate.py lint` 会因「低于上限需改小 conf」失败，而本议题禁止改 conf），`if (!draftsKey) return;` 不写状态，请求成功/失败均 `setLoadedDrafts({ key: draftsKey, list })`，清理 `cancelled = true`；`OfficialPricingDraftSheet onApplied` 继续 `load()`，仅 `draftsKey` 成立时按 `draftsKey` 写回；不再出现 `setPricingDrafts`。
  4. 不改 `scripts/quality-gate.conf` 的 `LINT_REACT_SET_STATE_IN_EFFECT_MAX=94`、`.oxlintrc.json`、`scripts/quality_gate.py`、CI 脚本、`package.json`/`package-lock.json`（#513 升级时由升级 PR 单独改 oxlint 版本）、任意 `oxlint-disable`/eslint 豁免、既有测试断言。

## 逐条 AC 覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | `AC-1 ProviderProbeDialog 结构：移除 useEffect，渲染期记录上次 {open,endpoints} 且无豁免注释`、`AC-1 ProviderProbeDialog 行为：首次打开重置等待态，关闭不重置，重开保留测法并重置`、`AC-1 ProviderProbeDialog 行为：线路集合变化重置，新数组同内容不重置、不循环置状态`、`AC-1 ProviderDetail 取数拆分结构：fetchData 仅异步 setState、load 同步重置、挂载 effect 只调 fetchData`、`AC-1 ProviderDetail fetchData 行为：直接调用不同步写状态，成功/失败/收尾与改前等价`、`AC-1 ProviderDetail load 行为：事件刷新同步重置 loading/probes 后重新取数`、`AC-1 Upstreams 取数拆分结构：fetchData 仅异步 setState、load 同步重置、挂载 effect 只调 fetchData`、`AC-1 Upstreams fetchData/load 行为：同步重置、异步写入、错误与收尾与改前等价`、`AC-1 pricingDrafts 结构：请求键状态 {key,list}、draftsKey 与渲染派生、无 setPricingDrafts 同步清空`、`AC-1 pricingDrafts 行为：条件不成立不请求不写状态、切换请求键先空后新、旧响应不落地`、`AC-1 pricingDrafts onApplied 行为：按当前 draftsKey 写回并刷新 load，失败不覆盖`、`AC-1 AC-2 权限矩阵逐角色：入口与能力判定不变，draftsKey 受 canReadPricing 门控，403 降级为空`、`AC-1 lint 门禁配置不变：上限 94、.oxlintrc 规则、quality_gate.py 原样、无 oxlint-disable/豁免`、`AC-1 CI 与依赖配置不变：lint:gate 脚本、CI 必需步骤、oxlint 版本范围与锁文件一致、无覆盖/补丁` | 自动化单测：`cd aigateway-admin && node --test tests/frontend/oxlintSetState514.test.mjs`（源码结构 + 抽取源码模拟执行）；lint 门禁：在含 oxlint 1.98 的依赖树（#513 依赖升级分支或等价本地 1.98 验证环境）运行 `npm run lint:gate`（等价的只读命令：`"$TMP/node_modules/.bin/oxlint" -f json . \| python3 ../scripts/quality_gate.py lint`，$TMP 临时目录自清、不改 package/lock），确认 `react(set-state-in-effect)` 98→94 且四文件 0 命中、其他规则 10/5/4 不变；对照本方案「失败证据」1/2 与「变异证据」 | 基线 `8de2ace3`：新测试 `tests 17 / pass 5 / fail 12`（12 例 RED，摘要见「失败证据」1）；本机 1.97.0 `npm run lint:gate` 通过（113 条，其中 set-state-in-effect 94）；等价 1.98.0 临时环境基线 98>94 不过（4 处新命中定位 `ProviderProbeDialog.tsx:31`、`ProviderDetail.tsx:107`、`ProviderDetail.tsx:133`、`Upstreams.tsx:177`），临时应用设计改法后 94 通过且其他规则 10/4/5 不变（临时改动已还原，三文件 sha256 回到基线） | 无（自动化）；升级验证留证：`FM-05`/`FM-09` 回归时一并跑 `node aigateway-admin/scripts/verify-app.mjs --feature FM-05,FM-09`，并把 1.98 门禁输出（修复前 98 与命中清单、修复后 94 与四文件 0 命中、配置无 diff）保存到 `aigateway-admin/.local/verify-app/<run-id>/lint-1.98/`（不提交版本库）；验收环境为 #513 升级后的依赖树或等价 1.98 环境时执行 `cd aigateway-admin && npm run lint:gate`。注意：实测低于 94 时 `quality_gate.py` 会要求改小 conf，本议题禁止改 conf，须保持正好 94 |
| AC-2 | `AC-2 ProviderProbeDialog 调用方不变：ProviderDetail/Providers 传参表达式保持原样`、`AC-2 ProviderDetail 事件刷新调用方仍调 load：onRefresh、确认框与草案 Sheet onApplied`、`AC-2 Upstreams 事件刷新调用方仍调 load：确认框 onApplied 与草案 Sheet`、`AC-1 AC-2 权限矩阵逐角色：入口与能力判定不变，draftsKey 受 canReadPricing 门控，403 降级为空` + 既有回归：引用三文件的 20 个前端测试文件（108 例）与全量 `node --test scripts/check-frontend-pure.mjs`（登记新测试前 666 例全过；登记后 683 例中本方案 12 例 RED、其余 671 例全过） | 自动化单测：`cd aigateway-admin && node --test tests/frontend/oxlintSetState514.test.mjs`；既有回归逐文件实跑（`rg -l 'ProviderProbeDialog\|ProviderDetail\|Upstreams' tests/frontend/` 共 20 个文件，逐个 `node --test <文件>`）；全量 `node --test scripts/check-frontend-pure.mjs`；`node aigateway-admin/scripts/check-time-assumptions.mjs`（仓库根，期望 0 违规）；升级分支上 `npm run lint:gate`、`npm run build` 与三项必需 CI（管理面、数据面、依赖漏洞扫描）；页面回归用 `node aigateway-admin/scripts/verify-app.mjs --feature FM-04`、`--feature FM-05`、`--feature FM-09`（或 `--plan docs/test/514-oxlint新命中set-state-in-effect修正.md --ac AC-2`） | 基线 `8de2ace3`：既有 20 个文件 108/108 通过、既有断言未删改；新测试 12 例 RED（摘要见「失败证据」1）；临时实现验证：新测试 17/17、既有 20 文件 108/108、全量 683/683、时间假设 0、`npm run build` 与 1.97/1.98 门禁通过（验证后已还原产品文件，哈希见「失败证据」3）；变异 M4/M5 证明调用方与权限守卫有效 | `FM-04`（`/providers` 接入方清单卡片/菜单正常，`测试全部线路` 菜单入口按写/探测权限显示）；`FM-05`（`/providers/:id` 接入方详情：线路行「测试」、`测试全部线路` 弹窗打开重置等待态、流式/非流式测法切换与关闭重开保留测法、`官方计价草案` 入口显隐与切换接入方不显示旧草案、余额查询入口按权限、管理模型/同步模型入口按权限）；`FM-09`（`/upstreams` 模型与路由：加载/刷新/探测/待重载提示、分组展开、`测试` 按 `canProbe` 显示）。命令：`node aigateway-admin/scripts/verify-app.mjs --feature FM-04,FM-05,FM-09`；证据保存到 `aigateway-admin/.local/verify-app/<run-id>/FM-04/`、`FM-05/`、`FM-09/`（截图、接口返回 JSON、日志；口令、Cookie、令牌不写入证据与截图） |
| AC-3 | `AC-1 lint 门禁配置不变：上限 94、.oxlintrc 规则、quality_gate.py 原样、无 oxlint-disable/豁免`、`AC-1 CI 与依赖配置不变：lint:gate 脚本、CI 必需步骤、oxlint 版本范围与锁文件一致、无覆盖/补丁`、`AC-2 ProviderProbeDialog 调用方不变…`、`AC-1 AC-2 权限矩阵逐角色…` + 净差异人工审阅 | 自动化单测（配置、CI、package/lock、禁用注释守卫）+ 人工审阅 `git diff --stat origin/main...HEAD`（实现 PR 合入后）与逐文件 diff | 基线守卫 5 例 GREEN（历史守卫），经变异 M1~M6 验证会失败并恢复（见「变异证据」）；基线净差异仅设计文档，提交范围见「失败证据」3 | 人工审阅：`git diff --stat origin/main...HEAD` 实现改动仅 `aigateway-admin/src/components/app/ProviderProbeDialog.tsx`、`aigateway-admin/src/pages/ProviderDetail.tsx`、`aigateway-admin/src/pages/Upstreams.tsx` 三个文件，另有 `aigateway-admin/tests/frontend/oxlintSetState514.test.mjs`、`aigateway-admin/scripts/check-frontend-pure.mjs` 一行 import、`docs/test/514-*.md`；无无关前端代码、无 `scripts/quality-gate.conf`/`.oxlintrc.json`/`quality_gate.py`/CI/`package.json`/`package-lock.json` 改动、无 `oxlint-disable`/豁免；PR 正文与议题关闭记录引用 #513 说明升级恢复条件（#513 rebase 后依赖升级与三项检查恢复）。证据：PR 正文差异清单与评审记录、Issue 关闭评论引用 #513 |

## 四处修正的行为等价/收紧对照

| 命中 | 改前行为 | 改后行为（契约） | 等价/收紧判定 | 测试落点 |
| --- | --- | --- | --- | --- |
| 1 `ProviderProbeDialog.tsx:31` | `useEffect` 在 `open` 变 true 或 `endpoints` 引用变化时同步 `setRows(等待态)`、`setRunning(false)`；`open=false` 不重置；`stream` 保留 | 删除 `useEffect`；渲染期比较上次记录的 `{open,endpoints}`（按端点 id 内容/稳定键），变化时更新记录，仅 `open` 为真时重置 rows/running；`open=false` 不重置、`stream` 不重置、关闭重开与首次 `open=true` 均重置 | 等价；必要收紧：同内容新数组引用不再重置（`Providers` 每次渲染可能传新 `[]`/新数组，若按引用比较会在渲染期反复 setState/循环渲染；本次按任务要求以内容/稳定键判定） | 结构 1、行为 2/3、调用方 4 |
| 2 `ProviderDetail.tsx:107` | `load` 同步 `setLoading(true)`、`setProbes({})` 后取数；effect 调 `load()`，1.98 跟踪到同步 setState | `fetchData` 只含请求与 `.then/.catch/.finally` 异步 setState；`load` 同步重置后调用 `fetchData`；挂载 effect 只调 `fetchData`；事件刷新仍调 `load` | 等价：初始 `loading=true`、`probes={}`，挂载时去掉一次同值同步 `setLoading(true)` 与空对象 `setProbes({})` 重渲染；请求时机、成功/失败/`setError`/`finally` 结束 loading、网关配置读取均不变 | 结构 5、行为 6/7、事件 8 |
| 4 `Upstreams.tsx:177` | 同命中 2，`load` 同步重置后 `Promise.all([fetchEndpoints(), fetchProviders()])`；effect 调 `load()` | 同命中 2 拆分；挂载 effect 调 `fetchData()`；`onApplied` 仍调 `load` | 等价：初始态、请求时机、`setError`、`finally` 结束 loading、probes 清空路径不变 | 结构 9、行为 10、事件 11 |
| 3 `ProviderDetail.tsx:133` | 条件不成立时 effect 同步 `setPricingDrafts([])`；切换接入方/模型集合时新草案返回前短暂显示旧草案 | `loadedDrafts = {key,list}`；`draftsKey` 由 `canReadPricing && provider?.id && modelNames 非空` 计算（含接入方 id 与模型集合）；`pricingDrafts` 渲染派生，键不匹配或 `draftsKey` 为空时为 `[]`；effect 空键直接 `return`，按 `draftsKey` 写回；`onApplied` 按 `draftsKey` 写回 | 等价 + 设计确认第 4 项接受的收紧：条件不成立时不再同步清空（派生 `[]`），按钮显隐与空态不变；切换接入方/模型集合后新草案返回前显示空，不显示上一请求键旧草案；权限判定不变 | 结构 12、行为 13、`onApplied` 14、权限 15 |

## 不改清单与共享断言同步清单

- 不改清单（测试与人工验收核对）：`scripts/quality-gate.conf`（`LINT_REACT_SET_STATE_IN_EFFECT_MAX=94` 及其他规则上限值不变）、`aigateway-admin/.oxlintrc.json`（sha256 `b4d344818a1e1bf43997e4744a9153c8eef770c98b58229cd86363dabb85ded4`）、`scripts/quality_gate.py`（sha256 `3ca7427780640c8653e1979bfd0211644430bb3e3c3c15ff78b692af26735d4d`）、`.github/workflows/ci.yml` 步骤、`package.json` 的 `lint:gate`/`lint`/`test:pure` 脚本与 `package-lock.json` 根 `devDependencies.oxlint` 一致性（#513 升级时只由升级 PR 改 oxlint 版本范围与锁版本，本测试按 `^1.x.y≥1.94` 与锁文件一致断言，不写死 1.97/1.98）、无 `oxlint-disable`/set-state-in-effect 豁免、既有 `eslint-disable-next-line react-hooks/exhaustive-deps` 仅 4 处且不在三文件内；不改 `can()`/`RequireAction`/`canReadPricing`/`canProbe`/`canReadBalance`/权限矩阵/403 与能力探测降级文案/展示列能力判定；不改 `Providers.tsx` 与 `ProviderDetail.tsx` 对 `ProviderProbeDialog` 的传参；不改既有前端测试断言；不涉及 `Keys.tsx`/`TeamDetail.tsx`/`OrganizationDetail.tsx`。
- 共享断言同步清单：

| 文件 | 改动 | 原因 |
| --- | --- | --- |
| `aigateway-admin/scripts/check-frontend-pure.mjs` | 追加一行 `import "../tests/frontend/oxlintSetState514.test.mjs";` | 注册新前端测试（最小追加，位于既有尾部 import 后）；若 #492 先合入 main 改为自动发现，开发/测试合并 main 时按语义保留自动发现并删除本行即可避免重复执行 |
| 既有前端测试（引用三文件的 20 个文件，108 例） | 未改 | 逐文件基线实跑全通过（108/108），临时实现下仍 108/108；核对无测试 regex 精确锁定旧 `useEffect`/`load`/`setPricingDrafts` 写法，无需语义交集同步 |
| 产品代码/设计/需求/流程规则/后端 | 未改（本任务只交测试与方案） | 基线三文件 sha256 记录见「失败证据」3，临时验证后已还原 |

## 失败证据

基线 `8de2ace3dc3d92068dddec5db71be453d1de92e4`（未含 #514 实现），在 `aigateway-admin/` 下运行：

```bash
node --test tests/frontend/oxlintSetState514.test.mjs
```

1. 新测试 RED 结果：`tests 17 / pass 5 / fail 12`（退出码 1）。12 例失败用例与摘要：
   - `AC-1 ProviderProbeDialog 结构…`：`ProviderProbeDialog.tsx 不应再导入或调用 useEffect（命中 1 须靠渲染期重置消除）`。
   - `AC-1 ProviderProbeDialog 行为：首次打开重置等待态…`、`AC-1 ProviderProbeDialog 行为：线路集合变化重置…`：抽取片段含旧 `useEffect`，执行报 `ReferenceError: useEffect is not defined`（旧同步 effect 写法无法在渲染期契约下执行）。
   - `AC-1 ProviderDetail 取数拆分结构…`、`AC-1 ProviderDetail fetchData 行为…`、`AC-1 ProviderDetail load 行为…`：`应保留 const fetchData = useCallback(...)`（基线无 fetchData，effect 直接调 load）。
   - `AC-1 Upstreams 取数拆分结构…`、`AC-1 Upstreams fetchData/load 行为…`：`应保留 const fetchData = useCallback(...)`。
   - `AC-1 pricingDrafts 结构…`：`ProviderDetail.tsx 不得再保留 setPricingDrafts 状态写入`。
   - `AC-1 pricingDrafts 行为…`、`AC-1 AC-2 权限矩阵逐角色…`：`ProviderDetail.tsx 需声明 const draftsKey = ...（由 canReadPricing 与 provider?.id、modelNames 非空计算，条件不成立为空串）`。
   - `AC-1 pricingDrafts onApplied 行为…`：`onApplied 不得再写旧 setPricingDrafts`。
   - 5 例基线 GREEN（历史守卫，均经变异验证）：`AC-2 ProviderProbeDialog 调用方不变…`、`AC-2 ProviderDetail 事件刷新调用方仍调 load…`、`AC-2 Upstreams 事件刷新调用方仍调 load…`、`AC-1 lint 门禁配置不变…`、`AC-1 CI 与依赖配置不变…`。
2. 既有相关前端测试基线实跑（均通过，无旧断言冲突）：20 个文件 108/108（`chatConfigForms` 5、`chatWriteBoundary` 3、`confirmCard` 6、`dualLineWriteCoverage` 5、`endpointBasics` 5、`endpointCapability` 4、`endpointControls` 5、`endpointProbe` 7、`governanceReauth` 2、`providerCredentialDiagnostics` 3、`providerCredentialForm` 4、`providerDisplayFields` 5、`providerIconColor` 2、`providerModelManage` 10、`providerModelSync` 7、`providerWizardFlow` 9、`pulsoIconMigration` 7、`routesOrder` 3、`uiTypography` 10、`unifiedWriteConfirm` 6）。全量 `node --test scripts/check-frontend-pure.mjs` 登记前 `tests 666 / pass 666 / fail 0`；登记后基线 `tests 683 / pass 671 / fail 12`（12 例全为本方案新测试）。`node aigateway-admin/scripts/check-time-assumptions.mjs` 退出码 0。
3. 可满足性验证（临时应用设计改法，不入库；验证后已 `git checkout --` 还原）：
   - 临时实现下：新测试 `17/17` 通过；既有 20 文件 `108/108`；全量 `check-frontend-pure.mjs` `683/683`；时间假设 0；`npm run build` 成功；本机 oxlint 1.97.0 `npm run lint:gate` 通过（113 条，set-state-in-effect 94）；等价 oxlint 1.98.0 临时环境（`/tmp/oxlint198-514.*`，npm 缓存与临时目录自清，不改 package/lock）`react(set-state-in-effect)` 94、`only-export-components` 10、`purity` 5、`exhaustive-deps` 4，`quality_gate.py lint` 通过（修复前基线同环境为 98>94 不过、四文件命中 4 处）。
   - 重要提示：草案 effect 依赖若同时写 `provider` 与 `modelNames`（如 `[draftsKey, provider, modelNames]`），`exhaustive-deps` 会从 4 降到 3，`quality_gate.py lint` 因「低于上限需改小 conf」失败；推荐依赖只写 `[draftsKey]`（仍保留 1 条 `exhaustive-deps` 告警，总数 4 不变），测试已固定该约束。
   - 还原后哈希（与基线一致）：`ProviderProbeDialog.tsx` `f6aabd394a9ab2fb8c704092f7e76852156065427c62d3d5311bceeba37d2dfe`、`ProviderDetail.tsx` `98b682c1e34879de28d679c2f1836140bc7d8c1f7c371cb36e4e881096d731b8`、`Upstreams.tsx` `568efa4211ce2e51bdf7e2348b96357b26c75f059b4ebb967abe811254b0ba32`；`Providers.tsx` `e29a39de345c1f4fef76dd317b0584b7d51ec5e353a841ba71ccf452c4e720fe`；`package.json` `6e70e4e7f5fb4510f5f1a19149c167918c82fa372350ffdb418014cd52a4fa2b`；`package-lock.json` `2fa3602afbae4584d0146798464bd017227a8609b52212067e69c0fd1bb60cb9`；`scripts/quality-gate.conf` `60c6502b067702f14126f95abc258fbf8b6a6a33a1397ce120743d53796d772f`。
   - 本地提交范围：只提交 `aigateway-admin/tests/frontend/oxlintSetState514.test.mjs`、`aigateway-admin/scripts/check-frontend-pure.mjs`（一行 import）、`docs/test/514-oxlint新命中set-state-in-effect修正.md`；未 push。

## 变异证据

对基线 GREEN 守卫与行为约束做临时变异，逐项恢复并核对 sha256（变异不进入提交）：

| 变异 | 变异点 | 失败现象 | 恢复后 sha256（与基线一致） |
| --- | --- | --- | --- |
| M1 放宽上限 | `scripts/quality-gate.conf` `LINT_REACT_SET_STATE_IN_EFFECT_MAX=94` → `98` | `AC-1 lint 门禁配置不变…` 失败：`LINT_REACT_SET_STATE_IN_EFFECT_MAX 必须保持 94`（1 例） | `60c6502b067702f14126f95abc258fbf8b6a6a33a1397ce120743d53796d772f` |
| M2 加豁免注释 | `ProviderDetail.tsx` 加 `// oxlint-disable-next-line react/set-state-in-effect` | `AC-1 lint 门禁配置不变…` 失败：`前端源码不得新增 oxlint-disable`（1 例） | `98b682c1e34879de28d679c2f1836140bc7d8c1f7c371cb36e4e881096d731b8` |
| M3 改 lint:gate 脚本 | `package.json` `lint:gate` 加 `--quiet` | `AC-1 CI 与依赖配置不变…` 失败：`lint:gate 脚本命令不变`（1 例） | `6e70e4e7f5fb4510f5f1a19149c167918c82fa372350ffdb418014cd52a4fa2b` |
| M4 改调用方入参 | `Providers.tsx` `endpoints={probeFor ? (byProvider.get(probeFor.id) ?? []) : []}` 改为 `probeFor ? byProvider.get(probeFor.id) \|\| [] : []` | `AC-2 ProviderProbeDialog 调用方不变…` 失败：`Providers.tsx 调用 ProviderProbeDialog 仍传 endpoints={...}`（1 例） | `e29a39de345c1f4fef76dd317b0584b7d51ec5e353a841ba71ccf452c4e720fe` |
| M5 改权限判定 | `ProviderDetail.tsx` `const canReadPricing = can("config.read");` → `can("config.write")` | `AC-1 AC-2 权限矩阵逐角色…` 失败：`canReadPricing 仍取 config.read`（1 例） | `98b682c1e34879de28d679c2f1836140bc7d8c1f7c371cb36e4e881096d731b8` |
| M6 锁文件单边改版本 | `package-lock.json` 根 `"oxlint": "^1.94.0"` → `"^1.97.0"` | `AC-1 CI 与依赖配置不变…` 失败：`package-lock 根 devDependencies.oxlint 与 package.json 一致（未单边改版本）`（1 例） | `2fa3602afbae4584d0146798464bd017227a8609b52212067e69c0fd1bb60cb9` |
| M7 行为：按引用比较重置 | `ProviderProbeDialog.tsx` 临时实现以 `resetKey.endpoints !== endpoints` 比较（新数组同内容每次重置） | `AC-1 ProviderProbeDialog 行为：线路集合变化重置，新数组同内容不重置、不循环置状态` 失败：`第 1 次同内容新数组渲染不应触发渲染期 setState`（1 例） | `f6aabd394a9ab2fb8c704092f7e76852156065427c62d3d5311bceeba37d2dfe` |

说明：既有测试断言未改动，`git diff --name-only 8de2ace3`（提交前）仅本方案新增/追加的两处测试文件；变异 M1~M7 均已恢复，工作树仅保留测试与方案改动。

## 人工验收步骤

1. 前提：运维交付含 #514 实现（及 #513 升级后的 oxlint 1.98 依赖树，或等价 1.98 验证环境）的测试环境，被测构建提交 = 当前 PR 完整 head；登录账号按 `docs/environments.md`「验收账号」取得，口令只走环境变量，不写入证据、日志或截图；功能地图编号 `FM-04`（接入方清单）、`FM-05`（接入方详情）、`FM-09`（模型与路由）。
2. `verify-app` 命令：`node aigateway-admin/scripts/verify-app.mjs --feature FM-04,FM-05,FM-09`；按本方案批量：`node aigateway-admin/scripts/verify-app.mjs --plan docs/test/514-oxlint新命中set-state-in-effect修正.md --ac AC-2`。证据保存到 `aigateway-admin/.local/verify-app/<run-id>/FM-04/`、`FM-05/`、`FM-09/`（截图、接口返回 JSON、日志；不提交版本库）。
3. AC-1 lint 门禁复核（测试环境/本地工作树，端口不固定由环境变量提供；升级分支或等价 1.98 环境）：
   - 在含 oxlint 1.98 的依赖树（#513 升级分支或等价临时环境）执行 `cd aigateway-admin && npm run lint:gate`；确认 `react(set-state-in-effect)` 从 98 降到 94（不高于上限 94）、`ProviderProbeDialog.tsx`、`ProviderDetail.tsx`、`Upstreams.tsx` 四文件 0 命中、其他规则 `only-export-components` 10、`purity` 5、`exhaustive-deps` 4 不变、`quality_gate.py lint` 通过；`git diff origin/main...HEAD -- scripts/quality-gate.conf aigateway-admin/.oxlintrc.json scripts/quality_gate.py .github/workflows/ci.yml` 无输出（#513 升级 PR 中 `package.json`/`package-lock.json` 仅 oxlint 版本升级差异）。证据存 `aigateway-admin/.local/verify-app/<run-id>/lint-1.98/` 的修复前后输出与命中对比。
4. AC-2 页面回归：
   - `FM-04`：登录管理面打开「接入方」`/providers`，核对卡片、`新增接入方`/`查询全部余额`/更多操作菜单按角色显隐（系统超管/运维可见写与探测入口；成本管理员、内部只读可见只读与余额入口；内部成员/绑定组织管理员/团队管理员/独立团队管理员 `config.read` 被拒时进入 `/security` 或被既有权限提示挡住，不误报缺能力）；点开某接入方的「测试全部线路」弹窗。
   - `FM-05`：进入 `/providers/:id`，核对名称、线路区块、密钥状态、`接入方`返回；点线路行「测试」看到 200/错误结论；点「测试全部线路」弹窗：
     - 首次打开显示全部线路等待态；点「流式 · 200 字自我介绍」或「非流式 · 只看耗时」切换测法，开始测试看到逐条进度与汇总表；关闭再打开弹窗：测试结果清回等待态，但测法选择保留；线路集合变化后重开按新线路重置；页面不出现循环重渲染/卡死。
     - 有可读权限且匹配到官方计价草案时显示「官方计价草案」按钮，打开 Sheet；切换接入方或模型集合后新草案返回前按钮隐藏/不显示上一接入方旧草案，返回后按新结果显隐；无 `config.read` 权限的账号不请求草案。余额查询入口仅 `provider_balance.read` 角色可见。
   - `FM-09`：打开 `/upstreams`，核对标题、按客户端模型分组、展开/收起、`网关实际尝试顺序`、待重载提示；`canProbe` 角色可见行内「测试」并展示可达/不可达结论，`config.write` 角色可见新增/编辑/上下移/停用，否则隐藏；点击刷新/应用变更后加载态与探测结论清空行为与改前一致。
   - 通过标准：页面可见行为与改动前一致（唯一差异为设计确认第 4 项：切换接入方/模型集合时新草案返回前显示空）；无新增控制台错误与无限重渲染；证据为 `FM-04/`、`FM-05/`、`FM-09/` 下截图与接口返回。
5. AC-3 净差异审阅：按「逐条 AC 覆盖」AC-3 行检查 diff 范围与 #513 引用；证据为 PR 差异清单、评审记录与 Issue 关闭评论链接。
