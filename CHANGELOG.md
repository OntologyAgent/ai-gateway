# 更新记录

## [Unreleased]

- 网关依赖 `sqlx` 由 0.8.6 升到 0.9.1，`libsqlite3-sys` 由 0.30.1 升到 0.40.0（自带 SQLite 已包含 CVE-2026-119375 的修复），`osv-scanner.toml` 里 RUSTSEC-2026-0459 的忽略项随之删除，依赖漏洞扫描不再需要忽略这条。sqlx 0.9 的 `query*()` 只接受 `&'static str` 或 `AssertSqlSafe`：运行时拼接 SQL 的调用点逐个核对后包上 `AssertSqlSafe`，拼入的表名、列名、选项都来自代码常量、硬编码白名单或已转义的标识符，不来自外部输入；migrate 引擎里是静态 SQL 常量，改为解引用 `*sql` / `*ddl` 即可。Rust 工具链同步升到 1.94.0（`gateway/Cargo.toml` 的 `rust-version = "1.94"`、CI 的 `toolchain`、本机一致，满足 sqlx 0.9.1 的最低版本要求）。
- 开发流程与项目配置入库：`docs/workflow.md` 写清从立项到发布的七个步骤、九个状态、三层门禁和对齐评审；`AGENTS.md` 给智能体看，写不能破的规矩和要停下来问的情况；`orca.yaml` 让用 Orca 新建的工作树自动装依赖、带上第一条指令。`.gitignore` 清掉 Spec Kitty 的残留规则，不再忽略 `AGENTS.md` 和项目级的 `.claude/`。
- 管理面 Python 依赖改用 uv 锁定（`aigateway-admin/pyproject.toml` + `uv.lock`），本机、CI、镜像装出的版本一致。管理面镜像的运行环境由 Python 3.12 升至 3.14.4，前端构建由 Node 22 升至 26.5.0：合入后不影响线上，下次打镜像发版时生效，先发测试环境验证，再上生产。
- 质量门槛改为只升不降：覆盖率下限和前端 lint 存量告警上限统一记在 `scripts/quality-gate.conf`，由 `scripts/quality_gate.py` 执行，CI 拒绝调低门槛的 PR。后端覆盖率下限由 79% 提到 82%，网关由 80% 提到 82%；前端 lint 由只报不拦变成门槛，清掉 21 处没用到的变量和导入，其余 117 条存量告警按规则记为上限、只许减少。`main` 的保护规则留档在 `.github/rulesets/main.json`。
- 网关 Rust 加两道保险：`unsafe` 由 `gateway/Cargo.toml` 一律禁止（源码、测试、构建脚本都算）；非测试代码里 `unwrap()` / `expect()` 的数量进门槛（`scripts/gateway-clippy.sh`），`unwrap()` 现在是 0、新写一个就不过，`expect()` 存量 30 个只许减少。同时补上基线比对的一个口子：main 上取不到 `scripts/quality-gate.conf` 时 CI 直接失败，不再放行。
- 依赖漏洞扫描：CI 新增 OSV-Scanner（每个 PR 和每月 1 号扫三份锁文件），有已知漏洞的 PR 合并不进去，这一项是 `main` 的第三项必需检查；暂时忽略的写在 `osv-scanner.toml`。首次扫描发现网关的 `serde_json` 1.0.154 有三个安全公告（RUSTSEC-2026-0649 / 0650 / 0659，其中 0650 是解析不受信任的输入可致栈溢出），升到 1.0.157；`libsqlite3-sys` 的 RUSTSEC-2026-0459 当时暂时忽略，现已随 sqlx 升到 0.9.1 解决。依赖版本更新改为每月一次（`.github/dependabot.yml`），只提次要和补丁版本。
- 修掉 Dependabot 更新 Python 依赖时报的 `tool_version_not_supported`：`aigateway-admin/pyproject.toml` 里 uv 的 `required-version` 从精确的 `0.14.0` 改成区间 `>=0.13.7, <0.15`。Dependabot 自带的 uv 是 0.13.7，读到精确版本要求会拒绝运行，每月的 Python 依赖更新因此一直是断的。已实测 0.13.7 和 0.14.0 写出的 `uv.lock` 互相认；本机和镜像仍固定用 0.14.0，CI 取区间里最高的版本。Dependabot 只在 main 上运行，合进后要到它的页面确认一次。
- 推送前的本地检查修了两处：新分支第一次推送只检查和 `main` 不同的文件（之前把整个仓库都算成改动，每道门都白跑一遍，一等十来分钟）；删除远端分支的推送不再让检查自己崩溃（macOS 自带的 bash 3.2 遇到空数组会误报未定义变量）。检查哪些、留哪些，没有变。

## [1.6.7] - 2026-12-24

V1.6.7 企业单点登录邮箱合并、对话读写覆盖与运营治理增强；管理库结构升级至 v15，网关用量库新增迁移 v7。

- 企业单点登录（M17.22）：首次登录未绑定且提供商未返回已验证邮箱时，跳转 `/sso/email` 补录邮箱并发送一次性验证邮件（链接 `/sso/email#token=`，ticket 与 token 只存哈希，600 秒有效、单次消费、发送限流）；验证通过后按邮箱合并既有本地账号。提供商返回已验证邮箱时自动合并已有本地账号；停用账号、同提供商绑定冲突与发信失败均失败关闭并写审计。管理库 schema 升至 v15（新增 `admin_sso_email_requests`），启动时自动执行 v12–v15 迁移。
- 对话控制台：只读工具扩到 45 个、写表单扩到 74 个；新增上游余额、跟踪状态/来源/运行、告警渠道与静默等只读查询，新增跟踪运行、密钥到期、模型同步、订阅生命周期检查、成本分摊重算与 6 个告警表单；补齐 `list_quotas` / `list_alerts` / `list_model_groups` / 跟踪与余额的 A2UI 表格；修复自检过时计数并纳入单测与浏览器回归。
- 上游跟踪与告警：支持单数据源手动重试与跟踪失败 `tracking_failure` 告警规则；接入方模板补充数据源与优先级；告警渠道/规则/静默/事件确认/评估接入管理与对话。
- 模型目录、配额与用量：模型组支持对外列表排序；完善模型目录治理与 Playground 边界、配额展示、用量汇总范围与未计价统计；被拒请求记录组织归属（网关用量库 v7 迁移）。
- 网关与管理面：路由预览在关闭故障转移时正确标记次选不可用；完善身份模型、邀请/注册、订阅生命周期、入驻重试与二次验证等既有流程。
- 版本号升至 1.6.7（`gateway/Cargo.toml`、`gateway/Cargo.lock`、`aigateway-admin/package.json`、`aigateway-admin/package-lock.json`、`compose.prod.yaml`）。

## [1.6.6] - 2026-12-23

V1.6.6 订阅生命周期、向导内联订阅与订阅型接入体验完善；管理库结构与权限动作不变。

