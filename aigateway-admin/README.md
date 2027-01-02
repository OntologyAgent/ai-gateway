# AiGateway 管理面

企业内网单实例控制台。前端 React（Vite + shadcn/ui），后端 Python（FastAPI）。
**Python 不进请求路径**：数据面是 Rust 网关，管理面只做「谁在改、改什么、要不要确认」。

改动前先读 [docs/conventions/admin-python.md](../docs/conventions/admin-python.md)、[docs/conventions/frontend.md](../docs/conventions/frontend.md)（前端）与 [docs/conventions/clean-code.md](../docs/conventions/clean-code.md)。

写入只有一条路：前端 → 管理面 `/api/change/*` → 子进程调网关二进制的 `admin apply`
（stdin 变更文档 / stdout 报告 / 退出码）。管理面从不直接写登记库，校验与落库都在 Rust 里，
和读路径共用同一批函数，所以「管理面接受的行，网关一定读得出来」。

## 目录约定

```
aigateway-admin/
├── server/              后端服务。main.py 装配路由与接口；按领域分包：
│   ├── core/            DB 连接/列探测、时间、结构常量等共享基础
│   ├── auth/            身份认证、会话、权限矩阵、账号绑定与找回密码
│   ├── onboarding/      系统邮件与模板、自助注册、统一邀请、默认开通任务、外部身份绑定、V1.6 企业 SSO
│   ├── pricing/         价格表、规则集、平台费、积分包、订阅套餐、试算与计价引擎
│   ├── chat/            对话通道（表单、预填、校验、工具、A2UI、日志）
│   ├── subscriptions/   订阅服务、成本分摊与模板
│   ├── tracking/        上游动态跟踪
│   ├── usage/           用量汇总与查询
│   ├── system/          网关代理、系统/变更路由、告警、备份与治理
│   ├── main.py          装配入口（uvicorn server.main:app）
│   ├── bootstrap_admin.py   首个管理员 CLI
│   └── pricing_migration.py 价格表迁移 CLI
├── tests/backend/       后端 unittest（scripts/test-backend.sh / npm run test:backend；
│                      scripts/coverage-backend.sh / npm run test:coverage 带覆盖率门，下限在 ../scripts/quality-gate.conf；
│                      网关 Rust 单元测试覆盖率门见 ../scripts/gateway-coverage.sh，同一份下限文件）
├── pyproject.toml       Python 依赖声明（版本区间）；dev 组是开发/校验依赖（coverage），不进运行镜像
├── uv.lock              依赖锁文件：精确版本，本机 / CI / 镜像都按它安装
├── .python-version      Python 版本（3.14.4），uv 按它准备解释器
├── src/                 前端（React + shadcn/ui）
│   ├── pages/           页面：一个路由一个文件，文件名就是页面名（组织管理 → Organizations.tsx）
│   ├── components/app/  业务组件：表单、确认框、状态条这类带业务含义的
│   ├── components/ui/   shadcn 的基础组件，不带业务
│   ├── lib/             取数与类型：一个后端主题一个文件（endpoints / changes / organizations …）
│   └── hooks/           跨页面共享的状态
├── scripts/             开发与校验脚本，进版本库
│   ├── install-hooks.sh 根目录 ../scripts/install-hooks.sh：设置 core.hooksPath=.githooks
│   ├── dev-init-env.sh  第一次用：生成本机口令文件 .local/env.sh（只生成，不覆盖已有的）
│   ├── dev-init-db.sh   重建联调用的三个库（登记库、身份库、用量库），可重复执行
│   ├── test-init-env.sh 生成测试环境配置 .local/test.env（只生成，不覆盖已有的；工作树初始化自动跑）
│   ├── test-init-db.sh  初始化测试环境数据与验收账号（可重复执行，不覆盖已有配置与数据）
│   ├── dev-gateway.sh   起 / 重启网关（127.0.0.1:18080），等 /healthz 通过才返回
│   ├── dev-admin.sh     起 / 重启管理面（127.0.0.1:8788）
│   ├── dev-stop.sh      两个都停
│   ├── dev-api.sh       管理面前台启动（npm run api 走的就是它），口令只从环境变量读
│   ├── test-backend.sh  后端 unittest（tests/backend，不依赖常驻服务）
│   ├── coverage-backend.sh 后端 unittest + 行覆盖率门（下限在 ../scripts/quality-gate.conf，不接受参数覆盖）
│   ├── run-checks.sh    逐支跑回归并汇总（47 支，含 check-sso / check-sso-email / check-ui / check-unsaved-close / check-provider-balance；其中 check-ui / check-unsaved-close 需 5177 前端开发服务）；测试账号由 login-helper.mjs 自动初始化
│   ├── check-onboarding.mjs / check-sso-email.mjs 账号入驻与 SSO 邮箱补录自包含回归：临时 uvicorn / Vite 预览 / 本机 SMTP 或假 OIDC / 临时数据库，不依赖常驻服务与外网
│   ├── check-*.mjs      回归脚本（Playwright）
│   └── seed-*.py、probe-upstream.py、m051-seed.py   造数与本机假上游
├── ../.githooks/        提交钩子：pre-commit（过程文件/密钥扫描、rustfmt、oxlint）、
│                      pre-push（后端单测 + 覆盖率门、前端纯函数单测、动了 gateway 再跑 fmt/clippy 与 Rust 单元测试 + 覆盖率门）；
│                      安装：../scripts/install-hooks.sh
├── .local/              本机运行态，不进版本库
│   ├── env.sh           口令（测试占位值）与三个库的路径
│   ├── db/              登记库、身份库、用量库、管理库（gw-admin.db：账号 / 邀请 / 会话 / 角色权限 / 认证审计 / 对话日志）
│   └── run/             日志与进程号
├── dist/                前端构建产物
└── .venv/               Python 虚拟环境（在本目录执行 uv sync 生成）
```

## 跑起来

### 本机联调（四条命令）

```bash
scripts/dev-init-env.sh     # 第一次用：生成 .local/env.sh（口令是 openssl 现生成的测试占位值；已存在就不动）
scripts/dev-init-db.sh      # 重建三个库，可重复执行
npm run build               # 前端产物
scripts/dev-gateway.sh      # 网关 → http://127.0.0.1:18080
scripts/dev-admin.sh        # 管理面 → http://127.0.0.1:8788
scripts/dev-stop.sh         # 不用了就停
```

前提：网关二进制已经编好（默认取相对管理面目录的 `../gateway/target/debug/ai-gateway-passthrough`（即仓库根下的 gateway/），位置不同用 `AGW_GATEWAY_ROOT` 指 AI-Gateway 仓库根）。
登录管理面：只有账号密码登录（不再有共享口令）。首次用本机命令初始化首个管理员：
`ADMIN_DB=.local/db/gw-admin.db ./.venv/bin/python -m server.bootstrap_admin --login-name admin`，把输出的一次性邀请链接交给本人设密；之后管理员在「账号管理」创建账号并复制一次性邀请链接。
网关管理令牌、客户端连网关用的虚拟密钥在 `.local/env.sh` 里（`GATEWAY_ADMIN_TOKEN`、`AGW_LOCAL_VIRTUAL_KEY`）；要查看由人在自己的终端 `source .local/env.sh` 之后 `echo`，别贴进聊天或提交，智能体按 AGENTS.md 与守卫不读 `.local/`。开发机带 `HTTP_PROXY` 时这几个脚本会自己设 `NO_PROXY=127.0.0.1,localhost`。

### 手工启动 / 正式部署

```bash
# 1. 网关（另一个终端，见 ../gateway）
cargo build --locked          # 产出 target/debug/ai-gateway-passthrough

# 2. 管理面
GATEWAY_BIN=/abs/path/to/ai-gateway-passthrough \
GATEWAY_BASE_URL=http://127.0.0.1:18080 GATEWAY_ADMIN_TOKEN=<网关管理令牌> \
GATEWAY_REGISTRY_SQLITE_PATH=/path/registry.db \
GATEWAY_KEYS_SQLITE_PATH=/path/keys.db \
GATEWAY_USAGE_SQLITE_PATH=/path/usage.db \
ADMIN_DB=/path/gw-admin.db \
./.venv/bin/uvicorn server.main:app --port 8788

# 3. 首次初始化首个管理员（本机执行；输出一次性邀请链接，只出现一次）
ADMIN_DB=/path/gw-admin.db ./.venv/bin/python -m server.bootstrap_admin --login-name admin
```

生产形态是一个进程同时服务 `dist/` 与 `/api`：先 `npm run build`，再按上面启动。
Python 依赖声明在 `pyproject.toml`，精确版本锁在 `uv.lock`：本机、CI、镜像都按锁文件安装，装出来的版本一致。身份认证使用 `argon2-cffi>=23.1` 做 Argon2id 密码哈希；系统邮件授权码加密使用固定版本 `cryptography==51.0.1`。
`server.bootstrap_admin` 也支持 `--password-stdin` 从标准输入读一行密码直接激活账号；不传则只输出邀请链接。账号已存在时只返回现状、不重置密码。

前台起管理面也可以 `npm run api`（走 `scripts/dev-api.sh`）：它**只从环境变量读网关管理令牌**，缺 `GATEWAY_ADMIN_TOKEN`
就报错退出，脚本里没有任何默认口令；三个库与管理库的路径默认取本仓库的 `.local/db/`（管理库 `ADMIN_DB` 默认 `.local/db/gw-admin.db`）。

环境变量：

| 变量 | 作用 |
|---|---|
| `ADMIN_DB` | 管理库路径（账号 / 邀请 / 服务端会话 / 认证审计，管理面独占，网关不读）；未配置时账号功能 503 失败关闭。本地脚本默认 `.local/db/gw-admin.db`，生产必须显式指定 |
| `SESSION_IDLE_TTL_SECONDS` | 空闲超时，默认 1800 秒（30 分钟）；任意受保护请求会刷新活跃时间 |
| `SESSION_MAX_TTL_SECONDS` | 单次登录最长有效期，默认 43200 秒（12 小时）；到点必须重新登录，活动不延长它 |
| `MAX_SESSIONS_PER_ACCOUNT` | 单账号有效会话上限，默认 `1`；新登录挤掉最久未用的旧会话（可调大） |
| `INVITE_TTL_SECONDS` | 一次性邀请有效期，默认 604800 秒（7 天） |
| `PASSWORD_MIN_LENGTH` / `PASSWORD_MAX_LENGTH` | 密码长度约束，默认 12 / 128 个字符（下限最低 8、上限最高 256）；不强制字符类别、不接外部泄露库 |
| `LOGIN_FAIL_WINDOW_SECONDS` / `LOGIN_FAIL_LIMIT` / `LOGIN_LOCK_SECONDS` | 登录失败限流窗口 / 阈值 / 封禁时长，默认 60 秒 / 10 次 / 300 秒；按来源 IP 与「IP + 账号」双维度计数 |
| `ADMIN_COOKIE_SECURE` | 置 1 时 cookie 带 Secure（走 https 时才开） |
| `ADMIN_MAIL_SECRET_KEY` | V1.5 系统邮件 SMTP 授权码加密主密钥，至少 32 个字符；服务端用 HKDF-SHA256 派生 Fernet 密钥。只走环境变量，不落库、不进日志、不提交仓库；缺失/过短/变更时的表现见「账号入驻与系统邮件（V1.5）」 |
| `ADMIN_MAIL_WORKER_DISABLED` | 置 `1` 时关闭后台邮件投递 worker（排障/测试用）；默认启动，单轮询 5 秒、单次 SMTP 超时 10 秒、失败最多重试 5 次，进程重启后无待发内容按稳定错误码失败关闭 |
| `GATEWAY_BASE_URL` / `GATEWAY_ADMIN_TOKEN` | 网关地址与独立管理令牌，浏览器不持有 |
| `GATEWAY_PUBLIC_URL` | 签发密钥后明文卡上给用户复制的网关地址（客户端 Base URL）；不配时退回 `GATEWAY_BASE_URL`。管理面在容器内常把 `GATEWAY_BASE_URL` 配成内网主机名，这时要单独配一个用户机器能访问的地址 |
| 网关侧 `GATEWAY_CORS_ORIGINS` | Playground 由浏览器直连网关 `/v1/*`（不经管理面），网关必须把管理面来源加入白名单（如 `http://127.0.0.1:8788`），否则页面提示检查 CORS 配置 |
| `GATEWAY_BIN` | `ai-gateway-passthrough` 路径；不配则 apply 直接 503 |
| `GATEWAY_REGISTRY_SQLITE_PATH` | 登记库（只读查询 + 交给二进制写） |
| `GATEWAY_KEYS_SQLITE_PATH` / `GATEWAY_USAGE_SQLITE_PATH` | 身份库（密钥库）、用量库，管理面都只读查询；改组织、主体与密钥的变更另把身份库交给二进制写入（`--keys`） |
| `CHANGE_PLAN_TTL_SECONDS` | 变更计划有效期，默认 600 秒 |
| `CHAT_LLM_BASE_URL` / `CHAT_LLM_MODEL` | 对话通道的模型地址与名称，默认 `https://api.deepseek.com` / `deepseek-flash`；换模型只改这两个 |
| `CHAT_LLM_API_KEY` | 对话通道的模型密钥；不填则取 `DEEPSEEK_API_KEY`。只在服务端用，不下发浏览器 |
| `CHAT_CONVERSATION_TTL_SECONDS` | 对话会话有效期，默认 7200 秒、最小 60 秒；内存会话按最近活动时间、内存已清时按对话日志最后轮次时间判定，过期后不还原旧消息，改按新会话编号与空上下文继续并提示重置 |
| `TRACKING_ENABLED` | 上游动态跟踪每日任务开关，默认关闭（`1` / `true` / `yes` / `on` 开启）；手动触发不受开关限制 |
| `TRACKING_DAILY_AT` | 每日运行时刻（`HH:MM`，默认 `03:30`）；时区复用统计时区设置 `usage.day_offset`，未配置按东八区（+08:00） |
| `TRACKING_ALLOW_LOOPBACK` | 置 1 时显式允许抓取回环地址（仅测试 / 本地假官网用），默认关闭 |
| `SUBSCRIPTION_LIFECYCLE_ENABLED` | 订阅生命周期每日检查开关，默认关闭（`1` / `true` / `yes` / `on` 开启）；手动触发不受开关限制；生产编排已开启 |
| `SUBSCRIPTION_LIFECYCLE_DAILY_AT` | 订阅每日检查时刻（`HH:MM`，默认 `04:15`）；时区复用统计时区设置 `usage.day_offset` |
| `SUBSCRIPTION_RENEW_BEFORE_HOURS` | 自动续费提前检查窗口（小时，默认 `24`，允许 0–720）；结束日期进入窗口或已过期时检查上游套餐 |

### 容器镜像

镜像里是 FastAPI 同源托管 `dist/` 与 `/api`；写路径（`/api/change/*`）靠镜像内的网关二进制落库，
所以镜像必须带一个 **Linux 版** 的 `ai-gateway-passthrough`。

```bash
bash scripts/build-image.sh          # 默认 aigateway-admin:dev，可用 AGW_ADMIN_IMAGE 改
AGW_BUILD_PROXY=1 bash scripts/build-image.sh   # 构建走代理时加：清空 NO_PROXY，沿用 Docker 注入的 HTTP_PROXY/HTTPS_PROXY
```

脚本按网关仓库当前源码建 `ai-gateway-passthrough:local`（有 Docker 层缓存，重跑很快），再从镜像里取出
Linux 二进制放进构建上下文；取不到、或取到的不是 ELF（比如误用本机 macOS 编的）就直接失败，
不产出「只能读不能改」的镜像。已有 Linux 二进制时用 `AGW_GATEWAY_BIN` 直接指定。

```bash
docker run --rm -p 127.0.0.1:8788:8788 \
  -e GATEWAY_ADMIN_TOKEN -e AGW_KEK \
  -e ADMIN_DB=/data/gw-admin.db \
  -e GATEWAY_BASE_URL=http://host.docker.internal:8080 \
  -e GATEWAY_REGISTRY_SQLITE_PATH=/data/gw-reg.db \
  -e GATEWAY_KEYS_SQLITE_PATH=/data/gw-keys.db \
  -e GATEWAY_USAGE_SQLITE_PATH=/data/gw-usage.db \
  -v /path/to/db:/data \
  aigateway-admin:dev
```

- 首次使用（或换新管理库）先在本机用 `server.bootstrap_admin --db /path/to/db/gw-admin.db --login-name admin` 初始化首个管理员，未初始化时账号登录不可用。
- 只挂读：`-v /path/to/db:/data:ro`，这时预览可用、应用落库会被拒；要让变更真正落库，目录得可写。
- 容器要访问网关：网关监听 `0.0.0.0`（或用 `--network host`），否则 `host.docker.internal` 到不了只监听回环的网关。
- 开发机带 `HTTP_PROXY` 时 Docker Desktop 会把代理注进容器（`HTTP_PROXY=http://host.docker.internal:…`），
  而它的 `NO_PROXY` 一般只有 localhost：管理面把 `host.docker.internal` 当本机回环，访问网关时直接绕开代理，
  不用额外配 `NO_PROXY`；纯容器里手工 curl 才需要自己加。
- 镜像自带 `HEALTHCHECK`（`GET /api/health`，不依赖令牌与库），以 uid 10001 非 root 运行。
- 网关管理令牌只走环境变量，不进镜像、不落文件。

## 接口

认证与会话：`POST /api/auth/login`（只接受 `{username,password}`；共享口令登录已移除）、`POST /api/auth/logout`、`GET /api/auth/session`、`POST /api/auth/reauth`（敏感操作二次验证：核对当前密码换一次性凭证，绑定账号 + 会话 + 变更计划，300 秒失效，独立限流；需登录，属于 self）；登录与会话响应带 `account.role` 与 `permissions`（`role / role_label / actions / scope / audit_filter`）；
邀请：`POST /api/auth/invite/info`、`POST /api/auth/invite/accept`（邀请链接用 `#token=` 片段，令牌可经 POST 提交，不进访问日志）；
账号管理：`GET/POST /api/auth/accounts`、`POST /api/auth/accounts/{id}/disable|enable|invite|reset-password|role`（重置必须提交管理员自己的当前密码再认证，重置后强制下次改密并撤销目标全部会话；内部账号创建时可带 `role`，不传默认 `internal_readonly`；`/role` 只接受 V1.0 四个可分配内部角色，改角色撤销目标全部会话并记 `role_changed` 审计；停用或降级最后启用的平台超管返回 409 `last_platform_admin`）；
权限对照：`GET /api/auth/permissions`（只读 8 角色 × 34 动作矩阵，需 `account.read`）；
改密与会话：`POST /api/auth/password/change`、`GET /api/auth/sessions`、`DELETE /api/auth/sessions/{session_id}`、`POST /api/auth/sessions/revoke-others`；
审计：`GET /api/auth/events`（仅完整审计权限角色可读，部分审计角色返回 403 `partial_audit`）；健康：`GET /api/health` 含 `admin_db_ready` / `session_idle_ttl_seconds` / `session_max_ttl_seconds` / `max_sessions_per_account`。

权限守卫：所有 `/api/*` 在中间件按「角色权限矩阵」（8 角色 × 34 动作，唯一真值来源是 `server/auth/permissions.py` 的 `MATRIX_ZH` / `ACTION_ROWS`，单测逐格守住）做默认拒绝校验；未登记动作的 `/api/*` 路由一律 403 `unregistered_route`；`/api/change/plan` 与 `/api/change/apply` 把变更文档里的每个 op 逐条映射动作，混合文档只要有一项越权就整份拒绝，未知 op 返回 403 `unknown_op`；`/api/changes` 按 `audit.read` 的类别过滤（运维只看配置 / 重载，成本管理员只看价格 / 配额）；外部账号默认无全局角色，业务接口默认 403，只保留本人安全操作与基于组织成员关系的绑定范围动作。

