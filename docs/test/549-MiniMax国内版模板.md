# #549 MiniMax 接入方模板补齐国内版测试方案

## 基本信息

- 关联议题：#549（缺陷，P2，v0.4.0）；修订后故事正文规范化 SHA-256 `b7ab3566f5c934a53081f9072480f59843fd5ed9920b758c444d0ef798f42d87`（story-review 修订复审第 3 轮 PASS 8309369203；AC-1/AC-3 为「名称区分 + 模板卡片/目录官网与取 Key 链接 + README 文档说明，不要求模板内说明字段」）；设计审核复审 PASS 8309489909、状态评论 8309497773；产品总监确认 1~10（确认 8309191792 / 清单 8309167672）。
- 设计文档：`docs/design/549-MiniMax国内版模板.md`（提交 `18b133e45991fefc68db81deda7eed1941c9ba39`）。
- 分支与工作树：`OntologyAgent/issue-549-design`；`/Users/luofisher/orca/workspaces/AI-Gateway/issue-549-design`；基线 `18b133e45991fefc68db81deda7eed1941c9ba39`（`origin/main` 核对基准 `5b912f32f82603e117b0990c756f5d39004ed185`）；本地提交范围 `18b133e4..HEAD`（只含测试方案、失败测试/断言同步与基线快照夹具，未改产品实现、设计、需求或流程规则，未推送）。
- 测试范围：
  - AC-1：目录新增 `minimax-cn`（`MiniMax 国内版`）并置于既有 `minimax`（改名 `MiniMax 国际版`）之前；字段逐项对齐设计（`family/category/icon_key/brand_color`、`website`/`api_key_url` 为 `https://platform.minimax.cn`、`data_sources` 国内官方价格/模型页、协议面 `openai_chat` `https://api.minimax.cn/v1` + `anthropic_messages` `https://api.minimax.cn/anthropic`、`models_url` `https://api.minimax.cn/v1/models` + `models_auth: bearer`、`default_models` 官方摘录 5 个且 M4/M3.1-Flash 保留元数据、`balance` `unsupported/no_public_api`）；`GET /admin/presets` 返回 15 个模板且两条 MiniMax 相邻、字段与模板 JSON 一致；管理面 `gateway_presets` 原样透传；网关/管理面 README 数量 15 / 不支持 7、`minimax-cn` `no_public_api` 与国内/国际域名及密钥匹配说明；页面向导官方页签相邻两张卡片（名称区分、卡片只显示名称与协议面）、第二步预填官网/取 Key 链接。
  - AC-2：选 `minimax-cn` 获取模型时按模板 `models_url` 发 `GET https://api.minimax.cn/v1/models` + `Authorization: Bearer` 并解析 `data[].id`；成功返回非空 `models`；错误 Key/错配上游非 2xx 返回 `models_http_error` + 上游状态的可读提示且不泄露 Key；错配对照国际版模板仍指向 `api.minimax.io`；真实国内有效 Key 实测按人工步骤执行（集合对照 2027-01-02 官方摘录 5 个，不一致停下报产品经理）。
  - AC-3：其他 12 个模板与 `minimax-coding` 内容/语义及相对顺序与基线快照 `5b912f32` 一致；`minimax` 仅名称变更；国际版模板仍可选、地址仍为 `api.minimax.io`；权限矩阵/路由、数据面认证/转发、库结构、前端与对话不改；模板与文档无真实凭据；临时目录自清。
- 不测范围：不改实现（模板 JSON/网关/管理面/前端产品代码由开发工程师改）；#552 计价模板对齐不测；不自动探测/切换区域；不连真实上游（真实 Key 实测只在 UAT 按人工步骤执行）；`check-providers.mjs`/`check-permissions.mjs`/`check-provider-balance.mjs` 等浏览器端到端脚本依赖常驻开发环境与 `.local/env.sh`（按约束不读取 `.local/` 下除 `test.env` 外文件），本任务不实跑，由测试环境 UAT/合并前回归执行；不硬编码易漂移全局计数（**模板总数 15 为 #549 设计定稿契约值**，测试注明来源与更新方式；其他模板一律用基线快照动态对照，不手写全集）。
- 测试框架与模拟(Mock)策略：
  - Rust `cargo test --locked`：`gateway/src/presets.rs` 内 `#[cfg(test)] mod tests` 模板校验/快照单测（`include_str!` 读基线快照 `gateway/tests/fixtures/presets-549-baseline.json`）；`gateway/tests/admin_routes.rs` 真实网关子进程 + `mock_upstream` 调 `GET /admin/presets`。外置 target `/Volumes/AI ToolsChain/agw-target/issue-549-design`，`CARGO_BUILD_JOBS=3`，结束后清理。
  - 管理面后端 `aigateway-admin/tests/backend/test_549_minimax_cn_preset.py`：`unittest` + `ReadRoutesTestBase`（ASGI 真路由 + 临时库，`TemporaryDirectory` 自清）+ `httpx.MockTransport` 模拟网关 `/admin/presets`（返回仓库真实模板目录）与上游模型列表；文档断言直接读仓库 README/模板 JSON 与基线快照；不启动常驻服务、不监听端口、不连外网。
  - 前端纯函数 `aigateway-admin/tests/frontend/minimaxCnPreset.test.mjs`（登记进 `scripts/check-frontend-pure.mjs`）：`node --test`，读真实目录与基线快照，`fetchProviderModels` 通过临时替换 `globalThis.fetch` 验证，源码接线断言沿用既有 `presets.test.mjs`/`providerWizardTabs.test.mjs` 做法；React 组件不在本进程渲染，页面操作与截图由人工验收/`verify-app` 覆盖。
  - 凭据只用哨兵 `sk-sentinel-549-...`；不写真实 Key、不读 `keys/` 与 `.local/`；临时目录/日志不落仓库。

