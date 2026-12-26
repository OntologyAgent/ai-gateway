---
name: story-review
description: Use when reviewing an AI-Gateway issue story before design starts, checking INVEST, single user, single value, no design details, and testable acceptance criteria.
---

# 故事审核

规则以 `docs/requirements.md` 为准。只读核对，不改议题。

1. 读议题正文（以议题当前内容为准）。
2. 检查单一用户、单一价值：出现第二个角色或第二种价值就判 FAIL，建议拆分。
3. 检查 INVEST 六项：独立、可协商、有价值、可估算、小、可测试。逐项写通过或不通过及理由。
4. 检查是否混入设计细节：接口路径、错误码、字段名、表结构、权限动作名、环境变量名、日志字段、文件名、测试文件名、实现步骤、组件名。发现就判 FAIL，指出具体位置。
5. 检查验收条件：每条是否完整场景（角色、前提、操作、期望），是否可判真假，是否有固定编号（AC-1 等）。缺项或不可判断就判 FAIL。
6. 检查不做什么、依赖与风险、来源是否写清。
7. 输出：
   - 结论：`VERDICT: PASS` 或 `VERDICT: FAIL`
   - 逐条问题：哪个验收条件/段落、什么问题、怎么改
   - 通过时也列出可改进建议（不阻塞）

用户确认仍是最终关口；审核通过只表示可以交给用户确认，不代表可以直接进入设计。
