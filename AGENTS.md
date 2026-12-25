# AGENTS.md

开发流程见 [docs/workflow.md](docs/workflow.md)。这里只写从代码里看不出来的东西。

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
```

# Conventions

- 合并和发生产由用户来做。智能体开 PR，改到检查全绿为止。
- 凭证只走环境变量，不写进文件、提交或聊天。
- 不要用 `--no-verify` 跳过钩子，除非用户要求，并在 PR 里写明理由。
- 第三方代码：MIT 许可的（如 LiteLLM）可以移植，注明出处；AGPL 许可的（如 new-api）只当规格读，不抄代码。主检出的 `reference/` 是它们的浅克隆，不入库。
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
