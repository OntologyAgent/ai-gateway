//! V1.2 请求路径治理：模型可见性（M3.3 / M4.7）、配额与限流（M4.5 / M6）、
//! 被拒请求记录（M9.3）与治理层共享的辅助函数。
//!
//! 边界：只回答「放不放行」并维护内存计数；不做协议解析、不碰上游。
//! 配额是成本控制不是安全边界：默认软限只计数不拦截；硬限才返回 429，失败一律放行（fail-open）。

use std::collections::HashMap;
use std::sync::{Arc, Mutex};

use crate::app::{AppState, UsageContext};
use crate::registry::QuotaPolicy;

/// 密钥可用模型（M4.7）：原始列值是 JSON 数组文本（兼容逗号分隔）；空 / 缺失 = 不限。
pub fn key_allows_model(raw: Option<&str>, model: &str) -> bool {
    let Some(raw) = raw else { return true };
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return true;
    }
    let models: Vec<String> = serde_json::from_str::<Vec<String>>(trimmed).unwrap_or_else(|_| {
        trimmed
            .split(',')
            .map(|item| item.trim().to_string())
            .filter(|item| !item.is_empty())
            .collect()
    });
    if models.is_empty() {
        return true;
    }
    models
        .iter()
        .any(|allowed| allowed == "*" || allowed == model)
}

/// 模型可见性（M3.3 + M4.7）：对外发布矩阵与密钥可用模型都通过才可见。
pub fn model_visible(state: &AppState, usage: Option<&UsageContext>, model: &str) -> bool {
    let Some(usage) = usage else {
        return true;
    };
    let resolved = &usage.record.resolved;
    if !key_allows_model(resolved.key.model_allowlist.as_deref(), model)
        || !key_allows_model(resolved.organization_model_limit.as_deref(), model)
        || !key_allows_model(resolved.team_model_limit.as_deref(), model)
        || !key_allows_model(resolved.project_model_limit.as_deref(), model)
    {
        return false;
    }
    match state.registry_snapshot() {
        Some(registry) => registry.is_model_visible(model, Some(&resolved.organization.id)),
        None => true,
    }
}

// ─── 配额与限流计数（M4.5 / M6）───────────────────────────────────────────────

#[derive(Default, Clone, Copy)]
struct PeriodCounter {
    requests: i64,
    tokens: i64,
}

#[derive(Default, Clone, Copy)]
struct RateCounter {
    requests: i64,
    tokens: i64,
}

#[derive(Default)]
struct Counters {
    periods: HashMap<String, PeriodCounter>,
    rates: HashMap<String, RateCounter>,
    concurrency: HashMap<String, i64>,
    /// 管理面同步的金额消耗（scope_kind:scope_id:period → micros）。
    external_spend: HashMap<String, i64>,
    last_minute: i64,
}

/// 一次请求占用的配额凭据：持有期间保持并发计数，结束时回填令牌数。
pub struct QuotaLease {
    governor: Arc<QuotaGovernor>,
    period_keys: Vec<String>,
    rate_keys: Vec<String>,
    concurrency_keys: Vec<String>,
}

impl QuotaLease {
    /// 请求收尾时回填令牌数（tokens_in + tokens_out）。同一凭据只更新一次。
    pub fn add_tokens(&self, tokens: u64) {
        if tokens == 0 {
            return;
        }
        self.governor.add_tokens(self, tokens);
    }
}

impl Drop for QuotaLease {
    fn drop(&mut self) {
        let mut inner = self
            .governor
            .inner
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        for key in &self.concurrency_keys {
            if let Some(value) = inner.concurrency.get_mut(key) {
                *value = (*value - 1).max(0);
            }
        }
    }
}

/// 拒绝原因：周期配额 / 速率限制。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum QuotaReject {
    QuotaExceeded,
    RateLimited,
}

impl QuotaReject {
    pub fn reason(self) -> &'static str {
        match self {
            Self::QuotaExceeded => "quota_exceeded",
            Self::RateLimited => "rate_limited",
        }
    }

    pub fn message(self) -> &'static str {
        match self {
            Self::QuotaExceeded => "quota exceeded",
            Self::RateLimited => "rate limit exceeded",
        }
    }
}

#[derive(Default)]
pub struct QuotaGovernor {
    inner: Mutex<Counters>,
}

fn period_bucket<'a>(period: &str, day: &'a str, month: &'a str) -> &'a str {
    match period {
        "day" => day,
        "month" => month,
        _ => "total",
    }
}