- 订阅模板与 Key 验证：Kimi Code 四档按官方权益补全模型白名单（Plus 5 个模型，Pro / Max / Ultra 7 个模型）；`POST /api/subscriptions/verify-key` 会把上游 `/models` 返回的模型 ID（如 `k3.1-pro`）按网关模板映射回客户端模型名（`kimi-k3.1-pro`），并返回全部匹配档位白名单的模型。
- 新建接入方向导：智谱 Coding Plan、Kimi Code、MiniMax M Plan 等订阅型模板可以直接在第二步填写订阅档位、周期、订阅日期、订阅账号与自动续费，一次串联创建接入方、密钥与线路、订阅和绑定；已有权限与已有订阅选择保留，缺少 `price.write` 时提示去订阅管理创建。
- 订阅管理「同时添加接入」：Key 验证通过后列出可开通模型并支持全选 / 全不选，只创建勾选的模型线路，不再固定只建模板里的单个默认模型。
- 接入向导与日期选择：新建接入方向导的所属订阅、档位、周期下拉改用项目统一组件；日期选择器与日期时间选择器支持直接切换年份与月份，保留逐月切换。
- 订阅生命周期：新增每日检查（`SUBSCRIPTION_LIFECYCLE_ENABLED`、`SUBSCRIPTION_LIFECYCLE_DAILY_AT`、`SUBSCRIPTION_RENEW_BEFORE_HOURS`）与手动触发 `POST /api/subscriptions/lifecycle/run`。上游仍返回有效套餐且订阅开启自动续费、结束日期临近或已过时，按原周期顺延 `ends_at` 并累加对应周期金额；上游明确返回 `no_active_plan` 时立即标记订阅 `invalid`，401/403 需连续 3 次确认后才失效，失效时停用绑定的接入方与线路并重载网关；网络、解析或未支持等不确定结果只跳过，不自动停用。手动触发需要 `price.write` + `config.write` + `reload.run` 并完成当前密码二次验证；订阅管理页「检查续费与失效」按钮同样先二次验证，订阅状态新增「已失效」。

- 版本号升至 1.6.6（`gateway/Cargo.toml`、`gateway/Cargo.lock`、`aigateway-admin/package.json`、`aigateway-admin/package-lock.json`、`compose.prod.yaml`）。

## [1.6.5] - 2026-12-23

- 接入方页面余额摘要改为列出全部套餐额度窗口（按窗口顺序用 ` · ` 分隔，例如「套餐额度：5h 已用 2% · 周 已用 10%」），不再只显示已用最高的单个池；关注项仍按最高已用池判定。
- 新增内置接入方模板 `kimi-coding`（Kimi Coding Plan）与 `minimax-coding`（MiniMax M Plan）：Kimi 使用官方 Coding 地址（`https://api.kimi.com/coding/`，客户端别名 `kimi-k3.1-pro` 映射官方上游模型 ID `k3.1-pro`）与额度适配器 `kimi_coding_quota`（`GET https://api.kimi.com/coding/v1/usages`，兼容旧计数字段与 `usages` 比例字段，输出 5 小时 / 周 / 月总额度 / 月编程额度池，界面标签区分月份窗口）；MiniMax M Plan 沿用 `minimax_coding_quota`。标准 API 模板 `minimax` 保留但余额查询改为 `unsupported` + `no_public_api`，订阅模板的 Kimi Code 与 MiniMax M Plan 改指新模板，Kimi 订阅模型名保持 `kimi-k3.1-pro` 不变。
- 新建接入方向导模板选择按「官方 / 云厂商 / 聚合网关」分为三个页签，`custom` 与缺分类模板列在「其他模板」区域。
- 版本号升至 1.6.5（`gateway/Cargo.toml`、`gateway/Cargo.lock`、`aigateway-admin/package.json`、`aigateway-admin/package-lock.json`、`compose.prod.yaml`）。

本文件记录 AiGateway 对外发布的版本变化。数据面在 `gateway/`（Rust），管理面在 `aigateway-admin/`（Python + React）。

## [1.6.4] - 2026-12-23

V1.6.4 管理面 UI 视觉规范统一校正：基础组件默认字号回退到字阶 token，状态色与圆角收口到 token，并补齐自动化守卫。数据面行为、管理库结构与权限动作不变。

- 基础组件默认字号消费 token：Table 正文 11.5px（`leading-5` 保持 44px 行高）、TableHead 10.5px；DropdownMenu 菜单项 12.5px；Dialog / Sheet 正文 13px、标题 15px / 14.5px、说明 11.5px；Label 11.5px + `text-ink-2`；Card 正文 13px / 说明 11.5px；Breadcrumb 12px；SelectLabel 10.5px。
- 表格单元格字号统一为 `--text-table` / `--text-mono`（均 11.5px）与 `--text-caption`（10.5px），清理 35 处 12 / 12.5px 页面级覆写；裸 input 与筛选下拉补齐 `--text-control` 12.5px。
- 状态色全部改用 token：清理 121 处 `#c0392b` / `#1e6b45` / `#a9762a` 等十六进制色值类，统一消费 `destructive` / `ok` / `warn`；AgentPanel 渐变终点改用 `primary/80`。
- 圆角新增 `--radius-tag: 7px`、`--radius-chip: 5px`、`--radius-mark: 4px`，迁移 76 处任意 `rounded-[Npx]` 到 token 或既有 shadcn 圆角。
- 前端纯函数单测新增字阶 / 颜色 / 圆角静态守卫（121 项）；`scripts/check-ui.mjs` 增加 1280/1440 布局溢出、表头截断、表格与下拉字号断言。
- 版本号升至 1.6.4（`gateway/Cargo.toml`、`gateway/Cargo.lock`、`aigateway-admin/package.json`、`aigateway-admin/package-lock.json`、`compose.prod.yaml`）。

## [1.6.3] - 2026-12-23

V1.6.3 补充「上游余额与额度查询」页面自动刷新：不再需要手动点击查询，打开页面即可看到过期快照更新。管理库结构、权限动作与运行时依赖均不变。

- 打开概览、接入方列表 / 详情、订阅管理、用量与花费等页面时，先读取并展示管理库最新快照；对模板声明支持余额（`support=supported` / `experimental`）但快照缺失或距今 ≥ 5 分钟的接入方，自动调用批量查询接口（`refresh=false`，按 100 个分块）后重读最新摘要并更新展示；`unsupported` / `unknown` 模板跳过，不自动调用单查接口。自动刷新失败保留已有快照，不阻塞页面；手动「查询余额」「查询全部余额」/ 刷新保留作强制刷新。
- 无 `provider_balance.read` 时仍不渲染上游摘要，也不发出 `latest` 或批量请求。
- 前端纯函数单测补自动刷新判定 / 分块 / 请求顺序（108 项）；浏览器回归 `scripts/check-provider-balance.mjs` 增加 UT-E2E-22 并覆盖新鲜快照不重复查询（112 项检查）。
- 版本号升至 1.6.3（`gateway/Cargo.toml`、`gateway/Cargo.lock`、`aigateway-admin/package.json`、`aigateway-admin/package-lock.json`、`compose.prod.yaml`）。

