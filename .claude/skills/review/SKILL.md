---
name: review
description: Use when the independent test-code QA reviews an AI-Gateway pull request, its test plan and tests, fills the alignment table, or decides whether gates allow merging.
---

# 对齐评审

规则以 `docs/workflow.md` 的“对齐”一节为准。由独立的测试代码QA 执行，只读核对，不改产品代码、工具脚本、测试或实现。自动 PR 评审只审不合并；合并前最终审核由产品经理功能验收结论或 COO 派单触发。

流程与文档类议题 PR 按 `docs/workflow.md` 的“流程与文档类议题”处理：只有关联 `[流程与文档]` 议题且需求设计QA 前审 PASS 的 PR 才走简化路径（前审结论由需求设计QA 给出，COO 贴到议题评论并带正文内容哈希）；前审 PASS 后由 COO 将状态改为 `已设计`；PR 开出后进入 `开发中`，由 COO 派单；不做功能对齐评审；只有发版 PR 和前审 PASS 的流程与文档类 PR 不要求测试方案，其他关联议题 PR 保留；不做 UAT、不占测试环境；发版相关改动（`.claude/skills/release`、`.claude/skills/release-run` 和 `docs/release.md`）按行为判定：版本号怎么定（版本号规则）、命名、统计口径、说明性文字的改动属流程与文档类但 `docs/release.md` 整份列入严格审核范围；只有改变升版本操作、门禁、合并角色、停点、备份部署回滚、发布范围和统计行为的改动不属流程与文档类，按技术债故事走完整流程；需求设计QA 审文档一致性（合并前在 PR 分支逐条核对，同一规则在 `main` 重复出现的全部位置一并改到，合并后以 `main` 为准），测试代码QA 审脚本和模板。流程与文档类 PR 不得删除或跳过必需检查。改脚本必须有对应单元测试，单测放 `aigateway-admin/tests/backend/` 或显式加入 CI，并随所属议题一起提交、随 CI 通过；无单测的改动允许在 PR 正文写清原因和实际验证命令与结果，核对 YAML/JSON 解析、`actionlint` 或等价检查、与 `main` 对比必需检查和规则上下文、hook/setup 演练；`docs/release.md` 整份、`.claude/skills/release`、`.claude/skills/release-run`、`scripts/release.py`、`scripts/build-images.sh`、`scripts/prod-data.sh`、门禁、发版和生产数据相关脚本、钩子、`orca.yaml`（`setup`/`archive` 会执行 shell，按钩子同类处理）、工作流、规则集和 settings 逐行审，按对象实跑；工作流、规则集、settings、`orca.yaml` 兜底也适用，门槛只升不降，需与 `main` 的 `.github/workflows/ci.yml`、`.github/rulesets/main.json`、settings、`orca.yaml` 逐项对比，覆盖 CI 检查和合并权限。双 QA PASS 绑定当前完整 head SHA，head 变更须重审，证据发 PR 评论；全部流程与文档类 PR 由 owner 合并，合并即生效，不进版本范围。

