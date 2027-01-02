//! 议题 #286 存储配置描述符与测试编译替身 `standin`（测试编译内，经 `identity/mod.rs` 末尾一行接线）：
//!
//! ```ignore
//! #[cfg(test)]
//! mod store_config_descriptor_286_tests;
//! ```
//!
//! 依赖顺序：本测试文件假设 #285 已合入 main（提供 `identity::adapter`：`StoreAdapter`、`OpenedStore`、
//! `StoreSelection`、`open_store`、`StartupFailure`、`CapabilitySnapshot`、`SchemaSource` 以及同一
//! `crate::serve` 入口），#286 实现待 #285 合入后同步 main 再落地。
//!
//! 测试锁定的最小测试编译内接缝（实现命名可调整，但须在 `identity::adapter` 暴露同名项或别名；
//! 只调整导入别名，不得改断言）：
//! - `identity::adapter::StoreConfigRegistry::{production, with_standin, resolve_keys_store, selection}`
//!   - `production()` 只注册 `sqlite`/`redis`；`with_standin()`（仅 `cfg(test)`）额外注册 `standin`；
//!   - `resolve_keys_store(&self, get: &dyn Fn(&'static str) -> Result<String, std::env::VarError>)`
//!     返回 `Result<Option<KeysStoreConfig>, E>`（`E: Display`，测试只取 `to_string()`）；
//!   - `selection(&self, Option<&KeysStoreConfig>) -> StoreSelection`。
//! - `crate::config::env_items_for(&StoreConfigRegistry) -> Vec<EnvItem>`：共享运行配置项 +
//!   注册表内各描述符声明的连接项，按名称排序、去重；`/admin/config` 与防漂移测试读同一聚合源。
//! - `KeysStoreConfig` 为中性配置（类型名 + 不透明连接信息），`Debug` 只输出类型名。
//! - 测试编译替身描述符 `standin`：连接项 `GATEWAY_KEYS_STANDIN_ENDPOINT`（元数据与 SQLite 连接项
//!   同构：全局 `required=false`、`secret=false`；选中该类型时必填、trim 后非空、须 `memory://`
//!   前缀），合法时经同一 `registry.selection` → `open_store` → `crate::serve` 启动。
//! - 生产注册表不包含 `standin`，其解析失败文案仍为 `GATEWAY_KEYS_STORE must be one of: sqlite, redis`。
//!
//! 夹具只用明显测试哨兵（`agw286-*`），不读本机库/口令，不写绝对日期，端口由系统分配。

use std::collections::HashMap;
use std::env;
use std::net::SocketAddr;
use std::sync::Arc;
use std::time::{Duration, Instant};

use url::Url;

use super::adapter::{open_store, StoreConfigRegistry};
use crate::config::{
    ChatEntryConfig, CircuitBreakerConfig, ClientProfile, Config, KeysStoreConfig, UpstreamTiming,
    UsageSinkConfig,
};
use crate::edge::EdgePolicy;
use crate::secret::SecretString;

const INVALID_CHOICE: &str = "GATEWAY_KEYS_STORE must be one of: sqlite, redis";
const MISSING_SQLITE_PATH: &str = "GATEWAY_KEYS_SQLITE_PATH is required but not set";
const EMPTY_SQLITE_PATH: &str = "GATEWAY_KEYS_SQLITE_PATH is required to be a non-empty value";
const MISSING_STANDIN_ENDPOINT: &str = "GATEWAY_KEYS_STANDIN_ENDPOINT is required but not set";
const EMPTY_STANDIN_ENDPOINT: &str =
    "GATEWAY_KEYS_STANDIN_ENDPOINT is required to be a non-empty value";
const INVALID_STANDIN_ENDPOINT: &str = "GATEWAY_KEYS_STANDIN_ENDPOINT must be a memory:// endpoint";
const SQLITE_PATH_DESCRIPTION: &str = "密钥库路径；GATEWAY_KEYS_STORE 为 sqlite 时必需";

const STATIC_TOKEN: &str = "agw286-static-token-sentinel";
const UPSTREAM_KEY: &str = "agw286-upstream-key-sentinel";

