---
name: release-run
description: "Use when the operations engineer runs an AI-Gateway release end to end: preparing the version PR, building and verifying images, deploying to production with a backup, or resuming an interrupted release. Semi-automatic: it stops before release PR merge handoff, before stopping production for owner confirmation, and after deploy for owner verification."
---

# 发版

步骤以 `/Users/luofisher/.orca/process-rules/release.md` 为准，本技能只规定运维工程师怎么执行、在哪里停。运维工程师不合并 PR（功能 PR 与发版 PR 由测试代码QA 按门禁合并）；生产发布与回滚由 owner 最终确认；状态由审核方或下游责任角色按证据直接更新，COO 只做事后状态巡检/留痕、依赖跟踪、超时值守与风险升级。运维工程师不使用 AIGateway 路由，避免停生产时同时中断运维智能体。

## 三个停点

| 停点 | 停在哪之前 | 等什么 |
| --- | --- | --- |
| 一 | 合并发版 PR | 发版审核以测试代码QA 按发版门禁执行的审核为准（自动对齐审核已停用）；运维工程师在发版 PR 开出且三项必需检查全绿后直接送测试代码QA 做发版审核并抄送 COO，测试代码QA 按 `/Users/luofisher/.orca/process-rules/release.md` 的发版 PR 门禁（六项，第 2 项为对本 head 完成发版审核并 PASS）合并；产品总监的发布建议与版本号范围一致；发版 PR 不适用测试方案要求；运维工程师停下等合并完成，不自行合并 |
| 二 | 停生产容器 | owner 明确说「继续」（生产发布最终确认） |
| 三 | 部署并验活之后 | owner 确认验活结果并完成生产管理员登录，之后运维工程师再打标签并按发布证据更新议题状态；COO 做事后巡检/留痕 |

生产停点问题只挂运维工程师自己的 Orca 条目（单处），由 owner 直接回答并唤醒运维；停点和回滚相关提问、报告直接发给 owner 并抄送 COO，不重复挂 COO 条目。

任何一步验证失败都立即停下，报告已做到哪一步、看到了什么，不自己找替代路径。

## 中断后怎么继续

发版中途断线（模型服务故障、会话被关、超时）后恢复，不从停机那一步从头重做：重复停机或重复起容器会把已完成的步骤搞乱。恢复后先做两件事，核对清楚之前不执行任何会改变现状的动作：

1. 核对生产当时处于什么状态：生产容器在不在、跑的是哪个镜像、是否健康；备份目录里有没有这次发版的备份。
2. 报告中断前做到了哪一步、核对到的现状是什么。

然后按中断发生在哪一步决定怎么办：

| 中断发生在 | 恢复后 |
| --- | --- |
| 停生产容器之前 | 现状没变，从中断的那一步继续；如果中断时正停在某个停点等确认，恢复后仍回到那个停点等确认 |
| **已停生产容器，备份尚未确认完成** | **危险：生产处于停机状态。必须停下向 owner 报告，等 owner 确认后才能继续，不自行判断是否可以接着备份或直接起容器** |
| **备份已确认完成，容器还没起来** | **生产仍处于停机状态。同样停下向 owner 报告，等 owner 确认后再起容器** |
| 已起容器，验活还没做完 | 生产已经起来了，继续执行第五步验活，通过后回到停点三 |
| 已起容器并验活之后，包括正停在停点三等确认 | 重新验活一遍，通过后回到停点三 |
| **停点三之后，收尾进行中**（打标签、运维工程师更新议题状态、产品总监关闭里程碑） | 先核对三件事再报告：本地和远程的标签是否都已存在、哪些议题已更新版本号与「已发布」、哪些里程碑已关闭。已经做过的动作不重复执行，尤其是不要重复打标签、不要重复评论议题。停下报告现状，等 owner 确认后再做剩下的 |
| **回滚进行中** | **危险：按危险处理。先停下向 owner 报告现状，不自行重复执行恢复，等 owner 下令确认** |

表里没列到的情况，一律按危险处理：先停下直接向 owner 报告现状并抄送 COO，等 owner 决定；owner 直接回答并唤醒运维。

「备份是否确认完成」只认备份命令成功返回并输出了备份名这一件事。没看到输出，就算没确认。

## 第一步：准备

输入是一个版本号 `x.y.z`。先核对前置条件，不满足就停下报告：

- 产品总监已给出版本发布建议；运维工程师按上游产物自行接单并启动发版准备。
- 本次计划随这个版本发布的议题，状态是「待发布」。已标「已发布」的是以前发过的，不在本次范围内。
- `main` 的持续集成全绿。
- 本机联调服务和前端开发服务在线，`aigateway-admin/scripts/run-checks.sh` 全过。

里程碑里有议题没走完流程，不阻止发版。把它们列进发版报告：议题号、标题、当前状态。

