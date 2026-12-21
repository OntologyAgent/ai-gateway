//! 管理面接口：`GET /admin/version`（规划 M0.1）、`GET /admin/snapshot` 与 `POST /admin/reload`（M0.2 / M0.3）、
//! `GET /admin/schema`（M0.4）、`GET /admin/config`（M0.5）、`POST /admin/endpoints/{id}/probe`（M2.4）、`GET /admin/routes`（M3.1）、
//! `GET /admin/circuits`（M1.4 / 7.4 熔断状态只读快照）、`GET /admin/usage-health`（M0.6 / M13.4 用量通道与写库指标）。
//!
//! 边界：只碰登记（registry）这一摊——snapshot 回答「网关现在用的是哪一版、库现在是哪一版」，
//! reload 原子替换快照。不产生 `RequestObservation`——与 `/healthz` 同类，管理读写不进请求日志。
//!
//! 守卫：`GATEWAY_ADMIN_TOKEN`（管理面写入设计的独立管理令牌，与客户端 token 不同值）。
//! - 未配置令牌 → 404 `admin_surface_disabled`：管理面没开就是没开，不给匿名探测任何信息；
//! - 令牌错误 → 401，错误体与客户端鉴权同族（Anthropic 错误信封）；
//! - 未配置登记库（单上游模式）→ 404 `registry_not_configured`：没有快照可比、也没有东西可重载。
//!
//! 鉴权复用 `auth::verify_static_token`：常量时间比较只有一份实现，
//! 且解析规则（Bearer / x-api-key）与客户端完全一致。

// ─── M0.1 版本 ───────────────────────────────────────────────────────────────
//
// 版本、构建提交号、启动时刻、运行时长。与 /admin/snapshot 的两点区别：
// - 不要求配置登记库：单上游模式下快照是 404，但「跑的是哪个提交、起来多久了」照样要答得上来；
// - 不做任何探测：四个值全部来自进程自身（编译期常量 + 启动时记下的时刻），
//   所以这个接口不可能因为库坏了、上游挂了而失败。

/// `GET /admin/version`：版本、构建提交号、启动时刻、运行时长。
pub async fn version(State(state): State<AppState>, headers: HeaderMap) -> Response {
    if let Err(resp) = authorize(&state, &headers) {
        return resp;
    }
    ok_json(json!({
        "version": version::VERSION,
        "build_commit": version::BUILD_COMMIT,
        "started_at": version::started_at(),
        "uptime_seconds": version::uptime_seconds(),
    }))
}

// ─── M0.6 / M13.4 用量通道健康与写库指标 ──────────────────────────────────────
//
// 只读进程内计数器与队列瞬时值；不含事件内容、归属值、密钥或库路径。
// 日志模式没有 SQLite 写库，write 为 null。

/// `GET /admin/usage-health`：用量事件队列容量 / 排队 / 丢弃计数与 SQLite 写库耗时。
pub async fn usage_health(State(state): State<AppState>, headers: HeaderMap) -> Response {
    if let Err(resp) = authorize(&state, &headers) {
        return resp;
    }
    let (capacity, queued) = state.usage.queue_snapshot();
    let (dropped, dropped_closed, missing_model, attribution_discards) = state.usage.counters();
    let write = state.usage_write.as_ref().map(|metrics| {
        let (count, failed, last_ms, max_ms) = metrics.snapshot();
        json!({
            "count": count,
            "failed": failed,
            "last_ms": last_ms,
            "max_ms": max_ms,
        })
    });
    ok_json(json!({
        "sink": state.cfg.usage_sink.kind(),
        "queue": {
            "capacity": capacity,
            "queued": queued,
            "dropped": dropped,
            "dropped_closed": dropped_closed,
            "missing_model": missing_model,
            "attribution_discards": attribution_discards,
        },
        "write": write,
    }))
}

// ─── M0.4 表结构 ─────────────────────────────────────────────────────────────
//
// 两个库各自「本二进制要读、要写的表和列在不在」。没有迁移工具，所以不发明版本号：
// 兼容与否只看所需形状齐不齐；user_version 与结构指纹只是信息；迁移时间没有来源，如实为空。
// 与 /admin/snapshot 的区别：不要求配置任何一个库——没配就写 configured: false，照样 200。

