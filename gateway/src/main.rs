//! 进程入口：init tracing → Config::try_from_env → build_client → serve。
//!
//! 装配点，不含业务。路由：/healthz、/v1/models、/v1/messages、/v1/chat/completions、/v1/responses、
//! /admin/version、/admin/snapshot、/admin/reload、/admin/schema、/admin/config 与 /admin/endpoints/{id}/probe
//! （规划 M0.1–M0.5、M2.4，`GATEWAY_ADMIN_TOKEN` 守卫）。
//! forward / observe 的行为由各自 WP 在自己的文件填充；本文件只负责 mod 声明与挂载。

mod admin;
mod admin_apply;
mod anthropic_chat;
mod app;
mod auth;
mod backup;
mod balance;
mod body_limit;
mod chat;
mod circuit;
mod config;
mod convert_common;
mod cors;
mod edge;
mod forward;
mod governance;
mod identity;
mod import_credentials;
mod mcp_bridge;
mod messages;
mod migrate;
mod model_name;
mod models;
mod observe;
mod pipeline;
mod presets;
mod probe;
mod registry;
mod request_ctx;
mod responses;
mod router;
mod schema;
mod secret;
mod secret_box;
mod stream_finish;
mod time;
mod upstream;
mod usage;
mod usage_time;
mod version;
mod wire;

use std::sync::atomic::{AtomicI32, Ordering};
use std::{io, sync::Arc};

use axum::{
    routing::{get, post},
    Router,
};
use tokio::net::TcpListener;
use tracing::info;

use app::AppState;
use config::{Config, KeysStoreConfig};
use identity::store_sqlite::SqliteKeyResolver;
use identity::VirtualKeyResolver;

#[tokio::main]
async fn main() {
    version::record_start();
    // 迁移只在命令行跑：不是 `admin migrate` 就返回 None，继续往下走。
    if let Some(code) = migrate::maybe_run().await {
        std::process::exit(code);
    }
    // 密钥搬迁也只在命令行跑：不是 `admin import-credentials` 就返回 None。
    if let Some(code) = import_credentials::maybe_run().await {
        std::process::exit(code);
    }
    if let Some(code) = backup::maybe_run().await {
        std::process::exit(code);
    }
    if let Some(code) = admin_apply::maybe_run().await {
        std::process::exit(code);
    }

    observe::init();
    let cfg = match Config::try_from_env() {
        Ok(c) => Arc::new(c),
        Err(e) => {
            eprintln!("{e}");
            std::process::exit(2);
        }
    };
    observe::log_startup(&cfg);
    let client = match upstream::build_client(cfg.client_profile, cfg.upstream.connect_timeout) {
        Ok(c) => c,
        Err(_e) => {
            // 不打印 e（可能含代理 URL）；只说类别
            eprintln!("failed to build upstream client");
            std::process::exit(2);
        }
    };
    // 主题1：按存储类型装配解析器。语义层只拿到 `Arc<dyn VirtualKeyResolver>`，不知道下面是什么存储。
    let mut key_columns = None;
    let identity: Option<Arc<dyn VirtualKeyResolver>> = match cfg.keys_store.as_ref() {
        Some(KeysStoreConfig::Sqlite { path }) => match SqliteKeyResolver::open(path).await {
            // 可选列的探测结果趁解析器还是具体类型时接住：一进 `dyn` 就没人看得到它探到了什么。
            Ok((resolver, columns)) => {
                key_columns = Some(columns);
                Some(Arc::new(resolver))
            }
            Err(e) => {
                eprintln!("{e}");
                std::process::exit(2);
            }
        },
        Some(KeysStoreConfig::Redis) => {
            // 接缝：本版本没有 Redis 适配器。明确失败，不静默回退到静态 token。
            eprintln!("GATEWAY_KEYS_STORE=redis is not implemented in this version");
            std::process::exit(2);
        }
        None => None,
    };
    if let Err(e) = serve(cfg, client, identity, key_columns).await {
        eprintln!("serve failed: {e}");
        std::process::exit(1);
    }
}

