# 122 已上线模块对话只读工具补齐与双线权限一致

- 关联议题：#122（并入 #123）
- 适用规范：[admin-python.md](../conventions/admin-python.md)、[frontend.md](../conventions/frontend.md)、[clean-code.md](../conventions/clean-code.md)
- 预期偏离：无

## 背景与约束

对话通道已有 45 个只读工具与按角色/动作裁剪、执行前复判机制（`aigateway-admin/server/chat/tools.py:2023`、`routes.py:266`、`auth/permissions.py:233`），对话面板(ChatUI)只对平台管理员、运维、成本管理员、内部只读四个内部角色开放（`chat.use`）。存量缺口按 AC-1 至 AC-3：

- 入驻与单点登录(Single Sign-On, SSO)无任何对话读工具；入驻读接口（`GET /api/onboarding/mail`、`/mail/templates`、`/policy`、`/deliveries`）全部挂在写动作 `onboarding.write` 上，只有平台管理员可读，运维、成本管理员、内部只读连页面接口都被拒。
- 对外模型目录（`catalog.read`）与被拒请求（`audit.read`）已有页面与接口，无对应对话读工具。
- 约束：只读、不改配置；不返回简单邮件传输协议(Simple Mail Transfer Protocol, SMTP)密码/密文、SSO 客户端密钥等凭据；不改既有 45 个工具与 #238 的裁剪/复判机制；不改数据结构、不新增 HTTP 接口、不碰网关；不纳入未上线的机器令牌列表；入驻/SSO 写操作与 #127 边界不变。

## 方案

### 一、权限口径：新增只读动作 `onboarding.read`，读写分离

新增动作 `onboarding.read`：看平台入驻邮件配置与模板、默认开通策略、投递记录、待重试投递、SSO 提供商与外部身份绑定（不含凭据）。矩阵：平台管理员/运维/成本管理员/内部只读「允许」，内部成员/组织管理员/组织成员「禁止」，机器账号「永不授予」。与租户级只读（`config.read`、`catalog.read`）同口径；写仍归 `onboarding.write`（四个内部角色外无授权）。

路由分类只拆读：四个入驻 GET 从 `onboarding.write` 改为 `onboarding.read`；PUT、测试发送、模板预览/重置/测试、投递与开通任务重试仍为 `onboarding.write` 且二次验证不变。管理面入驻页路由与侧栏入口改挂 `onboarding.read`；页面内改为按 `onboarding.read` 放行、按 `onboarding.write` 控制写控件（无写权限时只读展示，保存/测试/重试隐藏；后端仍以 `onboarding.write` 拦截，前端隐藏不是权限边界）。

对照页面现有动作，两条线一一映射：入驻页读数据 → `onboarding.read`；安全页自助绑定/提供商 → `onboarding.read`（本人绑定）与 `account.read`（查他人账号绑定，沿用 `/api/auth/accounts/{id}/identities`）；模型目录页 → `catalog.read`；被拒请求页 → `audit.read`。

### 二、对话只读工具：新增 8 个，全部复用页面读函数

| 工具 | 入参 | 共用数据来源与返回（字段白名单） | 动作 |
| --- | --- | --- | --- |
| `onboarding_mail_settings` | 无 | `OnboardingStore.get_mail_settings` + `mail_routes._public_settings`：启用、主机/端口/加密方式、账号名、发件人、回复/支持邮箱、站点名、访问地址、`password_configured` 与设置时间、系统邮件密钥是否可用、更新人与时间；不含密码与密文 | `onboarding.read` |
| `list_onboarding_templates` | `template_key` 可选 | `store.list_mail_templates` + `_template_payload`：列表返回模板键、主题、版本、更新人与时间、正文字数；指定键返回该模板主题与正文（与页面同字段） | `onboarding.read` |
| `onboarding_policy` | 无 | `store.get_onboarding_policy` + `routes._policy_payload`：自助注册开关、允许域名、默认账号类型/角色、默认组织/团队/项目/模型、更新信息、校验结果与公共域名提醒 | `onboarding.read` |
| `list_onboarding_deliveries` | `status`/`mail_type`/`related_kind`/`related_id`/`limit` | `store.list_mail_deliveries` + `_public_delivery`（`_DELIVERY_PUBLIC_FIELDS`）：投递类型、模板与版本、收件人、关联对象、状态、尝试次数、`next_attempt_at`、`last_error`、创建/更新/发送时间；`failed`/`pending` 即失败/待重试任务 | `onboarding.read` |
| `list_sso_providers` | 无 | `sso_routes.get_sso_registry().public_providers()`：仅已启用的提供商编号、显示名、图标；不返回客户端标识、密钥、地址或环境变量 | `onboarding.read` |
| `list_sso_identities` | `account_id` 可选 | `onboarding.sso.list_sso_identities`：默认查当前账号（与安全页一致）；传 `account_id` 查指定账号（与用户详情页一致）；字段为提供商、外部主体、提供商侧邮箱、验证/绑定/最近登录时间。传 `account_id` 时额外要求 `account.read`，越权执行前拒绝 | `onboarding.read`（+`account.read`） |
| `list_catalog_models` | `model_id` 可选 | 抽出 `catalog_governance.query_catalog_models(main, ctx)`，路由与工具共用 `read_model_groups`、`_online_models`、`_catalog_visible_group`、`catalog_model_payload`：模型标识、显示名、说明、上下文/输出上限、在线状态、`public_price`、`metadata`、采样时间与价格说明；不返回成本价、路由、凭证 | `catalog.read` |
| `list_denied_requests` | `status_code`/`reason`/`limit` | 抽出 `catalog_governance.query_denied_requests(main, ctx, ...)`，路由与工具共用：时间、请求编号、路径、状态码、原因、脱敏密钥前缀、来源地址、客户端、明细、组织编号；不含请求体与明文密钥 | `audit.read` |