## [1.6.2] - 2026-12-23

V1.6.2「上游余额与额度查询」（M2.6）：为 12 个内置接入方模板提供统一的真实上游账户余额与订阅套餐额度查询，含批量查询、历史趋势、成本管理员可见与现有页面口径调整。管理库结构 v12 → v13，权限动作 33 → 34，无新增运行时依赖。

### 模板余额能力声明

- `gateway/provider-presets.json` 每个内置模板新增 `balance` 声明：支持项声明适配器、解析器版本、固定 HTTPS 地址、鉴权方式、固定请求头白名单、超时、响应上限、实验性标记与可选币种提示；不支持项声明稳定原因。`presets.rs` 校验仅允许 https、拒绝回环 / 私网 / IP 字面量 / 内嵌凭据 / 占位符、头白名单、超时 1–15 秒与响应上限 1–256 KiB；`GET /admin/presets` 只读暴露。
- 12 个内置模板覆盖：DeepSeek、OpenRouter（非实验性）；Moonshot、SiliconFlow、智谱余额、智谱 Coding Plan、MiniMax Coding Plan（实验性）；OpenAI `requires_admin_key`、Anthropic `inference_key_not_accepted`、DashScope / 火山引擎 `requires_cloud_credentials`、custom `custom_required`（不支持）。长尾供应商可编辑脚本不做，留后续单独立项。

### 数据面：网关余额查询接口与 7 个适配器

- 新增 `POST /admin/providers/{id}/balance`（管理令牌守卫同族）：可选 `{"refresh": false}` 请求体，忽略未知字段；只按模板固定 URL 与接入方自有凭证出站，凭证只在网关进程内解密与使用；独立 `NoRedirect` 客户端不跟随 3xx，总超时默认 5 秒（1–15 秒可配），流式读取响应到默认 64 KiB（1–256 KiB 可配）即中止；响应带 `Cache-Control: no-store`。
- 统一信封区分货币余额项（按币种分别列出、不换算，金额用十进制字符串）与订阅额度池（百分比窗口、已用 / 剩余与重置时间）；`unsupported` 是正常语义并附原因。稳定错误码：`credential_unavailable`（409）、`balance_unreachable` / `balance_http_error` / `balance_response_too_large` / `balance_invalid_json` / `balance_parse_failed`（502）、`balance_timeout`（504）；错误体与日志不含上游主机、URL、原始正文或密钥。
- 7 个编译期适配器：`deepseek_balance`、`openrouter_credits`、`moonshot_balance`、`siliconflow_balance`、`zhipu_balance`、`zhipu_coding_quota`、`minimax_coding_quota`；实验性适配器带标记，套餐接口确认无有效套餐返回 `unsupported` + `no_active_plan`。
- 进程内 TTL 缓存 30 秒（最多 256 条，只缓存成功结果，缓存键含接入方 / 模板 / 适配器 / 解析器版本 / URL / 凭证指纹），`refresh=true` 绕过缓存，失败不写缓存、不覆盖上次成功；同接入方并发串行化，全局出站并发上限 8。
- 失败开放：余额查询不写用量事件、不碰熔断器、不改选路 / 配额 / 接入方启停，不自动停用零余额接入方。

### 管理面：接口、权限与历史趋势

- 新增四条管理面路由（均需登录并归类新只读动作 `provider_balance.read`，响应带 `Cache-Control: no-store`）：`POST /api/providers/{provider_id}/balance`（单查）、`POST /api/providers/balances/query`（批量：最多 100 项、并发 4、去重保序、逐项结果与部分失败整体 200、不支持的接入方不调用网关；省略 `provider_ids` 时接入方超过 100 个或显式传 `null` 返回 422）、`GET /api/providers/{provider_id}/balance/history`（7 / 30 / 90 天快照与按币种余额 / 按额度池使用率趋势）、`GET /api/providers/balances/latest`（只读最新快照摘要，不调用网关、不请求上游、不写快照）。
- 权限矩阵 33 → 34 动作：新增只读 `provider_balance.read`，授予平台超管、运维、成本管理员、内部只读；其余角色禁止，机器账号按令牌授权。成本管理员仍无 `probe.run` 与写权限。四条路由归类、权限页、单测与 `check-permissions.mjs` 同步。
- 管理库结构 v12 → v13：自动幂等迁移新增 `provider_balance_snapshots` 表与索引；真实上游查询成功 / 上游与凭证类失败各写一条快照（`status=ok` / `error`，`payload_json` 只存白名单字段或 `{}`），网关链路 / 鉴权 / 登记配置类错误、`unsupported`、缓存命中与参数错误不写；保留 90 天、每接入方最多 2000 条，写入后清理；写库失败只记日志，不影响响应。
- 兼容降级：旧网关无余额路由（404 且无结构化错误码）→ 200 `unsupported` / `gateway_endpoint_missing`，结构化 404 原样透传，网关 401 映射为 503 `gateway_auth_failed`（不向浏览器透传 401）；旧管理库 v12 历史 503 `balance_history_not_ready`、单查仍可用、最新摘要返回空摘要仍 200；旧登记库缺模板键 / 凭证指纹列按未知模板 / 占位指纹兼容。

### 管理后台界面与现有页面面板

- 接入方详情新增「查询余额」按钮与结果对话框（余额卡、额度池进度条与重置时间、实验性提示、缓存标记、刷新、失败重试、不支持原因按非错误态展示）以及「上游余额与额度」面板和 7 / 30 / 90 天历史趋势组件。
- 接入方列表新增「查询全部余额」批量对话框（逐项状态、汇总计数、部分失败提示），卡片凭证状态行下新增余额 / 套餐额度摘要行。
- 概览新增「上游余额与额度」面板（已查询 / 余额不足 / 额度已用 ≥ 80% / 失败计数、需关注项最多 5 条、空态与跳转）；订阅管理新增「上游套餐额度」列（多绑定最多列 3 个，未查询 / 不支持 / 失败有明确文案）；用量与花费「预算执行情况」明确标注为网关本地配额与估算花费并新增上游余额只读区块；积分包「余额快照」改为「平台积分余额快照」并注明本地积分账本口径；模型治理「配额与限流」补充本地口径说明与上游余额入口。
- 所有新增入口与摘要按 `provider_balance.read` 门控，无权限不渲染也不请求最新摘要接口。现有页面只读最新快照，打开页面不自动查询上游；1280 宽度无横向溢出，页面 DOM 不出现密钥、上游地址或原始响应。

### 测试与文档

