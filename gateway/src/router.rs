//! 选路：候选部署 -> 过滤（熔断）-> 全局默认顺序 -> 逐个尝试。
//!
//! 边界：不做协议转换、不解析请求体、不认识字段。只回答一件事：
//! 这次请求该往哪家发，发失败了要不要换下一家。
//!
//! 顺序口径（v1）：登记读出来的顺序即 priority 降序、同优先级按 id 升序。
//! 这里不再排序——顺序的唯一真相源在 registry，改口径只改一处。

use axum::http::HeaderMap;
use bytes::Bytes;

use crate::app::AppState;
use crate::circuit::{Permit, DEFAULT_KEY};
use crate::registry::{Endpoint, NativeFormat};
use crate::secret::SecretString;
use crate::upstream::UpstreamError;
use crate::usage::AttemptRecord;

/// 取 base_url 的主机名。UsageFact 的 provider 字段报告的是实际服务接入点的主机，
/// 不是全局配置 GATEWAY_UPSTREAM_BASE_URL 的主机。
fn host_of(base_url: &str) -> Option<String> {
    url::Url::parse(base_url)
        .ok()?
        .host_str()
        .map(str::to_string)
}

/// 把登记里的 base_url 拼成上游端点。
///
/// 与 Config 构造上游端点用同一个口径（去掉尾部斜杠再拼），所以单上游兜底路径的
/// 实际 URL 与接线前逐字节相同。
pub fn endpoint_of(base_url: &str, format: NativeFormat) -> String {
    let base = base_url.trim_end_matches('/');
    match format {
        NativeFormat::AnthropicMessages => format!("{base}/v1/messages"),
        NativeFormat::OpenAiChat => format!("{base}/chat/completions"),
        NativeFormat::OpenAiResponses => format!("{base}/responses"),
    }
}

/// 构造上游请求的回调：给 (base_url, 该部署的凭证)，还 (完整 URL, 请求头)。
///
/// 为什么是回调而不是让 router 自己建头：三条入口的请求头规则不同——直通要带客户端头，
/// 两条转换路径只发最小头集合。把这层差异留在各自入口，router 只负责喂进去。
///
/// 多加 Send + Sync：这个引用会被求值进 handler 的 future，而 axum 要求 handler future 是 Send。
/// 回调按接入点协议产出 URL、请求头与请求体：原生面发客户端原始 body，转换面发转好的 body。
pub type BuildRequest<'a> =
    &'a (dyn Fn(&str, &SecretString, NativeFormat) -> (String, HeaderMap, Bytes) + Send + Sync);

/// 选路结果。
pub struct Routed {
    pub outcome: Outcome,
    /// 命中的接入点 id；单上游兜底时为 `None`。
    pub endpoint_id: Option<String>,
    /// 实际服务接入点 base_url 的主机名；单上游兜底取全局配置，未服务时为 `None`。
    pub upstream_host: Option<String>,
    /// 本次请求的尝试小票（含 send 内部重试）。
    pub attempts: Vec<AttemptRecord>,
}

pub enum Outcome {
    /// 一次都没发出去：全部候选熔断，或模型组存在但没有可用部署。
    Unavailable,
    /// 发出去了，但每个候选都拿不到响应头。
    Failed(UpstreamError),
    /// 拿到了响应头。permit 随请求持有，流式阶段结束才 Drop。
    Served {
        /// 实际服务的接入点协议：与入口一致时响应原样透传，否则走转换。
        format: NativeFormat,
        permit: Permit,
        response: reqwest::Response,
    },
}

