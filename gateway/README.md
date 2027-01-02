# AiGateway 数据面

企业内部 AI 资源控制平面的数据面：接收三种主流协议、按登记选路、转发到上游模型服务，并把每次请求的用量记成事件。

单一 Rust crate，无 Python 依赖，请求路径上不跑脚本。

改动前先读 [docs/conventions/rust.md](../docs/conventions/rust.md) 与 [docs/conventions/clean-code.md](../docs/conventions/clean-code.md)。

## 能力清单

括号内是配置项与默认值；标「固定」的是代码常量，没有配置入口。

### 接入与边界

- 提供三种入口协议：`/v1/messages`、`/v1/chat/completions`、`/v1/responses`
- 校验请求体上限并拒绝（413）—— 固定 64 MiB
- 解压 gzip / deflate 并限制解压后体积与压缩比 —— 固定 50 MiB、比值 200
- 剥离 hop-by-hop 头与网关自有头 —— 固定清单
- 强制上游 `Accept-Encoding: identity` —— 固定
- 按白名单回写响应头并追加 `x-request-id` —— 固定清单
- 透传 3xx 的 `Location`

### 鉴权与身份

- 接受 `Authorization: Bearer` 与 `x-api-key`，同时提供时 Bearer 优先
- 常量时间比对静态 token（`GATEWAY_TOKEN`，必填）
- 解析虚拟 key 到 tenant / 用户 / 团队 / 项目 / Agent / 组织，逐层失败关闭校验（`GATEWAY_KEYS_STORE`，默认不启用；身份库 keys v14 新模型）
- 支持三个可选默认归属：项目、应用、工具；封禁密钥返回 `key_blocked`
- 未支持 Redis 存储（接缝在，选中即启动失败）

### 三协议与转换

- 声明每个接入点的原生协议：`anthropic_messages` / `openai_chat` / `openai_responses`
- 原生面整条链路直通：请求体与响应体（含 SSE）原样转发
- 转换面把 Chat / Responses 双向映射到 Anthropic Messages；Anthropic Messages 与 OpenAI Responses 入口还可转换到 `openai_chat` 上游（Responses 经 Anthropic 轴两跳）
- OpenAI Chat 上游双向转换：请求（system / 图片 / 工具与 `tool_choice` / 思考字段丢弃留痕）与响应（非流式与 SSE，含用量换算与错误信封），转换链保留上游原始事件供用量提取
- 支持工具调用双向映射、`stop` → `stop_sequences`
- 思考控制转换：Chat `thinking.type` + `reasoning_effort`、Responses `reasoning.effort` → Anthropic 兼容 `thinking` + `output_config.effort`（别名归一化；`none` / `disabled` 关闭；认不出记 `reasoning_config_ignored`）
- Chat 入口缺省补 `max_tokens` —— 默认 4096（`GATEWAY_CHAT_DEFAULT_MAX_TOKENS`）
- 剥离模型名末尾的 `[1m]` 客户端标记
- 内容安全拒答映射为 `content_filter` / `incomplete`
- 未支持 Chat 入口转 `openai_responses` 上游


### 登记与选路

- 管理接入方、模型名、接入点三者的登记（`GATEWAY_REGISTRY_SQLITE_PATH`，默认不加载）
- 支持接入点声明协议与地址前缀
- 按 `priority` 做全局默认顺序（固定规则：降序，同值按 id）
- 按「模型名 + 入口协议」过滤，原生优先、可转换兜底（同协议 → 任意入口到 Anthropic Messages → Anthropic Messages / Responses 到 OpenAI Chat）
- 支持接入点级故障转移：失败换下一家；故障转移开关、是否允许跨服务商与候选顺序由登记库 `settings.routing.policy` 配置（重载生效，未配置沿用默认）
- 超时与重试集中在登记库 `settings.upstream.timing`（连接 / 等待响应头超时、最大重试次数），熔断阈值与冷却集中在 `settings.circuit.policy`（重载生效；环境变量仍作兜底）
- 熔断按接入点分键 —— 默认阈值 5、冷却 30000 ms、半开成功 2、半开名额 1（`GATEWAY_CIRCUIT_*`，可被 `circuit.policy` 覆盖）
- 校验接入点地址必须 https（http 仅 loopback）
- 未支持排序预设（质量 / 成本 / 性能）
- 未支持改写请求体里的 `model`

### 模型可见性与配额（V1.2）

