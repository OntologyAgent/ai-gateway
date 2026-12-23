//! 上游余额与额度查询（M2.6）。
//!
//! WP02 接入管理接口；本模块提供模板解析、固定 URL 出站、稳定错误码、TTL 缓存与并发合并。

pub mod parsers;

use std::collections::HashMap;
use std::sync::Arc;
use std::time::{Duration, Instant};

use futures_util::StreamExt;
use reqwest::header::{HeaderMap, HeaderName, HeaderValue};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use tokio::sync::Semaphore;

use crate::presets::{Preset, PresetBalance};
use crate::secret::SecretString;

use parsers::ParseOutput;

/// 缓存 TTL：30 秒。
pub const CACHE_TTL: Duration = Duration::from_secs(30);
/// 缓存最多保留 256 条。
pub const CACHE_MAX_ENTRIES: usize = 256;
/// 全局并发出站上限。
pub const MAX_CONCURRENT_UPSTREAMS: usize = 8;

/// 统一结果信封（设计 §3.2）。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct BalanceEnvelope {
    pub provider_id: String,
    pub preset_id: Option<String>,
    pub ok: bool,
    pub status: String,
    pub adapter: Option<String>,
    pub parser_version: Option<u32>,
    pub experimental: bool,
    pub fetched_at: Option<String>,
    pub cached: bool,
    pub balance: BalanceSection,
    pub quota: QuotaSection,
    pub reason: Option<String>,
    pub error: Option<String>,
    pub upstream_status: Option<u16>,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct BalanceSection {
    pub items: Vec<parsers::BalanceItem>,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct QuotaSection {
    pub pools: Vec<parsers::QuotaPool>,
}

/// 稳定错误：HTTP 状态 + 稳定码 + 可选上游状态；序列化只含 `error` / `status`，
/// 不带上游 URL、原始正文或凭证。
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct BalanceError {
    #[serde(skip)]
    pub http_status: u16,
    #[serde(rename = "error")]
    pub code: &'static str,
    #[serde(rename = "status", skip_serializing_if = "Option::is_none")]
    pub upstream_status: Option<u16>,
}

impl BalanceError {
    fn new(http_status: u16, code: &'static str, upstream_status: Option<u16>) -> Self {
        Self {
            http_status,
            code,
            upstream_status,
        }
    }
}

impl std::fmt::Display for BalanceError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.code)
    }
}

impl std::error::Error for BalanceError {}

/// 一次余额查询的输入：接入方、模板键、已解析凭证与凭证指纹。
///
/// 凭证由调用方（管理接口）从登记库读出；本模块只使用，不打印、不缓存。
#[derive(Debug, Clone, Copy)]
pub struct ProviderBalanceQuery<'a> {
    pub provider_id: &'a str,
    pub preset_id: Option<&'a str>,
    pub credential: Option<&'a SecretString>,
    pub credential_fingerprint: Option<&'a str>,
    pub refresh: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
struct CacheKey {
    provider_id: String,
    preset_id: String,
    adapter: String,
    parser_version: u32,
    url: String,
    credential_fingerprint: String,
}

struct CacheEntry {
    envelope: BalanceEnvelope,
    stored_at: Instant,
}

/// 余额查询服务：进程内缓存、按接入方串行化、全局并发上限。
pub struct BalanceService {
    client: reqwest::Client,
    ttl: Duration,
    cache: std::sync::Mutex<HashMap<CacheKey, CacheEntry>>,
    provider_locks: std::sync::Mutex<HashMap<String, Arc<tokio::sync::Mutex<()>>>>,
    concurrency: Semaphore,
}

impl BalanceService {
    /// 用给定的 `NoRedirect` 出站客户端构造（TTL 30 秒）。
    pub fn new(client: reqwest::Client) -> Self {
        Self::with_ttl(client, CACHE_TTL)
    }

    fn with_ttl(client: reqwest::Client, ttl: Duration) -> Self {
        Self {
            client,
            ttl,
            cache: std::sync::Mutex::new(HashMap::new()),
            provider_locks: std::sync::Mutex::new(HashMap::new()),
            concurrency: Semaphore::new(MAX_CONCURRENT_UPSTREAMS),
        }
    }

    /// 按接入方模板查询余额 / 额度；不支持的情况返回 200 信封（`status=unsupported`）。
    pub async fn query_provider_balance(
        &self,
        query: ProviderBalanceQuery<'_>,
    ) -> Result<BalanceEnvelope, BalanceError> {
        let presets =
            crate::presets::all().map_err(|_| BalanceError::new(500, "presets_invalid", None))?;
        match resolve_template(presets, query.preset_id) {
            ResolvedTemplate::Unsupported {
                preset_id, reason, ..
            } => Ok(unsupported_envelope(
                query.provider_id,
                preset_id,
                &reason,
                false,
            )),
            ResolvedTemplate::Supported { preset, balance } => {
                if balance.auth.as_deref() != Some("none") && query.credential.is_none() {
                    return Err(credential_unavailable());
                }
                self.query_resolved(
                    query.provider_id,
                    &preset.preset_id,
                    balance,
                    query.credential,
                    query.credential_fingerprint,
                    query.refresh,
                )
                .await
            }
        }
    }

