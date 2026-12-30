# AGENTS.md

交流符合中文语言习惯，不用长从句，表达准确简明。不许单独使用英文术语，统一格式：中文(英文)

开发流程见 [docs/workflow.md](docs/workflow.md)（含 Issue 管理、Projects 看板、INVEST 与八状态标准），需求写法见 [docs/requirements.md](docs/requirements.md)，整体架构见 [docs/architecture.md](docs/architecture.md)

环境见 [docs/environments.md](docs/environments.md)，发布见 [docs/release.md](docs/release.md)。这里只写从代码里看不出来的东西。

工程规范见 [docs/conventions/README.md](docs/conventions/README.md)。动手前按改动面先读对应文档：数据面 `rust.md`、管理面后端 `admin-python.md`、前端 `frontend.md`、通用 `clean-code.md`；设计与评审按规范验收清单执行。

参考实现与检索规则见 [docs/references/README.md](docs/references/README.md) 与 [docs/workflow.md](docs/workflow.md) 的“参考实现与检索证据”。各角色必读文档、输出格式、存放读取位置、更新权限和审核人见 `docs/workflow.md` 的“角色文档、产出与检索”。

# Commands

在仓库根目录。新克隆的仓库先跑一次 `scripts/install-hooks.sh`，提交钩子装好后推送前会自动跑各项检查。

```bash
cd aigateway-admin && npm ci && uv sync --locked   # 装管理面依赖
scripts/test-backend.sh                            # 管理面后端单测（在 aigateway-admin/ 下）
.venv/bin/python -m unittest tests.backend.test_pricing_simulate   # 只跑一个后端测试文件
node --test scripts/check-frontend-pure.mjs        # 前端纯函数单测
cd ../gateway && cargo test --locked               # 数据面测试
cargo test --locked --test streaming               # 只跑一个集成测试文件
cargo test --locked -- --exact 模块::用例名         # 只跑一个用例
python3 scripts/release.py X.Y.Z                    # 升版本号并开 CHANGELOG 新版本段（发版，见 docs/release.md）
scripts/build-images.sh test                       # 构建测试镜像（生产传 v<版本号>）
```

# Conventions