- 模型可见性（M3.3 / M4.7）：登记库 `model_groups` / `model_group_visibility` 控制模型组是否对外发布及可见组织，身份库组织 / 团队 / 项目三级 `models` 名单与 `virtual_keys.allowed_models` 叠加控制可用模型（空或缺省不限、`*` 放行）；不可见按模型不存在处理（404）
- 模型列表 `GET /v1/models`（V1.2.1）：按密钥可见模型列出当前快照已加载且有可用部署的模型组（组织发布矩阵 × `allowed_models`，不暴露未发布、无接入点、停用接入点或凭证缺失导致无可用部署的组）；带 `anthropic-version` 请求头返回 Anthropic 形状，否则返回 OpenAI 形状，401 错误信封同步切换；单上游模式返回空列表；列表请求不产出用量事件，只写一条请求观测
- 配额与限流（M4.5 / M6）：登记库 `quota_policies` 支持组织 / 团队 / 团队成员 / 项目 / 用户 / 密钥 / Agent 作用域、`day` / `month` / `total` 周期、金额（micros）/ 令牌数 / 请求数 / 并发上限与 `rpm` / `tpm`，请求时逐层同时检查
- 软限（`limit_mode=soft`，默认）只计数不拦截；硬限且 `overage_action=reject` 才返回 429 `rate_limit_error`（`rate_limited` / `quota_exceeded`）；判定异常一律放行（fail-open）
- 配额计数在进程内近似统计（令牌数在请求收尾回填）；管理面可通过 `POST /admin/quota-spend` 同步金额消耗，`GET /admin/quota-usage` 查询当前计数
- 选路预演 `POST /admin/route-preview`：输入模型名与归属返回命中接入点与理由，不发真实请求
- 未支持降级到便宜模型（`overage_action=downgrade` 仅预留字段）

### 上游余额与额度查询（V1.6.2 / V1.6.3 / M2.6）