读：`GET /api/changes`（每条含分类 `category`、来源 `source`（`admin_changes` / `admin_auth_events`）、数据范围 `scope`（null = 未知）、关键字段改前改后 `changes`、结果摘要 `detail`；可选 `category=config|key|quota|price|permission|reload` 过滤，未知分类 422；完整审计角色看到登记库变更 + 管理库账号与权限审计合并行，运维 / 成本管理员仍只看到各自类别）、`GET /api/gateway/status`、`/api/gateway/version`（版本、构建提交号、启动时刻、运行时长）、
`/api/gateway/schema`（两个库的结构是否齐全、缺什么、现在能不能写）、
`/api/gateway/config`（网关读取的环境变量，只报是否已配置，永不带值）、
`/api/gateway/routes`（网关已加载的选路表，可按 model 只取一组）、
`/api/gateway/circuits`（网关内存里的熔断器只读快照：状态、计数、打开 / 冷却时间、最近失败时刻；只读，不创建也不改熔断器）、
网关管理令牌错误统一映射为 503 `gateway_auth_failed`（不向浏览器透传网关 401）；管理面会话失效仍为 401 `unauthenticated`。
`/api/usage/events`（按时间/组织/项目/密钥/模型/状态码筛选用量事件，有界分页）、`/api/usage/facets`（筛选项，读日汇总）、
`/api/usage/summary`（统计时区日窗口摘要：total / failed / rejected / 令牌 / by_status / by_endpoint / `timezone_offset_minutes` / `timezone_label`；`window_days` 或兼容 `window_hours`）、
`/api/usage/summary/window`（近 `hours` 小时滚动窗口汇总：读 `usage_events` 明细、按 UTC 计算不受统计时区零点影响，返回 `sampled_at` / `hours` / `total` / `failed`（5xx）/ `rejected`（401/429）/ `by_status`；默认 24 小时、`hours` >0 且 ≤8784；需 `usage.summary.read`）、
`/api/usage/aggregate`（多维交叉聚合：`group_by` 可逗号分隔 `org` / `team` / `project` / `application` / `user` / `agent` / `key` / `model` / `provider` / `day`，支持 `from_day`/`to_day`/`window_days`、过滤、`limit`、`total_groups`/`truncated`、时区字段）、`/api/usage/spend`（按单一维度估算花费 Top 榜，返回未计价令牌数）、
`/api/system/usage-timezone`（统计时区配置与日汇总实况：当前偏移、已生成偏移、`rebuild_required`）、
`/api/system/usage-health`（用量通道健康与容量：网关队列容量 / 排队 / 丢弃 / 缺失模型 / 归属丢弃、SQLite 写库次数 / 失败 / 最近与最大耗时；网关不可达或未配置令牌时仍 200 并在 `gateway` 字段带降级原因，同时返回本地用量库大小、最近重建时间与已生成时区）、
`/api/system/backups`（数据库备份：目录是否可读、最近 20 份备份的清单 / 大小 / 校验状态与位置）、
`/api/endpoints`、`/api/providers`、`/api/keys`（脱敏前缀、归属、细分状态、创建与到期时间、近况；没有明文，也没有哈希）、`/api/keys/{id}`（密钥详情：状态、归属、备注、可用模型、别名、近况与活动时间线）、`/api/organizations`（组织及名下的成员数、密钥数；有成本中心列时带 `cost_center`）、`/api/organizations/{id}`（详情：成员、团队、项目、密钥与活动时间线）、
`/api/users` / `/api/teams` / `/api/projects` / `/api/agents`（身份模型实体列表与详情，含成员关系、名下密钥、活动时间线与本月估算花费）、
`/api/dictionary`（归属字典：应用 / 工具两类条目、名称、启用状态与默认密钥引用数；可按 `kind` 过滤；身份库缺字典表时 503 `dictionary_not_ready`；需 `identity.read`）、
`/api/prices`（价格表：读管理库 ADMIN_DB v5 的 `model_prices`，各价格条目的版本、服务商、模型、协议面、原币 USD/CNY、输入 / 输出 / 缓存读 / 缓存写单价（整数 1e-6 原币 / 百万 token）、生效期与状态；管理库缺表或旧登记库数据尚未迁入时 503 `prices_not_ready`；需 `config.read`）、
`GET /api/pricing/aliases`（模型别名列表：`alias` / `actual_model` / `price_model` / `enabled` / `note` / `updated_at`，可按 `alias` 过滤、`limit` 1–500；缺表 503 `model_aliases_not_ready`；需 `config.read`）、
`GET /api/pricing/endpoint-bindings`（接入点绑价列表：`endpoint_id` / `price_id` / `note` / `updated_at`，补全接入点（含 `providers.name`）、`stale` 与价格条目最新版本摘要，`registry_available` 标记登记库是否可读；可按 `endpoint_id` 过滤、`limit` 1–500；缺表 503 `endpoint_bindings_not_ready`；需 `config.read`）、
`POST /api/pricing/simulate`（只读试算：按统一判价入口在事件时间选基础价与规则（先接入点绑价，再查启用的模型别名换算实际模型 / 计价模型，再按服务商 + 模型 + 协议面、服务商 + 模型、模型兜底的优先级匹配生效版本；`base_price_id` 显式指定时绕过别名与绑价），接受内联规则或 `rule_id`/`rule_version`；返回逐项费用 `lines`、积分明细 `credits`、命中标签 `price_tags`、解释记录 `trace` 与判价轨迹 `lookup`（`criterion` / `alias_applied` / `actual_model` / `price_model` / `bound_price_id` / `binding_miss`）；缺失价格返回 `status=unpriced` 且 `total_micros=null`，坏规则/坏 CEL 422 `pricing_config_invalid`；不写库不写审计；需 `config.read`）、
`GET /api/pricing/rules`（规则集列表：管理库 `price_rules` 全部版本行，按 id 升序、version 倒序，带状态 active/scheduled/expired、`provider_name` 与解析后的 `rule_json`；可按 `id` / `model` / `provider_id` 过滤，`limit` 1–500；缺表或坏 JSON 503 `price_rules_not_ready`；需 `config.read`）、
`GET /api/pricing/rules/{id}`（规则详情：缺省当前生效版本，没有生效版本回退最新版本；可带 `?version=N`；不存在 404 `price_rule_not_found`；`version<1` 422 `invalid_version`；需 `config.read`）、
`GET /api/pricing/rules/{id}/versions`（规则版本历史：version 倒序带状态；不存在 404 `price_rule_not_found`；需 `config.read`）、
`/api/changes`、`/api/system/config`

上游余额与额度（V1.6.2 / V1.6.3，均需 `provider_balance.read`，响应 `Cache-Control: no-store`）：`POST /api/providers/{provider_id}/balance`（单查，可选 `{"refresh": false}`；真实上游成功 / 失败写快照并返回 `history_recorded`）、`POST /api/providers/balances/query`（批量：省略 `provider_ids` 查全部，最多 100 项、重复去重保序、并发 4，逐项结果与 `summary` 计数，部分失败整体 200）、`GET /api/providers/{provider_id}/balance/history`（`range=7d|30d|90d` 默认 `30d`，`limit` 1–500 默认 200；倒序快照与按币种余额 / 按额度池使用率趋势）、`GET /api/providers/balances/latest`（最新快照摘要，只读管理库与模板目录，不调用网关、不请求上游、不写快照）。详见「上游余额与额度查询（V1.6.2）」。

对话：`POST /api/chat`（SSE：text.delta / a2ui / tool.call / tool.result / error / done；每轮首帧是空文本的 text.delta 并带 `conversation_id`；`done` 带真实 `truncated` 与 `reset`，过期编号会新建会话编号；需 `chat.use`）、`GET /api/chat/info`（模型名、是否已配置、按当前角色裁剪后的工具清单与 `history_limit`；需 `chat.use`）、`GET /api/chat/conversation/{id}`（取回文字历史与 `truncated`，内存没有时从对话日志还原并带 `from_log`，有效期已过返回空 `messages` 与 `reset: true` 且不写内存；需 `chat.use`）、`GET /api/chat/logs`（每轮对话日志：`conversation_id` / `account_id` / `limit` 过滤，返回 `{turns, redacted: true}`；非平台超管只能查本人、越权 403；需 `chat.use`）

写：`POST /api/change/plan`（dry-run，回 diff、影响面 `impact`、一次性 `change_token` 与 `reauth: {required, ops, ttl_seconds}`；影响面算不出来时 `impact.available=false`，界面不给确认；带到期时间的签发与 `key.set_expiry`（轮换改旧 key 到期），在网关启动时没认得到期列的情况下直接回 422，`expiry_column_not_seen_by_gateway`）、
`POST /api/change/apply`（凭 token 落库，成功即触发网关重载并如实上报结果；`setting.upsert` 改统计时区 `usage.day_offset`，权限 `config.write`，需要重载后重算；签发成功时响应顶层带一次 `secret`，放在 `report` 外面，前端不经确认框的状态直接交给明文卡；含敏感操作的计划必须带请求头 `X-Reauth-Token`，缺失 403 `reauth_required`，凭证无效 / 过期 / 不匹配 / 已用分别 403 `reauth_invalid` / `reauth_expired` / `reauth_scope_mismatch` / `reauth_consumed`）、
`POST /api/endpoints/{id}/probe`（连通性测试：网关侧发一个最小请求，只回答能不能到达，不写熔断状态）、
`POST /api/system/backups`（立即备份：调网关二进制 `admin backup`，权限 `ops.run`，按平台超管授权；恢复走停机窗口 CLI，不在网页热恢复）、
`POST /api/gateway/reload`（成功或失败都会记一行「重载」审计，失败原因写入 `detail`；网关管理令牌错误记为「网关管理令牌错误（管理面与网关不一致）」；拿令牌直接调网关的重载不会留痕）

退出码映射：0 → 200，2 校验失败 → 422，3 `change_id` 冲突 → 409，其他 → 500。
重载失败不影响「已落库」的事实：响应里 `reload.ok = false`，前端显示「已落库、未重载」。

## 账号入驻与系统邮件（V1.5）

### 功能范围与 V1.5 / V1.6 边界

V1.5 交付：

- **系统邮件服务**：平台超管在 `/onboarding`「邮件服务」配置统一 SMTP（主机、端口、`ssl` / `starttls` / `none`、账号与授权码、发件人、回复地址、站点名称、`public_base_url`、支持邮箱），支持测试发送与投递记录；SMTP 授权码只在服务端加密保存，接口不回显，只会报「授权码已配置 / 未配置」。
- **邀请模板**：账号 / 组织 / 团队三类邀请模板（主题、HTML / 纯文本正文），变量走白名单，支持预览、测试发送、保存新版本、恢复默认与版本记录。
- **自助注册**：平台超管配置域名白名单与默认开通策略后，登录页出现「申请注册」；白名单邮箱提交后收到一次性验证邮件，打开 `/register/verify#token=...` 设置密码与显示名称；白名单外与已有账号返回统一受理提示、不泄露账号是否存在；关闭开关后入口隐藏且公开接口仍统一提示。
- **默认开通**：新注册账号默认全局角色为 `internal_member`（最小权限、按组织 / 团队绑定范围裁剪）；默认开通任务把默认组织 / 组织角色、默认团队 / 团队角色、可选默认项目与默认模型列表通过既有网关 `admin apply` 写入身份库（`org.member.upsert`、`team.member.upsert`、`team.upsert`、`project.upsert`，身份库结构不变）；引用失效、默认模型为空或不存在时禁止开启注册。
- **统一邀请与生命周期**：账号、组织、团队邀请共用 `admin_invitations` 与一次性令牌；支持创建、重发（旧链接立即失效）、撤销、单次消费、过期拒绝与幂等接受；已有账号接受只补成员关系、不重置密码或全局角色，新账号接受则建号并设密；接受成功同时处理管理库与身份库，开通失败时保留已接受状态并提供管理员重试。
- **授权边界**：平台超管可管理全平台；`org_admin` 仅能在绑定组织内创建 / 重发 / 撤销组织邀请；`org_admin`、`org_member`、`internal_member` 的 `team.invite` 仅限绑定范围且要求目标团队管理员关系；团队管理员不能借团队邀请越权新增组织成员；跨组织 / 跨团队返回 `403 out_of_scope` 或界面明确拒绝。
- **失败降级**：发信失败不影响账号与邀请创建，邀请列表与投递记录显示脱敏失败原因，页面保留一次性链接复制入口；恢复 SMTP 后可重试投递。开通任务失败保留账号 / 已接受邀请，管理员可重试，幂等 upsert 不会重复成员关系。
- **审计与零明文**：注册、验证、默认开通、邀请创建 / 重发 / 撤销 / 接受、邮件配置 / 模板 / 策略变更、投递重试与开通重试均写审计；审计、日志、接口响应、列表与数据库中不出现明文密码、一次性令牌、SMTP 授权码或 `ADMIN_MAIL_SECRET_KEY`。

**V1.5 不宣称单点登录已上线（V1.6 边界）**：V1.5 只交付账号独立邮箱与外部身份绑定表 `admin_account_identities` 的底座，以及权限矩阵里预留的 `sso.write` 动作；钉钉、飞书、Microsoft Entra、其他 OIDC / SAML 提供商、SSO 域名白名单与默认开通复用、绑定 / 解绑管理与 SSO 审计属于 V1.6。V1.6 复用同一套账号、组织 / 团队、默认开通策略与统一邀请规则，不另建账号体系；本地密码登录始终可用。邮件通道首期只做 SMTP，不含 Resend 等第三方通道。

### `ADMIN_MAIL_SECRET_KEY` 与凭据保护

```bash
# 生成示例：输出只留在当前终端/密钥管理设施，不写入仓库、README 或数据库
export ADMIN_MAIL_SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
```

- 主密钥至少 32 个字符；服务端用 HKDF-SHA256（固定 salt / info）派生 Fernet 密钥，每次加密使用随机 IV；数据库只保存密文（`admin_mail_settings.password_ciphertext`）。
- 缺失或过短时保存 / 启用 / 测试发送返回稳定错误码 `mail_secret_key_unavailable`（过短也按不可用失败关闭），不会回退明文、不会自动生成密钥。
- 密钥变更导致旧授权码无法解密时返回 `mail_secret_unreadable`；换回正确密钥恢复，或在旧密钥仍可用时先清空 / 用新密钥重新保存授权码，再切换环境变量。V1.5 不实现多密钥自动轮换。
- 密钥与授权码不进入数据库、日志、审计、API 响应或测试输出；测试只在临时进程环境里注入随机值并断言零命中。

### 管理库 schema v11 迁移、备份与回滚

- 启动时 `AuthStore.initialize()` 自动从 v10 升到 v11（单事务，幂等）：给 `admin_accounts` 补 `email` / `email_verified_at`；重建 `admin_invitations` 为统一邀请表（保留旧行，`account_id` 可空，旧邀请迁移为 `target_type='account'`，校验行数与 `token_hash` 唯一 / 非空）；新建 `admin_registration_requests`、`admin_mail_settings`、`admin_mail_templates`、`admin_mail_template_versions`、`admin_mail_deliveries`、`admin_onboarding_policy`、`admin_onboarding_jobs`、`admin_account_identities`。身份库 `KEYS_DB` 结构不变。
- **迁移前必须备份 `ADMIN_DB`**（例如停掉管理面后用 `sqlite3 ... ".backup ..."` 或既有 `admin backup --admin` 流程），并确认有可恢复副本；迁移失败会回滚事务并阻止启动，不会留下半套表。
- **回滚**：V1.5 不提供自动降级脚本，也不把新表数据回写成旧结构；回滚代码前停服务、恢复迁移前备份，再启动旧版本。迁移完成后新增的账号邮箱、邀请、投递与策略数据随备份一起回退，需自行评估。
- 首次部署或升级后可用 `GET /api/health`（`admin_db_ready`）与系统 schema 接口确认管理库可读；邮件 worker 随应用启动，若用 `ADMIN_MAIL_WORKER_DISABLED=1` 关闭，投递会停在 `pending`，恢复前不要清理投递记录。

**旧 `notification_channels` 兼容**：V1.5 不迁移、不删除旧告警通知渠道。找回密码仍按「系统邮件就绪则优先入队系统邮件 → 否则使用旧的启用邮件通知渠道 → 都没有则由管理员在账号页生成一次性重置链接人工转发」的顺序降级；告警投递继续走旧 `notification_channels` / `alert_deliveries`。旧渠道中的邮件配置不会被自动复制到系统邮件设置。

### 新接口与页面

- 公开：`GET /api/auth/register/info`、`POST /api/auth/register`、`POST /api/auth/register/verify/info`、`POST /api/auth/register/verify/accept`；统一邀请 `POST /api/auth/invite/info`、`POST /api/auth/invite/accept`。
- 平台超管（`onboarding.write`）：`GET/PUT /api/onboarding/mail`、`POST /api/onboarding/mail/test`、`GET /api/onboarding/mail/templates`、`PUT /api/onboarding/mail/templates/{template_key}`、`POST /api/onboarding/mail/templates/{template_key}/preview|reset|test`、`GET/PUT /api/onboarding/policy`、`GET /api/onboarding/deliveries`、`POST /api/onboarding/deliveries/{delivery_id}/retry`、`POST /api/onboarding/jobs/{job_id}/retry`。
- 邀请：`GET/POST /api/organizations/{org_id}/invitations`、`POST /api/organizations/{org_id}/invitations/{invitation_id}/resend|revoke`（`org.invite`）；`GET/POST /api/teams/{team_id}/invitations`、`POST /api/teams/{team_id}/invitations/{invitation_id}/resend|revoke`（`team.invite` + 团队管理员范围）；账号邀请沿用 `POST /api/auth/accounts` / `.../invite` 与 `GET /api/auth/accounts/{id}/invitations`。
- 账号邮箱：`PUT /api/auth/accounts/{id}/email`（`account.write` + 二次验证动作 `account.email`）。
- 页面：`/onboarding`（邮件服务 / 邀请模板 / 自助注册与默认开通 / 投递记录，需 `onboarding.write`）；登录页「申请注册」；`/register`、`/register/verify`、`/accept-invite`；组织详情「邀请成员」与「邀请记录」、团队详情「邀请成员」与邀请记录、用户详情账号邮箱与邀请入口。

权限矩阵口径为 **8 角色 × 34 动作**：新增动作 `onboarding.write`、`org.invite`、`team.invite`、`sso.write`、`provider_balance.read`；角色为 `platform_admin`、`ops`、`cost_admin`、`internal_readonly`、`internal_member`、`org_admin`、`org_member`、`machine`。`internal_member` 是默认注册角色，只拿到绑定范围读取动作与 `team.invite`，不能看入驻配置、账号、审计、全量配置或使用对话；`org_admin` / `org_member` 的绑定范围由启用的组织成员关系（及团队关系）决定，关系缺失时失败关闭。

### 故障处理

| 现象 | 处理 |
|---|---|
| 保存 / 启用 / 测试发送返回 `mail_secret_key_unavailable` | 检查运行进程是否注入 `ADMIN_MAIL_SECRET_KEY` 且长度 ≥ 32；确认没有在日志里打印其值，重新保存 / 测试。 |
| 返回 `mail_secret_unreadable` | 当前密钥与加密授权码时使用的密钥不一致；换回旧密钥，或在旧密钥仍可用时重新保存 SMTP 授权码再切新密钥。 |
| 投递记录 `failed` / 页面显示「投递失败」 | 查看脱敏 `last_error`（如 `smtp_connect_failed`）与尝试次数；修复 SMTP 后点击「重试投递」或重发邀请；邀请仍有效，可复制一次性链接人工发送。 |
| 开通任务 `failed` / 注册或邀请页面提示默认开通失败 | 检查身份库与网关 `GATEWAY_BIN admin apply`；修复后由平台超管调用 `POST /api/onboarding/jobs/{job_id}/retry`（当前界面不提供任务重试按钮）；幂等 upsert 不会产生重复成员关系。 |
| 默认策略无法开启自助注册 | 检查默认组织 / 团队 / 项目是否启用且层级匹配、默认模型列表是否非空且存在于登记库、域名白名单格式是否合法；按接口返回的字段错误修正后重试。 |
| 旧通知渠道邮件与系统邮件并存 | 找回密码优先用已就绪的系统邮件，告警仍走旧渠道；两者不会自动同步，需分别维护。 |

## 企业单点登录（V1.6）

### 功能范围与安全边界

V1.6 交付：

- **SSO 适配框架**：统一提供商注册表与适配器协议，内置钉钉（`dingtalk`）、飞书（`feishu`）、Microsoft Entra（`entra`），并支持通过 `SSO_OIDC_PROVIDERS` 配置通用 OIDC 提供商；SAML 保留扩展接口，本期不内置 SAML 提供商。
- **一次性登录事务**：`state` / `nonce` / PKCE verifier 短期保存（默认 300 秒），数据库只存 `state` 的 SHA-256 哈希，不存明文 state；回调原子消费，重放、过期、错配全部失败关闭并写审计。
- **首次登录准入**：按顺序判定「已绑定外部身份 → 有效未消费邀请 → 已有本地账号按已验证邮箱合并（`path=merge`）→ 域名白名单默认开通 → 拒绝」。提供商返回已验证邮箱且命中已有本地账号时自动合并（`merge_method=email`、`email_source=provider`，保留本地密码与成员关系）；已有账号停用返回 403 `sso_account_disabled`，同提供商已绑定或并发冲突返回 409 `sso_account_link_conflict`，均失败关闭。邀请与默认开通复用 V1.5 状态机、默认策略与 `admin: apply` 幂等任务。
- **未验证邮箱补录（M17.22）**：未绑定身份且提供商未返回已验证邮箱时不拒绝也不开户，返回 `path=email_verify` 并在 HttpOnly、SameSite=Lax、`Path=/api/auth/sso/email` 的 `agw_sso_email` Cookie 写入不透明 ticket，回调重定向到 `/sso/email`；用户在页面提交邮箱后发送一次性验证邮件（内置 `registration_verify` 模板、`purpose=sso_email_verify`，链接 `/sso/email#token=`），验证成功后以 `email_source=user_verified` 继续邀请 / 合并 / 域名白名单开通。ticket 与 token 只存哈希（schema v15 表 `admin_sso_email_requests`），各 600 秒有效、单次消费，每请求最多 5 次发送（重发使旧链接失效），邮箱维度 10 次 / 600 秒限流；发信失败返回 503 `sso_email_delivery_unavailable` 且不返回链接或令牌。已绑定身份即使提供商未返回邮箱仍直接登录。
- **绑定与防锁死**：登录后在 `/security` 查看、绑定、解绑自己的外部身份；管理员在账号详情查看绑定（`account.read`）并按 `sso.write` 解绑。账号必须保留至少一种登录方式，解绑最后一个外部身份或唯一登录方式返回 409 `last_login_method`。
- **本地密码兼容**：本地密码登录、忘记密码、邀请与注册流程保持可用；通过邀请或白名单开通的无本地密码 SSO 账号也能建立会话，但管理员重置密码前只能通过已绑定外部身份登录。
- **零泄露**：提供商凭据只从环境变量读取；access token、refresh token、授权码、client secret、PKCE verifier 与原始响应不写入数据库、日志、审计、接口响应或前端存储。
- **审计事件**：`identity_bind`、`identity_unbind`、`sso_login_success`、`sso_login_denied`、`sso_provider_error`，与既有审计同库同脱敏规则；detail 只含 provider、subject 摘要、account_id、path / reason / 稳定错误码。