## 逐条 AC 覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | Rust `presets::tests::minimax_cn_template_matches_design_fields_and_official_models`、`presets::tests::minimax_international_only_renamed_and_adjacent_after_cn`、`presets::tests::shipped_catalog_declares_balance_for_every_preset`（同步 15）、`presets::tests::shipped_balance_declarations_snapshot`（同步 `minimax-cn`）、`admin_routes::presets_expose_minimax_cn_and_international_names`；后端 `MiniMaxCnCatalogTests.test_catalog_adds_minimax_cn_adjacent_before_minimax_and_renames_international`、`GatewayPresetsPassthroughTests.test_load_gateway_presets_requests_admin_presets_and_passes_minimax_cn`、`MiniMaxCnDocsAndFixtureTests.test_readmes_document_15_templates_unsupported_7_and_domain_key_matching`；前端 `AC-1 模板目录含相邻的 MiniMax 国内版与国际版，名称与官网/取 Key 链接区分`、`AC-1 向导官方页签保留国内版在前、国际版紧随，卡片展示名称与协议面，第二步预填官网与取 Key 链接` | 自动化 Rust 模板目录单测 + 网关 `/admin/presets` 接口集成测试 + 后端接口/文档核对 + 前端纯函数与源码接线；人工验收 `FM-06`、`FM-07`（`node aigateway-admin/scripts/verify-app.mjs --plan docs/test/549-MiniMax国内版模板.md --ac AC-1` 或 `--feature FM-06,FM-07`） | 见「失败证据」1)~3)：基线 `18b133e4` 新测试 RED（模板数 14≠15、缺 `minimax-cn`、`minimax` 名称仍 `MiniMax`、`/admin/presets` 缺 `minimax-cn`、README 写 14/6、目录测试缺最小二模板与相邻顺序）；历史守卫变异见「变异证据」 | 见「人工验收步骤」1（`FM-06`/`FM-07`）：`/providers` 新增接入方官方页签见相邻「MiniMax 国内版」「MiniMax 国际版」卡片，名称区分、卡片只显示名称与协议面；各自进入第二步核对预填官网/取 Key 链接分别指向 `https://platform.minimax.cn` 与 `https://platform.minimax.io`；核对 `GET /api/presets` 与两份 README；证据存 `aigateway-admin/.local/verify-app/<run-id>/FM-06/`、`FM-07/` 与 `manual-549/AC-1/` |
| AC-2 | 后端 `ProviderModelsMiniMaxTests.test_provider_models_minimax_cn_uses_cn_endpoint_bearer_and_parses_data_ids`、`test_provider_models_minimax_cn_upstream_401_returns_readable_error_without_key`、`test_provider_models_international_minimax_still_targets_io_domain`；前端 `AC-2 模型列表接口错误映射可读且不回显密钥，成功返回模型清单`；Rust 既有 `admin::tests::fetch_provider_models_uses_auth_header_and_reports_status`、`admin::tests::parse_provider_models_accepts_object_and_string_items`；既有后端 `test_model_sync.py::DetectTests::test_gateway_failure_codes_pass_through`、`test_provider_wizard_flow.py::test_ac3_model_sync_fetch_failure_is_explicit_error_and_zero_change` | 自动化后端接口/受控 HTTP Mock（模板真实目录 + 模拟上游 `GET https://api.minimax.cn/v1/models`，校验 URL、`Authorization: Bearer`、`Accept`、`data[].id` 解析、401 → 502 `models_http_error/status`、响应零哨兵；国际版对照仍发 `api.minimax.io`）+ 前端错误映射纯函数 + 人工验收（`FM-06`、`FM-07`，真实国内有效 Key 实测；`node aigateway-admin/scripts/verify-app.mjs --plan docs/test/549-MiniMax国内版模板.md --ac AC-2` 做只读预检，真实 Key 步骤人工执行） | 见「失败证据」1)、3)：基线 `POST /api/provider-models` 选 `minimax-cn` 返回 404 `preset_not_found`（用例期望 200 解析 5 个模型 / 502 `models_http_error`）；国际版对照与错误映射守卫基线通过（变异见「变异证据」）；修复前真实国内 Key 实测复现为国际版模板请求 `api.minimax.io/v1/models` 得到 HTTP 401（设计文档记录） | 见「人工验收步骤」2（`FM-06`/`FM-07`）：测试环境用受控国内有效 Key（仅环境变量/进程内存）走新建向导选「MiniMax 国内版」点「获取模型列表」，期望 2xx 且模型非空、集合等于 2027-01-02 官方摘录 5 个（`MiniMax-M4`、`MiniMax-M4-Highspeed`、`MiniMax-M3.1-Flash`、`MiniMax-M3`、`DeepSeek-Flash`），不一致即停下报产品经理；错误 Key 得可读「模型列表接口返回 HTTP 401」且不泄露 Key；用国内 Key 选国际版模板对照指向 `api.minimax.io` 并失败；证据脱敏存 `FM-06/`、`FM-07/`、`manual-549/AC-2/` |
| AC-3 | Rust `presets::tests::shipped_catalog_keeps_other_templates_and_minimax_coding_unchanged_against_baseline_snapshot`、`presets::tests::minimax_international_only_renamed_and_adjacent_after_cn`；后端 `MiniMaxCnCatalogTests.test_other_templates_including_minimax_coding_match_baseline_snapshot`、`MiniMaxCnDocsAndFixtureTests.test_templates_and_docs_have_no_real_credentials`、`ProviderModelsMiniMaxTests.test_provider_models_international_minimax_still_targets_io_domain`；前端 `AC-3 其余 13 个模板与基线快照一致，minimax 仅改名`；既有回归 `gateway/tests/admin_provider_balance.rs`、`admin_provider_models.rs`、`aigateway-admin/tests/frontend/providerWizardTabs.test.mjs`、`kimiMinimaxSubscriptionQuota.test.mjs`、`presets.test.mjs`、`tests/backend/test_193_subscription_quota_chat.py`、`test_model_sync.py`、`test_provider_balance*.py`；既有 `scripts/check-providers.mjs`（静态核对） | 自动化基线快照动态对照（其余 13 个模板逐项相等、相对顺序不变；`minimax` 除 `name` 外相等）+ 凭据扫描 + 既有回归套件；人工验收 `FM-06`、`FM-07` 与权限/回归核对（`node aigateway-admin/scripts/verify-app.mjs --plan docs/test/549-MiniMax国内版模板.md --ac AC-3` 或 `--feature FM-06,FM-07`；`check-permissions.mjs` 由 UAT 环境执行） | 快照/凭据/国际版守卫基线通过，变异见「变异证据」；新模板相关断言 RED 同 AC-1 | 见「人工验收步骤」3（`FM-06`/`FM-07`）：核对其他 12 个模板与 `minimax-coding` 不变、`minimax` 仍可选且地址 `api.minimax.io`；无 `config.write` 账号看不到「新增接入方」且直接写接口 403（既有 `check-permissions.mjs`/权限矩阵回归）；PR 净差异只含模板/文档/测试、不改数据面与库结构；模板与文档无真实凭据；证据存 `FM-06/`、`manual-549/AC-3/` |