- 管理接口 `POST /admin/providers/{id}/balance`：守卫同其它 `/admin/*`（`GATEWAY_ADMIN_TOKEN`；未配置管理令牌 404 `admin_surface_disabled`，错令牌 401）；未配置登记库 404 `registry_not_configured`，登记库读不了 503 `registry_unreadable`，接入方不存在 404 `provider_not_found`。请求体可选 `{"refresh": false}`，空体等价 `false`；非法 JSON / 非对象 / `refresh` 不是布尔返回 422 `invalid_request`；未知字段忽略，不接受调用方指定 URL、header 或凭证。所有响应带 `Cache-Control: no-store`。
- 模板 `balance` 声明（`gateway/provider-presets.json`，随二进制发布，`GET /admin/presets` 只读暴露）：`status=supported` 必填 `adapter`、`parser_version`（只接受 1）、`url`、`auth`（`bearer` / `raw_authorization` / `x_api_key` / `none`），可选固定 `headers`（白名单 `accept` / `content-type` / `accept-language` / `user-agent` / `anthropic-version`，最多 5 项）、`timeout_ms`（1000–15000，默认 5000）、`max_response_bytes`（1024–262144，默认 65536）、`experimental`、`currency_hint`。`status=unsupported` 只带 `reason`（`requires_admin_key` / `requires_cloud_credentials` / `no_public_api` / `inference_key_not_accepted` / `custom_required`），不得同时声明支持字段；模板省略 `balance` 按不支持（`no_adapter`）处理。
- 固定模板地址：出站 URL 只取模板声明的 `https://` 地址，拒绝 http、回环 / 私网、IP 字面量、内嵌用户名密码与 `{base_url}` 占位符；请求不接受调用方指定地址。
- 凭证边界：网关从登记库读接入方自己的凭证（`stored` 密文在网关进程内用 `AGW_KEK` 解密，或环境变量引用），只在出站请求里组成 `Authorization` / `x-api-key` 头。凭证不离开网关，不写入响应、日志或缓存；缓存键只用接入方、模板、适配器、解析器版本、URL 与凭证指纹。管理面不解密凭据。
- 出站安全：复用独立的 `NoRedirect` 客户端，不跟随 3xx（3xx 按上游 HTTP 错误处理）；总超时包住连接、响应头与读体；响应体流式读取到 `max_response_bytes` 即中止；只解析白名单字段，不保留原始响应。
- 统一信封：`{provider_id, preset_id, ok, status, adapter, parser_version, experimental, fetched_at, cached, balance:{items}, quota:{pools}, reason, error, upstream_status}`。`status=ok` 返回货币余额项（按币种分别列出，不换算）与订阅套餐额度池（百分比窗口、已用 / 剩余与重置时间）；`status=unsupported` 是正常语义（`ok=true`、`fetched_at=null`、两个列表为空、`adapter=null`），不请求上游。
- 稳定错误码：`credential_unavailable`（409，凭证缺失或密文不可解）、`balance_unreachable`（502，DNS / 连接失败）、`balance_timeout`（504）、`balance_http_error`（502 + 上游 `status`，非 2xx / 3xx）、`balance_response_too_large`（502）、`balance_invalid_json`（502）、`balance_parse_failed`（502，字段缺失 / 非法数值 / 业务码失败；套餐接口确认无有效套餐时返回 `status=unsupported` + `reason=no_active_plan`）；模板配置在运行时非法返回 500 `balance_config_invalid` / `presets_invalid`。错误体只含稳定码与可选 `status`，不含上游 URL、原始正文或密钥。
- 缓存与并发：进程内 TTL 缓存 30 秒（最多 256 条，只缓存 `status=ok`），命中返回 `cached=true` 且 `fetched_at` 为首次抓取时间；`refresh=true` 绕过缓存，成功后覆盖；失败不写缓存、不覆盖上次成功结果。同一接入方并发查询串行化，全局同时出站上限 8。
- 失败开放：余额查询是只读旁路，不写用量事件、不碰熔断器、不改选路 / 配额 / 接入方启停，也不因余额为 0 自动停用接入方；失败只影响本次响应。
- 零泄露：响应、错误与日志不出现上游主机名、URL、密钥、密文或原始响应正文。
- 8 个编译期适配器：`deepseek_balance`、`openrouter_credits`（两者非实验性）；`moonshot_balance`、`siliconflow_balance`、`zhipu_balance`、`zhipu_coding_quota`、`minimax_coding_quota`、`kimi_coding_quota`（实验性）。实验性适配器的上游端点与字段来自参考实现，尚未逐家真钥验收；需要下线时把模板改成 `unsupported`，不需要改代码。
- 15 个内置模板覆盖：支持 8 个——DeepSeek、OpenRouter、Moonshot、SiliconFlow、智谱余额、智谱 Coding Plan、MiniMax M Plan、Kimi Coding Plan；不支持 7 个并带原因——OpenAI `requires_admin_key`、Anthropic `inference_key_not_accepted`、DashScope / 火山引擎 `requires_cloud_credentials`、MiniMax 标准 API 与 `minimax-cn`（MiniMax 国内版）`no_public_api`、custom `custom_required`。
- MiniMax 国内版与国际版模板：国内版 `minimax-cn`（MiniMax 国内版）指向 `api.minimax.cn`，国际版 `minimax`（MiniMax 国际版）指向 `api.minimax.io`；两者域名不同，密钥需与版本匹配使用（国内 Key 用国内版模板、国际 Key 用国际版模板），错配时获取模型会返回上游认证失败。
- 测试：`gateway/src/presets.rs` 模板校验单测、`gateway/src/balance/parsers.rs` 适配器解析单测、`gateway/src/balance/mod.rs` 出站 / 缓存 / 并发单测，`gateway/tests/admin_provider_balance.rs` 集成测试（守卫、错误码、统一信封、零泄露、`Cache-Control: no-store`、失败不影响熔断 / 用量 / 启停）。
- 设计口径见 `design/ai-gateway-管理面上游余额与额度查询设计.md`。

### 响应与用量

- 透传原生面响应（非流式与 SSE 逐帧）
- 转换面逐事件转换响应与流
- 按三种协议分别提取 token（非流式 + 流式）
- 归属合并并产出 `UsageFact`，含命中的接入点 id
- 有界队列旁路投递 —— 容量 1024，上限 65536（`GATEWAY_USAGE_QUEUE_CAPACITY`）
- 选路日志与 `UsageFact` 可用 `request_id` 逐条关联

### 观测与运维

