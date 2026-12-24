# AiGateway

企业内部 AI 资源控制平面：同事用虚拟密钥调大模型，请求统一经过网关；网关负责身份解析、选路、失败换家、重试/超时/熔断、配额限流、用量统计与模型可见性；管理面在网页上管理组织、用户、团队、项目、密钥、接入方、计价、上游跟踪、告警和审计。请求路径全是 Rust，管理面是 Python FastAPI + React（shadcn/ui），**Python 不进请求路径**。

## 仓库结构

| 目录 | 内容 |
|---|---|
| `gateway/` | Rust 数据面单 crate：Anthropic Messages 原生直通、OpenAI Chat / Responses 转换入口、`GET /v1/models`、身份/选路/熔断/用量/治理、`admin apply/migrate/backup` 与管理接口 |
| `aigateway-admin/` | 管理面：`server/`（Python 后端按领域分包）、`src/`（React 前端）、`tests/backend/`（后端单测）、`scripts/`（回归与开发脚本） |
| `.github/workflows/ci.yml` | GitHub Actions：管理面单测/覆盖率/前端构建与数据面 fmt/clippy/测试/覆盖率 |
| `.githooks/` + `scripts/` | 提交钩子（pre-commit / pre-push）、覆盖率门与开发辅助脚本 |
| `compose.yaml` / `compose.prod.yaml` | 本机联调与生产容器编排（含 Dockerfile） |
| `CHANGELOG.md` | 版本变化记录 |

更细的说明看 `gateway/README.md`、`aigateway-admin/README.md` 和 `CHANGELOG.md`；规划表、领域设计、框架与 UI 规范在本地 `design/` 维护（不入版本库），开发与协作约定见本地 `AGENTS.md`。

## 快速开始

```bash
# 数据面
cd gateway && cargo build --locked
# 管理面
cd aigateway-admin
npm ci && npm run build
uv sync                                            # 按 .python-version 准备 Python，按 uv.lock 装依赖
scripts/dev-init-env.sh && scripts/dev-init-db.sh
scripts/dev-gateway.sh && scripts/dev-admin.sh      # 网关 18080 / 管理面 8788
```

联调、环境变量、首次管理员初始化（`python -m server.bootstrap_admin`）见 `aigateway-admin/README.md`。凭证只走环境变量，不写进文件或聊天；开发机有 `HTTP_PROXY` 时要设 `NO_PROXY=127.0.0.1,localhost`。

## 验证与质量门

```bash
# 数据面
cd gateway
cargo fmt --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked
bash scripts/gateway-coverage.sh              # 单元测试行覆盖率门，默认 80%

# 管理面
cd aigateway-admin
./scripts/test-backend.sh                     # 后端单测
./scripts/coverage-backend.sh                 # 后端单测 + 行覆盖率门，默认 79%
node --test scripts/check-frontend-pure.mjs   # 前端纯函数单测
npm run lint && npm run build
./scripts/run-checks.sh                       # 浏览器端到端回归（先起本地服务）
```

提交钩子用 `scripts/install-hooks.sh` 安装：pre-commit 做过程文件/密钥扫描、rustfmt、oxlint；pre-push 按改动跑管理面后端单测 + 覆盖率门、前端纯函数单测，动了 `gateway/` 再跑 fmt/clippy 与 Rust 单元测试 + 覆盖率门。CI 在 push main / PR 上跑同一套门禁和完整 Rust 集成测试。发版前跑完整 `run-checks.sh`。
