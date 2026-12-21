# 更新记录

本文件记录 AiGateway 对外发布的版本变化。数据面在 `gateway/`（Rust），管理面在 `aigateway-admin/`（Python + React）。

## [Unreleased]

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
- 用量汇总页新增「未计价跟踪」卡片：固定展示未计价占比与三类原因计数，支持维度与原因切换的明细表；对话新增只读工具 `usage_unpriced`（读工具 36→37）。
- 设计口径见 `design/ai-gateway-管理面用量汇总设计.md` 第 8 节。


### 对话工具补齐（M12.11 / M12.12）

- 新增只读工具 4 个：`list_users`、`list_teams`、`list_projects`、`list_agents`（权限分别为 `user.read` / `team.read` / `project.read` / `identity.read`），可按组织、团队、状态或关键词过滤，带 A2UI 表格；缺身份模型表失败关闭。
- 新增写表单 24 个（共 62 个）：用户（`user_upsert` / `user_disable` / `user_enable` / `user_delete`）、组织删除（`org_delete`）、组织成员（`org_member_upsert` / `org_member_remove`）、团队与成员（`team_upsert` / `team_disable` / `team_enable` / `team_delete` / `team_member_upsert` / `team_member_remove`）、项目（`project_upsert` / `project_disable` / `project_delete`）、Agent（`agent_upsert` / `agent_disable` / `agent_enable`）、密钥（`key_set_note` / `key_set_alias` / `key_block` / `key_unblock` / `key_delete`）。预填读身份库现状，缺表 / 缺列明确拒绝；权限动作按现有矩阵映射；前端 `chatFormOps` 产出与页面一致的变更文档，仍走预览确认与敏感操作二次认证。
- 修正对话工具自检中的读写工具数量断言；`check-chat` 回归补 4 个新增读工具的调用（当时读工具 32→36，随后未计价跟踪新增到 37 个）。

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
