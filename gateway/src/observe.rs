//! 观测横切面（旁路，原则 10）：日志初始化、`/healthz`、启动日志、请求观测记录。
//!
//! 不使用 `tower_http::trace::TraceLayer`——它会记录请求行与 query，违反 FR-007。
//!
//! 不变量（FR-007 / 原则 21）：`RequestObservation` **类型上**没有 query / headers / body /
//! token 字段；`startup_summary` 的参数里没有密钥，所以它不可能打印出密钥。

use std::net::SocketAddr;

use axum::{
    http::{header, StatusCode},
    response::IntoResponse,
};

use crate::config::{ClientProfile, Config};

/// 结果类别（原则 19：枚举数据，不是字符串）。`Debug` 输出 PascalCase，与 data-model 一致。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Outcome {
    /// 响应完整送达客户端。网关自身拒绝（401 / 413 / 415）也归这里——请求确实结束了。
    Completed,
    /// 客户端在流中途断连。
    ClientDisconnected,
    /// 上游侧故障：连不上、body 读取失败、流中途出错。
    UpstreamError,
}

/// 一次调用一条记录（原则 18）。8 个字段，类型固定，仅存在于日志。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RequestObservation {
    /// 与 `x-request-id` 响应头同值，便于和客户端 debug 日志关联。
    pub request_id: String,
    /// **仅路径**，不含 query（来源 `req.uri().path()`）。
    pub path: String,
    /// 上游响应是否为 SSE。
    pub stream: bool,
    /// 上游状态码；网关自身拒绝时为网关自己返回的状态码（401 / 413 / 415 / 502）。
    pub status: u16,
    /// 发出请求 → 收到上游响应头。网关自身拒绝时为 `None`（不是 0——0 会被读成「上游 0ms」）。
    pub upstream_ms: Option<u64>,
    /// 收到请求 → 响应结束或中断。
    pub total_ms: u64,
    /// 仅流式有意义；非流式恒为 `None`。
    pub first_byte_ms: Option<u64>,
    pub outcome: Outcome,
}

/// 网关自身拒绝（401 / 413 / 415 / 502）时的记录。
///
/// `total_ms` 必须传真实耗时：WP05 prompt 的 4 参签名会把它恒成 0，那是假数据，所以这里多一个参数。
pub fn gateway_rejection(
    request_id: &str,
    path: &str,
    status: u16,
    outcome: Outcome,
    total_ms: u64,
) -> RequestObservation {
    RequestObservation {
        request_id: request_id.to_string(),
        path: path.to_string(),
        stream: false,
        status,
        upstream_ms: None,
        total_ms,
        first_byte_ms: None,
        outcome,
    }
}

/// request_id：UUID v4。同一值既进日志也进 `x-request-id` 响应头。
pub fn new_request_id() -> String {
    uuid::Uuid::new_v4().to_string()
}

/// 结构化输出一条记录。只传字段，不传 `%req` / `?headers` / `?resp`。
pub fn emit(obs: &RequestObservation) {
    tracing::info!(
        request_id = %obs.request_id,
        path = %obs.path,
        stream = obs.stream,
        status = obs.status,
        upstream_ms = ?obs.upstream_ms,
        total_ms = obs.total_ms,
        first_byte_ms = ?obs.first_byte_ms,
        outcome = ?obs.outcome,
        "request"
    );
}

/// 主题1：身份失败事件。只含 request_id 与原因类别——不含 key 明文、哈希或库路径。
///
/// 与 `RequestObservation` 分开：这是旁路诊断事件，不改变成功路径的八个字段。
pub fn emit_identity_failure(request_id: &str, reason: &str) {
    tracing::warn!(request_id = %request_id, reason = %reason, "identity rejected");
}

/// 初始化 JSON 结构化日志；`RUST_LOG` 未设置或非法时默认 `info`。输出到 stdout（容器日志采集惯例）。
pub fn init() {
    tracing_subscriber::fmt()
        .json()
        .with_target(false)
        .with_current_span(false)
        .with_span_list(false)
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env().unwrap_or_else(|_| "info".into()),
        )
        .init();
}