/// `GET /admin/schema`：登记库与密钥库各自的结构报告，以及「现在能不能写」。
///
/// `write_allowed` 只看登记库：写入路径（`admin apply`）只碰登记库，用的是同一份所需清单。
/// 一律只读打开，探测不存在的路径不会把库建出来。
///
/// 密钥库那一份多一项 `gateway_sees`：网关**启动时**看到的四个可选列各在不在。管理面据此判断
/// 「网关认不认得到期列」——网关在加列之前启动的话，签出的带到期时间的密钥不会过期。
/// 这一项只能从应用状态里取（启动时探的那一次）；这里现查只能查到「库里现在有什么」，答不了「当时」。
pub async fn schema(State(state): State<AppState>, headers: HeaderMap) -> Response {
    if let Err(resp) = authorize(&state, &headers) {
        return resp;
    }
    let registry = match state.cfg.registry_path.as_deref() {
        Some(path) => inspect(path, &crate::registry::REQUIRED_TABLES).await,
        None => StoreSchema::not_configured(),
    };
    let keys_path = match state.cfg.keys_store.as_ref() {
        Some(KeysStoreConfig::Sqlite { path }) => Some(path.clone()),
        _ => None,
    };
    let mut keys = match keys_path.as_deref() {
        Some(path) => inspect(path, &crate::identity::store_sqlite::REQUIRED_TABLES).await,
        None => StoreSchema::not_configured(),
    };
    // 没接密钥库时应用状态里本来就是空，这一项就不出现。
    keys.gateway_sees = state.key_columns;
    ok_json(json!({
        "registry": registry,
        "keys": keys,
        "write_allowed": registry.compatible == Some(true),
    }))
}

// ─── M0.5 运行配置项 ────────────────────────────────────────────────────────
//
// 网关读取的环境变量清单，每项只报「是否已配置」。永不显示值——不是「把敏感值过滤掉」，
// 而是类型上就没有放值的地方：Config::env_is_set 只返回布尔，响应里每个条目恰好五个字段。

/// `GET /admin/config`：运行配置项清单 + 登记引用的凭证变量，全部只报是否已配置。
///
/// 条目恰好五个字段（名字、说明、是否必需、是否密钥、是否已配置），契约测试会数。
/// `credential_refs` 是数据驱动的名字：登记里各接入点的 `credential_ref`，没有登记就是空表。
pub async fn config(State(state): State<AppState>, headers: HeaderMap) -> Response {
    if let Err(resp) = authorize(&state, &headers) {
        return resp;
    }
    let items: Vec<serde_json::Value> = crate::config::ENV_ITEMS
        .iter()
        .map(|item| {
            json!({
                "name": item.name,
                "description": item.description,
                "required": item.required,
                "secret": item.secret,
                "configured": Config::env_is_set(item.name),
            })
        })
        .collect();
    let credential_refs: Vec<serde_json::Value> = state
        .registry_snapshot()
        .map(|registry| registry.credential_refs())
        .unwrap_or_default()
        .into_iter()
        .map(|name| json!({ "name": name, "configured": Config::env_is_set(&name) }))
        .collect();
    ok_json(json!({ "items": items, "credential_refs": credential_refs }))
}

// ─── M3.1 已加载的选路表 ───────────────────────────────────────────────────
//
// 网关把自己内存里的选路表交出来：每个模型组的候选接入点，按实际尝试的顺序。
// 界面照它展示——库里的顺序在待重载时可能和它不同，照库展示就是在误导人。
// 这是快照的只读视图，不探测任何东西。

/// `GET /admin/routes[?model=…]`：已加载的选路表。
///
/// 每组里的接入点顺序就是选路器逐个尝试的顺序（priority 降序、同优先级 id 升序）。
/// 给了 `model` 就只回这一个模型组；网关没加载这个模型 → 404 `group_not_found`。
pub async fn routes(
    State(state): State<AppState>,
    Query(query): Query<HashMap<String, String>>,
    headers: HeaderMap,
) -> Response {
    if let Err(resp) = authorize(&state, &headers) {
        return resp;
    }
    let Some(registry) = state.registry_snapshot() else {
        return admin_error(StatusCode::NOT_FOUND, "registry_not_configured");
    };
    let meta = registry.meta();
    let wanted = query.get("model").map(String::as_str);
    let groups: Vec<serde_json::Value> = registry
        .routes()
        .into_iter()
        .filter(|(model, _)| wanted.is_none_or(|name| name == *model))
        .map(|(model, list)| {
            json!({
                "model": model,
                "endpoints": list.iter().map(|endpoint| json!({
                    "id": endpoint.id,
                    "priority": endpoint.priority,
                    "native_format": endpoint.native_format.as_str(),
                    "upstream_model": endpoint.upstream_model,
                    "provider": endpoint.provider,
                })).collect::<Vec<_>>(),
            })
        })
        .collect();
    if wanted.is_some() && groups.is_empty() {
        return admin_error(StatusCode::NOT_FOUND, "group_not_found");
    }
    ok_json(json!({
        "registry_loaded": true,
        "loaded_at": meta.loaded_at,
        "content_hash": meta.content_hash,
        "groups": groups,
    }))
}