/// 选路并发送。三条入口共用这一个函数，熔断、重试、失败换家的语义不会在链路间漂移。
pub async fn send(
    state: &AppState,
    request_id: &str,
    model: Option<&str>,
    entry: NativeFormat,
    build: BuildRequest<'_>,
) -> Routed {
    let registry = state.registry_snapshot();
    let candidates = match (registry.as_deref(), model) {
        (Some(registry), Some(model)) => registry.candidates(model),
        _ => None,
    };

    match candidates {
        // 没配登记，或这个模型组没登记 -> 单上游兜底。行为与接线前完全一致。
        None => single_upstream(state, build).await,
        Some(list) => {
            let model_name = model.unwrap_or_default();
            let strategy = registry
                .as_deref()
                .map(|registry| registry.sort_strategy(model_name))
                .unwrap_or("priority");
            let policy = registry
                .as_deref()
                .map(|registry| registry.routing_policy().clone())
                .unwrap_or_default();
            let mut candidates = usable(list, entry, strategy);
            apply_routing_policy(&mut candidates, &policy);
            if candidates.is_empty() {
                Routed {
                    outcome: Outcome::Unavailable,
                    attempts: Vec::new(),
                    endpoint_id: None,
                    upstream_host: None,
                }
            } else {
                let attempt_list: Vec<&Endpoint> = if policy.failover_enabled {
                    candidates
                } else {
                    candidates.into_iter().take(1).collect()
                };
                failover(state, request_id, &attempt_list, build).await
            }
        }
    }
}

/// 这个接入点能不能服务该入口协议。
///
/// 第一版矩阵：
/// - 协议一致 → 直通；
/// - 任何入口 → `anthropic_messages`：既有转换（chat/ 与 responses/）；
/// - `anthropic_messages` / `openai_responses` → `openai_chat`：本版新增；
/// - `openai_chat` → `openai_responses` 暂不支持。
pub(crate) fn can_serve(entry: NativeFormat, upstream: NativeFormat) -> bool {
    if upstream == entry || upstream == NativeFormat::AnthropicMessages {
        return true;
    }
    upstream == NativeFormat::OpenAiChat
        && matches!(
            entry,
            NativeFormat::AnthropicMessages | NativeFormat::OpenAiResponses
        )
}

/// 过滤 + 排序：谁能服务这个入口协议。
///
/// 排序原生面优先，同档内保持 priority 顺序（稳定排序）。
fn usable<'a>(list: &'a [Endpoint], entry: NativeFormat, strategy: &str) -> Vec<&'a Endpoint> {
    let mut out: Vec<&Endpoint> = list
        .iter()
        .filter(|e| can_serve(entry, e.native_format))
        .collect();
    match strategy {
        "alphabetical" => out.sort_by(|a, b| {
            (a.native_format != entry, a.id.as_str())
                .cmp(&(b.native_format != entry, b.id.as_str()))
        }),
        _ => out.sort_by_key(|e| e.native_format != entry),
    }
    out
}

/// 应用路由策略（M7.2）：显式候选顺序、是否允许跨服务商。
fn apply_routing_policy(candidates: &mut Vec<&Endpoint>, policy: &crate::registry::RoutingPolicy) {
    if !policy.candidate_order.is_empty() {
        let order = &policy.candidate_order;
        candidates.sort_by_key(|endpoint| {
            order
                .iter()
                .position(|id| id == &endpoint.id)
                .unwrap_or(usize::MAX)
        });
    }
    if !policy.allow_cross_provider {
        if let Some(first) = candidates.first() {
            let provider = first.provider.clone();
            candidates.retain(|endpoint| endpoint.provider == provider);
        }
    }
}

