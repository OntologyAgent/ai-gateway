---
name: release
description: "Use when an AI-Gateway release needs any release work: bumping the version, writing the changelog entry, building images, deploying to production, or rolling back. Start here; it routes to the right procedure."
---

# 发布

发版的完整流程和三个停点在 `release-run` 技能，步骤说明在 `/Users/luofisher/.orca/process-rules/release.md`。本技能供运维工程师使用，只负责把人送到正确的入口。

- 要走完整发版（升版本、构建、部署、打标签）：用 `release-run`。
- 只构建和处理测试环境：`scripts/build-images.sh test`，再按 `/Users/luofisher/.orca/process-rules/environments.md` 起 `compose.test.yaml`；当前只有一套测试环境，按产品总监最新版本任务单顺序交付；只有当前没有议题处于 `UAT 中` 时才可替换（已离开 `UAT 中` 的议题视为无人验收）；替换正在验收的环境或清空测试数据必须交产品总监判断，产品总监判断不了再由产品总监找 owner 确认。
- 只发布前回归：本机联调服务和 5177 前端服务在线后跑 `aigateway-admin/scripts/run-checks.sh`。
- 要回滚：用 `release-run` 的回滚一节，只在 owner 最终确认并下令时做。

发版 PR 由产品总监给发布建议后，运维工程师自行接单准备并直接送测试代码QA 做发版审核、抄送 COO，测试代码QA 按 `/Users/luofisher/.orca/process-rules/release.md` 的发版 PR 门禁（六项）合并；生产停机和验活结果由 owner 确认；回滚由 owner 下令、运维工程师执行。`release-run` 在三个停点停下，等待对应角色或 owner；生产停点问题只挂运维工程师自己的 Orca 条目，owner 直接回答并唤醒运维。合并权限和流程切换过渡规则见 `/Users/luofisher/.orca/process-rules/workflow.md`。