## 模板字段对照表

来源：设计文档「方案」表与产品总监确认清单 1~10；基线快照 `gateway/tests/fixtures/presets-549-baseline.json`（取自提交 `5b912f32f82603e117b0990c756f5d39004ed185`，14 个模板）。`其他 12 模板` 与 `minimax-coding` 不手写全集，测试逐项对比快照。

| preset_id | name | family / category / icon_key / brand_color | 协议面与 base_urls | models_url / models_auth | default_models | balance | data_sources |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `minimax-cn`（新增，紧邻 `minimax` 之前） | `MiniMax 国内版` | `MiniMax` / `official` / `minimax` / `#FF4D2A` | `openai_chat` `https://api.minimax.cn/v1`；`anthropic_messages` `https://api.minimax.cn/anthropic` | `https://api.minimax.cn/v1/models` / `bearer` | 官方 5 个按序：`MiniMax-M4`、`MiniMax-M4-Highspeed`、`MiniMax-M3.1-Flash`、`MiniMax-M3`、`DeepSeek-Flash`；M4 保留 `context_window` 1000000 / `max_output_tokens` 131072 / `input_modalities` `text,image` / `effort_levels` `low,medium,high,xhigh,max`（默认 `max`），M3.1-Flash 保留 1000000 / 131072 / `text,image`，其余 3 个仅 `client`/`upstream` 元数据留空 | `unsupported` / `no_public_api`（不含支持字段） | price `https://platform.minimax.cn/docs/pricing/overview`、model `https://platform.minimax.cn/docs/api-reference/text-openai-api`；`website`/`api_key_url` 均 `https://platform.minimax.cn` |
| `minimax`（仅改名） | `MiniMax 国际版`（原 `MiniMax`） | `MiniMax` / `official` / `minimax` / `#FF4D2A`（不变） | `openai_chat` `https://api.minimax.io/v1`；`anthropic_messages` `https://api.minimax.io/anthropic`（不变） | `https://api.minimax.io/v1/models` / `bearer`（不变） | 保持 2 个：`MiniMax-M4`、`MiniMax-M3.1-Flash`（不变） | `unsupported` / `no_public_api`（不变） | 不变（`platform.minimax.io` 两页）；`website`/`api_key_url` 均 `https://platform.minimax.io` |
| `minimax-coding`（不改） | `MiniMax M Plan` | `MiniMax` / `official` / `minimax` / `#FF4D2A` | `https://api.minimax.io/anthropic`、`https://api.minimax.io/v1`（不变） | `https://api.minimax.io/v1/models` / `bearer`（不变） | 现有 2 个（不变） | `supported` `minimax_coding_quota` → `https://api.minimax.io/v1/api/openplatform/coding_plan/remains`（不变） | 不变（#193 既有口径） |
| 其他 12 模板：`deepseek`、`dashscope`、`volcengine`、`siliconflow`、`openrouter`、`openai`、`anthropic`、`zhipu`、`zhipu-coding`、`moonshot`、`kimi-coding`、`custom` | 不变 | 不变 | 不变 | 不变 | 不变 | 不变 | 不变（与基线快照逐项相等） |