/// 选路预演（M7.4）：按与真实请求相同的过滤、排序与熔断状态给出候选与理由，不发请求。
pub fn preview_route(
    state: &crate::app::AppState,
    model: &str,
    entry: NativeFormat,
) -> serde_json::Value {
    let registry = state.registry_snapshot();
    let Some(registry) = registry else {
        return serde_json::json!({
            "model": model,
            "mode": "single_upstream",
            "selected_endpoint_id": null,
            "reason": "registry_not_configured",
            "candidates": [],
        });
    };
    let Some(list) = registry.candidates(model) else {
        return serde_json::json!({
            "model": model,
            "mode": "single_upstream",
            "selected_endpoint_id": null,
            "reason": "model_not_registered",
            "candidates": [],
        });
    };
    let policy = registry.routing_policy().clone();
    let strategy = registry.sort_strategy(model);
    let mut ordered = usable(list, entry, strategy);
    apply_routing_policy(&mut ordered, &policy);
    let circuit_states: std::collections::HashMap<String, String> = state
        .circuits
        .snapshots()
        .into_iter()
        .map(|(key, snapshot)| (key, snapshot.state.to_string()))
        .collect();
    let mut chosen: Option<&Endpoint> = None;
    let mut shown = Vec::new();
    for endpoint in &ordered {
        let state_name = circuit_states
            .get(&endpoint.id)
            .cloned()
            .unwrap_or_else(|| "closed".into());
        let blocked = if state_name == "open" {
            Some("circuit_open")
        } else if chosen.is_some() && !policy.failover_enabled {
            Some("failover_disabled")
        } else {
            None
        };
        if blocked.is_none() && chosen.is_none() {
            chosen = Some(endpoint);
        }
        shown.push(serde_json::json!({
            "endpoint_id": endpoint.id,
            "provider": endpoint.provider,
            "native_format": endpoint.native_format.as_str(),
            "upstream_model": endpoint.upstream_model,
            "priority": endpoint.priority,
            "circuit_state": state_name,
            "selected": chosen.is_some_and(|winner| winner.id == endpoint.id),
            "blocked_reason": blocked,
        }));
    }
    let reason = match chosen {
        Some(_) => "selected",
        None if ordered.is_empty() => "no_compatible_endpoint",
        None => "all_circuits_open",
    };
    serde_json::json!({
        "model": model,
        "entry_format": entry.as_str(),
        "mode": "registry",
        "selected_endpoint_id": chosen.map(|endpoint| endpoint.id.clone()),
        "reason": reason,
        "failover_enabled": policy.failover_enabled,
        "allow_cross_provider": policy.allow_cross_provider,
        "candidates": shown,
    })
}

/// 单上游兜底：与接线前的行为等价。
async fn single_upstream(state: &AppState, build: BuildRequest<'_>) -> Routed {
    let upstream_host = state.cfg.upstream_base_url.host_str().map(str::to_string);
    let breaker = state.circuits.for_key(DEFAULT_KEY);
    let permit = breaker.allow();
    if !permit.allowed {
        return Routed {
            outcome: Outcome::Unavailable,
            attempts: Vec::new(),
            endpoint_id: None,
            upstream_host: None,
        };
    }
    let (url, headers, body) = build(
        state.cfg.upstream_base_url.as_str(),
        &state.cfg.upstream_api_key,
        NativeFormat::AnthropicMessages,
    );
    let mut attempts = Vec::new();
    let timing = *state
        .timing
        .read()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    let result =
        crate::upstream::send(&state.client, &url, headers, body, &timing, &mut attempts).await;
    match &result {
        Ok(_) => breaker.record_success(),
        Err(_) => breaker.record_failure(),
    }
    match result {
        Ok(response) => Routed {
            outcome: Outcome::Served {
                format: NativeFormat::AnthropicMessages,
                permit,
                response,
            },
            attempts,
            endpoint_id: None,
            upstream_host,
        },
        Err(error) => Routed {
            outcome: Outcome::Failed(error),
            attempts,
            endpoint_id: None,
            upstream_host: None,
        },
    }
}

