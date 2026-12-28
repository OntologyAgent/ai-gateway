# AiGateway

企业内部 AI 资源控制平面：同事用虚拟密钥调大模型，请求统一经过网关；网关负责身份解析、选路、失败换家、重试/超时/熔断、配额限流、用量统计与模型可见性；管理面在网页上管理组织、用户、团队、项目、密钥、接入方、计价、上游跟踪、告警和审计。请求路径全是 Rust，管理面是 Python FastAPI + React（shadcn/ui），**Python 不进请求路径**。

## 仓库结构

| 目录 | 内容 |
|---|---|
| `gateway/` | Rust 数据面单 crate：Anthropic Messages 原生直通、OpenAI Chat / Responses 转换入口、`GET /v1/models`、身份/选路/熔断/用量/治理、`admin apply/migrate/backup` 与管理接口 |
| `aigateway-admin/` | 管理面：`server/`（Python 后端按领域分包）、`src/`（React 前端）、`tests/backend/`（后端单测）、`scripts/`（回归与开发脚本） |
| `.github/workflows/ci.yml` | GitHub Actions：管理面单测/覆盖率/前端构建与数据面 fmt/clippy/测试/覆盖率 |
| `.githooks/` + `scripts/` | 提交钩子（pre-commit / pre-push）、覆盖率门与开发辅助脚本 |
| `compose.yaml` / `compose.prod.yaml` / `compose.test.yaml` | 本机联调、生产与测试环境的容器编排 |
| `docs/workflow.md` / `docs/environments.md` / `docs/release.md` | 开发流程（七步、九状态、三层门禁、对齐评审）；三套环境的端口/数据/变量；发布与回滚 |
| `docs/architecture.md` | 整体架构：分层、模块、依赖方向、设计原则映射与关键决策(ADR) |
| `docs/requirements.md` | 需求原则：一个故事一个角色一种价值、INVEST、只写用户可见结果 |
| `docs/design/` | 动到钱、权限、数据结构、对外协议的设计文档（`<议题号>-<短名>.md`）；设计原则见 `docs/design.md` |
| `docs/test/` | 测试方案（`<议题号>-<短名>.md`）；结构与维护规则见 [docs/test/README.md](docs/test/README.md) |
| `docs/conventions/` | 工程规范：通用原则、Rust 数据面、管理面后端、前端与 UI；入口见 [docs/conventions/README.md](docs/conventions/README.md) |
| `.github/ISSUE_TEMPLATE/`、`.github/pull_request_template.md` | 需求/缺陷/技术债/流程与文档议题模板；PR 的对齐评审表 |
| `.claude/` | 项目级智能体配置：本地守卫钩子，以及 `story`、`story-review`、`design-review`、`review`、`release`、`release-run` 六个 Skill |
| `scripts/release.py`、`scripts/build-images.sh` | 同步版本号与更新记录；构建测试/生产镜像 |
| `AGENTS.md` | 给智能体看的工作约定：不能破的规矩、什么时候停下来问、常用命令 |
| `orca.yaml` | 用 Orca 新建工作树时的默认行为：装依赖、下发第一条指令、归档时停掉联调进程 |
| `CHANGELOG.md` | 版本变化记录 |

更细的说明看 `gateway/README.md`、`aigateway-admin/README.md` 和 `CHANGELOG.md`。整体架构看 [docs/architecture.md](docs/architecture.md)，需求写法看 [docs/requirements.md](docs/requirements.md)，怎么从一条需求走到发布看 [docs/workflow.md](docs/workflow.md)，测试方案看 [docs/test/README.md](docs/test/README.md)，环境看 [docs/environments.md](docs/environments.md)，发布看 [docs/release.md](docs/release.md)。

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
bash ../scripts/gateway-clippy.sh             # 非测试代码里 unwrap() / expect() 的数量门
bash ../scripts/gateway-coverage.sh          # 单元测试行覆盖率门

# 管理面
cd ../aigateway-admin
./scripts/test-backend.sh                     # 后端单测
./scripts/coverage-backend.sh                 # 后端单测 + 行覆盖率门
node --test scripts/check-frontend-pure.mjs   # 前端纯函数单测
npm run lint:gate && npm run build            # lint 门（存量告警只许减少）、构建；看告警明细用 npm run lint
./scripts/run-checks.sh                       # 浏览器端到端回归（先起本地服务）
```

提交钩子用 `scripts/install-hooks.sh` 安装：pre-commit 做过程文件/密钥扫描、rustfmt、oxlint；pre-push 按改动跑管理面后端单测 + 覆盖率门、前端纯函数单测 + lint 门，动了 `gateway/` 或门槛文件再跑 fmt/clippy、unwrap/expect 数量门与 Rust 单元测试 + 覆盖率门。CI 在 push main / PR 上跑同一套门禁和完整 Rust 集成测试。发版前跑完整 `run-checks.sh`。

### 门槛只升不降

门槛的数字只在 `scripts/quality-gate.conf` 一处：覆盖率下限（`_MIN`），以及前端 lint 存量告警、网关非测试代码里 `unwrap()` / `expect()` 数量的上限（`_MAX`）。`scripts/quality_gate.py` 拿实测值和它比，CI 另外拿这个文件和 main 上的版本比——下限调低、上限放宽、删掉某一项，PR 都合并不进去。main 上取不到这个文件时 CI 直接失败，不会当成「没有旧门槛」放行。

修掉几条存量告警后，CI 会要求把对应的数字一起改小。这是有意的：不收紧，下次又可以加回来。想提门槛，直接改这个文件提 PR。

网关里 `unsafe` 由 `gateway/Cargo.toml` 的 `[lints.rust] unsafe_code = "forbid"` 一律禁止，源码、测试、构建脚本都算。

`main` 的保护规则（必须走 PR、三项 CI 都过、只许压缩合并）在 GitHub 仓库设置里生效，`.github/rulesets/main.json` 是它的留档；在网页上改了规则，要同步这份文件。

### 依赖漏洞

CI 在每个 PR 和每月 1 号用 OSV-Scanner 扫 `gateway/Cargo.lock`、`aigateway-admin/package-lock.json`、`aigateway-admin/uv.lock`，有已知漏洞就不过。确认可以暂时带着的写进 `osv-scanner.toml`，要写明理由和复查日期，到期会重新报出来。

Dependabot 的告警是实时的，这三份锁文件都在它的依赖图里。例行更新走 `.github/dependabot.yml`：每月一次，只提次要和补丁版本，发布不满 14 天的不提。

手动扫一次（在仓库根目录）：

```bash
docker run --rm -v "$PWD:/src:ro" ghcr.io/google/osv-scanner:v2.8.1 scan source --config /src/osv-scanner.toml \
  -L /src/gateway/Cargo.lock -L /src/aigateway-admin/package-lock.json -L /src/aigateway-admin/uv.lock
```