/// 监听并服务，直到收到停止信号（SIGINT 或 SIGTERM）。
/// 错误信息只含监听地址，不含配置其它字段。
pub async fn serve(
    cfg: Arc<Config>,
    client: reqwest::Client,
    identity: Option<Arc<dyn VirtualKeyResolver>>,
    key_columns: Option<crate::schema::OptionalColumns>,
) -> io::Result<()> {
    let addr = cfg.listen_addr;
    let listener = TcpListener::bind(addr)
        .await
        .map_err(|e| io::Error::new(e.kind(), format!("listen {addr} failed: {e}")))?;
    info!(listen = %addr, "listening");

    // 主题2：有界旁路队列。消费者任务只写日志；停机时请求路径不等队列排空。
    let usage_day_offset = Arc::new(AtomicI32::new(0));
    let (usage, usage_receiver) =
        crate::usage::sender::ObservationSender::channel(cfg.usage_queue_capacity);
    let write_metrics = Arc::new(crate::usage::sink::UsageWriteMetrics::default());
    let sink: std::sync::Arc<dyn crate::usage::sink::UsageSink> = match &cfg.usage_sink {
        crate::config::UsageSinkConfig::Log => std::sync::Arc::new(crate::usage::sink::LogSink),
        crate::config::UsageSinkConfig::Sqlite { path } => {
            match crate::usage::sink::SqliteSink::open_with_offset_metrics(
                path,
                usage_day_offset.clone(),
                write_metrics.clone(),
            )
            .await
            {
                Ok(s) => std::sync::Arc::new(s),
                Err(e) => {
                    eprintln!("usage sink sqlite open failed: {e}");
                    std::process::exit(2);
                }
            }
        }
        crate::config::UsageSinkConfig::Both { path } => {
            match crate::usage::sink::SqliteSink::open_with_offset_metrics(
                path,
                usage_day_offset.clone(),
                write_metrics.clone(),
            )
            .await
            {
                Ok(s) => std::sync::Arc::new(crate::usage::sink::TeeSink::new(
                    std::sync::Arc::new(crate::usage::sink::LogSink),
                    std::sync::Arc::new(s),
                )),
                Err(e) => {
                    eprintln!("usage sink sqlite open failed: {e}");
                    std::process::exit(2);
                }
            }
        }
    };
    let usage_write = match &cfg.usage_sink {
        crate::config::UsageSinkConfig::Log => None,
        _ => Some(write_metrics),
    };
    tokio::spawn(crate::usage::sender::consume_with_sink(
        usage_receiver,
        sink,
    ));

    // 计数旁路：周期日志（60s）+ 停机摘要。计数不含任何身份值，只有三个整数。
    let counters = usage.clone();
    tokio::spawn(async move {
        let mut interval = tokio::time::interval(std::time::Duration::from_secs(60));
        interval.tick().await; // 跳过立即触发的那一次
        loop {
            interval.tick().await;
            let (dropped, dropped_closed, missing, discards) = counters.counters();
            info!(
                dropped,
                dropped_closed,
                missing_model = missing,
                attribution_discards = discards,
                "usage_counters"
            );
        }
    });

    // 登记是可选能力：没配库就完全不加载，行为与接线前一致。
    // 同时保留一个只读连接池给数据面实时读取组织层、密钥层与团队成员预算（#140/#485 共享配额契约）。
    let (registry, registry_pool) = match cfg.registry_path.as_ref() {
        Some(path) => match crate::registry::Registry::load(path).await {
            Ok(loaded) => {
                let pool = match crate::registry::open_runtime_pool(path).await {
                    Ok(pool) => pool,
                    Err(e) => {
                        eprintln!("{e}");
                        std::process::exit(2);
                    }
                };
                info!(groups = loaded.group_count(), "registry loaded");
                (Some(std::sync::Arc::new(loaded)), Some(pool))
            }
            Err(e) => {
                // 配了却读不出来：明确失败退出，不静默退回单上游。
                eprintln!("{e}");
                std::process::exit(2);
            }
        },
        None => (None, None),
    };

    // 登记快照加载完成后把统计时区偏移交给 sink；没配登记库或设置缺失就是 0（UTC）。
    if let Some(loaded) = registry.as_ref() {
        usage_day_offset.store(loaded.day_offset_minutes(), Ordering::Relaxed);
    }
    // V1.2 运行时设置：登记里有设置就用设置，没有就用启动环境变量。
    let (_routing_initial, timing_initial, circuit_initial, mcp_circuit_initial) = match registry
        .as_ref()
    {
        Some(loaded) => {
            let timing = loaded
                .timing_policy()
                .map(|timing| crate::config::UpstreamTiming {
                    connect_timeout: std::time::Duration::from_millis(timing.connect_timeout_ms),
                    headers_timeout: std::time::Duration::from_millis(timing.headers_timeout_ms),
                    max_retries: timing.max_retries,
                })
                .unwrap_or(cfg.upstream);
            let circuit = loaded
                .circuit_policy()
                .map(|circuit| crate::config::CircuitBreakerConfig {
                    failure_threshold: circuit.failure_threshold,
                    open_cooldown: std::time::Duration::from_millis(circuit.open_cooldown_ms),
                    half_open_successes: circuit.half_open_successes,
                    half_open_permits: circuit.half_open_permits,
                })
                .unwrap_or_else(|| cfg.circuit.clone());
            (
                loaded.routing_policy().clone(),
                timing,
                circuit,
                loaded.mcp_policy().circuit_config(),
            )
        }
        None => (
            crate::registry::RoutingPolicy::default(),
            cfg.upstream,
            cfg.circuit.clone(),
            crate::config::CircuitBreakerConfig::default(),
        ),
    };
    // 被拒请求的落库端：用量 sink 是 sqlite / both 时才有库文件。
    let rejected = match &cfg.usage_sink {
        crate::config::UsageSinkConfig::Sqlite { path }
        | crate::config::UsageSinkConfig::Both { path } => {
            match crate::usage::sink::RejectedSink::open(path).await {
                Ok(sink) => Some(std::sync::Arc::new(sink)),
                Err(e) => {
                    eprintln!("rejected request sink open failed: {e}");
                    std::process::exit(2);
                }
            }
        }
        crate::config::UsageSinkConfig::Log => None,
    };
    let balance_client = match upstream::build_client(
        crate::config::ClientProfile::NoRedirect,
        cfg.upstream.connect_timeout,
    ) {
        Ok(client) => client,
        Err(_) => {
            // 余额查询出站永远不跟随重定向；不打印底层错误（可能含代理 URL）。
            eprintln!("failed to build balance client");
            std::process::exit(2);
        }
    };
    let state = AppState {
        circuits: std::sync::Arc::new(crate::circuit::CircuitBreakers::new(circuit_initial)),
        mcp_circuits: std::sync::Arc::new(crate::circuit::CircuitBreakers::new(
            mcp_circuit_initial,
        )),
        registry: std::sync::Arc::new(std::sync::RwLock::new(registry)),
        cfg,
        client,
        identity,
        key_columns,
        usage,
        usage_day_offset,
        usage_write,
        quotas: std::sync::Arc::new(crate::governance::QuotaGovernor::new()),
        registry_pool,
        rejected,
        timing: std::sync::Arc::new(std::sync::RwLock::new(timing_initial)),
        balance: std::sync::Arc::new(crate::balance::BalanceService::new(balance_client)),
    };
    let usage_counters = state.usage.clone();
    let app = Router::new()
        .route("/healthz", get(observe::healthz))
        .route("/admin/version", get(admin::version))
        .route("/admin/schema", get(admin::schema))
        .route("/admin/config", get(admin::config))
        .route("/admin/presets", get(admin::presets))
        .route("/admin/routes", get(admin::routes))
        .route("/admin/circuits", get(admin::circuits))
        .route("/admin/usage-health", get(admin::usage_health))
        .route("/admin/quota-usage", get(admin::quota_usage))
        .route("/admin/route-preview", post(admin::route_preview))
        .route("/admin/quota-spend", post(admin::quota_spend))
        .route("/admin/endpoints/{id}/probe", post(admin::probe))
        .route("/admin/providers/{id}/models", post(admin::provider_models))
        .route(
            "/admin/providers/{id}/balance",
            post(admin::provider_balance),
        )
        .route("/admin/snapshot", get(admin::snapshot))
        .route("/admin/reload", post(admin::reload))
        .route("/v1/models", get(models::handle_models))
        .route("/v1/messages", post(messages::handle_messages))
        .route("/v1/chat/completions", post(chat::handle_chat_completions))
        .route("/v1/responses", post(responses::handle_responses))
        .layer(edge::router_body_limit(&state.cfg.edge))
        .layer(axum::middleware::from_fn_with_state(
            state.clone(),
            cors::cors_middleware,
        ))
        .with_state(state);

    axum::serve(
        listener,
        app.into_make_service_with_connect_info::<std::net::SocketAddr>(),
    )
    .with_graceful_shutdown(shutdown_signal())
    .await?;
    // 停机摘要：进程退出前把三个计数留下，不等待队列排空。
    let (dropped, dropped_closed, missing, discards) = usage_counters.counters();
    info!(
        dropped,
        dropped_closed,
        missing_model = missing,
        attribution_discards = discards,
        "usage_counters"
    );
    Ok(())
}

/// 停止信号：SIGINT（Ctrl-C）与 SIGTERM（容器编排的 `docker stop` / `kubectl`）。
///
/// 任一先到都触发**同一个**优雅关闭（`with_graceful_shutdown` 的语义不变，只扩展触发信号集合）。
/// 非 unix 平台没有 SIGTERM，退化为只监听 Ctrl-C，保证跨平台可编译。
///
/// 注册失败按现有风格 `expect` panic——静默降级会让人以为停机是优雅的。
async fn shutdown_signal() {
    #[cfg(unix)]
    {
        use tokio::signal::unix::{signal, SignalKind};

        let mut sigterm = signal(SignalKind::terminate()).expect("install SIGTERM handler");
        tokio::select! {
            res = tokio::signal::ctrl_c() => {
                res.expect("install Ctrl-C signal handler");
                info!(signal = "SIGINT", "shutdown requested");
            }
            _ = sigterm.recv() => {
                info!(signal = "SIGTERM", "shutdown requested");
            }
        }
    }
    #[cfg(not(unix))]
    {
        tokio::signal::ctrl_c()
            .await
            .expect("install Ctrl-C signal handler");
        info!(signal = "SIGINT", "shutdown requested");
    }
}