/// 存活探针：恒 200，不访问上游、不读 state。
///
/// `cache-control: no-store` 防反代缓存；**不加** `x-request-id`——健康检查不是业务请求，
/// 不产生 `RequestObservation`。
pub async fn healthz() -> impl IntoResponse {
    (
        StatusCode::OK,
        [
            (header::CONTENT_TYPE, "text/plain"),
            (header::CACHE_CONTROL, "no-store"),
        ],
        "ok",
    )
}

/// 启动摘要。**参数里没有密钥**——类型上不可能泄露（原则 21）。
pub fn startup_summary(
    listen: &SocketAddr,
    upstream_host: &str,
    upstream_endpoint: &str,
    max_request_body: usize,
    profile: ClientProfile,
) -> String {
    format!(
        "listen={listen} upstream_host={upstream_host} upstream_endpoint={upstream_endpoint} GATEWAY_TOKEN=set DEEPSEEK_API_KEY=set edge.max_request_body={max_request_body} client_profile={profile:?}"
    )
}

/// 启动日志：只打变量名与 `set`，不打值。调用点由 WP01 T005 在 `main.rs` 预留，本 WP 只填函数体。
pub fn log_startup(cfg: &Config) {
    let host = cfg.upstream_base_url.host_str().unwrap_or("");
    let line = startup_summary(
        &cfg.listen_addr,
        host,
        &cfg.upstream_endpoint,
        cfg.edge.max_request_body,
        cfg.client_profile,
    );
    tracing::info!(startup = %line, "startup");
}

#[cfg(test)]
mod tests {
    use super::*;

    fn obs() -> RequestObservation {
        RequestObservation {
            request_id: "req-abc".to_string(),
            path: "/v1/messages".to_string(),
            stream: true,
            status: 200,
            upstream_ms: Some(12),
            total_ms: 34,
            first_byte_ms: Some(15),
            outcome: Outcome::Completed,
        }
    }

    /// T023 不变量：Debug 输出里没有 query / headers / body / 凭证字段。
    #[test]
    fn observation_debug_has_no_query_headers_or_body() {
        let s = format!("{:?}", obs());
        assert!(s.contains("request_id"));
        assert!(s.contains("Completed"));
        assert!(!s.contains('?'), "query 分隔符不得出现: {s}");
        assert!(!s.contains("authorization"));
        assert!(!s.contains("x-api-key"));
        assert!(!s.contains("body"));
    }

    /// 网关自身拒绝：没发上游，所以 upstream_ms / first_byte_ms 都是 None。
    #[test]
    fn gateway_rejection_reports_no_upstream_time() {
        let o = gateway_rejection("req-1", "/v1/messages", 401, Outcome::Completed, 3);
        assert_eq!(o.status, 401);
        assert_eq!(o.upstream_ms, None);
        assert_eq!(o.first_byte_ms, None);
        assert_eq!(o.total_ms, 3);
        assert!(!o.stream);
    }

    /// T024：启动摘要只出现变量名与 set，不出现任何密钥形状。
    #[test]
    fn startup_summary_names_variables_not_values() {
        let addr: SocketAddr = "127.0.0.1:8080".parse().unwrap();
        let s = startup_summary(
            &addr,
            "api.deepseek.com",
            "https://api.deepseek.com/anthropic/v1/messages",
            64 << 20,
            ClientProfile::NoRedirect,
        );
        assert!(s.contains("GATEWAY_TOKEN=set"));
        assert!(s.contains("DEEPSEEK_API_KEY=set"));
        assert!(s.contains("listen=127.0.0.1:8080"));
        assert!(s.contains("api.deepseek.com"));
        assert!(s.contains("NoRedirect"));
        assert!(s.contains("67108864"));
        assert!(!s.contains("sk-"));
    }
}