### 环境变量与回调地址

所有凭据只走运行环境，不写入仓库、README、管理库或接口响应：

| 变量 | 说明 |
|---|---|
| `SSO_PUBLIC_BASE_URL` | 管理面对外访问的 http/https 绝对地址（例如 `https://admin.example.com`），用于拼接回调地址；未配置时回退读取 V1.5 系统邮件设置里的 `public_base_url`；两者都缺失时返回稳定错误 `sso_public_url_missing`，不会用请求 Host 拼接 |
| `SSO_DINGTALK_CLIENT_ID` / `SSO_DINGTALK_CLIENT_SECRET` | 钉钉应用凭据；可选覆盖 `SSO_DINGTALK_AUTHORIZE_URL`、`SSO_DINGTALK_TOKEN_URL`、`SSO_DINGTALK_USERINFO_URL` |
| `SSO_FEISHU_APP_ID` / `SSO_FEISHU_APP_SECRET` | 飞书应用凭据；可选覆盖 `SSO_FEISHU_AUTHORIZE_URL`、`SSO_FEISHU_TOKEN_URL`、`SSO_FEISHU_USERINFO_URL` |
| `SSO_ENTRA_TENANT_ID` / `SSO_ENTRA_CLIENT_ID` / `SSO_ENTRA_CLIENT_SECRET` | Microsoft Entra 租户与应用凭据；可选覆盖 `SSO_ENTRA_AUTHORIZE_URL`、`SSO_ENTRA_TOKEN_URL`、`SSO_ENTRA_JWKS_URI` |
| `SSO_OIDC_PROVIDERS` | JSON 数组；每项含 `provider_id`、`display_name`、`issuer`、`authorization_endpoint`、`token_endpoint`、`jwks_uri`、`client_id`、`client_secret`，可选 `scopes`、`email_claim`、`email_verified_claim`、`icon`（仅从 ID Token 读取邮箱，不调用 userinfo 端点） |

各提供商控制台登记的回调地址固定为：

```
{SSO_PUBLIC_BASE_URL}/api/auth/sso/{provider_id}/callback
```

例如钉钉为 `https://admin.example.com/api/auth/sso/dingtalk/callback`，通用 OIDC 使用 `SSO_OIDC_PROVIDERS` 中配置的 `provider_id`。回调成功固定跳转：登录回 `/`，绑定回 `/security`；不接受客户端传入的任意 `return_to`。失败回跳只带稳定 `sso_error` 码，不回显提供商原始错误。

### 路由与页面

- 公开：`GET /api/auth/sso/providers`（只返回已配置提供商的 id / 显示名 / 图标）、`GET /api/auth/sso/{provider}/start`、`GET /api/auth/sso/{provider}/callback`、`POST /api/auth/sso/email/info`、`POST /api/auth/sso/email/start`、`POST /api/auth/sso/email/verify`（均只凭 HttpOnly `agw_sso_email` Cookie 关联待验证请求）。
- 已登录自助：`GET /api/auth/sso/identities`、`POST /api/auth/sso/bind/{provider}/start`、`DELETE /api/auth/sso/identities/{provider}`。
- 管理员：`GET /api/auth/accounts/{account_id}/identities`（`account.read`）、`DELETE /api/auth/accounts/{account_id}/identities/{provider}`（`sso.write`）。
- 页面：登录页在已配置提供商时显示企业单点登录按钮，并展示回调 `sso_error` 中文文案后清理查询参数；「安全设置」页显示外部身份列表、绑定 / 解绑与防锁死提示；`/sso/email` 页面处理未验证邮箱补录与一次性验证链接；用户详情页按 `account.read` / `sso.write` 展示或解绑指定账号的外部身份。

### 管理库 schema v12–v15 迁移与回滚

- `AuthStore.initialize()` 在 v11 基础上自动执行 v12–v15 迁移（逐版单事务、幂等）：v12 新建 `admin_sso_transactions` 及过期时间索引；v13 新建上游余额 / 额度快照表；v14 给 `admin_sessions` 补 `via` 列、给 `admin_onboarding_jobs` 补 `retryable` 列；v15 新建 `admin_sso_email_requests`（只存 ticket / token 哈希）。当前 `SCHEMA_VERSION = 15`。身份库 `KEYS_DB` 结构不变。
- 迁移前同样备份 `ADMIN_DB`；回滚代码前停服务并恢复迁移前备份。不提供自动降级脚本。
- 过期 SSO 事务可由 `cleanup_expired_sso_transactions()` 清理（创建新事务前会先清理）；清理失败不影响登录，事务过期后本身即拒绝消费。过期邮箱补录请求与令牌在创建 / 发信前清理。

### 故障处理与错误码

| 错误码 | 含义与处理 |
|---|---|
| `sso_provider_not_configured` | 提供商未配置或 `provider_id` 拼写错误；检查环境变量与 `SSO_OIDC_PROVIDERS` 后重启管理面 |
| `sso_public_url_missing` | `SSO_PUBLIC_BASE_URL` 与邮件设置 `public_base_url` 均未配置或不是合法 http/https；补配置后重试 |
| `sso_transaction_invalid` / `sso_transaction_expired` | state 已被消费、无效或超过 300 秒；重新发起登录即可，禁止复用旧回调链接 |
| `sso_state_mismatch` / `sso_nonce_invalid` | 回调与发起事务不匹配或 ID Token nonce 不符；检查是否跨环境混用回调地址，重新发起登录 |
| `sso_provider_error` / `sso_provider_unavailable` | 提供商返回校验失败、签名 / issuer / audience 不符或暂时不可达；查看 `sso_provider_error` 审计中的稳定码与 retryable，检查时钟、JWKS 与网络，不打印 token 或原始响应 |
| `sso_login_denied` | 无有效邀请、域名不在白名单或策略未开启；请管理员发出邀请或调整 V1.5 入驻策略 |
| `sso_account_disabled` | 账号已停用；由平台超管启用后重试 |
| `sso_account_link_conflict` | 已有本地账号已绑定同提供商，或按邮箱合并时并发绑定冲突；先核对并解绑冲突身份，不会覆盖现有绑定 |
| `sso_email_ticket_invalid` / `sso_email_ticket_expired` / `sso_email_ticket_used` | 补邮箱 ticket 无效、超过 600 秒或已使用；回到登录页重新发起 SSO |
| `invalid_email` | 补录邮箱格式无效；填写合法邮箱（仍受域名白名单约束） |
| `sso_email_invalid` / `sso_email_token_expired` / `sso_email_token_used` | 邮箱验证链接无效、过期（600 秒）或已消费；在补邮箱页面重新发送 |
| `sso_email_delivery_unavailable` | 验证邮件暂时无法发送（发信失败或模板无效）；稍后重试或联系管理员，接口不返回验证链接 |
| `too_many_attempts` | 邮箱补录发送或 SSO 发起过于频繁（429，附 `Retry-After`）；等待后重试 |
| `sso_bind_session_mismatch` | 绑定回调的当前登录账号与发起绑定的账号不一致；重新登录后重新发起绑定 |
| `identity_already_bound` / `identity_account_conflict` / `identity_not_found` | 外部身份已绑定其他账号 / 当前账号已绑定该提供商 / 绑定不存在；按提示先解绑或改用对应账号 |
| `last_login_method` | 解绑将导致账号没有任何可用登录方式；先设置本地密码或绑定其他外部身份 |

本地检查脚本 `node scripts/check-sso.mjs` 在本地进程内使用假提供商与临时数据库，验证事务、签名校验、首次登录决策、路由、权限与前端纯函数；`node scripts/check-sso-email.mjs` 自起临时 uvicorn / Vite 预览 / 假 SMTP / 假 OIDC，用真实浏览器验证未验证邮箱补录、一次性邮件验证、邮箱合并与审计零明文；两者都不访问真实钉钉 / 飞书 / Entra / OIDC，也不宣称真实第三方登录已通过。

## 上游余额与额度查询（V1.6.2 / V1.6.3 / M2.6）

### 功能范围与口径

- 为 15 个内置接入方模板提供统一的上游账户余额与订阅套餐额度查询。上游请求由网关使用接入方自有凭证访问模板固定地址完成；管理面负责参数校验、权限、受控代理、历史快照与展示，不读 `credential_ciphertext`、不解密凭据。
- 货币余额（按币种分别列出，不换算）与订阅套餐额度窗口（百分比，含重置时间）分开建模。结果只作展示，不用于结算、对账、扣费，也不自动停用余额为 0 的接入方。
- 失败开放：查询失败或超时只影响本次展示，不写用量事件、不触发熔断、不改选路 / 配额 / 接入方启停。
- **打开页面自动刷新过期快照（V1.6.3）**：现有页面先读取管理库中最新快照并立即展示；对模板声明支持余额（`support=supported` / `experimental`）但缺失快照或快照超过 5 分钟的接入方，页面自动调用批量查询（`refresh=false`，按 100 个分块）后重新读取最新摘要；`unsupported` / `unknown` 模板不自动查询。网关 30 秒缓存防抖；手动「查询余额」「查询全部余额」或刷新按钮保留作强制刷新。
- **对话查询自动刷新（#191）**：对话工具 `list_provider_balances` 按与页面同一 5 分钟规则，对查询范围内缺失或超过 5 分钟的支持类接入方自动调用批量查询（`refresh=false`，按 100 个分块）后重读；结果新增 `refresh` 摘要（`attempted` / `stale_provider_ids` / `ok` / `error`），刷新失败保留首读快照并在表格标题与失败行显示原因，不提供强制刷新参数。
- 零泄露：接口响应、错误体、页面与日志不出现上游明文密钥、密文、KEK、上游地址或原始错误正文。
- **对话线（#181）**：对话读工具 `query_provider_balance`（权限 `provider_balance.read`，参数 `provider_id` 必填、`refresh` 可选默认 `false`）直接调用页面单查同一服务与快照链路：默认对应页面弹窗首次查询（受网关 30 秒缓存约束），`refresh=true` 对应「刷新」按钮；支持时返回与页面同一套白名单字段（`support`、`experimental`、`fetched_at`、`cached`、`balance`、`quota`、`history_recorded`），不支持时返回 `unsupported_reason` 与 `reason_text` 且不调用网关，失败时返回可读 `error`、稳定码 `code`、`upstream_status` 与 `history_recorded`；A2UI 用既有 `Text` / `Table` 展示，结果不出现上游地址、密钥或原始响应。`list_provider_balances` 按 #191 规则在查询时自动刷新缺失或过期的支持类快照并返回 `refresh` 摘要。
- **对话线（#182）**：`query_provider_balance` 与 `list_provider_balances` 展示订阅套餐额度窗口时，复用 `provider_balance` 与页面同口径的纯函数：窗口中文标签（`5h` / 周 / 日 / 月 / 月总额度 / 月编程额度）、已用与剩余百分比（缺失显示「—」不补 0）、状态（正常 / 偏高 / 已用尽 / 无限 / 未知）、重置时间与可读的不支持/失败原因；两工具结果带 `quota_windows`（含 `window_label` / `used_percent` / `remaining_percent` / `state_text` / `reset_text`），`list_provider_balances` 行另带 `support_label` / `unsupported_reason_text` / `error_text` 并保持原字段、5 池上限与表格列顺序；A2UI 用摘要加「余额项」「套餐额度窗口」两张表展示，无额度池显示「无套餐额度」，不支持/失败只给文本原因不渲染 0 或空表。
- **对话线（#184）**：新增对话读工具 `query_provider_balances`（权限 `provider_balance.read`，参数 `provider_ids` 可选数组或英文逗号分隔文本、`refresh` 可选默认 `false`），直调页面批量查询同一函数 `provider_balance.query_balances`：省略 `provider_ids` 为登记库全部，1–100 个去重保序，空数组 / 非法编号 / 超限返回 `invalid_provider_ids` 中文错误，`refresh` 非布尔在调用查询前拒绝；逐项沿用批量接口白名单字段并补 `reason_text`（不支持原因）与 `error_text`（失败 / 不存在原因），返回 `ok`、`queried_at`、`refresh`、`summary{total,ok,unsupported,error}` 与 `results`，汇总与 `queried_at` 排在 `results` 前；A2UI 显示「共 N 项 · 成功 X · 不支持 Y · 失败 Z」汇总与「接入方 / 状态 / 结果或原因 / 最近查询时间」表格（50 行上限，实验性标「实验性支持」，不支持项注明没有调用上游，失败 / 不支持项时间取本次 `queried_at`）。页面批量对话框新增接入方多选（默认全选、打开即查全部、可取消部分后「查询所选」缓存优先或「刷新」对所选强制刷新、空选禁用并提示），失败与不支持项展示本次 `queried_at`，不支持项注明「没有调用上游」；接口、权限与并发逻辑不变。
- **对话线（#187）**：`list_provider_balances` 在 #191 刷新与 #182 派生字段之上叠加与页面 `providerBalance.ts` 同口径的摘要：顶层 `overview`（`counts{total,queried,zero_balance,quota_high,failed,unsupported,never}`、`attention`、`attention_total`、`no_queries`、`no_attention`、`empty`、`counts_text`「已查询 X · 余额不足 Y · 额度 ≥80% Z · 失败 W」），每行新增 `summary_kind`（`never`/`ok`/`error`/`unsupported`）、`status_text`、`summary_text`、`summary_value_text`、`attentions`（`error` 严重度 0 < `zero_balance` 1 < `quota_high` 2，同严重度按接入方编号排序；余额 ≤0 与最高已用 ≥80% 判定，空余额/空额度不补 0）；A2UI 在「上游余额与额度」表前输出概览摘要文本与需关注表（接入方 / 原因 / 说明 / 最近时间，最多 5 行，超出提示「另有 N 项需关注」），表后注明「以上为上游接入方账户余额与套餐额度，不是网关本地配额、平台积分账本或估算花费」；`list_quotas`、`usage_summary`、`list_credit_packs` 的声明与 A2UI 分支补充本地口径说明，系统提示区分上游余额与本地配额/估算花费/积分账本；摘要与关注项基于 #191 重读后的最新快照计算，本议题聚合自身不额外调用网关，权限与既有字段语义不变。

### 四个管理面路由

四条路由都先校验登录会话，再由权限中间件按 `provider_balance.read` 鉴权；未登录 401、无权限 403。实现位于 `server/system/provider_balance.py` 与 `server/system/balance_history.py`，路由登记在 `server/system/inventory_routes.py`。响应统一 `Cache-Control: no-store`。

| 方法 / 路径 | 用途 | 关键行为 |
|---|---|---|
| `POST /api/providers/{provider_id}/balance` | 单接入方查询 | 接入方编号须匹配 `^[a-z0-9_-]{1,64}$`（非法 422 `invalid_provider_id`）；请求体可选 `{"refresh": false}`（非法 422 `invalid_request`）。只读登记库确认接入方存在（缺登记库 503 `registry_not_configured`、不可读 503 `registry_unreadable`、不存在 404 `provider_not_found`）；未配置网关令牌直接 503 `admin_token_not_configured`，再按网关模板能力判定：模板未声明 / 不支持 / 目录不可用时直接 200 `unsupported`（原因 `no_adapter` / `unknown_preset` / 模板原因 / `presets_unavailable`），不调用网关余额接口。支持时调用网关；网关 404 且无结构化错误码（旧网关无该路由）降级为 200 `unsupported` + `gateway_endpoint_missing`，结构化 404 原样透传；网关 401 映射为 503 `gateway_auth_failed`（不向浏览器透传 401）；其他网关错误按稳定错误码返回。返回统一信封 + `provider_name`、`enabled`、`history_recorded`。 |
| `POST /api/providers/balances/query` | 批量查询 | 请求体 `{"provider_ids": [...], "refresh": false}`；`provider_ids` 省略表示登记库全部（接入方超过 100 个同样 422 `invalid_provider_ids`），显式 `null` 不视为省略；须为 1–100 个合法编号，空数组 / 非数组 / 超限 / 非法编号 422 `invalid_provider_ids`，重复编号去重保序；未配置网关令牌返回 503 `admin_token_not_configured`。不支持的接入方直接生成项、不调用网关；其余最多 4 个并发，单项超时 20 秒。不存在项以逐项 `status=error` + `provider_not_found` 标出；整体始终 200，返回 `queried_at`、`summary {total, ok, unsupported, error}` 与 `results`。每个真实上游成功 / 失败各写一条快照。 |
| `GET /api/providers/{provider_id}/balance/history` | 历史快照与趋势 | `range` 仅 `7d` / `30d` / `90d`（默认 `30d`），`limit` 1–500（默认 200），非法值 422 `invalid_history_query`；接入方不存在 404 `provider_not_found`。快照按 `fetched_at` 倒序返回，失败快照只含 `status=error`、`error_code`、`fetched_at`，不含余额与上游信息；趋势只含成功快照，按时间正序生成 `trend.balance_series`（按币种 + 类型）与 `trend.quota_series`（按 `pool_id`）。响应带 `from` / `to`、`retention {days: 90, max_per_provider: 2000}` 与 `truncated`。 |
| `GET /api/providers/balances/latest` | 最新快照摘要 | 可选 `provider_ids` 逗号分隔（1–100 个，非法 422 `invalid_provider_ids`）；省略返回登记库全部接入方，按 `provider_id` 升序；指定 `provider_ids` 时按给定顺序返回（去重，不存在的编号忽略）。只读管理库与模板目录，不调用网关、不请求上游、不写快照。每项返回 `provider_id` / `provider_name` / `preset_id` / `enabled` / `support`（`supported` / `experimental` / `unsupported` / `unknown`）/ `unsupported_reason` / `latest`（`status` / `fetched_at` / `error_code` / 白名单 `balance` / `quota`）/ `last_success_at`；`latest=null` 表示从未查询。不返回 `payload_json` 原文、密钥或上游地址。 |

- 稳定错误码：`invalid_provider_id` / `invalid_provider_ids` / `invalid_history_query` / `invalid_request`（422）；`provider_not_found`（404）；`credential_unavailable`（409，凭证缺失或密文不可解）；`admin_token_not_configured`（503，管理面未配置网关令牌）；`gateway_unreachable` / `gateway_invalid_json`（502）/ `gateway_http_error`（网关返回其他错误）/ `gateway_auth_failed`（503，网关拒绝管理面令牌）；上游错误 `balance_unreachable` / `balance_http_error`（附 `upstream_status`）/ `balance_response_too_large` / `balance_invalid_json` / `balance_parse_failed`（502）与 `balance_timeout`（504）原样透传稳定码；`balance_history_not_ready`（503，缺快照表或读库失败）。
- 不支持原因：模板原因 `requires_admin_key`、`requires_cloud_credentials`、`no_public_api`、`inference_key_not_accepted`、`custom_required`；运行时原因 `no_adapter`、`unknown_preset`、`no_active_plan`、`gateway_endpoint_missing`、`presets_unavailable`。

### 权限

- 新增只读动作 `provider_balance.read`（上游余额查询，「查询上游接入方余额、套餐额度与历史趋势」），权限矩阵由 **8 角色 × 33 动作** 变为 **8 角色 × 34 动作**；四条路由统一归类该动作。
- 允许：`platform_admin`、`ops`、`cost_admin`、`internal_readonly`；`internal_member`、`org_admin`、`org_member` 禁止；`machine` 按令牌授权。
- 成本管理员只获得这一个只读动作，仍没有 `probe.run` 与任何写权限：不能探测接入点、同步模型清单或修改配置。

### 历史存储（管理库 v13）

- `ADMIN_DB` 结构版本 12 → 13：`server/core/v13_schema.py` 定义快照表结构，`server/auth/store.py` 在 `AuthStore.initialize()` 自动执行 v12 → v13 单事务幂等迁移，新增 `provider_balance_snapshots` 表（`id`、`provider_id`、`preset_id`、`adapter`、`status`、`fetched_at`、`recorded_at`、`cached`、`error_code`、`payload_json`）、唯一索引 `(provider_id, fetched_at)` 与查询索引 `(provider_id, fetched_at DESC)`。表由管理面独占，网关不读；不改登记库结构。
- 快照规则：只有真实上游查询结果落库。`status=ok` 且 `cached=false` 写成功快照（`payload_json` 只存白名单 `balance` / `quota` 字段）；网关返回的上游 / 凭证类错误写 `status=error` 快照（只存错误码与抓取时间，`payload_json='{}'`）；网关链路 / 鉴权 / 登记配置类错误（`gateway_unreachable`、`gateway_invalid_json`、`gateway_http_error`、`gateway_auth_failed`、`admin_token_not_configured`、`admin_surface_disabled`、`gateway_endpoint_missing`、`provider_not_found`、`registry_*`）不写。`unsupported`、缓存命中、管理面参数错误也不写；同一接入方同一 `fetched_at` 幂等不重复（`INSERT OR IGNORE`）。
- 保留与清理：每次写入后删除 90 天前快照，并把单接入方记录裁剪到最新 2000 条；清理失败不影响写入与查询。写库失败只记 `provider_balance_snapshot_write_failed` 日志并返回 `history_recorded=false`，不改变本次响应。
- 迁移前备份 `ADMIN_DB`；回滚代码前停服务并恢复迁移前备份；v13 不提供自动降级脚本。