    /// 用已解析的模板声明执行查询（固定 URL / 鉴权 / 固定头 / 超时 / 响应上限）。
    pub async fn query_resolved(
        &self,
        provider_id: &str,
        preset_id: &str,
        template: &PresetBalance,
        credential: Option<&SecretString>,
        credential_fingerprint: Option<&str>,
        refresh: bool,
    ) -> Result<BalanceEnvelope, BalanceError> {
        let adapter = template.adapter.as_deref().ok_or_else(config_invalid)?;
        let parser_version = template.parser_version.unwrap_or(1);
        let url = template.url.as_deref().ok_or_else(config_invalid)?;
        let auth = template.auth.as_deref().unwrap_or("none");
        if auth != "none" && credential.is_none() {
            return Err(credential_unavailable());
        }
        let fingerprint = credential_fingerprint
            .map(str::trim)
            .filter(|value| !value.is_empty())
            .unwrap_or("-");
        let key = CacheKey {
            provider_id: provider_id.to_string(),
            preset_id: preset_id.to_string(),
            adapter: adapter.to_string(),
            parser_version,
            url: url.to_string(),
            credential_fingerprint: fingerprint.to_string(),
        };
        if !refresh {
            if let Some(hit) = self.cache_get(&key) {
                return Ok(hit);
            }
        }
        let lock = self.provider_lock(provider_id);
        let _guard = lock.lock().await;
        if !refresh {
            if let Some(hit) = self.cache_get(&key) {
                return Ok(hit);
            }
        }
        let _permit = self
            .concurrency
            .acquire()
            .await
            .map_err(|_| BalanceError::new(500, "balance_config_invalid", None))?;
        let payload = fetch_payload(&self.client, template, credential).await?;
        let parsed =
            match parsers::parse_balance(adapter, &payload, template.currency_hint.as_deref()) {
                Ok(ParseOutput::Balance(balance)) => balance,
                Ok(ParseOutput::NoActivePlan) => {
                    return Ok(unsupported_envelope(
                        provider_id,
                        Some(preset_id),
                        "no_active_plan",
                        template.experimental,
                    ))
                }
                Err(_) => return Err(BalanceError::new(502, "balance_parse_failed", None)),
            };
        drop(payload);
        let envelope = BalanceEnvelope {
            provider_id: provider_id.to_string(),
            preset_id: Some(preset_id.to_string()),
            ok: true,
            status: "ok".to_string(),
            adapter: Some(adapter.to_string()),
            parser_version: Some(parser_version),
            experimental: template.experimental,
            fetched_at: Some(crate::time::rfc3339_now()),
            cached: false,
            balance: BalanceSection {
                items: parsed.items,
            },
            quota: QuotaSection {
                pools: parsed.pools,
            },
            reason: None,
            error: None,
            upstream_status: None,
        };
        self.cache_put(key, &envelope);
        Ok(envelope)
    }

    fn provider_lock(&self, provider_id: &str) -> Arc<tokio::sync::Mutex<()>> {
        let mut locks = self
            .provider_locks
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        locks
            .entry(provider_id.to_string())
            .or_insert_with(|| Arc::new(tokio::sync::Mutex::new(())))
            .clone()
    }

    fn cache_get(&self, key: &CacheKey) -> Option<BalanceEnvelope> {
        let mut cache = self
            .cache
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let expired = {
            let entry = cache.get(key)?;
            if entry.stored_at.elapsed() >= self.ttl {
                true
            } else {
                let mut envelope = entry.envelope.clone();
                envelope.cached = true;
                return Some(envelope);
            }
        };
        if expired {
            cache.remove(key);
        }
        None
    }

    fn cache_put(&self, key: CacheKey, envelope: &BalanceEnvelope) {
        let now = Instant::now();
        let mut cache = self
            .cache
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        cache.retain(|_, entry| entry.stored_at.elapsed() < self.ttl);
        if !cache.contains_key(&key) && cache.len() >= CACHE_MAX_ENTRIES {
            if let Some(oldest) = cache
                .iter()
                .min_by_key(|(_, entry)| entry.stored_at)
                .map(|(key, _)| key.clone())
            {
                cache.remove(&oldest);
            }
        }
        let mut stored = envelope.clone();
        stored.cached = false;
        cache.insert(
            key,
            CacheEntry {
                envelope: stored,
                stored_at: now,
            },
        );
    }
}

/// 便捷入口：WP02 管理接口直接调用。
pub async fn query_provider_balance(
    service: &BalanceService,
    query: ProviderBalanceQuery<'_>,
) -> Result<BalanceEnvelope, BalanceError> {
    service.query_provider_balance(query).await
}

enum ResolvedTemplate<'a> {
    Supported {
        preset: &'a Preset,
        balance: &'a PresetBalance,
    },
    Unsupported {
        preset_id: Option<&'a str>,
        reason: String,
    },
}

fn resolve_template<'a>(presets: &'a [Preset], preset_id: Option<&'a str>) -> ResolvedTemplate<'a> {
    let Some(raw_id) = preset_id.map(str::trim).filter(|id| !id.is_empty()) else {
        return ResolvedTemplate::Unsupported {
            preset_id,
            reason: "unknown_preset".to_string(),
        };
    };
    let Some(preset) = presets.iter().find(|preset| preset.preset_id == raw_id) else {
        return ResolvedTemplate::Unsupported {
            preset_id: Some(raw_id),
            reason: "unknown_preset".to_string(),
        };
    };
    let Some(balance) = preset.balance.as_ref() else {
        return ResolvedTemplate::Unsupported {
            preset_id: Some(raw_id),
            reason: "no_adapter".to_string(),
        };
    };
    if balance.status == "supported" {
        ResolvedTemplate::Supported { preset, balance }
    } else {
        ResolvedTemplate::Unsupported {
            preset_id: Some(raw_id),
            reason: balance
                .reason
                .clone()
                .unwrap_or_else(|| "no_adapter".to_string()),
        }
    }
}

fn unsupported_envelope(
    provider_id: &str,
    preset_id: Option<&str>,
    reason: &str,
    experimental: bool,
) -> BalanceEnvelope {
    BalanceEnvelope {
        provider_id: provider_id.to_string(),
        preset_id: preset_id.map(str::to_string),
        ok: true,
        status: "unsupported".to_string(),
        adapter: None,
        parser_version: None,
        experimental,
        fetched_at: None,
        cached: false,
        balance: BalanceSection::default(),
        quota: QuotaSection::default(),
        reason: Some(reason.to_string()),
        error: None,
        upstream_status: None,
    }
}

fn credential_unavailable() -> BalanceError {
    BalanceError::new(409, "credential_unavailable", None)
}

fn config_invalid() -> BalanceError {
    BalanceError::new(500, "balance_config_invalid", None)
}

