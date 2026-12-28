# 整体架构

系统分几层、每层有哪些模块、模块之间谁依赖谁、为什么这样拆。这份文档回答“系统长什么样、为什么这么拆”，不回答“这个改动怎么做”（那是 [design.md](design.md)）和“用户要什么”（那是 [requirements.md](requirements.md)）。代码是事实来源，本文只写代码里看不出来的意图和约束。

## 系统总览

企业内部 AI 资源控制平面：同事用虚拟密钥调大模型，请求统一经过网关；网关负责身份解析、选路、失败换家、重试/超时/熔断、配额限流、用量统计与模型可见性；管理面在网页上管理组织、用户、团队、项目、密钥、接入方、计价、上游跟踪、告警和审计。

```text
客户端（虚拟密钥）
   │
   ▼
数据面 gateway/（Rust，请求路径）
   ├─ 入口：/v1/messages、/v1/chat/completions、/v1/responses、/v1/models
   ├─ 转换：chat/、responses/（各自独立，不共享转换逻辑）
   ├─ 选路：router、registry、circuit
   ├─ 传输：upstream
   └─ 观测：usage、observe、stream_finish
   │
   ▼
上游模型服务（DeepSeek、Anthropic、OpenAI 兼容等）

管理面 aigateway-admin/（Python FastAPI + React，控制面）
   ├─ 会话：账号密码登录换服务端会话（HttpOnly Cookie）
   ├─ 代理：浏览器不持有网关管理令牌，由管理面服务端注入
   ├─ 托管：生产环境一个进程同时服务 dist/ 与 /api
   └─ 写入：/api/change/* → 子进程调网关二进制 admin apply → 落库 → 重载

存储（四个 SQLite 库，各自独立）
   ├─ 登记库 gw-reg.db：接入方、接入点、模型组、选路、变更审计
   ├─ 身份库 gw-keys.db：虚拟密钥、组织、用户、团队、项目、Agent、归属
   ├─ 用量库 gw-usage.db：用量事件、日汇总、被拒请求
   └─ 管理库 gw-admin.db：账号、会话、邀请、权限、认证审计
```

## 数据面（Rust）

请求路径全是 Rust，Python 不进请求路径。单 crate，模块按主题切分，主题之间只通过写明的接口交互。

### 入口层

- `messages.rs`：Anthropic Messages 原生直通，请求与响应逐字节原样，不解析、不改写 body。
- `chat/`：OpenAI Chat Completions 入口，只做接线（鉴权 → 归属 → 读 body → 解析校验 → 熔断 → 转换 → 发送 → 分流响应）。
- `responses/`：OpenAI Responses 入口，同样只做接线。
- `models.rs`：`GET /v1/models` 对外模型目录。

入口不重复实现协议语义，协议映射在同目录纯函数模块里。

### 转换层

- `chat/convert.rs`、`chat/stream.rs`：Chat 协议转换与流式处理。
- `responses/convert.rs`、`responses/stream.rs`：Responses 协议转换与流式处理。
- `convert_common.rs`：两条转换链路共享的 Anthropic 侧转换积木。
- `wire/`：共享线上形状（Anthropic 类型、错误信封、诊断、分帧、出站请求头、URL 遮蔽、Unix 秒）。`wire` 不依赖任何入口模块，`chat/` 与 `responses/` 互不依赖，都只向下依赖 `wire`。

两条转换链路独立演进，不抽公共基类；共享的只是 wire 层的类型与工具。

### 选路与传输层

- `router.rs`：候选部署 → 过滤（熔断）→ 全局默认顺序 → 逐个尝试。不做协议转换，不解析请求体。
- `registry.rs`：登记快照、内容哈希、选路顺序的唯一真相源。
- `circuit.rs`：熔断器三态与半开名额守卫，RAII 归还。
- `upstream.rs`：上游请求构造、ClientProfile、发送与重试。
- `forward.rs`：直通链路的分流响应。

### 观测层

- `usage/`：用量事件提取、旁路投递（有界 `try_send`，满则丢弃并计数）、SQLite 写库。
- `observe.rs`：日志初始化、`/healthz`、启动日志、请求观测记录。
- `stream_finish.rs`：流式收尾的共享实现（观测行 + 用量事件 + 熔断名额归还）。

观测走旁路，不阻塞主路径；一次调用一个 `CallRecord`，最后一次性落事件。

### 治理与身份层

- `identity/`：虚拟密钥解析、身份同步、存储端口。语义层只认 `identity/port.rs` 的 `KeyStore` 接口，不关心下面是什么存储。
- `governance.rs`：配额限流。
- `auth.rs`：客户端鉴权与管理令牌鉴权。
- `admin.rs`、`admin_apply/`：管理接口与变更应用（快照、重载、schema、配置、审计）。

### 装配层

- `main.rs`：装配点，不含业务。路由：`/healthz`、`/admin/*`、`/v1/models`、三个转换入口。
- `app.rs`：三条入口共用的应用状态与请求上下文。依赖单向：`app` 只认 config / identity / schema / usage / circuit / registry，不认识任何入口与协议。
- `config.rs`：配置加载与环境变量声明。
- `migrate.rs`、`migrate/`：库迁移。
- `backup.rs`：备份与恢复。

## 管理面（Python FastAPI + React）

管理面只做“谁在改、改什么、要不要确认”，不进请求路径。生产环境一个进程同时服务 `dist/` 与 `/api`。

### 会话与代理