### 兼容与降级

| 场景 | 行为 |
|---|---|
| 旧网关没有余额接口（404 无结构化错误码） | 管理面返回 200 `unsupported` + `gateway_endpoint_missing`，不当作 502 或页面崩溃 |
| 旧网关模板缺 `balance` 声明 | 按 `no_adapter` 返回 200 `unsupported`，不调用网关 |
| 旧管理库 v12（无快照表） | 历史接口 503 `balance_history_not_ready`；单查仍可返回结果，`history_recorded=false`；最新摘要返回 `latest=null`、`last_success_at=null`，整体 200 |
| 旧登记库缺 `type` 列 | 模板键为空按未知模板返回 200 `unsupported` + `unknown_preset` |
| 旧登记库缺 `credential_fingerprint` 列 | 网关缓存键用占位 `-` 参与，不崩溃 |
| 网关模板目录不可用 | 单查 / 批量返回 `unsupported` + `presets_unavailable`；最新摘要 `support=unknown`，整体 200 |

### 页面与现有面板调整

新增入口（均按 `can("provider_balance.read")` 门控，无权限不渲染对应按钮 / 面板 / 列）：

- **接入方详情 `ProviderDetail.tsx`**：新增「查询余额」按钮与 `ProviderBalanceDialog.tsx`（成功展示多币种余额卡、额度窗口进度条与重置时间、实验性提示、抓取时间、缓存标记与刷新；不支持展示原因而非错误态；失败展示可读错误与重试；不显示上游地址、密钥或原始响应）。线路面板下方新增「上游余额与额度」面板：最新快照摘要、实验性 / 不支持 / 失败 / 未查询态，并嵌入 `ProviderBalanceHistory.tsx` 的 7 / 30 / 90 天历史趋势。
- **接入方列表 `Providers.tsx`**：新增「查询全部余额」按钮与 `ProviderBalanceBatchDialog.tsx`（逐项状态、汇总计数、部分失败提示）。每张接入方卡片在凭证状态行下增加「上游余额 / 套餐额度」摘要行：成功显示主币种可用余额（多币种附「等 N 种」）或无余额时按窗口顺序列出全部额度池（` · ` 分隔）与抓取时间；不支持显示原因；失败显示「查询失败」与上次成功时间；无快照显示「未查询」。

现有面板调整：

| 页面 / 现有面板 | 调整后显示 | 数据来源 | 权限 |
|---|---|---|---|
| 概览 `Overview.tsx` | 新增「上游余额与额度」面板（`ProviderBalanceSummaryPanel.tsx`）：已查询 / 余额不足 / 额度已用 ≥ 80% / 失败计数、需关注项（余额 ≤ 0、额度池已用 ≥ 80%、最近查询失败，最多 5 条）、空态与「查看接入方 →」；打开页面先展示最新摘要，并自动刷新过期快照；读取失败只影响本面板 | `GET /api/providers/balances/latest` + 过期时自动 `POST /api/providers/balances/query` | `provider_balance.read` 才渲染并请求 |
| 接入方列表 `Providers.tsx` 卡片 | 摘要行：未查询 / 不支持原因 / 余额或全部额度池 + 抓取时间 / 查询失败 + 上次成功 | 同上 | 同上 |
| 接入方详情 `ProviderDetail.tsx` | 最新快照摘要 + 实验性提示 + 7 / 30 / 90 天历史趋势 + 查询余额入口；打开页面自动刷新该接入方的过期快照 | 最新摘要 + 历史接口 + 过期时自动批量接口 | 同上 |
| 订阅管理 `Subscriptions.tsx` | 新增「上游套餐额度」列：按绑定接入方展示最新额度池（窗口、已用 / 剩余百分比、重置时间）；多绑定最多 3 个，其余折叠；未查询 / 不支持 / 失败有明确文案；链接跳接入方详情；打开页面自动刷新过期快照 | `GET /api/providers/balances/latest` + 过期时自动批量接口 | 无权限整列不渲染不请求 |
| 用量与花费 `UsageSummary.tsx` | 「预算执行情况」标题旁与底部说明明确「网关本地配额与估算花费，不是上游账户余额」；面板下方新增「上游余额与套餐额度」只读区块（按接入方一行摘要 + 详情链接）；本地配额字段与请求不变 | 现有本地配额接口 + latest | 本地部分所有可见角色；上游区块仅权限角色 |
| 积分包 `CreditPacks.tsx` | 「余额快照」标题改为「平台积分余额快照」，加说明「本地积分账本口径，不是上游账户余额」；有权限时显示「查看上游余额 →」链接到接入方列表；账本数据不变 | 现有账本 | 说明所有可见角色；链接仅权限角色 |
| 模型治理 `Governance.tsx` | 「配额与限流」面板说明补充「这里配置的是网关本地配额与限流；上游账户余额与套餐额度见接入方详情」；有权限时附接入方列表链接；表结构与数据不变 | 无（文案 / 链接） | 链接仅权限角色 |

- 本地口径与上游口径不混用：网关本地配额、平台积分账本与上游账户余额分开展示并各自标注口径；摘要缺字段时按未查询 / 不支持 / 失败兜底，不显示假 0、`NaN` 或 `undefined`。
- 打开任何现有页面都不会调用单查接口；只对缺失或超过 5 分钟的支持类接入方自动调用批量接口（`refresh=false`）并重读摘要。无权限角色不渲染上游摘要，也不发出 `latest` / 批量请求。

### 测试与回归

- 后端：`tests/backend/test_provider_balance.py`（单查 / 批量 / 历史 / 最新摘要、参数校验、错误码、权限 401 / 403、旧网关与旧库降级、零泄露与 `Cache-Control: no-store`）、`tests/backend/test_balance_history.py`（v12→v13 迁移与幂等、快照规则、90 天 / 2000 条保留清理、趋势聚合）；`test_permissions.py`、schema 断言测试与 `scripts/check-permissions.mjs` 同步到 34 动作与 v13。
- 前端：纯函数单测 `tests/frontend/providerBalance.test.mjs`；浏览器回归 `scripts/check-provider-balance.mjs`（已加入 `run-checks.sh` 默认清单），用固定 fixture 拦截管理面接口，覆盖成功 / 不支持 / 失败重试 / 刷新与缓存、历史 7 / 30 / 90 天切换、批量与部分失败、角色门控、现有面板与口径文案、1280 宽度无横向溢出、DOM 零泄露、打开页面自动刷新过期快照，以及无权限角色零 `latest` / 批量请求、零单查调用。
- 设计口径见 `../design/ai-gateway-管理面上游余额与额度查询设计.md`。

## 订阅生命周期（V1.6.6）

### 自动续费与失效停用

- 每日调度（或手动 `POST /api/subscriptions/lifecycle/run`）读取所有 `status=active` 且处于生效中 / 已过期状态的订阅，查询绑定接入方（或订阅所属服务商）的上游余额接口（`provider_balance.query_balances`，`refresh=true`）；只绑定组织 / 虚拟密钥或尚未绑定的订阅也按 `provider_id` 查询。
- 上游仍有有效套餐、订阅 `auto_renew=true` 且结束日期临近或已过：按订阅起止时间推导周期（1 / 3 / 12 个月，已续过多次的按跨度与金额倍数识别），从原结束日期顺延到续费窗口之后；同时按该周期固定金额累加 `paid_amount_micros`（避免延长服务期后成本被稀释），通过 `pricing.apply_price_change` 写 `billing_plan_holding.upsert` 并记入 `pricing_changes` 审计；不修改备注或开始日期。
- 上游明确没有有效套餐（`reason=no_active_plan`）立即处理；401/403 需连续 3 次检查确认，避免限流或权限抖动误停用。确认失效后先通过网关 `admin apply` 停用绑定接入方及其全部线路（仅绑定线路时只停对应线路）并重载，再把订阅状态改为 `invalid`（有效状态显示「已失效」）；停用 / 重载失败则保留 `active`，下一轮补重载并重试。登记库快照读取失败时整轮跳过，不做任何停用或状态修改。
- 网络超时、上游 5xx、响应解析失败、模板不支持、空额度等不确定结果只记录为跳过，不自动改日期，也不自动停用线路。
- 手动触发接口要求同时具备 `price.write`、`config.write`、`reload.run`，并核销当前密码换取的二次验证一次性凭证（`purpose=subscription_lifecycle`）；审计记录实际操作者与来源 IP。订阅管理页「检查续费与失效」按钮仅在具备这三项权限时显示，点击后先弹出密码确认。

### 向导与订阅管理

- 新建接入方向导对订阅型模板展示「所属订阅」：可选用已有订阅，或在向导内直接填写档位、周期、起始日期、订阅账号和自动续费（需要 `price.write`）；提交时依次确认接入方、密钥与线路、订阅、订阅绑定。
- 订阅管理「同时添加接入」在 Key 验证后展示可开通模型（上游返回模型与档位白名单的交集），默认全选，可勾选 / 全不选；只创建选中的模型线路。
- `POST /api/subscriptions/verify-key` 会用网关模板 `default_models` 的 `client -> upstream` 映射识别上游模型 ID，返回客户端模型名。

## 对话通道（M12.1）

右侧 Agent 面板是真实通道：浏览器 → `POST /api/chat`（SSE）→ 管理面后端 → **DeepSeek flash**（服务端直连，
不经过被管理的网关；网关挂了对话照常能用，只有查网关状态那两个工具会如实报「不可达」）。

- **模型**：`deepseek-flash`，地址 `https://api.deepseek.com`；两者都能用 `CHAT_LLM_MODEL` / `CHAT_LLM_BASE_URL` 换。
  模型调用默认**非流式**：官方文档里工具调用的样例全是非流式（`stream` 缺省 false）；2026-12-14 上游换上 V4.1-Flash-1214 后
  流式每次只解析出一个工具调用、还会把调用标记漏进正文，非流式是并行调用、实测零泄漏。要流式设 `CHAT_LLM_STREAM=1`。
- **密钥**：`CHAT_LLM_API_KEY`（不填取 `DEEPSEEK_API_KEY`），只在服务端；不下发浏览器、不进日志、不进错误信息。
- **A2UI 1.0 子集**：只发 `createSurface` / `updateComponents` / `updateDataModel` 三种信封，组件只来自目录
  `aigw.chat`（`Column` / `Text` / `Table` / `BarChart` / `Form` / `TextField` / `Button`）；属性逐项白名单，
  越界组件整条丢弃并记诊断。双向函数调用与组件目录协商**没做**。
- **工具清单由一份声明生成**（`server/chat_tools.py` 的 `DECLARATIONS`、`server/chat_write.py` 的 `WRITE_KINDS`）：
  读工具五十九个——`usage_health`（用量通道健康与容量：队列 / 丢弃 / 缺失 / 归属丢弃计数、写库耗时与失败、用量库大小与最近重建）、`usage_unpriced`（未计价跟踪：缺价格 / 缺令牌数 / 无接入点调用与占比）、`list_users`（内部用户：登录名 / 展示名 / 状态 / 组织与团队 / 密钥数）、`list_teams`（团队：所属组织 / 成员 / 项目 / 密钥 / 模型名单）、`list_projects`（项目：所属团队与组织 / 密钥 / 模型名单）、`list_agents`（Agent：启停 / 隔离 / 密钥数）、`gateway_status`（版本、提交号、运行时长、快照是否要重载）、`runtime_config`（只报已配置/未配置）、
  `schema_status`、`list_organizations`（带成本中心）、`list_users`、`list_teams`、`list_projects`、`list_agents`、`list_dictionary`（M1.4 归属字典条目）、`list_prices`（M5.4 价格表版本与原币单价）、`list_model_aliases`（模型别名：别名 → 实际模型 → 计价模型、启停状态与备注）、`list_endpoint_price_bindings`（接入点绑价：接入点编号 / 价格条目 / 备注，补全接入点与价格摘要及登记库可用性）、`list_price_rules`（V1.2 WP1 计价规则集版本、定价模型类型、基础价与规则 JSON）、`list_official_price_drafts`（V1.2 WP5E-1 官方计价草案摘要：建议新建/新版本目标、费率与规则摘要、来源、待核对项与未建模条款，不回传整页原文）、`list_provider_fees`（V1.2 WP2 平台费与 BYOK 费条目：费用类型、基数、条件与效果 JSON、收费去向、周期、生效期与状态）、`list_credit_packs`（V1.2 WP3 积分包 / 充值余额 / 额外用量条目：面额或按接口价折算、有效期、购买限制、资格、应用与退款配置、生效期与状态）、`list_billing_plans`（V1.2 WP4 订阅套餐条目：产品线、档位、价格与周期 / 期限价 / 买赠、额度池与模型分组、抵扣规则、限速与席位、超限路径、密钥隔离、生效期与状态；`holdings: true` 时同返套餐持有实例）、`list_change_proposals`（V1.2 WP5B 上游跟踪提案摘要：状态、变化类型、接入方、摘要、生效期、合并次数、证据链接与决定理由；不返回整页原文）、`tracking_status`（上游跟踪只读摘要：待处理统计、最新提案含来源与官方生效期、最近运行、启用来源与失败源摘要；不返回原文快照、整页与拟改字段）、`list_tracking_sources`（上游跟踪来源清单：启停、来源、最近检查与失败摘要）、`list_tracking_runs`（最近运行记录：状态、计数、失败摘要与失败项）、`list_provider_balances`（上游余额与套餐额度最新快照，查询时按 5 分钟规则自动刷新缺失或过期的支持类接入方并重读，返回 `refresh` 摘要）、`query_provider_balance`（单个接入方上游余额与套餐额度查询或强制刷新，复用页面同一服务与快照链路）、`query_provider_balances`（批量查询或强制刷新不同接入方的上游余额与套餐额度，直调页面批量查询同一函数，返回逐项结果与汇总，不支持类直接标记且不调用上游）、`list_provider_balance_history`（指定接入方 7 / 30 / 90 天余额与额度历史快照及趋势，复用页面历史查询，只读、不调上游、不写快照）、`list_providers`、`list_endpoints`、`routes_for_model`、`preview_route`（选路预演：按模型、组织、入口协议与可选密钥归属返回命中接入点、原因、候选排除原因与待重载提示，与治理页预演同口径，基于网关已加载快照，只读不发真实请求）、`provider_model_diff`（已有接入方的上游模型清单差异：已登记 / 可新增 / 仅本地，只读，应用走既有变更预览）、`routing_policy`（路由策略集中配置只读视图：故障转移开关、跨服务商策略、候选顺序、超时、重试与熔断参数及默认值）、
  `list_keys`、`usage_summary`、`usage_events`、`list_changes`（M9.10 起为登记库 + 权限审计合并读模型，支持 `category`、按角色裁剪）、`probe_endpoint`（发最小真实请求、报上游状态码，不写熔断），以及 M12.11 补齐的 `list_circuits`（熔断快照）、`list_backups`（备份目录与最近备份）、`usage_timezone_status`（统计时区与待重算）、`list_accounts`（脱敏账号清单）、`list_permission_matrix`（只读权限矩阵）、`list_auth_events`（认证与账号事件，只对完整审计角色开放）；
  写表单七十四个——身份模型（`user_upsert` / `user_disable` / `user_enable` / `user_delete`、`org_delete`、`org_member_upsert` / `org_member_remove`、`team_upsert` / `team_disable` / `team_enable` / `team_delete`、`team_member_upsert` / `team_member_remove`、`project_upsert` / `project_disable` / `project_delete`、`agent_upsert` / `agent_disable` / `agent_enable`）与密钥生命周期（`key_set_note` / `key_set_alias` / `key_block` / `key_unblock` / `key_delete`）、配额（`quota_upsert` / `quota_remove`，`quota.write`）、模型组（`model_group_upsert`，`model_catalog.write`）、密钥可用模型（`key_set_allowed_models`，`key.write`）、组织（`org_upsert` 含成本中心、联系人与模型上限）、归属字典（`dictionary_upsert` / `dictionary_disable`）、价格表发布（`price_publish`，`price.publish`，含可选 `draft_id` 按官方计价草案预填，显式字段优先，敏感操作走二次验证）、模型别名维护（`model_alias_upsert`，`model_alias.upsert`，权限 `model_catalog.write`，敏感操作走二次验证）、接入点绑价（`endpoint_price_binding_upsert` / `endpoint_price_binding_remove`，`endpoint_price_binding.upsert` / `.remove`，权限 `price.write`，敏感操作走二次验证）、计价规则发布（`price_rule_publish`，`price_rule.publish`，含可选 `draft_id` 预填，规则 JSON 用文本域，敏感操作走二次验证）、平台费 / BYOK 费发布（`provider_fee_publish`，`provider_fee.publish`，条件与效果 JSON 用文本域，敏感操作走二次验证）、积分包发布（`credit_pack_publish`，`credit_pack.publish`，七个配置字段用 JSON 文本域，敏感操作走二次验证）、订阅套餐发布（`billing_plan_publish`，`billing_plan.publish`，六个配置字段用 JSON 文本域，敏感操作走二次验证）、订阅管理（`subscription_create` / `subscription_binding_upsert` / `subscription_binding_remove` / `subscription_cost_record`，对应订阅绑定与账单 op）、接入方、接入点的新建/修改与停用，密钥签发、吊销与轮换（`key_rotate`：`key.create` + `key.set_expiry`），更换上游密钥（`provider_set_secret`，密码框），重载网关（`reload`，表单后走独立确认框），统计时区设置（`setting_upsert`，`usage.day_offset`），账号与权限（`account_create` / `account_disable` / `account_enable` / `account_role` / `account_invite` / `account_reset_password`），立即备份（`backup`，表单后走独立确认框调 `POST /api/system/backups`）、上游跟踪提案忽略 / 驳回（`tracking_proposal_ignore` / `tracking_proposal_reject`，理由必填，按提案类型动态判权，表单后走独立确认框调跟踪接口）、触发上游跟踪（`tracking_run`，接入方与数据源可选：都留空跑全量，只填接入方跑该接入方，两者都填走单源重试，表单后直接调跟踪接口并提示结果）、密钥单独改到期（`key_set_expiry`，留空永不过期，走预览确认与再认证）、模型同步检测（`model_sync`，检测后打开现有模型同步对话框）、订阅生命周期检查（`subscription_lifecycle_run`，二次验证后执行）、成本分摊重算（`cost_allocation_run`，按账期重算草稿）、告警配置（`alert_channel_upsert` / `alert_rule_upsert` / `alert_silence_add` / `alert_silence_end` / `alert_event_ack` / `alert_evaluate`，表单确认后直接调告警接口）（`propose_<kind>`，只出表单）。
  工具结果由服务端整理成表格/图表，不交给模型拼 JSON；返回字段按白名单裁剪，密钥只有脱敏前缀。
- **权限裁剪**：`/api/chat*` 先判 `chat.use`；工具清单按当前角色的动作过滤（读工具按目标动作、`propose_<kind>` 按对应写动作、`propose_change` 只在有 `config.write` 或 `key.write` 时出现），执行前再按同一份映射判一次；越权工具不出现，模型被诱导直接调用也会返回拒绝结果。
- **写操作只到预览确认**：表单提交把字段拼成 ops（字段名与 `admin apply` 的 op 同名；内置租户参数由管理面服务端自动补上，不出现在表单、列表与对话工具里），
  打开现有的预览确认框；确认卡三项必填——改了什么、影响哪些模型组、是否需要重载，缺一项不给确认按钮。
  人点确认才落库，落库由网关二进制执行；签发成功的明文经回调回到面板，只显示这一次。服务端没有给 agent 用的写接口。
