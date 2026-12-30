# 发布管理

一个里程碑发一个版本，里程碑里有议题没走完也可以发（界线见第 1 步）。版本号写成 `x.y.z`，里程碑、git tag、镜像标签用同一个号（tag 带 `v` 前缀，如 `v0.1.0`）。

发版半自动：运维工程师（现有 `发版大神`）按 `release-run` 技能执行，在合并发版 PR 前、停生产前、部署验活后各停一次。运维工程师不走 AIGateway 路由，避免停生产时同时中断运维智能体。产品总监给出版本发布建议，测试代码QA 按发版 PR 门禁合并发版 PR；停生产前由 owner 最终确认，部署并验活后由 owner 确认结果，运维工程师再打 tag。生产发布与回滚由 owner 最终确认；审核方或下游责任角色按证据直接更新状态，COO 只做过程性数据收集、分析与流程优化；依赖跟踪、测试环境排队与交接协调、超时告警与风险升级由产品总监负责。

发版相关改动（`.claude/skills/release`、`.claude/skills/release-run` 和 `docs/release.md`）按行为判定：版本号怎么定（版本号规则）、命名、统计口径、说明性文字的改动属流程与文档类但 `docs/release.md` 整份列入严格核对范围；只有改变升版本操作、门禁、合并角色、停点、备份部署回滚、发布范围和统计行为的改动不属流程与文档类，按技术债故事走完整流程。

发版中途断线后恢复，运维工程师先核对生产现状并报告做到哪一步，核对前不改变现状，不从停机那步从头重做。断在「已停生产、备份尚未确认完成」是危险情况，恢复后必须停下等 owner 确认。

## 版本号怎么定

- 版本号取里程碑名去掉 `v`，例如里程碑 `v0.1.0` 对应版本 `0.1.0`。
- 从 `0.1.0` 重新起算：`0.x.y` 阶段，次版本位 `y` 用于开启新主题（成组的新功能、新流程或行为变化），同一主题内成组的新功能、修复和依赖更新用补丁位 `z`（与 owner 已确认的路线图一致，如 `v0.2.1`–`v0.2.6` 承接原 `v0.2.0` 主题下的新功能）。
- 只有关联 `[流程与文档]` 议题且经 owner 确认的流程与文档类 PR 按 [workflow.md](workflow.md) 的“流程与文档类议题”处理，合并即生效，不进版本范围、不写版本号、不列入发版报告、不计入版本发布统计；流程与文档类议题无需 QA 审核，不走需求设计QA 审核、文档一致性审核或测试代码QA 脚本/模板审核；涉及本文件整份、`.claude/skills/release`、`.claude/skills/release-run`、`scripts/release.py`、`scripts/build-images.sh`、`scripts/prod-data.sh`、`orca.yaml`、发版或生产数据相关脚本、钩子、工作流、规则集和 settings 的改动列入严格核对范围，由 owner 直接确认（不出 QA 审核结论），见该节；流程与文档类 PR 不得删除或跳过必需检查，工作流、规则集、settings、`orca.yaml` 与 `main` 的对比需覆盖 CI 检查和合并权限（含 `.github/workflows/ci.yml`）；全部流程与文档类 PR 由 owner 合并。
- 旧版本 `1.x` 的更新记录归档在主检出仓库同级的 `../AI-Gateway-archive/CHANGELOG-1.6.7.md`（以主检出为基准，工作树中回主检出读取），旧 tag 已作废，不再引用。
- 版本号只出现在下面六个文件里，用 `scripts/release.py` 一次改齐，不手工逐个改：

| 文件 | 出现位置 |
| --- | --- |
| `gateway/Cargo.toml` | `[package]` 的 `version` |
| `gateway/Cargo.lock` | `ai-gateway-passthrough` 包的 `version` |
| `aigateway-admin/package.json` | 顶层 `version` |
| `aigateway-admin/package-lock.json` | 顶层与 `packages[""]` 的 `version` |
| `compose.prod.yaml` | 两个服务的镜像标签 `:v<版本>` |
| `CHANGELOG.md` | 新版本标题 `## [<版本>] - <日期>` |

## 发布流程

### 1 准备（产品总监给发布建议）