- 网关：模板校验、7 个适配器解析、出站 / 缓存 / 并发单测与 `tests/admin_provider_balance.rs` 集成测试（守卫、错误码、零泄露、`Cache-Control: no-store`、失败开放）。
- 管理面：新增 `test_provider_balance.py` 与 `test_balance_history.py`；迁移 / schema / 权限测试与 `check-permissions.mjs` 同步到 v13 与 34 动作；新增浏览器回归 `scripts/check-provider-balance.mjs` 并加入 `run-checks.sh` 默认清单。
- 文档：新增 `design/ai-gateway-管理面上游余额与额度查询设计.md`；更新 `gateway/README.md`、`aigateway-admin/README.md`、`design/ai-gateway-服务商与接入设计.md` §2.7 与管理面功能清单 M2.6 状态；`gateway/Cargo.toml`、`gateway/Cargo.lock`、`aigateway-admin/package.json`、`compose.prod.yaml` 版本升至 1.6.2。
- 无新增 Rust / Python / Node 运行时依赖。

## [1.6.1] - 2026-12-23

V1.6.1「OpenAI Chat 上游适配」：在 V1.6.0（账号入驻与企业 SSO）基础上，补充 OpenAI Chat 上游转换与登录页密码显隐。

### 数据面：OpenAI Chat 上游适配

- 登记选路协议矩阵新增 `openai_chat` 上游：`anthropic_messages` 与 `openai_responses` 入口可选到 `openai_chat` 接入点；同协议直通与任意入口到 `anthropic_messages` 不变，Chat 入口到 `openai_responses` 仍不支持。
- 新增 `anthropic_chat` 转换模块：Anthropic Messages 请求 → OpenAI Chat 请求（system / 图片 / tool_use / tool_result / tools / tool_choice / 采样参数，流式补 `stream_options.include_usage`；thinking 等 Anthropic 专有字段丢弃并记诊断），OpenAI Chat 响应与非流式 / SSE 流式转回 Anthropic Messages（工具调用、finish_reason → stop_reason、usage 缓存换算、错误信封与 URL 遮蔽、截断与上游 error 只写一帧失败事件）。
- OpenAI Responses 入口到 `openai_chat` 上游经既有 Responses↔Anthropic 转换两跳：请求复用 Anthropic 轴；响应非流式与流式在共用响应壳内链式转换，流式观测保留上游 OpenAI 原始事件，用量按 OpenAI 形状提取。
- 集成测试 `tests/openai_chat_upstream.rs` 覆盖 Anthropic Messages / OpenAI Responses 两条入口的非流式与流式转换、上游路径与 Bearer 鉴权、请求体转换与 SSE 事件序列。

### 管理面：登录页密码显隐

- 登录页密码框新增「显示密码 / 隐藏密码」按钮：默认隐藏，切换明文不清空输入，带 `aria-label`、`aria-pressed` 与 `aria-controls`，切到「忘记密码」时自动恢复隐藏；`scripts/check-login.mjs` 同步覆盖默认隐藏、切换明文、保留输入与恢复隐藏。

## [1.4.0] - 2026-12-22

V1.4.0「计价订阅恢复」：恢复 V1.2 计价与订阅全链，只退场成本重算、账期锁定、调整单、组织结算单与导出；保留固定费月度分摊、参考单价与订阅账单查询。

### 调整：恢复计价订阅链，只退场财务关账流程

- 恢复 V1.2 计价与订阅能力：计价规则集（M5.11，含规则类官方草案）、订阅套餐（M5.12）、积分包（M5.13）、平台费与 BYOK 费（M5.14）、订阅模板 / 订阅实例 / 接入绑定（M5.15–M5.16）、固定费月度分摊与参考单价（M5.17）、订阅账单与分摊查询（M5.18）；价格表（M5.4）、模型别名（M3.4）与接入点绑价（M2.7）保持可用。
- 保持退场：成本重算（M5.5）、账期锁定、成本调整单、组织结算单（M5.6）、用量 / 成本导出（M5.7）与自然语言查账（M12.3 `cost_report`）；对应管理库建表不再由新库创建，既有库历史表保留。
- 同步更新权限矩阵（29 动作）、变更操作、对话读写工具、前端页面导航、测试与回归脚本；管理库 `SCHEMA_VERSION` 仍为 10。

## [1.3.0] - 2026-12-22

V1.3.0「上游同步与成本链精简」：补齐已有接入方同步上游模型清单、Playground、模型别名与接入点绑价、成本观测与对话覆盖；同时按 2026-12-22 决策整体退场按月订阅与财务关账链，保留按量计价、用量汇总、预算、未计价跟踪与告警。

### 退场：按月订阅与财务关账链（2026-12-22）

- 删除 V1.1 财务关账链：M5.5 成本重算、M5.6 组织结算单、M5.7 用量 / 成本导出、M12.3 自然语言查账（`cost_report`）；同时删除对应管理库建表、接口、页面、权限动作（`export.run`）、对话读工具 / 写表单、测试与浏览器回归脚本。
- 删除 V1.2 计价规则与订阅计费链：M5.11 计价规则集（含规则发布、CEL 校验、试算与规则类官方草案）、M5.12 订阅套餐、M5.13 积分包、M5.14 平台费与 BYOK 费、M5.15–M5.18 订阅模板 / 接入绑定 / 固定费分摊 / 账单查询；同步移除对应权限、页面、变更操作、对话表单 / 预填与上游跟踪提案类型。
- 保留：价格表（M5.4）、模型别名（M3.4）、接入点绑价（M2.7）、官方基础价草案、用量事件与日汇总、统计时区（M13.5）、未计价跟踪（M5.9）、配额与预算（M5.10）、成本异常告警（M5.8）与上游模型同步（M2.5）。
- 兼容性：管理库 `SCHEMA_VERSION` 仍为 10；新建库不再创建已退场功能的表，既有本地库历史表保留不删。数据面、身份库、登记库与用量库结构不变。

### 统计时区与用量日汇总（M13.5）

- 用量事件按 UTC 落库，统计时区偏移 `usage.day_offset` 配置在登记库 `settings`；日汇总与用量汇总按该偏移切分，`GET /api/system/usage-timezone` 返回当前配置与日汇总实况；原账期表 `billing_periods` 与账期重算提示随财务关账链退场。

### 已有接入方同步上游模型清单（M2.5）

- 网关新增 `POST /admin/providers/{id}/models`（管理令牌守卫同族）：按接入方模板的 `models_url` / `models_auth` 与登记库里它自己的凭证（stored 密文或环境变量）拉取上游模型列表，凭证只在网关进程内解析；响应只返回 `provider_id`、模板与去重后的 `models`（`id` / `name`），不含地址、凭证或上游原始错误；未配置登记库 / 接入方不存在 / 模板无模型列表接口 / 凭证不可用 / 上游不可达或返回异常分别返回稳定错误码。
- 管理面新增只读检测接口 `POST /api/providers/{id}/model-sync`（权限 `probe.run`）：对比上游清单与该接入方本地线路，返回已登记模型、可新增模型（按模板协议生成带元数据的 `endpoint.upsert` 候选，线路编号与优先级沿用新建向导口径；编号冲突或模板缺默认地址的模型整项标为不可新增并阻塞）与仅本地有的模型（只提示，不自动停用或删除）；应用仍复用既有 `/api/change/plan` + `apply` 预览确认链路，不新增写操作。
- 接入方详情页新增「同步模型」按钮与对话框：自动检测、摘要计数、逐项勾选 / 全选可新增模型、冲突禁用原因、仅本地提示，点击「预览新增线路」后交给既有预览确认框落库；沿用 glass / shadcn Dialog / TableState / token，1280 无横向溢出。
- 对话新增只读工具 `provider_model_diff`（权限 `probe.run`）：A2UI 输出差异摘要、新增模型表与仅本地表；成本管理员与内部只读不可见。
- 测试：网关 `admin.rs` 单元测试覆盖模型清单解析、bearer / anthropic / none 鉴权头与错误分类，`tests/admin_provider_models.rs` 覆盖真实进程守卫与本地错误路径且断言响应不含密文或地址；管理面 `tests/backend/test_model_sync.py` 覆盖差异分类、冲突阻塞、错误透传、路由与对话；前端 `providerModelSync` 纯函数单测；`scripts/check-providers.mjs` 扩展浏览器回归覆盖检测 → 勾选 → 预览确认 → 真实落库与 1280 检查。
- 设计口径见 `design/ai-gateway-管理面上游模型清单同步设计.md`。

