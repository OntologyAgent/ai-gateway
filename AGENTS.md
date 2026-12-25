# AGENTS.md

给在这个仓库里干活的智能体看的。开发流程见 [docs/workflow.md](docs/workflow.md)，环境搭建和全部质量门见 [README.md](README.md)。

## 仓库

AiGateway 是企业内部的 AI 资源控制平面。`gateway/` 是 Rust 数据面，请求全走这里；`aigateway-admin/` 是 Python FastAPI + React 管理面。Python 不进请求路径，以后也不进。

## 不能破的规矩

- 凭证只走环境变量（`DEEPSEEK_API_KEY`、`GATEWAY_TOKEN`、`GATEWAY_ADMIN_TOKEN`、`AGW_KEK` 等），不写进文件、提交或聊天。`aigateway-admin/.local/` 里是本机口令和本机库，不复制、不打印、不提交。
- `main` 只收 PR，推送前必须过本地钩子和 CI。不要用 `--no-verify`，除非用户明确要求，并在 PR 里写明理由。
- 合并由用户来做。智能体把 PR 开好、改到检查全绿为止。
- 计划草稿、探索记录、截图这类过程性内容不提交。设计文档不是过程性内容，放 `docs/design/`。
- 第三方代码：MIT 许可的（如 LiteLLM）结构可以照搬，代码可以移植，要注明出处；AGPL 许可的（如 new-api）只当规格读，不抄代码，它的测试数据也要先问。主检出的 `reference/` 里是这些项目的浅克隆，不入库。
- 身份基线不能退：请求一律带虚拟 key；用量事件强制带 tenant、主体和组织；查询强制带 tenant_id。

## 停下来问

遇到下面这些，先问用户，不要自己定：

- 要扩大范围：加协议、加新的计费或额度语义、换管理面技术栈。
- 要改对外契约：请求或响应的形状、日志字段、环境变量名、权限动作、错误码。
- 要加依赖，或许可来源不清的代码要移植。
- 要改库结构、远端历史或生产数据。
- 验证跑不了却想写“已验证”。这时如实写明卡在哪。
- 验收条件的含义拿不准。

## 怎么干活

一条需求一个议题，一条故事一个工作树和一个分支，做完开 PR，正文写 `Closes #编号`。

按 [流程](docs/workflow.md) 的七步走。要停下来等用户确认的只有两处：写完故事、写完设计。写完测试不停，一直做到全绿。

先写会失败的测试，再写实现。提交要对得上故事的验收条件：每条验收条件都有代码改动和能证明它的测试，也没有验收条件之外的行为。改了安全性断言（零泄露、上限、不跟随重定向），要临时破坏实现，确认测试会失败，再还原。

设计按主题切分：一个主题只管一件事，主题之间只通过写明的接口交互。跨主题共享的定义只定义一次。

阶段有变化，或者要等用户，就更新议题的状态标签，并在议题或 PR 里留一句进度。

## 常用命令

在仓库根目录：

```bash
scripts/install-hooks.sh                          # 新克隆的仓库跑一次，装提交钩子
cd aigateway-admin && npm ci && uv sync --locked  # 管理面依赖
scripts/test-backend.sh                           # 管理面后端单测（在 aigateway-admin/ 下）
node --test scripts/check-frontend-pure.mjs       # 前端纯函数单测
cd ../gateway && cargo test --locked              # 数据面测试
```

其余质量门和覆盖率门见 [README](README.md#验证与质量门)。各模块的说明见 `gateway/README.md` 和 `aigateway-admin/README.md`。

## 在 Orca 工作树里

- 依赖由 Orca 的设置脚本自动装（`orca.yaml`）。没装就照 `orca.yaml` 里的设置脚本手动跑一遍。
- Rust 构建产物在仓库外的共用目录，所有工作树共用。不要跑 `cargo clean`，那会把别的工作树的产物一起清掉。
- 本机联调端口是写死的（网关 18080、管理面 8788），和主检出同时起会冲突。工作树里只跑不依赖常驻服务的测试。
- 要等用户时更新工作树卡片，卡片上会出现提醒：`orca worktree set --worktree active --comment '<做了什么，在等什么>' --unread`。不在 Orca 里时这条命令会失败，跳过即可。

## 怎么回话

先给结论，再说原因。用中文口语，术语写成“中文（英文）”，顺带一句解释。两三句能说清的写成一段，不铺表格、不加粗。

交接时写清：改了哪些文件、跑了哪些命令和结果、哪些没验和原因、遗留风险和下一步。