/// 一次请求命中的配额层级（org / team / user / team_member / project / key / agent）。
pub struct QuotaScopes<'a> {
    pub org_id: &'a str,
    pub team_id: Option<&'a str>,
    pub user_id: Option<&'a str>,
    pub owner_project_id: Option<&'a str>,
    pub attr_project_id: Option<&'a str>,
    pub key_id: &'a str,
    pub agent_id: Option<&'a str>,
}

/// 实时读取组织层 / 密钥层 / 团队成员层配额策略；读库失败或缺配额表按失败放行跳过该层，并记错误类别日志
/// （不含配额值、密钥、口令等敏感信息）。
async fn read_realtime_quota(
    pool: Option<&sqlx::SqlitePool>,
    scope_kind: &str,
    scope_id: &str,
) -> Option<QuotaPolicy> {
    let pool = pool?;
    match crate::registry::load_quota_for(pool, scope_kind, scope_id).await {
        Ok(policy) => policy,
        Err(_) => {
            tracing::warn!(
                scope_kind,
                reason = "quota_policy_read_failed",
                "quota realtime read failed; skip layer"
            );
            None
        }
    }
}

impl QuotaGovernor {
    pub fn new() -> Self {
        Self::default()
    }

    /// 检查并占用配额。所有层级（组织 / 团队 / 用户 / 团队成员 / 项目 / 密钥 / Agent）都在这里判定，
    /// 任一层硬限触发即拒绝。同一项目 id 只计一次（所有权项目与归属标签可能是同一个）。
    ///
    /// #140/#485 共享配额契约：组织层、密钥层与团队成员预算按请求实时读取登记库（`pool`），
    /// 读取失败或缺配额表时按既有「配额是成本控制、失败放行」口径跳过该层并留可观测日志；
    /// 其他作用域仍读快照。
    pub async fn check_and_acquire(
        self: &Arc<Self>,
        registry: &crate::registry::Registry,
        pool: Option<&sqlx::SqlitePool>,
        scopes: &QuotaScopes<'_>,
    ) -> Result<QuotaLease, QuotaReject> {
        let org_policy = read_realtime_quota(pool, "org", scopes.org_id).await;
        let key_policy = read_realtime_quota(pool, "key", scopes.key_id).await;
        let member_policy = match (scopes.team_id, scopes.user_id) {
            (Some(team_id), Some(user_id)) => {
                let member_id = format!("{team_id}:{user_id}");
                read_realtime_quota(pool, "team_member", &member_id).await
            }
            _ => None,
        };
        let mut policies: Vec<QuotaPolicy> = Vec::new();
        let mut push = |policy: Option<&QuotaPolicy>| {
            if let Some(policy) = policy {
                policies.push(policy.clone());
            }
        };
        push(org_policy.as_ref());
        if let Some(team_id) = scopes.team_id {
            push(registry.quota("team", team_id));
        }
        if let Some(user_id) = scopes.user_id {
            push(registry.quota("user", user_id));
        }
        push(member_policy.as_ref());
        let mut seen_projects: Vec<&str> = Vec::new();
        for project_id in [scopes.owner_project_id, scopes.attr_project_id]
            .into_iter()
            .flatten()
        {
            if !seen_projects.contains(&project_id) {
                seen_projects.push(project_id);
                push(registry.quota("project", project_id));
            }
        }
        push(key_policy.as_ref());
        if let Some(agent_id) = scopes.agent_id {
            push(registry.quota("agent", agent_id));
        }
        if policies.is_empty() {
            return Ok(QuotaLease {
                governor: Arc::clone(self),
                period_keys: Vec::new(),
                rate_keys: Vec::new(),
                concurrency_keys: Vec::new(),
            });
        }
        let now = crate::time::rfc3339_now();
        let day = now.get(..10).unwrap_or("").to_string();
        let month = now.get(..7).unwrap_or("").to_string();
        let minute = crate::time::unix_now() / 60;
        let mut inner = self
            .inner
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if inner.last_minute != minute {
            let current_minute = minute;
            inner.rates.retain(|key, _| {
                key.rsplit(':')
                    .next()
                    .and_then(|value| value.parse::<i64>().ok())
                    .is_some_and(|value| value >= current_minute)
            });
            inner.last_minute = minute;
        }
        let mut period_keys: Vec<String> = Vec::new();
        let mut rate_keys: Vec<String> = Vec::new();
        let mut concurrency_keys: Vec<String> = Vec::new();
        // 两阶段：先只判定（不改计数），全部通过后再一起占用，避免被拒请求把计数抬高。
        let mut reservations: Vec<(String, String, String, String)> = Vec::new();
        for policy in &policies {
            let hard = policy.limit_mode == "hard" && policy.overage_action == "reject";
            let bucket = period_bucket(&policy.period, &day, &month);
            let period_key = format!(
                "{}:{}:{}:{}",
                policy.scope_kind, policy.scope_id, policy.period, bucket
            );
            let rate_key = format!("{}:{}:{}", policy.scope_kind, policy.scope_id, minute);
            let gauge_key = format!("{}:{}", policy.scope_kind, policy.scope_id);
            let current_period = inner.periods.get(&period_key).copied().unwrap_or_default();
            let current_rate = inner.rates.get(&rate_key).copied().unwrap_or_default();
            let spend_key = format!(
                "{}:{}:{}",
                policy.scope_kind, policy.scope_id, policy.period
            );
            let spent = inner.external_spend.get(&spend_key).copied().unwrap_or(0);
            let gauge = inner.concurrency.get(&gauge_key).copied().unwrap_or(0);
            if hard {
                if let Some(limit) = policy.max_requests {
                    if limit == 0 || (limit > 0 && current_period.requests >= limit) {
                        return Err(QuotaReject::QuotaExceeded);
                    }
                }
                if let Some(limit) = policy.max_tokens {
                    if limit == 0 || (limit > 0 && current_period.tokens >= limit) {
                        return Err(QuotaReject::QuotaExceeded);
                    }
                }
                if let Some(limit) = policy.max_amount_micros {
                    if limit == 0 || (limit > 0 && spent >= limit) {
                        return Err(QuotaReject::QuotaExceeded);
                    }
                }
                if let Some(limit) = policy.rpm {
                    if limit == 0 || (limit > 0 && current_rate.requests >= limit) {
                        return Err(QuotaReject::RateLimited);
                    }
                }
                if let Some(limit) = policy.tpm {
                    if limit == 0 || (limit > 0 && current_rate.tokens >= limit) {
                        return Err(QuotaReject::RateLimited);
                    }
                }
                if let Some(limit) = policy.concurrency {
                    if limit == 0 || (limit > 0 && gauge >= limit) {
                        return Err(QuotaReject::RateLimited);
                    }
                }
            }
            reservations.push((
                period_key,
                rate_key,
                gauge_key,
                policy
                    .concurrency
                    .map(|_| policy.scope_id.clone())
                    .unwrap_or_default(),
            ));
        }
        for (period_key, rate_key, gauge_key, has_concurrency) in reservations {
            inner
                .periods
                .entry(period_key.clone())
                .or_default()
                .requests += 1;
            inner.rates.entry(rate_key.clone()).or_default().requests += 1;
            period_keys.push(period_key);
            rate_keys.push(rate_key);
            if !has_concurrency.is_empty() {
                *inner.concurrency.entry(gauge_key.clone()).or_insert(0) += 1;
                concurrency_keys.push(gauge_key);
            }
        }
        Ok(QuotaLease {
            governor: Arc::clone(self),
            period_keys,
            rate_keys,
            concurrency_keys,
        })
    }