/// 多部署：按全局默认顺序逐个尝试，失败换下一家。
async fn failover(
    state: &AppState,
    request_id: &str,
    list: &[&Endpoint],
    build: BuildRequest<'_>,
) -> Routed {
    // 只保留最后一次失败的尝试小票：UsageFact 的 attempts 记的是「这个请求试了几次」，
    // 多部署下拼成一条平铺列表会让人误以为同一家重试了很多次。
    let mut last: Option<(UpstreamError, Vec<AttemptRecord>)> = None;

    for endpoint in list {
        let breaker = state.circuits.for_key(&endpoint.id);
        let permit = breaker.allow();
        if !permit.allowed {
            // 熔断中：跳过。这不算「发过」，名额也没占用。
            continue;
        }
        let (url, headers, body) = build(
            &endpoint.base_url,
            &endpoint.api_key,
            endpoint.native_format,
        );
        let mut attempts = Vec::new();
        let timing = *state
            .timing
            .read()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let result = crate::upstream::send(
            &state.client,
            &url,
            headers,
            body.clone(),
            &timing,
            &mut attempts,
        )
        .await;
        match &result {
            Ok(_) => breaker.record_success(),
            Err(_) => breaker.record_failure(),
        }
        match result {
            Ok(response) => {
                // 选路结果的唯一观测出口：哪家接的、它的上游模型名是什么。
                // 部署 id / 接入方名 / 上游模型名都不是秘密；凭证与请求体不在这里。
                tracing::debug!(
                    request_id = %request_id,
                    endpoint = %endpoint.id,
                    provider = %endpoint.provider,
                    upstream_model = %endpoint.upstream_model,
                    format = %endpoint.native_format.as_str(),
                    model_version = ?endpoint.model_version,
                    context_window = ?endpoint.context_window,
                    max_output_tokens = ?endpoint.max_output_tokens,
                    "routed to endpoint"
                );
                return Routed {
                    outcome: Outcome::Served {
                        format: endpoint.native_format,
                        permit,
                        response,
                    },
                    attempts,
                    endpoint_id: Some(endpoint.id.clone()),
                    upstream_host: host_of(&endpoint.base_url),
                };
            }
            Err(error) => {
                // permit 在这里 Drop：这次尝试结束了，半开名额归还。
                last = Some((error, attempts));
            }
        }
    }

    match last {
        Some((error, attempts)) => Routed {
            outcome: Outcome::Failed(error),
            attempts,
            endpoint_id: None,
            upstream_host: None,
        },
        // 所有候选都在熔断中，一次都没发。
        None => Routed {
            outcome: Outcome::Unavailable,
            attempts: Vec::new(),
            endpoint_id: None,
            upstream_host: None,
        },
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 端点拼接与 Config 的口径一致：去尾部斜杠再拼 /v1/messages。
    #[test]
    fn host_of_extracts_base_url_host() {
        assert_eq!(
            host_of("https://open.bigmodel.cn/api/anthropic").as_deref(),
            Some("open.bigmodel.cn")
        );
        assert_eq!(
            host_of("http://127.0.0.1:8080/v1").as_deref(),
            Some("127.0.0.1")
        );
        assert_eq!(host_of("not a url"), None);
    }

    #[test]
    fn endpoint_matches_config_concatenation() {
        assert_eq!(
            endpoint_of(
                "https://api.deepseek.com/anthropic",
                NativeFormat::AnthropicMessages
            ),
            "https://api.deepseek.com/anthropic/v1/messages"
        );
        assert_eq!(
            endpoint_of(
                "https://api.deepseek.com/anthropic/",
                NativeFormat::AnthropicMessages
            ),
            "https://api.deepseek.com/anthropic/v1/messages"
        );
    }

    #[test]
    fn protocol_matrix_covers_the_openai_chat_upstream() {
        use NativeFormat::{AnthropicMessages, OpenAiChat, OpenAiResponses};
        // 直通
        assert!(can_serve(AnthropicMessages, AnthropicMessages));
        assert!(can_serve(OpenAiChat, OpenAiChat));
        assert!(can_serve(OpenAiResponses, OpenAiResponses));
        // 现有转换：任意入口 → Anthropic
        assert!(can_serve(OpenAiChat, AnthropicMessages));
        assert!(can_serve(OpenAiResponses, AnthropicMessages));
        // 新增：Anthropic / Responses → OpenAI Chat 上游
        assert!(can_serve(AnthropicMessages, OpenAiChat));
        assert!(can_serve(OpenAiResponses, OpenAiChat));
        // 不支持：Chat → Responses 上游
        assert!(!can_serve(OpenAiChat, OpenAiResponses));
        // Anthropic 入口只会用 Anthropic 或 OpenAI Chat 上游（Responses 上游不在第一版）
        assert!(!can_serve(AnthropicMessages, OpenAiResponses));
    }
}
