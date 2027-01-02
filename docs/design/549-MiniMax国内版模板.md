# 549 MiniMax 接入方模板补齐国内版

- 关联议题：#549（缺陷，P2，v0.4.0）；被审故事正文规范化 SHA-256 `b7ab3566f5c934a53081f9072480f59843fd5ed9920b758c444d0ef798f42d87`（story-review 修订复审第 3 轮 PASS 8309369203；AC-1/AC-3 已按产品总监确认第 7 项修订为「名称区分 + 模板卡片/目录官网与取 Key 链接 + README 文档说明，不要求模板内说明字段」，原 PASS 8308962646 绑定正文 `441ca395…` 已被修订替代）。
- 产品总监书面确认：2027-01-02T22:35:52+08:00，设计确认清单 1~10 逐项确认（确认评论 https://github.com/OntologyAgent/ai-gateway/issues/549#issuecomment-8309191792 ，清单 https://github.com/OntologyAgent/ai-gateway/issues/549#issuecomment-8309167672 ）：只补标准 API 国内版；新增 `minimax-cn` / `MiniMax 国内版`，既有 `minimax` 仅改名 `MiniMax 国际版`、JSON 国内版在前；`minimax-coding` 不改名；字段按清单（含 Anthropic 端点与推导的 `/v1/models` 待实测）；国内版 `default_models` 列官方 5 个、接受国内外 5/2 差异；AC-2 判定按 2xx 且非空 `models`、集合对照 2027-01-02 官方摘录、不一致停下报产品经理；不改模板结构/前端；README 与总数断言同步；其他厂商不改；计价模板另开 #552。
- 核对基准：`origin/main` `5b912f32f82603e117b0990c756f5d39004ed185`（2027-01-02 fetch 最新，含 #544 合并 #548；`gateway/provider-presets.json` 仍为 14 个模板）。
- 适用规范：[rust.md](../conventions/rust.md)（`gateway/src/presets.rs` 模板目录数据与校验）、[clean-code.md](../conventions/clean-code.md)；不改前端，`frontend.md` 不适用；不改管理面后端，`admin-python.md` 不适用。预期偏离：无（模板仍为数据驱动，校验与代码零改动）。

## 背景与约束

接入方模板目录在 `gateway/provider-presets.json`，编译期嵌进网关二进制（`gateway/src/presets.rs:11`），经 `GET /admin/presets` 只读暴露（`gateway/src/admin.rs:888`），管理面不存副本、统一经 `aigateway-admin/server/system/gateway_presets.py` 读取。现有 14 个模板中 MiniMax 只有国际版：`minimax`（名称 `MiniMax`，标准 API，`openai_chat` `https://api.minimax.io/v1`、`anthropic_messages` `https://api.minimax.io/anthropic`、`models_url` `https://api.minimax.io/v1/models`、`models_auth` `bearer`、`balance` 为 `unsupported/no_public_api`，`default_models` 2 个）与 `minimax-coding`（`MiniMax M Plan`，国际版，余额走 `minimax_coding_quota`），没有国内版模板。

获取模型按模板 `models_url` + 接入方凭证发 `GET` + `Authorization: Bearer`，解析 `data[].id`（`gateway/src/admin.rs:560-591`、`598-660`）；新建向导走 `POST /api/provider-models`（`aigateway-admin/server/system/inventory_routes.py:236-300`），已有接入方走 `/api/providers/{id}/model-sync` 转网关 `POST /admin/providers/{id}/models`（`model_sync.py:226-266`）。上游非 2xx 时网关返回 `models_http_error` 带上游状态（`admin.rs:649`），国内 Key 用国际版模板请求 `api.minimax.io/v1/models` 得到 401，界面显示「模型列表接口返回 HTTP 401」。