- 功能 PR 在所有门禁满足后由测试代码QA 按 `docs/workflow.md` 的功能 PR 统一门禁合并，发版 PR 由产品总监给发布建议、测试代码QA 按 `docs/release.md` 的六项发版 PR 门禁合并。功能 PR 指实现需求、缺陷或技术债 Issue 验收条件的 PR；流程与文档类议题的 PR 按该类规则处理，不属功能 PR，只有关联 `[流程与文档]` 议题且经 owner 确认的 PR 才走该类简化路径，其他关联需求、缺陷或技术债议题的 PR 一律按功能 PR 门禁，不能用“即使关联议题也按文档工具类”绕过。流程与文档类改动限于流程文档、模板、技能、工具脚本、工作流、规则集、settings、`orca.yaml`，以及 `.gitignore` 等仓库配置里的注释（不改配置值）；除下一条无议题小修正外，任何规则文档、`.claude/skills`、`scripts/`、`.githooks/`、`.github/workflows/`、`.github/rulesets/`、settings 或 `orca.yaml` 改动都必须开流程与文档类议题。无议题 PR 例外只限不改变规则含义的纯文字、链接、错别字小修正，且不得落入规则文档、技能、脚本、工作流、规则集、settings、`orca.yaml`，只允许 README 或说明性文档的文字和链接，由需求设计QA 核对并在 PR 评论留当前 head 结论；改产品代码且不关联议题的退回补关联；补关联议题不是流程与文档类时，由 owner 确认类别，按原议题完整流程处理（产品代码指 `gateway/` 和 `aigateway-admin/` 下的服务端与前端代码，不含工具脚本）；不得借文档和工具类逃避功能门禁。各角色按上游产物自行接单、自行启动/续派/停止本角色 Worker、直接 handoff，不经过 COO 转发或催派；审核方或下游责任角色按门禁/交接证据直接更新状态标签与六字段状态评论，FAIL 退回发起方修订、不推进状态；COO 只做事后状态巡检/留痕、依赖跟踪、超时值守与风险升级，不承接状态改签，不暂存、不转交、不代找 owner；需要 owner 确认的关闭直接交产品总监判断，产品总监判断不了再由产品总监找 owner。功能 PR 和发版 PR 以外的 PR 由 owner 合并；全部流程与文档类 PR 由 owner 合并。新旧流程按 PR 创建时间区分，生效时间以角色流程修订 PR #317 于 2026-12-28T06:22:30Z 合并进 `main` 的时间为准：生效前创建的 PR 按旧流程由 owner 合并，不追溯要求测试方案；生效后创建的 PR 按新流程，但属于下一条例外 Issue 的除外。例外 Issue：生效前已离开 `规划中` 但尚未开 PR 的 Issue，即使 PR 在生效后才创建，仍按旧流程由 owner 合并；生效前仍在 `规划中` 的 Issue 按新流程。运维工程师按 `release-run` 技能执行，生产停机和验活结果由 owner 最终确认，打 tag 在 owner 确认部署成功后执行；回滚由 owner 最终确认并下令、运维工程师执行。状态改签由审核方或下游责任角色按证据直接更新并写状态变更评论，COO 做事后状态巡检/留痕，见 [docs/release.md](docs/release.md)。
- 流程与文档类议题按 `docs/workflow.md` 的“流程与文档类议题”单独处理：不动钱、权限、数据结构、对外协议，不改变产品运行时行为；发版相关改动（`.claude/skills/release`、`.claude/skills/release-run` 和 `docs/release.md`）按行为判定：版本号怎么定（版本号规则）、命名、统计口径、说明性文字的改动属流程与文档类但 `docs/release.md` 整份列入严格核对范围；只有改变升版本操作、门禁、合并角色、停点、备份部署回滚、发布范围和统计行为的改动不属流程与文档类，按技术债故事走完整流程；类型标签用 `技术债`，正文按 `.github/ISSUE_TEMPLATE/process-doc.yml` 格式写；议题由 owner、产品总监或 COO 开，开题人可写正文，流程与文档类议题无需 QA 审核，不走需求设计QA 审核、文档一致性审核或测试代码QA 脚本/模板审核，由 owner 直接确认后实施；设计默认不需要，开题人写理由，类别判定与不需设计理由由 owner 直接确认（议题正文任一字段变化都须重新经 owner 确认）；经 owner 确认后由开题人或实施该议题的责任角色直接更新状态标签为 `已设计` 并写状态变更评论；PR 开出后由实施该议题的责任角色直接更新 `开发中` 并写状态变更评论；owner 合并后（Issue 因 `Closes` 自动关闭或由 owner 关闭），由产品总监按合并证据把状态标签改为 `已发布`、写六字段状态变更评论（owner 于 2026-12-29 事项 202 决定，不经过 owner 手动改标签或 COO）；只有发版 PR 和流程与文档类 PR 不要求功能测试方案，其他关联议题 PR 保留，不做 UAT、不占测试环境；产品代码指 `gateway/` 和 `aigateway-admin/` 下服务端与前端，不含工具脚本；改脚本必须有对应单元测试，单测放 `aigateway-admin/tests/backend/` 或显式加入 CI，并随所属议题一起提交、随 CI 通过；无单测的改动允许在 PR 正文写清原因和实际验证命令与结果，由 owner 直接确认（不出 QA 审核结论；YAML/JSON 解析、`actionlint` 或等价检查、与 `main` 对比必需检查和规则上下文、hook/setup 演练），兜底也适用于工作流、规则集、settings 和 `orca.yaml`；`docs/release.md` 整份、`.claude/skills/release`、`.claude/skills/release-run`、`scripts/release.py`、`scripts/build-images.sh`、`scripts/prod-data.sh`、门禁、发版和生产数据相关脚本、钩子、`orca.yaml`（`setup`/`archive` 会执行 shell，按钩子同类处理）、工作流、规则集和 settings 由 owner 逐行核对、按对象实跑并直接确认，不出 QA 审核结论，门槛只升不降需与 `main` 的 `.github/workflows/ci.yml`、`.github/rulesets/main.json`、settings、`orca.yaml` 逐项对比，覆盖 CI 检查和合并权限；流程与文档类 PR 不得删除或跳过必需检查；PR 由 owner 直接确认合并，不送 QA 审核；COO 只做事后状态巡检/留痕、依赖跟踪、超时告警与风险升级，不承接状态改签，不确认流程与文档类议题/PR，不合并任何 PR；全部流程与文档类 PR 由 owner 合并，合并即生效，不进版本范围，标 `已发布` 不计入版本发布统计。
- 任务内容在排期时按版本一次给出；上游交付后，下游角色按 `docs/workflow.md`「七个步骤」直接接单、自行启动本角色 Worker、直接 handoff，不经过 COO 转发或催派（测试方案直交开发实现，不设前置覆盖人审门）；审核方或下游责任角色按门禁/交接证据直接更新状态标签与六字段状态评论，FAIL 退回发起方修订、不推进状态；COO 只做事后状态巡检/留痕、依赖跟踪、超时值守与风险升级，不承接状态改签。产品总监只处理例外：价值说不清；两条议题范围冲突且没有依据；要扩大范围、改对外契约、加依赖、动库结构或生产数据；要改「不做什么」；同一问题两轮未解决。
- 常规故事和设计不设 owner 逐条确认停点：产品经理写故事、开发写设计，交独立的需求设计QA 审核（`story-review` / `design-review`），PASS 后由需求设计QA 直接更新状态标签并写状态变更评论、直接 handoff 下游角色并抄送 COO；FAIL 退回发起方修订、不推进状态；产品方向或重大范围变更由 owner 最终确认。故事审核用内容哈希作版本键（只勾选 AC 不算内容变更），设计审核绑定提交号或内容哈希，审后内容变更必须重新审核；需求设计QA 与测试代码QA 使用同一套真实高风险口径：只限不可逆数据迁移、破坏性对外协议变更、重大钱/权限风险等真正高风险，由产品总监在任务单标记或审核者提出，常规设计涉及数据结构不自动升档；升 xhigh 由 owner 决定并留痕，但不阻塞 high 审核和后续流程推进，除非产品总监明确要求等升档；owner 已定审核档位的议题，直接按该档位审核，不先按 high 审一遍；升 xhigh 复审 FAIL 时按问题归属处理：设计问题由复审方直接更新状态标签回 `已设计` 并写状态变更评论、通知开发修改设计、测试暂停；代码或测试问题由复审方直接更新状态标签回 `开发中` 并写状态变更评论，由对应角色修复。
- 需求跟踪只走 GitHub issue 与 Projects 看板：一个用户故事一个 issue，按 `docs/requirements.md` 的 INVEST、标签与八状态标准维护，不在文档里另建需求清单。
- 工作树纪律：一个 Issue 只用一个工作树和一条分支，先查后建复用，不在设计、测试、实现各阶段另建分支或工作树（不加 `-2` 分叉）；写故事只改 Issue 正文不建工作树；PR 合并后或暂停前先 push 保存再按 `docs/workflow.md`「工作树的创建、合并与清理」归档清理，不直接 `rm -rf` 工作树。
- 每次推送的自动对齐审核已停用，代码与 AC 对齐统一在合并前由测试代码QA 做一次权威审核。测试方案与失败测试直接交开发工程师实现（开发不改测试断言），测试代码QA 在合并前按 `docs/workflow.md`「功能 PR 统一门禁」做代码风险审查与覆盖/验收证据核对。功能 PR 缺 `docs/test/<议题号>-<短名>.md` 测试方案判测试对齐不通过；测试方案和失败测试随实现一起推送；只有发版 PR 和流程与文档类 PR 不适用测试方案要求，其他关联需求、缺陷或技术债议题的 PR 保留。PR 三项必需检查全绿且无冲突后由开发更新为 `待测试`，运维交付测试环境后串行做测试验证与产品验收，产品经理功能验收通过后直接交测试代码QA 做合并前审核；产品经理功能验收结论（含完整 head SHA，环境构建提交 = 当前 PR head = 运维 Issue 评论交付的完整提交，AC 已由产品经理打勾）和检查全绿都满足后，由测试代码QA 使用最新完整 head SHA 与 `--match-head-commit` 合并 PR，合并后直接更新状态标签为 `待发布` 并写状态变更评论、把合并证据抄送 COO 留痕；作者不评审自己的产出。
- 凭证只走环境变量，不写进文件、提交或聊天；不读、不复制、不打印 `.local/` 和 `keys/`。唯一例外：测试工程师、产品经理验收时在启动测试环境的同一检出（工作树）的仓库根目录运行 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env`，只读取 `UAT_ADMIN_LOGIN`、`UAT_ADMIN_PASSWORD` 登录测试环境管理员账号，见 [docs/environments.md](docs/environments.md)「验收账号」；口令不贴聊天、不进提交，生产 `.local/prod.env`、本机联调 `.local/env.sh`、`.local/prod/data/`、`.local/db/` 和 `keys/` 仍不读、不复制、不打印。
- 参考实现按 [docs/references/README.md](docs/references/README.md) 读取：LiteLLM、cc-switch 引用注明提交和 `文件:行`；LiteLLM `LICENSE:1-4` 说明 `litellm/enterprise/` 为商业许可，禁止复制、移植，MIT 示例限 MIT 目录；移植 MIT 代码除注明出处外，必须保留原版权声明和 MIT 许可全文，放建议路径 `THIRD_PARTY_NOTICES.md` 或对应源文件头；new-api 是 AGPL 只当规格读，不复制代码、注释或长段文案；不读 `reference/litellm-runtime/.env`。检索证据按 `docs/workflow.md` 的“参考实现与检索证据”记录；本机无克隆或许可不明的写“未核对”，不编造、不复制。工具用 `rg`、`gh`、`orca search`、Context7，Serena 激活后只读导航；firecrawl 和 episodic-memory 暂不启用。
- 不要用 `--no-verify` 跳过钩子，除非交产品总监判断，产品总监判断不了再由产品总监找 owner 确认并获准，并在 PR 里写明理由。
- 身份模型里团队是第一位的。代码里的 `tenant`、`Subject` 是旧模型留下的内部实现（租户参数由管理面自动补上，不对外），不要当成产品概念。新功能按用户、团队、项目、Agent、组织来设计。
- 设计按主题切分，主题之间只通过写明的接口交互。跨主题共享的定义只定义一次。
- 按已审核设计实施；确需超出已审核设计（范围、对外契约、库结构、依赖等）时停下，回 `已设计` 重新审核；重大范围变更交产品总监判断，产品总监判断不了再由产品总监找 owner 确认。验证跑不了就如实写明，不要写“已验证”。

# Gotchas

- `aigateway-admin/.local/` 是本机口令和本机库，已被忽略：不复制、不打印；测试环境验收账号只按第 37 行的明示命令读取。
- `reference/litellm-runtime` 是本机运行 LiteLLM 的容器编排，不是参考代码案例；禁止读取其 `.env`。
- Rust 构建产物按工作树隔离在 `$HOME/aigateway-target/<工作树名>`（新建工作树时 `orca.yaml` 的 `setup` 配置）。不要跑全局 `cargo clean`，也不要清理别的工作树的 target 目录；清理本工作树归档时由 `archive` 钩子只删自己的目录。
- 本机联调端口是写死的（网关 18080、管理面 8788），多个检出同时起会冲突。
- 本机设了 `HTTP_PROXY` 时，访问回环地址要加 `NO_PROXY=127.0.0.1,localhost`。
- 改了安全性断言（零泄露、上限、不跟随重定向），要临时破坏实现，确认测试会失败，再还原。
- 在 Orca 工作树里要等 owner 或上游角色确认时，更新卡片：`orca worktree set --worktree active --comment '<做了什么，在等什么>' --unread`。