/// `GET /admin/quota-usage`：进程内配额计数快照（只读，不创建策略）。
pub async fn quota_usage(State(state): State<AppState>, headers: HeaderMap) -> Response {
    if let Err(resp) = authorize(&state, &headers) {
        return resp;
    }
    ok_json(json!({
        "sampled_at": crate::time::rfc3339_now(),
        "usage": crate::governance::quota_usage_snapshot(&state.quotas),
    }))
}

/// `POST /admin/route-preview`（M7.4）：输入模型、入口协议与归属，返回会打到哪个接入点与理由。
pub async fn route_preview(
    State(state): State<AppState>,
    headers: HeaderMap,
    body: axum::body::Bytes,
) -> Response {
    if let Err(resp) = authorize(&state, &headers) {
        return resp;
    }
    let input: serde_json::Value = match serde_json::from_slice(&body) {
        Ok(value) => value,
        Err(_) => return admin_error(StatusCode::BAD_REQUEST, "invalid_json"),
    };
    let Some(model) = input.get("model").and_then(|value| value.as_str()) else {
        return admin_error(StatusCode::BAD_REQUEST, "model_required");
    };
    let model = crate::model_name::strip_one_m_suffix(model).unwrap_or(model);
    let format_raw = input
        .get("entry_format")
        .and_then(|value| value.as_str())
        .unwrap_or("anthropic_messages");
    let Some(entry) = crate::registry::NativeFormat::parse(format_raw) else {
        return admin_error(StatusCode::BAD_REQUEST, "invalid_entry_format");
    };
    let org_id = input.get("org_id").and_then(|value| value.as_str());
    let key_allowed = input
        .get("key_allowed_models")
        .and_then(|value| value.as_str());
    let mut result = crate::router::preview_route(&state, model, entry);
    if let Some(registry) = state.registry_snapshot() {
        if !registry.is_model_visible(model, org_id) {
            result["selected_endpoint_id"] = json!(null);
            result["reason"] = json!("model_not_visible");
            result["visible"] = json!(false);
        } else if !crate::governance::key_allows_model(key_allowed, model) {
            result["selected_endpoint_id"] = json!(null);
            result["reason"] = json!("model_not_allowed_for_key");
            result["visible"] = json!(false);
        } else {
            result["visible"] = json!(true);
        }
    }
    ok_json(result)
}

/// `POST /admin/quota-spend`：管理面把按价格算出的当前周期金额消耗同步给网关（硬限金额判定用）。
pub async fn quota_spend(
    State(state): State<AppState>,
    headers: HeaderMap,
    body: axum::body::Bytes,
) -> Response {
    if let Err(resp) = authorize(&state, &headers) {
        return resp;
    }
    let input: serde_json::Value = match serde_json::from_slice(&body) {
        Ok(value) => value,
        Err(_) => return admin_error(StatusCode::BAD_REQUEST, "invalid_json"),
    };
    let mut entries = Vec::new();
    if let Some(items) = input.get("entries").and_then(|value| value.as_array()) {
        for item in items {
            let Some(kind) = item.get("scope_kind").and_then(|v| v.as_str()) else {
                continue;
            };
            let Some(id) = item.get("scope_id").and_then(|v| v.as_str()) else {
                continue;
            };
            let period = item
                .get("period")
                .and_then(|v| v.as_str())
                .unwrap_or("month");
            let spend = item
                .get("spent_micros")
                .and_then(|v| v.as_i64())
                .unwrap_or(0);
            entries.push((format!("{kind}:{id}:{period}"), spend));
        }
    }
    state.quotas.sync_spend(&entries);
    ok_json(json!({"synced": entries.len()}))
}

