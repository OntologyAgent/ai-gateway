---
name: story-review
description: Use when the independent requirements-design QA reviews an AI-Gateway issue story before design starts, checking INVEST, single user, single value, no design details, and testable acceptance criteria.
---

# 故事审核

规则以 `/Users/luofisher/.orca/process-rules/requirements.md` 为准。由独立的需求设计QA 执行，只读核对仓库与议题正文，不写故事、不合并 PR；审核结论与状态变更评论可写在 Issue 评论，PASS 后由需求设计QA 直接更新 Issue 状态标签。故事审核由责任角色直接送需求设计QA 并抄送 COO。流程与规则本身的改动不建 GitHub Issue、不走本技能审核，由 COO 在本机 `~/.orca/process-rules/` 直接维护。

1. 读议题正文（以议题当前内容为准）。
2. 检查单一用户、单一价值：出现第二个角色或第二种价值就判 FAIL，建议拆分。
3. 检查 INVEST 六项：独立、可协商、有价值、可估算、小、可测试。逐项写通过或不通过及理由。
4. 检查是否混入设计细节：接口路径、错误码、字段名、表结构、权限动作名、环境变量名、日志字段、文件名、测试文件名、实现步骤、组件名。发现就判 FAIL，指出具体位置。
5. 检查验收条件：每条是否完整场景（角色、前提、操作、期望），是否写明「怎么证明」（证据形式与可复现的观察点，且不写测试文件名、测试名或实现细节），是否可判真假，是否有固定编号（AC-1 等）。缺项、缺「怎么证明」或不可判断就判 FAIL。
6. 检查不做什么、依赖与风险、来源是否写清。
6. 检查外部协议或外部平台/套餐行为依据：凡 AC 涉及第三方 API 报文/字段/内容块/事件流、外部套餐或上游行为规则，核对「依赖与风险」或「来源」是否给出官方一手文档链接、核对日期、关键结构/行为摘录及与官方差异说明；缺失或只有猜测的一律判 FAIL（纯内部且不依赖外部行为约定的改动除外）。
7. 检查不做什么、依赖与风险、来源是否写清。
8. 输出：
   - 结论：`VERDICT: PASS` 或 `VERDICT: FAIL`
   - 被审版本：故事内容哈希
   - 逐条问题：哪个验收条件/段落、什么问题、怎么改
   - 通过时也列出可改进建议（不阻塞）

审核结论抄送 COO 留痕。PASS 后需求设计QA 直接更新状态标签为 `已写故事` 并写状态变更评论，再 handoff 产品经理并抄送 COO；常规故事不要求 owner 逐条确认；FAIL 退回产品经理修订、不推进状态。审核后故事正文或验收条件内容变更必须重新审核，只勾选验收条件（AC 复选框）不算内容变更；旧 PASS 无效。同一问题两轮未解决，由 COO 升级给产品总监，必要时由产品总监找 owner 确认。产品方向或重大范围变更由 owner 最终确认。需求设计QA 只审故事和设计，不审核测试代码，不合并 PR。
