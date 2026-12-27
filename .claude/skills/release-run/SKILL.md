---
name: release-run
description: "Use when running an AI-Gateway release end to end: preparing the version PR, building and verifying images, or deploying to production with a backup. Semi-automatic: it stops before merge, before stopping production, and after deploy."
---

# 发版

步骤以 `docs/release.md` 为准，本技能只规定机器人怎么执行、在哪里停。合并、停机、回滚的最终决定永远是人做。

## 三个停点

| 停点 | 停在哪之前 | 等什么 |
| --- | --- | --- |
| 一 | 合并发版 PR | 用户合并 |
| 二 | 停生产容器 | 用户明确说「继续」 |
| 三 | 部署并验活之后 | 用户确认结果，再打标签、关议题 |

任何一步验证失败都立即停下，报告已做到哪一步、看到了什么，不自己找替代路径。

## 第一步：准备

输入是一个版本号 `x.y.z`。先核对前置条件，不满足就停下报告：

- 里程碑里的议题都已合并，状态是「待发布」。
- `main` 的持续集成全绿。
- 本机联调服务和前端开发服务在线，`aigateway-admin/scripts/run-checks.sh` 全过。

## 第二步：升版本并开 PR

从最新的 `main` 拉分支 `chore/release-v<版本>`，在仓库根目录：

```bash
python3 scripts/release.py <版本>
git diff
```

`git diff` 只应改六个文件：`gateway/Cargo.toml`、`gateway/Cargo.lock`、`aigateway-admin/package.json`、`aigateway-admin/package-lock.json`、`compose.prod.yaml`、`CHANGELOG.md`。多出别的文件就停下。

提交、推送、开 PR，标题 `chore(release): 发布 V<版本>`，正文写版本号、里程碑里的议题、验证结果。**停点一**。

## 第三步：构建并验证镜像

用户合并后：

```bash
git checkout main && git pull --ff-only
scripts/build-images.sh v<版本>
```

构建必须在干净的已合并提交上做，工作区不能有未提交改动。镜像里嵌的提交号要等于 `main` 的提交。

验证用一次性容器，不碰生产端口和数据，令牌用随机值，两个令牌不能相同：

- 网关：`GET /healthz` 返回 `ok`；`GET /admin/version` 的 `version` 等于目标版本、`build_commit` 等于 `main` 提交。
- 管理面：`GET /api/health` 返回 `ok: true`，能连上同网络的网关容器。
- 用完立即删除临时容器和网络。

任何一项不符就停下，不带病部署。

## 第四步：备份并部署

**停点二。** 列出下面要执行的命令和当前生产版本，等用户说「继续」。停机后服务不可用，约一到两分钟。

```bash
docker compose -f compose.prod.yaml down
scripts/prod-data.sh backup v<当前生产版本>     # 输出备份名，记下来
```

备份通过 `scripts/prod-data.sh` 做，不要在命令行里直接写数据目录路径。把 `compose.prod.yaml` 的两个镜像标签改成目标版本（如果仓库里已经是，就不用改），然后：

```bash
docker compose -f compose.prod.yaml up -d
docker compose -f compose.prod.yaml ps
```

## 第五步：验活

- 网关 `http://127.0.0.1:8080/healthz` 返回 `ok`。
- 管理面 `http://127.0.0.1:8788/api/health` 返回 `ok: true`、`admin_db_ready: true`。
- 网关 `/admin/version` 报的版本等于目标版本。
- `docker compose -f compose.prod.yaml logs --tail=80` 里没有迁移或启动报错。邮件相关的报错不算，生产没配 SMTP 时本来就有。
- 用现有管理员账号登录一次，确认账号在迁移后还在。

本机设了 `HTTP_PROXY` 时，访问回环地址要加 `NO_PROXY=127.0.0.1,localhost`。

**停点三。** 把验活结果逐项报告给用户。

## 第六步：收尾

用户确认部署成功后：

```bash
git tag -a v<版本> -m "V<版本>" && git push origin v<版本>
```

在每个相关议题里评论版本号，状态改成「已发布」，关闭里程碑。如果 `compose.prod.yaml` 在第四步被临时改过，把它恢复成仓库里的版本。

## 回滚

只在用户明确下令时做，同样先停生产容器：

```bash
docker compose -f compose.prod.yaml down
scripts/prod-data.sh restore <备份名>
```

把镜像标签改回旧版本再起服务。回滚前的那份数据脚本会留档为 `failed-<时间>`，不要删，便于排查。回滚后在相关议题里记录原因，另开缺陷议题。

## 不要做

- 不替用户合并 PR、不跳过停点、不在用户没说「继续」时停生产。
- 不直接读写生产数据目录，一律走 `scripts/prod-data.sh`。
- 不在生产容器还在运行时备份或恢复。
- 不把令牌、口令写进命令输出、PR、议题或聊天。验证镜像用随机临时令牌。
- 不在没有备份的情况下部署会迁移数据库的版本。