// ─── M1.4 / 7.4 熔断状态（只读）──────────────────────────────────────────────
//
// 内存里的熔断器快照：真实状态、连续失败、打开与冷却时间、最近失败时刻。
// **只读**：不调用 `for_key`（那会创建熔断器），也不改任何状态；不产生请求观测。
// 已加载但还没有流量的线路按 closed 补齐；重载后残留的旧键保留并标 loaded=false。
// 进程内状态，网关重启清零；时间均为 RFC 3339 UTC。

/// `GET /admin/circuits`：每条线路的熔断状态与最近失败时刻。
pub async fn circuits(State(state): State<AppState>, headers: HeaderMap) -> Response {
    if let Err(resp) = authorize(&state, &headers) {
        return resp;
    }
    let config = state.circuits.config();
    let config_view = json!({
        "failure_threshold": config.failure_threshold,
        "open_cooldown_ms": config.open_cooldown.as_millis() as u64,
        "half_open_successes": config.half_open_successes,
        "half_open_permits": config.half_open_permits,
    });
    let registry = state.registry_snapshot();
    // 已加载线路的元数据：id → (模型组名, 接入方, 上游模型名, 协议面)
    let mut meta: HashMap<String, (String, String, String, String)> = HashMap::new();
    if let Some(registry) = registry.as_ref() {
        for (model, list) in registry.routes() {
            for endpoint in list {
                meta.insert(
                    endpoint.id.clone(),
                    (
                        model.to_string(),
                        endpoint.provider.clone(),
                        endpoint.upstream_model.clone(),
                        endpoint.native_format.as_str().to_string(),
                    ),
                );
            }
        }
    }
    let rfc3339 =
        |secs: Option<i64>| secs.map(|value| crate::time::rfc3339_from_unix(value.max(0) as u64));
    let push_route_meta = |id: &str, item: &mut serde_json::Map<String, serde_json::Value>| {
        if let Some((model, provider, upstream, format)) = meta.get(id) {
            item.insert("provider".into(), json!(provider));
            item.insert("model_name".into(), json!(model));
            item.insert("upstream_model".into(), json!(upstream));
            item.insert("native_format".into(), json!(format));
        } else {
            item.insert("provider".into(), json!(null));
            item.insert("model_name".into(), json!(null));
            item.insert("upstream_model".into(), json!(null));
            item.insert("native_format".into(), json!(null));
        }
    };
    let mut seen: std::collections::HashSet<String> = std::collections::HashSet::new();
    let mut list: Vec<serde_json::Value> = Vec::new();
    for (key, snap) in state.circuits.snapshots() {
        seen.insert(key.clone());
        let mut item = serde_json::Map::new();
        item.insert("key".into(), json!(key));
        item.insert("state".into(), json!(snap.state.to_string()));
        item.insert(
            "consecutive_failures".into(),
            json!(snap.consecutive_failures),
        );
        item.insert(
            "consecutive_successes".into(),
            json!(snap.consecutive_successes),
        );
        item.insert(
            "half_open_in_flight".into(),
            json!(snap.half_open_in_flight),
        );
        item.insert("opened_at".into(), json!(rfc3339(snap.opened_at_unix)));
        item.insert("open_until".into(), json!(rfc3339(snap.open_until_unix)));
        item.insert(
            "cooldown_remaining_ms".into(),
            json!(snap.cooldown_remaining_ms),
        );
        item.insert(
            "last_failure_at".into(),
            json!(rfc3339(snap.last_failure_at_unix)),
        );
        item.insert("loaded".into(), json!(meta.contains_key(&key)));
        push_route_meta(&key, &mut item);
        list.push(serde_json::Value::Object(item));
    }
    // 已加载但还没有熔断器条目的线路：闭态补齐（不创建熔断器）。
    let mut missing: Vec<&String> = meta.keys().filter(|id| !seen.contains(*id)).collect();
    missing.sort();
    for key in missing {
        let mut item = serde_json::Map::new();
        item.insert("key".into(), json!(key));
        item.insert("state".into(), json!("closed"));
        item.insert("consecutive_failures".into(), json!(0));
        item.insert("consecutive_successes".into(), json!(0));
        item.insert("half_open_in_flight".into(), json!(0));
        item.insert("opened_at".into(), json!(null));
        item.insert("open_until".into(), json!(null));
        item.insert("cooldown_remaining_ms".into(), json!(null));
        item.insert("last_failure_at".into(), json!(null));
        item.insert("loaded".into(), json!(true));
        push_route_meta(key, &mut item);
        list.push(serde_json::Value::Object(item));
    }
    ok_json(json!({
        "sampled_at": crate::time::rfc3339_now(),
        "config": config_view,
        "circuits": list,
    }))
}

