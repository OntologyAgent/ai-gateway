---
name: review
description: Use when reviewing an AI-Gateway pull request against its issue acceptance criteria, filling the alignment table, or deciding whether it meets the merge bar.
---

# 对齐评审

规则以 `docs/workflow.md` 的“对齐”一节为准。只读核对，不改代码。

1. 读议题的验收条件（以议题当前内容为准）和 PR 正文。按改动面读 `docs/conventions/` 对应规范与验收清单。
2. 逐条找实现（`文件:行`）和测试（测试名），并确认去掉实现后这个测试会失败；需要验证时在临时副本或分支上试，不改 PR。规范验收清单的结论一并写进报告。
3. 每条给结论：对齐（有实现、有测试且测试会失败）、没做到（意思不一致或只做一部分）、测不到（有实现没测试）。
4. 列出“验收条件之外的行为”：多做出来的行为建议拆成另一条故事，或由用户在 PR 里点头。
5. 把表贴进 PR 评论或正文：`| 验收条件 | 实现在哪 | 哪个测试证明它 | 结论 |`，表后写一行“验收条件之外的行为”。
6. 合并底线：三项必需检查通过；验收条件全部打勾；表里没有“没做到”“测不到”；“多做了”已拆走或用户点头；评审结论是 `VERDICT: PASS`。实现这条故事的智能体不评审自己。