- 会话：账号密码登录换服务端会话（HttpOnly Cookie），所有 `/api/*` 挂在会话后。
- 代理：浏览器不持有网关管理令牌，转发时由管理面服务端注入。
- 托管：生产环境一个进程同时服务 `dist/` 与 `/api`。

### 按领域分包

- `core/`：DB 连接/列探测、时间、结构常量等共享基础。
- `auth/`：身份认证、会话、权限矩阵、账号绑定与找回密码。
- `onboarding/`：系统邮件与模板、自助注册、统一邀请、默认开通任务、外部身份绑定、企业单点登录。
- `pricing/`：价格表、规则集、平台费、积分包、订阅套餐、试算与计价引擎。
- `chat/`：对话通道（表单、预填、校验、工具、A2UI、日志）。
- `subscriptions/`：订阅服务、成本分摊与模板。
- `tracking/`：上游动态跟踪。
- `usage/`：用量汇总与查询。
- `system/`：网关代理、系统/变更路由、告警、备份与治理。
- `main.py`：装配入口。

### 写入链路

写入只有一条路：前端 → 管理面 `/api/change/*` → 子进程调网关二进制的 `admin apply`（stdin 变更文档 / stdout 报告 / 退出码）。管理面从不直接写登记库，校验与落库都在 Rust 里，和读路径共用同一批函数，所以“管理面接受的行，网关一定读得出来”。

## 存储

四个 SQLite 库，各自独立，按职责分离：

| 库 | 职责 | 读写方 |
| --- | --- | --- |
| 登记库 `gw-reg.db` | 接入方、接入点、模型组、选路、变更审计 | 网关读写；管理面只读 |
| 身份库 `gw-keys.db` | 虚拟密钥、组织、用户、团队、项目、Agent、归属 | 网关读；管理面通过网关二进制写 |
| 用量库 `gw-usage.db` | 用量事件、日汇总、被拒请求 | 网关写；管理面只读 |
| 管理库 `gw-admin.db` | 账号、会话、邀请、权限、认证审计 | 管理面独占读写，网关不读 |

## 部署

三套环境，端口、数据目录、变量文件、镜像标签各自独立：

- 本机联调：进程方式，网关 18080、管理面 8788，数据在 `.local/db/`。
- 测试：容器方式，网关 18081、管理面 8790，镜像 `:test`，数据在 `.local/test/data/`。
- 生产：容器方式，网关 8080、管理面 8788，镜像 `:v<版本>`，数据在 `.local/prod/data/`。

另有单容器试跑 `compose.yaml`，只起网关一个容器，用于快速验证镜像和 `/healthz`，不是发布环境。详见 [environments.md](environments.md)。

## 依赖方向与模块边界

- `wire/` 在最底层，不依赖任何入口模块。
- `chat/` 与 `responses/` 互不依赖，都只向下依赖 `wire`。
- `app.rs` 只认 config / identity / schema / usage / circuit / registry，不认识任何入口与协议。
- 管理面不直接写登记库，写入走网关二进制。
- 观测走旁路，不阻塞主路径。
- 跨主题共享的定义只定义一次。

## 设计原则如何映射到架构

| 原则 | 架构落点 |
| --- | --- |
| Python 不进请求路径 | 数据面全是 Rust；管理面只做控制面 |
| 转换与上游适配分开 | 转换在 `chat/`、`responses/`；出站与客户端配置在 `upstream.rs` |
| 依赖单向 | `wire` 不依赖入口；`app` 不认识入口与协议 |
| 观测旁路 | `usage/sender.rs` 有界 `try_send`，满则丢弃并计数 |
| 一次调用一个记录 | `usage/mod.rs` 的 `CallRecord` 收尾生成唯一一条 `UsageFact` |
| 资源 RAII 归还 | `circuit.rs` 的 `HalfOpenPermitGuard`、`stream_finish.rs` 的 `StreamFinish` |
| 身份语义与存储分离 | `identity/port.rs` 只定义存储读端口 |
| 管理面不直接写库 | 写入走 `/api/change/*` → 网关二进制 `admin apply` |

## 关键决策（ADR）

| 决策 | 选择 | 理由 |
| --- | --- | --- |
| 数据面语言 | Rust | 请求路径性能与类型安全；单 crate 简化部署 |
| 管理面框架 | FastAPI + React | 控制面交互密集，Python 生态适合快速迭代 |
| 存储 | 四个 SQLite 库 | 按职责分离，避免跨库耦合；单实例足够 |
| 实例形态 | 单实例 | 企业内部规模，无需分布式 |
| 身份模型 | 虚拟密钥 + 组织/用户/团队/项目/Agent | 团队第一位；`tenant`、`Subject` 是旧模型内部实现 |
| 写入方式 | 管理面子进程调网关二进制 | 校验与落库都在 Rust，读写共用同一批函数 |
| 观测方式 | 旁路投递 | 不阻塞请求路径 |
| 部署方式 | 本机容器 + 三套环境 | 端口、数据、变量文件各自隔离 |

## 与其它文档的关系

- 需求写法：[requirements.md](requirements.md)
- 单个改动设计：[design.md](design.md)
- 各层编码规范：[conventions/README.md](conventions/README.md)
- 流程步骤：[workflow.md](workflow.md)
- 参考实现与历史资料：[references/README.md](references/README.md)（参考实现只作对照，不是架构或正确性依据；代码是事实来源）
- 环境与发布：[environments.md](environments.md)、[release.md](release.md)
