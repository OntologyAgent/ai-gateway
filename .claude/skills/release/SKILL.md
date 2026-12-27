---
name: release
description: "Use when an AI-Gateway release needs any release work: bumping the version, writing the changelog entry, building images, deploying to production, or rolling back. Start here; it routes to the right procedure."
---

# 发布

发版的完整流程和三个停点在 `release-run` 技能，步骤说明在 `docs/release.md`。本技能只负责把人送到正确的入口。

- 要走完整发版（升版本、构建、部署、打标签）：用 `release-run`。
- 只构建测试环境镜像：`scripts/build-images.sh test`，再按 `docs/environments.md` 起 `compose.test.yaml`。
- 只发布前回归：本机联调服务和 5177 前端服务在线后跑 `aigateway-admin/scripts/run-checks.sh`。
- 要回滚：用 `release-run` 的回滚一节，只在用户明确下令时做。

发版里合并、停机、回滚的决定永远由人做；`release-run` 在这三个位置都会停下等人确认。