约束：只改模板数据与文档；不改数据面认证/转发、权限矩阵与路由、库结构与迁移、订阅套餐口径与 #193 既有内容；不自动探测/切换区域；凭据只经环境变量或进程内存，不入仓库、Issue、证据、日志。官方依据（核对 2027-01-02）：国内 OpenAI 兼容文档 `https://platform.minimax.cn/docs/api-reference/text-openai-api` 列 `https://api.minimax.cn/v1` 与模型 `MiniMax-M4`、`MiniMax-M4-Highspeed`、`MiniMax-M3.1-Flash`、`MiniMax-M3`、`DeepSeek-Flash`；国内 Anthropic 文档 `https://platform.minimax.cn/docs/api-reference/text-anthropic-api` 列 `https://api.minimax.cn/anthropic`、Bearer；国际文档 `https://platform.minimax.io/docs/api-reference/text-openai-api` 列 `https://api.minimax.io/v1`（可选 `https://api-us.minimax.io/v1`）。两份文档均未列模型列表接口路径。

## 方案

### 一、模板目录一次列全（AC-1、AC-3）

在 `gateway/provider-presets.json` 的 `minimax` 条目之前新增一个模板，并把 `minimax` 改名；两个 MiniMax 标准 API 模板相邻（国内版在前、国际版紧随），`minimax-coding` 原位不动。其余 12 个模板（`deepseek`、`dashscope`、`volcengine`、`siliconflow`、`openrouter`、`openai`、`anthropic`、`zhipu`、`zhipu-coding`、`moonshot`、`kimi-coding`、`custom`）内容与语义不变，目录由 14 个变为 15 个。

| preset_id | name | 协议面与 Base URL | models_url / models_auth | default_models | balance | 官方依据与核对日期 |
| --- | --- | --- | --- | --- | --- | --- |
| `minimax-cn`（新增） | `MiniMax 国内版` | `openai_chat` `https://api.minimax.cn/v1`；`anthropic_messages` `https://api.minimax.cn/anthropic` | `https://api.minimax.cn/v1/models` / `bearer`（推导项，待国内有效 Key 实测） | 官方摘录 5 个：`MiniMax-M4`、`MiniMax-M4-Highspeed`、`MiniMax-M3.1-Flash`、`MiniMax-M3`、`DeepSeek-Flash`；`MiniMax-M4` 与 `MiniMax-M3.1-Flash` 沿用现有上下文/输出上限/输入模态/思考档位，其余 3 个只填 `client`/`upstream`、元数据留空 | `unsupported` / `no_public_api` | 国内 OpenAI 与 Anthropic 文档，2027-01-02 |
| `minimax`（改名） | `MiniMax 国际版`（原 `MiniMax`，`preset_id` 与语义不变） | `openai_chat` `https://api.minimax.io/v1`；`anthropic_messages` `https://api.minimax.io/anthropic` | `https://api.minimax.io/v1/models` / `bearer`（不变） | 保持现有 2 个不变（`MiniMax-M4`、`MiniMax-M3.1-Flash`） | `unsupported` / `no_public_api`（不变） | 国际文档，2027-01-02 |
| `minimax-coding`（不改） | `MiniMax M Plan`（不改名） | `https://api.minimax.io/anthropic`、`https://api.minimax.io/v1`（不变） | `https://api.minimax.io/v1/models` / `bearer`（不变） | 现有 2 个（不变） | `supported` `minimax_coding_quota` → `https://api.minimax.io/v1/api/openplatform/coding_plan/remains`（不变） | 保持 #193 既有口径 |

- 字段补齐：国内版 `family: MiniMax`、`category: official`、`icon_key: minimax`、`brand_color: #FF4D2A`、`website` 与 `api_key_url` 均为 `https://platform.minimax.cn`；`data_sources` 用国内官方页 `price: https://platform.minimax.cn/docs/pricing/overview` 与 `model: https://platform.minimax.cn/docs/api-reference/text-openai-api`（满足非 `custom` 模板必须登记来源的校验）。国际版 `website`/`api_key_url` 与 `data_sources` 保持 `platform.minimax.io`。
- `/v1/models` 路径官方页面未列，按既有获取模型实现（`GET models_url` + Bearer 解析 `data[].id`）与既有国际版模板 `https://api.minimax.io/v1/models` 对称推导，标为待国内有效 Key 实测验证项；不臆造。
- 不新增模板内说明字段、不改前端与对话线（AC-1 已按产品总监确认第 7 项修订）：模板卡片只显示名称与协议面，名称明确区分「MiniMax 国内版」与「MiniMax 国际版」；模板的官网与取 Key 链接（`website`/`api_key_url`）随目录提供并在向导第二步预填展示（`platform.minimax.cn` 对 `platform.minimax.io`）；网关与管理面 README 文档说明两者地址不同、密钥需与版本匹配使用。