- **越权拒绝**：工具声明按动作在 `_tool_schemas(role)` 过滤；模型发起调用后在 `_reply` 与 `run_tool` 用同一动作集合复判，越权直接返回无权限，不执行查询。`list_sso_identities` 的 `account_id` 额外动作沿用 `_tool_actions_for` 的附加动作检查，在取数前拒绝。
- **数据范围**：`list_catalog_models` 与 `list_denied_requests` 复用页面同一套角色与组织范围判定（`permissions.evaluate`、`bindings.bound_ok`、`bindings.scope_for_ctx`）。被拒请求保持页面口径：平台管理员/运维/内部只读看全部，成本管理员只看 `quota_exceeded`/`rate_limited` 且在 LIMIT 前过滤，绑定组织角色只看本组织、缺组织列时失败关闭返回空。当前能进对话的四个内部角色均为不受限范围；将来若有绑定角色获准对话，共用函数自动保持两条线一致。
- **角色上下文传递**：对话工具原只传 `role`；为复用数据范围与“本人/指定账号”判定，仅对新增工具把会话上下文（账号编号与角色）传到工具函数（扩展 `chat_tools.dispatch` 的调用面），既有 45 个工具签名、映射与返回不变。
- **凭据零返回**：邮件设置不取内部密文列，SSO 提供商只取公开信息，身份绑定只返回绑定字段；结果再经对话日志 `chat/logs.py:60` 的递归脱敏落库。
- **展示**：在 `chat/a2ui.py` 为新增工具补表格分支（沿用 `MAX_TABLE_ROWS` 上限），结构化结果在对话面板显示为表格；失败沿用统一告警文本。

### 三、页面线、共用判定与审计口径

- 入驻页四个读页签走同一批 GET 接口与同一投影函数；读接口改为 `onboarding.read` 后，运维/成本管理员/内部只读可只读查看，平台管理员功能不变。
- 安全页仍走自助接口（`GET /api/auth/sso/identities`、公开提供商列表），模型目录页与被拒请求页仍走原接口；工具调用抽出的共用查询函数，不新开旁路、不新增 HTTP 端点的第二套逻辑。
- 两条线共用动作矩阵、路由分类与数据范围判定；读操作不写业务审计事件（页面现状亦如此），对话线每轮工具调用与结果按既有 `chat_turn_logs` 脱敏留痕，写操作与二次验证链路不变。对话线只读，不写配置。

## 取舍

- **新增 `onboarding.read`，不沿用 `onboarding.write`**：沿用会让运维、成本管理员、内部只读在页面和对话都看不到入驻数据，双线一致只剩平台管理员，且读仍绑在写权限上。拆出一个租户级只读动作，写边界与二次验证原样保留。
- **不新增 `sso.read`、不复用 `config.read`**：SSO 与入驻同属一个模块、页面范围与角色一致，多一条动作无差异；复用 `config.read` 会混淆网关配置与平台账号配置语义，后续授权无法单独收紧。
- **查他人绑定沿用 `account.read`，查本人绑定用 `onboarding.read`**：与安全页（本人）和用户详情页（账号读取权限）现行边界一致，不因本次放开跨账号身份查询。
- **失败/待重试任务落投递记录**：入驻页只展示 `failed`/`pending` 投递及重试按钮；开通任务表没有页面读入口，按“不改入驻页面功能与数据”和双线一致，本次不新增其读工具（失败会进告警事件）。需要页面查看开通任务时另开议题。
- **模板正文只在指定模板键时返回**：列表保持紧凑，避免通知/模型工具结果被截断；指定键与页面同字段且不含凭据。
- **对外单价保持 `public_price: null`**：现有模型目录页与接口未定义对外价格口径，不拿成本价冒充；工具返回与页面相同的说明。