### 模型别名与接入点绑价（M3.4 / M2.7）

- 管理库升到 v8：自动新增 `model_aliases`（`alias` 主键，三段映射 `alias → actual_model → price_model`，`enabled`、`note`、时间戳）与 `endpoint_price_bindings`（`endpoint_id` 主键指向登记库接入点，绑定 `price_id`、备注与时间戳）；迁移可重复执行，不改登记库 `endpoints`。
- 统一判价入口 `server/pricing/lookup.py`：接入点绑价优先（按事件时间选绑定条目的生效版本，绑定价未生效时回退并记 `binding_miss`）→ 启用的模型别名一跳换算 → 标准匹配（服务商 + 模型 + 协议面 > 服务商 + 模型 > 协议面 + 模型 > 模型兜底，同分按生效起 / 版本 / 编号倒序，生效期左闭右开）→ 未计价；显式 `base_price_id` 绕过别名与绑价。`estimate_usage_cost`、花费榜与未计价分项共用该入口；兼容旧版最小 `model_prices` 表。
- 写入走变更文档：新增 `model_alias.upsert`（权限 `model_catalog.write`）、`endpoint_price_binding.upsert` / `endpoint_price_binding.remove`（权限 `price.write`），均为敏感操作需二次认证，审计落 `pricing_changes`；绑价校验接入点在登记库存在、价格条目在管理库存在（支持同文档 `price.publish` 待发布价格），别名与绑价支持删除前检查、停用不删除。
- 新增只读接口 `GET /api/pricing/aliases` 与 `GET /api/pricing/endpoint-bindings`（权限 `config.read`；后者补全接入点信息、`stale`、价格摘要与 `registry_available`）。
- `/prices` 页改用 shadcn Tabs：价格条目 / 模型别名 / 接入点绑价三个页签，新增别名表单（新建 / 编辑 / 启停）与接入点绑价表单（绑定 / 修改 / 解除），沿用预览确认与二次认证；确认卡覆盖两类新 op；字段标签与变更差异格式化补齐。
- 对话新增只读工具 `list_model_aliases` / `list_endpoint_price_bindings`（A2UI 表格）与写表单 `model_alias_upsert` / `endpoint_price_binding_upsert` / `endpoint_price_binding_remove`（预填读管理库现状，权限按动作裁剪），读工具与写表单均接入对话。
- 测试：新增 `tests/backend/test_pricing_lookup.py`（v8 迁移、别名 / 绑价 / 匹配优先级 / 生效区间、校验与审计、费用估算、对话工具与表单、只读路由与缺表降级）；现有迁移 / 权限 / 二次认证用例更新到 v8；前端 `modelNameError` 纯函数单测；`check-permissions` 补新动作 / 工具 / 路由断言；新增浏览器回归 `scripts/check-pricing-lookup.mjs`（加入 `run-checks.sh` 默认清单）。
- 设计口径见 `design/ai-gateway-管理面模型别名与接入点绑价设计.md`。

### 运行观测：事件通道健康与容量性能（M0.6 / M13.4）

- 网关新增只读接口 `GET /admin/usage-health`（守卫同其它 `/admin/*`）：返回 `sink`、`queue`（容量、排队、总丢弃、通道关闭丢弃、缺失模型计数、归属丢弃次数）与 `write`（SQLite 写库次数、失败次数、最近与最大耗时；日志模式为 `null`）。`ObservationSender` 补队列快照，`SqliteSink` 记录写库耗时与失败次数；不含库路径、密钥或事件内容。
- 管理面新增 `GET /api/system/usage-health`（权限 `system.read`）：聚合网关指标与本地用量库大小、最近重建时间、已生成统计时区；网关未配置令牌、不可达或返回异常时仍返回 200，并把降级原因放在 `gateway` 字段。
- 系统信息页新增「事件通道健康」「容量与性能」两张卡：丢弃 / 通道关闭丢弃 / 缺失模型 / 归属丢弃 / 写入失败大于 0 时高亮并说明账目缺口；沿用既有卡片与行样式，含加载 / 错误 / 网关降级态。
- 对话新增只读工具 `usage_health`（权限 `system.read`）与 A2UI 表格；`check-permissions` 同步角色可见性。
- 测试：网关 `usage/sender.rs` 队列快照与 `usage/sink.rs` 写库指标单测 + `tests/admin_usage_health.rs` 集成（鉴权、日志模式 `write=null`、SQLite 指标）；管理面 `test_api_read` 覆盖正常返回、字段白名单与网关降级；`test_chat_api` 覆盖工具与 A2UI；浏览器回归 `scripts/check-system-usage-health.mjs`。
- 设计口径见 `design/ai-gateway-管理面运行观测设计.md`。

### 管理面 Playground（P0）