- **M12.12-A 新增的三个写表单**：密钥轮换（预填旧密钥前缀/到期/宽限期默认 72 小时，提交拼 `key.create` + `key.set_expiry`，旧到期 = `min(原到期, 现在+宽限期)`；属敏感操作，确认框要求当前密码二次验证，成功后的新明文只在面板显示一次）；网关重载（表单提交打开独立 `ReloadConfirmDialog`，确认才调 `POST /api/gateway/reload` 并显示加载的接入点/模型组数，沿用重载审计与 `reload.run` 权限）；统计时区设置（预填当前偏移、标签与日汇总实况，提交 `setting.upsert usage.day_offset` 走既有确认卡与自动重载，提示改完需重跑日汇总）。
- **M12.12-B 新增的七个写表单**：账号创建（登录名/类型/初始角色/展示名，确认框确认后调 `POST /api/auth/accounts`，成功后面板只显示一次邀请链接与「一次性邀请链接，只显示这一次」，关闭即清空，不进对话日志 / localStorage）；停用 / 启用 / 改角色 / 重发邀请（表单预填账号现状与状态，确认后调既有账号接口；改角色撤销会话、重发邀请旧链接失效，新链接同样一次性显示）；重置密码（表单只读展示目标账号，确认框内输入管理员当前密码 + 新临时密码 + 确认，管理员密码错误显示「管理员密码不正确。」并留在确认态，成功清空密码并提示须改密）；立即备份（表单 → `BackupConfirmDialog` → `POST /api/system/backups`，成功显示备份目录名 / 写入目录数 / 库数与字节数，失败显示原因可重试，不提供网页恢复）。账号六个表单权限 `account.write`、备份 `ops.run`，按矩阵仅平台超管可见。
- **M5.4 价格表 / V1.2 WP0 迁移**：`/prices` 页（按条目分组、版本历史、发布新版本表单、原币 USD/CNY 单价折算展示；未迁移或管理库缺表时提示迁移且不显示写按钮）；V1.2 WP0 起 `model_prices` 存放在管理面独占的管理库(ADMIN_DB) v5，`/api/prices` 与对话 `list_prices` 都读管理库；`price.publish` 由管理面 `server/pricing.py` 校验并落库（改价即新版本、生效期左闭右开不重叠、上一开放版本自动关闭、无删除入口；属敏感操作走 M9.4 再认证，审计写 `pricing_changes`，不要求重载、不调用网关二进制）；旧登记库价格数据用 `python -m server.pricing_migration --registry <登记库> --admin-db <管理库> [--plan]` 迁入（行数与 SHA-256 哈希一致性校验、重复幂等、管理库数据不一致拒绝覆盖），随后 `admin migrate --registry` 升 v7 移除登记库 `model_prices`；对话 `list_prices` / `list_price_rules`（读工具 22 个）与 `price_publish` / `price_rule_publish`（写表单 25 个）；官方价策分析覆盖七家，并区分 API 按量、Coding Plan 套餐与超限充值 / 积分包 / 平台费；第 34 支回归 `check-prices.mjs` 已改写覆盖迁移、v7 与试算接口；V1.2 WP0 计价底座新增 `server/pricing_cel.py`（固定依赖 `cel-python==0.5.0`，许可与供应链审查见 `../design/ai-gateway-管理面计价规则-CEL依赖许可审查.md`）、`server/pricing_engine.py`（全部定价原语 / 结构化条件 / 修饰叠放 / 积分 / `pricing_model_type` 插件注册表）、`server/pricing_simulate.py` 与上述只读试算接口，引擎与试算单测 46 条（`test_pricing_engine.py` 34 条、`test_pricing_simulate.py` 12 条）。
- **M3.4 模型别名 / M2.7 接入点绑价**：管理库升到 v8，自动新增 `model_aliases`（`alias` 主键、`actual_model`、`price_model` 可空、`enabled`、`note`、`created_at` / `updated_at`）与 `endpoint_price_bindings`（`endpoint_id` 主键、`price_id`、`note`、`created_at` / `updated_at`），不改登记库 `endpoints`；统一判价入口 `server/pricing/lookup.py` 供试算、事件费用估算、花费与未计价分项共用：接入点绑定 → 启用别名换算（只查一跳，停用不命中）→ 标准匹配（服务商 + 模型 + 协议面 > 服务商 + 模型 > 协议面 + 模型 > 模型兜底，同分按生效起 / 版本 / 编号倒序，生效期左闭右开），绑定价在事件时间未生效时回退标准匹配并记 `binding_miss`；`/prices` 页改为「价格条目 / 模型别名 / 接入点绑价」三个 shadcn Tabs 页签，别名新建 / 编辑 / 停用与绑价绑定 / 解绑 / 解除都产出变更文档走预览确认与二次认证，确认卡说明「不涉及（这份变更维护的是模型别名或接入点绑价）」；对话补齐两个读工具与三个写表单（A2UI 表格与预填），权限分别为 `model_catalog.write`（别名）与 `price.write`（绑价）。
- **M13.5 统计时区 / 账期切分**：用量事件按 UTC 落库，统计时区偏移 `usage.day_offset` 配置在登记库 `settings`，统计时区与日汇总口径由系统信息页配置；`GET /api/costs/periods` 按部署统计时区返回账期边界、时区与当前账期，供订阅月度分摊使用。
- **M5.15–M5.18 订阅管理与月度分摊**：保留订阅方案模板（`GET /api/pricing/subscription-templates`）、订阅实例与绑定（`/api/subscriptions`、`/api/subscriptions/verify-key`、`subscription_create` / `subscription_binding.*` / `subscription_cost.record`）、订阅账单（`GET /api/costs/subscription-bills`）、用量评级与参考单位 token 单价、账期分摊草稿（`GET /api/costs/allocation`、`POST /api/costs/allocation/run`）和订阅成本查询（`list_subscription_costs`）；前端提供 `/subscriptions`「订阅管理」与 `/cost-allocation`「订阅分摊」页。订阅月度固定费分摊与账单保留，不含财务关账流程。V1.6.6 起补充订阅生命周期检查（`POST /api/subscriptions/lifecycle/run`、每日调度与自动续费 / 失效停用），状态增加 `invalid`。
- **已退场：财务关账流程**：M5.5 成本重算、账期锁定、成本调整单、M5.6 组织结算单、M5.7 用量与成本导出与 M12.3 自然语言查账（`cost_report`）均不再提供接口、页面、权限动作或对话工具；其管理库建表也不再由新库创建，既有库历史表保留不删。
- **M1.4 / M1.5 归属字典与成本中心**：`/dictionary` 页维护应用 / 工具两类条目（新建 / 改名 / 停用 / 启用走预览确认，不物理删除）；身份库 keys v5 新增 `dictionary_entries` 与 `organizations.cost_center`，新密钥的默认应用 / 工具必须引用对应种类存在且启用的字典条目（M4.6 起接入签发与轮换；默认项目已改由 `projects` 表按团队校验；老库无字典表沿用旧行为）；用户侧不出现租户概念，写操作由服务端注入内置参数；组织管理页新增成本中心列与输入、对话 `org_upsert` 带成本中心字段（缺列隐藏/拒绝写入）；对话新增 `list_dictionary` 与 `dictionary_upsert` / `dictionary_disable`。
- **正文渲染**：助手回答按 Markdown 渲染（标题、列表、表格、代码块、引用、粗体 / 行内代码 / 链接），
  全部走 React 元素，不用 `innerHTML`，也不引第三方 Markdown 依赖。
- **上游把工具调用写成了正文标记（DSML）时**（保险）：DeepSeek V4 偶尔不把标记解析成 `tool_calls`，标记会原样进 `content`
  （2026-12-14 实测，写法是两根全角竖线加空格：`<｜｜DSML｜｜ invoke name="…">`）。服务端有闸门（`server/chat_dsml.py`）只认这种标记：
  标记不进面板；能解析的代为执行，解析不出来就带着「请用工具调用」再问一轮（每轮对话最多一次），再不行给一句人话收尾。
  普通文字一律放行。
- **模型回了空正文**（工具结果都给了却什么都没说）：接在工具结果后面催一句「直接给结论」，每轮对话只催一次；
  结束原因不正常（长度到顶、内容审查）记进诊断。
- **配置类请求先出表单（M12.10）**：每次模型请求最前面带 `SYSTEM_PROMPT`——配置类请求（新建或修改接入方、接入点、组织、主体、密钥、更换上游密钥）必须先调用对应 `propose_*` 出可填写表单，不用文字逐项追问；不输出或索要明文。`propose_provider_upsert` 的 `id` 可选，空 id 也出空表单。
- **敏感操作保留页面边界（#127）**：入驻邮件、邀请模板、自助注册与默认开通策略，组织邀请与团队邀请，SSO 绑定与解绑不在对话提供写表单或工具，`/api/chat/info` 工具清单与写 kind 注册表都不含这三类操作；`SYSTEM_PROMPT` 要求遇到这类写操作或配置变更请求时不调用工具、不尝试落库、不索要凭据，直接引导到对应页面：「账号入驻」页 `/onboarding`、组织详情页「邀请成员」、团队详情页「邀请成员」、「安全设置」页 `/security` 外部身份区（管理员可在用户详情页查看或解绑）；查询类问题按当前可用只读工具处理。账号「重发邀请」（`account_invite`）属于账号操作，不在此边界内。
- **凭证字段口径（M12.9）**：对话的接入方表单不再出现「凭证变量名（credential_ref）」，提交时按接入方编号用与新建向导同一规则自动生成（如 `chat-new-provider` → `CHAT_NEW_PROVIDER_API_KEY`）；「更换上游密钥」表单只回当前掩码与指纹，密钥字段是密码框（`type=password`），提交后立即清空且不回显，确认卡 / 计划响应 / 日志都不含明文。
- **对话日志（M12.8）**：管理库新增 `chat_turn_logs`（`ADMIN_DB` 结构版本 2→3 自动迁移），每轮在 `finally` 落一条：时间、会话编号、账号、角色、用户消息、模型回答、每次工具调用的入参与（脱敏后的）结果、诊断、模型名、状态与错误；落库前由 `server/chat_logs.py` 统一脱敏（敏感键整值替换，文本里的 `sk-` / `agw-` / Bearer / 64 位哈希与 password/token 赋值替换为 `[已脱敏]`），写失败只记告警不影响对话。日志是旁路：不参与模型调用与权限判定。停止、超时与内部异常时，日志的 `answer` 保存中断前已显示给面板的部分回答（脱敏与 8000 字符截断照旧），取消仍记 `status=cancelled`、`error=client_disconnected`。
- **会话**：内存里，TTL 2 小时、保留最近 20 条；每轮第一帧 `text.delta` 文本为空并带 `conversation_id`，前端收到即在事件分发前保存，停止后刷新仍能取回该会话。刷新页面按会话编号取回文字历史（A2UI 的表格表单不重放）；取消轮会把「用户消息 + 非空部分回答」补写进内存会话并按 20 条裁剪，内存没有该会话（例如管理面重启）时从对话日志还原最近 20 条继续，非平台超管只能还原自己的日志。
- **未配置密钥**：面板保留「未配置」徽标与顶部说明横幅，但输入与发送仍可用；发送走同一 `POST /api/chat`，服务端返回 `model_not_configured` 的 `error` 与 `done` 并落一条错误日志，之后可继续发送。

## 用量日汇总表（M5.2 / M5.3）

用量库存量日汇总表 `usage_daily`（统计时区自然日 + 六维度 + org_kind/endpoint/status_code 细分列 + 聚合列，永久保留）；另有 `usage_meta` 记录日汇总按哪个偏移生成（`day_offset_minutes`、`rebuilt_at`）。
统计时区配置在登记库 `settings` 表的 `usage.day_offset`（`UTC` 或固定偏移 `±HH:MM`，范围 -12:00～+14:00，不含夏令时）；网关 `SqliteSink` 写入时按「`ts + 偏移`」归日，与明细同事务、只对新增事件（新 `request_id`）累加；重载网关时偏移一起更新。已有库升级到 usage v3（登记库 v5 建 settings 表）：

```bash
../gateway/target/debug/ai-gateway-passthrough admin migrate --registry .local/db/gw-reg.db --keys .local/db/gw-keys.db --usage .local/db/gw-usage.db
```

改统计时区：在系统信息页「统计时区」走变更确认（`setting.upsert`，权限 `config.write`，应用后自动重载网关），然后重算日汇总：

```bash
# 预览新旧日期分布（不写库）
../gateway/target/debug/ai-gateway-passthrough admin rebuild-usage-daily --registry .local/db/gw-reg.db --usage .local/db/gw-usage.db --plan
# 正式重算：备份 + 单事务重建 + 写 usage_meta，失败按备份还原
../gateway/target/debug/ai-gateway-passthrough admin rebuild-usage-daily --registry .local/db/gw-reg.db --usage .local/db/gw-usage.db
```

不迁移就调用汇总接口会返回 503 `usage_summary_not_ready`；配置偏移与 `usage_meta` 不一致期间返回 503 `usage_summary_rebuild_required`，不把两种口径混算。汇总、聚合、健康、密钥近况、变更影响面、筛选项与对话 `usage_summary` 都只读 `usage_daily`；概览用量块改读 `usage_events` 的滚动窗口聚合（`/api/usage/summary/window`），不再读 `usage_daily`；`/api/usage/events` 仍走明细页的有界分页查询。页面按统计时区显示「今日 / 近 7 天 / 近 30 天 / 自定义日期」，健康 / 密钥 / 对话卡片带同一个时区标签；概览近 24 小时用量块不带时区标签。

## 数据库备份与恢复（M0.7）

网关二进制提供两个运维子命令，覆盖登记库、身份库、用量库，管理库用可选 `--admin`（管理面触发时自动带上）：

```bash
# 备份到两个目录：每个目录得到一份带 manifest.json 的目录快照（VACUUM INTO + SHA-256 清单）
../gateway/target/debug/ai-gateway-passthrough admin backup \
  --registry .local/db/gw-reg.db --keys .local/db/gw-keys.db --usage .local/db/gw-usage.db \
  --admin .local/db/gw-admin.db --backup-dir .local/db/backups --backup-dir /mnt/backup2

# 恢复：先停掉网关与管理面；--plan 只预览；恢复前会自动生成 pre-restore 备份，失败按它回滚
../gateway/target/debug/ai-gateway-passthrough admin restore \
  --from .local/db/backups/backup-<时间戳> --registry .local/db/gw-reg.db --plan
```

管理面备份目录由 `GATEWAY_BACKUP_DIRS`（按系统路径分隔符可配多个；未配时默认 `<ADMIN_DB 所在目录>/backups`）决定；系统信息页「数据库备份」卡片只读展示目录与最近备份，平台超管（`ops.run`）可点「立即备份」。恢复需要停掉读写这些库的进程后在停机窗口执行命令行，系统页不提供网页热恢复；详细契约见 `../design/ai-gateway-管理面备份与恢复设计.md`。

## 敏感操作二次验证（M9.4）

权限决定「能不能做」，二次验证确认「此刻是不是本人在做」。现有敏感写操作在应用前必须再核对一次当前账号密码：

- **策略**（`server/main.py` 的 `SENSITIVE_CHANGE_OPS`）：`key.create`（成功会显示一次密钥明文）、`key.revoke`、`key.set_expiry`（轮换宽限期）、`provider.set_secret`（写入 / 更换上游密钥）、`price.publish`（改价 / 发布价格版本，M5.4 接入）。导出全量（M5.7）尚未实现，落地时接入同一套策略；2FA / 通行密钥随 M14.19–20。
- **流程**：`/api/change/plan` 返回 `reauth.required=true` 与触发的 op → 用户在确认框输入当前密码 → `POST /api/auth/reauth` 核对密码并签发一次性凭证 → 带 `X-Reauth-Token` 调 `/api/change/apply` → 核销成功后才调网关落库。凭证绑定「账号 + 会话 + `sha256(change_token)`」、只存哈希、300 秒过期、一次有效；任何校验失败都不消耗原计划令牌（用户重输密码仍可应用同一份计划）。
- **界面**：`PlanApplyDialog` 在预览区显示「当前密码（敏感操作二次验证）」密码框（`#reauth-password`），密码为空时「确认并应用」禁用；密码错误留在预览并提示，成功后清空密码状态，不进 localStorage / sessionStorage。非敏感计划完全不变。
- **审计与零明文**：`reauth_success` / `reauth_failed` 落 `admin_auth_events`（`method=password`，`detail` 只含 scope 与失败原因），密码、变更计划令牌、再认证凭证都不进日志、审计与数据库明文（`admin_reauth_tokens` 只有 `token_hash`）；错误密码走独立限流器，不会把登录限流锁死。
- 管理员重置他人密码继续在请求里提交当前密码（既有契约），不换算成一次性凭证。详情见 `../design/ai-gateway-管理面敏感操作二次验证设计.md`。

## 变更记录与权限审计（M9.10）

`GET /api/changes` 合并两个来源：

- **登记库变更审计**（`admin_changes`，`source=admin_changes`）：配置 / 密钥 / 配额 / 价格 / 重载，以及组织与主体变更（网关按 `category=permission` 落库）；
- **账号与权限审计**（管理库 `admin_auth_events` 只读投影，`source=admin_auth_events`、`category=permission`）：`server/permission_audit.py` 只挑 `role_changed`（改角色，含改前改后中文角色）、`account_created`、`account_disabled`、`account_enabled`、`password_reset`、`invite_issued`、`session_revoked` 七类事件，转成与变更记录同形状的行（`change_id=auth-<id>`、`ops` 为 `account.role` 等、差异字段按白名单提取，`detail` 不原样透出）；登录成功/失败、退出、本人改密、再认证仍留在 `GET /api/auth/events`（认证审计），不混入变更记录避免刷屏。
- 分类过滤：`category` 支持 `config` / `key` / `quota` / `price` / `permission` / `reload`，空等于不过滤，未知值 422 `invalid_category`；审计可见性沿用权限矩阵——平台超管与内部只读看完整审计（含权限类），运维只看 `config` + `reload`，成本管理员只看 `price` + `quota`（部分审计角色按 `category=permission` 查询返回空列表），外部账号 403 `audit.read`。
- 管理库读不了时权限行安静降级为空（记 `agw.permission_audit` 告警），不影响登记库审计；`admin_auth_events` 的事件 detail 仅含白名单字段（kind/role、状态改前改后、是否须改密、撤销会话数），不含密码、哈希或令牌。
- 变更记录页新增分类筛选按钮组（全部 / 配置 / 密钥 / 权限 / 重载 / 价格 / 配额）、来源小标签（登记库变更审计 / 账号与权限审计）、权限类操作与字段中文名；权限行无差异时显示说明文字、不显示影响范围行。详情见 `../design/ai-gateway-管理面权限审计视图设计.md`。

## 密钥表的可选列与已有库怎么加列

签发用得到四个可选列。**已有库用 `admin migrate` 一条命令补齐**（M13.1）：

```bash
# 先看要做什么（只预览，一个字节都不写）
../gateway/target/debug/ai-gateway-passthrough admin migrate \
  --registry .local/db/gw-reg.db --keys .local/db/gw-keys.db --usage .local/db/gw-usage.db --plan
# 真跑：每个库先在同目录留一份 <库>.bak.<时间戳>，再按版本补齐
… admin migrate --registry … --keys … --usage …
```

失败会按备份还原并以非零退出码结束；重复跑是空操作。**迁移不自动跑**，也不会替人建库（路径写错会直接报文件不存在）。
下面是手抄的退路（迁移工具不可用时）：

```sql
ALTER TABLE virtual_keys ADD COLUMN expires_at TEXT;   -- 到期时刻，数据面要读
ALTER TABLE virtual_keys ADD COLUMN key_prefix TEXT;   -- 脱敏前缀
ALTER TABLE virtual_keys ADD COLUMN created_at TEXT;   -- 签发时刻
ALTER TABLE virtual_keys ADD COLUMN note TEXT;         -- 备注
```

身份库 keys 现为 v14：v5 建字典与成本中心，v6 加联系人与密钥可用模型，v7–v14（V1.2.1）改为用户 / 组织 / 团队 / 项目 / Agent 归属模型、删除旧 `subjects` 表与 `subject_id`、增加封禁、模型上限与密钥别名、从旧展示名回填 `display_name` 并收窄归属字典约束（同时删除客户表）。登记库现为 v11（v8–v11 新增模型组、可见性与配额作用域变化）；用量库现为 v6（v4–v6 被拒记录、配额用量与身份维度）。管理库结构 v12 在 v10（模型别名、接入点绑价、订阅绑定 / 账单 / 用量评级 / 账期分摊）基础上新增 V1.5 入驻能力：账号邮箱与外部身份绑定、统一 `admin_invitations`、注册请求、系统邮件配置 / 模板 / 投递、入驻策略与开通任务；v10→v11 迁移细节见「账号入驻与系统邮件（V1.5）」。v12（V1.6）新增一次性 SSO 事务表 `admin_sso_transactions`（只存 state 哈希、nonce、PKCE verifier、过期与消费时间），迁移细节见「企业单点登录（V1.6）」。v13（V1.6.2）新增上游余额快照表 `provider_balance_snapshots` 与索引，迁移细节见「上游余额与额度查询（V1.6.2）」。成本重算、组织结算单与导出表已退场，新库不再创建，既有库保留历史表。旧价格数据先用 `python -m server.pricing_migration --registry <登记库> --admin-db <管理库>` 迁入管理库，再跑 `admin migrate --registry <path> --keys <path> --usage <path>` 升到最新版本；顺序不能反。管理库为空而登记库仍有价格数据时，价格表页面与 `price.publish` 返回 503 / 校验提示（需要运行迁移工具）。
加完（不论手抄还是 `admin migrate`）都要**重启网关**：网关启动时才探测这些列，重启之前它看不到 `expires_at`。那时的表现是「签发 Key」表单里到期时间置灰并写明原因，
绕过界面直接提交带到期时间的签发也会在预览接口被拦下（422）。前缀、创建时间、备注三列缺了不影响签发，只是列表里对应的信息是空的。

## 一期（里程碑 A）实现范围

已做：接入方/接入点表单（含图标、品牌色、多模态能力、思考档位）、变更预览（字段级 diff）、二次确认、应用、自动重载、变更记录、
待重载页、系统信息、登录与滑动续期、审计（共享身份 `admin` + 来源 IP）、组织管理（新建、改名、成本中心、停用/启用，改完即生效、不用重载；地址 /organizations）、归属字典（应用、工具两类条目，地址 /dictionary）、价格表（版本历史 / 发布价格版本，地址 /prices）、
【V1.2.1 已退场】主体管理页与 `/api/subjects` 已删除，改由用户 / 团队 / 项目 / Agent 管理（地址 /users、/teams、/projects、/agents）；

