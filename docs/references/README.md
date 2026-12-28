# 参考实现与历史资料

本文件是参考实现和历史资料的唯一登记处。各角色何时查、检索证据怎么记，见 [workflow.md](../workflow.md) 的“参考实现与检索证据”。版本和许可会变，下表信息的核对日期是 2026-12-28；引用时写明核对日期。

## 参考实现

三个参考实现都在本机，浅克隆或完整克隆，不进仓库，换机器或换工作树可能看不到。

| 案例 | 本地路径（以主检出为基准） | 版本与提交 | 许可 | 用途 | 可借鉴点 |
| --- | --- | --- | --- | --- | --- |
| LiteLLM | 主检出根目录下 `reference/litellm`（浅克隆，origin `https://github.com/BerriAI/litellm.git`） | `v1.116.0-dev.1` 之后 131 个提交（`git describe`：`v1.116.0-dev.1-131-g1ff4875f`）；提交 `1ff4875f6f198a5d1014570619a3291d5f02702c`（2026-12-20） | MIT；`litellm/enterprise/` 为商业许可，禁止复制、移植，见 `LICENSE:1-4`；MIT 示例限 MIT 目录 | 主要参考，同为 AI 网关：数据面选路、请求体解压限制、观测旁路、`/v1/models` 协议形状、密钥归属模型 | 解压比上限与并发限制（`litellm/proxy/middleware/request_body_decompression_middleware.py:341`）；观测旁路（`litellm/rust/crates/host/src/observation.rs:14`）；`/v1/models` 按请求头切形状；当前仓库引用见 `gateway/src/models.rs:3`、`gateway/src/usage/sender.rs:3` |
| new-api | 主检出根目录下 `reference/new-api`（浅克隆，origin `https://github.com/QuantumNous/new-api.git`） | `6e40d9a`；提交 `6e40d9a639ff048ac4e0ac6634b724a8c16215cb`（2026-12-05）；`VERSION` 文件为空 | AGPL-3.0，见 `LICENSE` | 管理面/运营后台的反面与局部参考：权限与审计、Responses 请求转换规格 | 权限与审计集中在鉴权链路（`middleware/auth.go:410`）；Responses 请求到 Claude 消息的字段映射（只当规格对照）；**只当规格读，不复制代码、注释、测试数据或长段文案** |
| cc-switch | 主检出仓库同级 `../cc-switch`（完整克隆，origin `https://github.com/farion1231/cc-switch`；旧占位目录只有迁移说明，不是克隆） | `4.0.61`；提交 `2773c2fee01245384f3eafdd8cf0339f2baf7248`（2026-12-23） | MIT，见 `LICENSE` | 机制参考：SSE 分帧、三态熔断、出站客户端构造、客户端配置转换 | 客户端底座与重定向策略（`src-tauri/src/proxy/http_client.rs:309`、`:329`）；三态熔断与半开名额（`src-tauri/src/proxy/circuit_breaker.rs:16`）；SSE 分帧（`src-tauri/src/proxy/sse.rs`）；Responses 事件帧（`src-tauri/src/proxy/providers/codex_responses_sse.rs`）；`[1m]` 后缀处理（`src-tauri/src/proxy/model_mapper.rs:159`） |

路径以主检出为基准；Orca 工作树里没有这些目录，应回主检出读取，不能写当前工作树不存在的路径。

### 引用格式

- LiteLLM、cc-switch：注明仓库名、提交号（至少 7 位）和 `文件:行`，例如 `cc-switch 2773c2f src-tauri/src/proxy/http_client.rs:309`、`LiteLLM 1ff4875f litellm/proxy/middleware/request_body_decompression_middleware.py:341`，并写核对日期。
- new-api：只记规格位置和行为摘要，例如 `new-api 6e40d9a middleware/auth.go:410（仅作规格参考）`，不摘抄代码、注释或长段文案，不使用其 `testdata/` 或 golden 测试向量。
- 参考实现不是正确性依据。以本项目代码、当前规范和官方文档为准；借鉴思路或移植代码按 [rust.md](../conventions/rust.md) 的许可原则处理。移植 MIT 代码除注明出处外，必须保留原版权声明和 MIT 许可全文，放建议路径 `THIRD_PARTY_NOTICES.md` 或对应源文件头；MIT 示例仅限 MIT 目录，`litellm/enterprise/` 为商业许可，禁止复制、移植。

### 不可用与不确定

- 本机路径不存在、换机器没有克隆、许可见不到或版本不明时，在产出里写“本机无参考克隆，未核对”或“许可未核对”，不凭记忆补内容，不复制代码；可以按第一性原理设计并写明未知项。
- 归档研究《三个参考系统的管理面功能清单》基于 2026-12-11 的版本快照，本地克隆已更新；研究和本地克隆不一致时以本地克隆的提交为准，并在引用里写提交号和核对日期。

### 不是代码案例：`reference/litellm-runtime`

`reference/litellm-runtime`（主检出根目录下）只有 `docker-compose.yml`、`.gitignore` 和 `.env`，是本机运行 LiteLLM 的容器编排，不是参考代码案例，不在上表内。**禁止读取其 `.env`**，也不把它作为代码、配置或检索证据的来源。

## 历史资料与归档

- 归档目录在主检出仓库同级：`../AI-Gateway-archive/`，以主检出为基准，工作树中回主检出读取；不在仓库内，工作树和 CI 看不到。旧设计、研究、Spec Kitty 记录、功能清单和 UAT 用例在这里；参考系统研究在 `design/research/参考系统管理面功能清单.md`。
- 以代码为准：归档写的是当时的状态，与当前代码或 `main` 冲突时以当前代码和 `main` 为准。归档只作来源和背景，不作现行规则。
- 历史 xlsx（如 `design/AiGateway-管理面功能清单.xlsx` 和 UAT 用例表）不能直接被 `rg` 检索，需用 xlsx 技能，或在主检出根目录执行下面的只读命令（把 `A1` 换成要核对的非敏感单元格）：`uv run --with openpyxl python -c "from openpyxl import load_workbook; wb = load_workbook('../AI-Gateway-archive/design/AiGateway-管理面功能清单.xlsx', read_only=True, data_only=True); ws = wb.active; print(ws['A1'].value)"`。只在内存读取，不生成中间文件入仓，不输出敏感单元格。
- GitHub 代码搜索对本仓库不可靠，实测 `gh search code` 返回 0；查本仓库代码和参考克隆一律用本地 `rg`，参考克隆在 `.gitignore` 内，需显式路径或 `--no-ignore`。`gh` 只用于 Issue、PR、评论、检查、里程碑等。