// ─── M2.4 连通性测试 ────────────────────────────────────────────────────────
//
// 由网关侧对一个已加载的接入点发一个最小请求，只回答「能不能到达」。
// 用的是已加载快照里的地址与凭证；不走选路、不碰熔断器、不产生用量事件。
// 停用的、改了还没重载的接入点不在快照里 → 404，不退回去查库。

/// `POST /admin/endpoints/{id}/probe`：由网关侧发一个最小合法请求，只回答「能不能到达」（任何 HTTP 响应即 reachable=true）；
/// 其中 2xx 说明线路能跑，401/403 是凭证被拒，400/422 是请求被拒（模型名或参数可能不对）。
///
/// 请求体可带 `{"stream": true}` 选流式模式（不选或 false 是非流式）：
/// - 非流式：最小合法请求（一句 hi、1 个输出 token），只回 `elapsed_ms`，不读响应体；
/// - 流式：让上游写约 200 字自我介绍，2xx 且是 SSE 时读完流量首字、总耗时、输出 token 数与速度。
///
/// 2xx 说明线路能跑，401/403 是凭证问题，400/422 是请求被拒（模型名或参数可能不对）。
/// 响应里的 `error` 只是类别标签（connect / timeout / …），不含地址与凭证。
pub async fn probe(
    State(state): State<AppState>,
    Path(endpoint_id): Path<String>,
    headers: HeaderMap,
    request_body: axum::body::Bytes,
) -> Response {
    if let Err(resp) = authorize(&state, &headers) {
        return resp;
    }
    let Some(registry) = state.registry_snapshot() else {
        return admin_error(StatusCode::NOT_FOUND, "registry_not_configured");
    };
    let Some(endpoint) = registry.find(&endpoint_id) else {
        return admin_error(StatusCode::NOT_FOUND, "endpoint_not_found");
    };
    let (url, outbound) = crate::probe::build_request(
        &endpoint.base_url,
        &endpoint.api_key,
        endpoint.native_format,
    );
    // 可选 {"stream": true}：没有体 / 解析失败都按非流式（老调用方不用改）
    let stream = serde_json::from_slice::<serde_json::Value>(&request_body)
        .ok()
        .and_then(|value| value.get("stream").and_then(serde_json::Value::as_bool))
        .unwrap_or(false);
    let payload = if stream {
        crate::probe::build_stream_body(&endpoint.upstream_model, endpoint.native_format)
    } else {
        crate::probe::build_body(&endpoint.upstream_model, endpoint.native_format)
    };
    let outcome = crate::probe::run(&state.client, &url, outbound, payload, stream).await;
    ok_json(json!({
        "endpoint_id": endpoint.id,
        "reachable": outcome.reachable,
        "status": outcome.status,
        "elapsed_ms": outcome.elapsed_ms,
        "error": outcome.error,
        "ttft_ms": outcome.ttft_ms,
        "total_ms": outcome.total_ms,
        "output_tokens": outcome.output_tokens,
        "tps": outcome.tps,
        "probed_at": crate::time::rfc3339_now(),
    }))
}

// ─── M0.2/M0.3 闭环 ──────────────────────────────────────────────────────────
//
// snapshot 同时给出「已加载快照」（endpoint_count / content_hash / loaded_at）与「库侧
// 探测」（db_endpoint_count / db_content_hash，来自 registry::probe_db）以及结论 `in_sync`：
// - in_sync = true：两边一致，没有待重载；
// - in_sync = false：「库里改了、网关还没生效」，唯一的解法是 POST /admin/reload；
// - 探测失败（库被删 / 表结构坏）→ db_error 原样上报，in_sync = false，不假装同步。
//
// 这是派生状态，不需要 pending_reload 表：改了库就能算出来，重启网关后重新加载，
// 欠的账自动清零。「哪次变更待重载」的归因由 admin apply 落审计记录时承担。

