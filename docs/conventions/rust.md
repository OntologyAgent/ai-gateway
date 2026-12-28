# Rust 与数据面规范

整合自归档 `rust-设计原则.md` 与 `refactor-prompts/10-data-plane.md`，按当前单 crate 代码改写。路径相对 `gateway/`。以当前代码与测试为准。

## 改动约束

- 入口只做接线：鉴权 → 归属 → 读请求体 → 解析校验 → 熔断 → 转换 → 发送 → 分流响应。业务规则放纯函数模块。
- 外部依赖走既有抽象与装配点，不新增隐藏全局状态。依赖从 `Cargo.toml` 显式声明，锁文件锁定。
- 错误分类可 `match`，传播途中不改写。请求路径不 panic，新代码避免 `unwrap()` / `expect()`；数量门见 `scripts/quality-gate.conf`。
- 流式与并发：转换状态按一次调用隔离；资源用资源获取即初始化(Resource Acquisition Is Initialization, RAII)归还；不新增跨 `await` 的锁；观测走旁路。
- 格式交给 `cargo fmt`。注释写为什么、约束和警告，不复述代码。
- 改行为同步对应测试。只改结构时，现有测试全绿即护栏。
- 改安全性断言（零泄露、上限、不跟随重定向）：临时破坏实现，确认测试失败，再还原。
- 按已审核设计实施；确需超出已审核设计（加依赖、改对外契约、动库结构等）时停下，回 `已设计` 重新审核；重大范围变更经 COO 找 owner 确认。不跑 `cargo clean`，构建产物在仓库外共用。

## 原则

1. **按变化原因拆接口，不按功能多少拆**：两件事会不会各自独立变？会就拆。例：`identity/port.rs` 的 `KeyStore` 只定义一次逻辑读；语义层不关心存储实现。
2. **关联类型表达每种实现唯一确定的东西**：对实现是否唯一？是 → 关联类型；一个类型要支持多种组合 → 泛型参数。
3. **有限且编译期已知的变体用枚举，运行时才知道的用动态分发(Dynamic Dispatch, `dyn`)**：数量固定、编译期已知、在热路径 → 枚举；由配置或输入决定 → `dyn`。例：`wire/error.rs` 的 `GatewayError`、`wire/diagnostics.rs` 的 `DiagnosticLevel` 用枚举；`AppState.identity` 用 `Arc<dyn VirtualKeyResolver>`。
4. **热路径用泛型，插件点用 `dyn`**：编译期能确定是谁 → 泛型，零虚调用；运行时才知道 → `dyn`。
5. **不要把输入输出(Input/Output, I/O)放进适配器接口**：接口方法会发起网络或磁盘 I/O？会 → 拆出去。例：`identity/port.rs` 只定义存储读端口，不包网络或锁。
6. **两端一致就直通，不造恒等转换器**：这一层在这种情况下产生信息了吗？没有 → 上移到分发层短路。例：`messages.rs` 是 Anthropic 原生直通；`chat/`、`responses/` 是各自转换链路，互不共用转换逻辑。
7. **“做不到”用值表达，不用异常**：调用方还要拿着它继续处理吗？要 → 值。Rust 用 `Result` 与枚举表达路由和失败，错误类型可 `match`。
8. **错误分类可 `match`，传播途中不改写**：最外层还能据此分支吗？不能 → 中途被改写。例：`wire/error.rs` 的 `GatewayError`；映射只在边界做。
9. **区分“还没发出去”和“已经发出去”**：上游可能已经计费或有副作用吗？有 → 不再重试。发上游前的失败可换线路；拿到响应头或已发出后不再重试。
10. **旁路观测不阻塞主路径**：它变慢会影响响应吗？会 → 改成旁路。例：`usage/sender.rs` 有界 `try_send`，队列满就丢弃并计数。
11. **模块是封装边界，默认私有**：以后会被外部依赖吗？不确定 → 不公开。用私有模块与 `pub(crate)` 控制范围；单 crate 阶段不提前拆 crate。
12. **依赖显式声明，`Cargo.toml` 是权威依赖图**：判断谁用了谁，只看 `Cargo.toml`，不信 `use` 路径。
13. **依赖成有向无环图(Directed Acyclic Graph, DAG)，共享契约下沉**：新依赖会形成环吗？会 → 把共享契约下沉。例：`wire/` 不依赖各入口；`chat/` 与 `responses/` 互不依赖；`app.rs` 不认识入口与协议。
14. **转换与上游适配分开**：加一家新上游要复制已有转换逻辑吗？要 → 混在一起了。例：协议转换在 `chat/`、`responses/`；出站与客户端配置在 `upstream.rs`。
15. **有状态的转换每条流一个状态，不共享**：处理过程跨多个输入保持状态吗？是 → 状态按一次调用隔离。收尾统一走 `stream_finish.rs`。
16. **资源归还用 RAII，不靠“记得归还”**：有必须归还的名额、配额或连接吗？有 → 用 `Drop`。例：`circuit.rs` 的 `HalfOpenPermitGuard`、`stream_finish.rs` 的 `StreamFinish`。
17. **连接池只在消息边界归还，空闲过期看双时钟**：池化资源可能处于半途状态吗？可能 → 定义明确归还条件。同时看单调时钟与墙钟；机器挂起会让单调时钟停。
18. **一次调用一个记录(Record)，最后一次性落事件**：字段会被多个模块写吗？是 → 用 `CallRecord` 汇总。例：`usage/mod.rs` 的 `CallRecord` 收尾生成唯一一条 `UsageFact`；重试不重复落事件。
19. **损耗要显式，是数据不是日志字符串**：运维能据此自动决策吗？不能 → 提升为结构化数据。例：`wire/diagnostics.rs` 的 `Diagnostic`、`responses/diagnostics.rs`。
20. **当前不做的功能留位置，不留实现**：以后对接要改已有接口吗？要 → 现在把形状留好。字段可留空，枚举可留变体，不写空实现；加字段前先确认现在有值。
21. **能靠类型系统强制的事，不靠约定和评审**：违反时编译器能发现吗？能 → 用类型表达。枚举 `match`、`#[must_use]`、私有边界、新类型(Newtype)。
22. **区分照搬结构与只按模型重实现**：参考实现的许可是什么？许可允许才移植代码；只参考模型时自己重写；许可不明不复制。移植 MIT 代码除注明出处外，必须保留原版权声明和 MIT 许可全文，放建议路径 `THIRD_PARTY_NOTICES.md` 或对应源文件头；MIT 示例限 MIT 目录，`litellm/enterprise/` 为商业许可，禁止复制、移植。
23. **抄优点，不抄缺点**：这一处它是不是被自身其他部分拖累？是 → 不跟。参考实现不是正确性的依据。

## 冲突排序

`YAGNI > 高内聚 > 依赖单向 > SRP > DRY > OCP`

前四条决定“改一处要动几处”，第五、六条只影响“扩展方不方便”。冲突时先保简单克制与模块边界，再谈复用与扩展。

## 验收命令

在仓库根目录执行：

```bash
cd gateway
cargo fmt --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked
cd ..
bash scripts/gateway-clippy.sh
bash scripts/gateway-coverage.sh
```