## 共享断言同步清单

| 文件 | 改动 | 原因与保留的验证语义 |
| --- | --- | --- |
| `gateway/src/presets.rs` `shipped_catalog_declares_balance_for_every_preset` | 精确计数 `14` → `15`，注释来源 `docs/design/549-MiniMax国内版模板.md` 与更新方式 | 模板总数 14→15 是 #549 设计定稿契约值；其余断言（每个模板声明 balance、supported 字段齐全）不变；模板增减按对应设计同步此断言 |
| `gateway/src/presets.rs` `shipped_balance_declarations_snapshot` | 不支持清单新增 `("minimax-cn", "no_public_api")` | 新模板余额能力契约；支持类清单与既有不支持项不变 |
| `gateway/tests/fixtures/presets-549-baseline.json`（新增） | 基线 `5b912f32` 的 14 个模板完整快照 + 来源注释 | 供 Rust/Python/前端动态对照其他模板与顺序，不在代码手写模板全集 |
| `gateway/tests/admin_routes.rs`（新增测试） | `presets_expose_minimax_cn_and_international_names` | 校验 `/admin/presets` 15 模板、两条 MiniMax 相邻、关键字段与模板 JSON 一致 |
| `aigateway-admin/tests/backend/test_549_minimax_cn_preset.py`（新增） | 目录/README/零凭据/透传/获取模型与错误 8 例 | AC-1~AC-3 管理面与文档可观察行为；现有 `test_api_read` 等回归不重复改写 |
| `aigateway-admin/tests/frontend/minimaxCnPreset.test.mjs`（新增）并在 `scripts/check-frontend-pure.mjs` 登记 | 目录/向导卡与第二步预填/模型列表错误映射/基线快照 4 例 | 前端不改，补 #549 页面契约纯函数与源码接线守卫 |
| `aigateway-admin/scripts/check-provider-balance.mjs` | 模板夹具 `PRESET_NAMES` 同步 `minimax: "MiniMax 国际版"` 并补 `"minimax-cn": "MiniMax 国内版"` | 夹具与模板目录命名一致；不影响余额适配器/页面断言语义（该脚本仅按接入方类型查模板；无接入方引用 `minimax-cn` 时无行为变化） |
| 已核对无需改动 | `aigateway-admin/scripts/check-providers.mjs`（只断言页签含既有 id，不写死总数/名称）、`check-permissions.mjs`、`check-prices.mjs`（计价 `minimax` 兜底不变，#552 另题）、`tests/frontend/providerWizardTabs.test.mjs`、`presets.test.mjs`、`kimiMinimaxSubscriptionQuota.test.mjs`、`tests/backend/test_193_subscription_quota_chat.py`、`test_pricing_drafts.py`（夹具名 `MiniMax` 非目录）、`test_subscription_cost.py`、`test_provider_display_fields.py`、`test_provider_icon_color.py` | 动态读目录或只锁定存在的 `preset_id`（`minimax-coding`/`minimax` `preset_id` 不变）；不锁定 `minimax` 展示名与模板总数 |

## 失败证据

基线 `18b133e45991fefc68db81deda7eed1941c9ba39`（未含 #549 实现；`gateway/provider-presets.json` 仍为 14 个模板、`minimax` 名称仍 `MiniMax`），本地实跑：

1. 管理面后端测试（在 `aigateway-admin/` 下）：
   - 命令：`./.venv/bin/python -m unittest tests.backend.test_549_minimax_cn_preset`（日志 `/tmp/agw549-red-backend2.log`）
   - 结果：`Ran 8 tests ... FAILED (failures=5)`，5 例 RED、3 例历史守卫/对照通过。
   - RED 用例与摘要：
     - `MiniMaxCnCatalogTests.test_catalog_adds_minimax_cn_adjacent_before_minimax_and_renames_international`：`'minimax-cn' not found in {...14 个模板...}`（目录缺国内版）。
     - `MiniMaxCnDocsAndFixtureTests.test_readmes_document_15_templates_unsupported_7_and_domain_key_matching`：`AssertionError: '15 个内置模板' not found`（README 仍写 14 个 / 不支持 6 个）。
     - `GatewayPresetsPassthroughTests.test_load_gateway_presets_requests_admin_presets_and_passes_minimax_cn`：透传结果缺 `minimax-cn`（`'minimax-cn' not found`）。
     - `ProviderModelsMiniMaxTests.test_provider_models_minimax_cn_uses_cn_endpoint_bearer_and_parses_data_ids`：`404 != 200 : {"error":"preset_not_found"}`（模板目录无 `minimax-cn`）。
     - `ProviderModelsMiniMaxTests.test_provider_models_minimax_cn_upstream_401_returns_readable_error_without_key`：`404 != 502 : {"error":"preset_not_found"}`。
   - 基线通过的 3 例：`test_other_templates_including_minimax_coding_match_baseline_snapshot`、`test_templates_and_docs_have_no_real_credentials`、`test_provider_models_international_minimax_still_targets_io_domain`（变异见下）。
