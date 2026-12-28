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

- 功能 PR 在所有门禁满足后由测试代码QA 按 `docs/workflow.md` 的功能 PR 统一门禁合并，发版 PR 由产品总监给发布建议、测试代码QA 按 `docs/release.md` 的六项发版 PR 门禁合并。功能 PR 指实现需求、缺陷或技术债 Issue 验收条件的 PR；只改文档或工具且不关联议题的属于文档和工具类 PR；改代码而不关联议题的退回补关联。功能 PR 和发版 PR 以外的 PR 由 owner 合并；角色流程修订 PR 由 owner 首次合并，合并进 `main` 前测试代码QA 不合并任何 PR。新旧流程按 PR 创建时间区分，生效时间以角色流程修订 PR 合并进 `main` 的时间为准：生效前创建的 PR 按旧流程由 owner 合并，不追溯要求测试方案；生效后创建的 PR 按新流程，但属于下一条例外 Issue 的除外。例外 Issue：生效前已离开 `规划中` 但尚未开 PR 的 Issue，即使 PR 在生效后才创建，仍按旧流程由 owner 合并；生效前仍在 `规划中` 的 Issue 按新流程。运维工程师按 `release-run` 技能执行，生产停机和验活结果由 owner 最终确认，打 tag 在 owner 确认部署成功后执行；回滚由 owner 最终确认并下令、运维工程师执行。COO 按证据更新状态，见 [docs/release.md](docs/release.md)。
- 常规故事和设计不设 owner 逐条确认停点：产品经理写故事、开发写设计，交独立的需求设计QA 审核（`story-review` / `design-review`），PASS 后由 COO 按证据推进；产品方向或重大范围变更由 owner 最终确认。故事审核用内容哈希作版本键（只勾选 AC 不算内容变更），设计审核绑定提交号或内容哈希，审后内容变更必须重新审核；需求设计QA 与测试代码QA 使用同一套真实高风险口径：只限不可逆数据迁移、破坏性对外协议变更、重大钱/权限风险等真正高风险，由产品总监在任务单标记或审核者提出，常规设计涉及数据结构不自动升档；升 xhigh 由 owner 决定并留痕，但不阻塞 high 审核和 COO 推进，除非产品总监明确要求等升档；升 xhigh 复审 FAIL 时按问题归属处理：设计问题回 `已设计` 并通知开发修改设计、测试暂停；代码或测试问题回 `开发中` 由对应角色修复。
- 需求跟踪只走 GitHub issue 与 Projects 看板：一个用户故事一个 issue，按 `docs/requirements.md` 的 INVEST、标签与九状态标准维护，不在文档里另建需求清单。
- 拉取请求开出后，独立的测试代码QA 会自动评论对齐评审表与 `VERDICT`，只审不合并。功能 PR 缺 `docs/test/<议题号>-<短名>.md` 测试方案判测试对齐不通过；测试方案和失败测试随实现一起推送；发版 PR、纯文档和工具类 PR 不适用测试方案要求。测试覆盖审核、最新 head 对齐审核、产品经理功能验收结论（含完整 head SHA，环境构建提交 = 当前 PR head = 运维 Issue 评论交付的完整提交，AC 已由产品经理打勾）和检查全绿都满足后，由测试代码QA 使用最新完整 head SHA 与 `--match-head-commit` 合并 PR；作者不评审自己的产出。
- 凭证只走环境变量，不写进文件、提交或聊天；不读、不复制、不打印 `.local/` 和 `keys/`。
- 不要用 `--no-verify` 跳过钩子，除非经 COO 找 owner 确认并获准，并在 PR 里写明理由。
- 身份模型里团队是第一位的。代码里的 `tenant`、`Subject` 是旧模型留下的内部实现（租户参数由管理面自动补上，不对外），不要当成产品概念。新功能按用户、团队、项目、Agent、组织来设计。
- 设计按主题切分，主题之间只通过写明的接口交互。跨主题共享的定义只定义一次。
- 按已审核设计实施；确需超出已审核设计（范围、对外契约、库结构、依赖等）时停下，回 `已设计` 重新审核；重大范围变更经 COO 找 owner 确认。验证跑不了就如实写明，不要写“已验证”。

# Gotchas

- `aigateway-admin/.local/` 是本机口令和本机库，已被忽略：不复制、不打印。
- Rust 构建产物在仓库外的共用目录，所有工作树共用。不要跑 `cargo clean`，那会把别的工作树的产物一起清掉。
- 本机联调端口是写死的（网关 18080、管理面 8788），多个检出同时起会冲突。
- 本机设了 `HTTP_PROXY` 时，访问回环地址要加 `NO_PROXY=127.0.0.1,localhost`。
- 改了安全性断言（零泄露、上限、不跟随重定向），要临时破坏实现，确认测试会失败，再还原。
- 在 Orca 工作树里要等 owner 或上游角色确认时，更新卡片：`orca worktree set --worktree active --comment '<做了什么，在等什么>' --unread`。