虚拟密钥（签发、吊销、列表；地址 /keys）：签发先预览再确认，归属支持个人 / 团队成员 / 团队服务账号 / Agent；到期时间可选（留空永不过期），详情页可编辑备注、可用模型、到期、别名，并支持封禁 / 解封与删除；
明文只在签发成功时用一张卡显示一次，关掉即清空；卡上同时给出网关地址（来自 `GATEWAY_PUBLIC_URL`，未配退回 `GATEWAY_BASE_URL`）并有单独复制按钮；列表有脱敏前缀、细分状态（已吊销 / 已过期 / 主体或组织停用或缺失）、最后使用时间与本月用量；
吊销行内二次确认后立即 401，不可逆。到期放在密钥上，主体不做。
密钥轮换（M4.4，2026-12-15）：对启用中且网关认得到期列的密钥提供「轮换」：新签一把同归属密钥并把旧 key 的到期时间设为 `min(原到期, 现在+宽限期)`（不延长原到期），一份变更文档组合 `key.create` + `key.set_expiry`，走同一套预览确认；新明文只显示一次，旧 key 宽限期内仍可用、到点自动 401。
熔断与失败页（M1.4 / 7.4，2026-12-15）：地址 /health，展示网关内存里的熔断状态（正常 / 半开 / 熔断、连续失败、打开时间、剩余冷却、最近失败时刻）与近 24 小时 5xx 失败请求；只读。
首页概览（/，2026-12-15）：并行调已有接口展示网关版本 / 快照状态、线路与接入方、启用密钥、近 24 小时请求与成败、熔断计数（待处理熔断只计打开中，半开探测在提示中可见且不计入）、状态码分布、最近 5 条变更与快捷入口；单块失败只影响那一块。
口径：密钥页的「状态」是这把密钥现在能不能通过认证（看启用、到期、主体、组织）；主体页和组织页的「启用中」把数是同一意思的计数
（密钥启用、主体启用、没过期，不看组织状态）；停用确认框里的「启用中」只看密钥自己的启用标志，是停用后才会失效的把数。

管理面身份认证（2026-12-15）：账号（内部 / 外部）、一次性邀请与首次设密、账号密码登录与双维限流、服务端会话（默认空闲 30 分钟 + 最长 12 小时、单账号 1 个会话、新登录挤旧、可踢出与退出）、改密与强制首次改密、管理员再认证重置密码、认证审计、本机 `server.bootstrap_admin` 初始化首个管理员；共享口令登录已移除；页面有登录 / 邀请设密 / 账号管理 / 安全会话；数据在管理库（`ADMIN_DB`，默认 `.local/db/gw-admin.db`，管理面自建表）；密码存 Argon2id 哈希，邀请与会话令牌库中只存 SHA-256。机器令牌暂不做；数据范围绑定留 V1.2。

用量汇总（2026-12-15）：新增 `usage_daily` 日汇总与 usage 迁移 v2（网关同事务增量累加 + 历史回填）；管理面 `server/usage_summary.py` 提供日窗口摘要、六维交叉聚合（单维 / 多维）、筛选项、密钥近况与变更影响面；新增 `/api/usage/aggregate` 与「用量汇总」页（`/usage-summary`，按 `usage.summary.read` 裁剪），概览 / 健康 / 密钥 / 影响面 / 对话摘要全部切到日汇总层；明细页 `/api/usage/events` 契约不变。

价格表（2026-12-16）：V1.1-B 落地 M5.4，V1.2 WP0 完成迁移——`model_prices` 放进管理库(ADMIN_DB) v5（主键 id+version，适用范围 = 服务商 / 模型 / 协议面且允许通用兜底，原币 USD/CNY，整数最小货币单位 1e-6 × 每百万 token；输入 / 输出 / 缓存读取必填，缓存写入可选），登记库升 v7 移除该表；迁移工具 `server.pricing_migration` 做行数 + SHA-256 哈希一致性校验、`--plan` 只读预览、重复幂等、数据不一致拒绝覆盖；`price.publish` 由管理面校验落库（改价即新版本、生效期左闭右开不重叠、新版本必须晚于最近版本起点并自动关闭上一开放版本、无删除 / 原地改价；审计写 `pricing_changes`、不要求重载、不调用网关二进制）；`GET /api/prices` 与对话 `list_prices` 读管理库；`price.publish` 纳入 M9.4 二次验证；WP0 计价底座（`pricing_engine.py` / `pricing_cel.py` / `pricing_simulate.py`）支持全部定价原语、结构化条件与时段、修饰与积分、CEL 受限表达式与插件注册，并提供只读 `POST /api/pricing/simulate`；第 34 支回归 `check-prices.mjs` 覆盖迁移、v7 与试算，`check-chat` / `check-permissions` / `check-reauth` / `check-migrations` 适配；设计文档见 `../design/ai-gateway-管理面价格表设计.md` 与 `../design/ai-gateway-管理面计价规则与产品计费设计.md`。
归属字典与成本中心（2026-12-16）：V1.1-A 落地 M1.4 / M1.5——身份库 keys 迁移 v5 新增 `dictionary_entries`（kind project/application/tool + id 主键、tenant_id、name、enabled）与 `organizations.cost_center`；`admin apply` 新增 `dictionary.upsert` / `dictionary.disable` 并扩展 `org.upsert.cost_center`（审计分类 permission、类型不可改、停用不删行；内置租户参数由管理面自动注入）；`key.create` 的 `project_id` 在有字典表时校验存在/启用，老库无表保持旧行为；新增 `GET /api/dictionary`；前端新增「归属字典」页 `/dictionary`、组织页成本中心列与表单；对话读工具 19→20（`list_dictionary`）、写表单 21→23（`dictionary_upsert` / `dictionary_disable`、`org_upsert` 增成本中心）；新增第 33 支回归 `check-dictionary.mjs`，`check-chat` / `check-permissions` / `check-keys` / `check-migrations` 适配（字典类型口径后续演进：v5 曾含项目，keys v14 起移除项目、约束只允许 application / tool，项目已走 `projects` 表）；设计见 `../design/ai-gateway-管理面归属字典与成本中心设计.md`。

对话写覆盖第二批（2026-12-16）：M12.12-B 补齐账号与权限六个写表单与立即备份——`propose_account_create` / `disable` / `enable` / `role` / `invite` / `reset_password`（`account.write`）与 `propose_backup`（`ops.run`），写表单 14→21；`server/chat_write.py` 新增 `_account_row` / `prefill_account_*` / `prefill_backup` 与依赖字段校验，确认后复用 `lib/accounts.ts` 既有账号接口；新增 `AccountActionDialog.tsx`（创建/停用/启用/改角色/重发邀请/重置密码，邀请链接一次性提示、密码输入框成功后清空）与 `BackupConfirmDialog.tsx`（生成快照、失败可重试、不提供恢复）；`check-chat` 增补账号全生命周期（创建→重发邀请旧链接失效→激活→改角色→停用→启用→错误管理员密码→重置密码）、备份生成/取消/失败重试、一次性邀请链接与密码零明文、测试账号清理断言；`check-permissions` 增补 7 个新表单仅平台超管可见；`test_permissions.AccountPrefillTests` 覆盖前置校验；设计见 `../design/ai-gateway-管理面对话写覆盖账号与备份设计.md`。

规则集目录（V1.2 WP1，2026-12-16）：管理面 `server/pricing.py` 新增 `price_rule.publish`（`price_rules` 版本化：新版本晚于上一版起点并自动关闭上一开放版本、重叠/倒挂/范围与币种不可变拒绝、无删除；`pricing_model_type` 与 `rule_json` 经 `server/pricing_engine.py` 静态校验，未知原语 / 坏 CEL / 非法条件 / 超 64KB 拒绝；`base_price_id` 可空，非空时校验基础价存在且范围与币种一致；支持与 `price.publish` 混合同一文档并在同文档内引用先发布的基础价；审计写 `pricing_changes` 分类 `price`；纳入 M9.4 二次认证）；新增只读接口 `GET /api/pricing/rules`、`GET /api/pricing/rules/{id}`、`GET /api/pricing/rules/{id}/versions`（均 `config.read`，缺表/坏 JSON 503 `price_rules_not_ready`）；试算接口已可读取已发布规则；前端新增「计价规则」页 `/price-rules`（`src/pages/PriceRules.tsx` + `RuleFormSheet.tsx` + `src/lib/rules.ts`：按编号分组展示当前/最新版本、版本历史展开、详情 Sheet 与原样规则 JSON、发布新版本表单，`price_rule.publish` 走确认框与二次认证，与价格表共用 `ChangeDiff` / `PlanApplyDialog` 的规则集文案）；对话新增 `list_price_rules`（读工具 22 个，`config.read`）与 `propose_price_rule_publish`（写表单 25 个，`price.write`，规则 JSON 使用 `textarea`，A2UI 表格展示规则集）；单测新增 `test_price_rules.py` 11 条（当时管理面共 136 条）；`check-prices.mjs` 覆盖规则发布 / 回滚拒绝 / 读取 / 存储规则试算与 `/price-rules` 页面全流程（分组、版本历史、详情 Sheet、发布 v3 + 二次认证），`check-permissions.mjs` 覆盖规则路由、`price_rule.publish` 权限与规则读写工具裁剪，`check-reauth.mjs` 覆盖规则发布二次认证，`check-chat.mjs` 覆盖规则读工具与写表单（读 22 / 写 25 断言）；设计见 `../design/ai-gateway-管理面计价规则与产品计费设计.md` 4.9.6。
密钥默认归属应用与工具（M4.6，2026-12-19）：`admin apply` 的 `key.create` 新增可选 `application_id` / `tool_id`，分别写入身份库 `virtual_keys.default_application_id` / `default_tool_id`（与 `default_project_id` 并列的三个默认归属列，逐列探测；填了值而库里缺列时拒绝并指名该列）；形状校验沿用用量归属 `valid_value`（1–64 字节字母数字与 - _ . / :）；身份库具备 `dictionary_entries` 全列时，默认项目 / 应用 / 工具分别按 kind 校验存在、同租户且启用（错误文案保留项目口径并为应用 / 工具给出对应中文）；`key.revoke` 的差异视图与密钥读列同步带出两列；`key.create` 预览与写入、重放路径一致。管理面：`KeyFormSheet` 新增 `#key-application` / `#key-tool` 输入（`keyCreateOp` 支持并写入 op），`KeyRotateSheet` 轮换新密钥继承旧密钥三类默认归属；对话写表单 `key_create` 新增两个字段与预填、`key_create` 提交校验字段形状，`key_rotate` 预填与其他字段一并继承 / 可改；Rust 单测新增缺列拒绝、形状校验与字典应用/工具校验用例（共 958 条通过），`check-keys.mjs` 增补 API / UI 签发、字典缺失拒绝与轮换继承断言（字典类型口径后续演进：v5 曾含项目，v14 起移除，项目已走 `projects` 表）。设计见 `../design/ai-gateway-管理面归属字典与成本中心设计.md`。

官方计价模板（V1.2 WP5C-1，2026-12-16）：新增 `server/official_price_templates.json` 只读模板目录（`template_version` 2026-12-18.1，首批覆盖 DeepSeek / OpenAI / Anthropic / OpenRouter / Kimi(Moonshot) / GLM / MiniMax 七家接入方模板键、15 个模型条目，带 `source.url` / `captured_at` / `unmodeled_terms` 及来源；DeepSeek 两个模型附带峰谷半价 `rule_set` 规则草案）与 `server/pricing_templates.py` 纯函数模块（`validate_template_document` / `parse_template_catalog` / `load_template_catalog` / `match_templates` / `get_template_entry`：模板大小 512KB 上限、顶层与条目未知字段拒绝、`draft_id` 与逻辑键（含别名）唯一、来源必须 https 且无内嵌凭据、抓取日期合法、费率 0–1e9 整数、规则 JSON 经 `pricing_engine.validate_rule_document` 静态校验、生效期提示归一化；匹配按接入方模板键 + 模型/别名 + 协议面/币种精确匹配，精确协议面优先，不做模糊猜测）；不写库、不访问网络、不改现有价格/规则接口；WP5C-1 时管理面 Python 单测共 148 条（新增 `test_pricing_templates.py` 12 条）；设计见 `../design/ai-gateway-管理面接入时官方计价草案预填设计.md`。
DeepSeek 官方计价模板修正（2026-12-18）：按官方定价页（https://api-docs.deepseek.com/zh-cn/quick_start/pricing/）把 DeepSeek 两个模型条目改为 CNY 高峰时段标准价——`deepseek-flash` ¥2 输入 / ¥8 输出 / ¥0.04 缓存命中，`deepseek-v4-pro` ¥9 输入 / ¥27 输出 / ¥0.30 缓存命中（每百万 tokens）；空闲时段五折仍由 `off_peak_half` 规则草案表达（法定节假日日历未内置，见 `unmodeled_terms`）；`source.captured_at` 更新为 2026-12-18。

官方计价草案解析（V1.2 WP5C-2，2026-12-16）：新增 `server/pricing_drafts.py`（`resolve_drafts`：只读校验参数、加载模板、按显式 preset_id → 登记库 providers.type（非 custom）→ provider_id 兜底解析模板键，含 MiniMax 在网关无模板键 / type=custom / 登记库缺 type 列时的兜底；结合 `model_prices` / `price_rules` 现有最新版本推导 new / next_version、条目编号与冲突后缀、规则 base_price_id 绑定、生效期提示（缺失 `effective_from_missing`、不晚于最近版本起点 `effective_from_must_be_after_latest`、与最近版本结束时间重叠 `effective_from_overlaps_latest`）与 needs_review；不写库、不写审计）与只读路由 `GET /api/pricing/official-drafts`（参数 provider_id / model / preset_id? / native_format? / currency?，权限 `config.read`；坏参数 422 `invalid_draft_query` 并带 field；管理库未升级 v5 或缺表 503 `pricing_not_ready`；模板损坏/缺失 503 `pricing_drafts_not_ready`；无匹配 200 空 drafts）；单测新增 `test_pricing_drafts.py` 13 条（管理面共 161 条）；`check-prices.mjs` 增补草案接口（DeepSeek 新建草案、MiniMax 兜底、坏参数 422、只读零写入断言），`check-permissions.mjs` 增补运维/成本/内部只读可读与外部账号 403；官方计价草案界面（V1.2 WP5D-1，2026-12-16）：新增 `src/lib/pricingDrafts.ts`（草案类型、`fetchOfficialDrafts` / `fetchDraftsForWizard` / `fetchDraftsForProvider`、草案唯一键与待核对原因中文标签）与 `src/components/app/OfficialPricingDraftSheet.tsx`（草案 Sheet：来源链接/抓取日期/模板版本、需核对与未建模条款展示、基础价费率与生效期/备注可编辑、规则 JSON 文本域与生效期/备注可编辑、条目编号与范围来自草案；客户端校验后按「每草案先 `price.publish` 后 `price_rule.publish`」拼成一份价格类变更文档，走既有 `PlanApplyDialog` 预览与二次认证，无 `price.write` 只能查看不能预览）；`ProviderWizard.tsx` 第二步新增「官方计价草案」勾选区块（按所选模型 200ms 防抖匹配，默认只勾选无待核对项，匹配不到/失败不显示不阻断接入；配置确认框关闭后再打开草案 Sheet，配置与计价分文档）；`ProviderDetail.tsx` 增加「官方计价草案」入口（按名下线路模型查询，命中才显示）并在新增线路确认框关闭后自动打开草案 Sheet；`Upstreams.tsx` 新增接入点确认框关闭后若匹配到草案自动打开草案 Sheet；提示「配置落库后确认，不会自动发布」。设计见 `../design/ai-gateway-管理面接入时官方计价草案预填设计.md`。
官方计价草案回归（V1.2 WP5D-2，2026-12-16）：新增第 35 支回归脚本 `scripts/check-pricing-drafts.mjs` 并加入 `scripts/run-checks.sh`（临时管理面 + 临时管理库 / 用量库 + 网关二进制迁移出的临时登记库 + 浏览器拦截模板目录与模型列表）：覆盖向导草案区块（2 条、来源/抓取日期/需核对/默认不勾选、选 1 条）、向导两段配置（第二段含二次认证、配置与价格分两份文档、配置确认框关闭后才打开草案 Sheet 且只含所选草案）、草案 Sheet 预填与生效期必填校验、预览确认框（价格表或规则集影响面/不需要重载/未认证禁用/错密码拒绝/正确密码落库）、落库后价格/规则版本与 `pricing_changes` 审计（无配置 op，与登记库 `admin_changes` 分离）、接入方详情入口（已有条目显示发布新版本 v1、另一模型新建）、详情添加线路确认框关闭后自动打开草案 Sheet、管理面日志/登记库零明文；全量 35 支回归已通过。
- **官方计价草案面板（模型页签与单价口径）**：草案按模型分页签，一次只渲染当前页签的草案；「未建模条款」作为最后一个页签按模型分组展示。单价输入框按原币 / 百万 token 填写（如 `2`、`0.04`，最多 6 位小数），提交时换算为 `1e-6` 原币写入 `input_price_micros` 等字段；标签与换算提示按草案币种显示 `¥` / `$`。

官方计价草案与上游跟踪提案衔接（V1.2 WP5E-2，2026-12-19）：新增 `server/pricing_draft_proposals.py`（提案 payload / proposed_fields 解析、目标 kind 判断、模板与查询范围的窄匹配、来源 `kind=tracking_proposal` + `proposal_id` + 证据摘要、提案字段叠加与「与模板不一致 / 提案要求核对 / 缺少生效起 / 字段不可读」核对原因）；`server/tracking/store.py` 新增只读 `pending_price_proposals` / `get_pending_price_proposal`（管理库 `mode=ro`，跟踪表缺失抛 `TrackingNotReady` 时解析层回退内置模板）；`server/pricing_drafts.py` 优先用待处理价格 / 规则提案作为草案来源并抑制同键模板草案，提案覆盖模板数值时标记 `tracking_proposal_differs_from_template`，生效期取提案并让同草案各部分一致（缺生效起留空记 `tracking_proposal_effective_from_missing`），无模板命中时按提案独立成草案（`draft_id` 为提案编号，`resolve_draft_by_id` 支持按提案编号查找）；对话 `list_official_price_drafts` 摘要带证据，`propose_price_publish` / `propose_price_rule_publish` 的 `draft_id` 预填在草案来自提案时把 `proposal_id` 放进隐藏 default，对话确认框透传给 `PlanApplyDialog`，确认经 `/api/change/apply` 走 WP5B 状态机；草案 Sheet 展示「上游跟踪提案」徽标、提案编号与证据，含跟踪提案的草案需单独勾选确认（混合勾选在预览前拦截），新增四条核对原因中文标签。验证：后端 unittest 287 条通过（新增 7 条 `test_pricing_drafts.py` 提案衔接用例）；`check-pricing-drafts.mjs` 增补提案优先 / 来源与证据 / 冲突核对 / 只读不改状态 / 错配 422 保持待处理 / 混选拦截 / 携带 `proposal_id` 落库并回写提案 `applied|c_…` 与 `pricing_changes`。设计见 `../design/ai-gateway-管理面接入时官方计价草案预填设计.md`。

官方计价草案对话覆盖（V1.2 WP5E-1，2026-12-16）：`server/pricing_drafts.py` 新增 `resolve_draft_by_id`（按模板条目编号取单条草案，未给 provider_id / model / 协议面 / 币种时取模板条目自身值，显式 provider_id 可定位真实接入方范围，未知编号返回 None，只读）；对话新增只读工具 `list_official_price_drafts`（`config.read`，provider_id 与 model 必填，preset_id / native_format / currency 可选；返回 `draft_id` / 来源 / `match` / 基础价与规则字段摘要 / `needs_review` / `review_reasons` / `unmodeled_terms`，不返回整页原文与完整 `rule_json`；A2UI 以「草案 / 基础价 / 规则 / 待核对 / 来源」表格展示）；`propose_price_publish` 与 `propose_price_rule_publish` 新增可选 `draft_id` 参数（给定时以草案字段打底、显式传入的非空字段优先；未知草案编号或草案缺基础价 / 规则返回明确错误；不传时行为不变；`draft_id` 只进声明不进表单字段，不新增写表单种类）；权限映射 `READ_TOOL_ACTIONS` 增补 `list_official_price_drafts → config.read`；读工具 22→23、写表单仍 25；单测新增 4 条（管理面共 165 条）；`check-chat.mjs` 增补该读工具与 `draft_id` 预填（价格 / 规则表单字段与预览取消）、阈值读 ≥23，`check-permissions.mjs` 增补超管 / 运维 / 成本管理员 / 内部只读可用该工具。设计见 `../design/ai-gateway-管理面接入时官方计价草案预填设计.md`。