- 网关新增 `GATEWAY_CORS_ORIGINS`（逗号分隔的浏览器来源白名单，默认关闭）与最外层 CORS 中间件：允许来源的响应（含 401/404/413/429）带 `Access-Control-Allow-Origin`、`Vary: Origin`、`Access-Control-Expose-Headers: x-request-id`；预检 `OPTIONS` 返回 204 且不触达上游；非白名单来源不拦请求也不加 CORS 头。不新增依赖；`compose.prod.yaml` 默认放行 `http://127.0.0.1:8788`。
- 管理面新增只读接口 `GET /api/usage/events/by-request/{request_id}`（权限 `usage.events.read`，沿用 `/api/usage/events` 的数据范围过滤，提取共用 `_events_scope_where`）：返回 `{sampled_at, event}`，事件异步落库查不到为 `null`，非法 `request_id` 返回 422 `invalid_request_id`。
- 新增 `/playground` 页面（侧栏「凭据」组，权限 `key.read`）：浏览器用虚拟密钥直连网关 `/v1/models` 与三种协议入口（Anthropic Messages、OpenAI Chat Completions、OpenAI Responses），支持流式 / 非流式、取消、拉取可见模型；密钥只留在页面内存，不落存储与日志；回复复用 `MarkdownText`；按响应头 `x-request-id` 展示用量追踪卡并自动重试；附 curl / env 调用片段（密钥用 `$GATEWAY_KEY` 占位）。协议构造与 SSE 解析集中在 `src/lib/playgroundProtocols.ts` 注册表，新增协议只加一条记录。
- 测试：网关 `config.rs` 单测与 `tests/cors.rs` 集成；后端 `by-request` 命中 / 不存在 / 非法 id / 数据范围单测；前端 `tests/frontend/playgroundProtocols.test.mjs` 纯函数单测与 `scripts/check-playground.mjs` 浏览器回归。
- 排版按对话习惯重排：左侧固定「连接 / 模型与思考 / 生成参数」，中间对话流（用户提示词气泡 + 助手回复卡、思考过程可折叠、底部输入框支持 Ctrl/⌘+Enter 发送），右侧（宽屏）/ 下方「用量追踪 | 调用片段」页签，不再让长片段挤占回复区。
- 新增「思考深度」下拉：读取接入点登记的 `effort_levels` / `effort_default`（未读到时回退 low / high / max），可选跟随模型默认、关闭思考或具体档位；按协议映射上游字段（OpenAI Chat：`thinking` + `reasoning_effort`；Anthropic Messages：`thinking` + `output_config.effort`；OpenAI Responses：`reasoning.effort`）。
- 修复 OpenAI Chat / Responses 返回：默认最大输出令牌 1024 → 8192（思考与正文共用上限）；OpenAI Chat 流式请求带 `stream_options.include_usage`；Responses 兼容带/不带 `response.` 前缀的事件名，并在上游只在 `completed` 给完整 output 时兜底补文本；解析各协议停止原因，命中 `max_tokens` / `length` / `max_output_tokens` 时明确提示调大上限或降低思考深度，只有思考没有正文时不再只显示空文本。
- 网关转换路径转发思考控制：OpenAI Chat 识别 `thinking.type` 与 `reasoning_effort`，OpenAI Responses 识别 `reasoning.effort`，按 DeepSeek 文档映射成上游 Anthropic 兼容的 `thinking` + `output_config.effort`（别名 minimal→low、medium/xhigh→high、ultra→max；`none` / `disabled` 关闭；认不出的值记 `reasoning_config_ignored` 诊断后忽略，不静默丢）。
- 管理面新增 `GET /api/playground/models`（权限 `key.read`，聚合启用模型组的协议与思考档位）与 `POST /api/playground/preflight`（权限 `key.read`，按密钥 SHA-256 匹配配额余量与网关路由预判，密钥明文不进管理面）；Playground 思考档位不再依赖 `config.read`。
- Playground P1：多轮对话上下文按通道保留并随下一次请求发送；对比模式同一提示词并排请求第二组模型/协议并各带用量追踪；左栏「发送前预检」展示路由命中、密钥匹配与配额余量；签发明文卡新增「带入 Playground」一次性内存交接（不落存储、不进 URL）。
- 测试：`chat/convert.rs`、`responses/convert.rs`、`responses/request.rs` 与 `tests/responses.rs` 更新思考映射用例；后端 `test_api_read` / `test_permissions` 覆盖 playground 元数据与预检；前端纯函数与 `check-playground.mjs` 覆盖多轮、对比、预检、带入与零留存。
- 被拒记录追踪与费用估算：`GET /api/usage/events/by-request/{request_id}` 补充 `rejected`（HTTP 401/413/415/429 被拒原因、路径与明细，仅不受数据范围限制的账号可见）与 `estimated_cost`（按管理库价格表最新价计算，无价格返回 `null`）；Playground 追踪卡在请求被拒时展示原因中文文案，用量事件下方展示估算花费或「未计价」。
- 测试：`test_api_read` 覆盖被拒记录、范围限制与费用估算；新增 `playgroundTrace.test.mjs` 纯函数测试；`check-playground.mjs` 补费用估算与 401 被拒追踪断言。
- 设计口径见 `design/ai-gateway-管理面Playground设计.md`。

### 管理面页签统一、UI 视觉手册与列表修正

- 页签统一：内容切换与维度 / 模式切换全部改用 `src/components/ui/tabs.tsx`（shadcn Tabs default 变体），覆盖 Playground、官方计价草案、归属字典、告警与通知、上游跟踪、配额与模型、用量汇总与接入方等页面；`tabs.tsx` 字号与激活底色对齐项目 token（`--text-control`、`bg-card`）；新增 `tests/frontend/tabsUsage.test.mjs` 拦截手写 `role=tab` / `aria-selected`，`check-tracking.mjs` 改用 `tab` 角色定位；视觉规范 §3.6 补 Tabs 规范与参考写法。
- 新增 `/ui`「UI 视觉手册」页（侧栏：观测与系统 → UI 手册，登录可见）：12 个分区展示设计原则、颜色与字阶 token、材质与圆角、按钮、页签、表单、状态徽标、指标卡、表格四态、弹层浮层与写法禁忌，参考代码块可复制。
- 虚拟 Key 列表：首列复选框与文字留出间距、表头与行内对齐；操作列补「操作」表头、固定列宽与左侧分隔线，操作按钮改为 `px-2` 并留间距，避免挤压和遮挡「近况」列。
- 测试：前端纯函数测试 50 条通过；1280 / 1440 宽度下浏览器实测列表与手册页无横向溢出、页签与弹层交互正常。

### 官方计价草案面板：模型页签与单价显示

- 草案面板按模型分页签，一次只展示一个模型的草案；「未建模条款」固定为最后一个页签，按模型分组列出所有条款和条数，勾选状态变化在页签上标「未纳入」；校验失败自动切到出错字段所在页签。
- 单价输入改为按原币 / 百万 token 填写（最多 6 位小数，如 `2`、`0.04`），提交时换算成微单位（1e-6 原币）；标签和提示按草案币种显示 `¥`/`$`，不再出现固定美元示例；草案原值摘要补上缓存读取与缓存写入。
- `money.ts` 新增 `microsToPriceInput` / `priceInputToMicros` 与纯函数单测；`check-pricing-drafts` 回归补页签顺序、未建模条款面板、单价换算与文案断言。

### 签发后显示可复制的网关地址

- `GET /api/system/config` 增加 `gateway_public_url`（环境变量 `GATEWAY_PUBLIC_URL`，未配时退回 `GATEWAY_BASE_URL`），供客户端配置 Base URL 用；`compose.prod.yaml` 补 `GATEWAY_PUBLIC_URL=http://127.0.0.1:8080`。
- 签发（含轮换）成功后的明文卡新增「网关地址」一栏和独立复制按钮，并提示 OpenAI 兼容 SDK 需在地址后加 `/v1`；`check-keys` 回归覆盖地址展示与剪贴板内容。

### 预算执行情况（M5.10）

