# 发布管理

一个里程碑里的故事都合并后发一个版本。版本号写成 `x.y.z`，里程碑、git tag、镜像标签用同一个号（tag 带 `v` 前缀，如 `v0.1.0`）。

合并、打 tag、发生产由用户做；智能体可以准备发布分支、升版本、构建镜像，检查全绿后交用户。

## 版本号怎么定

- 版本号取里程碑名去掉 `v`，例如里程碑 `v0.1.0` 对应版本 `0.1.0`。
- 从 `0.1.0` 重新起算：`0.x.y` 阶段，补丁位 `z` 用于修复和依赖更新，次版本位 `y` 用于成组的新功能、新流程或行为变化。
- 旧版本 `1.x` 的更新记录归档在 `AI-Gateway-archive/CHANGELOG-1.6.7.md`，旧 tag 已作废，不再引用。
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

### 1 准备（用户确认）

- 里程碑里的故事都已合并、状态是“待发布”；`main` 的 CI 全绿。
- 在本机联调环境跑完整回归：先起网关、管理面和 5177 前端服务，再执行 `aigateway-admin/scripts/run-checks.sh`。
- 核对 `CHANGELOG.md` 的“未发布”段：只留用户看得懂的变化，缺的补上。
- `0.1.0` 的版本号与 CHANGELOG 已预置；全部验证通过后直接从第 3 步打 tag 开始，不再重复升版本。以后每个版本从第 2 步开始。

### 2 升版本并合并（智能体可做，用户合并）

从最新的 `main` 拉分支 `chore/release-v<版本>`，在仓库根目录执行：

```bash
python3 scripts/release.py 0.1.0          # 日期默认今天；要指定就加 --date YYYY-MM-DD
git diff                                   # 检查六个文件的改动和 CHANGELOG 新版本段
git add gateway/Cargo.toml gateway/Cargo.lock aigateway-admin/package.json \
        aigateway-admin/package-lock.json compose.prod.yaml CHANGELOG.md
git commit -m "chore(release): 发布 V0.1.0"
git push -u origin chore/release-v0.1.0
```

- PR 标题与提交一致：`chore(release): 发布 V0.1.0`；正文写清版本号、里程碑里的故事列表、测试结果。
- 等三项必需检查全绿，由用户合并。合并后 `main` 上就是这一版的最终提交。

### 3 打 tag、构建生产镜像（用户做）

```bash
git checkout main && git pull --ff-only
git tag -a v0.1.0 -m "V0.1.0"
git push origin v0.1.0
git checkout v0.1.0                         # 从 tag 构建，避免 main 后来的提交混进这个版本
scripts/build-images.sh v0.1.0              # 产出 ai-gateway-passthrough:v0.1.0、aigateway-admin:v0.1.0
```

- 先确认当前 `HEAD` 就是刚合并的发布提交，再打 tag。
- 镜像从当前检出的代码构建；工作树要干净，避免把未提交改动打进生产镜像。
- 旧版本镜像保留不删，回滚时直接用。

### 4 备份并部署生产（用户做）

```bash
# 1) 停服务后整目录备份生产数据（含三个库和 backups/）
docker compose -f compose.prod.yaml down
cp -a aigateway-admin/.local/prod/data "aigateway-admin/.local/prod/backup-v<旧版本或 pre-0.1.0>-$(date +%Y%m%d-%H%M%S)"

# 2) 用新版本编排起服务；库迁移随启动自动执行
docker compose -f compose.prod.yaml up -d
docker compose -f compose.prod.yaml ps

# 3) 验活
curl -fsS http://127.0.0.1:8080/healthz
curl -fsS http://127.0.0.1:8788/api/health
docker compose -f compose.prod.yaml logs --tail=50
```

- 健康检查通过、日志里没有迁移或启动错误，才算发布完成。
- 发完在每个相关议题里写上版本号，状态改成“已发布”；关闭里程碑。

### 5 回滚（用户做）

数据库迁移在新版本启动时已经跑过，只换回旧镜像不行，数据要一起回滚：

```bash
docker compose -f compose.prod.yaml down
rm -rf aigateway-admin/.local/prod/data                      # 破坏性：确认备份存在且完整后再执行
cp -a aigateway-admin/.local/prod/backup-v<旧版本或 pre-0.1.0>-<时间> aigateway-admin/.local/prod/data
git checkout main && git checkout v<旧版本>                  # 或在 compose.prod.yaml 里改回旧镜像标签
scripts/build-images.sh v<旧版本>                            # 旧镜像还在时这步可跳过
docker compose -f compose.prod.yaml up -d
curl -fsS http://127.0.0.1:8080/healthz && curl -fsS http://127.0.0.1:8788/api/health
```

回滚后在相关议题里记录原因和回滚到的版本，另开缺陷议题跟进。

## 环境与变量的位置

端口、数据目录、变量文件、镜像标签见 [environments.md](environments.md)。凭证只走 `.local/*.env` 各环境自己的环境变量文件，权限 600，不写进仓库、聊天或 CHANGELOG。

## 与开发流程的衔接

发布是 [workflow.md](workflow.md) 第 7 步的后半段。验收在测试环境完成、状态改到“待发布”之后，才进入本文的发布流程。