1. 读议题的验收条件（以议题当前内容为准）、PR 正文和测试方案 `docs/test/<议题号>-<短名>.md`。按改动面读 `docs/conventions/` 对应规范与验收清单。功能 PR 指实现需求、缺陷或技术债 Issue 验收条件的 PR；流程与文档类议题的 PR 不属功能 PR，只有关联 `[流程与文档]` 议题且需求设计QA 前审 PASS 的 PR 才走该类简化路径，其他关联需求、缺陷或技术债议题的 PR 一律按功能 PR 门禁，不能用“即使关联议题也按文档工具类”绕过。流程与文档类改动限于流程文档、模板、技能、工具脚本、工作流、规则集、settings、`orca.yaml`，以及 `.gitignore` 等仓库配置里的注释（不改配置值）；除下一条无议题小修正外，任何规则文档、`.claude/skills`、`scripts/`、`.githooks/`、`.github/workflows/`、`.github/rulesets/`、settings 或 `orca.yaml` 改动都必须开流程与文档类议题。无议题 PR 例外只限不改变规则含义的纯文字、链接、错别字小修正，且不得落入规则文档、技能、脚本、工作流、规则集、settings、`orca.yaml`，只允许 README 或说明性文档的文字和链接，由需求设计QA 核对并在 PR 评论留当前 head 结论；改产品代码或改变产品运行时行为的 PR 按功能 PR 处理，改产品代码且不关联议题的退回补关联；补关联议题不是流程与文档类时，由需求设计QA 先核对类别，非文档一致性验收按原议题完整流程处理（产品代码指 `gateway/` 和 `aigateway-admin/` 下的服务端与前端代码，不含工具脚本）；不得借文档和工具类逃避功能门禁。功能 PR 缺测试方案，判测试对齐不通过；只有发版 PR 和前审 PASS 的流程与文档类 PR 不适用测试方案，其他关联议题 PR 保留。
2. 审核测试方案和测试覆盖：按 `docs/test/README.md` 检查每条 AC 的测试名、验证方式、失败证据和人工验收步骤；验证方式和测试名是否由测试工程师确定，测试名是否与验收条件对应。测试方案和失败测试在同一 Issue 分支本地提交、随实现一起推送；未推送前按任务单里的工作树路径和提交范围只读访问。
3. 逐条找实现（`文件:行`）和测试（测试名），并确认去掉实现后这个测试会失败；需要验证时在临时副本或分支上试，不改 PR。规范验收清单的结论一并写进报告。
4. 每条给结论：对齐（有实现、有测试且测试会失败）、没做到（意思不一致或只做一部分）、测不到（有实现没测试）。
5. 列出“验收条件之外的行为”：多做出来的行为建议拆成另一条故事，或由产品经理、产品总监确认。
6. 把表贴进 PR 评论或正文：`| 验收条件 | 实现在哪 | 哪个测试证明它 | 结论 |`，表后写一行“验收条件之外的行为”。
7. 合并前最终审核：核对 PR 当前完整 head SHA；检查功能验收结论固定包含 Issue、PR、完整 head SHA、环境构建提交、逐条 AC 证据、时间、操作者、结论、产品经理；结论必须为“通过”。核对环境构建提交 = 当前 PR head = 运维工程师 Issue 评论交付信息里的完整提交，且结论中的完整 head SHA 等于当前 PR head。产品经理在功能验收时把对应的 AC 打勾，合并前核对 Issue 里的 AC 是否全部勾选。“不通过”“证据不足”、head 不一致或任何门禁未满足都退回对应角色，不合并。
8. 合并：按 `docs/workflow.md`“对齐”节的功能 PR 统一门禁逐项核对，不在这里重复列条件。全部门禁满足后由测试代码QA 使用最新完整 head SHA 与 `--match-head-commit` 合并功能 PR，并把合并证据交给 COO；旧 head 的 PASS 无效。发版 PR 的自动对齐审核只作参考；COO 在发版 PR 开出且三项必需检查全绿后派单给测试代码QA 做发版审核，测试代码QA 按 `docs/release.md` 的发版 PR 门禁（六项，第 2 项为对本 head 完成发版审核并 PASS）合并；发版 PR 不适用测试方案。其他 PR（含流程与文档类议题 PR、无议题小修正 PR）由 owner 合并；全部流程与文档类 PR 由 owner 合并。新旧流程按 PR 创建时间区分，生效时间以角色流程修订 PR #317 于 2026-12-28T06:22:30Z 合并进 `main` 的时间为准：生效前创建的 PR 按旧流程由 owner 合并，不追溯要求测试方案；生效后创建的 PR 按新流程，但属于下一条例外 Issue 的除外。例外 Issue：生效前已离开 `规划中` 但尚未开 PR 的 Issue，即使 PR 在生效后才创建，仍按旧流程由 owner 合并；生效前仍在 `规划中` 的 Issue 按新流程。
9. 去重按同一 head 和同一审核类型（如测试覆盖、对齐审核、发版审核）：同一 head 同一审核类型已有最终结论时不重复评审，不同审核类型互不替代；新 head 必须重新审核。
10. 开发工程师和测试工程师不评审自己写的内容；测试代码QA 不写测试或实现。实现与测试的提交互相独立，发现覆盖或实现问题退回对应角色。测试代码QA 与需求设计QA 使用同一套真实高风险口径：只限不可逆数据迁移、破坏性对外协议变更、重大钱/权限风险等真正高风险，由产品总监在任务单标记或审核者提出，常规设计涉及数据结构不自动升档；升 xhigh 由 owner 决定并留痕，不阻塞 high 审核和 COO 推进，除非产品总监明确要求等升档；owner 已定审核档位的议题，派审核任务单时直接用该档位，不先按 high 审一遍；升 xhigh 复审 FAIL 时按问题归属处理：设计问题回 `已设计` 重新审核并通知开发、测试暂停；代码或测试问题回 `开发中` 由对应角色修复。
