# #273 chat 流式首字节及时性测试方案

## 基本信息

- 关联议题：#273（需求，P1，v0.3.0，chat 流式首字节及时性；已实现补验收）
- 分支：`OntologyAgent/issue-273-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-273-design`
- 设计文档：不需要设计（议题正文已附逐条 AC 代码依据与理由；本次只补测试方案、测试与验收证据，不改产品运行代码）
- 测试范围：AC-1 至 AC-2。`/v1/chat/completions` 流式转换路径首字节 100ms 门槛测量（110 次请求、前 10 次预热、100 个有效样本、超阈值 ≤1）、首字节早于上游流结束的显式时序断言、测试侧请求/分片超时、同一脚本与网关连续 2 轮重复测量及统计口径一致；`/v1/messages` 直通基线只打印对照不设门槛；用既有零泄露回归证明测量未改变转发/脱敏行为。不测范围：不改流式事件顺序/完整性（归 #275）、非流式附加延迟（归 #274）或非流式行为；不测真实公网网络延迟；不改产品代码。
- 测试框架与模拟(Mock)策略：`gateway/tests/chat_latency.rs`，`cargo test --locked --test chat_latency` 运行；`spawn_scripted_upstream` 为可控 TCP 假上游：写 SSE 响应头 → 停 50ms → 写 `message_start` 并在 `write_all` 返回后记 `t_up` → 再发 5 个间隔 20ms 的 `ping` → 全部写完后记 `stream_end`，每条连接回传 `UpstreamTimes { first_event, stream_end }`；`spawn_chat_gateway` 用虚拟密钥库与 `GATEWAY_UPSTREAM_MAX_RETRIES=0` 起真实网关子进程；客户端在首个非空分片时取时，单请求 10s 超时、等待假上游时间戳 5s 超时、每个分片读取 10s 超时（超时明确失败不挂死）；前 10 次预热不计入，样本用微秒记录；运行不设 `NFR_LATENCY_SKIP=1`。