fn resolve(
    registry: &StoreConfigRegistry,
    pairs: &[(&'static str, &str)],
) -> Result<Option<KeysStoreConfig>, String> {
    let map: HashMap<&'static str, String> =
        pairs.iter().map(|(k, v)| (*k, (*v).to_string())).collect();
    let get = move |key: &'static str| map.get(key).cloned().ok_or(env::VarError::NotPresent);
    match registry.resolve_keys_store(&get) {
        Ok(value) => Ok(value),
        Err(err) => Err(err.to_string()),
    }
}

fn resolve_ok(
    registry: &StoreConfigRegistry,
    pairs: &[(&'static str, &str)],
) -> Option<KeysStoreConfig> {
    match resolve(registry, pairs) {
        Ok(value) => value,
        Err(err) => panic!("配置应通过但失败：{err}；pairs={pairs:?}"),
    }
}

fn resolve_err(registry: &StoreConfigRegistry, pairs: &[(&'static str, &str)]) -> String {
    match resolve(registry, pairs) {
        Ok(_) => panic!("配置应被拒绝但通过：{pairs:?}"),
        Err(err) => err,
    }
}

// ─── AC-2：standin 连接项校验矩阵与只读自己的连接项 ───────────────────────────

#[test]
fn standin_connection_validation_matrix_matches_contract() {
    let registry = StoreConfigRegistry::with_standin();
    let sqlite_path_marker = "agw286-standin-sqlite-path-sentinel";
    let sqlite_path = format!("/tmp/{sqlite_path_marker}/keys.db");

    // 缺必需连接项：即使其他类型连接项或旧名有值也不替代、不回显。
    let msg = resolve_err(
        &registry,
        &[
            ("GATEWAY_KEYS_STORE", "standin"),
            ("GATEWAY_KEYS_SQLITE_PATH", sqlite_path.as_str()),
            ("GATEWAY_KEYS_DB", sqlite_path.as_str()),
        ],
    );
    assert_eq!(msg, MISSING_STANDIN_ENDPOINT);
    assert!(!msg.contains(sqlite_path.as_str()), "{msg}");
    assert!(!msg.contains(sqlite_path_marker), "{msg}");
    assert!(!msg.contains("GATEWAY_KEYS_SQLITE_PATH"), "{msg}");

    // 空白连接项：逐字文案。
    for blank in ["", "   ", "\t", " \t "] {
        let msg = resolve_err(
            &registry,
            &[
                ("GATEWAY_KEYS_STORE", "standin"),
                ("GATEWAY_KEYS_STANDIN_ENDPOINT", blank),
                ("GATEWAY_KEYS_SQLITE_PATH", sqlite_path.as_str()),
            ],
        );
        assert_eq!(msg, EMPTY_STANDIN_ENDPOINT, "空白值 {blank:?}");
        assert!(!msg.contains(sqlite_path_marker), "{msg}");
    }

    // 非 `memory://` 前缀：逐字文案，不回显实际值。
    let bad_endpoints = vec![
        "http://127.0.0.1:9/keys".to_string(),
        "memory:/agw286".to_string(),
        "memory:agw286".to_string(),
        "MEMORY://agw286-host".to_string(),
        "file:///tmp/agw286-sentinel".to_string(),
        format!("agw286-bad-endpoint-{}", uuid::Uuid::new_v4().simple()),
    ];
    for bad in &bad_endpoints {
        let msg = resolve_err(
            &registry,
            &[
                ("GATEWAY_KEYS_STORE", "standin"),
                ("GATEWAY_KEYS_STANDIN_ENDPOINT", bad.as_str()),
            ],
        );
        assert_eq!(msg, INVALID_STANDIN_ENDPOINT, "非法连接项 {bad:?}");
        assert!(
            !msg.contains(bad.as_str()),
            "错误文案不得回显实际值 {bad:?}：{msg}"
        );
        assert!(!msg.contains("agw286-"), "错误文案不得回显哨兵：{msg}");
    }

    // 合法 `memory://…`：带首尾空白与带空白的存储类型都 trim 后生效；Debug 只输出类型名。
    let endpoint = format!(
        "  memory://agw286-standin-{}  ",
        uuid::Uuid::new_v4().simple()
    );
    let resolved = resolve_ok(
        &registry,
        &[
            ("GATEWAY_KEYS_STORE", " standin "),
            ("GATEWAY_KEYS_STANDIN_ENDPOINT", endpoint.as_str()),
            ("GATEWAY_KEYS_SQLITE_PATH", "   "),
            ("GATEWAY_KEYS_DB", "/tmp/agw286-legacy-sentinel/legacy.db"),
        ],
    )
    .expect("合法 standin 配置应解析出中性配置");
    let dbg = format!("{resolved:?}");
    assert!(dbg.contains("standin"), "Debug 应包含存储类型名：{dbg}");
    assert!(
        !dbg.contains("memory://") && !dbg.contains("agw286-standin-"),
        "Debug 不得暴露连接值：{dbg}"
    );
    assert!(
        !dbg.contains("GATEWAY_KEYS_STANDIN_ENDPOINT") && !dbg.contains("GATEWAY_KEYS_SQLITE_PATH"),
        "Debug 不得暴露配置项名或路径：{dbg}"
    );
}

#[test]
fn connection_items_are_isolated_between_stores() {
    let production = StoreConfigRegistry::production();
    let path_marker = "agw286-isolation-sqlite-path";
    let path = format!("/tmp/{path_marker}/keys.db");
    let bad_standin_endpoint = "http://127.0.0.1:9/not-memory";

    // sqlite 只读自己的连接项：缺项/空白不被他类型连接项满足，也不报他类型错误。
    let msg = resolve_err(
        &production,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_STANDIN_ENDPOINT", bad_standin_endpoint),
        ],
    );
    assert_eq!(msg, MISSING_SQLITE_PATH);
    let msg = resolve_err(
        &production,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", "   "),
            ("GATEWAY_KEYS_STANDIN_ENDPOINT", bad_standin_endpoint),
        ],
    );
    assert_eq!(msg, EMPTY_SQLITE_PATH);

    // sqlite 合法配置不因他类型连接项非法而失败，也不混入其值。
    let resolved = resolve_ok(
        &production,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", path.as_str()),
            ("GATEWAY_KEYS_STANDIN_ENDPOINT", bad_standin_endpoint),
        ],
    )
    .expect("sqlite 合法配置应通过");
    let dbg = format!("{resolved:?}");
    assert!(dbg.contains("sqlite"), "{dbg}");
    assert!(
        !dbg.contains(path_marker) && !dbg.contains("/tmp/"),
        "{dbg}"
    );
    assert!(!dbg.contains("not-memory"), "{dbg}");

    // standin 只读自己的连接项：sqlite 连接项空白/缺失不影响。
    let with_standin = StoreConfigRegistry::with_standin();
    let endpoint = format!(
        "memory://agw286-isolation-{}",
        uuid::Uuid::new_v4().simple()
    );
    let resolved = resolve_ok(
        &with_standin,
        &[
            ("GATEWAY_KEYS_STORE", "standin"),
            ("GATEWAY_KEYS_STANDIN_ENDPOINT", endpoint.as_str()),
            ("GATEWAY_KEYS_SQLITE_PATH", "   "),
        ],
    )
    .expect("standin 合法配置应通过");
    let dbg = format!("{resolved:?}");
    assert!(dbg.contains("standin"), "{dbg}");
    assert!(
        !dbg.contains(endpoint.as_str()) && !dbg.contains("memory://"),
        "{dbg}"
    );

    // 生产注册表不识别 standin（测试编译下也一样），不回显输入。
    let msg = resolve_err(
        &production,
        &[
            ("GATEWAY_KEYS_STORE", "standin"),
            ("GATEWAY_KEYS_STANDIN_ENDPOINT", endpoint.as_str()),
        ],
    );
    assert_eq!(msg, INVALID_CHOICE);
    assert!(!msg.contains("standin"), "{msg}");
    assert!(!msg.contains("memory://"), "{msg}");
}

// ─── AC-3：standin 描述符只在测试注册表、清单聚合与元数据归描述符 ─────────────

#[test]
fn standin_descriptor_is_registered_only_in_test_registry() {
    let production = StoreConfigRegistry::production();
    let prod_items = crate::config::env_items_for(&production);
    let prod_names: Vec<&str> = prod_items.iter().map(|item| item.name).collect();
    let mut sorted = prod_names.clone();
    sorted.sort_unstable();
    assert_eq!(prod_names, sorted, "聚合清单应按名称排序");
    sorted.dedup();
    assert_eq!(sorted.len(), prod_names.len(), "聚合清单名称不得重复");

    let sqlite = prod_items
        .iter()
        .find(|item| item.name == "GATEWAY_KEYS_SQLITE_PATH")
        .expect("生产聚合清单应包含描述符声明的 SQLite 连接项");
    assert_eq!(
        sqlite.description, SQLITE_PATH_DESCRIPTION,
        "SQLite 连接项说明应逐字不变"
    );
    assert!(
        !sqlite.required && !sqlite.secret,
        "SQLite 连接项元数据应不变"
    );
    assert!(
        prod_items
            .iter()
            .all(|item| item.name != "GATEWAY_KEYS_STANDIN_ENDPOINT"),
        "生产聚合清单不得包含测试编译替身连接项"
    );
    assert!(
        prod_items.iter().all(|item| !item.name.contains("STANDIN")),
        "生产聚合清单不得出现测试编译替身项"
    );

    // 生产注册表支持取值仍为 sqlite, redis，且拒绝 standin 与未知取值、不回显输入。
    for bad in ["standin", "agw286-unknown-store-sentinel"] {
        let msg = resolve_err(&production, &[("GATEWAY_KEYS_STORE", bad)]);
        assert_eq!(msg, INVALID_CHOICE, "生产注册表取值 {bad:?}");
        assert!(!msg.contains(bad), "不得回显非法输入：{msg}");
    }

    // 测试注册表额外聚合 standin 连接项，元数据与 SQLite 连接项同构；其余项与生产聚合一致。
    let with_standin = StoreConfigRegistry::with_standin();
    let items = crate::config::env_items_for(&with_standin);
    let standin = items
        .iter()
        .find(|item| item.name == "GATEWAY_KEYS_STANDIN_ENDPOINT")
        .expect("测试注册表聚合清单应包含 standin 连接项");
    assert_eq!(standin.required, false, "standin 连接项全局 required=false");
    assert_eq!(standin.secret, false, "standin 连接项全局 secret=false");
    assert!(
        !standin.description.trim().is_empty(),
        "standin 连接项应有非空说明"
    );
    let sqlite_with = items
        .iter()
        .find(|item| item.name == "GATEWAY_KEYS_SQLITE_PATH")
        .expect("测试聚合清单仍包含 SQLite 连接项");
    assert_eq!(sqlite_with.description, SQLITE_PATH_DESCRIPTION);
    assert!(!sqlite_with.required && !sqlite_with.secret);
    let item_names: Vec<&str> = items.iter().map(|item| item.name).collect();
    for name in &prod_names {
        assert!(
            item_names.contains(name),
            "测试注册表聚合清单应包含生产项 `{name}`"
        );
    }
    assert_eq!(
        items.len(),
        prod_items.len() + 1,
        "测试注册表只比生产聚合多一个 standin 连接项"
    );
    let mut item_sorted = item_names.clone();
    item_sorted.sort_unstable();
    assert_eq!(item_names, item_sorted, "测试聚合清单应按名称排序");
    item_sorted.dedup();
    assert_eq!(
        item_sorted.len(),
        item_names.len(),
        "测试聚合清单名称不得重复"
    );

    // 受支持取值列表由注册表 id 生成：含 standin 的测试注册表错误文案列出全部注册 id。
    let msg = resolve_err(
        &with_standin,
        &[("GATEWAY_KEYS_STORE", "agw286-unknown-store-sentinel")],
    );
    assert!(msg.contains("GATEWAY_KEYS_STORE"), "{msg}");
    for id in ["sqlite", "redis", "standin"] {
        assert!(
            msg.contains(id),
            "受支持取值列表应由注册表生成，缺少注册 id `{id}`：{msg}"
        );
    }
    assert!(
        !msg.contains("agw286-unknown-store-sentinel"),
        "支持取值文案不得回显非法输入：{msg}"
    );
}

// ─── AC-2/AC-3：standin 合法配置经同一装配与入口启动 ─────────────────────────

fn test_config(listen: SocketAddr, keys_store: Option<KeysStoreConfig>) -> Arc<Config> {
    Arc::new(Config {
        listen_addr: listen,
        upstream_base_url: Url::parse("http://127.0.0.1:9").expect("upstream url"),
        upstream_endpoint: "http://127.0.0.1:9/v1/messages".to_string(),
        gateway_token: SecretString::from_str_for_test(STATIC_TOKEN),
        upstream_api_key: SecretString::from_str_for_test(UPSTREAM_KEY),
        edge: EdgePolicy::passthrough_default(),
        client_profile: ClientProfile::NoRedirect,
        upstream: UpstreamTiming {
            connect_timeout: Duration::from_millis(500),
            headers_timeout: Duration::from_secs(5),
            max_retries: 0,
        },
        keys_store,
        usage_queue_capacity: 64,
        usage_sink: UsageSinkConfig::Log,
        circuit: CircuitBreakerConfig::default(),
        registry_path: None,
        admin_token: None,
        chat: ChatEntryConfig {
            default_max_tokens: 4096,
        },
        cors_origins: Vec::new(),
    })
}

fn http_client() -> reqwest::Client {
    reqwest::Client::builder()
        .no_proxy()
        .no_gzip()
        .connect_timeout(Duration::from_millis(500))
        .timeout(Duration::from_secs(5))
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .expect("build test http client")
}

struct RunningGateway {
    base: String,
    task: tokio::task::JoinHandle<std::io::Result<()>>,
}

impl Drop for RunningGateway {
    fn drop(&mut self) {
        self.task.abort();
    }
}

#[tokio::test]
async fn standin_valid_config_opens_and_serves_through_same_assembly_and_entry() {
    let registry = StoreConfigRegistry::with_standin();
    let sqlite_path_marker = "agw286-standin-serve-sqlite-path-sentinel";
    let sqlite_path = format!("/tmp/{sqlite_path_marker}/keys.db");
    let endpoint = format!(
        "memory://agw286-standin-serve-{}",
        uuid::Uuid::new_v4().simple()
    );
    let pairs: [(&'static str, &str); 3] = [
        ("GATEWAY_KEYS_STORE", " standin "),
        ("GATEWAY_KEYS_STANDIN_ENDPOINT", endpoint.as_str()),
        ("GATEWAY_KEYS_SQLITE_PATH", sqlite_path.as_str()),
    ];

    let probe_client = http_client();
    let mut running: Option<RunningGateway> = None;
    for attempt in 0..5 {
        let probe = std::net::TcpListener::bind("127.0.0.1:0").expect("bind probe port");
        let addr = probe.local_addr().expect("probe local addr");
        drop(probe);

        let resolved = resolve_ok(&registry, &pairs).expect("合法 standin 配置应解析成功");
        let dbg = format!("{resolved:?}");
        assert!(
            !dbg.contains(sqlite_path_marker) && !dbg.contains("memory://"),
            "中性配置 Debug 不得暴露连接值：{dbg}"
        );

        let opened = match open_store(registry.selection(resolved.as_ref())).await {
            Ok(Some(opened)) => opened,
            Ok(None) => panic!("standin 合法配置应经同一装配返回已打开存储"),
            Err(err) => panic!("standin 合法配置经真实装配失败：{err}"),
        };
        let cfg = test_config(addr, resolved);
        let client =
            crate::upstream::build_client(cfg.client_profile, cfg.upstream.connect_timeout)
                .expect("build upstream client");
        let task = tokio::spawn(async move { crate::serve(cfg, client, Some(opened)).await });
        let base = format!("http://{addr}");

        let deadline = Instant::now() + Duration::from_secs(5);
        loop {
            if task.is_finished() {
                match task.await {
                    Ok(Ok(())) => panic!("serve 意外退出（未就绪，第 {attempt} 次）"),
                    Ok(Err(error)) => {
                        let text = error.to_string();
                        if text.contains("Address already in use")
                            || text.contains("failed to bind")
                        {
                            break;
                        }
                        panic!("serve 启动失败：{text}");
                    }
                    Err(error) => panic!("serve 任务异常：{error}"),
                }
            }
            if let Ok(resp) = probe_client.get(format!("{base}/healthz")).send().await {
                if resp.status() == reqwest::StatusCode::OK {
                    running = Some(RunningGateway { base, task });
                    break;
                }
            }
            if Instant::now() >= deadline {
                task.abort();
                panic!("standin 网关 5s 内未就绪（第 {attempt} 次尝试）");
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        if running.is_some() {
            break;
        }
    }
    let gw = running.expect("standin 网关应在 5 次内绑定成功并启动");

    // 经同一入口服务：/healthz 可活；声明了虚拟密钥存储后共享静态令牌必须被拒（非静态令牌模式）。
    let resp = probe_client
        .get(format!("{}/v1/models", gw.base))
        .header("authorization", format!("Bearer {STATIC_TOKEN}"))
        .send()
        .await
        .expect("GET /v1/models through standin gateway");
    assert_eq!(
        resp.status().as_u16(),
        401,
        "standin 生效时应走虚拟密钥模式，共享静态令牌不得放行"
    );
    let body = resp.text().await.unwrap_or_default();
    assert!(
        !body.contains(STATIC_TOKEN) && !body.contains(&endpoint),
        "响应不得回显凭据或连接值：{body}"
    );
}
