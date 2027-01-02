//! 主题2 用量采集与归属：一次客户端逻辑请求最终落一条 `UsageFact`。
//!
//! 分层（依赖单向）：
//!   归属值格式 → 归属合并 → UsageFact 构造（只有完整 `ResolvedKey` 才构造得出）
//!
//! 本模块**不依赖** `forward` / `upstream`，只被它们调用；也不依赖任何存储。
//! 用量提取（非流式 / 流式）分别在 `extract` / `stream`，投递在 `sender`。
//!
//! 不变量：
//! - 身份不完整就**构造不出** `UsageFact`（构造入口只接受完整 `ResolvedKey`）；
//! - `usage_state = not_captured` 时三个 token 字段必为 `None`，绝不写 0；
//! - 归属三字段**各自独立**合并，不存在一个总的 `attribution_source`；
//! - 字段命名不含 query / headers / body / 凭证形状（沿用 `observe.rs` 不变量）。

use crate::identity::{KeyType, OrgKind, ResolvedKey, SubjectKind};

pub mod extract;
pub mod sender;
pub mod sink;
pub mod stream;

// ─── 归属值格式 ──────────────────────────────────────────────────────────────

/// 归属值 trim 后的最大字节长度。
pub const ATTRIBUTION_MAX_BYTES: usize = 64;

/// 归属值合法性。设计只规定了「非法非空值丢弃并计数后回退」，未定义格式；
/// 本主题把格式固化为：trim 后 1–64 字节，字符仅 `a-zA-Z0-9` 与 `- _ . / :`。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AttributionValue {
    /// 缺失或 trim 后为空——**不是**非法，走回退规则。
    Missing,
    /// 合法非空值，可直接作为归属。
    Valid,
    /// 非法非空值：不得覆盖 key 绑定，丢弃并计数后回退。
    Invalid,
}

/// 判定一个原始输入值（调用端头部值或库里的绑定值）的合法性。
pub fn classify_attribution(raw: &str) -> AttributionValue {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return AttributionValue::Missing;
    }
    if trimmed.len() > ATTRIBUTION_MAX_BYTES {
        return AttributionValue::Invalid;
    }
    let ok = trimmed
        .bytes()
        .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'/' | b':'));
    if ok {
        AttributionValue::Valid
    } else {
        AttributionValue::Invalid
    }
}

/// 取出合法值（trim 后）。只在 `classify_attribution` 为 `Valid` 时有值。
pub(crate) fn valid_value(raw: &str) -> Option<String> {
    match classify_attribution(raw) {
        AttributionValue::Valid => Some(raw.trim().to_string()),
        _ => None,
    }
}

// ─── 归属来源与合并 ──────────────────────────────────────────────────────────

/// 可选归属的来源。字段没有值时来源也为 `None`——不存在第三种隐式来源。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AttributionSource {
    Key,
    Request,
}

impl AttributionSource {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Key => "key",
            Self::Request => "request",
        }
    }
}

/// 一个可选归属字段的最终结果：值 + 来源。
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct Attribution {
    pub value: Option<String>,
    pub source: Option<AttributionSource>,
}

/// 归属合并中丢弃的非法非空值计数（只用于统计与排查，不让请求失败）。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct AttributionDiscards {
    pub invalid_request_values: u64,
}

/// 单个字段的合并：调用端合法非空值 → request；否则 key 绑定 → key；否则空。
///
/// 非法非空值**不等于空值**：它不得覆盖 key 绑定，丢弃、计数、回退。
/// 三个字段各自调用一次，互不共享来源。
pub fn merge_attribution(
    request_raw: Option<&str>,
    key_raw: Option<&str>,
    discards: &mut AttributionDiscards,
) -> Attribution {
    if let Some(raw) = request_raw {
        match classify_attribution(raw) {
            AttributionValue::Valid => {
                return Attribution {
                    value: valid_value(raw),
                    source: Some(AttributionSource::Request),
                };
            }
            AttributionValue::Invalid => {
                discards.invalid_request_values += 1;
                // 继续走 key 绑定回退。
            }
            AttributionValue::Missing => {}
        }
    }
    match key_raw.and_then(valid_value) {
        Some(value) => Attribution {
            value: Some(value),
            source: Some(AttributionSource::Key),
        },
        None => Attribution::default(),
    }
}

/// 三个可选归属字段，逐字段独立合并。
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct Attributions {
    pub project: Attribution,
    pub application: Attribution,
    pub tool: Attribution,
}

/// 调用端给出的三个原始值（未校验）。
#[derive(Debug, Clone, Copy, Default)]
pub struct RequestAttributionInput<'a> {
    pub project: Option<&'a str>,
    pub application: Option<&'a str>,
    pub tool: Option<&'a str>,
}