### 二、文档与自动化同步清单（AC-1、AC-3）

- 实现改动：`gateway/provider-presets.json`（新增 `minimax-cn`、改 `minimax.name`、保持 `minimax-coding` 与其他模板不变）；`gateway/README.md:81`（14 个→15 个内置模板、不支持 6 个→7 个并补「MiniMax 国内版标准 API `no_public_api`」、说明国内/国际域名与密钥匹配）；`aigateway-admin/README.md:361`（14 个→15 个内置接入方模板）及模板相关说明补同一口径。
- 测试断言/夹具同步（由测试工程师在测试方案与测试中改，不属于本设计改动）：`gateway/src/presets.rs:1068` 精确计数断言 `presets.len() == 14` 改为 15；`gateway/src/presets.rs:1372` 不支持清单可按测试需要加入 `("minimax-cn", "no_public_api")`；`aigateway-admin/scripts/check-provider-balance.mjs` 的模板夹具映射如需按实现/测试同步。`scripts/check-providers.mjs` 只检查官方页签包含既有 id，不写死总数，无需为数量改。历史记录 `docs/design/195-*`、`docs/test/195-*` 不改；`docs/feature-map.md` 的 FM-06/FM-07 只校验分类页签与卡片存在，不写死模板数与名称，不改。

### 三、获取模型与判定口径（AC-2）

- 实现不改获取模型链路与错误呈现：国内版模板配国内有效 Key 后，网关按模板 `models_url` 发 `GET https://api.minimax.cn/v1/models`（Bearer），解析 `data[].id` 返回 `models`。
- 成功判定：接口返回 2xx 且网关返回非空 `models` 即「获取模型成功、不再认证失败」；与官方一致按 2027-01-02 官方摘录 5 个模型的集合对照，要求返回集合与摘录一致（同日口径）。若实测返回与官方页面不一致（多列、少列或名称不同），按证据记录并停下报产品经理确认口径，不静默判通过。
- 失败行为：错误 Key 或错配区域沿用现有 `models_http_error` + 上游状态的可读提示，不泄露 Key 内容；错配对照按 AC-2 允许的等效证明（静态模板/文档对照 + 既有错配失败证据）。凭据只经环境变量/进程内存，证据与日志敏感扫描 0 命中。

### 四、双线操作设计检查

- 页面路径：管理面新建接入方向导第一步「官方」页签出现相邻的「MiniMax 国内版」「MiniMax 国际版」卡片，第二步填国内有效 Key 后点「获取模型列表」；已有接入方详情用「同步模型」/「管理模型」。模板卡片只显示名称与协议面，目录模板的官网与取 Key 链接在第二步预填展示。
- 对话路径：不涉及模板管理，不新增对话工具，不改对话表单与文案；对话不可用时页面仍是完整入口。
- 共用：两线共用同一模板目录 `GET /admin/presets`、同一网关获取模型实现与现有权限（`config.read`/`config.write`/`probe.run` 不变），不新开旁路。

### 五、与关联议题的接口边界

- #552（技术债，计价模板对齐）：`aigateway-admin/server/pricing/official_price_templates.json` 的 MiniMax 条目仍绑定 `preset_id: minimax`，新增 `minimax-cn` 接入方按现行 `_resolve_preset_id` 不自动匹配；由 #552 跟踪对齐，不在本议题改计价模板或计价逻辑。
- #193：`minimax-coding` 订阅模板、`minimax_coding_quota` 额度适配器与套餐口径不改；国内 M Plan 另立议题。
- #195：向导分类、空态与加载失败逻辑不改；本设计只增删模板数据。
- #549 边界：不改数据面认证/转发、不自动探测/回退区域、不改权限与库结构。

