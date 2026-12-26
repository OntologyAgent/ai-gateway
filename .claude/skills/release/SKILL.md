---
name: release
description: "Use when preparing or executing an AI-Gateway release: bumping the version, updating CHANGELOG, building test or production images, deploying, or rolling back."
---

# 发布

步骤以 `docs/release.md` 为准。合并、打 tag、发生产、回滚由用户做；智能体负责准备工作并跑检查。

- 升版本：从最新 `main` 拉分支，跑 `python3 scripts/release.py <版本号>`，看 `git diff`，补全 CHANGELOG 新版本段，提 PR `chore(release): 发布 V<版本号>`。
- 测试镜像：`scripts/build-images.sh test`，再按 `docs/environments.md` 起 `compose.test.yaml`（网关 18081、管理面 8790）。
- 生产镜像：用户打 tag 后，在干净的发布提交上跑 `scripts/build-images.sh v<版本号>`。
- 发布前回归：本机联调服务与 5177 前端服务在线后跑 `aigateway-admin/scripts/run-checks.sh`。
- 不要替用户合并 PR、打 tag、推 tag、部署生产或回滚；把命令和核对结果交给用户。
