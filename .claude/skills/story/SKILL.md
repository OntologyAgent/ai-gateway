---
name: story
description: Use when an AI-Gateway product manager writes an issue story and acceptance criteria before design starts; product managers only, design is written by developers.
---

# 写故事

需求规则以 `/Users/luofisher/.orca/process-rules/requirements.md` 为准。写故事时 AC 每条写明「怎么证明」；涉及外部协议或外部平台/套餐行为时必须附官方一手文档链接、核对日期与关键报文/行为依据（供 story-review 核对）。
规则以 `/Users/luofisher/.orca/process-rules/workflow.md` 第 3 步和 `/Users/luofisher/.orca/process-rules/requirements.md` 为准。本技能由产品经理使用，只写故事和验收条件，不写设计、测试或代码。流程与文档类议题不按本技能写故事，正文按 `.github/ISSUE_TEMPLATE/process-doc.yml` 和 `/Users/luofisher/.orca/process-rules/workflow.md` 的“流程与文档类议题”格式写，也不做 `story-review`。

1. 读议题正文和标签。确认类型标签是 `需求`、`缺陷`、`技术债` 之一。状态标签一次只留一个，换状态时替换旧标签。
2. 把故事写进议题正文，按 `/Users/luofisher/.orca/process-rules/requirements.md` 的结构和规则写：用户故事（一个角色一种价值）、为什么现在做、验收条件（只写用户可见结果，带固定编号 AC-1 等；每条在角色、前提、操作、期望之外须写明「怎么证明」——证据形式与可复现的观察点，且不写测试文件名、测试名或实现细节）、不做什么、依赖与风险、来源。不写接口路径、错误码、字段名、权限动作名、测试文件名。
3. 不写由哪个测试验证；验证方式和测试名只能由测试工程师在 `docs/test/<议题号>-<短名>.md` 测试方案中确定，测试代码QA 审核。涉及钱、权限、数据结构、对外协议时，在依赖与风险里点出来，触发开发工程师写设计。
4. 写完停下，直接交独立的需求设计QA 做 `story-review` 并抄送 COO；不得自审，不自己改状态标签。需求设计QA PASS 后直接更新状态标签为 `已写故事` 并写状态变更评论、handoff 产品经理并抄送 COO，常规故事不要求 owner 逐条确认；FAIL 退回产品经理修订、不推进状态；产品方向或重大范围变更由 owner 最终确认。审核结论绑定被审故事的内容哈希；只勾选验收条件（AC 复选框）不算内容变更，审后正文或 AC 内容变更必须重新审核。
5. 等需求设计QA 或 COO 回复时，在 Orca 工作树里更新卡片：`orca worktree set --worktree active --comment '<做了什么，在等什么>' --unread`。

设计不在本技能范围：需要设计的，开发工程师从最新 `main` 创建该 Issue 的分支，按 `/Users/luofisher/.orca/process-rules/design.md` 写 `docs/design/<议题号>-<短名>.md` 并先提交设计文档，直接交独立的需求设计QA 做 `design-review` 并抄送 COO，不得自审；测试工程师从该分支继续。不需要设计的，由需求设计QA 审核通过并直接更新状态标签为 `已设计`、写状态变更评论，测试工程师在该 Issue 已有的工作树和分支上继续，没有时按 `/Users/luofisher/.orca/process-rules/workflow.md` 的工作树规则从最新 `main` 创建该 Issue 唯一的工作树和分支。需求设计QA PASS 后直接更新状态标签为 `已设计` 并写状态变更评论、handoff 开发工程师并抄送 COO，常规设计不要求 owner 逐条确认；FAIL 退回开发工程师修订、不推进状态；审核结论绑定设计提交号或内容哈希，审后变更必须重新审核。
