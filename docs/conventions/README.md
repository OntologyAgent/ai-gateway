# 工程规范

写代码、设计和评审前先读这一页，再按改动面读对应文档。

## 文档分层

| 层 | 文件 | 回答什么 |
| --- | --- | --- |
| 流程规则 | [requirements.md](../requirements.md)、[design.md](../design.md)、[workflow.md](../workflow.md) | 需求怎么写、改动怎么设计、流程怎么走 |
| 架构与模块 | [architecture.md](../architecture.md) | 系统分几层、模块怎么划、依赖怎么走、为什么这样拆 |
| 工程规范 | 本目录各文件 | 每层内部怎么写代码、怎么验收 |

架构文档是总图，本目录是各层细则，流程规则是工作方式。三层各司其职，不重复。

## 读哪份

| 改动面 | 先读 |
| --- | --- |
| 通用 | [clean-code.md](clean-code.md) |
| 测试与回归脚本的时间假设 | [clean-code.md](clean-code.md)「时间假设检查」 |
| 数据面 `gateway/`（Rust） | [rust.md](rust.md) |
| 管理面后端 `aigateway-admin/server/`（Python） | [admin-python.md](admin-python.md) |
| 管理面前端 `aigateway-admin/src/`（React + 用户界面(User Interface, UI)） | [frontend.md](frontend.md) |

## 什么时候读

- 写故事：按 `/Users/luofisher/.orca/process-rules/workflow.md`「七个步骤」第 3 步。涉及技术约束时，先读对应规范。
- 写设计：按 workflow 第 4 步，同时读对应规范。设计里写明适用规范与预期偏离。
- 写测试与实现：动手前按改动面读对应规范；跨面改动每份都读。
- 对齐评审：评审者按对应规范的验收清单核对。
- 参考实现与检索：写代码、设计、测试和评审前，先看 [docs/references/README.md](../references/README.md)；检索证据按 [workflow.md](../workflow.md#参考实现与检索证据) 记录到对应产出。参考实现不是正确性依据；本机无克隆或许可不明的写“未核对”，不复制。

## 冲突裁决

1. 当前议题的验收条件与已确认设计。
2. 本项目专题规范：`rust.md`、`admin-python.md`、`frontend.md`。
3. 通用 `clean-code.md`。
4. 语言或框架社区惯例。

`rust.md` 内排序：YAGNI > 高内聚 > 依赖单向 > SRP > DRY > OCP。可读、可验证是最终裁判。确实需要偏离时，在设计文档里写理由。

## 改动与验证

- 一次提交只做一件事；纯重构与行为变更分开提交。
- 不改与当前议题无关的代码；发现远处问题另开 issue。
- 验证命令按对应规范执行；跑不了就如实写明，不写“已验证”。
- 代码是事实来源。规范与代码不一致时，以代码为准，并在同一议题里改规范。
- 历史任务记录、提交号和过程日志留在主检出仓库同级的 `../AI-Gateway-archive/`（以主检出为基准，工作树中回主检出读取），以代码为准，不进这些文档；历史 xlsx 需专门解析，见 [references/README.md](../references/README.md#历史资料与归档)。