## 取舍

- 新增独立 `preset_id: minimax-cn`，不把既有 `minimax` 改成国内版：既有接入方在登记库 `providers.type` 存的是模板键（`gateway/src/admin_apply/validate.rs:63`），改语义会让既有国际版接入方失配；代价是模板 14→15，并需同步数量断言与 README。
- 本次只补标准 API 国内版，不补国内 M Plan：避免牵动 #193 订阅模板、额度适配器与国内额度查询端点，范围可控；国内 M Plan 另立议题。
- 国内版 `default_models` 列 5 个、国际版保持 2 个：满足 AC 官方摘录对照又不改国际版既有推荐行为；代价是两版数量不对称（产品总监已确认接受）。
- 不改模板结构、前端与对话，用名称 + 官网/取 Key 链接 + README 说明：避免新增 `GET /admin/presets` 对外字段与前端渲染改动；代价是模板卡片本身没有一段说明文字，需要看文档。
- `/v1/models` 按既有实现与国际版对称推导，并指定实测不一致时停下报产品经理：官方页面未列该路径，不臆造、不用静态模板冒充实测成功。

## 对钱、权限、数据结构、对外协议的影响

- 钱：无。不改计价、计费、额度、配额、订阅套餐与用量统计；计价草案匹配缺口由 #552 另题跟踪。
- 权限：无。不改权限矩阵、路由动作、角色与绑定规则；模板仍只读随二进制发布，新增模板不新增权限。
- 数据结构：无。不改库表、索引、迁移与存量；`providers.type` 新增取值 `minimax-cn` 只是既有字符串列的新值，无结构约束变化。
- 对外协议：无新字段、错误码、环境变量或日志字段。`GET /admin/presets` 多返回一条模板、既有 `minimax` 的 `name` 展示值由 `MiniMax` 变为 `MiniMax 国际版`（`preset_id` 与字段结构不变）；获取模型与管理面接口形状不变。

## 回滚

回退本次提交即恢复 14 个模板、`minimax` 原名称与旧 README，无库迁移与数据写入；既有国际版接入方只依赖 `preset_id: minimax`，不受影响。若已用 `minimax-cn` 建好接入方，回滚时由管理员在测试环境停用或清理该接入方；不涉及生产数据与配置。

## 验证映射

验证方式与测试名由测试工程师在 `docs/test/549-*.md` 测试方案中确定；本表只写落点与可观察行为。

| 验收条件 | 落点与验证方式 |
| --- | --- |
| AC-1 | 模板目录对照：核对 `GET /admin/presets` 与 `gateway/provider-presets.json` 同时含 `minimax-cn`（`MiniMax 国内版`，`api.minimax.cn`）与 `minimax`（`MiniMax 国际版`，`api.minimax.io`），字段与上表及官方摘录逐项一致（含 `website`/`api_key_url` 与 `data_sources`），`minimax-coding` 与其他 12 个模板改前改后不变；页面人工验收：打开 `/providers` 新增接入方，官方页签可见相邻两张 MiniMax 卡片且名称区分国内版/国际版、卡片只显示名称与协议面（不要求模板内说明字段），进入第二步核对预填官网/取 Key 链接分别指向 `platform.minimax.cn` 与 `platform.minimax.io`；核对网关/管理面 README 的模板数量（15）与国内/国际地址、密钥需匹配说明；核对模板与文档无真实凭据。 |
| AC-2 | 获取模型实测：测试环境用受控国内版有效 Key（仅环境变量/进程内存）选国内版模板执行「获取模型列表」，核对接口返回 2xx 且 `models` 非空、成功展示模型列表，模型集合与 2027-01-02 官方摘录 5 个一致（不一致按证据停下报产品经理）；错误 Key 给可读认证失败提示且不泄露 Key；错配对照按等效证明核对国际版模板仍指向国际域名并可对照既有错配失败证据；保存脱敏证据与敏感扫描 0 命中。 |
| AC-3 | 回归对照：其他 12 个模板与 `minimax`（仅名称变更）、`minimax-coding` 的字段与行为逐项对照不变；国际版模板仍可正常选择、地址仍指向 `api.minimax.io`；无接入方模板管理权限账号仍被既有权限拒绝、权限矩阵与路由未改；不改数据面认证/转发与库结构；模板与文档不出现真实凭据；历史临时目录按测试方案自清。 |
| 独立验收 | 汇总 AC-1 至 AC-3 证据：国内/国际模板并存且区分清楚、国内有效 Key 获取模型成功且列表对照官方摘录、错配与无权限行为清晰、其他模板与既有能力不回归、无凭据泄露。 |