use axum::{
    extract::{Path, Query, State},
    http::{header, HeaderMap, StatusCode},
    response::{IntoResponse, Response},
};
use std::collections::HashMap;

use serde_json::json;

use crate::app::AppState;
use crate::auth::verify_static_token;
use crate::config::{Config, KeysStoreConfig};
use crate::registry::{probe_db, DbProbe, Registry, RegistryError};
use crate::schema::{inspect, StoreSchema};
use crate::version;

/// 401 的响应体。message 明确说 admin token，避免运维误以为是客户端凭据配错。
const ADMIN_AUTH_ERROR_BODY: &str =
    r#"{"type":"error","error":{"type":"authentication_error","message":"invalid admin token"}}"#;

const CONTENT_TYPE_JSON: &str = "application/json";
const CACHE_NO_STORE: &str = "no-store";

/// 管理响应的公共头：JSON、`cache-control: no-store`（反代不得缓存管理状态）。
fn admin_headers() -> [(header::HeaderName, &'static str); 2] {
    [
        (header::CONTENT_TYPE, CONTENT_TYPE_JSON),
        (header::CACHE_CONTROL, CACHE_NO_STORE),
    ]
}

fn admin_error(status: StatusCode, code: &str) -> Response {
    (
        status,
        admin_headers(),
        json!({ "error": code }).to_string(),
    )
        .into_response()
}

fn ok_json(value: serde_json::Value) -> Response {
    (StatusCode::OK, admin_headers(), value.to_string()).into_response()
}

fn unauthorized() -> Response {
    (
        StatusCode::UNAUTHORIZED,
        admin_headers(),
        ADMIN_AUTH_ERROR_BODY,
    )
        .into_response()
}

/// 管理守卫。Err(resp) = 守卫拦截，直接把它返回给客户端。
fn authorize(state: &AppState, headers: &HeaderMap) -> Result<(), Response> {
    let Some(token) = state.cfg.admin_token.as_ref() else {
        return Err(admin_error(StatusCode::NOT_FOUND, "admin_surface_disabled"));
    };
    if verify_static_token(headers, token).is_err() {
        return Err(unauthorized());
    }
    Ok(())
}

/// `GET /admin/snapshot`：已加载快照的元数据 + 库侧探测 + `in_sync` 结论。
///
/// 哈希算法的契约见 `registry::SnapshotMeta::content_hash` 的文档；库侧探测由
/// `registry::probe_db` 用同一套读取与序列化完成，管理面不需要自己复算哈希。
/// `GET /admin/presets`：接入方模板目录（M2.1）。只读，随二进制版本走。
///
/// 目录解析失败时报 500 并带上原因——不能假装「目录是空的」，那会让界面以为没有可用模板。
pub async fn presets(State(state): State<AppState>, headers: HeaderMap) -> Response {
    if let Err(resp) = authorize(&state, &headers) {
        return resp;
    }
    match crate::presets::all() {
        Ok(list) => ok_json(json!({ "presets": list })),
        Err(error) => admin_error(
            StatusCode::INTERNAL_SERVER_ERROR,
            &format!("presets_invalid: {error}"),
        ),
    }
}

pub async fn snapshot(State(state): State<AppState>, headers: HeaderMap) -> Response {
    if let Err(resp) = authorize(&state, &headers) {
        return resp;
    }
    let Some(registry) = state.registry_snapshot() else {
        return admin_error(StatusCode::NOT_FOUND, "registry_not_configured");
    };
    let meta = registry.meta();

    // 库侧探测：探测失败（库被删 / 表结构坏 / 权限丢了）如实上报，不假装同步。
    let probe: Option<Result<DbProbe, RegistryError>> = match state.cfg.registry_path.as_ref() {
        Some(path) => Some(probe_db(path).await),
        None => None,
    };
    let in_sync = matches!(&probe, Some(Ok(p)) if p.content_hash == meta.content_hash);
    let (db_count, db_hash, db_error) = match probe {
        Some(Ok(p)) => (
            serde_json::Value::from(p.endpoint_count),
            serde_json::Value::from(p.content_hash),
            serde_json::Value::Null,
        ),
        Some(Err(e)) => (
            serde_json::Value::Null,
            serde_json::Value::Null,
            serde_json::Value::from(e.to_string()),
        ),
        // registry 存在而路径缺失在装配上不可能；防御性处理，不 panic。
        None => (
            serde_json::Value::Null,
            serde_json::Value::Null,
            serde_json::Value::from("registry path not configured"),
        ),
    };

    ok_json(json!({
        "registry_loaded": true,
        "endpoint_count": meta.endpoint_count,
        "content_hash": meta.content_hash,
        "loaded_at": meta.loaded_at,
        "db_sampled_at": crate::time::rfc3339_now(),
        "db_endpoint_count": db_count,
        "db_content_hash": db_hash,
        "in_sync": in_sync,
        "db_error": db_error,
        // M2.1：启动时被跳过的接入点（缺密钥、缺总钥匙、解不开密文）。
        // 只含接入点 id 与变量名，不含密钥材料；空数组表示没有跳过任何行。
        "diagnostics": registry.diagnostics(),
    }))
}

/// `POST /admin/reload`：重新加载登记库并原子替换快照（M0.3）。
///
/// - 成功 → 200，新快照的元数据；
/// - 失败 → 500 + 失败原因（`RegistryError` 文案，不含路径与凭证值），
///   **旧快照原样保留**，绝不报成功——「配置改坏了」必须显式摆在台面上，
///   响应里的 kept_* 字段让运维看到还在用哪一版；
/// - 只影响登记；虚拟密钥每请求查库，无需重载。
///
/// 加载在写锁外完成，锁内只有指针替换（见 `AppState::registry` 的注释），
/// 转发中的请求拿着旧 Arc 跑完，互不干扰。
pub async fn reload(State(state): State<AppState>, headers: HeaderMap) -> Response {
    if let Err(resp) = authorize(&state, &headers) {
        return resp;
    }
    let Some(path) = state.cfg.registry_path.clone() else {
        return admin_error(StatusCode::NOT_FOUND, "registry_not_configured");
    };
    match Registry::load(&path).await {
        Ok(loaded) => {
            let meta = loaded.meta().clone();
            let groups = loaded.group_count();
            // 统计时区配置随登记快照一起生效；失败时旧快照与旧偏移都保留。
            state.usage_day_offset.store(
                loaded.day_offset_minutes(),
                std::sync::atomic::Ordering::Relaxed,
            );
            // V1.2 运行时设置随快照一起生效：时序 / 重试与熔断阈值；移除设置时回到启动环境变量。
            let timing = loaded
                .timing_policy()
                .map(|timing| crate::config::UpstreamTiming {
                    connect_timeout: std::time::Duration::from_millis(timing.connect_timeout_ms),
                    headers_timeout: std::time::Duration::from_millis(timing.headers_timeout_ms),
                    max_retries: timing.max_retries,
                })
                .unwrap_or(state.cfg.upstream);
            *state
                .timing
                .write()
                .unwrap_or_else(std::sync::PoisonError::into_inner) = timing;
            let circuit = loaded
                .circuit_policy()
                .map(|circuit| crate::config::CircuitBreakerConfig {
                    failure_threshold: circuit.failure_threshold,
                    open_cooldown: std::time::Duration::from_millis(circuit.open_cooldown_ms),
                    half_open_successes: circuit.half_open_successes,
                    half_open_permits: circuit.half_open_permits,
                })
                .unwrap_or_else(|| state.cfg.circuit.clone());
            state.circuits.set_config(circuit);
            *state
                .registry
                .write()
                .unwrap_or_else(std::sync::PoisonError::into_inner) =
                Some(std::sync::Arc::new(loaded));
            ok_json(json!({
                "reloaded": true,
                "endpoint_count": meta.endpoint_count,
                "content_hash": meta.content_hash,
                "loaded_at": meta.loaded_at,
                "group_count": groups,
            }))
        }
        Err(e) => {
            let kept = state.registry_snapshot();
            (
                StatusCode::INTERNAL_SERVER_ERROR,
                admin_headers(),
                json!({
                    "error": "registry_reload_failed",
                    "reason": e.to_string(),
                    "kept_endpoint_count": kept.as_ref().map(|r| r.meta().endpoint_count),
                    "kept_content_hash": kept.as_ref().map(|r| r.meta().content_hash.clone()),
                })
                .to_string(),
            )
                .into_response()
        }
    }
}