## 对钱、权限、数据结构、对外协议的影响

- **钱**：无。不改计价、计费、额度；模型目录不暴露成本价或加价。
- **权限**：新增 1 个动作（矩阵 34 → 35）与 8 个工具映射；四个入驻 GET 从 `onboarding.write` 改为 `onboarding.read`，运维/成本管理员/内部只读由 403 变为可读，平台管理员不变；内部成员/外部/机器角色仍被拒；写端点、重试、二次验证与 `account.read` 边界不变。权限对照页、会话权限与对话工具清单随矩阵自然增加。
- **数据结构**：无。不建表、不迁移、不写库；只读现有管理库、用量库与登记库。
- **对外协议**：无破坏性变更。不新增 HTTP 路由；入驻 GET 响应形状不变，只改授权动作；`/api/chat/info` 工具清单与工具声明新增 8 项（角色可见数量随之增加），`/api/auth/permissions` 增加一个动作；SSE 事件形状与既有 45 个工具字段不变。兼容：旧页面与接口调用方不受影响；非平台管理员内部角色对入驻 GET 的结果从 403 变为允许属预期行为变化。

## 回滚

改动集中在权限矩阵与路由分类、对话工具声明与处理、共用查询函数抽取、入驻页/侧栏权限门与只读控件。撤销本次提交即回到原状：新增动作与工具消失，入驻 GET 恢复只读挂写权限，页面恢复平台管理员专属；没有库结构变更或数据写入需要清理，已有对话日志按原机制保留。回滚后既有 45 个工具与 #238 机制不受影响。

## 验证映射

验证方式与测试名由测试工程师在测试方案中确定；下表只写落点与可观察行为。

| 验收条件 | 设计落点 | 验证方式 |
| --- | --- | --- |
| AC-1 | 入驻邮件配置/模板/策略/投递（含失败与待重试）与 SSO 提供商、外部身份绑定工具；共用页面投影函数 | 同一账号在对话面板逐项询问并与入驻页、安全页（或对应 GET 返回）核对数据一致；确认结果无 SMTP 密码/密文、SSO 客户端密钥；对比操作前后配置、模板、策略、投递状态无变化 |
| AC-2 | 模型目录与被拒请求工具；共用目录可见性/被拒请求范围函数 | 有权限角色在对话面板询问对外模型目录（标识、上下文/输出上限、状态、对外单价及说明）与最近被拒请求，与模型目录页、被拒请求页接口逐项一致；成本管理员只见配额/限流原因；无权限角色工具不可见或直接调用被拒绝、不触达数据 |
| AC-3 | `onboarding.read` 矩阵、路由拆分、工具映射与执行前复判、页面门与只读态 | 按角色列页面可访问模块/接口与对话可用工具对照，页面允许与工具可见/返回一致，页面拒绝与工具不可见且执行前拒绝一致；外部账号进入对话被拒；越权工具调用（含指定他人账号查绑定）返回无权限；既有 45 个工具声明、映射与返回回归不变 |

## 人话讲解

**一句话**：给对话面板补上 8 个只读查询（入驻邮件/模板/策略/投递、SSO 提供商/身份绑定、对外模型目录、被拒请求），并把入驻“读”从“写”权限里拆出来，让页面和对话看到同一批数据、守同一条权限线。

**打个比方**：以前入驻配置室的钥匙只发给能改配置的人，其他人连门都进不去；现在新配一把只看不改的钥匙，发给四个内部角色，同时在门厅装一本同样的登记簿（共用查询与权限判断），不管从门进还是在对话里问，看到的都是同一本记录，且保管箱里的密码和密钥始终不拿出来。

**具体怎么改**：

1. 权限矩阵新增只读动作 `onboarding.read`，给平台管理员、运维、成本管理员、内部只读；入驻页四个读取接口和页面入口改用它，保存、测试、重试仍要写权限和二次验证。
2. 对话工具新增 8 个，直接调用页面现有的读函数与字段白名单；工具继续按动作裁剪，模型硬要调没权限的工具会在执行前被拒。
3. 模型目录、被拒请求分别沿用 `catalog.read` 与 `audit.read`，并把角色/组织范围与字段投影抽成共用函数；成本管理员看被拒请求仍只看到配额/限流原因。
4. 查自己的 SSO 绑定与安全页一致；查别人账号的绑定仍要多一道账号读取权限，与用户详情页一致；提供商列表只给编号、名称和图标，不给客户端密钥。

**容易混淆的地方**：