async fn fetch_payload(
    client: &reqwest::Client,
    template: &PresetBalance,
    credential: Option<&SecretString>,
) -> Result<Value, BalanceError> {
    let url = template.url.as_deref().ok_or_else(config_invalid)?;
    let auth = template.auth.as_deref().unwrap_or("none");
    let headers = build_request_headers(template, auth, credential)?;
    let timeout = Duration::from_millis(template.timeout_ms());
    let max_bytes = template.max_response_bytes();
    let request = client.get(url).headers(headers);
    let payload = tokio::time::timeout(timeout, async {
        let response = request.send().await.map_err(map_reqwest_error)?;
        let status = response.status();
        if !status.is_success() {
            return Err(BalanceError::new(
                502,
                "balance_http_error",
                Some(status.as_u16()),
            ));
        }
        if let Some(length) = response
            .headers()
            .get(reqwest::header::CONTENT_LENGTH)
            .and_then(|value| value.to_str().ok())
            .and_then(|value| value.trim().parse::<u64>().ok())
        {
            if length > max_bytes as u64 {
                return Err(BalanceError::new(502, "balance_response_too_large", None));
            }
        }
        let mut body: Vec<u8> = Vec::new();
        let mut stream = response.bytes_stream();
        while let Some(chunk) = stream.next().await {
            let chunk = chunk.map_err(map_reqwest_error)?;
            if body.len().saturating_add(chunk.len()) > max_bytes {
                return Err(BalanceError::new(502, "balance_response_too_large", None));
            }
            body.extend_from_slice(&chunk);
        }
        serde_json::from_slice::<Value>(&body)
            .map_err(|_| BalanceError::new(502, "balance_invalid_json", None))
    })
    .await
    .map_err(|_| BalanceError::new(504, "balance_timeout", None))??;
    Ok(payload)
}

fn map_reqwest_error(error: reqwest::Error) -> BalanceError {
    if error.is_timeout() {
        BalanceError::new(504, "balance_timeout", None)
    } else {
        BalanceError::new(502, "balance_unreachable", None)
    }
}