- 产品总监给出发布建议后，运维工程师按上游产物自行接单，按 `release-run` 技能准备。
- 产品总监给出版本发布建议：版本号、范围、里程碑里的议题与测试结果，并列出没走完的议题及其状态；建议中的版本号、范围与发版 PR 一致。产品方向或重大范围变更由 owner 最终确认。
- 本次计划随这个版本发布的议题状态是“待发布”；已标“已发布”的是以前发过的，不在本次范围内。`main` 的 CI 全绿。流程与文档类议题由 owner 合并后即标 `已发布`，不进版本范围、不列入发版报告和版本号评论、不计入版本发布统计。
- 里程碑里有议题没走完流程，不阻止发版。发版报告里列出没走完的议题及其状态。
- 判断一个议题算不算「已随这个版本发布」，看它的全部改动是否已经在 `main` 上，不看状态标签。
- 核对方法：用 `gh issue view <议题号> --json closedByPullRequestsReferences` 取该议题关联的 PR，再用精确搜索 `gh pr list --state all --search '"Closes #<议题号>" in:body'` 补一遍没被关联到的，然后确认这些 PR 都已合并、PR 页面上的合并后提交在 `main` 的历史里、内容没有被之后的提交撤销。`main` 只用压缩合并，PR 原来的提交号不在 `main` 的历史里，不要拿它去找。不要按议题号搜索 PR，会搜出正文里碰巧有同一个数字的无关 PR。关联的 PR 还有开着的、合并后提交不在历史里、改动被撤销，这三种情况都不算已发布；拿不准的按没发布处理并说明原因。
- 版本级双层验证（见 [workflow.md](workflow.md)「版本发布外循环」）：进入发布准备时锁定候选提交，本版本非阻塞新改动不再进入本版；在候选提交对应的隔离环境上，由产品经理做版本端到端功能验收（跨功能业务旅程），由测试工程师跑完整回归（先起网关、管理面和 5177 前端服务或隔离等价服务，再执行 `aigateway-admin/scripts/run-checks.sh` 与全量测试），两项都通过才准备发版 PR；任一不通过打回对应责任人修复并重跑受影响验证。
- 核对 `CHANGELOG.md` 的“未发布”段：只留用户看得懂的变化，缺的补上。
- `0.1.0` 的版本号与 CHANGELOG 已预置；全部验证通过后直接从第 3 步构建镜像开始，不再重复升版本。以后每个版本从第 2 步开始。

### 2 升版本并合并（运维工程师做，测试代码QA 按发版 PR 门禁合并）

从最新的 `main` 拉分支 `chore/release-v<版本>`，在仓库根目录执行：

```bash
python3 scripts/release.py 0.1.0          # 日期默认今天；要指定就加 --date YYYY-MM-DD
git diff                                   # 检查六个文件的改动和 CHANGELOG 新版本段
git add gateway/Cargo.toml gateway/Cargo.lock aigateway-admin/package.json \
        aigateway-admin/package-lock.json compose.prod.yaml CHANGELOG.md
git commit -m "chore(release): 发布 V0.1.0"
git push -u origin chore/release-v0.1.0
```

- PR 标题与提交一致：`chore(release): 发布 V0.1.0`。
- 发版 PR 门禁（六项）：
  1. 产品总监已给发布建议，且版本号、范围与发版 PR 一致；
  2. 测试代码QA 对本 head 完成发版审核并 PASS，即第 1、3-6 项通过记录；
  3. 三项必需检查全绿，PR 非草稿且无冲突；
  4. `git diff` 只改规定的六个版本文件；
  5. 版本号等于里程碑名去掉 `v`，PR 正文包含里程碑议题列表与验证结果，并用 `Closes #<议题号>` / `Refs #<议题号>` 引用随版议题；
  6. 无未决修改要求或风险。
  发版审核以测试代码QA 按本节六项发版门禁执行的审核为准（每次推送的自动对齐审核已停用，不作依据）；运维工程师在发版 PR 开出且三项必需检查全绿后直接送测试代码QA 做发版审核并抄送 COO。六项全部满足后由测试代码QA 按发版 PR 门禁合并；运维工程师不自行合并；任一项不满足退回对应角色。合并后 `main` 上就是这一版的最终提交。测试方案要求只适用于功能 PR；只有发版 PR 和流程与文档类 PR 不适用测试方案要求，其他关联议题 PR 保留测试方案要求。合并权限和流程切换过渡规则见 [workflow.md](workflow.md) 的“合并权限与流程切换”。