- `GET /api/quotas` 与对话 `list_quotas` 的每条配额策略补充 `remaining`（三项上限相对当前周期用量的差额，可为负表示超支，未设上限或 `-1` 不限为 `null`）与 `over_by`（超支量）；`used_percent` 口径不变。
- 用量汇总页卡片改为「预算执行情况」：列出设置了至少一项上限的配额策略，按已用比例排序，显示已用百分比（≥80% 告警、≥100% 红色）、请求 / 令牌 / 花费的已用、上限与余量（负值显示超支）、周期与软硬限（软限标明只提醒不拦截）。
- 设计口径见 `design/ai-gateway-管理面配额与预算设计.md`。

### 未计价跟踪（M5.9）

- 新增只读接口 `GET /api/usage/unpriced`（权限 `usage.summary.read`，沿用数据范围过滤）：按单一维度（org / team / project / user / agent / key / model）统计缺价格（模型无任何价格条目）、缺令牌数（`usage_daily.not_captured`）、无接入点（`endpoint_id` 为空且状态码 ≥ 400）三类未计价调用，返回未计价令牌数与占比、分原因调用计数与可下钻明细，支持 `reason` 过滤；旧用量库缺新维度列时返回空结果而不报错。
- 用量汇总页新增「未计价跟踪」卡片：固定展示未计价占比与三类原因计数，支持维度与原因切换的明细表；对话新增只读工具 `usage_unpriced`。
- 设计口径见 `design/ai-gateway-管理面用量汇总设计.md` 第 8 节。

### 对话工具补齐（M12.11 / M12.12）

- 新增只读工具 4 个：`list_users`、`list_teams`、`list_projects`、`list_agents`（权限分别为 `user.read` / `team.read` / `project.read` / `identity.read`），可按组织、团队、状态或关键词过滤，带 A2UI 表格；缺身份模型表失败关闭。
- 新增写表单 24 个（当前共 55 个写表单）：用户（`user_upsert` / `user_disable` / `user_enable` / `user_delete`）、组织删除（`org_delete`）、组织成员（`org_member_upsert` / `org_member_remove`）、团队与成员（`team_upsert` / `team_disable` / `team_enable` / `team_delete` / `team_member_upsert` / `team_member_remove`）、项目（`project_upsert` / `project_disable` / `project_delete`）、Agent（`agent_upsert` / `agent_disable` / `agent_enable`）、密钥（`key_set_note` / `key_set_alias` / `key_block` / `key_unblock` / `key_delete`）。预填读身份库现状，缺表 / 缺列明确拒绝；权限动作按现有矩阵映射；前端 `chatFormOps` 产出与页面一致的变更文档，仍走预览确认与敏感操作二次认证。
- 修正对话工具自检中的读写工具数量断言；`check-chat` 回归补 4 个新增读工具的调用。

## [1.2.1] - 2026-12-20

V1.2.1「身份模型对齐 LiteLLM」：把原来的「主体」模型迁移为「组织 → 团队 → 项目 → 用户 → 密钥」五层归属，补齐实体管理、成员与管理员委托、配额作用域、模型可见性约束与密钥生命周期，并完成旧模型（主体 / 账号绑定 / 字典项目 / `subject_id`）与客户维度的退场。

### 身份与租户模型（对齐 LiteLLM）

- **身份库 keys 迁移到 v13**：v7 新增 `users`、`organization_memberships`、`teams`、`team_memberships`、`projects`、`agents` 表与 `virtual_keys` 归属列（`user_id`/`organization_id`/`team_id`/`project_id`/`agent_id`/`is_service_account`/`metadata`）并回填旧主体与字典项目；v8 补齐迁入用户的组织成员关系；v9 重建 `virtual_keys` 去掉 `subject_id`、删除 `subjects` 表并清理旧字典项目行；v10 增加 `virtual_keys.blocked`；v11 删除 `customers` 表；v12 增加 `organizations.models`；v13 增加 `virtual_keys.key_alias`。
- **数据面新归属校验**：按用户 / 团队 / 项目 / Agent / 组织 / 成员关系逐层失败关闭校验（`key_owner_missing`、`user_disabled`、`team_disabled`、`project_team_mismatch` 等稳定原因）；封禁密钥返回 `key_blocked`（与不可逆吊销 `key_disabled` 分开）；旧 `subject` 链已移除，老库须先迁移。
- **用量库与配额**：用量库 v5 增加 `user_id`/`team_id`/`agent_id` 事件与日汇总维度并回填旧主体，v6 移除已退场的 `customer_id` 维度；登记库 v9 把 `quota_policies` 作用域扩到组织 / 团队 / 团队成员 / 项目 / 用户 / 密钥，v10 增加 Agent 作用域，v11 移除客户作用域；请求路径同时检查各层（组织 / 团队 / 团队成员 / 用户 / 项目 / 密钥 / Agent）并执行上下级上限约束。
- **管理面写入/读接口**：`admin apply` 新增 `user.*`、`org.member.*`、`team.*`、`team.member.*`、`project.*`、`agent.*`、`user.merge`，与 `org.delete` / `user.delete` / `team.delete` / `project.delete` 物理删除（被引用时拒绝、审计保留改前快照）；`key.create` 支持新归属与别名，新增 `key.set_note` / `key.set_alias` / `key.block` / `key.unblock` / `key.delete`；用户停用或移出团队级联停用非服务账号密钥；新增 `GET /api/users`、`/api/teams`、`/api/projects`、`/api/agents`（列表 / 详情）、`/api/organizations/{id}` 详情与实体活动时间线；组织管理员与团队管理员写入按绑定 / 所属团队裁剪；权限矩阵动作扩至 30 项（新增 `user.*` / `team.*` / `project.*` 粒度动作与相关路由映射）；账号与旧绑定可通过 `python -m server.auth.identity_sync` 批量回填身份库。
- **管理面前端**：新增用户、团队、项目、组织详情与 Agent 管理页面（指标卡、成员 / 项目 / 密钥、活动时间线、近 7 天调用趋势、配额与预算余量、本月估算花费）；新建 / 编辑 / 停用 / 启用、成员增改删、在团队下新建项目、项目内签发密钥、服务账号入口、批量停用启用 / 吊销、密钥详情与编辑（备注、可用模型、到期、别名、封禁解封、删除）、实体物理删除；密钥页支持新归属列展示与类型 / 归属筛选；签发表单支持「个人 / 团队成员 / 团队服务账号 / Agent」归属选择。

### 数据面（Rust 网关）

- **模型列表 `GET /v1/models`**：按密钥可见模型过滤（组织发布矩阵 × 组织 / 团队 / 项目模型名单 × 密钥 `allowed_models`，只列当前快照已加载的模型组）；按 `anthropic-version` 请求头切换 OpenAI / Anthropic 两种返回格式，401 错误信封同样切换；列表请求不产出用量事件，只写一条请求观测；单上游模式返回空列表。
- **模型可见性扩展**：`organizations.models` / `teams.models` / `projects.models` 三级名单与密钥可用模型叠加生效，空或缺省不限、`*` 放行，任一命中即可见；不可见按模型不存在处理（404）。
- **配额与限流**：作用域为组织 / 团队 / 团队成员 / 项目 / 用户 / 密钥 / Agent（客户维度已退场），三条入口共用同一套层级判定；软限只计数，硬限返回 429，异常 fail-open。