    fn add_tokens(&self, lease: &QuotaLease, tokens: u64) {
        let mut inner = self
            .inner
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let tokens = tokens.min(i64::MAX as u64) as i64;
        for key in &lease.period_keys {
            inner.periods.entry(key.clone()).or_default().tokens += tokens;
        }
        for key in &lease.rate_keys {
            inner.rates.entry(key.clone()).or_default().tokens += tokens;
        }
    }

    /// 管理面同步的金额消耗：key 为 scope_kind:scope_id:period，值为当前周期累计 micros。
    pub fn sync_spend(&self, entries: &[(String, i64)]) {
        let mut inner = self
            .inner
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        for (key, value) in entries {
            inner.external_spend.insert(key.clone(), *value);
        }
    }
}

/// 内存里的只读快照（给 /admin/quota-usage 看，不创建任何策略）。
pub fn quota_usage_snapshot(governor: &QuotaGovernor) -> serde_json::Value {
    let inner = governor
        .inner
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    let periods: serde_json::Map<String, serde_json::Value> = inner
        .periods
        .iter()
        .map(|(key, counter)| {
            (
                key.clone(),
                serde_json::json!({"requests": counter.requests, "tokens": counter.tokens}),
            )
        })
        .collect();
    let concurrency: serde_json::Map<String, serde_json::Value> = inner
        .concurrency
        .iter()
        .map(|(key, value)| (key.clone(), serde_json::json!(value)))
        .collect();
    serde_json::json!({"periods": periods, "concurrency": concurrency})
}