### 3 构建并验证生产镜像（运维工程师做）

```bash
git checkout main && git pull --ff-only
scripts/build-images.sh v0.1.0              # 产出 ai-gateway-passthrough:v0.1.0、aigateway-admin:v0.1.0
```

- 镜像从刚合并的 `main` 提交构建；工作树要干净，避免把未提交改动打进生产镜像。
- 验证用一次性容器，不碰生产端口和数据：网关 `/admin/version` 报的版本和提交号要等于目标版本和 `main` 提交，管理面 `/api/health` 返回 `ok: true`。验证令牌用随机临时值，用完即删。
- 任何一项不符就停下，不带病部署。
- 旧版本镜像保留不删，回滚时直接用。

tag 留到部署验活通过之后再打（第 5 步），避免部署失败却留下一个指向坏版本的正式标签。

### 4 备份并部署生产（运维工程师做，停机前停下等 owner 最终确认）

停机后服务不可用，约一到两分钟。运维工程师先把要执行的命令和当前生产版本列出来，报告 owner 并抄送 COO，等 owner 明确说可以再继续。生产发布由 owner 最终确认。

```bash
# 1) 停服务后备份生产数据。备份名由脚本输出，形如 backup-v<旧版本>-<时间>，记下来
docker compose -f compose.prod.yaml down
scripts/prod-data.sh backup v<当前生产版本>

# 2) 用新版本编排起服务；库迁移随启动自动执行
docker compose -f compose.prod.yaml up -d
docker compose -f compose.prod.yaml ps

# 3) 验活
curl -fsS http://127.0.0.1:8080/healthz
curl -fsS http://127.0.0.1:8788/api/health
docker compose -f compose.prod.yaml logs --tail=50
```

- 备份和恢复只走 `scripts/prod-data.sh`，不要在命令行里直接写生产数据目录的路径。生产容器还在运行时脚本会拒绝执行。
- 健康检查通过、日志里没有迁移或启动错误、管理员账号还能登录，才算部署成功。管理员登录由 owner 完成，运维工程师记录实际结果，不要求 owner 把密码交给 Bot。运维工程师把结果逐项报告 owner 并抄送 COO，等 owner 确认。

### 5 打 tag 并收尾（运维工程师做，owner 确认部署成功后）

```bash
git tag -a v0.1.0 -m "V0.1.0"
git push origin v0.1.0
```

owner 确认部署和验活结果后，运维工程师打 tag，并根据发布证据在每个内容已随这个版本进入生产的议题里写上版本号、直接更新状态标签为 `已发布` 并写状态变更评论；证据抄送 COO 事后巡检/留痕。没走完的议题不动。里程碑等里面所有议题都发布了才由产品总监按证据关闭，还有没走完的就留着，在报告里说明哪些没完。

### 6 回滚（owner 最终确认并下令，运维工程师执行）

数据库迁移在新版本启动时已经跑过，只换回旧镜像不行，数据要一起回滚：

```bash
docker compose -f compose.prod.yaml down
scripts/prod-data.sh restore <备份名>            # 回滚前的数据会留档为 failed-<时间>，不要删
```

把 `compose.prod.yaml` 的镜像标签改回旧版本再起服务；旧镜像还在时不用重新构建。回滚后由运维工程师在相关议题里记录原因和回滚到的版本，并直接更新状态标签、写状态变更评论，另开缺陷议题跟进；证据抄送 COO 事后巡检/留痕。

## 环境与变量的位置

端口、数据目录、变量文件、镜像标签见 [environments.md](environments.md)。凭证只走 `.local/*.env` 各环境自己的环境变量文件，权限 600，不写进仓库、聊天或 CHANGELOG。

## 与开发流程的衔接

发布是 [workflow.md](workflow.md) 第 7 步的后半段。测试环境验收完成、产品经理给出功能验收结论，测试代码QA 核对 head 一致并按门禁合并功能 PR，合并后由测试代码QA 直接更新为“待发布”并写状态变更评论；产品总监给出发布建议，测试代码QA 按发版 PR 门禁合并发版 PR，owner 在停生产和验活时确认，才进入生产部署与收尾。