## 逐条 AC 覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | `chat_stream_first_byte_latency_under_100ms`；转发/脱敏回归：`leak::logs_never_contain_secrets_or_request_content`、`leak::usage_fact_events_never_leak_secrets_or_bodies` 与 `zero_leak_boundary` 现有用例 | 自动化集成测试：脚本化假上游分段 SSE，110 次 chat 流式请求（前 10 次预热），计算首字节 `t_gw - t_up`；断言 100 个有效样本超 100ms ≤1、110 次请求首字节均早于上游 `stream_end`、请求/分片超时；直通基线只打印。另跑既有零泄露回归确认测量未改变转发/脱敏 | 已实现基线通过；临时在 `chat::respond_stream` 增加 250ms 延迟后 `first_byte_after_upstream_end=110` 断言失败，见失败证据 1、2 | 见人工验收步骤 1 |
| AC-2 | `chat_stream_first_byte_latency_repeats_within_threshold`；`chat_stream_first_byte_latency_under_100ms` | 自动化集成测试：同一网关与同一脚本连续 2 轮各 110 次请求（前 10 次预热），每轮断言总请求 110、有效样本 100、超阈值 ≤1、首字节晚于上游流结束 0，并打印每轮原始/预热/有效样本与汇总；请求与分片均设 10s 超时、等待假上游时间戳 5s 超时，失败信息写明请求序号与原因 | 已实现基线通过；两轮均达标；变异与重复运行见失败证据 1、2 | 见人工验收步骤 2 |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-273-design`；分支：`OntologyAgent/issue-273-design`；本地提交范围：`7ed2c1a0..HEAD`（只含测试方案与 `gateway/tests/chat_latency.rs` 测试侧断言/超时/重复测量，未改产品代码，未推送）。运行均不设 `NFR_LATENCY_SKIP=1`，使用独立 `CARGO_TARGET_DIR=/tmp/uat273-target`。

1）基线（已实现补验收，无实现缺失 RED；测试侧断言与测量通过）：

- `CARGO_TARGET_DIR=/tmp/uat273-target cargo test --locked --manifest-path gateway/Cargo.toml --test chat_latency chat_stream_first_byte_latency_under_100ms -- --exact --nocapture` → **1 passed**（`/tmp/uat273-ac1.log`、还原后 `/tmp/uat273-ac1-restored.log`）。基线汇总：`chat NFR-001 first-byte us: min=510 median=1054 p95=10606 max=53663 failures=0/100 (threshold 100000us, warmups=10) first_byte_after_upstream_end=0/110`；还原后汇总：`min=474 median=791 p95=3729 max=9073 failures=0/100 first_byte_after_upstream_end=0/110`；原始 100 个有效样本（微秒）与 10 个预热样本已打印在日志中。
- `CARGO_TARGET_DIR=/tmp/uat273-target cargo test --locked --manifest-path gateway/Cargo.toml --test chat_latency chat_stream_first_byte_latency_repeats_within_threshold -- --exact --nocapture` → **1 passed**（`/tmp/uat273-repeat.log`）。两轮汇总：round=0 `min=483 median=852 p95=5322 max=11176 failures=0/100 first_byte_after_upstream_end=0/110`；round=1 `min=458 median=1054 p95=10461 max=41157 failures=0/100 first_byte_after_upstream_end=0/110`；两轮样本数/预热数/门槛口径一致。
- 回归守卫：`CARGO_TARGET_DIR=/tmp/uat273-target cargo test --locked --manifest-path gateway/Cargo.toml --test leak --test zero_leak_boundary -- --nocapture` → **8 passed / 0 failed**（`/tmp/uat273-guards.log`），测量不改转发/脱敏行为。

2）临时变异验证（验证新增的「首字节早于上游流结束」与门槛断言能抓住整段缓冲/额外等待，验证后已还原）：

- 变异：临时在 `gateway/src/chat/mod.rs::respond_stream` 入口加 `tokio::time::sleep(std::time::Duration::from_millis(250)).await;`（模拟流式路径整体缓冲/额外等待）。
- 命令：`CARGO_TARGET_DIR=/tmp/uat273-target cargo test --locked --manifest-path gateway/Cargo.toml --test chat_latency chat_stream_first_byte_latency_under_100ms -- --exact --nocapture` → **0 passed / 1 failed**，失败消息 `chat NFR-001：有 110 次请求首字节晚于上游流结束（疑似整段缓冲）`（`/tmp/uat273-mut.log`）。
- 还原后：`gateway/src/chat/mod.rs` SHA-256 `81026c1dab6e1f4a599cf4718f89de24f14f826986d64558ecbe8c104ed1ea34`（与 `HEAD` 一致）；`git status` 产品源码无改动；重跑 AC-1 与守卫用例通过（`/tmp/uat273-ac1-restored.log`、`/tmp/uat273-guards.log`）。

## 人工验收步骤

前提：在仓库根用独立构建目录执行，不设 `NFR_LATENCY_SKIP=1`；密钥与请求正文不写入证据/日志。本条为网关数据面性能验收，无管理面页面，不引用页面 FM；证据保存在 `/tmp/uat273-*.log` 或 `manual-273/`。

1. **AC-1 首字节 100ms 门槛、早于上游流结束与测量不改转发/脱敏**
   - 操作：执行 `CARGO_TARGET_DIR=/tmp/uat273-target cargo test --locked --manifest-path gateway/Cargo.toml --test chat_latency chat_stream_first_byte_latency_under_100ms -- --exact --nocapture`，再执行 `CARGO_TARGET_DIR=/tmp/uat273-target cargo test --locked --manifest-path gateway/Cargo.toml --test leak --test zero_leak_boundary -- --nocapture`。
   - 期望：AC-1 汇总行为 `failures=0/100`（或 ≤1）、`first_byte_after_upstream_end=0/110`、`warmups=10`；日志保留 100 个有效样本与 10 个预热样本；零泄露回归全部通过；无超时挂死。
   - 通过标准与证据：`manual-273/ac1.log`、`manual-273/guards.log`（脱敏测试输出摘要与样本），退出码均为 0。
2. **AC-2 重复测量可复查、口径一致、无挂死**
   - 操作：执行 `CARGO_TARGET_DIR=/tmp/uat273-target cargo test --locked --manifest-path gateway/Cargo.toml --test chat_latency chat_stream_first_byte_latency_repeats_within_threshold -- --exact --nocapture`；核对两轮汇总与样本。
   - 期望：两轮均为 `failures=0/100`（或 ≤1）、`first_byte_after_upstream_end=0/110`、`warmups=10`、有效样本 100；测试侧 10s 超时未触发；失败时错误信息含请求序号/阶段。
   - 通过标准与证据：`manual-273/ac2-repeat.log`（两轮汇总、样本、退出码 0）。
