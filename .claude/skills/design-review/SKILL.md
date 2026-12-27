---
name: design-review
description: Use when reviewing an AI-Gateway design document before tests and implementation start, checking requirement coverage, contracts, impacts, rollback, and test mapping.
---

# 设计与测试方案审核

规则以 `docs/design.md` 为准。只读核对，不改设计文档。

1. 读议题的验收条件（以议题当前内容为准）和设计文档。
2. 检查需求覆盖：每条验收条件（AC-1 等）是否都有设计落点。缺覆盖就判 FAIL。
3. 检查是否复述需求：设计文档是否大段抄写议题场景。发现就判 FAIL，要求改为按验收编号引用。
4. 检查契约与影响：接口形状、错误码、权限、数据结构、对外协议是否写清；是否说明对钱、权限、数据结构、对外协议各自的影响。缺项就判 FAIL。
5. 检查取舍与回滚：是否写了放弃了什么、为什么、怎么回滚。缺项就判 FAIL。
6. 检查测试映射：每条验收条件是否有测试名或明确的人工验收步骤；是否有"测不到"的场景。发现测不到就判 FAIL。
7. 检查是否写过程：是否混入进度、当前状态、"待确认""已确认"。发现就判 FAIL，要求移到议题评论。
8. 输出：
   - 结论：`VERDICT: PASS` 或 `VERDICT: FAIL`
   - 逐条问题：哪个验收条件/段落、什么问题、怎么改
   - 通过时也列出可改进建议（不阻塞）

用户确认仍是最终关口；审核通过只表示可以交给用户确认，不代表可以开始写测试。
