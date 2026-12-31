# #274 chat 非流式转换附加延迟测试方案

## 基本信息

- 关联议题：#274（需求，P1，v0.3.0，chat 非流式转换附加延迟；已实现补验收）
- 分支：`OntologyAgent/issue-274-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-274-design`
- 设计文档：不需要设计（议题正文已附逐条 AC 代码依据与理由；本次只补测试方案、测试与验收证据，不改产品运行代码）
- 测试范围：AC-1 至 AC-2。`/v1/chat/completions` 非流式转换路径的网关附加延迟测量：受控上游固定延迟 30ms 后返回合法 Anthropic 消息响应，响应体实际落在 32–60 KiB；110 次请求（前 10 次预热，100 个有效样本），记录 110 次总耗时原始样本、扣除 30ms 的附加延迟样本与 p95、上游/客户端响应体字节数；在测量用例内逐次断言客户端回答文本完整（49152 字符）、`finish_reason=stop`、用量 `10/7/17`、非空壳/未截断；测试侧请求与读体超时；同一脚本与网关连续 2 轮重复测量。`/v1/messages` 直通基线只打印对照不设门槛。不测范围：不改上游转发、非流式响应形状/错误行为或流式链路（流式首字节归 #273）；不把上游固定 30ms 计入网关附加延迟门槛；不测真实公网延迟；不改产品代码。
- 测试框架与模拟(Mock)策略：`gateway/tests/chat_latency.rs`，`cargo test --locked --test chat_latency` 运行；`spawn_scripted_upstream` 脚本化 TCP 假上游先睡 30ms，再返回 `200 application/json` 与合法 Anthropic 消息（48 KiB 文本，实测响应体 `49335` 字节，落在 32–60 KiB）；`spawn_chat_gateway` 用虚拟密钥库与 `GATEWAY_UPSTREAM_MAX_RETRIES=0` 起真实网关子进程；每个请求设置 10s 超时、读取响应体再设 10s 超时（卡住时明确失败不挂死）；每请求解析 OpenAI `chat.completion` 并断言答案文本、结束原因与用量，同时记录总耗时与扣除 30ms 后的附加延迟（毫秒）；运行不设 `NFR_LATENCY_SKIP=1`。

