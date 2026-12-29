# 环境

三套环境各管一段：本机联调写代码、跑回归；测试环境做验收；生产环境给真实用户。`compose.yaml` 另算一个只验网关的单容器试跑，不是发布环境。

容器环境的运行态都在 `aigateway-admin/.local/` 下，已被 `.gitignore` 忽略。口令只放环境变量文件（权限 600），不复制、不进提交和聊天；除下方「验收账号」条的明示命令外不读取、不打印。

## 一览

| 环境 | 用途 | 怎么起 | 网关 | 管理面 | 镜像 | 数据目录 | 变量文件 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 本机联调 | 开发、单测、回归 | `dev-gateway.sh`、`dev-admin.sh`（进程） | `127.0.0.1:18080` | `127.0.0.1:8788` | 本机编译的 debug 二进制 | `.local/db/`、`.local/run/` | `.local/env.sh` |
| 测试 | UAT 验收 | `aigateway-admin/scripts/test-init-db.sh` 后 `docker compose -f compose.test.yaml up -d` | `127.0.0.1:18081` | `127.0.0.1:8790` | `ai-gateway-passthrough:test`、`aigateway-admin:test` | `.local/test/data/` | `.local/test.env` |
| 生产 | 真实流量 | `docker compose -f compose.prod.yaml up -d` | `127.0.0.1:8080` | `127.0.0.1:8788` | `ai-gateway-passthrough:v<版本>`、`aigateway-admin:v<版本>` | `.local/prod/data/` | `.local/prod.env` |
| 单容器试跑 | 只验网关容器 | `docker compose up -d --build`（`compose.yaml`） | `127.0.0.1:8080` | 无 | `ai-gateway-passthrough:local` | 仓库根 `keys/`（可选） | 进程环境变量 |

下表的 `.local/...` 路径相对 `aigateway-admin/`；命令在仓库根目录执行（`compose*.yaml` 和 `scripts/` 都在根目录）。

端口有重叠：本机联调管理面与生产管理面都用 `8788`，`compose.yaml` 与生产网关都用 `8080`。同一台机器上不要同时起冲突的两套；起生产前先 `aigateway-admin/scripts/dev-stop.sh`。

## 本机联调

```bash
cd aigateway-admin
scripts/dev-init-env.sh && scripts/dev-init-db.sh   # 首次：生成 .local/env.sh，建登记库/身份库/用量库
scripts/dev-gateway.sh && scripts/dev-admin.sh      # 网关 18080 / 管理面 8788，等健康检查通过才返回
scripts/dev-stop.sh                                 # 只停本工作树起的进程
```

- `.local/env.sh` 由 `dev-init-env.sh` 生成，已存在就不覆盖；换口令要删掉重建，再跑 `dev-init-db.sh`。
- 管理库 `.local/db/gw-admin.db` 不重建：首个管理员用 `server.bootstrap_admin` 初始化；回归脚本会自己建测试账号。
- 一次改动一个工作树，各工作树的 `.local/` 各自独立；端口是写死的（网关 18080、管理面 8788），同一时间只起一套联调。
- 浏览器端到端回归 `scripts/run-checks.sh` 需要上面两个服务在线，`check-ui` 还要前端开发服务（5177，`/api` 代理到 8788）。
- 统一验证工具 `verify-app`（开发自测、测试工程师 UAT、产品经理功能验收共用）：按 `docs/feature-map.md` 功能编号或测试方案 AC 行执行只读操作并保存证据，用法见下文「verify-app（统一验证工具）」。运行前按目标环境设置 `AGW_ADMIN_BASE` 等环境变量；本机联调可用 `node aigateway-admin/scripts/verify-app.mjs --feature FM-01 --dev-account`（在仓库根执行；下同）。默认只读；写操作条目只做只读预检，显式 `--allow-write --target dev|test` 才允许声明了写操作的检查。现有 `run-checks.sh` 与 `check-*.mjs` 用法不变。
- `orca.yaml` 的 `setup` 会为新建工作树装依赖与 git 钩子、生成 `.local/env.sh` 与测试环境配置 `.local/test.env`（不覆盖已有），并把 Cargo `target` 隔离到该工作树专属的 `$HOME/aigateway-target/<工作树名>`（写入 `gateway/.cargo/config.toml` 并软链 `gateway/target`）；`archive` 会调 `dev-stop.sh` 停本工作树的联调进程、调 `test-stop.sh` 按工作目录标签停掉并删除本工作树启动的测试容器、删除本工作树专属的 Cargo target 目录（不碰共享 target 根目录）。工作树的创建、合并与归档时机见 [workflow.md](workflow.md) 的“工作树的创建、合并与清理”。