2. Rust 模板与路由测试（外置 target `/Volumes/AI ToolsChain/agw-target/issue-549-design`，`CARGO_BUILD_JOBS=3`；结束后 target 清理，保留目录供工作树符号链接）：
   - 命令：`cd gateway && CARGO_BUILD_JOBS=3 cargo test --locked --bin ai-gateway-passthrough presets::tests`（日志 `/tmp/agw549-red-rust-presets.log`）；`CARGO_BUILD_JOBS=3 cargo test --locked --test admin_routes presets_expose_minimax_cn_and_international_names`（日志 `/tmp/agw549-red-rust-admin-routes.log`）。
   - 结果：`presets::tests` → `FAILED. 20 passed; 4 failed; 0 ignored; 0 measured; 871 filtered out`；4 例 RED：
     - `shipped_catalog_declares_balance_for_every_preset`：`内置模板应为 15 个`，`left: 14 right: 15`。
     - `minimax_international_only_renamed_and_adjacent_after_cn`：`panicked ... 缺 minimax-cn`。
     - `shipped_balance_declarations_snapshot`：`panicked ... 缺 minimax-cn`（不支持清单含 `minimax-cn`）。
     - `minimax_cn_template_matches_design_fields_and_official_models`：`panicked ... 内置目录要包含 minimax-cn`。
     - 基线通过的历史守卫：`shipped_catalog_keeps_other_templates_and_minimax_coding_unchanged_against_baseline_snapshot`、`the_shipped_catalog_is_valid`、`shipped_catalog_labels_every_vendor`、`shipped_catalog_registers_tracking_sources` 等。
   - `admin_routes::presets_expose_minimax_cn_and_international_names` → `FAILED. 0 passed; 1 failed`：`内置模板应为 15 个`，`left: 14 right: 15`。
3. 前端纯函数测试（在 `aigateway-admin/` 下）：
   - 命令：`node --test tests/frontend/minimaxCnPreset.test.mjs`（日志 `/tmp/agw549-red-frontend-new2.log`）
   - 结果：`tests 4 / pass 2 / fail 2`；RED：`AC-1 模板目录含相邻的 MiniMax 国内版与国际版，名称与官网/取 Key 链接区分`（`目录要包含 minimax-cn`）、`AC-1 向导官方页签保留国内版在前、国际版紧随，卡片展示名称与协议面，第二步预填官网与取 Key 链接`（`minimax-cn 在官方页签可选`）；通过的守卫：`AC-2 模型列表接口错误映射可读且不回显密钥，成功返回模型清单`、`AC-3 其余 13 个模板与基线快照一致，minimax 仅改名`。

4. 临时按设计口径验证（只本地临时改模板 JSON 与两份 README，验证后 `git checkout` 还原，sha256 与基线一致，未进入提交；目标文件还原指纹：`gateway/provider-presets.json` `741f7560…b7d4894`、`gateway/README.md` `33373da8…fbb57a81`、`aigateway-admin/README.md` `de8b25ae…70e2bed`）：
   - 新测试：后端 `Ran 8 tests ... OK`（`/tmp/agw549-green-backend.log`）；Rust `presets::tests` `24 passed; 0 failed`（`/tmp/agw549-green-rust-presets.log`）；Rust `admin_routes` `1 passed; 0 failed`（`/tmp/agw549-green-rust-admin-routes2.log`；首跑发现 `/admin/presets` 序列化给 `balance` 补默认 `experimental:false`，测试改为按语义比较 `balance.status`/`reason` 后通过）；前端新增 4 例与既有 `presets`/`providerWizardTabs`/`kimiMinimaxSubscriptionQuota` 共 `tests 17 / pass 17 / fail 0`（`/tmp/agw549-green-frontend.log`）。
   - 既有回归：`test_model_sync`、`test_subscription_cost`、`test_api_read` 共 `Ran 46 tests ... OK`。

## 变异证据

对基线一写就通过的历史守卫与临时绿态新测试分别做临时变异并恢复（变异不进入提交；恢复后 `sha256sum` 前后一致；日志 `/tmp/agw549-mut-*.log`；`cargo fmt --check` 通过）：