fn build_request_headers(
    template: &PresetBalance,
    auth: &str,
    credential: Option<&SecretString>,
) -> Result<HeaderMap, BalanceError> {
    let mut headers = HeaderMap::new();
    headers.insert(
        reqwest::header::ACCEPT,
        HeaderValue::from_static("application/json"),
    );
    if let Some(fixed) = &template.headers {
        for (name, value) in fixed {
            let lower = name.to_ascii_lowercase();
            if !crate::presets::ALLOWED_BALANCE_HEADERS.contains(&lower.as_str())
                || value.contains('\r')
                || value.contains('\n')
            {
                continue;
            }
            let Ok(header_name) = HeaderName::from_bytes(lower.as_bytes()) else {
                continue;
            };
            let Ok(header_value) = HeaderValue::from_str(value) else {
                continue;
            };
            headers.insert(header_name, header_value);
        }
    }
    match auth {
        "bearer" => {
            let secret = credential.ok_or_else(credential_unavailable)?;
            let value = format!("Bearer {}", secret.expose());
            let value = HeaderValue::from_str(&value).map_err(|_| credential_unavailable())?;
            headers.insert(reqwest::header::AUTHORIZATION, value);
        }
        "raw_authorization" => {
            let secret = credential.ok_or_else(credential_unavailable)?;
            let value =
                HeaderValue::from_str(secret.expose()).map_err(|_| credential_unavailable())?;
            headers.insert(reqwest::header::AUTHORIZATION, value);
        }
        "x_api_key" => {
            let secret = credential.ok_or_else(credential_unavailable)?;
            let value =
                HeaderValue::from_str(secret.expose()).map_err(|_| credential_unavailable())?;
            headers.insert(HeaderName::from_static("x-api-key"), value);
            headers.insert(
                HeaderName::from_static("anthropic-version"),
                HeaderValue::from_static("2023-06-01"),
            );
        }
        "none" => {}
        _ => return Err(config_invalid()),
    }
    Ok(headers)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::presets::{Preset, PresetBalance};
    use crate::secret::SecretString;
    use axum::body::Body;
    use axum::extract::State;
    use axum::http::StatusCode as AxumStatus;
    use axum::response::IntoResponse;
    use axum::routing::get;
    use axum::Router;
    use serde_json::{json, Value};
    use std::collections::BTreeMap;
    use std::sync::atomic::{AtomicUsize, Ordering as AtomicOrdering};
    use std::sync::Arc;
    use std::time::{Duration, Instant};
    use wiremock::matchers::{header, method, path};
    use wiremock::{Mock, MockServer, Request, ResponseTemplate};

    fn secret(raw: &str) -> SecretString {
        SecretString::from_str_for_test(raw)
    }

    fn test_client() -> reqwest::Client {
        reqwest::Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .build()
            .unwrap()
    }

    fn template(url: &str, adapter: &str, auth: &str) -> PresetBalance {
        PresetBalance {
            status: "supported".to_string(),
            reason: None,
            adapter: Some(adapter.to_string()),
            parser_version: Some(1),
            url: Some(url.to_string()),
            auth: Some(auth.to_string()),
            headers: None,
            timeout_ms: None,
            max_response_bytes: None,
            experimental: false,
            currency_hint: None,
        }
    }

    fn with_header(template: &mut PresetBalance, name: &str, value: &str) {
        template
            .headers
            .get_or_insert_with(BTreeMap::new)
            .insert(name.to_string(), value.to_string());
    }

    fn deepseek_payload(remaining: &str) -> Value {
        json!({
            "is_available": true,
            "balance_infos": [{
                "currency": "CNY",
                "total_balance": remaining,
                "granted_balance": "0.00",
                "topped_up_balance": remaining
            }]
        })
    }

    async fn query(
        service: &BalanceService,
        provider_id: &str,
        template: &PresetBalance,
        credential: Option<&SecretString>,
        fingerprint: Option<&str>,
        refresh: bool,
    ) -> Result<BalanceEnvelope, BalanceError> {
        service
            .query_resolved(
                provider_id,
                "test-preset",
                template,
                credential,
                fingerprint,
                refresh,
            )
            .await
    }

    #[tokio::test]
    async fn bearer_auth_and_successful_query_returns_envelope() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/user/balance"))
            .and(header("authorization", "Bearer sk-test-secret"))
            .and(header("accept", "application/json"))
            .respond_with(ResponseTemplate::new(200).set_body_json(deepseek_payload("12.34")))
            .expect(1)
            .mount(&server)
            .await;
        let service = BalanceService::new(test_client());
        let key = secret("sk-test-secret");
        let tpl = template(
            &format!("{}/user/balance", server.uri()),
            "deepseek_balance",
            "bearer",
        );
        let envelope = query(
            &service,
            "deepseek-2",
            &tpl,
            Some(&key),
            Some("fp-1"),
            false,
        )
        .await
        .expect("查询应成功");
        assert_eq!(envelope.provider_id, "deepseek-2");
        assert_eq!(envelope.preset_id.as_deref(), Some("test-preset"));
        assert!(envelope.ok);
        assert_eq!(envelope.status, "ok");
        assert_eq!(envelope.adapter.as_deref(), Some("deepseek_balance"));
        assert_eq!(envelope.parser_version, Some(1));
        assert!(!envelope.experimental);
        assert!(envelope.fetched_at.is_some());
        assert!(!envelope.cached);
        assert_eq!(envelope.balance.items.len(), 1);
        assert_eq!(
            envelope.balance.items[0].remaining.as_deref(),
            Some("12.34")
        );
        assert!(envelope.quota.pools.is_empty());
        assert!(envelope.reason.is_none());
        assert!(envelope.error.is_none());
        assert!(envelope.upstream_status.is_none());
    }

    #[tokio::test]
    async fn raw_authorization_and_template_headers_are_sent() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/api/monitor/usage/quota/limit"))
            .respond_with(ResponseTemplate::new(200).set_body_json(json!({
                "success": true,
                "data": {"limits": [
                    {"type": "TOKENS_LIMIT", "unit": 3, "percentage": 30},
                    {"type": "TOKENS_LIMIT", "unit": 6, "percentage": 60}
                ]}
            })))
            .expect(1)
            .mount(&server)
            .await;
        let service = BalanceService::new(test_client());
        let key = secret("raw-zhipu-key");
        let mut tpl = template(
            &format!("{}/api/monitor/usage/quota/limit", server.uri()),
            "zhipu_coding_quota",
            "raw_authorization",
        );
        with_header(&mut tpl, "content-type", "application/json");
        with_header(&mut tpl, "accept-language", "en-US,en");
        let envelope = query(&service, "zhipu-1", &tpl, Some(&key), Some("fp"), false)
            .await
            .expect("查询应成功");
        assert_eq!(envelope.quota.pools.len(), 2);
        assert_eq!(envelope.quota.pools[0].id, "tokens_5h");
        assert_eq!(envelope.quota.pools[0].used, 30.0);
        assert!(envelope.balance.items.is_empty());
        let requests = server.received_requests().await.unwrap();
        assert_eq!(requests.len(), 1);
        let request = &requests[0];
        let auth = request
            .headers
            .get("authorization")
            .unwrap()
            .to_str()
            .unwrap();
        assert_eq!(auth, "raw-zhipu-key");
        assert_eq!(
            request
                .headers
                .get("content-type")
                .unwrap()
                .to_str()
                .unwrap(),
            "application/json"
        );
        assert_eq!(
            request
                .headers
                .get("accept-language")
                .unwrap()
                .to_str()
                .unwrap(),
            "en-US,en"
        );
        assert_eq!(
            request.headers.get("accept").unwrap().to_str().unwrap(),
            "application/json"
        );
    }

    #[tokio::test]
    async fn x_api_key_adds_anthropic_version() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/balance"))
            .and(header("x-api-key", "sk-x-key"))
            .and(header("anthropic-version", "2023-06-01"))
            .respond_with(ResponseTemplate::new(200).set_body_json(deepseek_payload("1.00")))
            .expect(1)
            .mount(&server)
            .await;
        let service = BalanceService::new(test_client());
        let key = secret("sk-x-key");
        let tpl = template(
            &format!("{}/balance", server.uri()),
            "deepseek_balance",
            "x_api_key",
        );
        let envelope = query(&service, "p-x", &tpl, Some(&key), None, false)
            .await
            .expect("查询应成功");
        assert_eq!(envelope.status, "ok");
        let requests = server.received_requests().await.unwrap();
        assert_eq!(requests.len(), 1);
        assert!(!requests[0].headers.contains_key("authorization"));
    }

    #[tokio::test]
    async fn non_2xx_maps_to_balance_http_error_with_status() {
        let server = MockServer::start().await;
        let calls = Arc::new(AtomicUsize::new(0));
        let calls_inner = calls.clone();
        Mock::given(method("GET"))
            .and(path("/balance"))
            .respond_with(move |_request: &Request| {
                if calls_inner.fetch_add(1, AtomicOrdering::SeqCst) == 0 {
                    ResponseTemplate::new(401)
                } else {
                    ResponseTemplate::new(500)
                }
            })
            .mount(&server)
            .await;
        let service = BalanceService::new(test_client());
        let key = secret("sk-test-secret");
        let tpl = template(
            &format!("{}/balance", server.uri()),
            "deepseek_balance",
            "bearer",
        );
        let first = query(&service, "p1", &tpl, Some(&key), None, false)
            .await
            .expect_err("401 应是错误");
        assert_eq!(first.http_status, 502);
        assert_eq!(first.code, "balance_http_error");
        assert_eq!(first.upstream_status, Some(401));
        assert_eq!(
            serde_json::to_value(&first).unwrap(),
            json!({"error": "balance_http_error", "status": 401})
        );
        let second = query(&service, "p1", &tpl, Some(&key), None, false)
            .await
            .expect_err("500 应是错误");
        assert_eq!(second.http_status, 502);
        assert_eq!(second.code, "balance_http_error");
        assert_eq!(second.upstream_status, Some(500));
        assert_eq!(calls.load(AtomicOrdering::SeqCst), 2);
    }

    #[tokio::test]
    async fn redirects_are_not_followed() {
        let target = MockServer::start().await;
        Mock::given(method("GET"))
            .respond_with(ResponseTemplate::new(200).set_body_json(deepseek_payload("1.00")))
            .expect(0)
            .mount(&target)
            .await;
        let server = MockServer::start().await;
        let location = format!("{}/landed", target.uri());
        Mock::given(method("GET"))
            .and(path("/redirect"))
            .respond_with(ResponseTemplate::new(302).insert_header("Location", location.as_str()))
            .expect(1)
            .mount(&server)
            .await;
        let service = BalanceService::new(test_client());
        let key = secret("sk-test-secret");
        let tpl = template(
            &format!("{}/redirect", server.uri()),
            "deepseek_balance",
            "bearer",
        );
        let error = query(&service, "p1", &tpl, Some(&key), None, false)
            .await
            .expect_err("302 不应被跟随");
        assert_eq!(error.code, "balance_http_error");
        assert_eq!(error.upstream_status, Some(302));
        assert!(target.received_requests().await.unwrap().is_empty());
        assert_eq!(server.received_requests().await.unwrap().len(), 1);
    }

    #[tokio::test]
    async fn slow_upstream_maps_to_balance_timeout() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/slow"))
            .respond_with(
                ResponseTemplate::new(200)
                    .set_delay(Duration::from_millis(500))
                    .set_body_json(deepseek_payload("1.00")),
            )
            .mount(&server)
            .await;
        let service = BalanceService::new(test_client());
        let key = secret("sk-test-secret");
        let mut tpl = template(
            &format!("{}/slow", server.uri()),
            "deepseek_balance",
            "bearer",
        );
        tpl.timeout_ms = Some(60);
        let started = Instant::now();
        let error = query(&service, "p1", &tpl, Some(&key), None, false)
            .await
            .expect_err("应超时");
        assert_eq!(error.http_status, 504);
        assert_eq!(error.code, "balance_timeout");
        assert!(
            started.elapsed() < Duration::from_millis(400),
            "总耗时应受 timeout_ms 约束：{:?}",
            started.elapsed()
        );
    }

    async fn spawn_router(router: Router) -> String {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move {
            let _ = axum::serve(listener, router).await;
        });
        format!("http://{addr}")
    }

    async fn large_chunked_body() -> impl IntoResponse {
        let chunks: Vec<Result<bytes::Bytes, std::io::Error>> = (0..3)
            .map(|_| Ok(bytes::Bytes::from(vec![b'x'; 400])))
            .collect();
        (
            AxumStatus::OK,
            Body::from_stream(futures_util::stream::iter(chunks)),
        )
    }

    #[tokio::test]
    async fn streaming_response_over_limit_aborts() {
        let base = spawn_router(Router::new().route("/large", get(large_chunked_body))).await;
        let service = BalanceService::new(test_client());
        let key = secret("sk-test-secret");
        let mut tpl = template(&format!("{base}/large"), "deepseek_balance", "bearer");
        tpl.max_response_bytes = Some(1024);
        let error = query(&service, "p1", &tpl, Some(&key), None, false)
            .await
            .expect_err("超限应失败");
        assert_eq!(error.http_status, 502);
        assert_eq!(error.code, "balance_response_too_large");
    }

    async fn slow_body_handler() -> impl IntoResponse {
        let stream = futures_util::stream::unfold(0u8, |state| async move {
            if state == 0 {
                tokio::time::sleep(Duration::from_millis(400)).await;
                Some((
                    Ok::<bytes::Bytes, std::io::Error>(bytes::Bytes::from_static(b"{}")),
                    1u8,
                ))
            } else {
                None
            }
        });
        (AxumStatus::OK, Body::from_stream(stream))
    }

    #[tokio::test]
    async fn total_timeout_covers_body_read() {
        let base = spawn_router(Router::new().route("/slow-body", get(slow_body_handler))).await;
        let service = BalanceService::new(test_client());
        let key = secret("sk-test-secret");
        let mut tpl = template(&format!("{base}/slow-body"), "deepseek_balance", "bearer");
        tpl.timeout_ms = Some(80);
        let started = Instant::now();
        let error = query(&service, "p1", &tpl, Some(&key), None, false)
            .await
            .expect_err("读体应受总超时约束");
        assert_eq!(error.http_status, 504);
        assert_eq!(error.code, "balance_timeout");
        assert!(
            started.elapsed() < Duration::from_millis(350),
            "读体超时应及时中止：{:?}",
            started.elapsed()
        );
    }

    #[tokio::test]
    async fn invalid_json_and_parse_failure_are_stable_errors() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/bad-json"))
            .respond_with(ResponseTemplate::new(200).set_body_string("not json"))
            .expect(1)
            .mount(&server)
            .await;
        Mock::given(method("GET"))
            .and(path("/wrong-shape"))
            .respond_with(ResponseTemplate::new(200).set_body_json(json!({"foo": "bar"})))
            .expect(1)
            .mount(&server)
            .await;
        let service = BalanceService::new(test_client());
        let key = secret("sk-test-secret");
        let bad_json = template(
            &format!("{}/bad-json", server.uri()),
            "deepseek_balance",
            "bearer",
        );
        let error = query(&service, "p1", &bad_json, Some(&key), None, false)
            .await
            .expect_err("坏 JSON 应失败");
        assert_eq!(error.http_status, 502);
        assert_eq!(error.code, "balance_invalid_json");
        assert_eq!(
            serde_json::to_value(&error).unwrap(),
            json!({"error": "balance_invalid_json"})
        );

        let wrong_shape = template(
            &format!("{}/wrong-shape", server.uri()),
            "deepseek_balance",
            "bearer",
        );
        let error = query(&service, "p2", &wrong_shape, Some(&key), None, false)
            .await
            .expect_err("解析失败应失败");
        assert_eq!(error.http_status, 502);
        assert_eq!(error.code, "balance_parse_failed");
    }

    #[tokio::test]
    async fn cache_hit_skips_upstream_and_keeps_fetched_at() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/balance"))
            .respond_with(ResponseTemplate::new(200).set_body_json(deepseek_payload("10.00")))
            .expect(1)
            .mount(&server)
            .await;
        let service = BalanceService::new(test_client());
        let key = secret("sk-test-secret");
        let tpl = template(
            &format!("{}/balance", server.uri()),
            "deepseek_balance",
            "bearer",
        );
        let first = query(&service, "p1", &tpl, Some(&key), Some("fp"), false)
            .await
            .unwrap();
        assert!(!first.cached);
        let second = query(&service, "p1", &tpl, Some(&key), Some("fp"), false)
            .await
            .unwrap();
        assert!(second.cached);
        assert_eq!(second.fetched_at, first.fetched_at);
        assert_eq!(
            second.balance.items[0].remaining,
            first.balance.items[0].remaining
        );
        assert_eq!(server.received_requests().await.unwrap().len(), 1);
    }

    #[tokio::test]
    async fn cache_entry_expires_after_ttl() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/balance"))
            .respond_with(ResponseTemplate::new(200).set_body_json(deepseek_payload("10.00")))
            .expect(2)
            .mount(&server)
            .await;
        let service = BalanceService::with_ttl(test_client(), Duration::from_millis(30));
        let key = secret("sk-test-secret");
        let tpl = template(
            &format!("{}/balance", server.uri()),
            "deepseek_balance",
            "bearer",
        );
        let first = query(&service, "p1", &tpl, Some(&key), Some("fp"), false)
            .await
            .unwrap();
        assert!(!first.cached);
        tokio::time::sleep(Duration::from_millis(60)).await;
        let second = query(&service, "p1", &tpl, Some(&key), Some("fp"), false)
            .await
            .unwrap();
        assert!(!second.cached);
        assert_eq!(server.received_requests().await.unwrap().len(), 2);
    }

    #[tokio::test]
    async fn refresh_bypasses_and_overwrites_cache() {
        let server = MockServer::start().await;
        let calls = Arc::new(AtomicUsize::new(0));
        let calls_inner = calls.clone();
        Mock::given(method("GET"))
            .and(path("/balance"))
            .respond_with(move |_request: &Request| {
                let index = calls_inner.fetch_add(1, AtomicOrdering::SeqCst);
                let remaining = if index == 0 { "10.00" } else { "20.00" };
                ResponseTemplate::new(200).set_body_json(deepseek_payload(remaining))
            })
            .mount(&server)
            .await;
        let service = BalanceService::new(test_client());
        let key = secret("sk-test-secret");
        let tpl = template(
            &format!("{}/balance", server.uri()),
            "deepseek_balance",
            "bearer",
        );
        let first = query(&service, "p1", &tpl, Some(&key), Some("fp"), false)
            .await
            .unwrap();
        assert_eq!(first.balance.items[0].remaining.as_deref(), Some("10.00"));
        let hit = query(&service, "p1", &tpl, Some(&key), Some("fp"), false)
            .await
            .unwrap();
        assert!(hit.cached);
        assert_eq!(hit.balance.items[0].remaining.as_deref(), Some("10.00"));
        let refreshed = query(&service, "p1", &tpl, Some(&key), Some("fp"), true)
            .await
            .unwrap();
        assert!(!refreshed.cached);
        assert_eq!(
            refreshed.balance.items[0].remaining.as_deref(),
            Some("20.00")
        );
        let after = query(&service, "p1", &tpl, Some(&key), Some("fp"), false)
            .await
            .unwrap();
        assert!(after.cached);
        assert_eq!(after.balance.items[0].remaining.as_deref(), Some("20.00"));
        assert_eq!(calls.load(AtomicOrdering::SeqCst), 2);
    }

    #[tokio::test]
    async fn failure_does_not_overwrite_previous_success() {
        let server = MockServer::start().await;
        let calls = Arc::new(AtomicUsize::new(0));
        let calls_inner = calls.clone();
        Mock::given(method("GET"))
            .and(path("/balance"))
            .respond_with(move |_request: &Request| {
                if calls_inner.fetch_add(1, AtomicOrdering::SeqCst) == 0 {
                    ResponseTemplate::new(200).set_body_json(deepseek_payload("10.00"))
                } else {
                    ResponseTemplate::new(500)
                }
            })
            .mount(&server)
            .await;
        let service = BalanceService::new(test_client());
        let key = secret("sk-test-secret");
        let tpl = template(
            &format!("{}/balance", server.uri()),
            "deepseek_balance",
            "bearer",
        );
        let first = query(&service, "p1", &tpl, Some(&key), Some("fp"), false)
            .await
            .unwrap();
        let failed = query(&service, "p1", &tpl, Some(&key), Some("fp"), true)
            .await
            .expect_err("刷新失败应返回错误");
        assert_eq!(failed.code, "balance_http_error");
        let again = query(&service, "p1", &tpl, Some(&key), Some("fp"), false)
            .await
            .unwrap();
        assert!(again.cached);
        assert_eq!(again.fetched_at, first.fetched_at);
        assert_eq!(again.balance.items[0].remaining.as_deref(), Some("10.00"));
        assert_eq!(calls.load(AtomicOrdering::SeqCst), 2);
    }

    #[tokio::test]
    async fn credential_fingerprint_change_invalidates_cache() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/balance"))
            .respond_with(ResponseTemplate::new(200).set_body_json(deepseek_payload("10.00")))
            .expect(2)
            .mount(&server)
            .await;
        let service = BalanceService::new(test_client());
        let key = secret("sk-test-secret");
        let tpl = template(
            &format!("{}/balance", server.uri()),
            "deepseek_balance",
            "bearer",
        );
        let first = query(&service, "p1", &tpl, Some(&key), Some("fp-1"), false)
            .await
            .unwrap();
        assert!(!first.cached);
        let rotated = query(&service, "p1", &tpl, Some(&key), Some("fp-2"), false)
            .await
            .unwrap();
        assert!(!rotated.cached);
        assert_eq!(server.received_requests().await.unwrap().len(), 2);
        // 旧指纹的缓存仍在 TTL 内，不会因另一指纹的请求而被清掉。
        let old = query(&service, "p1", &tpl, Some(&key), Some("fp-1"), false)
            .await
            .unwrap();
        assert!(old.cached);
        assert_eq!(server.received_requests().await.unwrap().len(), 2);
    }

    #[tokio::test]
    async fn concurrent_same_provider_merges_into_one_upstream_call() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/balance"))
            .respond_with(
                ResponseTemplate::new(200)
                    .set_delay(Duration::from_millis(100))
                    .set_body_json(deepseek_payload("10.00")),
            )
            .expect(1)
            .mount(&server)
            .await;
        let service = BalanceService::new(test_client());
        let key = secret("sk-test-secret");
        let tpl = template(
            &format!("{}/balance", server.uri()),
            "deepseek_balance",
            "bearer",
        );
        let (a, b) = tokio::join!(
            query(&service, "p1", &tpl, Some(&key), Some("fp"), false),
            query(&service, "p1", &tpl, Some(&key), Some("fp"), false),
        );
        let a = a.unwrap();
        let b = b.unwrap();
        assert_eq!(server.received_requests().await.unwrap().len(), 1);
        assert_eq!(
            [a.cached, b.cached]
                .iter()
                .filter(|cached| **cached)
                .count(),
            1
        );
        assert_eq!(a.fetched_at, b.fetched_at);
    }

    #[derive(Clone)]
    struct ConcurrencyState {
        inflight: Arc<AtomicUsize>,
        max: Arc<AtomicUsize>,
        requests: Arc<AtomicUsize>,
        payload: Value,
    }

    async fn concurrency_handler(State(state): State<ConcurrencyState>) -> impl IntoResponse {
        state.requests.fetch_add(1, AtomicOrdering::SeqCst);
        let current = state.inflight.fetch_add(1, AtomicOrdering::SeqCst) + 1;
        state.max.fetch_max(current, AtomicOrdering::SeqCst);
        tokio::time::sleep(Duration::from_millis(80)).await;
        state.inflight.fetch_sub(1, AtomicOrdering::SeqCst);
        (AxumStatus::OK, axum::Json(state.payload.clone()))
    }

    #[tokio::test]
    async fn global_upstream_concurrency_is_capped_at_eight() {
        let state = ConcurrencyState {
            inflight: Arc::new(AtomicUsize::new(0)),
            max: Arc::new(AtomicUsize::new(0)),
            requests: Arc::new(AtomicUsize::new(0)),
            payload: deepseek_payload("1.00"),
        };
        let router = Router::new()
            .route("/balance", get(concurrency_handler))
            .with_state(state.clone());
        let base = spawn_router(router).await;
        let service = BalanceService::new(test_client());
        let key = secret("sk-test-secret");
        let tpl = template(&format!("{base}/balance"), "deepseek_balance", "bearer");
        let provider_ids: Vec<String> = (0..12).map(|index| format!("provider-{index}")).collect();
        let service_ref = &service;
        let template_ref = &tpl;
        let key_ref = &key;
        let futures = provider_ids.iter().map(|provider_id| async move {
            query(
                service_ref,
                provider_id,
                template_ref,
                Some(key_ref),
                Some("fp"),
                false,
            )
            .await
        });
        let results = futures_util::future::join_all(futures).await;
        assert!(results.iter().all(Result::is_ok));
        assert_eq!(state.requests.load(AtomicOrdering::SeqCst), 12);
        let max = state.max.load(AtomicOrdering::SeqCst);
        assert!(max <= 8, "并发上限应为 8，实际达到 {max}");
        assert!(max >= 2, "应确实并发（实际最大 {max}）");
    }

    fn preset_with_balance(id: &str, balance: Option<PresetBalance>) -> Preset {
        Preset {
            preset_id: id.to_string(),
            name: "n".to_string(),
            family: None,
            category: None,
            protocols: vec!["openai_chat".to_string()],
            base_urls: BTreeMap::from([(
                "openai_chat".to_string(),
                "https://x.example".to_string(),
            )]),
            icon_key: "k".to_string(),
            brand_color: "#112233".to_string(),
            website: None,
            api_key_url: None,
            models_url: None,
            models_auth: None,
            default_models: Vec::new(),
            data_sources: Vec::new(),
            balance,
        }
    }

    #[test]
    fn template_resolution_covers_unknown_no_adapter_and_unsupported() {
        let presets = [
            preset_with_balance("no-adapter", None),
            preset_with_balance(
                "not-supported",
                Some(PresetBalance {
                    status: "unsupported".to_string(),
                    reason: Some("requires_admin_key".to_string()),
                    adapter: None,
                    parser_version: None,
                    url: None,
                    auth: None,
                    headers: None,
                    timeout_ms: None,
                    max_response_bytes: None,
                    experimental: false,
                    currency_hint: None,
                }),
            ),
            preset_with_balance(
                "supported",
                Some(template(
                    "https://api.example.com/balance",
                    "deepseek_balance",
                    "bearer",
                )),
            ),
        ];
        for (preset_id, expected) in [
            (None, "unknown_preset"),
            (Some(""), "unknown_preset"),
            (Some("missing"), "unknown_preset"),
            (Some("no-adapter"), "no_adapter"),
            (Some("not-supported"), "requires_admin_key"),
        ] {
            match resolve_template(&presets, preset_id) {
                ResolvedTemplate::Unsupported { reason, .. } => {
                    assert_eq!(reason, expected, "preset_id={preset_id:?}");
                }
                ResolvedTemplate::Supported { .. } => panic!("{preset_id:?} 应不支持"),
            }
        }
        match resolve_template(&presets, Some("supported")) {
            ResolvedTemplate::Supported { preset, balance } => {
                assert_eq!(preset.preset_id, "supported");
                assert_eq!(balance.adapter.as_deref(), Some("deepseek_balance"));
            }
            ResolvedTemplate::Unsupported { .. } => panic!("应支持"),
        }
    }

    #[tokio::test]
    async fn query_provider_balance_returns_unsupported_envelopes() {
        let service = BalanceService::new(test_client());
        let unknown = query_provider_balance(
            &service,
            ProviderBalanceQuery {
                provider_id: "p1",
                preset_id: None,
                credential: None,
                credential_fingerprint: None,
                refresh: false,
            },
        )
        .await
        .expect("未知识别是正常语义");
        assert_eq!(unknown.status, "unsupported");
        assert!(unknown.ok);
        assert_eq!(unknown.reason.as_deref(), Some("unknown_preset"));
        assert!(unknown.fetched_at.is_none());
        assert!(unknown.adapter.is_none());
        assert!(unknown.parser_version.is_none());
        assert!(!unknown.cached);
        assert!(unknown.balance.items.is_empty());
        assert!(unknown.quota.pools.is_empty());
        assert!(unknown.error.is_none());
        assert!(unknown.upstream_status.is_none());

        let missing = query_provider_balance(
            &service,
            ProviderBalanceQuery {
                provider_id: "p1",
                preset_id: Some("no-such-preset"),
                credential: None,
                credential_fingerprint: None,
                refresh: false,
            },
        )
        .await
        .unwrap();
        assert_eq!(missing.reason.as_deref(), Some("unknown_preset"));
        assert_eq!(missing.preset_id.as_deref(), Some("no-such-preset"));

        let openai = query_provider_balance(
            &service,
            ProviderBalanceQuery {
                provider_id: "openai-1",
                preset_id: Some("openai"),
                credential: None,
                credential_fingerprint: None,
                refresh: false,
            },
        )
        .await
        .unwrap();
        assert_eq!(openai.status, "unsupported");
        assert!(openai.ok);
        assert_eq!(openai.preset_id.as_deref(), Some("openai"));
        assert_eq!(openai.reason.as_deref(), Some("requires_admin_key"));
        assert!(!openai.experimental);
    }

    #[tokio::test]
    async fn supported_query_without_credential_returns_409() {
        let service = BalanceService::new(test_client());
        let error = query_provider_balance(
            &service,
            ProviderBalanceQuery {
                provider_id: "deepseek-1",
                preset_id: Some("deepseek"),
                credential: None,
                credential_fingerprint: None,
                refresh: false,
            },
        )
        .await
        .expect_err("缺凭证应 409");
        assert_eq!(error.http_status, 409);
        assert_eq!(error.code, "credential_unavailable");
        assert_eq!(
            serde_json::to_value(&error).unwrap(),
            json!({"error": "credential_unavailable"})
        );
    }

    #[tokio::test]
    async fn no_active_plan_returns_unsupported_and_is_not_cached() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/quota"))
            .respond_with(ResponseTemplate::new(200).set_body_json(json!({
                "success": false,
                "msg": "当前用户不存在coding plan"
            })))
            .expect(2)
            .mount(&server)
            .await;
        let service = BalanceService::new(test_client());
        let key = secret("raw-zhipu-key");
        let mut tpl = template(
            &format!("{}/quota", server.uri()),
            "zhipu_coding_quota",
            "raw_authorization",
        );
        tpl.experimental = true;
        let first = query(&service, "zhipu-1", &tpl, Some(&key), Some("fp"), false)
            .await
            .unwrap();
        assert_eq!(first.status, "unsupported");
        assert!(first.ok);
        assert_eq!(first.reason.as_deref(), Some("no_active_plan"));
        assert!(first.adapter.is_none());
        assert!(first.fetched_at.is_none());
        assert!(first.experimental);
        assert!(first.balance.items.is_empty());
        assert!(first.quota.pools.is_empty());
        let second = query(&service, "zhipu-1", &tpl, Some(&key), Some("fp"), false)
            .await
            .unwrap();
        assert_eq!(second.reason.as_deref(), Some("no_active_plan"));
        assert_eq!(server.received_requests().await.unwrap().len(), 2);
    }

    fn envelope_for_cache(provider_id: &str) -> BalanceEnvelope {
        BalanceEnvelope {
            provider_id: provider_id.to_string(),
            preset_id: Some("test-preset".to_string()),
            ok: true,
            status: "ok".to_string(),
            adapter: Some("deepseek_balance".to_string()),
            parser_version: Some(1),
            experimental: false,
            fetched_at: Some("2026-12-23T00:00:00Z".to_string()),
            cached: false,
            balance: BalanceSection::default(),
            quota: QuotaSection::default(),
            reason: None,
            error: None,
            upstream_status: None,
        }
    }

    fn cache_key_for(provider_id: &str) -> CacheKey {
        CacheKey {
            provider_id: provider_id.to_string(),
            preset_id: "test-preset".to_string(),
            adapter: "deepseek_balance".to_string(),
            parser_version: 1,
            url: "https://api.example.com/balance".to_string(),
            credential_fingerprint: "fp".to_string(),
        }
    }

    #[test]
    fn cache_caps_at_256_entries_and_evicts_oldest() {
        let service = BalanceService::new(test_client());
        for index in 0..257 {
            let provider_id = format!("p{index}");
            let key = cache_key_for(&provider_id);
            service.cache_put(key, &envelope_for_cache(&provider_id));
            std::thread::sleep(Duration::from_millis(1));
        }
        let cache = service
            .cache
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        assert_eq!(cache.len(), 256);
        assert!(
            !cache.contains_key(&cache_key_for("p0")),
            "最旧条目应被淘汰"
        );
        assert!(cache.contains_key(&cache_key_for("p256")));
    }
}
