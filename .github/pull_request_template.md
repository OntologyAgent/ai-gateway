## 做了什么

<!-- 这条故事做了什么；对齐评审表贴在下面 -->

## 怎么验证的

<!-- 跑过哪些检查、哪个测试证明了验收条件；没跑的写清为什么 -->

- [ ] 新功能 / 缺陷修复已在 `CHANGELOG.md` 的“未发布”里加一条（文档、依赖等按需）
- [ ] 功能 PR 已包含测试方案 `docs/test/<议题号>-<短名>.md`，覆盖每条 AC 的测试名、验证方式、失败证据和人工验收步骤（缺测试方案判测试对齐不通过；只有发版 PR 和流程与文档类 PR 不适用，其他关联议题 PR 保留）

<!-- 流程与文档类议题 PR：只有关联 [流程与文档] 议题且经 owner 确认的 PR 才走简化路径；其他关联需求、缺陷或技术债议题的 PR 一律按功能 PR 门禁，不能用“即使关联议题也按文档工具类”绕过。只改流程文档、模板、技能、工具脚本、工作流、规则集、settings、orca.yaml，以及 .gitignore 等仓库配置里的注释（不改配置值）；除下一条无议题小修正外，任何规则文档、.claude/skills、scripts/、.githooks/、.github/workflows/、.github/rulesets/、settings 或 orca.yaml 改动都必须开流程与文档类议题。无议题 PR 例外只限不改变规则含义的纯文字、链接、错别字小修正，且不得落入规则文档、技能、脚本、工作流、规则集、settings、`orca.yaml`，只允许 README 或说明性文档的文字和链接，由需求设计QA 核对并在 PR 评论留当前 head 结论；补关联议题不是流程与文档类时由 owner 确认类别，按原议题完整流程处理。发版相关改动（.claude/skills/release、.claude/skills/release-run 和 docs/release.md）按行为判定：版本号怎么定（版本号规则）、命名、统计口径、说明性文字的改动属流程与文档类但 docs/release.md 整份列入严格核对范围；只有改变升版本操作、门禁、合并角色、停点、备份部署回滚、发布范围和统计行为的改动不属流程与文档类，按技术债故事走完整流程。开题人可写正文，开题人写不需设计理由，流程与文档类议题无需 QA 审核，不走需求设计QA 审核、文档一致性审核或测试代码QA 脚本/模板审核，由 owner 直接确认；类别判定与不需设计理由由 owner 直接确认，议题正文任一字段变化都须重新经 owner 确认；经 owner 确认后由开题人或实施该议题的责任角色直接更新状态标签为 `已设计` 并写状态变更评论；PR 开出后由实施该议题的责任角色直接更新 `开发中` 并写状态变更评论；owner 合并后由 owner 按合并证据关闭议题并标 `已发布`、写状态变更评论；PR 由 owner 直接确认合并，不送 QA 审核；COO 只做事后状态巡检/留痕、依赖跟踪、超时告警与风险升级，不承接状态改签，不暂存、不转交、不代找 owner，不确认流程与文档类议题/PR，不合并任何 PR；需要 owner 确认的关闭直接交产品总监判断，产品总监判断不了再由产品总监找 owner。流程与文档类 PR 不得删除或跳过必需检查。改脚本必须有对应单元测试，单测放 aigateway-admin/tests/backend/ 或显式加入 CI，并随所属议题一起提交、随 CI 通过；无单测的改动允许在正文写清原因和实际验证命令与结果（YAML/JSON 解析、actionlint 或等价检查、与 main 对比必需检查和规则上下文、hook/setup 演练），由 owner 直接确认（不出 QA 审核结论）；docs/release.md 整份、.claude/skills/release、.claude/skills/release-run、scripts/release.py、scripts/build-images.sh、scripts/prod-data.sh、门禁、发版和生产数据相关脚本、钩子、orca.yaml（setup/archive 会执行 shell，按钩子同类处理）、工作流、规则集和 settings 列入严格核对范围，由 owner 逐行核对、按对象实跑并直接确认，不出 QA 审核结论；工作流、规则集、settings、orca.yaml 兜底也适用，门槛只升不降，需与 main 的 .github/workflows/ci.yml、.github/rulesets/main.json、settings、orca.yaml 逐项对比，覆盖 CI 检查和合并权限。只有发版 PR 和流程与文档类 PR 不要求测试方案，其他关联议题 PR 保留；不做 UAT、不占测试环境；全部流程与文档类 PR 由 owner 合并，合并即生效，不进版本范围。规则见 docs/workflow.md -->

## 对齐评审

| 验收条件 | 实现在哪 | 哪个测试证明它 | 结论 |
| --- | --- | --- | --- |
| … | `文件:行` | `测试名` | 对齐 / 没做到 / 测不到 |

验收条件之外的行为：没有

<!-- PR 开出后独立的测试代码QA 会自动在本 PR 评论对齐评审表和 VERDICT，只审不合并；合并前最终审核由产品经理功能验收结论或责任角色直接送审触发；流程与文档类 PR 不适用 QA 最终审核，由 owner 直接确认合并；COO 只做事后状态巡检/留痕、依赖跟踪、超时告警与风险升级。规则见 docs/workflow.md -->

Closes #