| 变异点 | 临时改动 | 触发测试 | 失败现象 | 恢复后 sha256 |
| --- | --- | --- | --- | --- |
| 其他模板字段（基线/绿态） | `gateway/provider-presets.json` `deepseek.brand_color` `#4D6BFE`→`#4D6BF0` | Rust `shipped_catalog_keeps_other_templates_and_minimax_coding_unchanged_against_baseline_snapshot`；Python `test_other_templates_including_minimax_coding_match_baseline_snapshot`；前端 `AC-3 其余 13 个模板与基线快照一致，minimax 仅改名` | Rust panic `left: brand_color "#4D6BF0"` ≠ `right "#4D6BFE"`；Python `AssertionError ... #4D6BF0 != #4D6BFE`；前端 1 fail | 临时绿态 `c7a6042c59370c2268e53fd9c395ff2daa5b830aab0ee84e22bda0e67279c37f`；还原基线 `741f7560bf2d3e2fc0038b07445c21ad29a1927fc0d9267ec99bda591b7d4894` |
| 删 `data_sources` | `gateway/provider-presets.json` `zhipu.data_sources=[]` | Rust `shipped_catalog_registers_tracking_sources`；Python snapshot | Rust panic `zhipu 应登记跟踪来源`；Python `FAILED (failures=1)` | 绿态 `c7a6042c…c37f`；基线 `741f7560…4894` |
| 改 `minimax-coding` | `minimax-coding.name` `MiniMax M Plan`→`MiniMax M Plan 2` | Rust snapshot；Python snapshot；前端 AC-3 | Rust panic（`minimax-coding` 对象不等）；Python FAIL；前端 1 fail | 绿态 `c7a6042c…c37f`；基线 `741f7560…4894` |
| 破坏排序 | 交换 `minimax-cn` 与 `minimax` 位置（国内版落到国际版之后） | Rust `minimax_international_only_renamed_and_adjacent_after_cn`；Python `test_catalog_adds_minimax_cn_adjacent_before_minimax_and_renames_international`；前端两条 AC-1 | Rust panic 相邻断言（`src/presets.rs:1487`）；Python FAIL；前端 2 fail | 绿态 `c7a6042c…c37f`；基线 `741f7560…4894` |
| 改国内版模型/余额声明 | `minimax-cn.default_models` 删 `DeepSeek-Flash` + `balance.reason` 改 `requires_admin_key` | Rust `minimax_cn_template_matches_design_fields_and_official_models`；Python cn 用例；前端 AC-1 第一例 | Rust panic（`src/presets.rs:1605`）；Python FAIL；前端 1 fail | 绿态 `c7a6042c…c37f`；基线 `741f7560…4894` |
| 网关模板透传丢条目 | `server/system/gateway_presets.py` 返回值改 `[:-1]` | Python `test_load_gateway_presets_requests_admin_presets_and_passes_minimax_cn` | `AssertionError: Lists differ ... 少 'custom'` | `dd703acac2b9d531a9b8596bbec242eb4225517c70d43b3aecf03dffb4fe9e74`（前后一致） |
| 模型列表鉴权头 | `server/system/inventory_routes.py` `headers["Authorization"]` 改 `headers["X-Api-Key"]` | Python `test_provider_models_minimax_cn_uses_cn_endpoint_bearer_and_parses_data_ids` | `AssertionError: None != 'Bearer sk-sentinel-…'`（期望的 Bearer 哨兵头缺失） | `db467afe2bab6aa4f95a89a51ab19f6cacccb6e23ac5a34dbd7efc31e5300f10`（前后一致） |
| 模型列表 URL 改写（基线守卫） | `server/system/inventory_routes.py` 把 `models_url` 的 `api.minimax.io` 替换成 `api.minimax.cn` | Python `test_provider_models_international_minimax_still_targets_io_domain` | `AssertionError: Lists differ: ['https://api.minimax.cn/v1/models'] != ['https://api.minimax.io/v1/models']` | `db467afe…00f10`（前后一致） |
| 前端模型列表错误文案（基线守卫） | `src/lib/presets.ts` 把「模型列表接口返回 HTTP 」改成「模型列表接口返回 」 | 前端 `AC-2 模型列表接口错误映射可读且不回显密钥，成功返回模型清单` | 新 AC-2 用例 fail（该轮 `pass 1 / fail 3`，AC-1 两例本为基线 RED） | `050254094fc84b242a9048423d3f2612da443a227cca4aac101ffe352522b3a7`（前后一致） |
| 向导官网预填 | `src/components/app/ProviderWizard.tsx` `setWebsite(preset.website ?? "")`→`setWebsite("")` | 前端 AC-1 向导用例 | 1 fail（`pass 3 / fail 1`） | `2cc39bebc26f939092ddec531f9bd887e3311bbf0d34b2fbdee5d24d6a7b751c`（前后一致） |
| 凭据扫描（基线守卫） | `gateway/README.md` 追加 `sk-` 加 24 位字母数字的测试串 | Python `test_templates_and_docs_have_no_real_credentials` | `AssertionError: ... 出现疑似真实凭据：sk-[A-Za-z0-9_-]{20,}` | `33373da8838efdcfed285c1ef028aa8b36cb1cbf657c16551648ebe1fbb57a81`（前后一致） |
| README 计数（绿态） | `gateway/README.md`「15 个内置模板」→「14 个内置模板」；`aigateway-admin/README.md`「15 个内置接入方模板」→「14 个内置接入方模板」 | Python `test_readmes_document_15_templates_unsupported_7_and_domain_key_matching` | `AssertionError: '15 个内置模板' not found` / `'15 个内置接入方模板' not found` | 临时绿态 `3cbac1724b2e1db7a847920b312c4faf3456d4a57eb67864b10f69549120d484`、`68f581ab7661e9cb202a7962992ca787d86cdc5dbf217c81c6edaef00aeee149`；还原基线 `33373da8…57a81`、`de8b25ae…0e2bed` |

## 人工验收步骤

前提：测试环境以运维交付评论为准（slot、管理面/网关地址、镜像、`build_commit` 等于 PR 当前 head；不默认固定端口）。验收账号只在启动测试环境的同一检出仓库根目录按 `docs/environments.md`「验收账号」只读命令 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 取得 `UAT_ADMIN_LOGIN`/`UAT_ADMIN_PASSWORD`；口令、Cookie、令牌、密钥明文不写入证据、日志、截图或评论；回环地址按需 `export NO_PROXY=127.0.0.1,localhost`。证据存 `aigateway-admin/.local/verify-app/<run-id>/FM-xx/` 与 `manual-549/AC-x/`，不提交版本库。