## 逐条 AC 覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | `chat_non_stream_overhead_p95_under_50ms` | 自动化集成测试：受控上游固定 30ms、合法 Anthropic 响应体（49335 字节，32–60 KiB）；110 次非流式请求（前 10 次预热）；逐次断言响应 `chat.completion` 文本 49152 字符完整、`finish_reason=stop`、`usage` 为 10/7/17、响应体非空；断言 100 个有效样本附加延迟 p95 ≤50ms；打印 110 个总耗时原始样本、预热/有效附加延迟样本、上游与客户端响应体字节数；直通基线只打印 | 已实现基线通过；临时把转换文本截断为 10 字符后用例在测量循环内失败，见失败证据 1、2 | 见人工验收步骤 1 |
| AC-2 | `chat_non_stream_overhead_repeats_within_threshold`；`chat_non_stream_overhead_p95_under_50ms` | 自动化集成测试：同一网关与同一脚本连续 2 轮各 110 次请求，每轮断言 110 总请求/100 有效样本、上游响应体仍在 32–60 KiB、p95 ≤50ms、回答文本/结束原因/用量正确，并打印每轮原始样本与汇总；请求与读体均设 10s 超时，失败信息写明请求序号与原因 | 已实现基线通过；两轮均达标；临时变异与超时保护见失败证据 1、2 | 见人工验收步骤 2 |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-274-design`；分支：`OntologyAgent/issue-274-design`；本地提交范围：`7ed2c1a0..HEAD`（只含测试方案与 `gateway/tests/chat_latency.rs` 测试侧断言/超时/重复测量，未改产品代码，未推送）。运行均不设 `NFR_LATENCY_SKIP=1`，使用独立 `CARGO_TARGET_DIR=/tmp/uat274-target`。

1）基线（已实现补验收，无实现缺失 RED；测试侧断言与测量通过）：

- `CARGO_TARGET_DIR=/tmp/uat274-target cargo test --locked --manifest-path gateway/Cargo.toml --test chat_latency chat_non_stream_overhead_p95_under_50ms -- --exact --nocapture` → **1 passed**（`/tmp/uat274-ac1.log`、还原后 `/tmp/uat274-ac1-restored.log`）。基线汇总：`overhead ms: min=8 median=16 p95=47 max=163 (n=100, warmups=10, threshold=50ms, upstream_delay_ms=30)`；还原后汇总：`min=7 median=15 p95=34 max=61 (n=100)`；两轮均 `upstream_response_body_bytes=49335 client_response_body_bytes=49414 expected_text_chars=49152`；110 个 `raw_total_ms` 与 100 个 `valid_overhead_ms` 已打印；每次请求断言文本完整、`finish_reason=stop`、`usage=10/7/17`（`/tmp/uat274-ac1.log`）。
- `CARGO_TARGET_DIR=/tmp/uat274-target cargo test --locked --manifest-path gateway/Cargo.toml --test chat_latency chat_non_stream_overhead_repeats_within_threshold -- --exact --nocapture` → **1 passed**（`/tmp/uat274-repeat.log`）。两轮汇总：round=0 `min=7 median=15 p95=36 max=102 (n=100)`；round=1 `min=7 median=15 p95=31 max=45 (n=100)`；两轮 `upstream_response_body_bytes=49335 client_response_body_bytes=49414`，统计口径一致。

2）临时变异验证（验证测量用例内的文本/结束原因/用量/未截断断言，验证后已还原）：

- 变异：临时在 `gateway/src/chat/response.rs::to_chat_completion` 构造消息前插入 `let text: String = text.chars().take(10).collect();`（截断回答文本）。
- 命令：`CARGO_TARGET_DIR=/tmp/uat274-target cargo test --locked --manifest-path gateway/Cargo.toml --test chat_latency chat_non_stream_overhead_p95_under_50ms -- --exact --nocapture` → **0 passed / 1 failed**，失败消息 `/v1/chat/completions 第 0 次 回答文本不完整或被截断（实际 10 字符，期望 49152 字符）`（`/tmp/uat274-mut.log`）。
- 还原后：`gateway/src/chat/response.rs` SHA-256 `d550832e8fd5f4b6c67bdb649b91b159543d82a1e48bda24cbb57be3a742dd83`（与 `HEAD` 一致）；`git status` 产品源码无改动；重跑 AC-1 通过（`/tmp/uat274-ac1-restored.log`）。

## 人工验收步骤

前提：在仓库根用独立构建目录执行，不设 `NFR_LATENCY_SKIP=1`；密钥与请求正文不写入证据/日志。本条为网关数据面性能验收，无管理面页面，不引用页面 FM；证据保存在 `/tmp/uat274-*.log` 或 `manual-274/`。

1. **AC-1 非流式附加延迟 p95 ≤50ms、响应内容合法且非截断**
   - 操作：执行 `CARGO_TARGET_DIR=/tmp/uat274-target cargo test --locked --manifest-path gateway/Cargo.toml --test chat_latency chat_non_stream_overhead_p95_under_50ms -- --exact --nocapture`。
   - 期望：汇总行 `p95 ≤ 50ms`、`n=100`、`warmups=10`、`upstream_delay_ms=30`；`upstream_response_body_bytes` 落在 32–60 KiB（实测 49335）；日志含 110 个 `raw_total_ms`、10 个预热与 100 个有效附加延迟样本；每次响应的文本 49152 字符、`finish_reason=stop`、`usage=10/7/17` 断言通过；无超时挂死；直通基线只打印不设门槛。
   - 通过标准与证据：`manual-274/ac1.log`（汇总、原始样本与字节数），退出码 0。
2. **AC-2 重复测量可复查、口径不漂移、失败/超时有明确结果**
   - 操作：执行 `CARGO_TARGET_DIR=/tmp/uat274-target cargo test --locked --manifest-path gateway/Cargo.toml --test chat_latency chat_non_stream_overhead_repeats_within_threshold -- --exact --nocapture`；核对两轮汇总与样本。
   - 期望：两轮均 `p95 ≤ 50ms`、`n=100`、`warmups=10`、上游响应体 32–60 KiB、统计口径一致；测试侧 10s 请求/读体超时未触发，触发时错误信息可定位请求序号与阶段。
   - 通过标准与证据：`manual-274/ac2-repeat.log`（两轮汇总、样本、退出码 0）。