判断一个议题算不算「已随这个版本发布」，看它的全部改动是否已经在 `main` 上，不看它的状态标签。标签只表示流程走到哪；一个议题可能停在「UAT 中」，但它的改动还在没合并的 PR 里，那它就不在这个版本里。

核对方法，逐个议题做：

1. 找出它关联的全部 PR。以 GitHub 记录的关联为准，用 `gh issue view <议题号> --json closedByPullRequestsReferences` 取「被哪个 PR 关闭」。这是流程里 `Closes #<议题号>` 机制产生的关联，可靠。
2. 再扫一遍 PR 正文里写 `Closes #<议题号>` 的，看有没有第一步没列进去的，补上。用精确搜索：`gh pr list --state all --search '"Closes #<议题号>" in:body'`，引号要带上。
3. 逐个确认这些 PR 在 GitHub 上都是已合并状态。
4. 确认合并进来的内容现在确实在 `main` 上。本仓库的 `main` 只用压缩合并，PR 合并后 `main` 上是一个新提交，PR 原来的提交号不在 `main` 的历史里，所以不要拿 PR 的提交号去 `main` 的历史里找。正确做法：看 PR 页面给出的合并后提交号是否在 `main` 的历史里。
5. 确认这些内容没有被之后的提交撤销。撤销不会删掉历史里的合并记录，只看历史查不出来，要看 `main` 当前的代码里这些改动是否还在。

不要用「按议题号搜索 PR」来找关联。它会把正文里碰巧出现同一个数字的无关 PR 也搜出来（比如版本号、日期里的数字），当成关联 PR 会得出错误结论。

以下任何一种情况都不算已发布：

- 它关联的 PR 还有开着的没合。
- 合并后的提交不在 `main` 的历史里。
- 改动合并后又被撤销了，当前 `main` 上已经没有这些改动。

拿不准的，按没发布处理，并在报告里说明拿不准的原因。

## 第二步：升版本并开 PR

从最新的 `main` 拉分支 `chore/release-v<版本>`，在仓库根目录：

```bash
python3 scripts/release.py <版本>
git diff
```

`git diff` 只应改六个文件：`gateway/Cargo.toml`、`gateway/Cargo.lock`、`aigateway-admin/package.json`、`aigateway-admin/package-lock.json`、`compose.prod.yaml`、`CHANGELOG.md`。多出别的文件就停下。

提交、推送、开 PR，标题 `chore(release): 发布 V<版本>`，正文写版本号、里程碑里的议题、验证结果、产品总监的发布建议，并用 `Closes #<议题号>` / `Refs #<议题号>` 引用随版议题。**停点一**：停下向 owner 报告 PR、检查状态与产品总监的发布建议并抄送 COO；发版审核以测试代码QA 发版审核为准（自动对齐审核已停用），运维工程师在 PR 开出且三项必需检查全绿后直接送测试代码QA 做发版审核，等测试代码QA 按 `/Users/luofisher/.orca/process-rules/release.md` 的发版 PR 门禁（六项，第 2 项为对本 head 完成发版审核并 PASS）合并；运维工程师不合并。

## 第三步：构建并验证镜像

测试代码QA 按门禁合并后：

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

**停点二。** 列出下面要执行的命令和当前生产版本，报告 owner 并抄送 COO，等 owner 明确说「继续」；这是生产发布的最终确认。停机后服务不可用，约一到两分钟。

顺序固定：停服 → 备份 → 命令行迁移（先 `--plan`，再执行）→ 起新容器 → 验活。数据库迁移只在命令行用新版本镜像执行 `admin migrate`，不会随启动自动跑；跳过迁移直接起新容器，库会停在旧版本。

```bash
# 1) 停服并备份生产数据；备份名由脚本输出，形如 backup-v<旧版本>-<时间>，记下来
docker compose -f compose.prod.yaml down
scripts/prod-data.sh backup v<当前生产版本>

# 2) 停服、备份之后、起新容器之前，用新版本镜像命令行迁移：先 plan，再执行
docker run --rm --entrypoint /usr/local/bin/ai-gateway-passthrough \
  -v "$PWD/aigateway-admin/.local/prod/data:/data" \
  ai-gateway-passthrough:v<版本> \
  admin migrate --registry /data/db/gw-reg.db --keys /data/db/gw-keys.db \
  --usage /data/db/gw-usage.db --backup-dir /data/backups/migrate-v<版本> --plan
docker run --rm --entrypoint /usr/local/bin/ai-gateway-passthrough \
  -v "$PWD/aigateway-admin/.local/prod/data:/data" \
  ai-gateway-passthrough:v<版本> \
  admin migrate --registry /data/db/gw-reg.db --keys /data/db/gw-keys.db \
  --usage /data/db/gw-usage.db --backup-dir /data/backups/migrate-v<版本>

# 3) 把 compose.prod.yaml 的两个镜像标签改成目标版本（仓库里已经是就不用改），再起新容器
docker compose -f compose.prod.yaml up -d
docker compose -f compose.prod.yaml ps
```

