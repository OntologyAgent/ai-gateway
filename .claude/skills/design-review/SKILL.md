---
name: design-review
description: Use when the independent requirements-design QA reviews an AI-Gateway design document before tests and implementation start, checking requirement coverage, contracts, impacts, rollback, and verification mapping.
---

# 设计审核

规则以 `/Users/luofisher/.orca/process-rules/design.md` 为准。由独立的需求设计QA 执行，只读核对仓库，只审不改、不合并 PR；审核结论与状态变更评论直接写在 Issue 或 PR 评论。需求/设计类审核由责任角色直接 handoff 需求设计QA 并抄送 COO，结论抄送 COO 留痕；PASS 后由需求设计QA 直接更新 Issue 状态标签并写状态变更评论，COO 不承接状态改签，只做事后状态巡检/留痕、依赖跟踪、超时告警与风险升级。流程与文档类议题默认不需要设计，由开题人在正文写不需设计理由；流程与文档类议题不走本技能的需求设计QA 审核或文档一致性审核，由 owner 直接确认后实施与合并，见 `/Users/luofisher/.orca/process-rules/workflow.md` 的“流程与文档类议题”。

1. 读议题的验收条件（以议题当前内容为准）和设计文档，记录被审设计分支的提交号或内容哈希。
2. 检查需求覆盖：每条验收条件（AC-1 等）是否都有设计落点。缺覆盖就判 FAIL。
3. 检查是否复述需求：设计文档是否大段抄写议题场景。发现就判 FAIL，要求改为按验收编号引用。
4. 检查契约与影响：接口形状、错误码、权限、数据结构、对外协议是否写清；是否说明对钱、权限、数据结构、对外协议各自的影响。缺项就判 FAIL。
5. 检查取舍与回滚：是否写了放弃了什么、为什么、怎么回滚。缺项就判 FAIL。
6. 检查验证映射：每条验收条件是否有验证方式或明确的人工验收步骤（需要界面或接口操作时按 `/Users/luofisher/.orca/process-rules/feature-map.md` 功能编号与 `verify-app` 操作并留存证据，定义见 `/Users/luofisher/.orca/process-rules/test-plan.md`，不能自动化的写出操作路径、期望结果与证据形式）；验证方式和测试名只能由测试工程师在 `docs/test/<议题号>-<短名>.md` 测试方案中确定，测试与实现直接衔接，合并前由测试代码QA 统一核对覆盖，本审核不要求测试名。发现测不到的场景就判 FAIL。审核时可以在反馈里给验证映射参考，但不写测试方案、不写测试名。
7. 检查是否写过程：是否混入进度、当前状态、"待确认""已确认"。发现就判 FAIL，要求移到议题评论。
8. 输出：
   - 结论：`VERDICT: PASS` 或 `VERDICT: FAIL`
   - 被审版本：设计提交号或内容哈希
   - 逐条问题：哪个验收条件/段落、什么问题、怎么改
   - 通过时也列出可改进建议（不阻塞）

审核结论抄送 COO 留痕。PASS 后需求设计QA 直接更新状态标签为 `已设计` 并写状态变更评论，再 handoff 开发工程师并抄送 COO；常规设计不要求 owner 逐条确认；FAIL 退回开发工程师修订、不推进状态。设计经审核后变更必须重新审核，旧 PASS 无效。不需要设计的，核对议题里的理由，审核通过后直接更新状态标签为 `已设计` 并写状态变更评论，测试工程师按 `/Users/luofisher/.orca/process-rules/workflow.md` 的工作树规则在该 Issue 唯一的工作树和分支（没有时从最新 `main` 创建）继续。同一问题两轮未解决，由 COO 升级给产品总监，必要时由产品总监找 owner 确认。需求设计QA 与测试代码QA 使用同一套真实高风险口径：高风险只限不可逆数据迁移、破坏性对外协议变更、重大钱/权限风险等真正高风险，由产品总监在任务单中按实际影响标记或审核者提出，常规设计即使涉及数据结构也不自动升档；升 xhigh 由 owner 决定并留痕，但不阻塞 high 审核和后续流程推进，除非产品总监明确要求等升档；owner 已定审核档位的议题，直接按该档位审核，不先按 high 审一遍；升 xhigh 复审 FAIL 时，由需求设计QA 直接更新状态标签回 `已设计` 并写状态变更评论，通知开发工程师修改设计、重新审核，测试暂停。产品方向或重大范围变更由 owner 最终确认。需求设计QA 只审故事和设计，不审核测试代码，不合并 PR。

## 流程与文档类议题

流程与文档类议题不走本技能的需求设计QA 审核或文档一致性审核，由 owner 直接确认后实施与合并，规则见 `/Users/luofisher/.orca/process-rules/workflow.md` 的“流程与文档类议题”。