平台费与 BYOK 费（V1.2 WP2，2026-12-17）：管理面新增 `server/pricing_fees.py`（condition_json 允许 payment_method / account_tier / byok / min_monthly_cost_micros / max_monthly_cost_micros；effect_json 允许 percentage / fixed_micros / minimum_micros / maximum_micros / waiver_micros / period；纯函数求值：条件 → 周期内免额 → 百分比 × 基数 + 固定费 → 最低额 / 上限 → half-up 取整，精确费用为 0 不套最低额；`evaluate_fee_batch` 按事件时间 UTC 日 / 月 / 年分组重置免额，`select_applicable_fees` 同 id 去重与 stack_group 条件最具体者优先）；`server/pricing.py` 新增 `provider_fee.publish`（落库 `provider_fees`：同 id 版本化、自动关闭上一开放版本、生效期不重叠、provider_id / fee_type / basis / currency 建好不可改、无删除；可与 price / price_rule 混在同一价格类文档但不能与配置类混写；审计写 `pricing_changes` 分类 `price`；纳入 M9.4 二次认证，不要求重载）与只读函数 / 接口 `GET /api/pricing/fees`、`GET /api/pricing/fees/{id}`（?version）、`GET /api/pricing/fees/{id}/versions`（`config.read`，缺表 / 坏 JSON 503 `provider_fees_not_ready`，404 `provider_fee_not_found`，422 `invalid_version` / `invalid_limit`）；试算 `POST /api/pricing/simulate` 支持 `fee_id` / `fee_version` / `fee_basis_micros`（条件读 context，list_cost / monthly_subtotal 未显式给基数时取本次 total_micros、未计价则费用 unpriced，响应带 `fee` 块含基数、免额、费用金额、condition_results 与逐步 explanation）；前端新增 `src/lib/pricingFees.ts`、`ProviderFeeFormSheet.tsx` 与 `/provider-fees`「平台费」页（分组、版本历史、详情 Sheet、发布新版本走确认框与二次认证、无删除入口），侧边栏、变更差异与确认卡文案同步；对话新增读工具 `list_provider_fees`（`config.read`，读 23→24）与写表单 `propose_provider_fee_publish`（`price.write`，写 25→26）；单测新增 `test_provider_fees.py` 15 条（管理面共 180 条）；`check-prices.mjs` 覆盖 OpenRouter 三条平台费 + BYOK 费的发布 / 版本化 / 拒绝 / 只读接口 / 试算最低额与免额与周期 / 页面发布 v3 + 二次认证，`check-permissions.mjs` 与 `check-chat.mjs` 覆盖权限裁剪与对话工具。

积分包与积分账本（V1.2 WP3，2026-12-17）：管理面新增 `server/credit_packs.py`（七个 JSON 配置校验、购买 / 退款规则 `validate_purchase` / `validate_refund_pack`、有效期按 UTC 日历月顺延、只追加账本重放 `replay_ledger` 与固定顺序扣减规划 `plan_credit_deduction`：适用范围更窄 → 优先级更高 → 到期更早 → 成本基础 → 创建时间；\`expire\` 条目只消费已到期批次）；`server/pricing.py` 新增 `credit_pack.publish`（写入 `provider_credit_packs`：版本化、关闭上一开放版本、生效期不重叠、provider_id / kind / currency 建好不可改、无删除）与 `credit_ledger.append`（只追加写入 `provider_credit_ledger`，无修改 / 删除，topup / grant 正、deduct / expire / refund 负、adjust 非 0；审计写 `pricing_changes` 分类 `price`；两者均纳入 M9.4 二次认证、不要求重载、前缀映射 `price.write`），以及只读接口 `GET /api/pricing/credit-packs`、`/{id}`（?version）、`/{id}/versions` 与 `GET /api/pricing/ledger`（返回流水与按事件时点重算的余额快照，缺表 / 坏 JSON 503，404 / 422 校验）；试算 `POST /api/pricing/simulate` 支持 `credits_needed` / `wallet_id`，返回扣减分配、覆盖、缺口、超包豁免（带 `exempt_overage` 的积分包批次）、前后余额与 trace（只读不写账本）；前端新增 `src/lib/creditPacks.ts`、`CreditPackFormSheet.tsx` 与 `/credit-packs`「积分包」页（目录分组 / 版本历史 / 详情 Sheet / 余额快照 / 账本流水 / 发布新版本走二次认证、无删除入口），侧边栏、变更差异与确认卡文案同步；对话新增读工具 `list_credit_packs`（`config.read`，读 24→25）与写表单 `propose_credit_pack_publish`（`price.write`，写 26→27）；单测新增 `test_credit_packs.py` 14 条（管理面共 194 条）；`check-prices.mjs` 覆盖 GLM 三档 / Kimi Extra Usage / MiniMax Credits 发布与版本化、账本只追加与余额重算、试算扣减与超包豁免、页面 v3 + 二次认证，`check-permissions.mjs` 与 `check-chat.mjs` 覆盖权限裁剪与对话工具。

订阅套餐与持有（V1.2 WP4，2026-12-17）：管理面新增 `server/billing_plans.py`（六组配置校验、`quote_plan` 期限与买赠报价、`select_quota_pools` 模型分组选池、`evaluate_plan_quota` 多池同时扣减与缺口、`overage_charge` 超限路径 wait / api_pricing / credit_pack / exempt、`holding_effective_state` 按时点推导持有状态）；`server/pricing.py` 新增 `billing_plan.publish`（写入 `billing_plans`：版本化、关闭上一开放版本、生效期不重叠、provider_id / product_line / currency 建好不可改、无删除）与 `billing_plan_holding.upsert`（写入 `billing_plan_holdings`：引用套餐版本、服务商一致、已有持有不可改服务商 / 套餐 / 版本 / 开始时间；两者均二次认证、审计写 `pricing_changes` 分类 `price`、不要求重载、前缀映射 `price.write`），以及只读接口 `GET /api/pricing/plans`、`/{id}`（?version）、`/{id}/versions`、`GET /api/pricing/holdings`、`/{id}`（缺表 / 坏 JSON 503，404 / 422 校验）；试算 `POST /api/pricing/simulate` 支持 `plan_holding_id` / `plan_window_used`，返回 `plan` 块（额度扣减、窗口剩余、超限金额与 trace；隔离密钥拒绝标准密钥；传 `plan_holding_id` 时跳过 WP3 `credits` 块）；前端新增 `src/lib/billingPlans.ts`、`BillingPlanFormSheet.tsx` 与 `/billing-plans`「订阅套餐」页（目录分组 / 版本历史 / 详情 Sheet / 持有实例 / 发布新版本走二次认证、无删除入口），侧边栏、变更差异与确认卡文案同步；对话新增读工具 `list_billing_plans`（`config.read`，读 25→26）与写表单 `propose_billing_plan_publish`（`price.write`，写 27→28）；单测新增 `test_billing_plans.py` 10 条（管理面共 204 条）；`check-prices.mjs` 覆盖 Kimi 四档 / GLM 个人与团队 / MiniMax Go–Scale 发布与版本化、持有实例登记与不可变字段、试算额度扣减与超限金额 / 等待 / 隔离错误、页面 v3 + 二次认证，`check-permissions.mjs` 与 `check-chat.mjs` 覆盖权限裁剪与对话工具。设计见 `../design/ai-gateway-管理面计价规则与产品计费设计.md` 4.9.9。

上游动态跟踪采集与分析（V1.2 WP5A，2026-12-17）：管理面新增 `server/tracking/` 后端包——`common.py`（UTC 时间、哈希、空白规范化与截断）、`sources.py`（模板 `data_sources` 解析与校验、老模板缺字段兼容、模板同步计划 insert/update/disable、覆盖与自定义来源保护、跟踪范围判断）、`fetcher.py`（https / 回环策略、重定向逐跳校验、超时 / 大小 / 重定向上限、HTML/JSON/XML/纯文本清洗、主机串行限速）、`diff.py`（限长限量变化片段）、`analyzer.py`（对话模型配置复用与日志脱敏、不可信内容提示词隔离、白名单校验、重试一次、规则回退）、`store.py`（来源 / 快照 / 运行与明细 / 待处理提案与证据修订事件 / 快照清理）、`runner.py`（单飞锁、基线、内容未变跳过、变化分析入提案与同逻辑键合并、失败连续三次与解析失败告警）与 `scheduler.py`（`TRACKING_ENABLED` 默认关闭、`TRACKING_DAILY_AT` 默认 03:30、按统计时区判断当日计划时刻）。单测新增 `test_tracking_sources.py` 7 条、`test_tracking_fetch.py` 10 条、`test_tracking_analysis.py` 10 条、`test_tracking_runner.py` 13 条、`test_tracking_api.py` 10 条（管理面共 254 条）。管理面接口新增 `server/tracking/api.py`（`config.read`：`GET /api/tracking/overview` / `providers` / `runs` / `proposals` / `proposals/{id}`；`config.write`：`PUT /api/tracking/providers/{id}`、`PUT /api/tracking/providers/{id}/sources/{source_id}`、`POST /api/tracking/providers/{id}/sources`、`POST /api/tracking/run`；权限路由分类进 `permissions._ACTION_ROUTES`，缺跟踪表 503 `tracking_not_ready`，提案只返回结构化字段与有限证据片段）；`main.py` 加入 `build_tracking_runner`（`TRACKING_ALLOW_LOOPBACK` 开关、告警日志）、启动/关闭生命周期调度任务（`TRACKING_ENABLED` 默认关闭、`TRACKING_DAILY_AT` 按统计时区判断、默认缺省东八区）与 `start_tracking_scheduler` / `stop_tracking_scheduler`；CORS 允许 `PUT`；`check-permissions.mjs` 增补跟踪接口读写权限与开关/来源/提案断言。网关 `provider-presets.json` 为七家模板登记 `data_sources`，`gateway/src/presets.rs` 校验唯一编号、类型枚举、https 与无内嵌凭据、长度与控制字符与最多 32 条（老模板缺字段按空列表兼容，新增 3 条测试）；前端新增 `src/lib/tracking.ts`、`TrackingSourceFormSheet.tsx` 与 `/tracking`「上游跟踪」页（接入方与数据源、运行记录与单源结果、提案列表与详情；WP5B 起支持编辑 / 忽略 / 驳回与按提案预填确认，`config.read`）；新增第 36 支回归 `check-tracking.mjs`（临时管理面与临时库、假官网 / 假模板 / 假模型 + 浏览器，覆盖基线、未变跳过、覆盖保护、自定义来源、LLM 建提案与合并、规则回退、连续失败与解析失败告警、页面与零明文）并加入 `run-checks.sh`。每日调度为单进程前提，多 worker 部署需补数据库锁或独立调度进程。

上游动态跟踪提案与确认（V1.2 WP5B，2026-12-17）：管理面 `server/tracking/store.py` 新增提案编辑、忽略 / 驳回、确认前原子切 `applying` 与收尾（成功 `applied` 记录变更号；失败恢复 `pending`，同逻辑键已有新待处理提案时合并到新提案并把旧提案标 `stale`）；`server/tracking/workflow.py` 按变化类型判权（价格 / 规则 / 套餐 / 积分包 / 平台费 → `price.write`，模型与提醒 → `config.write`）并校验带提案的变更文档（目标操作、价格类操作范围、接入方、生效开始时间）；`server/tracking/api.py` 新增 `PATCH /api/tracking/proposals/{id}`、`POST /api/tracking/proposals/{id}/ignore`、`POST /api/tracking/proposals/{id}/reject`（`permissions._DYNAMIC_ROUTES` 放行、处理器内判权，理由必填，冲突 409 `tracking_proposal_not_pending`）；`main.py` 的 `/api/change/plan` 接受可选 `proposal_id` 并校验，`/api/change/apply` 在写入前切 `applying`、写入后收尾并返回 `proposal`；`/tracking` 详情支持编辑待处理字段、忽略 / 驳回（理由必填）、按提案预填基础价 / 规则 / 套餐 / 积分包 / 平台费 / 接入点表单（五个价格类表单新增 `initial` 与 `effectiveTimes` 入参，字段可编辑）并复用 `PlanApplyDialog`（带 `proposal_id` 与二次认证），列表支持状态筛选；前端新增 `src/lib/tracking.ts` 提案操作接口与 `TrackingDecisionDialog.tsx`，概览页加入「待处理上游变更」卡片（按 `config.read` 裁剪、空状态、最新提案链接）；对话新增读工具 `list_change_proposals`（`config.read`，读 26→27）与写表单 `tracking_proposal_ignore` / `tracking_proposal_reject`（默认 `config.write`，按提案类型动态判权，写 28→30），A2UI 表格与确认框同步；单测新增 `test_tracking_proposals.py` 7 条（管理面共 261 条）；`check-tracking.mjs` 扩展覆盖编辑、错配拒绝、页面按提案预填价格表单确认 + 二次认证 + 版本落库、模型类提案预填接入点表单确认（网关二进制写登记库与重载）、页面驳回、概览卡片与空状态、忽略与失败恢复；`check-permissions.mjs` 与 `check-chat.mjs` 同步工具计数与权限断言。设计见 `../design/ai-gateway-管理面上游动态跟踪设计.md` 与拆分稿 4.7。

V1.2 封版（2026-12-19）：配额与限流、模型可见性、路由与可靠性集中配置、被拒请求记录、告警与通知、账号组织 / 项目绑定、找回密码与安全通知、对话覆盖同步落地。

- **管理库 v7**（`server/v12_schema.py`）：新增 `admin_account_bindings`、`notification_channels`、`alert_rules`、`alert_silences`、`alert_events`、`alert_deliveries`、`password_reset_tokens`；`auth.py` 自动从旧版本迁到 v7。
- **模型组与配额**（`server/catalog_governance.py`）：`GET/POST /api/model-groups`（显示名、简介、是否发布、默认上下文 / 输出上限、排序策略、发布范围 all / selected）；`GET /api/quotas`（策略带当前周期用量、已用百分比与预算执行余量 `remaining` / `over_by`，用量汇总页「预算执行情况」卡片展示余量与超支）、`POST /api/quotas` / `POST /api/quotas/sync-spend`（网关管理令牌错误映射 503 `gateway_auth_failed`；组织 / 团队 / 团队成员 / 项目 / 用户 / 密钥 / Agent 作用域、日 / 月 / 总量、金额 / 令牌 / 请求 / rpm / tpm / 并发、soft / hard、overage_action）；`GET/POST /api/routing-policy`、`POST /api/routes/preview`（网关管理令牌错误映射 503 `gateway_auth_failed`）、`GET /api/denied-requests`；`GET /api/organizations` 带联系人姓名与邮箱；跨库校验（组织 / 项目 / 密钥 / 模型组存在且启用）接进变更预览；前端新增「配额与模型」「被拒请求」页面与密钥可用模型展示 / 弹窗。
- **告警与通知**（`server/alerts.py`）：通知渠道支持 webhook / 飞书 / 企业微信 / 邮件（配置只保存环境变量名引用 `url_ref` / `password_ref`，不存明文 URL 与口令）；默认规则覆盖配额阈值 50% / 80% / 100%、成本异常（日环比、单 key 突增、单价变化）、上游故障（熔断、5xx、首字节恶化）、凭证到期与上游密钥轮换；支持静默窗口、接收角色 / 邮箱、事件去重、投递记录与失败重试（不阻塞写入）；`POST /api/alerts/evaluate` 手工评估；前端新增「告警与通知」页面。
- **账号绑定与数据范围**（`server/bindings.py`）：`GET /api/auth/bindings`、`POST /api/auth/accounts/{id}/binding` / `binding/remove`；外部账号可绑定一个组织或若干项目（`org_admin` / `org_member`），绑定只收窄读取范围、不授予写；权限矩阵 `bound` 数据范围与每次请求跨库校验组织 / 项目启用，失效即按零行 / 无权限失败关闭；用量列表、密钥、组织、主体、字典与变更审计读取按范围过滤；绑定变更写权限审计并投影进变更记录；前端新增「账号绑定」页面。
- **找回密码**（`server/password_reset.py`）：`POST /api/auth/forgot-password`（统一响应防枚举）、`GET /api/auth/reset-password/info`、`POST /api/auth/reset-password/accept`（10 分钟单次令牌、库中只存 SHA-256、重置成功撤销全部会话并写审计）；管理员可通过 `POST /api/auth/accounts/{id}/reset-link` 生成一次性重置链接；改密与管理员重置后发安全通知（走 M11 渠道，失败只告警不回滚）；前端登录页增加「忘记密码」入口与 `/reset-password` 页面。
- **对话覆盖**：新增读工具 `list_quotas` / `list_model_groups` / `list_alerts`（读工具共 33 个）与写表单 `quota_upsert` / `quota_remove` / `model_group_upsert` / `key_set_allowed_models`（写表单共 40 个）；`chat_upsert` 等表单校验器同步。
- **回归与单测**：新增 `server/test_v12.py` 12 条；`check-migrations` / `check-permissions` / `check-dictionary` / `check-keys` / `dev-init-db.sh` 适配新列与新版本；前端纯函数单测与构建保持通过。

对话写覆盖第一批（2026-12-16）：M12.12-A 新增三个写表单——`propose_key_rotate`（密钥轮换：`key.create` + `key.set_expiry`，继承主体/默认项目，宽限期 `min(原到期, 现在+宽限期)`，敏感操作走 M9.4 再认证，明文只在成功时显示一次）、`propose_reload`（表单 → 独立确认框 → `POST /api/gateway/reload`，权限 `reload.run`，沿用重载审计）、`propose_setting_upsert`（`setting.upsert usage.day_offset`，UTC/±HH:MM 校验，预填当前统计时区与日汇总实况，走既有确认卡与自动重载）；`WRITE_KIND_ACTIONS` 增补 `key_rotate → key.write` / `reload → reload.run` / `setting_upsert → config.write`，写表单 11→14；`check-chat` 增补轮换真应用（含一次性明文与 `/api/keys` 落库校验）/重载确认/统计时区预览取消断言，`check-permissions` 增补角色工具裁剪断言；设计见 `../design/ai-gateway-管理面对话写覆盖设计.md`。

对话只读覆盖（2026-12-16）：M12.11 给对话补齐已上线模块的只读工具——新增 `list_circuits` / `list_backups` / `usage_timezone_status`（system.read）、`list_accounts` / `list_permission_matrix`（account.read，仅平台超管）、`list_auth_events`（audit.read，仅完整审计角色，运维/成本管理员在工具清单层被裁掉且直接调用拒绝）；`list_changes` 改用 `main._load_changes` 合并读模型（支持 `category`、来源与角色审计裁剪）；`chat_tools.dispatch` 支持角色感知；A2UI 为新工具补表格；`chat.py` 自检断言 19 个读工具、`check-chat` 覆盖 19 个读工具、`check-permissions` 校验各角色工具裁剪；设计见 `../design/ai-gateway-管理面对话只读覆盖设计.md`。

权限审计视图（2026-12-16）：M9.10 把管理库认证审计里的账号与权限事件（角色变更、账号新建/停用/启用、管理员重置密码、重发邀请、撤销会话）经新增 `server/permission_audit.py` 只读投影成 `category=permission`、`source=admin_auth_events` 的变更记录行，与登记库 `admin_changes`（含网关写入的组织/主体 permission 行）在 `GET /api/changes` 合并并按时间倒序；新增 `category` 过滤与未知分类 422，既有部分审计角色可见性不变；事件写入补齐白名单 detail（不含密码/哈希/令牌）；变更记录页新增分类筛选、来源标签与权限类中文标签；新增 `server/test_permission_audit.py`，`check-permissions.mjs` 与 `check-audit-trail.mjs` 扩展通过；设计见 `../design/ai-gateway-管理面权限审计视图设计.md`。

敏感操作二次验证（2026-12-16）：M9.4 落地再认证机制——管理库升 v4 新增 `admin_reauth_tokens`（只存 SHA-256，凭证 300 秒、一次性、绑定账号 + 会话 + 计划哈希）；`POST /api/auth/reauth` 核对当前密码换 `X-Reauth-Token`（self、独立限流、记 `reauth_success` / `reauth_failed` 审计）；`/api/change/plan` 回 `reauth` 标记，`/api/change/apply` 对 `key.create` / `key.revoke` / `key.set_expiry` / `provider.set_secret` 强制校验凭证；`PlanApplyDialog` 确认区增加当前密码框（错密码留预览、成功后清空）；新增 `server/test_reauth.py` 与第 32 支回归 `check-reauth.mjs`，`check-keys` / `check-health` 适配再认证流程；设计见 `../design/ai-gateway-管理面敏感操作二次验证设计.md`。

对话收尾（2026-12-16）：M12.8 新增管理库表 `chat_turn_logs`（`server/auth.py` 结构版本 2→3 迁移）与 `server/chat_logs.py`（敏感键 / 令牌 / 64 位哈希脱敏后落库，写失败只告警），`POST /api/chat` 每轮在 `finally` 落日志，新增 `GET /api/chat/logs`（`chat.use`，非平台超管只能查本人），重启后可据日志还原会话；M12.9 对话接入方表单移除 `credential_ref` 改按编号自动生成，新增 `provider_set_secret` 密码框表单（`propose_provider_set_secret` / `plan_provider_set_secret`，只回掩码与指纹，`config.write`），`_affected_models` 对换密钥按 id 补全影响面；M12.10 模型请求加 `SYSTEM_PROMPT` 要求配置类请求先出 `propose_*` 表单，`propose_provider_upsert` 支持空 id 出空表单，`fake-llm.py` 对缺系统提示词回 400；`check-chat.mjs` 增补空表单 / 自动凭证变量名 / 密码框零回显 / 日志持久化与脱敏断言，设计见 `../design/ai-gateway-管理面对话收尾设计.md`。

数据库备份与恢复（2026-12-15）：网关新增 `admin backup` / `admin restore`（`VACUUM INTO` 快照、`manifest.json` 清单与 SHA-256、多备份目录、`--plan`、恢复前 pre-restore 备份与失败回滚）；管理面新增 `GET/POST /api/system/backups`（`system.read` / `ops.run`），系统信息页新增「数据库备份」卡片（只读列表 + 平台超管「立即备份」）；新增 `server/backups.py`、`server/test_backups.py`、Rust 单测/`tests/backup.rs` 与第 31 支回归 `check-backup.mjs`。

统计时区第一期（2026-12-15）：登记库 `settings` 表 + `usage.day_offset`（UTC 或固定偏移 ±HH:MM），网关按偏移归日并在重载时同步；usage 迁移 v3 建 `usage_meta`；`admin rebuild-usage-daily` 支持 `--plan` 预览、备份与单事务重建；管理面接口统一返回 `timezone_offset_minutes` / `timezone_label`，口径不一致返回 503 `usage_summary_rebuild_required`；系统信息页新增「统计时区」配置卡（`setting.upsert`，`config.write`），用量汇总页新增统计时区标签与自定义日期，概览 / 健康 / 密钥 / 对话标题改动态时区标签；`check-usage-summary`、`check-migrations` 适配，单测与回归更新。

管理面权限管理（2026-12-15）：在身份认证基础上落地 V1.0 权限管理。`server/permissions.py` 定义权限矩阵（V1.0 时为 7 角色 × 24 动作，现为 8 角色 × 34 动作）、默认拒绝判定、路由分类、写操作与对话工具动作映射（矩阵唯一数据源为 `design/AiGateway-管理面功能清单.xlsx`「角色权限矩阵」，单测逐格比对）；管理库新增 `admin_account_roles`（`ADMIN_DB` 的 `user_version` 1→2 自动加表，回填 bootstrap 账号→`platform_admin`、其他内部账号→`internal_readonly`、外部账号不建角色；读不到权限表失败关闭）。V1.0 可分配内部角色为平台超管 / 运维 / 成本管理员 / 内部只读；外部账号无角色，只保留本人安全操作。账号管理页显示角色、新建可选角色、可改角色（改角色撤销目标全部会话并记审计）；新增只读「权限对照」页；前端按会话权限裁剪侧栏、路由、写按钮与对话面板，无权限路由落到安全设置并显示提示，后端仍逐次强制校验；最后启用的平台超管不可停用或降级，`server.bootstrap_admin` 可作为本机恢复入口。组织 / 项目绑定与 `quota.request` 留 V1.2。
没做：MCP 工具集（对话的工具表已是 JSON Schema，要暴露成 MCP server 时不用重写）；机器令牌、2FA / 通行密钥 / 单点登录、客户门户等按功能清单留 V2.0 / V2.1。

## 校验脚本

### 验收命令

前置：四项都在线——网关 `127.0.0.1:18080`（`scripts/dev-gateway.sh`）、管理面 `127.0.0.1:8788`（`scripts/dev-admin.sh`）、5177 前端开发服务（`npm run dev -- --port 5177 --strictPort`，`check-ui` 依赖，`/api` 代理到 8788），以及按 `scripts/dev-init-db.sh` 重建过的本地联调库；数据库被测试弄脏导致个别检查失败时，先 `scripts/dev-stop.sh` → `scripts/dev-init-db.sh` → 重新起服务。运行前显式导出 `AGW_ADMIN_BASE` 与 `AGW_GATEWAY_BASE` 指向隔离回归环境；缺失、非法或指向保留端口（`8788/8790/8792/18081/18091`，含正式验收 slot）时 `run-checks.sh` 与回归脚本直接拒绝运行。

```bash
cd aigateway-admin
export PATH="/opt/homebrew/bin:$PATH"      # 若 node/npm 不在 PATH（本机 /opt/homebrew/bin）
# 示例为隔离回归环境的非保留端口（8788/8790/8792/18081/18091 会被拒绝）
export AGW_ADMIN_BASE=http://127.0.0.1:18788 AGW_GATEWAY_BASE=http://127.0.0.1:18180