/// 合并三个字段。返回归属与丢弃计数。
pub fn merge_attributions(
    request: RequestAttributionInput<'_>,
    key: &crate::identity::VirtualKey,
) -> (Attributions, AttributionDiscards) {
    let mut discards = AttributionDiscards::default();
    let attributions = Attributions {
        project: merge_attribution(
            request.project,
            key.default_project_ref.as_deref(),
            &mut discards,
        ),
        application: merge_attribution(
            request.application,
            key.default_application_ref.as_deref(),
            &mut discards,
        ),
        tool: merge_attribution(request.tool, key.default_tool_ref.as_deref(), &mut discards),
    };
    (attributions, discards)
}

// ─── 用量状态 ────────────────────────────────────────────────────────────────

/// 用量是否采集到。`NotCaptured` 时三个 token 字段都为 `None`，不能写成 0。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum UsageState {
    Captured,
    NotCaptured,
}

impl UsageState {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Captured => "captured",
            Self::NotCaptured => "not_captured",
        }
    }
}

/// 一次请求的上报用量。真实 0 值写 `Some(0)`，未采集写 `None`。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct TokenUsage {
    pub tokens_in: Option<u64>,
    pub tokens_out: Option<u64>,
    pub cached_tokens: Option<u64>,
}

impl TokenUsage {
    /// 三个字段都有值才算采集到；部分采集按未采集处理（设计口径）。
    pub fn state(&self) -> UsageState {
        if self.tokens_in.is_some() && self.tokens_out.is_some() {
            UsageState::Captured
        } else {
            UsageState::NotCaptured
        }
    }

    /// 落成事件字段前的归一化：未采集时强制三个字段为 `None`。
    pub fn normalized(self) -> Self {
        match self.state() {
            UsageState::Captured => self,
            UsageState::NotCaptured => Self::default(),
        }
    }
}

/// #352：一次 MCP 工具调用明细（不存地址、令牌、参数与结果正文）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct McpToolCallRecord {
    pub call_index: u32,
    pub round: u32,
    pub server_name: String,
    pub tool_name: String,
    /// `ok` 或稳定错误类别码。
    pub outcome: String,
    pub duration_ms: u64,
}

// ─── UsageFact ───────────────────────────────────────────────────────────────

/// 一次客户端逻辑调用最终落的一条用量事实。
///
/// 与 `CallRecord` 不同：这里的 tenant / key / Subject / Organization 永远必填。
/// 构造入口只接受完整 `ResolvedKey`，身份不完整的请求**类型上**构造不出来。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UsageFact {
    // ---- 强制身份（全部来自后端解析，调用端不能提供）----
    /// RFC 3339 UTC；请求被接受的时间。
    pub ts: String,
    pub request_id: String,
    pub tenant_id: String,
    pub virtual_key_id: String,
    pub subject_kind: SubjectKind,
    pub subject_id: String,
    pub org_id: String,
    pub org_kind: OrgKind,
    /// keys v7 新归属维度（S3）：团队 / 用户 / Agent / 客户。旧模型下 user/agent 取 subject，其余可为空。
    pub user_id: Option<String>,
    pub team_id: Option<String>,
    pub agent_id: Option<String>,
    /// #280：密钥归属类别（五类固定值）。
    pub key_type: KeyType,
    /// #280：密钥默认归属项目（合法值）；请求声明覆盖有效项目时仍保留。
    pub key_project_id: Option<String>,

    // ---- 可选归属 ----
    pub attributions: Attributions,

    // ---- 用量 ----
    /// 实际服务接入点 base_url 的主机名；没有 Served attempt 时为 `None`。
    pub provider: Option<String>,
    /// 命中的接入点 id；走单上游兜底时为 `None`。
    pub endpoint_id: Option<String>,
    /// 优先取实际服务模型；没有时取请求模型。取不到则不构造事件（见 `CallRecord::finish`）。
    pub model: String,
    pub usage: TokenUsage,
    pub usage_state: UsageState,

    // ---- 时延与结果 ----
    pub latency_ms: u64,
    pub ttft_ms: Option<u64>,
    pub status_code: u16,
    /// 本次请求实际向上游发出的尝试次数（首次 + send 内部重试 + 故障转移逐候选累计；
    /// 熔断跳过与未发送即拒绝计 0）。
    pub upstream_attempts: u64,
    /// 本次请求作为半开探测的归一结果；非探测为 `None`。
    pub circuit_probe: Option<CircuitProbe>,

    // ---- #352 MCP 桥接计数与明细（非桥接为 None / 空）----
    pub mcp_tool_calls: Option<u64>,
    pub mcp_rounds: Option<u64>,
    pub mcp_tool_calls_detail: Vec<McpToolCallRecord>,
}

/// 一次请求作为半开探测的结果。固定枚举，落库与输出转固定字符串。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CircuitProbe {
    /// 探测成功并使线路恢复（半开 → 关闭）。
    Recovered,
    /// 探测成功但线路未恢复（未达半开成功次数，或并发探测已改变线路状态）。
    Unrecovered,
    /// 探测失败，线路回到熔断（半开 → 打开）。
    Reopened,
}