- 输出请求级结构化日志（request id、耗时、首字节、outcome）
- 提供 `/healthz`
- 支持 SIGTERM / SIGINT 优雅关闭
- 启动校验配置，失败退出码 2 且只报变量名
- 密钥类型化脱敏，`Debug` 不泄露
- 被拒请求记录（M9.3）：401 / 413 / 415 / 429 写入用量库 `rejected_requests`（来源地址、UA 摘要、脱敏前缀与原因，不落请求体与明文）
- 管理接口：`GET /admin/quota-usage`、`POST /admin/quota-spend`、`POST /admin/route-preview`、`POST /admin/providers/{id}/models`、`POST /admin/providers/{id}/balance`、`GET /admin/routes`、`GET /admin/circuits`

## 明确不做

- 计费、结算与发票（配额只记用量与限额，不算 cost_usd）
- 内容安全、降级到便宜模型（只预留决策位）
- 管理面 UI、`count_tokens`
- 场景判定、多副本状态共享（配额计数在进程内，重启清零）

## 配置

| 变量 | 默认 | 说明 |
|---|---|---|
| `GATEWAY_LISTEN_ADDR` | `127.0.0.1:8080` | 监听地址 |
| `GATEWAY_UPSTREAM_BASE_URL` | `https://api.deepseek.com/anthropic` | 单上游兜底基址；https，或回环监听加开关且主机为回环地址的 http |
| `GATEWAY_TOKEN` | 必填 | 客户端凭据 |
| `DEEPSEEK_API_KEY` | 必填 | 上游密钥；与 `GATEWAY_TOKEN` 不得相同 |
| `GATEWAY_UPSTREAM_ALLOW_HTTP` | 不设 | 仅在监听 loopback 且上游主机为 loopback（`localhost`、`127.0.0.1`、`::1`）时允许 http 上游 |
| `GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS` | 5000 | 连接超时 |
| `GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS` | 60000 | 等响应头超时 |
| `GATEWAY_UPSTREAM_MAX_RETRIES` | 1 | 仅在没拿到响应头时重试 |
| `GATEWAY_KEYS_STORE` | 不设 | `sqlite` / `redis`（后者未实现） |
| `GATEWAY_KEYS_SQLITE_PATH` | 选 sqlite 时必填 | 身份库 |
| `GATEWAY_REGISTRY_SQLITE_PATH` | 不设 | 登记库；不设即全部走单上游。库内 `base_url` 必须 https，http 仅 loopback |
| `GATEWAY_USAGE_QUEUE_CAPACITY` | 1024 | 用量队列容量，上限 65536 |
| `GATEWAY_CIRCUIT_FAILURE_THRESHOLD` | 5 | 连续失败多少次开熔断 |
| `GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS` | 30000 | 冷却时长 |
| `GATEWAY_CIRCUIT_HALF_OPEN_SUCCESSES` | 2 | 半开转正常所需成功次数 |
| `GATEWAY_CIRCUIT_HALF_OPEN_PERMITS` | 1 | 半开探测名额 |
| `GATEWAY_CHAT_DEFAULT_MAX_TOKENS` | 4096 | Chat 入口缺省输出上限 |
| `GATEWAY_CORS_ORIGINS` | 不设 | 浏览器直连 CORS 来源白名单（逗号分隔的 `scheme://host[:port]`）；不设即关闭。管理面 Playground 需把管理面来源（如 `http://127.0.0.1:8788`）列进来 |

凭证只走环境变量，不要写进文件或仓库。

## 快速开始

```bash
cd gateway
cargo build --release --locked
GATEWAY_TOKEN=... DEEPSEEK_API_KEY=... ./target/release/ai-gateway-passthrough
```

容器（在仓库根目录）：

```bash
docker build -t ai-gateway-passthrough ./gateway
```

登记库的表结构见 `gateway/registry-schema.sql`，其中带一段 DeepSeek 的示例种子。

## 验证

```bash
cd gateway
cargo fmt --check
cargo clippy --locked --all-targets -- -D warnings
cargo clippy --locked --all-targets -- -D dead_code
cargo test --locked          # 全量通过（条见 AGENTS.md）
```

## 文档

- `design/ai-gateway-v1-数据面设计.md` —— 六层分层与 16 个核心抽象
- `design/ai-gateway-v1-登记与选路设计.md` —— 登记、协议、选路的当前设计（标注已实现 / 未实现）
- `gateway/ACCEPTANCE.md` —— 逐轮真实验收记录
- `AGENTS.md` —— 仓库约定、已知限制与模块布局表（`app` / `messages` / `chat` / `responses` / `pipeline` / `wire` / `upstream` / `edge` 等各自职责）