bash scripts/run-checks.sh                 # 验收：默认清单逐支跑，全过输出「全部通过」且退出码 0
bash scripts/run-checks.sh check-ui check-audit-trail   # 只复跑点名脚本（不带 .mjs）
```

它先逐支跑、汇总退出码；每支在独立进程组内运行（超时 5 分钟或收到中断时整组回收并清掉该组的浏览器锁），单支输出放本次运行独立临时目录，退出时删除，失败时打印该支末 20 行。每支开始前用 `scripts/regression-fixtures.json`（与 `dev-init-db.sh` 共用的唯一夹具清单）补齐缺失的种子行、清理 `ms-a-` 前缀临时行。脚本统一经 `scripts/login-helper.mjs` 用本机测试账号 `regress-admin` 登录（首次会在 `.local/db/gw-admin.db` 自动创建该账号），不再需要管理口令；它只导出 `ADMIN_DB`、`GATEWAY_USAGE_SQLITE_PATH`（默认 `$LOCAL/db/gw-usage.db`，可由外部覆盖）与运行态目录，不把口令文件整个 `source` 进去；需要「某变量没设」场景的脚本（如 `check-change-impact` 的裸管理面）会自行排除该变量。
共享运行期辅助在 `scripts/regression-runtime.mjs`：临时服务一律向系统申请动态空闲端口（避开保留端口与本次回归地址），临时库 / 日志 / 截图放每次运行新建的临时目录，退出、失败与 `SIGINT`/`SIGTERM` 统一清理；浏览器启动经 `scripts/browser-runtime.mjs` 与 `verify-app` 共用同机互斥锁（内容记录持有者 PID / 脚本名 / 开始时间，死 PID 或超龄锁自动接管，只对启动超时有限重试），锁目录默认按用户隔离在共享临时目录，可用 `AGW_BROWSER_LOCK_DIR` 覆盖。

身份认证在 `check-authn.mjs`：起临时 uvicorn 与临时 `ADMIN_DB`，覆盖首个管理员 CLI 初始化 / 账号创建 / 一次性邀请（过期、重放、并发只成功一次）/ 登录统一错误与旧共享口令被拒 / 双维限流 / 默认单会话新登录挤旧 / 多会话踢出退出 / 空闲 30 分钟与最长 12 小时过期 / 改密 / 管理员再认证重置 / 强制改密 / 停用启用 / 坏管理库 503 / 审计 / 数据库与日志零明文检索，以及 Playwright 登录页（无共享口令入口）与账号页；既有脚本统一经 `scripts/login-helper.mjs` 用测试账号登录（`regress-admin` 是 bootstrap 平台超管，既有 28 支保持全权）。外部账号改密后业务接口按默认拒绝 403，账号页 UI 校验由平台超管 root 执行。

账号入驻在 `check-onboarding.mjs`：自包含启动临时 uvicorn、临时管理库 / 身份库 / 登记库 / 用量库、本机标准库 `scripts/fake-smtp.py` 接收端、Vite 预览与 Playwright，覆盖平台超管邮件配置 / 测试发送 / 模板预览 / 测试发送 / 保存新版本 / 恢复默认、自助注册策略与域名白名单、白名单外与已有账号防枚举、验证邮件到账号激活与默认开通（角色、组织、团队、项目、模型）、组织邀请创建 / 复制链接 / 邮件投递 / 重发旧链接失效 / 撤销 / 新账号与已有账号接受、组织管理员跨组织拒绝、团队管理员边界与团队邀请、SMTP 中断后的投递失败降级 / 复制链接 / 恢复后重试、注入网关失败后的注册与邀请开通任务失败 / 幂等重试、无权限角色界面裁剪与接口 403、关闭注册后入口隐藏，以及审计事件与数据库 / 身份库 / 日志 / 列表响应的零明文（不打印任何密码、令牌或密钥）。退出时清理全部子进程与临时目录，不依赖常驻服务，也不访问外部邮件服务。

后端与前端验证命令（本机不依赖外网）：

```bash
PYTHON=/path/to/aigateway-admin/.venv/bin/python bash aigateway-admin/scripts/test-backend.sh
PYTHON=/path/to/aigateway-admin/.venv/bin/python bash aigateway-admin/scripts/coverage-backend.sh   # 覆盖率门，下限见 scripts/quality-gate.conf
node aigateway-admin/scripts/check-frontend-pure.mjs                                             # 已纳入 onboarding / invitations 纯函数测试
cd aigateway-admin && npm run lint:gate && npm run build                                         # lint 门：存量告警只许减少
node scripts/check-onboarding.mjs
node scripts/check-authn.mjs
node scripts/check-permissions.mjs
scripts/run-checks.sh
```

用量汇总在 `check-usage-summary.mjs`：临时管理库 + 临时用量库（只放 `usage_daily` 种子、没有 `usage_events` 表，证明汇总不扫明细），覆盖日窗口摘要与 `window_hours` 映射、单维 / 多维 / 过滤 / 截断与合计 / 显式日期聚合、422 参数校验、facets、缺 `usage_daily` 时 503 `usage_summary_not_ready`、成本管理员 / 内部只读可读与外部账号 403，以及 Playwright 验证用量汇总页的表格 / 时间与维度切换 / 侧栏裁剪 / 外部账号重定向；既有的 `check-overview`、`check-health`、`check-chat`、`check-migrations` 与用量种子脚本同步适配日汇总口径。

敏感操作二次验证在 `check-reauth.mjs`：在常驻环境造临时组织 / 主体，验证非敏感计划不要求再认证且换凭证 422、`key.create` 计划标记 `reauth.required`、无凭证 apply 403 且计划不消耗、密码错误 401、凭证跨计划 403 `reauth_scope_mismatch`、正确凭证签发与吊销成功、界面吊销确认框空密码禁用 / 错密码留在预览 / 对密码落库并清空、`reauth_success` 与 `reauth_failed` 审计齐全且审计与日志里没有密码和令牌、管理库只存哈希；`check-keys`、`check-health` 与 `check-providers` 已适配：接口敏感 apply 先换再认证凭证，界面确认框填测试账号当前密码。

数据库备份在 `check-backup.mjs`：起临时管理面 / 临时四个库 / 两个临时备份目录，验证备份列表、`ops` 角色无 `ops.run`、平台超管触发备份、两个目录各一份含四个库的清单、恢复演练 `--plan` 不写目标、`admin restore` 恢复内容并自动留 pre-restore 备份、系统页备份卡片与日志零明文。

权限管理在 `check-permissions.mjs`：起临时 uvicorn、临时 `ADMIN_DB` / 临时身份库与临时登记库，覆盖 bootstrap 平台超管、内部账号默认角色与外部账号无角色、权限矩阵接口 8 角色 × 34 动作、`internal_member` 代表账号（绑定范围动作与 `team.invite` 可见性、跨组织 / 跨团队拒绝、缺权限 403）、各角色代表接口与 403、新入驻 / 模板 / 策略 / 投递 / 开通任务与组织 / 团队邀请路由拒绝、变更文档 ops 动作映射（含未知 op 拒绝）、未登记 `/api/*` 路由默认拒绝、对话工具按角色裁剪（含 M12.12-B 7 个新表单仅平台超管可见、V1.2 WP1 规则读写工具按价格权限裁剪）、改角色撤销旧会话与 `role_changed` 审计、最后平台超管停用 / 降级 409、变更审计与账号审计类别过滤（含 M9.10 权限类合并行、`category=permission` 过滤、未知分类 422、部分审计角色看不到权限类）、数据库 / 身份库 / 日志零明文，以及 Playwright 验证不同角色导航 / 写按钮 / 无权限提示 / 对话入口、只读权限对照页 34 行与变更记录页权限分类筛选 / 来源标签；上游余额与额度查询见 `check-provider-balance.mjs`（四条路由按 `provider_balance.read` 鉴权、成本管理员与内部只读可见、成本管理员仍无 `probe.run`、其余角色 403、无权限角色不请求最新摘要、现有面板摘要与口径文案）。
归属字典与成本中心在 `check-dictionary.mjs`（第 33 支）：临时管理面 / 身份库 / 登记库，覆盖老库兼容（无字典表 / 无 cost_center 时 503 与旧行为）→ `admin migrate --keys` 预览/升级 v5/重复空操作 → Playwright 在「归属字典」页新建应用 / 工具两类条目（v5 曾含项目，v14 起移除项目，项目已走 `projects` 表）、改名、停用 / 启用 → 写入校验 → `key.create` 默认应用 / 工具引用校验（启用可签、停用 / 不存在拒绝、已签发不受停用影响）→ 组织成本中心设置 / 清空 / 启用保留 / 审计差异 → 变更记录页中文标签与零明文。
新功能对应的脚本：接入方图标与品牌色、接入点的多模态与思考档位、组织的新建/改名/停用、缺展示列的老库，都在 `check-display-and-org.mjs`；
主体的新建/改名/停用与恢复、建好后不可改、组织停用后已有主体照常维护、缺展示名列的老身份库，在 `check-subjects.mjs`；
整条里程碑 A 的闭环仍是 `check-milestone-a.mjs`。
`check-subjects.mjs` 和 `check-display-and-org.mjs` 一样会**直接往常驻的身份库和登记库里插、删自己的夹具行**（组织、主体、密钥、测试接入点），跑完清掉；
它的临时端口 8795 与 `check-sidebar-status` 相同，所以只能串行跑（总入口本来就是逐支串行）。
虚拟密钥的签发（明文只出现一次）、列表、到期即 401、吊销立即 401、校验类拒绝、重放不重签、明文零留存、老库与「网关看不到到期列就拦」，
对话面板在 `check-chat.mjs`：用 `scripts/fake-llm.py` 当假模型（按消息里的关键词选剧本：密钥 / 用量 / 表单 / 失败），起临时管理面（8785），断言流式文本、密钥表格（不含哈希）、用量图表与明细、表单提交打开预览确认（取消后无副作用）、模型 500 时错误可读、窄屏不溢出、页面与日志里都没有测试密钥；
2026-12-13 起还逐个触发读工具与写表单（消息里写 `CALL <工具名> <JSON>`，假模型照着调；M12.11 后覆盖 19 个读工具与 11 类写表单，M1.4 后覆盖 `list_dictionary` 与 `dictionary_upsert` / `dictionary_disable`，读 20 / 写 23），并断言确认卡三项齐全、取消后组织/主体/密钥数量不变、停用主体的表单预填仍是「否」、签发密钥的卡片写明「不涉及模型组」；
2026-12-16 起还覆盖 M12.12-A 三个新写表单：密钥轮换表单提交后生成 `key.create` + `key.set_expiry` 两条 ops、确认框出现再认证密码框、填当前密码真应用后新明文只在面板出现一次且关闭即消失、`/api/keys` 验证旧 key 到期与新 key 落库；重载表单提交打开确认框并真调重载接口显示「已重载」；统计时区表单填 `+09:00` 提交生成 `setting.upsert usage.day_offset` 并打开统计设置确认卡、取消不落库；
2026-12-16 起还覆盖 P3 对话收尾：自然语言「帮我新建接入方」直接出空表单（不含凭证变量名字段、目录四列齐全、提交后自动带 `CHAT_NEW_PROVIDER_API_KEY`）、`propose_provider_set_secret` 密码框表单（计划请求带密钥但确认卡 / 响应 / 页面不回显、取消后清空）、`GET /api/chat/logs` 每轮日志（工具调用 / 错误 / 诊断齐全，提问里的模拟密钥脱敏，日志 / 管理库 / 管理面日志零明文）；
2026-12-16 起还覆盖 V1.1-A：`list_dictionary` 读工具、`propose_dictionary_upsert` / `propose_dictionary_disable` 表单触发与取消、`propose_org_upsert` 成本中心字段（夹具身份库已含 `dictionary_entries` 与 `cost_center`）；
2026-12-16 起还覆盖 V1.2 WP1：`list_price_rules` 读工具、`propose_price_rule_publish` 表单（规则 JSON 文本域，提交拼 `price_rule.publish`）触发与取消，断言读 22 / 写 25；
2026-12-16 起还覆盖 M12.12-B：账号创建表单 → 确认框 → 一次性邀请链接（关闭即消失，重发邀请后旧链接失效）→ 接受邀请激活 → 改角色 → 停用 → 启用 → 重置密码（先错管理员密码留确认态，再正确成功后清空密码、账号强制改密、页面/存储/日志无明文）；立即备份表单 → 确认框 → 临时备份目录生成带 manifest 的包，取消不新增，备份目录只读时显示失败并可重试成功；收尾删除测试账号行；
2026-12-14 起还模拟上游把工具调用写成 DSML 标记漏进正文（标记切碎跨块）：能解析的要代为执行并再出一张密钥表格，
解析不出来的要提醒重发、重发后调通 `gateway_status`，两种情况面板上都不出现标记、也不出现「没能执行」。
迁移在 `check-migrations.mjs`：迁移建的库与建库脚本建的库逐表列集合一致（身份库 keys v6 含 `dictionary_entries`、`organizations.cost_center` / `contact_name` / `contact_email` 与 `virtual_keys.allowed_models`）、预览不写库、重复跑空操作、迁移时间进 `/admin/schema`（不需要常驻环境，端口 18093）。
在 `check-keys.mjs`：它照 A 阶段演示判据第 1 条走——外部组织和主体经接口新建，签发、调通、用量事件页看得到这次调用、吊销后 401；
同样会往常驻的身份库和登记库里插、删自己的夹具行，另起一个指着老库的临时网关（18089）和临时管理面（8796）。脚本输出里不打印明文，只打印长度和出现次数。
2026-12-15 起还覆盖轮换：预览两条改动、确认后新 key 可用、旧 key 宽限期内仍通且到期时间落库、明文只出现一次、轮换弹窗可打开且取消不落库。
熔断页与概览页在 `check-health.mjs` / `check-overview.mjs`：前者经真实变更文档临时建接入点 + 密钥，打几次死端口把熔断器打开，断言 `/api/gateway/circuits` 字段、只读与 `/health` 页面；后者断言概览各块、快捷入口、侧栏无「未实现」，并把用量汇总接口拦成 503 验证分块降级。

Playground 在 `check-playground.mjs`：起临时 uvicorn + 真实网关 + 本地假上游（按接入点协议分 Anthropic `/v1/messages`、OpenAI `/chat/completions`、OpenAI `/responses` 三条原生路径）+ 临时登记库 / 身份库 / 用量库，浏览器直连网关（`GATEWAY_CORS_ORIGINS` 指向临时管理面），覆盖系统配置带入网关地址、拉取 `/v1/models` 与思考档位元数据（`/api/playground/models`）、Anthropic 流式（思考深度 max）、OpenAI Chat 非流式（关闭思考）、OpenAI Responses 流式（思考深度 high）、上游请求体里的思考参数、用量追踪卡、上游 500 错误文案、取消流式、调用片段、多轮上下文、对比模式（双协议并排 + 各自追踪）、发送前路由/配额预检（`/api/playground/preflight`）、签发卡「带入 Playground」、被拒记录追踪（401 原因）、费用估算（按测试价格表）、存储 / URL / 日志 / 用量事件零明文密钥与提示词；纯函数断言在 `tests/frontend/playgroundProtocols.test.mjs`、`playgroundHandoff.test.mjs` 与 `playgroundTrace.test.mjs`。

`check-ui` 原属原型期脚本，2026-12-17 已补齐登录步骤（`loginAdmin`）并按当前界面校准选择器（`Sheet` 关闭按钮以 `data-slot="sheet-close"`/可访问文本 `Close` 识别，输出新增 `heading`），现已加入 `run-checks.sh` 默认清单（默认清单共 46 支）；它对着 5177 前端开发服务（`/api` 代理到 8788）跑，运行前需先启动该服务。

`check-pricing-lookup` 覆盖 M3.4 / M2.7：临时 uvicorn + 临时管理库 / 登记库，验证管理库 v8 与别名 / 绑价读接口、试算 `lookup` 轨迹（别名换算、接入点绑价优先、未计价）、页面三个页签的新建 / 停用 / 绑定 / 解绑表单与二次认证、1280 宽度三页签无横向溢出。



`check-system-usage-health` 覆盖 M0.6 / M13.4：系统信息页「事件通道健康」与「容量与性能」两张卡与 `/api/system/usage-health` 一致；用路由拦截构造丢弃 / 缺失模型 / 写入失败 > 0，断言对应行高亮，以及网关不可达时的降级展示与 1280 不溢出。

`check-unsaved-close` 覆盖表单未保存关闭确认（缺口 8）：改过字段后按 Esc / 点右上角 × / 点底部「取消」都先弹「放弃未保存的修改？」，点「继续编辑」留在表单且内容还在、点「放弃修改」才关，重新打开是干净表单；没改过时按 Esc 直接关。对着 5177 前端服务跑（1440 视口避免 Agent 抽屉挡交互），同样依赖 `scripts/run-checks.sh` 默认清单环境。

其余 5 支仍是原型期遗留（`check-routes`、`check-gateway-state`、`check-drawer`、`check-agent-default`、`check-agent-close`），不进默认清单：它们对着 5177 前端开发服务器和假网关 8787 跑，选择器与登录方式仍停留在原型阶段（2026-12-12 实测仅 `check-routes` 能跑完，且只打印不断言），启用前需先重写或删除。

`check-audit-trail` 对 `/changes` 页文案的等待已改为显式等待 + 最多 3 次重登重试，避免同账号多上下文登录触发 `MAX_SESSIONS_PER_ACCOUNT=1` 挤掉会话后偶发超时。

`check-system-version` 比的是二进制里的构建提交号和网关仓库当前的提交：二进制不是从当前源码编出来的，它就会报不一致，这是它的用意。
