# 更新记录

## [Unreleased]

## [0.1.0] - 2026-12-25

- 对齐审核接入 Orca 机器人「对齐审核」与自动化：拉取请求打开时自动审核议题验收条件、设计文档、改动与测试，在拉取请求评论输出对齐评审表与 `VERDICT`；机器人只读，不改代码。

- 工程规范整合入库：`docs/engineering/` 收拢通用原则、Rust 数据面、管理面后端、前端与用户界面(User Interface, UI)规范；`AGENTS.md`、`docs/workflow.md`、Orca 指令与 `story`、`review` 技能补上按改动面先读规范的入口。归档里的任务卡与提交记录不搬入仓库。
- 版本号重置为 0.1.0，后续版本从 0.1.0 重新起算；旧版本（1.2.0–1.6.7）更新记录归档在 `AI-Gateway-archive/CHANGELOG-1.6.7.md`。
- 管理流程重启：以 GitHub 议题与里程碑驱动开发，补齐议题/PR 模板、开发流程、环境与发布文档、版本与镜像脚本、项目级 Skill 与钩子；旧版设计文档、功能清单与需求 spec 归档在 `AI-Gateway-archive/`。