### 旧模型与客户维度退场

- 下线「主体管理」「账号管理」「账号绑定」「归属字典-项目」页面与接口；主体相关写操作、`GET /api/subjects` 与对应对话工具 / 表单删除；登录账号并入用户详情的「登录账号」卡片，数据范围改由组织成员关系与团队关系推导。
- 归属字典只保留应用 / 工具，密钥签发必须给用户 / 团队 / Agent 归属；`key.create` 删除旧 `subject_id` 兼容链。
- Customer 客户维度整套退场：删 `customer.upsert`、`x-ai-gateway-customer-id` 采集、客户端「客户管理」页面、用量与配额中的客户维度；对外合作方统一走外部组织（`organizations.kind=external`）。

### 兼容性与升级

- 终态库版本：身份库 keys v13、登记库 v11、用量库 v6。继续使用 `admin migrate --registry <path> --keys <path> --usage <path>`（先备份、失败还原，可 `--plan` 预览）；迁移不自动运行。
- 身份库 v9 之后旧 `subjects` 表与 `virtual_keys.subject_id` 已删除，数据面与管理面均只认新归属模型；旧库未迁移时网关启动探测失败，需先迁移并重启。
- 旧账号 / 旧绑定可用 `python -m server.auth.identity_sync --admin-db <path> --keys-db <path> [--plan]` 回填身份库；同人不同 id 可用变更文档 `user.merge` 手工合并。

### 工程与测试

- 管理面后端按领域分包（`server/core` / `auth` / `pricing` / `chat` / `subscriptions` / `tracking` / `usage` / `system`），后端单测迁到 `tests/backend/`；新增路由层接口单测，后端行覆盖率门 79%。
- 数据面新增 Rust 单元测试覆盖率门 80%（`scripts/gateway-coverage.sh`，`-C instrument-coverage` + `llvm-cov`）。
- 新增 `.githooks/`（pre-commit 快检查 + pre-push 按改动跑单测与覆盖率门）与 GitHub Actions CI 流水线（管理面单测 / 覆盖率 / 前端构建 + 数据面 fmt / clippy / 全量测试 / 覆盖率）。
- 浏览器端到端回归脚本 40 支（`aigateway-admin/scripts/run-checks.sh`），含新增的身份模型与实体增改停回归。

## [1.2.0] - 2026-12-19

V1.2「管得住」封版：配额与限流、模型可见性、路由与可靠性集中配置、被拒请求记录、告警与通知、账号数据范围绑定、找回密码，以及计价规则、订阅套餐、积分包、平台费与上游动态跟踪。

### 数据面（Rust 网关）

- **模型可见性**：登记库 `model_groups` / `model_group_visibility` 与身份库 `virtual_keys.allowed_models`；未发布、不在可见组织或不在密钥名单的模型按不存在处理（404）。
- **配额与限流**：登记库 `quota_policies`，支持组织 / 项目 / 密钥三级、日 / 月 / 总量周期、金额 / 令牌 / 请求 / 并发上限与 rpm / tpm；软限只计数，硬限返回 429（`rate_limit_error`）。进程内近似计数，管理面可同步外部金额消耗；判定异常 fail-open。
- **被拒请求记录**：用量库新增 `rejected_requests`，401 / 413 / 415 / 429 记录来源地址、UA 摘要、脱敏前缀与原因，不落请求体与明文。
- **路由与可靠性配置**：登记库 `settings` 新增 `routing.policy`（故障转移开关、是否允许跨服务商、候选顺序）、`upstream.timing`（连接 / 响应头超时、重试次数）与 `circuit.policy`（熔断阈值与冷却），重载生效；新增选路预演 `POST /admin/route-preview`。
- **迁移**：登记库 v8、身份库 v6（联系人与密钥可用模型）、用量库 v4（被拒记录与配额用量）；`admin migrate` 按版本「缺才补」，不自动运行。
- **管理接口**：`GET /admin/quota-usage`、`POST /admin/route-preview`、`POST /admin/quota-spend`。

### 管理面

- **模型组与配额**：`/api/model-groups`、`/api/quotas`、`/api/quotas/sync-spend`、`/api/routing-policy`、`/api/routes/preview`、`/api/denied-requests`；新增「配额与模型」「被拒请求」页面；组织管理支持联系人姓名与邮箱。
- **告警与通知**：管理库 v7 新增 `notification_channels`、`alert_rules`、`alert_silences`、`alert_events`、`alert_deliveries`；默认规则覆盖配额阈值（50% / 80% / 100%）、成本异常（日环比、单 key、单价变化）、上游故障（熔断、5xx、首字节恶化）、凭证到期与上游密钥轮换；通知渠道支持 Webhook / 飞书 / 企业微信 / 邮件，只保存环境变量名引用，失败重试不阻塞写入；新增「告警与通知」页面。
- **账号绑定与数据范围**：管理库新增 `admin_account_bindings`；外部账号可绑定一个组织或若干项目，只收窄读取范围、不授予写操作；每次请求跨库校验组织 / 项目启用，失败关闭；新增「账号绑定」页面，组织 / 项目创建与版本读取均按范围过滤。
- **找回密码与安全通知**：`POST /api/auth/forgot-password`（通用响应防枚举）、一次性重置令牌（10 分钟、只存 SHA-256、重置后撤销全部会话并写审计）、管理员生成一次性重置链接；改密与管理员重置后发送安全提醒（失败只告警不回滚）；新增 `/reset-password` 页面与登录页入口。
- **计价与订阅**：计价规则集、订阅套餐、积分包与充值、平台费 / BYOK 费版本化发布（`price_rule.publish` / `billing_plan.publish` / `credit_pack.publish` / `provider_fee.publish`，敏感操作二次认证、审计分类 price），订阅方案模板与订阅管理、订阅成本月度分摊与调整单（M5.15–M5.18）。
- **上游动态跟踪**：接入方数据源模板、跟踪范围与覆盖源、每日自动检索与原文快照、变化识别、模型分析提案、概览待处理提示、提案确认 / 忽略 / 驳回、同键合并、有效期切换、运行状态与审计（M15.1–M15.12）。
- **对话工具**：新增只读工具 `list_quotas`、`list_model_groups`、`list_alerts`（共 33 个读工具）与写表单 `quota_upsert` / `quota_remove` / `model_group_upsert` / `key_set_allowed_models`（共 40 个写表单，继续遵守「预览确认后才落库」）。

### 兼容性与升级

- 管理库自动迁移到结构 v7；登记库 / 身份库 / 用量库使用 `admin migrate --registry <path> --keys <path> --usage <path>` 升级到 v8 / v6 / v4（先备份、失败还原，可 `--plan` 预览）。
- 已有老库在未迁移时维持原行为：管理库缺新表时相关接口返回 503，数据面看不到新列时按未配置处理。
- 版本号：网关 crate 与管理面 `package.json` 统一为 `1.2.0`。