1. **AC-1 目录、向导卡片与文档（`FM-06` 打开新建接入方向导、`FM-07` 向导选择订阅与勾选模型）**
   - 先做只读预检并留证：
     ```bash
     export AGW_ADMIN_BASE=http://127.0.0.1:<slot管理面端口>
     node aigateway-admin/scripts/verify-app.mjs --plan docs/test/549-MiniMax国内版模板.md --ac AC-1
     node aigateway-admin/scripts/verify-app.mjs --feature FM-06,FM-07
     ```
   - 页面操作：用平台管理员/运维登录 → `/providers` 点「新增接入方」（`FM-06`）→ 官方页签核对相邻两张模板卡片：`data-preset-id="minimax-cn"` 显示「MiniMax 国内版」、紧随其后的 `data-preset-id="minimax"` 显示「MiniMax 国际版」；卡片只显示名称与协议面（`Anthropic Messages / OpenAI Chat`），不要求模板内说明字段；`minimax-coding`（MiniMax M Plan）仍在官方页签。依次点选两张 MiniMax 卡片进入第二步（`FM-07`）：国内版「官网」显示 `https://platform.minimax.cn` 且「去取密钥」链接 `href=https://platform.minimax.cn`；国际版显示并链接 `https://platform.minimax.io`；编号建议分别为 `minimax-cn` 与 `minimax`。不填密钥、不提交，关闭抽屉。
   - 接口与文档核对：保存脱敏 `GET /api/presets`（及网关 `GET /admin/presets`）返回 JSON，核对 15 个模板、两条 MiniMax 字段与设计表一致（`minimax-cn`：`name=MiniMax 国内版`、`api.minimax.cn` 各地址、5 个推荐模型、`balance.unsupported.reason=no_public_api`；`minimax`：`MiniMax 国际版`、`api.minimax.io` 不变）；核对 `gateway/README.md` 写「15 个内置模板」「不支持 7 个」、含 `minimax-cn`/`MiniMax 国内版` `no_public_api` 与国内/国际域名（`api.minimax.cn` / `api.minimax.io`）及密钥需匹配说明；`aigateway-admin/README.md` 写「15 个内置接入方模板」；对模板与文档做敏感扫描无真实凭据。
   - 通过标准：两张卡片相邻且名称/链接区分、第二步预填官网与取 Key 链接正确、目录/README 与上述口径一致、无真实凭据。证据：`FM-06/`、`FM-07/` 截图与 `manual-549/AC-1/presets.json`、`readmes-check.txt`、截图 `AC-1-wizard-official.png`、`AC-1-step2-cn.png`、`AC-1-step2-intl.png`。

2. **AC-2 获取模型实测与失败/错配对照（`FM-06`、`FM-07`；真实 Key 只经环境变量/进程内存）**
   - 前提：测试环境由测试工程师/运维在受控位置提供**国内版有效 Key**；执行时只 `export MINIMAX_CN_API_KEY=...`（从安全位置粘贴，不落文件、不进 shell 历史可留记录步骤、不 `echo`、不截图、不写入证据/日志/评论；用完 `unset`）。先跑只读预检：`node aigateway-admin/scripts/verify-app.mjs --plan docs/test/549-MiniMax国内版模板.md --ac AC-2`。
   - 直连核对（只打印状态码与模型 ID，不打印 Key；用于留脱敏证据）：
     ```bash
     python3 - <<'PY'
     import json, os, urllib.error, urllib.request
     req = urllib.request.Request(
         "https://api.minimax.cn/v1/models",
         headers={"Authorization": "Bearer " + os.environ["MINIMAX_CN_API_KEY"], "Accept": "application/json"},
     )
     try:
         with urllib.request.urlopen(req, timeout=20) as resp:
             ids = sorted(item.get("id") for item in json.load(resp).get("data", []) if isinstance(item, dict) and item.get("id"))
             print("status", resp.status, "models", ids)
     except urllib.error.HTTPError as exc:
         print("status", exc.code)
     PY
     ```
     期望 `status 200` 且 `models` 集合等于 2027-01-02 官方摘录 5 个 `{MiniMax-M3, MiniMax-M3.1-Flash, MiniMax-M4, MiniMax-M4-Highspeed, DeepSeek-Flash}`（排序后）。**若返回多列、少列或名称不同，立即停下：保存脱敏状态与 ID 集合，按证据报产品经理确认口径，不静默判通过。**
   - 管理面页面操作（`FM-06`/`FM-07`）：登录管理面 → `/providers` → 新增接入方 → 官方页签点「MiniMax 国内版」→ 第二步填测试专用编号 `verify-549-cn-<run-id>`、展示名与真实国内 Key（密钥框为密码框，不截图明文）→ 点「获取模型列表」：期望成功展示模型列表且非空（不再认证失败），模型集合与官方摘录 5 个一致；可勾选/预览但不提交（或按测试环境清理约定关闭抽屉，不落库）。记录接口响应（`POST /api/provider-models` 请求体中的 `api_key` 不写入证据，只记 `preset_id` 与返回 `models` 的 ID/名称）。
   - 错误 Key 行为：用故意错误的哨兵 Key（如 `sk-invalid-549-<run-id>`，非真实 Key）重复「获取模型列表」，期望页面显示可读失败提示「模型列表接口返回 HTTP 401」（`models_http_error` + 上游状态），不出现空模型冒充成功；核对网络响应 JSON、页面 DOM 与日志均不含该 Key；如界面以 `models_http_error` 展示状态码，记录脱敏响应 `{"error":"models_http_error","status":401}`。
   - 错配对照：选「MiniMax 国际版」模板填同一国内 Key 点「获取模型列表」，期望请求发往 `api.minimax.io`（静态模板与 README 已写明）并得到认证失败可读提示（既有错配证据为国际版模板用国内 Key 请求 `api.minimax.io/v1/models` 返回 HTTP 401）；保存对照记录（不含 Key）。已有接入方「同步模型/管理模型」路径沿用同一网关获取模型实现，回归用例已在 `test_model_sync.py`/`test_provider_wizard_flow.py` 覆盖。
   - 脱敏与零泄露：证据目录与仓库 diff 做敏感扫描（`rg -n "MINIMAX_CN_API_KEY|sk-|Bearer " <证据目录>` 应只见占位说明，不见真实 Key 值）；`unset MINIMAX_CN_API_KEY`。
   - 通过标准：国内版获取模型 2xx + 非空且集合与官方摘录 5 个一致；错误 Key 可读失败且零泄露；错配对照指向 `api.minimax.io` 并失败；证据脱敏。证据：`FM-06/`、`FM-07/` 截图与 `manual-549/AC-2/collect-cn.json`（仅状态与 ID 集合）、`manual-549/AC-2/wrong-key.json`（脱敏）、`manual-549/AC-2/mismatch-intl.txt`、脱敏扫描 0 命中记录。