## verify-app（统一验证工具）

开发自测、测试工程师 UAT 与产品经理功能验收共用 `docs/feature-map.md` 功能编号与 `aigateway-admin/scripts/verify-app.mjs`：

```bash
# 本机联调（网关 18080 / 管理面 8788；--dev-account 按 run-checks.sh 的 login-helper 方式自建测试账号）
AGW_ADMIN_BASE=http://127.0.0.1:8788 AGW_GATEWAY_BASE=http://127.0.0.1:18080 \
  node aigateway-admin/scripts/verify-app.mjs --feature FM-01 --dev-account

# 测试环境（管理面 8790 / 网关 18081；账号按上文「验收账号」明示 grep 命令取得后 export 为环境变量）
export AGW_ADMIN_BASE=http://127.0.0.1:8790
export AGW_GATEWAY_BASE=http://127.0.0.1:18081
# export AGW_ADMIN_USER=<UAT_ADMIN_LOGIN 的值>; export AGW_ADMIN_PASSWORD=<UAT_ADMIN_PASSWORD 的值>
node aigateway-admin/scripts/verify-app.mjs --feature FM-04
node aigateway-admin/scripts/verify-app.mjs --plan docs/test/<议题号>-<短名>.md --ac AC-1

node aigateway-admin/scripts/verify-app.mjs --list
node aigateway-admin/scripts/verify-app.mjs --validate
```

- 环境变量：`AGW_ADMIN_BASE`（默认 `http://127.0.0.1:8788`）、`AGW_GATEWAY_BASE`（按需）、`AGW_WEB_BASE`（页面来自前端开发服务时用，默认同 `AGW_ADMIN_BASE`）、`AGW_ADMIN_USER` / `AGW_ADMIN_PASSWORD`（验收账号，只从环境变量读取）、`AGW_VERIFY_OUT`（证据基目录，默认 `aigateway-admin/.local/verify-app`，其下仍建 `<run-id>/`）、`AGW_VERIFY_OPERATOR`（执行者记录）。脚本同时支持 `127.0.0.1` 与 `localhost`，内部设定 `NO_PROXY=127.0.0.1,localhost`，不写死主机与端口。
- 证据输出：`<AGW_VERIFY_OUT 或 aigateway-admin/.local/verify-app>/<run-id>/`，含 `manifest.json`、`summary.md`、健康探活文件与每个功能一个 `FM-XX/` 目录（截图 `screenshot-1280.png`、接口返回 JSON、`log.txt`）。`summary.md` 的可直接粘贴表格行含 FM、功能名称、关联 AC、运行时间、环境地址、被测构建提交、执行者/操作者、期望摘要、实际摘要、判定、自动化程度、手工步骤、证据目录与失败步骤；被测构建提交登录后自动从环境读取（优先 `/api/gateway/version`，其次 `/api/version`），读不到时写明「未知（原因）」。输出目录在 `.local/` 下已被 `.gitignore` 忽略，不提交进版本库；证据文件路径用运行目录内相对路径记录（`FM-XX/...`）。
- 凭证边界：口令、Cookie、令牌不写入证据文件、日志或截图（输出前脱敏，敏感字段替换为 `[已脱敏]`）；`verify-app` 不读取 `.local/` 下的口令文件，不读取或修改 `.claude/hooks/guard.py`；读取测试环境验收账号遵守上文「验收账号」条的明示命令，由操作者在终端取得后经环境变量 `AGW_ADMIN_USER` / `AGW_ADMIN_PASSWORD` 提供；不新增读取方式、不扩大 guard 放行范围（需要新读取方式时先经 owner 确认）。
- 环境防护：默认只读；写操作条目为「部分自动」，只执行只读预检并标注人工/写操作步骤；声明了 `requiresWrite` 的检查需要显式 `--allow-write --target dev|test`，且只允许本机回环地址，不得对非预期地址自动写数据。生产管理面也监听 8788，运行前确认 `AGW_ADMIN_BASE` 是联调或测试环境，禁止对生产执行写操作；默认拒绝非回环地址（确需远程读取加 `--allow-remote`）。探活 `/api/health`（设置网关地址时同时探 `/healthz`）失败时不跑步骤、写失败证据并以非零退出。
- 失败处理：任一步骤失败退出码非零，终端与 `summary.md` 指明失败 FM、失败步骤和证据路径；Playwright 使用本机 Chrome（`channel: "chrome"`，缺失提示安装，不静默跳过），默认 headless，截图统一 1280px 宽。

## 测试环境