- **“给内部角色看”不等于给所有账号看**：只有四个内部角色获得只读权限；内部成员、组织角色、外部账号和机器账号都被拒，外部账号照旧进不了对话。
- **对外单价现在是空值不是漏做**：模型目录页本来就未定义对外价格，接口返回 `public_price: null` 并附说明，对话工具照实返回，不拿成本价顶替。
- **模板正文按需查**：列表只给主题、版本等摘要，指定模板键才给正文，避免一次塞进过多内容；里面没有凭据。
- **失败/待重试任务指投递**：就是入驻页投递记录里的失败与待重试投递（带尝试次数、下次重试时间、错误）；没有页面入口的开通任务本次不开对话工具。

**总结**：补齐入驻/SSO、模型目录、被拒请求 8 个只读对话工具，新增 `onboarding.read` 把页面读权限与写权限分开，两条线共用查询、权限、范围与脱敏口径，既有 45 个工具和写路径不变。

## 检索证据

- `gh issue view 122 --repo OntologyAgent/ai-gateway --json number,title,state,labels,body,comments` | 议题 #122 正文与盘点评论 | 正文 SHA-256 `3aee8c1f227cd46076437ec3ab7e1f8bcc68ca8b189ad500dafb7e816372a0a5`；缺口为入驻/SSO、对外模型目录、被拒请求读工具 | 2026-12-30
- `gh issue view 123/127/230/238 --repo OntologyAgent/ai-gateway` | 相邻议题 | #123 已关闭并入 #122；#238 已实现裁剪与执行前复判；#127 为入驻/SSO 写操作；#230 为会话上下文 | 2026-12-30
- `rg` | `rg -n "READ_TOOLS|ROLE_AWARE_TOOLS|def dispatch" aigateway-admin/server/chat/tools.py` | 仓库 | `READ_TOOLS` 45 项（:2023）、`dispatch`（:2512）；工具经 `routes.py:266/336` 按动作裁剪与执行前复判 | 2026-12-30
- `rg` | `rg -n "onboarding.write|_ACTION_ROUTES|READ_TOOL_ACTIONS|MATRIX_ZH" aigateway-admin/server/auth/permissions.py` | 仓库 | 34 个动作（:38/:79）；`READ_TOOL_ACTIONS` 45 项（:233）；入驻 GET 路由挂 `onboarding.write`（:427-437）；无入驻读动作 | 2026-12-30
- `rg` | `rg -n "_public_settings|_public_delivery|_template_payload|_policy_payload|list_mail_deliveries" aigateway-admin/server/onboarding` | 仓库 | 邮件/模板/策略/投递投影与查询函数位置；邮件设置读取不含密码密文 | 2026-12-30
- `rg` | `rg -n "list_sso_identities|public_providers|admin_list_account_identities|list_sso_providers" aigateway-admin/server/onboarding` | 仓库 | 自助与管理端身份绑定读函数；提供商公开字段仅编号/显示名/图标；提供商由环境变量构建 | 2026-12-30
- `rg` | `rg -n "catalog_models|denied_requests|_catalog_visible_group|catalog_model_payload|public_price" aigateway-admin/server/system/catalog_governance.py` | 仓库 | 目录可见性与字段白名单（:1450-1489）；对外单价暂为 `null`（:1465 起）；被拒请求按角色/组织裁剪（:1849） | 2026-12-30
- `rg` | `rg -n "onboarding|security|denied-requests|catalog" aigateway-admin/src/App.tsx aigateway-admin/src/components/app/AppSidebar.tsx aigateway-admin/src/pages/Onboarding.tsx` | 仓库 | 入驻页/侧栏挂 `onboarding.write`（`App.tsx:153`、`AppSidebar.tsx:105`、`Onboarding.tsx:252`）；安全页无动作门禁，目录/被拒页已按对应动作门禁 | 2026-12-30
- `rg` | `rg -n "record_turn|redact_value|SENSITIVE_KEYS" aigateway-admin/server/chat/logs.py` | 仓库 | 对话每轮工具调用与结果经递归脱敏后落库（:60/:86） | 2026-12-30
- 归档 | 《AiGateway-管理面对话只读覆盖设计》§9 与 `account-onboarding-email-invites` 约束 C-006 | 主检出同级归档 | 记录入驻/SSO 读工具缺口与历史“凭据、模板不进对话”约束；本设计按当前故事补齐非凭据配置查询，模板正文仅按模板键显式返回，凭据仍零返回 | 2026-12-30
- [references/README.md](../references/README.md) | 参考实现登记 | 文档 | 本次为内部管理面只读工具与权限矩阵，不涉及数据面/协议转换或外部库接口，未借用参考实现代码 | 2026-12-30