## 人话讲解

**一句话**：模板目录里多了一个「MiniMax 国内版」模板，原来的「MiniMax」改名叫「MiniMax 国际版」，国内用户选国内版填国内 Key 就能正常获取模型，不再拿国际地址去认证失败。

**打个比方**：MiniMax 的服务在国内和国际各开了一扇门，门牌不同（`api.minimax.cn` 和 `api.minimax.io`），钥匙也各开各的门。以前目录里只有国际那扇门的模板，国内用户拿着国内钥匙去开国际门，门口直接拒绝；现在把国内的门也挂上牌，并且把两块牌子写清楚「国内版」「国际版」，钥匙对不上门时会提示认证失败。

**具体怎么改**：模板目录新增国内版条目（名称「MiniMax 国内版」，地址指向国内官方域名，推荐模型按官方文档列 5 个），原国际版条目只改名为「MiniMax 国际版」、地址与推荐模型不动，MiniMax M Plan 和其余厂商模板不动。网关和管理面说明文档同步改成 15 个模板，并写明两边地址不同、密钥要和地区匹配。页面和对话的用法没有变化，还是新建接入方向导或已有接入方的「同步模型」「管理模型」里点获取模型。

**容易混淆的地方**：

- 只是模板名称和目录多了国内版，生成接入方后模板键是 `minimax-cn`；旧的国际版接入方模板键仍是 `minimax`，不受影响。
- 国内版模板的模型列表接口地址是按既有机制和国际版对称推出来的，官方页面没写这条路径，必须用国内有效 Key 实测；实测和官方文档不一致就停下来确认，不会装作通过。
- 这次不改 MiniMax M Plan 订阅模板，也不改权限、计费和数据面转发；官方计价草案暂不自动匹配国内版接入方，由 #552 单独处理。

**总结**：给模板目录补上 MiniMax 国内版并明确区分国内/国际版，让国内 Key 按国内地址获取模型成功，其余模板、权限与计费口径保持不动。

## 检索证据