编排在 `compose.test.yaml`，Compose 项目名 `aigateway-test`，容器 `aigw-test`、`aigw-admin-test`。端口、项目名、容器名、镜像、数据目录都与生产分开，互不影响。以下命令在仓库根目录执行：

```bash
aigateway-admin/scripts/test-init-db.sh                     # 初始化：补配置、空库建结构、建验收账号，可重复执行
scripts/build-images.sh test                                # 在仓库根目录构建两个 :test 镜像
docker compose -f compose.test.yaml up -d                   # 起测试环境
docker compose -f compose.test.yaml ps                      # 看状态
docker compose -f compose.test.yaml down                    # 停测试环境
```

- 新工作树初始化（`orca.yaml` 的 `setup`）会自动运行 `aigateway-admin/scripts/test-init-env.sh` 生成 `.local/test.env`（权限 600），只生成配置，不建数据、不构建镜像、不启动容器；已存在就不覆盖。
- 归档工作树时 `orca.yaml` 的 `archive` 会自动运行 `aigateway-admin/scripts/test-stop.sh`，按 compose 标签只停掉并删除本工作树启动的测试容器；本机联调、生产容器和其他工作树的测试环境不受影响。
- **正式测试环境是全局唯一一套，禁止裸跑 `down`**：因为 Compose 项目名固定 `aigateway-test`、容器名固定 `aigw-test`/`aigw-admin-test`、端口固定 `18081`/`8790`、镜像标签固定 `:test`，任何工作树执行 `docker compose -f compose.test.yaml down` 都会按项目名停掉全局测试环境（不管是不是当前工作树起的），任何工作树构建 `:test` 镜像也会覆盖正在运行的镜像标签。因此：
  - 正式测试环境的启停、替换与清理只由运维工程师执行；只有当前没有议题处于 `UAT 中` 时才能替换。
  - 非运维或只需清理本工作树测试容器时，只用 `aigateway-admin/scripts/test-stop.sh`（按 compose working_dir 标签过滤，只停删本工作树启动的容器），不得执行裸 `docker compose -f compose.test.yaml down`。
  - **开发工程师自测要跑容器环境时，不占正式 UAT 环境**：在一次性临时环境用独立 compose 项目名和临时端口覆盖文件（如 `docker compose -p aigw-dev-<号> -f compose.test.yaml -f <临时端口覆盖.yml> up -d`，临时覆盖文件把映射端口改为非 `18081`/`8790` 的未占用端口，数据目录用本工作树独立子目录，验收账号与令牌用临时值），用完执行对应的 `docker compose -p aigw-dev-<号> ... down` 清理，不碰 `aigateway-test`。