impl CircuitProbe {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Recovered => "recovered",
            Self::Unrecovered => "unrecovered",
            Self::Reopened => "reopened",
        }
    }

    /// 同一请求因故障转移出现多次探测时的归并优先级：reopened > recovered > unrecovered。
    pub fn merge(self, other: Self) -> Self {
        match (self, other) {
            (Self::Reopened, _) | (_, Self::Reopened) => Self::Reopened,
            (Self::Recovered, _) | (_, Self::Recovered) => Self::Recovered,
            _ => Self::Unrecovered,
        }
    }
}

// ─── CallRecord ──────────────────────────────────────────────────────────────

/// 一次上游尝试的小票。每次 attempt 不单独生成 UsageFact。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AttemptRecord {
    /// 从 0 开始的尝试序号。
    pub index: u32,
    /// 该次尝试的结局类别（`served` / `connect` / `timeout` / ...）。
    pub outcome: String,
}

/// 一次调用的档案袋，全程往里塞东西。
///
/// `Option` 表示「请求仍在处理中、尚未解析或尚未完成」，不表示 UsageFact 可以缺身份。
#[derive(Debug, Clone)]
pub struct CallRecord {
    pub ts: String,
    pub request_id: String,
    pub resolved: ResolvedKey,
    pub attributions: Attributions,
    pub attempts: Vec<AttemptRecord>,
    /// 实际服务接入点 base_url 的主机名（由选路结果回填）；没有 Served attempt 时不写入事件。
    pub upstream_host: Option<String>,
    /// 是否有任何一次 attempt 拿到了上游响应头。
    pub served: bool,
    pub requested_model: Option<String>,
    pub served_model: Option<String>,
    /// 命中的接入点 id（由 `router` 回填）。
    pub endpoint_id: Option<String>,
    /// 本次请求实际向上游发出的尝试总数（由 `router` 回填）。
    pub upstream_attempts: u64,
    /// 本次请求作为半开探测的归一结果（由 `router` 回填）。
    pub circuit_probe: Option<CircuitProbe>,
    pub usage: TokenUsage,
    pub attribution_discards: AttributionDiscards,
    /// #352：桥接请求的两列计数与调用明细；非桥接恒为 None / 空。
    pub mcp_tool_calls: Option<u64>,
    pub mcp_rounds: Option<u64>,
    pub mcp_tool_calls_detail: Vec<McpToolCallRecord>,
}

/// `finish` 的结果：要么一条事件，要么一个「为什么不落」的原因。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Finish {
    Fact(Box<UsageFact>),
    /// 模型取不到——不编造，只计数。
    MissingModel,
}

impl CallRecord {
    pub fn new(
        ts: String,
        request_id: String,
        resolved: ResolvedKey,
        attributions: Attributions,
        attribution_discards: AttributionDiscards,
    ) -> Self {
        Self {
            ts,
            request_id,
            resolved,
            attributions,
            attempts: Vec::new(),
            upstream_host: None,
            served: false,
            requested_model: None,
            served_model: None,
            endpoint_id: None,
            upstream_attempts: 0,
            circuit_probe: None,
            usage: TokenUsage::default(),
            attribution_discards,
            mcp_tool_calls: None,
            mcp_rounds: None,
            mcp_tool_calls_detail: Vec::new(),
        }
    }

    /// 收尾：构造唯一一条 UsageFact。模型取不到时返回 `MissingModel`。
    pub fn finish(self, latency_ms: u64, ttft_ms: Option<u64>, status_code: u16) -> Finish {
        let model = self
            .served_model
            .clone()
            .or_else(|| self.requested_model.clone());
        let Some(model) = model.filter(|m| !m.trim().is_empty()) else {
            return Finish::MissingModel;
        };
        let usage = self.usage.normalized();
        let usage_state = usage.state();
        Finish::Fact(Box::new(UsageFact {
            ts: self.ts,
            request_id: self.request_id,
            tenant_id: self.resolved.key.tenant.clone(),
            virtual_key_id: self.resolved.key.id.clone(),
            subject_kind: self.resolved.subject.subject_type,
            subject_id: self.resolved.subject.id.clone(),
            org_id: self.resolved.organization.id.clone(),
            org_kind: self.resolved.organization.org_type,
            user_id: self.resolved.user_ref.clone(),
            team_id: self.resolved.team_ref.clone(),
            agent_id: self.resolved.agent_ref.clone(),
            key_type: self.resolved.key_type,
            key_project_id: self
                .resolved
                .key
                .default_project_ref
                .as_deref()
                .and_then(valid_value),
            attributions: self.attributions,
            provider: if self.served {
                self.upstream_host.clone()
            } else {
                None
            },
            endpoint_id: self.endpoint_id,
            model,
            usage,
            usage_state,
            latency_ms,
            ttft_ms,
            status_code,
            upstream_attempts: self.upstream_attempts,
            circuit_probe: self.circuit_probe,
            mcp_tool_calls: self.mcp_tool_calls,
            mcp_rounds: self.mcp_rounds,
            mcp_tool_calls_detail: self.mcp_tool_calls_detail,
        }))
    }
}

#[cfg(test)]
mod tests;