- gh | `gh issue view 549 --json title,body,labels,milestone,comments` | GitHub Issues | 修订后正文 AC-1 至 AC-3、不做什么与依赖风险（AC-1/AC-3 已按产品总监确认第 7 项改为名称区分 + 模板卡片/目录官网与取 Key 链接 + README 文档说明、不要求模板内说明字段）；修订复审第 3 轮 PASS 8309369203；正文规范化 SHA-256 `b7ab3566f5c934a53081f9072480f59843fd5ed9920b758c444d0ef798f42d87` | 2027-01-02
- gh | `gh api repos/OntologyAgent/ai-gateway/issues/comments/8309322064`、`/8309341487`、`/8309369203` | GitHub Issues | design-review 首审 FAIL 唯一原因故事 AC-1「模板说明」与产品总监确认第 7 项不一致；产品经理按第 7 项修订 AC-1/AC-3，story-review 修订复审第 3 轮 PASS，设计主体无需因故事修订改动 | 2027-01-02
- gh | `gh api repos/OntologyAgent/ai-gateway/issues/comments/8309167672`、`8309191792` | GitHub Issues | 设计确认清单 1~10 与产品总监逐项书面确认（只补标准 API 国内版、`minimax-cn` 命名与排序、字段与 5 个模型、AC-2 判定、不改结构/前端、文档同步、其他厂商不改、#552 边界） | 2027-01-02
- gh | `gh issue view 552 --json title,body,labels,state` | GitHub Issues | #552 跟踪官方计价草案模板 MiniMax 条目未覆盖 `minimax-cn`，P2、v0.4.0、规划中，不阻塞 #549 | 2027-01-02
- WebFetch | `https://platform.minimax.cn/docs/api-reference/text-openai-api` | MiniMax 国内官方文档 | Base URL `https://api.minimax.cn/v1`，模型 `MiniMax-M4`、`MiniMax-M4-Highspeed`、`MiniMax-M3.1-Flash`、`MiniMax-M3`、`DeepSeek-Flash`；未列模型列表接口与 Anthropic 端点 | 2027-01-02
- WebFetch | `https://platform.minimax.io/docs/api-reference/text-openai-api` | MiniMax 国际官方文档 | Base URL `https://api.minimax.io/v1`，可选 `https://api-us.minimax.io/v1`，同列 5 个模型；未列模型列表接口 | 2027-01-02
- WebFetch | `https://platform.minimax.cn/docs/api-reference/text-anthropic-api.md` | MiniMax 国内官方文档 | Anthropic 兼容 Base URL `https://api.minimax.cn/anthropic`，`Authorization: Bearer`，列同一组模型 | 2027-01-02
- WebFetch | `https://platform.minimax.cn/docs/m-plan/faq` | MiniMax 国内官方文档 | 国内 M Plan 订阅存在（`minimax.cn/m-plan`、`platform.minimax.cn/console/plan`、额度示例 `https://api.minimax.cn/backend/account/token_plan/remains_percent`），本次不纳入范围 | 2027-01-02
- rg | `rg -n -i "minimax" gateway/provider-presets.json gateway/src/presets.rs` | 仓库 gateway/ | 目录 14 个模板，MiniMax 仅 `minimax`（`api.minimax.io`，2 个推荐模型，`unsupported/no_public_api`）与 `minimax-coding`（`minimax_coding_quota`）；`presets.rs:1068` 断言模板数 14，`presets.rs:207-386` 模板校验要求非 custom 有 category、data_sources、balance | 2027-01-02
- rg | `rg -n "models_url\|provider_models\|models_http_error" gateway/src/admin.rs aigateway-admin/server/system/inventory_routes.py aigateway-admin/server/system/model_sync.py aigateway-admin/server/system/gateway_presets.py` | 仓库 gateway/ 与 aigateway-admin/ | 获取模型按模板 `models_url` + Bearer 发 GET 解析 `data[].id`（`admin.rs:560-591`）；非 2xx 转 `models_http_error` 带上游状态（`admin.rs:649`、`inventory_routes.py:292`）；管理面不存模板副本，统一读网关 `/admin/presets` | 2027-01-02
- rg | `rg -n "14 个内置模板\|14 个内置接入方模板\|presets.len\(\)" gateway/README.md aigateway-admin/README.md gateway/src/presets.rs` | 仓库文档与模板校验 | `gateway/README.md:81` 写 14 个模板（支持 8/不支持 6）、`aigateway-admin/README.md:361` 写 14 个、`presets.rs:1068` 断言 14，需同步为 15/7 | 2027-01-02
- rg | `rg -n "minimax\|MiniMax" aigateway-admin/server/pricing/official_price_templates.json aigateway-admin/server/pricing/drafts.py aigateway-admin/server/subscriptions/official_subscription_templates.json aigateway-admin/server/subscriptions/access.py` | 仓库 aigateway-admin/ | 计价模板 MiniMax 条目 `preset_id: minimax`（来源 minimax.cn），现行解析不自动匹配 `minimax-cn`；订阅模板 4 档引用 `minimax-coding`（不改）；订阅展示名取自模板 `name`（`access.py:68`） | 2027-01-02
- git | `git fetch origin main && git rev-parse origin/main` | 仓库历史 | 基线 `5b912f32f82603e117b0990c756f5d39004ed185`，`gateway/provider-presets.json` 与 `gateway/src/presets.rs`、README、管理面模板读取实现相对前一检出无差异 | 2027-01-02