- 初始化命令可重复执行：已有配置、已有库里的数据和已有验收账号都保持原样；配置缺失会补齐，空库会建成网关与管理面能启动的结构并建好验收账号。
- `compose.test.yaml` 只固定编排相关变量，令牌、上游密钥等来自 `.local/test.env`（权限 600）；变量清单见 `compose.test.yaml` 和 [aigateway-admin/README.md](../aigateway-admin/README.md)。文件不存在时 compose 直接报错，先跑初始化或 `aigateway-admin/scripts/test-init-env.sh` 补齐。
- 测试数据在 `.local/test/data/`，目录挂成容器里的 `/data`。要从空库重新验收：先 `down`，交产品总监判断，产品总监判断不了再由产品总监找 owner 确认后再删掉这个目录（破坏性操作），再跑 `aigateway-admin/scripts/test-init-db.sh` 和 `up -d`。
- 验收账号：登录名与口令在 `aigateway-admin/.local/test.env` 里（`UAT_ADMIN_LOGIN`、`UAT_ADMIN_PASSWORD`，默认登录名 `uat-admin`）。测试工程师、产品经理登录测试环境管理员账号时，必须在启动测试环境的同一检出（工作树）的仓库根目录运行 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env`，命令只把这两个变量打印到当前终端，用它们登录 `http://127.0.0.1:8790`；各工作树的 `aigateway-admin/.local/test.env` 在初始化时各自生成、内容不同，不能跨检出读取；口令不贴聊天或提交，文档不展示口令本身。`.claude/hooks/guard.py` 只放行这条命令读取 `.local/test.env`，`cat`、`cp`、`source`、其他 `grep` 和 `Read`/`Grep`/`Glob` 读 `.local/` 与 `keys/` 仍被拦截。测试环境的管理员登录由测试工程师或产品经理完成；生产管理员登录由 owner 完成。
- 测试环境跑 `verify-app`：在仓库根设置 `AGW_ADMIN_BASE=http://127.0.0.1:8790`（按需设置 `AGW_GATEWAY_BASE=http://127.0.0.1:18081`），把按上一条明示 `grep` 命令得到的登录名与口令 export 成环境变量 `AGW_ADMIN_USER`、`AGW_ADMIN_PASSWORD`（只存在当前终端环境，不写入命令回显、证据、日志、截图或提交），再运行 `node aigateway-admin/scripts/verify-app.mjs --feature FM-xx`（或 `--plan docs/test/<议题号>-<短名>.md --ac AC-1`）。`verify-app` 只读这两个环境变量，不读取 `.local/` 文件，不改 `.claude/hooks/guard.py` 的放行范围；证据输出到 `aigateway-admin/.local/verify-app/<run-id>/`（可用 `AGW_VERIFY_OUT` 覆盖基目录），`.local/` 已被忽略、不提交进版本库；口令、Cookie、令牌不写入证据、日志或截图。
- 当前只有一套测试环境，按产品总监最新版本任务单顺序交付；只有当前没有议题处于 `UAT 中` 时才可替换（已到 `待发布` 或 `已发布` 的议题视为无人验收）。替换正在验收的环境或清空测试数据必须交产品总监判断，产品总监判断不了再由产品总监找 owner 确认。
- 测试环境交付给验收时由运维工程师固定发在 Issue 评论，包含 PR、分支、完整提交、镜像、健康检查、访问信息和上游依赖凭证是否有效；完整提交必须等于 PR 当前 head；口令只指出安全位置，不贴聊天。测试环境上游凭证为占位或不可用时，交付评论必须给出可控假上游的接入方式、请求日志位置和验收后恢复步骤。未注明上游凭证有效性，或凭证为占位、不可用时未给出可控假上游的接入方式、请求日志位置和验收后恢复步骤，不算交付信息齐全，不得推进 `UAT 中`。
- 验收网址是 `http://127.0.0.1:8790`；网关对外地址由 `GATEWAY_PUBLIC_URL=http://127.0.0.1:18081` 给出，CORS 只放行 `http://127.0.0.1:8790`。
- 起好后验活：`curl -fsS http://127.0.0.1:18081/healthz` 与 `curl -fsS http://127.0.0.1:8790/api/health` 都应返回 200，且后者 `admin_db_ready` 为 `true`。
- 构建哪个分支，就 checkout 哪个分支再跑 `scripts/build-images.sh test`。镜像里嵌的是当前 `HEAD` 的提交号；工作树有未提交改动时脚本会提示。

## 生产环境

编排在 `compose.prod.yaml`，Compose 项目名 `aigateway-prod`，容器 `aigw-prod`、`aigw-admin-prod`。镜像标签写死在编排里（`ai-gateway-passthrough:v<版本>`、`aigateway-admin:v<版本>`），由 `scripts/release.py` 同步；标签就是版本号。

- 只绑回环：网关 `127.0.0.1:8080`，管理面 `127.0.0.1:8788`。网关自身不做 TLS，对外必须放在 TLS 反向代理后面。
- 变量来自 `.local/prod.env`（权限 600）；生产数据在 `.local/prod/data/`，备份目录是其中的 `backups/`。
- 发布、打 tag、备份、回滚的完整步骤见 [release.md](release.md)。

## 单容器试跑

`compose.yaml` 只起网关一个容器，镜像 `ai-gateway-passthrough:local`，用 `GATEWAY_TOKEN`、`DEEPSEEK_API_KEY` 两个必填环境变量，虚拟 key 库可选挂 `./keys`。它用来快速验证网关镜像和 `/healthz`，不含管理面，也不是一套发布环境。

## 变量和凭证放在哪

| 文件 | 对应环境 | 谁生成 | 进版本库 |
| --- | --- | --- | --- |
| `aigateway-admin/.local/env.sh` | 本机联调 | `scripts/dev-init-env.sh` | 否 |
| `aigateway-admin/.local/test.env` | 测试环境 | `scripts/test-init-env.sh`（工作树初始化自动生成，不覆盖已有；口令含验收账号） | 否 |
| `aigateway-admin/.local/prod.env` | 生产环境 | 手工维护 | 否 |

- 三个文件都在 `.local/` 下，已被忽略，权限 600。除测试环境验收账号按「验收账号」条的明示命令读取外，内容不复制、不打印、不进提交、不进聊天。
- 已登录本机时，`git status` 不显示它们；`pre-commit` 也会拦住误提交的 `.local/`、`.env`、`*.db` 和疑似密钥。
- 变量各自的作用见 [aigateway-admin/README.md](../aigateway-admin/README.md) 的环境变量表和两个 compose 文件里的 `environment` 段。