`admin migrate` 先 `--plan` 看各库当前版本、目标版本和待执行步骤，确认无误后再执行正式迁移；正式执行前工具会先对每个待迁移库做 VACUUM INTO 备份到 `--backup-dir`，中途失败自动还原该库。备份通过 `scripts/prod-data.sh` 做，不要在命令行里直接写数据目录路径（只有上面的 `admin migrate` 镜像挂载例外）。

## 第五步：验活

- 网关 `http://127.0.0.1:8080/healthz` 返回 `ok`。
- 管理面 `http://127.0.0.1:8788/api/health` 返回 `ok: true`、`admin_db_ready: true`。
- 网关 `/admin/version` 报的版本等于目标版本。
- 三库 schema 版本达到目标：再跑一次上面的 `admin migrate ... --plan`，输出里没有待执行步骤，登记库、身份库、用量库版本分别达到目标（例如登记库 13、身份库 14、用量库 8，以本版本实际迁移链为准）。
- `docker compose -f compose.prod.yaml logs --tail=80` 里没有迁移或启动报错，也没有 `usage_sink_write_failed` 等用量写入错误。邮件相关的报错不算，生产没配 SMTP 时本来就有。
- 发起一次测试请求，确认用量事件正常写入用量库 `usage_events`。
- 管理员登录由 owner 完成，运维工程师记录实际结果；不要求 owner 把密码交给 Bot。

迁移未执行或上面任一项不符，不得推进停点三或打 tag，立即停下报告 owner 与 COO。

验活需要生产容器里的配置值（比如管理令牌）时，必须用可靠的读取方式，避免读到被 shell 解释过或格式被污染的值。不要进容器执行 shell 去读，也不要自己从环境变量文件里抄值再手工去引号；用 `docker inspect` 查容器的环境变量，拿到的是容器实际使用的原始值。读到值以后先确认格式正确，例如是否带多余的引号、长度是否符合预期；确认无误之前不拿去发请求，格式不对就停下报告，不自己修补这个值。读到的值始终不回显到输出里，取到后直接用。

本机设了 `HTTP_PROXY` 时，访问回环地址要加 `NO_PROXY=127.0.0.1,localhost`。

**停点三。** 把验活结果逐项报告给 owner 并抄送 COO，等 owner 完成管理员登录并确认部署结果，再进入收尾。

## 第六步：收尾

owner 确认部署和验活结果后：

```bash
git tag -a v<版本> -m "V<版本>" && git push origin v<版本>
```

打 tag 后由运维工程师根据发布证据在每个内容已随这个版本进入生产的议题里评论版本号，并直接更新状态标签为「已发布」、写状态变更评论；证据抄送 COO 事后巡检/留痕。判断方法和第一步一样：只认全部改动已在 `main` 上的议题；其余议题的状态和标签一律不动。

里程碑等里面所有议题都发布了才关闭，由产品总监按证据关闭。还有议题没走完，里程碑留着，在报告里列出哪些没完，不要为了收尾把它关掉。如果 `compose.prod.yaml` 在第四步被临时改过，把它恢复成仓库里的版本。

## 回滚

只在 owner 最终确认并明确下令时做，同样先停生产容器。数据库迁移已在停服后用命令行 `admin migrate` 执行过，不是启动自动迁移；只把镜像标签改回旧版本再起容器不够，旧镜像读到新结构会出问题，必须先用 `scripts/prod-data.sh restore` 恢复迁移前的备份，连同数据一起回滚：

```bash
docker compose -f compose.prod.yaml down
scripts/prod-data.sh restore <备份名>
```

恢复后把镜像标签改回旧版本再起服务。回滚前的那份数据脚本会留档为 `failed-<时间>`，不要删，便于排查。回滚后由运维工程师在相关议题里记录原因和回滚到的版本，并直接更新状态标签、写状态变更评论，另开缺陷议题；证据抄送 COO 事后巡检/留痕。

## 不要做

- 不合并 PR（功能 PR 与发版 PR 由测试代码QA 按门禁合并）、不跳过停点、不在 owner 没说「继续」时停生产、不越权修改议题状态（发布收尾时按证据更新 `已发布`，其他状态改签按 `/Users/luofisher/.orca/process-rules/workflow.md` 由审核方或下游责任角色直接更新）。
- 不直接读写生产数据目录，备份和恢复一律走 `scripts/prod-data.sh`（`admin migrate` 按第四步的镜像挂载命令执行）。
- 不在生产容器还在运行时备份或恢复。
- 不把令牌、口令写进命令输出、PR、议题或聊天。验证镜像用随机临时令牌。
- 不在没有备份或没有执行命令行 `admin migrate` 的情况下起新版本容器，启动不会自动迁移。