3. **AC-3 回归与边界（`FM-06`、`FM-07`）**
   - 只读预检：`node aigateway-admin/scripts/verify-app.mjs --plan docs/test/549-MiniMax国内版模板.md --ac AC-3`（或 `--feature FM-06,FM-07`）。
   - 页面核对（`FM-06`/`FM-07`）：官方/云厂商/聚合网关三页签与「其他模板」仍可切换，`custom` 仍在其他模板；`minimax-coding`（MiniMax M Plan）与其他 12 模板卡片、名称、地址与改前一致（对照自动化基线快照）；「MiniMax 国际版」仍可选、第二步地址仍指向 `api.minimax.io`。
   - 权限与范围：用无 `config.write` 权限账号（内部只读或成本管理员）登录 → `/providers` 看不到「新增接入方」按钮，直接调用变更计划/应用写 provider 返回 403（既有 `scripts/check-permissions.mjs` 在测试环境回归）；PR 净差异审阅确认只改模板数据、README 与测试/文档，未改权限矩阵/路由、数据面认证转发、库结构与前端；历史临时目录按测试方案自清（本方案测试不落盘）。
   - 凭据核对：模板 JSON、两份 README 与证据目录不含真实 Key/凭据。
   - 通过标准：其他模板与 `minimax-coding` 不变、国际版可用、权限与范围不变、无凭据泄露。证据：`FM-06/` 截图、`manual-549/AC-3/` 快照对照摘要、权限响应 JSON（脱敏）与 PR 差异范围记录。

## 限制与遗留

- 真实国内有效 Key 不在本工作树/仓库提供；AC-2 的真实上游实测只能由测试工程师/产品经理按人工验收步骤 2 在测试环境执行，执行前如实标注未验证；实测模型集合与官方摘录不一致即停下报产品经理。
- 网关真实进程的 `POST /admin/providers/{id}/models` 对模板固定公网地址 `https://api.minimax.cn/v1/models` 发请求，无法在单测中改写到本地假上游；因此自动化用网关单元测试 `fetch_provider_models_uses_auth_header_and_reports_status`（Bearer/401/坏 JSON/缺凭证）+ 管理面 `POST /api/provider-models` 受控 HTTP Mock（真实模板目录）覆盖请求构造、解析与错误映射，真实网络行为由 AC-2 人工实测覆盖。
- `scripts/check-providers.mjs`、`check-permissions.mjs`、`check-provider-balance.mjs` 等浏览器端到端脚本依赖常驻开发环境/built 前端并读取 `aigateway-admin/.local/env.sh`（本任务约束不读取 `.local/` 下除 `test.env` 外文件），本任务未实跑；已静态核对 `check-providers.mjs` 不写死模板总数/名称，`check-provider-balance.mjs` 夹具命名已同步且 `node --check` 通过；浏览器回归由测试环境 UAT/合并前回归执行。
- 实现落地后若 README 文案满足设计口径但与本方案断言的措辞（「15 个内置模板」「不支持 7 个」、同一段落含 `minimax-cn`/`MiniMax 国内版`/`no_public_api`、同一段落含 `api.minimax.cn`/`api.minimax.io`/`密钥`/`匹配|对应|一致`、管理面「15 个内置接入方模板」）不一致，由测试工程师按语义交集修订断言并写明原因，不降低验证强度。