/// 从请求扩展里取对端地址（服务端用 ConnectInfo 注入；单元直调时为 None）。
pub fn peer_ip(req: &axum::extract::Request) -> Option<String> {
    req.extensions()
        .get::<axum::extract::ConnectInfo<std::net::SocketAddr>>()
        .map(|info| info.0.ip().to_string())
}

/// 从 Authorization 头提取脱敏前缀：只保留 agw- 开头的前 14 个字符，永不落原文。
pub fn masked_bearer_prefix(req: &axum::extract::Request) -> Option<String> {
    let raw = req
        .headers()
        .get(axum::http::header::AUTHORIZATION)?
        .to_str()
        .ok()?;
    let token = raw
        .strip_prefix("Bearer ")
        .or_else(|| raw.strip_prefix("bearer "))?;
    if !token.starts_with("agw-") {
        return None;
    }
    let short: String = token.chars().take(14).collect();
    Some(format!("{short}…"))
}

/// 客户端标识（仅取 User-Agent 的短描述，去控制字符、限长）。
pub fn client_id(req: &axum::extract::Request) -> Option<String> {
    let raw = req
        .headers()
        .get(axum::http::header::USER_AGENT)?
        .to_str()
        .ok()?;
    let cleaned: String = raw.chars().filter(|c| !c.is_control()).take(120).collect();
    if cleaned.trim().is_empty() {
        None
    } else {
        Some(cleaned)
    }
}

/// 写一条被拒记录（401 / 413 / 415 / 429）。落库失败只告警，不影响响应。
#[allow(clippy::too_many_arguments)]
pub async fn record_rejection(
    state: &AppState,
    request_id: &str,
    path: &str,
    status_code: u16,
    reason: &str,
    source_ip: Option<&str>,
    client_id: Option<&str>,
    key_prefix: Option<&str>,
    organization_id: Option<&str>,
    detail: Option<&str>,
) {
    let ts = crate::time::rfc3339_now();
    if let Some(sink) = state.rejected.as_ref() {
        sink.record(&crate::usage::sink::RejectedEntry {
            ts: &ts,
            request_id,
            path,
            status_code,
            reason,
            key_prefix,
            source_ip,
            client_id,
            detail,
            organization_id,
        })
        .await;
    }
    tracing::warn!(
        request_id = %request_id,
        path = %path,
        status = status_code,
        reason = %reason,
        source_ip = ?source_ip,
        "request_rejected"
    );
}

/// Anthropic 形状的错误响应（直通链路 404 模型不可见 / 429 配额超限）。
pub fn anthropic_error(
    request_id: &str,
    status: u16,
    error_type: &str,
    message: &str,
) -> axum::response::Response {
    use axum::response::IntoResponse;
    let body =
        serde_json::json!({"type": "error", "error": {"type": error_type, "message": message}})
            .to_string();
    let resp = (
        axum::http::StatusCode::from_u16(status).unwrap_or(axum::http::StatusCode::BAD_GATEWAY),
        [(axum::http::header::CONTENT_TYPE, "application/json")],
        body,
    )
        .into_response();
    crate::auth::with_request_id(resp, request_id)
}

/// 请求体读取错误的稳定原因与明细（供被拒记录 413 / 415 使用）。
pub fn body_error_reason(error: &crate::body_limit::BodyError) -> (&'static str, String) {
    use crate::body_limit::BodyError;
    match error {
        BodyError::TooLarge { limit } => ("body_too_large", format!("limit={limit}")),
        BodyError::UnsupportedEncoding(encoding) => {
            ("unsupported_encoding", format!("encoding={encoding}"))
        }
        BodyError::DecompressionRatio { ratio } => {
            ("decompression_ratio", format!("ratio={ratio}"))
        }
        BodyError::Io(kind) => ("body_read_failed", format!("io={kind:?}")),
    }
}

/// 由配额检查结果构造请求级凭据并挂到用量上下文上（仅静态模式无上下文）。
pub fn attach_lease(usage: &mut Option<UsageContext>, lease: Option<QuotaLease>) {
    if let (Some(usage), Some(lease)) = (usage.as_mut(), lease) {
        usage.quota = Some(Arc::new(lease));
    }
}
