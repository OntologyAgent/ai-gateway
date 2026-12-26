---
name: story
description: Use when a requirement, defect, or tech-debt item needs an AI-Gateway GitHub issue story, acceptance criteria, or design decision before implementation starts.
---

# 写故事与设计

规则以 `docs/workflow.md` 第 3、4 步为准。这里只列动作顺序。

1. 读议题正文和标签。确认类型标签是 `需求`、`缺陷`、`技术债` 之一。状态标签一次只留一个，换状态时替换旧标签。
2. 把故事写进议题正文，按 `docs/requirements.md` 的结构和规则写：用户故事（一个角色一种价值）、为什么现在做、验收条件（只写用户可见结果，带固定编号 AC-1 等）、不做什么、依赖与风险、来源。不写接口路径、错误码、字段名、权限动作名、测试文件名。
3. 检查是否动到钱、权限、数据结构、对外协议。动到就按 `docs/design.md` 写 `docs/design/<议题号>-<短名>.md`（只回答怎么做和为什么这样做，需求用验收编号引用，每条验收条件有落点，写决策不写过程）；没动到就在议题里写“不需要设计”和理由。写设计前先读 `docs/conventions/README.md` 与改动面对应规范，设计里写明适用规范与预期偏离。
4. 故事写完把状态改成 `已写故事`；设计经用户确认或判定不需要设计后改成 `已设计`，再停下。
5. 等用户确认。确认前不写测试、不写实现。在 Orca 工作树里等用户时，更新卡片：`orca worktree set --worktree active --comment '<做了什么，在等什么>' --unread`。

验收条件有歧义或用户改了口径时，回来重写故事并重新确认。
