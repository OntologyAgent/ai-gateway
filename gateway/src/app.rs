//! 三条入口共用的应用状态与请求上下文：`AppState`、`UsageContext`、`RequestContext`。
//!
//! 装配产物收在这里，main.rs 只做装配动作不持有状态类型。依赖单向：
//! app 只认 config / identity / schema / usage / circuit / registry，不认识任何入口与协议。

use std::sync::atomic::AtomicI32;
use std::sync::Arc;

use crate::config::Config;
use crate::identity::VirtualKeyResolver;
use crate::schema::{CapabilitySnapshot, SchemaSource};

// ─── AppState ─────────────────────────────────────────────────────────────────

/// 每个请求共享的状态。Client 在 serve() 启动时构造一次，连接池随请求复用。
#[derive(Clone)]
pub struct AppState {
    pub cfg: Arc<Config>,
    pub client: reqwest::Client,
    /// 主题1：声明了 key 库时为虚拟 key 解析器；`None` = 静态 token 模式。
    pub identity: Option<Arc<dyn VirtualKeyResolver>>,
    /// 密钥库适配器在启动时给出的不透明能力快照，管理面只透传、不解释字段。
    ///
    /// 没接密钥库时为空。只在启动时探一次：之后手工加的列要重启网关才认，所以它回答的是
    /// 「网关**启动时**看到了什么」，不是「库里现在有什么」。
    pub key_capabilities: Option<CapabilitySnapshot>,
    /// 密钥库结构报告来源（当前存储为 SQLite 适配器）；没接当前存储时为空，按未配置口径。
    pub schema_source: Option<Arc<dyn SchemaSource>>,
    /// 主题2：用量事件投递口。是否产出事件取决于有没有完整身份（见 `UsageContext`）。
    pub usage: crate::usage::sender::ObservationSender,
    /// 统计时区偏移（分钟）：网关启动时从登记快照取，重载时更新；用量写入与重载共用这一个原子值。
    pub usage_day_offset: Arc<AtomicI32>,
    /// 主题2：SQLite 写库指标（M13.4）；日志模式没有写库，为 None。
    pub usage_write: Option<Arc<crate::usage::sink::UsageWriteMetrics>>,
    /// 主题3：熔断器集合，按部署分键。单上游兜底路径用 `circuit::DEFAULT_KEY`。
    pub circuits: std::sync::Arc<crate::circuit::CircuitBreakers>,
    /// #352：MCP 桥接熔断器集合，按规范化来源分键；与上游接入点熔断互相独立。
    pub mcp_circuits: std::sync::Arc<crate::circuit::CircuitBreakers>,
    /// 登记快照。`None` = 未配置登记库，全部请求走单上游兜底。
    ///
    /// 锁只保护指针替换（规划 M0.3 重载）：读侧走 `registry_snapshot()` 拿 Arc 克隆，
    /// 锁绝不跨 `.await` 持有——加载在锁外完成，锁内只有一次赋值。
    pub registry:
        std::sync::Arc<std::sync::RwLock<Option<std::sync::Arc<crate::registry::Registry>>>>,
    /// V1.2 配额与限流计数（进程内近似值）。
    pub quotas: std::sync::Arc<crate::governance::QuotaGovernor>,
    /// 登记库只读连接池（#140/#485 共享配额契约）：组织层、密钥层与团队成员预算按请求实时读取。
    pub registry_pool: Option<sqlx::SqlitePool>,
    /// V1.2 被拒请求落库端（用量库为 sqlite 时才有）。
    pub rejected: Option<std::sync::Arc<crate::usage::sink::RejectedSink>>,
    /// V1.2 运行时上游时序与重试（来自登记库 settings，重载时更新）。
    pub timing: std::sync::Arc<std::sync::RwLock<crate::config::UpstreamTiming>>,
    /// M2.6 上游余额 / 额度查询：进程内缓存、同接入方并发合并与全局并发上限。
    /// 由 WP02 的 `POST /admin/providers/{id}/balance` 读取。
    #[allow(dead_code)]
    pub balance: Arc<crate::balance::BalanceService>,
}

impl AppState {
    /// 取当前登记快照。读锁只在克隆 Arc 的一瞬持有，不跨 `.await`。
    pub fn registry_snapshot(&self) -> Option<std::sync::Arc<crate::registry::Registry>> {
        self.registry
            .read()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .clone()
    }
}

/// 一次已鉴权请求的用量上下文：档案袋 + 投递口。
///
/// **静态 token 模式下不存在**——没有身份就没有 UsageFact，只有既有 8 字段观测行。
#[derive(Clone)]
pub struct UsageContext {
    pub record: crate::usage::CallRecord,
    pub sender: crate::usage::sender::ObservationSender,
    /// V1.2 配额凭据：请求放行时挂上，收尾时回填令牌数并释放并发计数。
    pub quota: Option<std::sync::Arc<crate::governance::QuotaLease>>,
}

/// 一次请求的上下文：用量（可选）+ 熔断名额。
///
/// 打包是为了让 `relay` / `ObservedStream` 的参数个数保持可读（clippy 上限 7）。
pub struct RequestContext {
    pub usage: Option<UsageContext>,
    pub permit: crate::circuit::Permit,
}

impl UsageContext {
    /// 收尾并投递。每个请求只应调用一次。
    pub fn finish(self, started: std::time::Instant, ttft_ms: Option<u64>, status_code: u16) {
        let latency_ms = started.elapsed().as_millis() as u64;
        if let Some(quota) = self.quota.as_ref() {
            let tokens = self.record.usage.tokens_in.unwrap_or(0)
                + self.record.usage.tokens_out.unwrap_or(0);
            quota.add_tokens(tokens);
        }
        // 归属丢弃计数汇总到进程级计数器，随周期日志与停机摘要暴露。
        self.sender
            .add_attribution_discards(self.record.attribution_discards.invalid_request_values);
        self.sender
            .finish(self.record.finish(latency_ms, ttft_ms, status_code));
    }
}
