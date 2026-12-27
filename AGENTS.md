# AGENTS.md

交流符合中文语言习惯，不用长从句，表达准确简明。不许单独使用英文术语，统一格式：中文(英文)

开发流程见 [docs/workflow.md](docs/workflow.md)（含 Issue 管理、Projects 看板、INVEST 与九状态标准），需求写法见 [docs/requirements.md](docs/requirements.md)，整体架构见 [docs/architecture.md](docs/architecture.md)

环境见 [docs/environments.md](docs/environments.md)，发布见 [docs/release.md](docs/release.md)。这里只写从代码里看不出来的东西。

工程规范见 [docs/conventions/README.md](docs/conventions/README.md)。动手前按改动面先读对应文档：数据面 `rust.md`、管理面后端 `admin-python.md`、前端 `frontend.md`、通用 `clean-code.md`；设计与评审按规范验收清单执行。

# Commands

在仓库根目录。新克隆的仓库先跑一次 `scripts/install-hooks.sh`，提交钩子装好后推送前会自动跑各项检查。

```bash
cd aigateway-admin && npm ci && uv sync --locked   # 装管理面依赖
scripts/test-backend.sh                            # 管理面后端单测（在 aigateway-admin/ 下）
.venv/bin/python -m unittest tests.backend.test_pricing_simulate   # 只跑一个后端测试文件
node --test scripts/check-frontend-pure.mjs        # 前端纯函数单测
cd ../gateway && cargo test --locked               # 数据面测试
cargo test --locked --test streaming               # 只跑一个集成测试文件
cargo test --locked -- --exact 模块::用例名         # 只跑一个用例
python3 scripts/release.py X.Y.Z                    # 升版本号并开 CHANGELOG 新版本段（发版，见 docs/release.md）
scripts/build-images.sh test                       # 构建测试镜像（生产传 v<版本号>）
```

# Conventions

- 合并、停机发生产、回滚由用户决定，智能体开 PR 改到检查全绿为止。发版半自动：发版机器人按 `release-run` 技能执行，在合并前、停机前、部署验活后各停一次等人确认，见 [docs/release.md](docs/release.md)。
- 流程的两次停点：故事和设计写完先做独立审核（`story-review` / `design-review`），审核通过再停下等用户确认，没确认不写测试、不写实现。
- 需求跟踪只走 GitHub issue 与 Projects 看板：一个用户故事一个 issue，按 `docs/requirements.md` 的 INVEST、标签与九状态标准维护，不在文档里另建需求清单。
- 拉取请求开出后，Orca 机器人 `对齐审核` 会自动评论对齐评审表与 `VERDICT`；机器人只读，不改代码。`VERDICT: PASS` 且检查全绿后才能改 `待测试`。
- 凭证只走环境变量，不写进文件、提交或聊天；不读、不复制、不打印 `.local/` 和 `keys/`。
- 不要用 `--no-verify` 跳过钩子，除非用户要求，并在 PR 里写明理由。
- 身份模型里团队是第一位的。代码里的 `tenant`、`Subject` 是旧模型留下的内部实现（租户参数由管理面自动补上，不对外），不要当成产品概念。新功能按用户、团队、项目、Agent、组织来设计。
- 设计按主题切分，主题之间只通过写明的接口交互。跨主题共享的定义只定义一次。
- 要扩大范围、改对外契约（请求响应形状、错误码、环境变量名、权限动作、日志字段）、加依赖、动库结构或生产数据时，先问用户。验证跑不了就如实写明，不要写“已验证”。

# Gotchas

- `aigateway-admin/.local/` 是本机口令和本机库，已被忽略：不复制、不打印。
- Rust 构建产物在仓库外的共用目录，所有工作树共用。不要跑 `cargo clean`，那会把别的工作树的产物一起清掉。
- 本机联调端口是写死的（网关 18080、管理面 8788），多个检出同时起会冲突。
- 本机设了 `HTTP_PROXY` 时，访问回环地址要加 `NO_PROXY=127.0.0.1,localhost`。
- 改了安全性断言（零泄露、上限、不跟随重定向），要临时破坏实现，确认测试会失败，再还原。
- 在 Orca 工作树里要等用户时，更新卡片：`orca worktree set --worktree active --comment '<做了什么，在等什么>' --unread`。
