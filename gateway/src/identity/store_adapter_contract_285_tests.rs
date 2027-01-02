//! 议题 #285 存储适配器共享契约套件（仅测试编译内，无数据库依赖的替身 + 真实 SQLite 对照）。
//!
//! 接入方式（开发在 `identity/mod.rs` 文件末尾加一行，测试模块与接线统一放末尾，供边界门禁切分）：
//!
//! ```ignore
//! #[cfg(test)]
//! mod store_adapter_contract_285_tests;
//! ```
//!
//! 本文件只在测试编译可见，不进入生产代码、不新增配置项、feature 或生产分支；替身存储经
//! 真实装配函数 `identity::adapter::open_store` 与 `StoreSelection::Adapter` 注入，再进入同一
//! `crate::serve` 路由与入口鉴权链（`request_ctx::authenticate` → `auth::verify_virtual_key` →
//! 四入口处理器）；测试自己只发 HTTP 请求，不直接调解析器或鉴权函数。
//!
//! 测试锁定的内部契约（与 `docs/test/285-换存储只换适配器.md` 一致）：
//! - `identity::adapter::{open_store, StoreSelection, OpenError, OpenedStore, StartupFailure,
//!   StartupFailureKind, StartupFuture, StoreAdapter}`；`StoreSelection::{Unconfigured, Adapter, Redis}`
//!   与 `StoreSelection::from_config(Option<&KeysStoreConfig>)`；
//! - `OpenError::{Startup(StartupFailure), NotImplemented(&'static str)}`，`Display` 原样输出安全文案；
//! - `StartupFailure { kind, structure, message }`，`Display` 原样输出 `message`；
//! - `OpenedStore { resolver, capabilities, schema }`（`schema: Option<Arc<dyn SchemaSource>>`）；
//! - `crate::serve(cfg: Arc<Config>, client: reqwest::Client, opened: Option<OpenedStore>)`；
//! - `StoreSchema.gateway_sees: Option<CapabilitySnapshot>`（不透明、可序列化为 JSON 对象）。
//!
//! 复用 #284 测试侧 `identity::test_support` 的中立事实类型与构造器（`IdentityFacts` / `personal_facts`
//! 等），不重复语义规则与原因词表；替身存储按 `IdentityFacts` 装载同一套夹具，SQLite 侧由同一套
//! 中立事实生成库表行，两种存储跑同一组用例并逐项对照。
//!
//! 夹具只用明显测试哨兵（`agw-284-*` / `agw-285-*`），不写绝对日期（到期时间由 `rfc3339_in`
//! 相对当前时间生成），不写死端口（系统分配空闲端口），临时目录与库文件在 `Drop` 自清。

use std::collections::{BTreeSet, HashMap};
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::SqlitePool;
use url::Url;
use wiremock::matchers::method;
use wiremock::{Mock, MockServer, ResponseTemplate};

use super::adapter::{
    open_store, OpenError, OpenedStore, StartupFailure, StartupFailureKind, StartupFuture,
    StoreAdapter, StoreConfigRegistry, StoreSelection,
};
use super::port::{IdentityFacts, KeyStore, StoreFuture, StoreUnavailable};
use super::test_support::{
    agent_facts, digest, org_active, org_membership, personal_facts, project_active, rfc3339_in,
    service_account_facts, team_facts, team_member_facts, team_membership, user_agent_facts, AGENT,
    KEY_ID, ORG, OTHER_ORG, OTHER_TEAM, OTHER_TENANT, PLAIN, PROJECT, TEAM, TENANT, USER,
};
use super::{KeyResolver, VirtualKeyResolver};
use crate::config::{
    ChatEntryConfig, CircuitBreakerConfig, ClientProfile, Config, KeysStoreConfig, UpstreamTiming,
    UsageSinkConfig,
};
use crate::edge::EdgePolicy;
use crate::secret::SecretString;

const ANTHROPIC_OK: &str = r#"{"id":"msg_285","type":"message","role":"assistant","model":"claude-x","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":10,"output_tokens":7}}"#;
const AUTH_ANTHROPIC_BODY: &str =
    r#"{"type":"error","error":{"type":"authentication_error","message":"invalid gateway token"}}"#;
const AUTH_OPENAI_BODY: &str = r#"{"error":{"message":"invalid gateway token","type":"authentication_error","param":null,"code":null}}"#;

const A1_OPEN: &str = "GATEWAY_KEYS_SQLITE_PATH cannot be opened as a read-only SQLite database";
const A2_UNREADABLE: &str = "GATEWAY_KEYS_SQLITE_PATH cannot be read by a read-only connection (the database may be locked, corrupted or truncated, may not be a valid SQLite database, or a read failed with an I/O or read-only error; for a WAL database this also happens when the -wal/-shm files are absent and the directory is not writable)";
const A3_TABLE_PREFIX: &str = "GATEWAY_KEYS_SQLITE_PATH is missing a required table `";
const A3_COLUMN_PREFIX: &str = "GATEWAY_KEYS_SQLITE_PATH is missing a required column `";
const REDIS_NOT_IMPLEMENTED: &str = "GATEWAY_KEYS_STORE=redis is not implemented in this version";

const STATIC_TOKEN: &str = "agw-285-static-token-0001";
const UPSTREAM_KEY: &str = "agw-285-upstream-key-0001";
const ADMIN_TOKEN: &str = "agw-285-admin-token-0001";
const CONTROL_PLAIN: &str = "agw-285-control-key-plain-0001";
const CONTROL_KEY_ID: &str = "agw-285-control-key";
const CONTROL_USER: &str = "agw-285-control-user";
const CONTROL_ORG: &str = "agw-285-control-org";

const FULL_DDL: [&str; 8] = [
    "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, expires_at TEXT, allowed_models TEXT, blocked INTEGER NOT NULL DEFAULT 0, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, models TEXT)",
    "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
    "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
    "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, enabled INTEGER NOT NULL, models TEXT)",
    "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
    "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, enabled INTEGER NOT NULL, models TEXT)",
    "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
];

fn empty_facts() -> IdentityFacts {
    IdentityFacts {
        key: None,
        subject: None,
        candidate_organizations: Vec::new(),
    }
}

// ─── 测试替身存储（生命周期适配器 + 可热更新控制面）──────────────────────────

struct TestStoreState {
    keys: Vec<IdentityFacts>,
    unavailable: bool,
    open_failure: Option<StartupFailure>,
}

#[derive(Clone)]
struct TestStoreAdapter {
    state: Arc<Mutex<TestStoreState>>,
}

#[derive(Clone)]
struct TestStoreControl {
    state: Arc<Mutex<TestStoreState>>,
}

impl TestStoreAdapter {
    fn loaded(keys: Vec<IdentityFacts>) -> (Self, TestStoreControl) {
        let state = Arc::new(Mutex::new(TestStoreState {
            keys,
            unavailable: false,
            open_failure: None,
        }));
        (
            Self {
                state: Arc::clone(&state),
            },
            TestStoreControl { state },
        )
    }

    fn failing(failure: StartupFailure) -> Self {
        Self {
            state: Arc::new(Mutex::new(TestStoreState {
                keys: Vec::new(),
                unavailable: false,
                open_failure: Some(failure),
            })),
        }
    }
}

impl TestStoreControl {
    fn set_available(&self, available: bool) {
        self.state
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .unavailable = !available;
    }

    fn mutate(&self, index: usize, mutate: impl FnOnce(&mut IdentityFacts)) {
        let mut state = self.state.lock().unwrap_or_else(|error| error.into_inner());
        mutate(&mut state.keys[index]);
    }
}

struct TestKeyStore {
    state: Arc<Mutex<TestStoreState>>,
}

impl KeyStore for TestKeyStore {
    fn load<'a>(&'a self, query_digest: &'a str) -> StoreFuture<'a, IdentityFacts> {
        let state = self.state.lock().unwrap_or_else(|error| error.into_inner());
        let unavailable = state.unavailable;
        let found = state
            .keys
            .iter()
            .find(|facts| {
                facts
                    .key
                    .as_ref()
                    .map(|key| key.query_digest == query_digest)
                    .unwrap_or(false)
            })
            .cloned();
        drop(state);
        Box::pin(async move {
            if unavailable {
                return Err(StoreUnavailable);
            }
            Ok(found.unwrap_or_else(empty_facts))
        })
    }
}

impl StoreAdapter for TestStoreAdapter {
    fn open(&self) -> StartupFuture<'_> {
        let state = Arc::clone(&self.state);
        Box::pin(async move {
            let failure = state
                .lock()
                .unwrap_or_else(|error| error.into_inner())
                .open_failure
                .clone();
            if let Some(failure) = failure {
                return Err(failure);
            }
            let resolver: Arc<dyn VirtualKeyResolver> =
                Arc::new(KeyResolver::new(TestKeyStore { state }));
            // 替身不提供管理面结构报告，也不暴露能力快照：非当前存储按未配置口径。
            Ok(OpenedStore {
                resolver,
                capabilities: None,
                schema: None,
            })
        })
    }
}

// ─── 网关夹具：真实装配 + 同一 serve 路由 ────────────────────────────────────

struct TempRoot {
    path: PathBuf,
}

impl TempRoot {
    fn new(tag: &str) -> Self {
        let path = std::env::temp_dir().join(format!(
            "aigateway-285-{tag}-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&path).expect("create temp root");
        Self { path }
    }

    fn join(&self, name: &str) -> PathBuf {
        self.path.join(name)
    }
}

impl Drop for TempRoot {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.path);
    }
}

/// 经生产注册表解析出中性 SQLite 配置；连接项校验与形状归适配器描述符。
fn sqlite_keys_config(path: &Path) -> KeysStoreConfig {
    let path = path.to_string_lossy().into_owned();
    let get = move |key: &'static str| match key {
        "GATEWAY_KEYS_STORE" => Ok("sqlite".to_string()),
        "GATEWAY_KEYS_SQLITE_PATH" => Ok(path.clone()),
        _ => Err(std::env::VarError::NotPresent),
    };
    StoreConfigRegistry::production()
        .resolve_keys_store(&get)
        .expect("sqlite 配置应解析成功")
        .expect("应声明 sqlite 存储")
}

/// 经生产注册表解析出中性 `redis` 配置（未实现接缝）。
fn redis_keys_config() -> KeysStoreConfig {
    let get = |key: &'static str| match key {
        "GATEWAY_KEYS_STORE" => Ok("redis".to_string()),
        _ => Err(std::env::VarError::NotPresent),
    };
    StoreConfigRegistry::production()
        .resolve_keys_store(&get)
        .expect("redis 配置应解析成功")
        .expect("应声明 redis 存储")
}

/// 两种存储夹具：SQLite 经生产配置映射（`StoreSelection::from_config`）打开；
/// 替身只在选择处注入（`StoreSelection::Adapter`），其余装配与入口完全相同。
#[derive(Clone)]
enum FixtureStore {
    Sqlite { path: PathBuf },
    Double(TestStoreAdapter),
}

impl FixtureStore {
    fn selection(&self) -> StoreSelection {
        match self {
            Self::Sqlite { path } => StoreSelection::from_config(Some(&sqlite_keys_config(path))),
            Self::Double(adapter) => StoreSelection::Adapter(Arc::new(adapter.clone())),
        }
    }
}

struct RunningGateway {
    base: String,
    addr: SocketAddr,
    usage_path: PathBuf,
    task: tokio::task::JoinHandle<std::io::Result<()>>,
}

impl Drop for RunningGateway {
    fn drop(&mut self) {
        self.task.abort();
    }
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

fn test_config(
    listen: SocketAddr,
    upstream_base: &str,
    usage_path: &Path,
    admin_token: Option<&str>,
) -> Arc<Config> {
    let base = upstream_base.trim_end_matches('/');
    Arc::new(Config {
        listen_addr: listen,
        upstream_base_url: Url::parse(upstream_base).expect("upstream url"),
        upstream_endpoint: format!("{base}/v1/messages"),
        gateway_token: SecretString::from_str_for_test(STATIC_TOKEN),
        upstream_api_key: SecretString::from_str_for_test(UPSTREAM_KEY),
        edge: EdgePolicy::passthrough_default(),
        client_profile: ClientProfile::NoRedirect,
        upstream: UpstreamTiming {
            connect_timeout: Duration::from_millis(500),
            headers_timeout: Duration::from_secs(5),
            max_retries: 0,
        },
        keys_store: None,
        usage_queue_capacity: 64,
        usage_sink: UsageSinkConfig::Sqlite {
            path: usage_path.to_path_buf(),
        },
        circuit: CircuitBreakerConfig::default(),
        registry_path: None,
        admin_token: admin_token.map(SecretString::from_str_for_test),
        chat: ChatEntryConfig {
            default_max_tokens: 4096,
        },
        cors_origins: Vec::new(),
    })
}

/// 经同一装配函数打开存储并起同一 `serve` 路由，等待 `/healthz` 就绪。
async fn start_gateway(
    root: &Path,
    store: &FixtureStore,
    upstream_base: &str,
    admin_token: Option<&str>,
) -> RunningGateway {
    let probe_client = http_client();
    for attempt in 0..5 {
        let probe = std::net::TcpListener::bind("127.0.0.1:0").expect("bind probe port");
        let addr = probe.local_addr().expect("probe local addr");
        drop(probe);
        let usage_path = root.join(format!(
            "usage-{}-{attempt}.db",
            uuid::Uuid::new_v4().simple()
        ));
        let cfg = test_config(addr, upstream_base, &usage_path, admin_token);
        let client =
            crate::upstream::build_client(cfg.client_profile, cfg.upstream.connect_timeout)
                .expect("build upstream client");
        let opened = open_store(store.selection())
            .await
            .expect("真实装配打开存储不应失败")
            .expect("应返回已打开存储");
        let task = tokio::spawn(async move { crate::serve(cfg, client, Some(opened)).await });
        let base = format!("http://{addr}");
        let wait = Duration::from_secs(5);
        let deadline = Instant::now() + wait;
        loop {
            if task.is_finished() {
                match task.await {
                    Ok(Ok(())) => panic!("serve 意外退出（未就绪）"),
                    Ok(Err(error)) => {
                        let text = error.to_string();
                        if text.contains("Address already in use")
                            || text.contains("failed to bind")
                        {
                            break; // 换端口重试
                        }
                        panic!("serve 启动失败：{text}");
                    }
                    Err(error) => panic!("serve 任务异常：{error}"),
                }
            }
            if let Ok(resp) = probe_client.get(format!("{base}/healthz")).send().await {
                if resp.status() == reqwest::StatusCode::OK {
                    return RunningGateway {
                        base,
                        addr,
                        usage_path,
                        task,
                    };
                }
            }
            if Instant::now() >= deadline {
                task.abort();
                panic!("网关 5s 内未就绪（第 {attempt} 次尝试）");
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    }
    panic!("网关 5 次绑定均撞上端口竞争");
}

fn contract_lock() -> &'static tokio::sync::Mutex<()> {
    static LOCK: OnceLock<tokio::sync::Mutex<()>> = OnceLock::new();
    LOCK.get_or_init(|| tokio::sync::Mutex::new(()))
}

// ─── 进程内日志捕获（身份失败日志 reason 分类）───────────────────────────────

fn log_buffer() -> &'static Mutex<String> {
    static BUFFER: OnceLock<Mutex<String>> = OnceLock::new();
    BUFFER.get_or_init(|| Mutex::new(String::new()))
}

struct CaptureWriter;
struct CaptureGuard;

impl std::io::Write for CaptureGuard {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        let text = String::from_utf8_lossy(buf);
        log_buffer()
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .push_str(&text);
        Ok(buf.len())
    }

    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

impl<'a> tracing_subscriber::fmt::MakeWriter<'a> for CaptureWriter {
    type Writer = CaptureGuard;

    fn make_writer(&'a self) -> Self::Writer {
        CaptureGuard
    }
}

fn install_log_capture() {
    static ONCE: OnceLock<()> = OnceLock::new();
    ONCE.get_or_init(|| {
        let _ = tracing_subscriber::fmt()
            .json()
            .with_target(false)
            .with_current_span(false)
            .with_span_list(false)
            .with_max_level(tracing::Level::INFO)
            .with_writer(CaptureWriter)
            .try_init();
    });
}

fn reset_logs() {
    log_buffer()
        .lock()
        .unwrap_or_else(|error| error.into_inner())
        .clear();
}

fn logs_snapshot() -> String {
    log_buffer()
        .lock()
        .unwrap_or_else(|error| error.into_inner())
        .clone()
}

fn json_events(log: &str, message: &str) -> Vec<Value> {
    log.lines()
        .filter_map(|line| serde_json::from_str::<Value>(line).ok())
        .filter(|value| {
            value
                .get("fields")
                .and_then(|fields| fields.get("message"))
                .and_then(Value::as_str)
                == Some(message)
        })
        .collect()
}

fn field_keys(value: &Value) -> Vec<String> {
    let mut keys: Vec<String> = value
        .get("fields")
        .and_then(Value::as_object)
        .map(|fields| fields.keys().cloned().collect())
        .unwrap_or_default();
    keys.sort();
    keys
}

// ─── HTTP 请求与断言夹具 ─────────────────────────────────────────────────────

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
enum Entry {
    Messages,
    Chat,
    Responses,
    ModelsOpenAi,
    ModelsAnthropic,
}

impl Entry {
    const ALL: [Entry; 5] = [
        Entry::Messages,
        Entry::Chat,
        Entry::Responses,
        Entry::ModelsOpenAi,
        Entry::ModelsAnthropic,
    ];
    const INFERENCE: [Entry; 3] = [Entry::Messages, Entry::Chat, Entry::Responses];

    fn path(self) -> &'static str {
        match self {
            Entry::Messages => "/v1/messages",
            Entry::Chat => "/v1/chat/completions",
            Entry::Responses => "/v1/responses",
            Entry::ModelsOpenAi | Entry::ModelsAnthropic => "/v1/models",
        }
    }

    fn is_inference(self) -> bool {
        matches!(self, Entry::Messages | Entry::Chat | Entry::Responses)
    }

    fn expected_401_body(self) -> &'static str {
        match self {
            Entry::Messages | Entry::ModelsAnthropic => AUTH_ANTHROPIC_BODY,
            Entry::Chat | Entry::Responses | Entry::ModelsOpenAi => AUTH_OPENAI_BODY,
        }
    }
}

#[derive(Clone, Debug)]
struct Cred {
    authorization: Option<String>,
    api_key: Option<String>,
}

impl Cred {
    fn bearer(key: &str) -> Self {
        Self {
            authorization: Some(format!("Bearer {key}")),
            api_key: None,
        }
    }

    fn api_key(key: &str) -> Self {
        Self {
            authorization: None,
            api_key: Some(key.to_string()),
        }
    }

    fn auth_only(value: &str) -> Self {
        Self {
            authorization: Some(value.to_string()),
            api_key: None,
        }
    }

    fn none() -> Self {
        Self {
            authorization: None,
            api_key: None,
        }
    }

    /// 与网关 `masked_bearer_prefix` 同口径：仅 `Bearer `/`bearer ` 开头且 token 以 `agw-`
    /// 开头时保留前 14 字符加省略号，其余为 NULL。
    fn expected_key_prefix(&self) -> Option<String> {
        let raw = self.authorization.as_deref()?;
        let token = raw
            .strip_prefix("Bearer ")
            .or_else(|| raw.strip_prefix("bearer "))?;
        if !token.starts_with("agw-") {
            return None;
        }
        let short: String = token.chars().take(14).collect();
        Some(format!("{short}…"))
    }
}

struct Reply {
    status: u16,
    body: String,
    request_id: Option<String>,
    content_type: String,
}

async fn send_entry(entry: Entry, cred: &Cred, base: &str) -> Reply {
    let client = http_client();
    let mut request = match entry {
        Entry::Messages => client
            .post(format!("{base}/v1/messages"))
            .header("content-type", "application/json")
            .body(
                json!({"model":"claude-x","max_tokens":8,"messages":[{"role":"user","content":"hi"}]})
                    .to_string(),
            ),
        Entry::Chat => client
            .post(format!("{base}/v1/chat/completions"))
            .header("content-type", "application/json")
            .body(
                json!({"model":"deepseek-chat","messages":[{"role":"user","content":"hi"}]})
                    .to_string(),
            ),
        Entry::Responses => client
            .post(format!("{base}/v1/responses"))
            .header("content-type", "application/json")
            .body(json!({"model":"gpt-5","input":"hi"}).to_string()),
        Entry::ModelsOpenAi | Entry::ModelsAnthropic => client.get(format!("{base}/v1/models")),
    };
    if entry == Entry::ModelsAnthropic {
        request = request.header("anthropic-version", "2023-06-01");
    }
    if let Some(authorization) = &cred.authorization {
        request = request.header("authorization", authorization);
    }
    if let Some(api_key) = &cred.api_key {
        request = request.header("x-api-key", api_key);
    }
    let resp = request.send().await.expect("send gateway request");
    let status = resp.status().as_u16();
    let content_type = resp
        .headers()
        .get("content-type")
        .and_then(|value| value.to_str().ok())
        .unwrap_or_default()
        .to_string();
    let request_id = resp
        .headers()
        .get("x-request-id")
        .and_then(|value| value.to_str().ok())
        .map(str::to_string);
    let body = resp.text().await.unwrap_or_default();
    Reply {
        status,
        body,
        request_id,
        content_type,
    }
}

async fn upstream_count(upstream: &MockServer) -> usize {
    upstream.received_requests().await.expect("recorded").len()
}

/// 认证失败统一契约：401 信封、请求编号、无明文/哈希/原因/路径泄露、上游零新增。
#[allow(clippy::too_many_arguments)]
async fn assert_rejected(
    entry: Entry,
    cred: &Cred,
    base: &str,
    upstream: &MockServer,
    reason: &str,
    plaintext: &str,
    hash: &str,
    forbidden_extra: &[&str],
) -> String {
    let before = upstream_count(upstream).await;
    let reply = send_entry(entry, cred, base).await;
    assert_eq!(reply.status, 401, "{entry:?} 应 401（reason={reason}）");
    assert_eq!(
        reply.body,
        entry.expected_401_body(),
        "{entry:?} 401 响应体必须逐字等于统一信封（reason={reason}）"
    );
    assert!(
        reply.content_type.contains("application/json"),
        "{entry:?} 401 content-type 应为 JSON"
    );
    let request_id = reply.request_id.unwrap_or_default();
    assert!(!request_id.is_empty(), "{entry:?} 401 必须带 x-request-id");
    assert!(
        !reply.body.contains(reason),
        "{entry:?} 401 响应不得泄露内部原因 `{reason}`"
    );
    assert!(
        !reply.body.contains(plaintext),
        "{entry:?} 401 响应不得含明文哨兵"
    );
    assert!(
        !reply.body.contains(hash),
        "{entry:?} 401 响应不得含哈希哨兵"
    );
    for extra in forbidden_extra {
        assert!(
            !reply.body.contains(extra),
            "{entry:?} 401 响应不得含禁用片段（长度 {}）",
            extra.len()
        );
    }
    let after = upstream_count(upstream).await;
    assert_eq!(
        after, before,
        "{entry:?} 认证失败不得新增上游请求（reason={reason}）"
    );
    request_id
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct RejectedRow {
    path: String,
    status_code: i64,
    reason: String,
    detail: Option<String>,
    organization_id: Option<String>,
    key_prefix: Option<String>,
}

type RejectedTuple = (
    String,
    String,
    i64,
    String,
    Option<String>,
    Option<String>,
    Option<String>,
);

async fn open_usage(path: &Path) -> Option<SqlitePool> {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .ok()
}

async fn wait_rejected_rows(usage: &Path, request_ids: &[String]) -> HashMap<String, RejectedRow> {
    let wait = Duration::from_secs(5);
    let deadline = Instant::now() + wait;
    loop {
        if let Some(pool) = open_usage(usage).await {
            let rows = sqlx::query_as::<_, RejectedTuple>(
                "SELECT request_id, path, status_code, reason, detail, organization_id, key_prefix FROM rejected_requests",
            )
            .fetch_all(&pool)
            .await;
            pool.close().await;
            if let Ok(rows) = rows {
                let mut map = HashMap::new();
                for (request_id, path, status_code, reason, detail, organization_id, key_prefix) in
                    rows
                {
                    map.insert(
                        request_id,
                        RejectedRow {
                            path,
                            status_code,
                            reason,
                            detail,
                            organization_id,
                            key_prefix,
                        },
                    );
                }
                if request_ids.iter().all(|id| map.contains_key(id)) {
                    return request_ids
                        .iter()
                        .map(|id| (id.clone(), map[id].clone()))
                        .collect();
                }
            }
        }
        assert!(
            Instant::now() < deadline,
            "等待 rejected_requests 落盘超时（期望 {} 行）",
            request_ids.len()
        );
        tokio::time::sleep(Duration::from_millis(15)).await;
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct IdentityCols {
    tenant_id: String,
    virtual_key_id: String,
    subject_kind: Option<String>,
    subject_id: Option<String>,
    org_id: Option<String>,
    org_kind: Option<String>,
    user_id: Option<String>,
    team_id: Option<String>,
    agent_id: Option<String>,
    key_type: Option<String>,
    key_project_id: Option<String>,
}

type UsageTuple = (
    String,
    String,
    Option<String>,
    Option<String>,
    Option<String>,
    Option<String>,
    Option<String>,
    Option<String>,
    Option<String>,
    Option<String>,
    Option<String>,
);

async fn wait_usage_identity(usage: &Path, request_id: &str) -> IdentityCols {
    let wait = Duration::from_secs(5);
    let deadline = Instant::now() + wait;
    loop {
        if let Some(pool) = open_usage(usage).await {
            let row = sqlx::query_as::<_, UsageTuple>(
                "SELECT tenant_id, virtual_key_id, subject_kind, subject_id, org_id, org_kind, user_id, team_id, agent_id, key_type, key_project_id FROM usage_events WHERE request_id = ?1",
            )
            .bind(request_id)
            .fetch_optional(&pool)
            .await;
            pool.close().await;
            if let Ok(Some((
                tenant_id,
                virtual_key_id,
                subject_kind,
                subject_id,
                org_id,
                org_kind,
                user_id,
                team_id,
                agent_id,
                key_type,
                key_project_id,
            ))) = row
            {
                return IdentityCols {
                    tenant_id,
                    virtual_key_id,
                    subject_kind,
                    subject_id,
                    org_id,
                    org_kind,
                    user_id,
                    team_id,
                    agent_id,
                    key_type,
                    key_project_id,
                };
            }
        }
        assert!(Instant::now() < deadline, "等待 usage_events 落盘超时");
        tokio::time::sleep(Duration::from_millis(15)).await;
    }
}

async fn usage_count_for(usage: &Path, request_id: &str) -> i64 {
    let Some(pool) = open_usage(usage).await else {
        return 0;
    };
    let count =
        sqlx::query_scalar::<_, i64>("SELECT COUNT(*) FROM usage_events WHERE request_id = ?1")
            .bind(request_id)
            .fetch_one(&pool)
            .await
            .unwrap_or(0);
    pool.close().await;
    count
}

async fn rejected_count(usage: &Path) -> i64 {
    let Some(pool) = open_usage(usage).await else {
        return 0;
    };
    let count = sqlx::query_scalar::<_, i64>("SELECT COUNT(*) FROM rejected_requests")
        .fetch_one(&pool)
        .await
        .unwrap_or(0);
    pool.close().await;
    count
}

#[allow(clippy::too_many_arguments)]
fn identity_cols(
    key_id: &str,
    subject_kind: &str,
    subject_id: &str,
    org_id: &str,
    user_id: Option<&str>,
    team_id: Option<&str>,
    agent_id: Option<&str>,
    key_type: &str,
    key_project_id: Option<&str>,
) -> IdentityCols {
    IdentityCols {
        tenant_id: TENANT.to_string(),
        virtual_key_id: key_id.to_string(),
        subject_kind: Some(subject_kind.to_string()),
        subject_id: Some(subject_id.to_string()),
        org_id: Some(org_id.to_string()),
        org_kind: Some("internal".to_string()),
        user_id: user_id.map(str::to_string),
        team_id: team_id.map(str::to_string),
        agent_id: agent_id.map(str::to_string),
        key_type: Some(key_type.to_string()),
        key_project_id: key_project_id.map(str::to_string),
    }
}

fn personal_expected() -> IdentityCols {
    identity_cols(
        KEY_ID,
        "person",
        USER,
        ORG,
        Some(USER),
        None,
        None,
        "personal",
        None,
    )
}

fn team_member_expected() -> IdentityCols {
    identity_cols(
        KEY_ID,
        "person",
        USER,
        ORG,
        Some(USER),
        Some(TEAM),
        None,
        "team_member",
        None,
    )
}

fn team_expected() -> IdentityCols {
    identity_cols(
        KEY_ID,
        "team",
        TEAM,
        ORG,
        None,
        Some(TEAM),
        None,
        "team",
        None,
    )
}

fn service_account_expected() -> IdentityCols {
    identity_cols(
        KEY_ID,
        "team",
        TEAM,
        ORG,
        None,
        Some(TEAM),
        None,
        "service_account",
        None,
    )
}

fn agent_expected() -> IdentityCols {
    identity_cols(
        KEY_ID,
        "agent",
        AGENT,
        ORG,
        None,
        None,
        Some(AGENT),
        "agent",
        None,
    )
}

fn user_agent_expected() -> IdentityCols {
    identity_cols(
        KEY_ID,
        "person",
        USER,
        ORG,
        Some(USER),
        None,
        Some(AGENT),
        "agent",
        None,
    )
}

fn control_expected() -> IdentityCols {
    identity_cols(
        CONTROL_KEY_ID,
        "person",
        CONTROL_USER,
        CONTROL_ORG,
        Some(CONTROL_USER),
        None,
        None,
        "personal",
        None,
    )
}

/// 身份失败日志：`identity rejected` 只含 `request_id`/`reason`，原因逐项对应；
/// `request_rejected` 与请求观测行保持既有字段；日志不含明文/哈希/库路径。
fn assert_identity_rejection_logged(
    log: &str,
    request_id: &str,
    entry: Entry,
    reason: &str,
    plaintext: &str,
    hash: &str,
    usage_path: &Path,
) {
    let identity = json_events(log, "identity rejected")
        .into_iter()
        .find(|event| {
            event.pointer("/fields/request_id").and_then(Value::as_str) == Some(request_id)
        })
        .unwrap_or_else(|| panic!("日志缺少 identity rejected 事件 request_id={request_id}"));
    assert_eq!(
        identity.pointer("/fields/reason").and_then(Value::as_str),
        Some(reason),
        "身份失败日志 reason"
    );
    assert_eq!(
        field_keys(&identity),
        vec!["message", "reason", "request_id"],
        "身份失败日志只含 request_id 与 reason"
    );

    let rejected = json_events(log, "request_rejected")
        .into_iter()
        .find(|event| {
            event.pointer("/fields/request_id").and_then(Value::as_str) == Some(request_id)
        })
        .unwrap_or_else(|| panic!("日志缺少 request_rejected 事件 request_id={request_id}"));
    assert_eq!(
        rejected.pointer("/fields/reason").and_then(Value::as_str),
        Some(reason),
        "request_rejected 日志 reason"
    );
    assert_eq!(
        rejected.pointer("/fields/status").and_then(Value::as_u64),
        Some(401),
        "request_rejected 日志 status"
    );
    assert_eq!(
        rejected.pointer("/fields/path").and_then(Value::as_str),
        Some(entry.path()),
        "request_rejected 日志 path"
    );

    assert!(
        !log.contains(plaintext),
        "网关日志不得含明文哨兵（长度 {}）",
        plaintext.len()
    );
    assert!(
        !log.contains(hash),
        "网关日志不得含哈希哨兵（长度 {}）",
        hash.len()
    );
    let usage_text = usage_path.to_string_lossy();
    assert!(!log.contains(&*usage_text), "网关日志不得含用量库路径");
    for frag in [
        "file is not a database",
        "database disk image is malformed",
        "no such table",
        "no such column",
    ] {
        assert!(
            !log.contains(frag),
            "网关日志不得含底层驱动错误原文 `{frag}`"
        );
    }
}

// ─── 中立事实 → SQLite 夹具（与替身用同一份事实）────────────────────────────

async fn create_sqlite_from_facts(path: &Path, facts_sets: &[&IdentityFacts]) {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(path)
                .create_if_missing(true),
        )
        .await
        .expect("open fixture db");
    for ddl in FULL_DDL {
        sqlx::query(sqlx::AssertSqlSafe(ddl))
            .execute(&pool)
            .await
            .expect("create table");
    }
    for facts in facts_sets {
        insert_facts(&pool, facts).await;
    }
    pool.close().await;
}

async fn insert_facts(pool: &SqlitePool, facts: &IdentityFacts) {
    if let Some(key) = &facts.key {
        sqlx::query(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, blocked, expires_at, allowed_models, default_project_id, default_application_id, default_tool_id, user_id, organization_id, team_id, project_id, agent_id, is_service_account) VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13,?14,?15,?16)",
        )
        .bind(&key.id)
        .bind(&key.tenant)
        .bind(&key.query_digest)
        .bind(i64::from(key.active))
        .bind(i64::from(key.banned.unwrap_or(false)))
        .bind(key.expiry_raw.as_deref())
        .bind(key.model_allowlist_raw.as_deref())
        .bind(key.default_project_ref.as_deref())
        .bind(key.default_application_ref.as_deref())
        .bind(key.default_tool_ref.as_deref())
        .bind(key.user_ref.as_deref())
        .bind(key.organization_ref.as_deref())
        .bind(key.team_ref.as_deref())
        .bind(key.project_ref.as_deref())
        .bind(key.agent_ref.as_deref())
        .bind(i64::from(key.service_account.unwrap_or(false)))
        .execute(pool)
        .await
        .expect("insert key");
    }
    for org in &facts.candidate_organizations {
        sqlx::query(
            "INSERT OR IGNORE INTO organizations (id, tenant_id, kind, enabled, models) VALUES (?1,?2,?3,?4,?5)",
        )
        .bind(&org.id)
        .bind(&org.tenant)
        .bind(&org.org_type_raw)
        .bind(i64::from(org.active))
        .bind(org.model_limit_raw.as_deref())
        .execute(pool)
        .await
        .expect("insert org");
    }
    let Some(subject) = &facts.subject else {
        return;
    };
    if let Some(user) = &subject.user {
        sqlx::query(
            "INSERT OR IGNORE INTO users (id, tenant_id, enabled, status) VALUES (?1,?2,?3,?4)",
        )
        .bind(&user.id)
        .bind(&user.tenant)
        .bind(i64::from(user.active))
        .bind(&user.account_state_raw)
        .execute(pool)
        .await
        .expect("insert user");
    }
    if let Some(team) = &subject.team {
        sqlx::query(
            "INSERT OR IGNORE INTO teams (id, tenant_id, organization_id, enabled, models) VALUES (?1,?2,?3,?4,?5)",
        )
        .bind(&team.id)
        .bind(&team.tenant)
        .bind(team.organization_ref.as_deref())
        .bind(i64::from(team.active))
        .bind(team.model_limit_raw.as_deref())
        .execute(pool)
        .await
        .expect("insert team");
    }
    if let Some(project) = &subject.project {
        sqlx::query(
            "INSERT OR IGNORE INTO projects (id, tenant_id, team_id, enabled, models) VALUES (?1,?2,?3,?4,?5)",
        )
        .bind(&project.id)
        .bind(&project.tenant)
        .bind(project.team_ref.as_deref())
        .bind(i64::from(project.active))
        .bind(project.model_limit_raw.as_deref())
        .execute(pool)
        .await
        .expect("insert project");
    }
    if let Some(agent) = &subject.agent {
        sqlx::query(
            "INSERT OR IGNORE INTO agents (id, tenant_id, enabled, kill_switch) VALUES (?1,?2,?3,?4)",
        )
        .bind(&agent.id)
        .bind(&agent.tenant)
        .bind(i64::from(agent.active))
        .bind(i64::from(agent.stop_switch.unwrap_or(false)))
        .execute(pool)
        .await
        .expect("insert agent");
    }
    let owner = facts
        .key
        .as_ref()
        .and_then(|key| key.user_ref.clone())
        .unwrap_or_default();
    for record in &subject.org_membership_records {
        sqlx::query(
            "INSERT OR REPLACE INTO organization_memberships (user_id, organization_id, enabled) VALUES (?1,?2,?3)",
        )
        .bind(&owner)
        .bind(&record.organization_ref)
        .bind(i64::from(record.active))
        .execute(pool)
        .await
        .expect("insert org membership");
    }
    for record in &subject.team_membership_records {
        sqlx::query(
            "INSERT OR REPLACE INTO team_memberships (team_id, user_id, enabled) VALUES (?1,?2,?3)",
        )
        .bind(&record.team_ref)
        .bind(&owner)
        .bind(i64::from(record.active))
        .execute(pool)
        .await
        .expect("insert team membership");
    }
}

async fn exec_sql(path: &Path, sql: &str) {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(path)
                .create_if_missing(true),
        )
        .await
        .expect("open fixture db");
    sqlx::query(sqlx::AssertSqlSafe(sql))
        .execute(&pool)
        .await
        .expect("exec fixture sql");
    pool.close().await;
}

// ─── AC-1：适配器启动失败契约与未实现存储接缝 ────────────────────────────────

/// AC-1：适配器产出中性启动失败（三档类别 + 结构名 + 安全文案，逐字承接 #309），入口只原样输出；
/// 未实现存储 `redis` 接缝留在装配处、不进入适配器；替身失败同样经统一装配失败路径输出。
#[tokio::test]
async fn ac1_adapter_startup_failure_contract_and_redis_seam() {
    let _guard = contract_lock().lock().await;
    install_log_capture();
    let root = TempRoot::new("startup");

    // 未声明存储：静态令牌模式（无已打开存储）。
    let selection = StoreSelection::from_config(None);
    assert!(open_store(selection).await.expect("未声明应成功").is_none());

    // 未实现存储接缝：文案原样保留、位于装配处、不进入适配器。
    let selection = StoreSelection::from_config(Some(&redis_keys_config()));
    let error = open_store(selection).await.err().expect("redis 应启动失败");
    assert_eq!(
        error,
        OpenError::NotImplemented(REDIS_NOT_IMPLEMENTED),
        "redis 接缝错误应携带既有文案"
    );
    assert_eq!(format!("{error}"), REDIS_NOT_IMPLEMENTED);

    // 适配器能打开合法库：返回解析器与启动能力快照 + 结构报告来源。
    let full = root.join("full.db");
    create_sqlite_from_facts(&full, &[&personal_facts()]).await;
    let selection = StoreSelection::from_config(Some(&sqlite_keys_config(&full)));
    let opened = open_store(selection)
        .await
        .expect("合法库应打开成功")
        .expect("应返回已打开存储");
    assert!(
        opened.capabilities.is_some(),
        "SQLite 适配器应提供启动能力快照"
    );
    assert!(opened.schema.is_some(), "SQLite 适配器应提供结构报告来源");

    // SQLite 三类失败：类别、结构名与安全文案逐项对照 #309 定稿，且不含路径/哨兵/底层原文。
    let missing_marker = format!("agw285-unit-missing-{}", uuid::Uuid::new_v4().simple());
    let missing = root.join(&missing_marker).join("keys.db");
    let missing_text = missing.to_string_lossy().into_owned();
    assert_sqlite_failure(
        &missing,
        &missing_text,
        StartupFailureKind::Open,
        None,
        A1_OPEN,
    )
    .await;

    let garbage = root.join("garbage.db");
    let garbage_sentinel = "agw-285-unit-not-a-sqlite-sentinel";
    std::fs::write(&garbage, garbage_sentinel).expect("write garbage");
    assert_sqlite_failure(
        &garbage,
        garbage_sentinel,
        StartupFailureKind::Unreadable,
        None,
        A2_UNREADABLE,
    )
    .await;

    let missing_table = root.join("missing-table.db");
    std::fs::copy(&full, &missing_table).expect("copy full db");
    exec_sql(&missing_table, "DROP TABLE users").await;
    let missing_table_text = missing_table.to_string_lossy().into_owned();
    assert_sqlite_failure(
        &missing_table,
        &missing_table_text,
        StartupFailureKind::Schema,
        Some("users"),
        &format!("{A3_TABLE_PREFIX}users`"),
    )
    .await;

    let missing_column = root.join("missing-column.db");
    std::fs::copy(&full, &missing_column).expect("copy full db");
    exec_sql(
        &missing_column,
        "ALTER TABLE agents DROP COLUMN kill_switch",
    )
    .await;
    let missing_column_text = missing_column.to_string_lossy().into_owned();
    assert_sqlite_failure(
        &missing_column,
        &missing_column_text,
        StartupFailureKind::Schema,
        Some("agents.kill_switch"),
        &format!("{A3_COLUMN_PREFIX}agents.kill_switch`"),
    )
    .await;

    // 替身适配器产出自己的失败：入口不拼接、不泄露路径/凭据/底层原文。
    let double_message = "AGW_KEYS_TEST_STORE cannot be opened (agw-285-safe-sentinel)";
    let failure = StartupFailure {
        kind: StartupFailureKind::Open,
        structure: None,
        message: double_message.to_string(),
    };
    let adapter = TestStoreAdapter::failing(failure.clone());
    let error = open_store(StoreSelection::Adapter(Arc::new(adapter)))
        .await
        .err()
        .expect("替身失败应向上返回");
    assert_eq!(error, OpenError::Startup(failure));
    assert_eq!(
        format!("{error}"),
        double_message,
        "入口只原样输出适配器安全文案，不拼接不改写"
    );

    let schema_failure = StartupFailure {
        kind: StartupFailureKind::Schema,
        structure: Some("test_store.test_column".to_string()),
        message: "AGW_KEYS_TEST_STORE is missing a required column `test_store.test_column`"
            .to_string(),
    };
    let adapter = TestStoreAdapter::failing(schema_failure.clone());
    let error = open_store(StoreSelection::Adapter(Arc::new(adapter)))
        .await
        .err()
        .expect("替身结构失败应向上返回");
    assert_eq!(error, OpenError::Startup(schema_failure));
    match &error {
        OpenError::Startup(inner) => {
            assert_eq!(inner.kind, StartupFailureKind::Schema);
            assert_eq!(inner.structure.as_deref(), Some("test_store.test_column"));
        }
        other => panic!("期望 Startup 失败，实际 {other:?}"),
    }
}

/// 打开 SQLite 适配器并断言失败类别 / 结构名 / 文案；Display 与 message 逐字一致。
async fn assert_sqlite_failure(
    path: &Path,
    forbidden_text: &str,
    kind: StartupFailureKind,
    structure: Option<&str>,
    expected_message: &str,
) {
    let selection = StoreSelection::from_config(Some(&sqlite_keys_config(path)));
    let error = open_store(selection)
        .await
        .err()
        .expect("启动失败样本不得打开成功");
    match &error {
        OpenError::Startup(failure) => {
            assert_eq!(failure.kind, kind, "启动失败类别");
            assert_eq!(failure.structure.as_deref(), structure, "结构名");
            assert_eq!(failure.message, expected_message, "安全文案逐字承接 #309");
            assert!(
                !failure.message.contains(forbidden_text),
                "文案不得含库路径或底层哨兵"
            );
            for fragment in [
                "no such table",
                "no such column",
                "file is not a database",
                "malformed",
                "cannot open",
            ] {
                assert!(
                    !failure.message.contains(fragment),
                    "文案不得回显底层错误原文 `{fragment}`"
                );
            }
        }
        other => panic!("SQLite 失败应走适配器启动失败，实际 {other:?}"),
    }
    assert_eq!(
        format!("{error}"),
        expected_message,
        "入口只原样输出安全文案"
    );
}

/// AC-2：五类归属（个人、团队成员、团队、服务账号、Agent，加用户+Agent 与默认项目归属）经四入口
/// 在 SQLite 与替身两存储均放行到达可控上游；成功路径身份与用量字段逐项一致且等于期望；零泄露。
#[tokio::test]
async fn ac2_five_key_types_reach_upstream_identically_on_sqlite_and_double() {
    let _guard = contract_lock().lock().await;
    install_log_capture();
    reset_logs();
    let root = TempRoot::new("five-types");
    let (upstream, upstream_base) = start_upstream().await;
    let plain = std::str::from_utf8(PLAIN).expect("sentinel plaintext");
    let hash = digest(PLAIN);

    let mut default_project = personal_facts();
    default_project
        .key
        .as_mut()
        .expect("key")
        .default_project_ref = Some(PROJECT.to_string());
    let mut personal_expected_project = personal_expected();
    personal_expected_project.key_project_id = Some(PROJECT.to_string());

    let cases: Vec<(&str, IdentityFacts, IdentityCols)> = vec![
        ("personal", personal_facts(), personal_expected()),
        ("team_member", team_member_facts(), team_member_expected()),
        ("team", team_facts(), team_expected()),
        (
            "service_account",
            service_account_facts(),
            service_account_expected(),
        ),
        ("agent", agent_facts(), agent_expected()),
        ("user_agent", user_agent_facts(), user_agent_expected()),
        (
            "personal_default_project",
            default_project,
            personal_expected_project,
        ),
    ];

    for (name, facts, expected_cols) in &cases {
        let sqlite_path = root.join(&format!("five-{name}.db"));
        create_sqlite_from_facts(&sqlite_path, &[facts]).await;
        let (adapter, _control) = TestStoreAdapter::loaded(vec![facts.clone()]);
        let stores = [
            FixtureStore::Sqlite {
                path: sqlite_path.clone(),
            },
            FixtureStore::Double(adapter),
        ];

        let mut store_rows: Vec<Vec<IdentityCols>> = Vec::new();
        for (store_index, store) in stores.iter().enumerate() {
            reset_logs();
            let gw = start_gateway(&root.path, store, &upstream_base, None).await;
            let mut usage_request_ids: Vec<String> = Vec::new();
            for entry in Entry::ALL {
                for cred in [Cred::bearer(plain), Cred::api_key(plain)] {
                    let before = upstream_count(&upstream).await;
                    let reply = send_entry(entry, &cred, &gw.base).await;
                    assert_eq!(
                        reply.status, 200,
                        "{name} {store_index} {entry:?} 应放行: {}",
                        reply.body
                    );
                    let request_id = reply.request_id.clone().expect("成功响应应带 x-request-id");
                    assert!(!reply.body.contains(plain), "响应不得含明文哨兵");
                    assert!(!reply.body.contains(&hash), "响应不得含哈希哨兵");
                    let after = upstream_count(&upstream).await;
                    if entry.is_inference() {
                        assert_eq!(
                            after,
                            before + 1,
                            "{name} {store_index} {entry:?} 应恰好触达上游一次"
                        );
                        usage_request_ids.push(request_id);
                    } else {
                        assert_eq!(
                            after, before,
                            "{name} {store_index} {entry:?} 模型列表不触达上游"
                        );
                    }
                }
            }
            assert_eq!(
                rejected_count(&gw.usage_path).await,
                0,
                "{name} 成功路径不得产生被拒记录"
            );
            let mut rows = Vec::new();
            for request_id in &usage_request_ids {
                let cols = wait_usage_identity(&gw.usage_path, request_id).await;
                assert_eq!(
                    &cols, expected_cols,
                    "{name} {store_index} 成功路径身份与用量字段应保持基线"
                );
                let debug = format!("{cols:?}");
                assert!(!debug.contains(plain), "用量字段不得含明文哨兵");
                assert!(!debug.contains(&hash), "用量字段不得含哈希哨兵");
                rows.push(cols);
            }
            assert_eq!(
                rows.len(),
                Entry::INFERENCE.len() * 2,
                "{name} {store_index} 三个推理入口 × 两种出示方式各产生一条用量"
            );
            store_rows.push(rows);
            drop(gw);
        }
        assert_eq!(
            store_rows[0], store_rows[1],
            "{name} 两存储的成功路径身份与用量字段必须一致"
        );
    }
}

// ─── AC-2：全部断链原因跨存储一致 ────────────────────────────────────────────

fn broken_cases() -> Vec<(&'static str, &'static str, IdentityFacts)> {
    let mut cases: Vec<(&'static str, &'static str, IdentityFacts)> = Vec::new();

    let mut facts = personal_facts();
    facts.key.as_mut().expect("key").active = false;
    cases.push(("key_disabled", "key_disabled", facts));

    let mut facts = personal_facts();
    facts.key.as_mut().expect("key").banned = Some(true);
    cases.push(("key_blocked", "key_blocked", facts));

    let mut facts = personal_facts();
    facts.key.as_mut().expect("key").expiry_raw = Some(rfc3339_in(-172_800));
    cases.push(("key_expired", "key_expired", facts));

    let mut facts = personal_facts();
    facts.key.as_mut().expect("key").expiry_raw = Some("not-a-timestamp".to_string());
    cases.push(("key_expiry_invalid", "key_expiry_invalid", facts));

    let mut facts = personal_facts();
    facts.key.as_mut().expect("key").organization_ref = None;
    cases.push(("organization_missing", "organization_missing", facts));

    let mut facts = personal_facts();
    facts.candidate_organizations[0].active = false;
    cases.push(("organization_disabled", "organization_disabled", facts));

    let mut facts = personal_facts();
    facts.candidate_organizations[0].org_type_raw = "partner".to_string();
    cases.push((
        "organization_kind_invalid",
        "organization_kind_invalid",
        facts,
    ));

    let mut facts = personal_facts();
    facts.candidate_organizations[0].tenant = OTHER_TENANT.to_string();
    cases.push(("tenant_mismatch", "tenant_mismatch", facts));

    let mut facts = personal_facts();
    {
        let key = facts.key.as_mut().expect("key");
        key.user_ref = None;
        key.organization_ref = None;
        key.team_ref = None;
        key.agent_ref = None;
    }
    cases.push(("key_owner_missing", "key_owner_missing", facts));

    let mut facts = service_account_facts();
    facts.key.as_mut().expect("key").user_ref = Some(USER.to_string());
    cases.push(("service_account_invalid", "service_account_invalid", facts));

    let mut facts = personal_facts();
    facts.subject.as_mut().expect("subject").user = None;
    cases.push(("user_missing", "user_missing", facts));

    let mut facts = personal_facts();
    facts
        .subject
        .as_mut()
        .expect("subject")
        .user
        .as_mut()
        .expect("user")
        .active = false;
    cases.push(("user_disabled", "user_disabled", facts));

    let mut facts = personal_facts();
    facts
        .subject
        .as_mut()
        .expect("subject")
        .org_membership_records
        .clear();
    cases.push(("org_member_missing", "org_member_missing", facts));

    let mut facts = personal_facts();
    facts
        .subject
        .as_mut()
        .expect("subject")
        .org_membership_records[0]
        .active = false;
    cases.push(("org_member_disabled", "org_member_disabled", facts));

    let mut facts = team_facts();
    facts.subject.as_mut().expect("subject").team = None;
    cases.push(("team_missing", "team_missing", facts));

    let mut facts = team_facts();
    facts
        .subject
        .as_mut()
        .expect("subject")
        .team
        .as_mut()
        .expect("team")
        .active = false;
    cases.push(("team_disabled", "team_disabled", facts));

    let mut facts = team_member_facts();
    facts
        .subject
        .as_mut()
        .expect("subject")
        .team_membership_records
        .clear();
    cases.push(("team_member_missing", "team_member_missing", facts));

    let mut facts = team_member_facts();
    facts
        .subject
        .as_mut()
        .expect("subject")
        .team_membership_records[0]
        .active = false;
    cases.push(("team_member_disabled", "team_member_disabled", facts));

    let mut facts = team_member_facts();
    facts.key.as_mut().expect("key").project_ref = Some(PROJECT.to_string());
    cases.push(("project_missing", "project_missing", facts));

    let mut facts = team_member_facts();
    facts.key.as_mut().expect("key").project_ref = Some(PROJECT.to_string());
    facts.subject.as_mut().expect("subject").project = Some(project_active());
    facts
        .subject
        .as_mut()
        .expect("subject")
        .project
        .as_mut()
        .expect("project")
        .active = false;
    cases.push(("project_disabled", "project_disabled", facts));

    let mut facts = team_member_facts();
    facts.key.as_mut().expect("key").project_ref = Some(PROJECT.to_string());
    facts.subject.as_mut().expect("subject").project = Some(project_active());
    facts
        .subject
        .as_mut()
        .expect("subject")
        .project
        .as_mut()
        .expect("project")
        .team_ref = Some(OTHER_TEAM.to_string());
    cases.push(("project_team_mismatch", "project_team_mismatch", facts));

    let mut facts = agent_facts();
    facts.subject.as_mut().expect("subject").agent = None;
    cases.push(("agent_missing", "agent_missing", facts));

    let mut facts = agent_facts();
    facts
        .subject
        .as_mut()
        .expect("subject")
        .agent
        .as_mut()
        .expect("agent")
        .active = false;
    cases.push(("agent_disabled", "agent_disabled", facts));

    let mut facts = team_member_facts();
    facts.key.as_mut().expect("key").organization_ref = Some(OTHER_ORG.to_string());
    facts.candidate_organizations = vec![org_active(ORG), org_active(OTHER_ORG)];
    cases.push((
        "organization_team_mismatch",
        "organization_team_mismatch",
        facts,
    ));

    cases
}

fn with_plaintext_case(mut facts: IdentityFacts, name: &str) -> (IdentityFacts, String, String) {
    let plaintext = format!("agw-285-chain-{name}-key-sentinel");
    let hash = digest(plaintext.as_bytes());
    if let Some(key) = facts.key.as_mut() {
        key.query_digest = hash.clone();
    }
    (facts, plaintext, hash)
}

/// AC-2 / AC-3：全部 24 个断链原因同一入口（Messages）两种出示方式在 SQLite 与替身两存储
/// 均统一 401、原因分类一致、上游零请求、无用量、无泄露，跨存储逐项一致。
#[tokio::test]
async fn ac2_all_chain_reasons_fail_closed_identically_on_sqlite_and_double() {
    let _guard = contract_lock().lock().await;
    install_log_capture();
    reset_logs();
    let root = TempRoot::new("broken");
    let (upstream, upstream_base) = start_upstream().await;

    let cases = broken_cases();
    assert_eq!(cases.len(), 24, "24 个断链原因全部覆盖");
    let mut seen_reasons: BTreeSet<&'static str> = BTreeSet::new();

    for (name, reason, base_facts) in &cases {
        let expected_reason: &'static str = reason;
        let (facts, plaintext, hash) = with_plaintext_case(base_facts.clone(), name);
        seen_reasons.insert(expected_reason);
        let sqlite_path = root.join(&format!("broken-{name}.db"));
        let sqlite_text = sqlite_path.to_string_lossy().into_owned();
        create_sqlite_from_facts(&sqlite_path, &[&facts]).await;
        let (adapter, _control) = TestStoreAdapter::loaded(vec![facts.clone()]);
        let stores = [
            FixtureStore::Sqlite {
                path: sqlite_path.clone(),
            },
            FixtureStore::Double(adapter),
        ];

        let mut store_rows: Vec<Vec<RejectedRow>> = Vec::new();
        for store in &stores {
            reset_logs();
            let gw = start_gateway(&root.path, store, &upstream_base, None).await;
            let creds = [Cred::bearer(&plaintext), Cred::api_key(&plaintext)];
            let mut request_ids = Vec::new();
            for cred in &creds {
                let request_id = assert_rejected(
                    Entry::Messages,
                    cred,
                    &gw.base,
                    &upstream,
                    expected_reason,
                    &plaintext,
                    &hash,
                    &[sqlite_text.as_str()],
                )
                .await;
                request_ids.push(request_id);
            }
            let rows = wait_rejected_rows(&gw.usage_path, &request_ids).await;
            tokio::time::sleep(Duration::from_millis(100)).await;
            let log = logs_snapshot();
            let mut ordered_rows = Vec::new();
            for (cred, request_id) in creds.iter().zip(request_ids.iter()) {
                let row = rows.get(request_id).expect("被拒记录存在").clone();
                assert_eq!(row.path, "/v1/messages", "{name} 被拒记录 path");
                assert_eq!(row.status_code, 401, "{name} 被拒记录 status_code");
                assert_eq!(row.reason, expected_reason, "{name} 被拒记录 reason");
                assert_eq!(
                    row.detail.as_deref(),
                    Some("authentication failed"),
                    "{name} 被拒记录 detail"
                );
                assert_eq!(row.organization_id, None, "{name} 被拒记录 organization_id");
                assert_eq!(
                    row.key_prefix,
                    cred.expected_key_prefix(),
                    "{name} 被拒记录 key_prefix"
                );
                assert!(
                    !format!("{row:?}").contains(&plaintext) && !format!("{row:?}").contains(&hash),
                    "{name} 被拒记录不得含明文或哈希哨兵"
                );
                assert_identity_rejection_logged(
                    &log,
                    request_id,
                    Entry::Messages,
                    expected_reason,
                    &plaintext,
                    &hash,
                    &gw.usage_path,
                );
                assert_eq!(
                    usage_count_for(&gw.usage_path, request_id).await,
                    0,
                    "{name} 被拒请求不得产生用量记录"
                );
                ordered_rows.push(row);
            }
            store_rows.push(ordered_rows);
            drop(gw);
        }

        // 跨存储逐项一致：被拒记录字段（除 request_id）与原因相同。
        assert_eq!(store_rows.len(), 2);
        assert_eq!(
            store_rows[0], store_rows[1],
            "{name} 两存储被拒记录字段必须一致"
        );
        assert_eq!(store_rows[0].len(), 2);
    }
    assert_eq!(seen_reasons.len(), 24, "24 个断链原因均已触发");
}

/// AC-2：四入口（含模型列表两种协议头）与两种出示方式对未知密钥、停用密钥、畸形凭证统一 401
/// 信封逐字一致、原因分类一致、跨存储一致。
#[tokio::test]
async fn ac2_entry_envelopes_and_unknown_malformed_match_across_stores() {
    let _guard = contract_lock().lock().await;
    install_log_capture();
    reset_logs();
    let root = TempRoot::new("envelopes");
    let (upstream, upstream_base) = start_upstream().await;

    let mut facts = personal_facts();
    let disabled_plain = "agw-285-envelope-disabled-key";
    let disabled_hash = digest(disabled_plain.as_bytes());
    let key = facts.key.as_mut().expect("key");
    key.active = false;
    key.query_digest = disabled_hash.clone();
    let unknown_plain = "agw-285-envelope-unknown-key";
    let unknown_hash = digest(unknown_plain.as_bytes());

    let sqlite_path = root.join("envelopes.db");
    let sqlite_text = sqlite_path.to_string_lossy().into_owned();
    create_sqlite_from_facts(&sqlite_path, &[&facts]).await;
    let (adapter, _control) = TestStoreAdapter::loaded(vec![facts.clone()]);
    let stores = [
        FixtureStore::Sqlite {
            path: sqlite_path.clone(),
        },
        FixtureStore::Double(adapter),
    ];

    let cases: Vec<(&str, Cred, &str, &str, &str)> = vec![
        (
            "unknown_bearer",
            Cred::bearer(unknown_plain),
            "unknown_key",
            unknown_plain,
            &unknown_hash,
        ),
        (
            "unknown_api_key",
            Cred::api_key(unknown_plain),
            "unknown_key",
            unknown_plain,
            &unknown_hash,
        ),
        (
            "disabled_bearer",
            Cred::bearer(disabled_plain),
            "key_disabled",
            disabled_plain,
            &disabled_hash,
        ),
        (
            "malformed_missing",
            Cred::none(),
            "malformed_authorization",
            disabled_plain,
            &disabled_hash,
        ),
        (
            "malformed_basic",
            Cred::auth_only("Basic agw-285-basic-sentinel"),
            "malformed_authorization",
            disabled_plain,
            &disabled_hash,
        ),
    ];

    let mut store_maps: Vec<HashMap<String, RejectedRow>> = Vec::new();
    for store in &stores {
        reset_logs();
        let gw = start_gateway(&root.path, store, &upstream_base, None).await;
        let mut request_ids = Vec::new();
        let mut planned: Vec<(String, Entry, Cred, String, String, String)> = Vec::new();
        for entry in Entry::ALL {
            for (case_name, cred, reason, plaintext, hash) in &cases {
                let reason_str: &str = reason;
                let plaintext_str: &str = plaintext;
                let hash_str: &str = hash;
                let request_id = assert_rejected(
                    entry,
                    cred,
                    &gw.base,
                    &upstream,
                    reason_str,
                    plaintext_str,
                    hash_str,
                    &[sqlite_text.as_str()],
                )
                .await;
                request_ids.push(request_id.clone());
                planned.push((
                    format!("{case_name}-{entry:?}"),
                    entry,
                    cred.clone(),
                    reason_str.to_string(),
                    plaintext_str.to_string(),
                    hash_str.to_string(),
                ));
            }
        }
        let rows = wait_rejected_rows(&gw.usage_path, &request_ids).await;
        tokio::time::sleep(Duration::from_millis(100)).await;
        let log = logs_snapshot();
        let mut map = HashMap::new();
        for ((case_key, entry, cred, reason, plaintext, hash), request_id) in
            planned.iter().zip(request_ids.iter())
        {
            let row = rows.get(request_id).expect("被拒记录存在").clone();
            assert_eq!(row.path, entry.path(), "{case_key} 被拒记录 path");
            assert_eq!(row.status_code, 401, "{case_key} 被拒记录 status_code");
            assert_eq!(row.reason, reason.as_str(), "{case_key} 被拒记录 reason");
            assert_eq!(
                row.detail.as_deref(),
                Some("authentication failed"),
                "{case_key} 被拒记录 detail"
            );
            assert_eq!(
                row.organization_id, None,
                "{case_key} 被拒记录 organization_id"
            );
            assert_eq!(
                row.key_prefix,
                cred.expected_key_prefix(),
                "{case_key} 被拒记录 key_prefix"
            );
            assert_identity_rejection_logged(
                &log,
                request_id,
                *entry,
                reason,
                plaintext,
                hash,
                &gw.usage_path,
            );
            assert_eq!(
                usage_count_for(&gw.usage_path, request_id).await,
                0,
                "{case_key} 被拒请求不得产生用量记录"
            );
            map.insert(case_key.clone(), row);
        }
        assert!(
            !log.contains(unknown_plain) && !log.contains(&unknown_hash),
            "日志不得含未知密钥明文或哈希哨兵"
        );
        assert!(
            !log.contains(disabled_plain) && !log.contains(&disabled_hash),
            "日志不得含停用密钥明文或哈希哨兵"
        );
        store_maps.push(map);
        drop(gw);
    }
    assert_eq!(store_maps.len(), 2);
    assert_eq!(
        store_maps[0], store_maps[1],
        "两存储四入口的拒绝记录字段必须逐项一致"
    );
    assert_eq!(store_maps[0].len(), Entry::ALL.len() * cases.len());
}

// ─── AC-3：停用 / 成员关系变更免重载失败关闭与恢复 ───────────────────────────

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum RecoveryToggle {
    UserFlag,
    UserStatus,
    OrgMemberFlag,
    OrgMemberRemoved,
    OrgFlag,
    TeamFlag,
    TeamMemberFlag,
    TeamMemberRemoved,
    ProjectFlag,
    AgentFlag,
    AgentKill,
}

impl RecoveryToggle {
    const ALL: [RecoveryToggle; 11] = [
        RecoveryToggle::UserFlag,
        RecoveryToggle::UserStatus,
        RecoveryToggle::OrgMemberFlag,
        RecoveryToggle::OrgMemberRemoved,
        RecoveryToggle::OrgFlag,
        RecoveryToggle::TeamFlag,
        RecoveryToggle::TeamMemberFlag,
        RecoveryToggle::TeamMemberRemoved,
        RecoveryToggle::ProjectFlag,
        RecoveryToggle::AgentFlag,
        RecoveryToggle::AgentKill,
    ];

    fn name(self) -> &'static str {
        match self {
            Self::UserFlag => "user_flag",
            Self::UserStatus => "user_status",
            Self::OrgMemberFlag => "org_member_flag",
            Self::OrgMemberRemoved => "org_member_removed",
            Self::OrgFlag => "org_flag",
            Self::TeamFlag => "team_flag",
            Self::TeamMemberFlag => "team_member_flag",
            Self::TeamMemberRemoved => "team_member_removed",
            Self::ProjectFlag => "project_flag",
            Self::AgentFlag => "agent_flag",
            Self::AgentKill => "agent_kill",
        }
    }

    fn reason(self) -> &'static str {
        match self {
            Self::UserFlag | Self::UserStatus => "user_disabled",
            Self::OrgMemberFlag => "org_member_disabled",
            Self::OrgMemberRemoved => "org_member_missing",
            Self::OrgFlag => "organization_disabled",
            Self::TeamFlag => "team_disabled",
            Self::TeamMemberFlag => "team_member_disabled",
            Self::TeamMemberRemoved => "team_member_missing",
            Self::ProjectFlag => "project_disabled",
            Self::AgentFlag | Self::AgentKill => "agent_disabled",
        }
    }

    fn base_facts(self) -> IdentityFacts {
        match self {
            Self::UserFlag
            | Self::UserStatus
            | Self::OrgMemberFlag
            | Self::OrgMemberRemoved
            | Self::OrgFlag => personal_facts(),
            Self::TeamFlag => team_facts(),
            Self::TeamMemberFlag | Self::TeamMemberRemoved => team_member_facts(),
            Self::ProjectFlag => {
                let mut facts = team_member_facts();
                facts.key.as_mut().expect("key").project_ref = Some(PROJECT.to_string());
                facts.subject.as_mut().expect("subject").project = Some(project_active());
                facts
            }
            Self::AgentFlag | Self::AgentKill => agent_facts(),
        }
    }

    fn expected_identity(self) -> IdentityCols {
        match self {
            Self::UserFlag
            | Self::UserStatus
            | Self::OrgMemberFlag
            | Self::OrgMemberRemoved
            | Self::OrgFlag => personal_expected(),
            Self::TeamFlag => team_expected(),
            Self::TeamMemberFlag | Self::TeamMemberRemoved | Self::ProjectFlag => {
                team_member_expected()
            }
            Self::AgentFlag | Self::AgentKill => agent_expected(),
        }
    }

    fn apply_facts(self, disabled: bool, facts: &mut IdentityFacts) {
        match self {
            Self::UserFlag => {
                facts
                    .subject
                    .as_mut()
                    .expect("subject")
                    .user
                    .as_mut()
                    .expect("user")
                    .active = !disabled;
            }
            Self::UserStatus => {
                facts
                    .subject
                    .as_mut()
                    .expect("subject")
                    .user
                    .as_mut()
                    .expect("user")
                    .account_state_raw = if disabled {
                    "disabled".to_string()
                } else {
                    "active".to_string()
                };
            }
            Self::OrgMemberFlag => {
                facts
                    .subject
                    .as_mut()
                    .expect("subject")
                    .org_membership_records[0]
                    .active = !disabled;
            }
            Self::OrgMemberRemoved => {
                if disabled {
                    facts
                        .subject
                        .as_mut()
                        .expect("subject")
                        .org_membership_records
                        .clear();
                } else {
                    facts
                        .subject
                        .as_mut()
                        .expect("subject")
                        .org_membership_records = vec![org_membership(ORG, true)];
                }
            }
            Self::OrgFlag => {
                facts.candidate_organizations[0].active = !disabled;
            }
            Self::TeamFlag => {
                facts
                    .subject
                    .as_mut()
                    .expect("subject")
                    .team
                    .as_mut()
                    .expect("team")
                    .active = !disabled;
            }
            Self::TeamMemberFlag => {
                facts
                    .subject
                    .as_mut()
                    .expect("subject")
                    .team_membership_records[0]
                    .active = !disabled;
            }
            Self::TeamMemberRemoved => {
                let subject = facts.subject.as_mut().expect("subject");
                if disabled {
                    subject.team_membership_records.clear();
                } else {
                    subject.team_membership_records = vec![team_membership(TEAM, true)];
                }
            }
            Self::ProjectFlag => {
                facts
                    .subject
                    .as_mut()
                    .expect("subject")
                    .project
                    .as_mut()
                    .expect("project")
                    .active = !disabled;
            }
            Self::AgentFlag => {
                facts
                    .subject
                    .as_mut()
                    .expect("subject")
                    .agent
                    .as_mut()
                    .expect("agent")
                    .active = !disabled;
            }
            Self::AgentKill => {
                facts
                    .subject
                    .as_mut()
                    .expect("subject")
                    .agent
                    .as_mut()
                    .expect("agent")
                    .stop_switch = Some(disabled);
            }
        }
    }
}

async fn toggle_sql(path: &Path, toggle: RecoveryToggle, disabled: bool) {
    let flag = i64::from(!disabled);
    match toggle {
        RecoveryToggle::UserFlag => {
            exec_sql(
                path,
                &format!("UPDATE users SET enabled={flag} WHERE id='{USER}'"),
            )
            .await;
        }
        RecoveryToggle::UserStatus => {
            let status = if disabled { "disabled" } else { "active" };
            exec_sql(
                path,
                &format!("UPDATE users SET status='{status}' WHERE id='{USER}'"),
            )
            .await;
        }
        RecoveryToggle::OrgMemberFlag => {
            exec_sql(
                path,
                &format!(
                    "UPDATE organization_memberships SET enabled={flag} WHERE user_id='{USER}' AND organization_id='{ORG}'"
                ),
            )
            .await;
        }
        RecoveryToggle::OrgMemberRemoved => {
            if disabled {
                exec_sql(
                    path,
                    &format!(
                        "DELETE FROM organization_memberships WHERE user_id='{USER}' AND organization_id='{ORG}'"
                    ),
                )
                .await;
            } else {
                exec_sql(
                    path,
                    &format!(
                        "INSERT OR REPLACE INTO organization_memberships (user_id, organization_id, enabled) VALUES ('{USER}','{ORG}',1)"
                    ),
                )
                .await;
            }
        }
        RecoveryToggle::OrgFlag => {
            exec_sql(
                path,
                &format!("UPDATE organizations SET enabled={flag} WHERE id='{ORG}'"),
            )
            .await;
        }
        RecoveryToggle::TeamFlag => {
            exec_sql(
                path,
                &format!("UPDATE teams SET enabled={flag} WHERE id='{TEAM}'"),
            )
            .await;
        }
        RecoveryToggle::TeamMemberFlag => {
            exec_sql(
                path,
                &format!(
                    "UPDATE team_memberships SET enabled={flag} WHERE team_id='{TEAM}' AND user_id='{USER}'"
                ),
            )
            .await;
        }
        RecoveryToggle::TeamMemberRemoved => {
            if disabled {
                exec_sql(
                    path,
                    &format!(
                        "DELETE FROM team_memberships WHERE team_id='{TEAM}' AND user_id='{USER}'"
                    ),
                )
                .await;
            } else {
                exec_sql(
                    path,
                    &format!(
                        "INSERT OR REPLACE INTO team_memberships (team_id, user_id, enabled) VALUES ('{TEAM}','{USER}',1)"
                    ),
                )
                .await;
            }
        }
        RecoveryToggle::ProjectFlag => {
            exec_sql(
                path,
                &format!("UPDATE projects SET enabled={flag} WHERE id='{PROJECT}'"),
            )
            .await;
        }
        RecoveryToggle::AgentFlag => {
            exec_sql(
                path,
                &format!("UPDATE agents SET enabled={flag} WHERE id='{AGENT}'"),
            )
            .await;
        }
        RecoveryToggle::AgentKill => {
            let kill = i64::from(disabled);
            exec_sql(
                path,
                &format!("UPDATE agents SET kill_switch={kill} WHERE id='{AGENT}'"),
            )
            .await;
        }
    }
}

fn control_facts() -> IdentityFacts {
    let mut facts = personal_facts();
    {
        let key = facts.key.as_mut().expect("key");
        key.id = CONTROL_KEY_ID.to_string();
        key.query_digest = digest(CONTROL_PLAIN.as_bytes());
        key.user_ref = Some(CONTROL_USER.to_string());
        key.organization_ref = Some(CONTROL_ORG.to_string());
    }
    {
        let subject = facts.subject.as_mut().expect("subject");
        subject.user.as_mut().expect("user").id = CONTROL_USER.to_string();
        subject.org_membership_records = vec![org_membership(CONTROL_ORG, true)];
    }
    facts.candidate_organizations = vec![org_active(CONTROL_ORG)];
    facts
}

/// AC-3：运行中停用 / 成员关系变更后下一请求立即失败关闭，恢复后下一请求立即放行，无关密钥
/// 不受影响；同一套用例在 SQLite 与替身两存储上结果一致，网关不重启。
#[tokio::test]
async fn ac3_runtime_disable_and_recover_without_reload_on_sqlite_and_double() {
    let _guard = contract_lock().lock().await;
    install_log_capture();
    reset_logs();
    let root = TempRoot::new("recover");
    let (upstream, upstream_base) = start_upstream().await;
    let plain = std::str::from_utf8(PLAIN).expect("sentinel plaintext");
    let hash = digest(PLAIN);
    let control_hash = digest(CONTROL_PLAIN.as_bytes());

    for toggle in RecoveryToggle::ALL {
        let name = toggle.name();
        let case_facts = toggle.base_facts();
        let control = control_facts();
        let sqlite_path = root.join(&format!("recover-{name}.db"));
        let sqlite_text = sqlite_path.to_string_lossy().into_owned();
        create_sqlite_from_facts(&sqlite_path, &[&case_facts, &control]).await;
        let (adapter, control_handle) =
            TestStoreAdapter::loaded(vec![case_facts.clone(), control.clone()]);
        let stores = [
            FixtureStore::Sqlite {
                path: sqlite_path.clone(),
            },
            FixtureStore::Double(adapter),
        ];

        let mut expected_rows: Vec<(usize, IdentityCols, IdentityCols)> = Vec::new();
        for (store_index, store) in stores.iter().enumerate() {
            reset_logs();
            let gw = start_gateway(&root.path, store, &upstream_base, None).await;
            let addr = gw.addr;

            // 前置：停用前放行。
            let before = upstream_count(&upstream).await;
            let reply = send_entry(Entry::Messages, &Cred::bearer(plain), &gw.base).await;
            assert_eq!(reply.status, 200, "{name} {store_index} 停用前应放行");
            assert_eq!(upstream_count(&upstream).await, before + 1);

            // 停用 / 移除：下一请求立即失败关闭；无关密钥不受影响。
            toggle_sql(&sqlite_path, toggle, true).await;
            if store_index == 1 {
                control_handle.mutate(0, |facts| toggle.apply_facts(true, facts));
            }
            let request_id = assert_rejected(
                Entry::Messages,
                &Cred::bearer(plain),
                &gw.base,
                &upstream,
                toggle.reason(),
                plain,
                &hash,
                &[sqlite_text.as_str()],
            )
            .await;
            let control_before = upstream_count(&upstream).await;
            let control_reply =
                send_entry(Entry::Messages, &Cred::bearer(CONTROL_PLAIN), &gw.base).await;
            assert_eq!(
                control_reply.status, 200,
                "{name} {store_index} 无关密钥不得受影响"
            );
            assert_eq!(
                upstream_count(&upstream).await,
                control_before + 1,
                "{name} {store_index} 无关密钥应到达上游一次"
            );
            let control_request_id = control_reply.request_id.expect("控制请求应带编号");

            // 恢复：下一请求立即放行，不重载、不重启。
            toggle_sql(&sqlite_path, toggle, false).await;
            if store_index == 1 {
                control_handle.mutate(0, |facts| toggle.apply_facts(false, facts));
            }
            let recovered_before = upstream_count(&upstream).await;
            let recovered = send_entry(Entry::Messages, &Cred::bearer(plain), &gw.base).await;
            assert_eq!(
                recovered.status, 200,
                "{name} {store_index} 恢复后下一请求应立即放行: {}",
                recovered.body
            );
            assert_eq!(
                upstream_count(&upstream).await,
                recovered_before + 1,
                "{name} {store_index} 恢复请求应到达上游一次"
            );
            let recovered_id = recovered.request_id.expect("恢复请求应带编号");

            assert_eq!(gw.addr, addr, "{name} {store_index} 不得重启（同一监听）");
            assert!(
                !gw.task.is_finished(),
                "{name} {store_index} 网关应仍在运行"
            );

            let rows = wait_rejected_rows(&gw.usage_path, std::slice::from_ref(&request_id)).await;
            let row = rows.get(&request_id).expect("被拒记录存在");
            assert_eq!(row.reason, toggle.reason(), "{name} 被拒记录 reason");
            assert_eq!(row.path, "/v1/messages");
            assert_eq!(row.status_code, 401);
            assert_eq!(row.detail.as_deref(), Some("authentication failed"));
            assert_eq!(row.organization_id, None);
            assert_eq!(row.key_prefix, Cred::bearer(plain).expected_key_prefix());

            let log = logs_snapshot();
            assert_identity_rejection_logged(
                &log,
                &request_id,
                Entry::Messages,
                toggle.reason(),
                plain,
                &hash,
                &gw.usage_path,
            );
            assert_eq!(
                usage_count_for(&gw.usage_path, &request_id).await,
                0,
                "{name} 被拒请求不得产生用量记录"
            );

            let case_cols = wait_usage_identity(&gw.usage_path, &recovered_id).await;
            assert_eq!(
                case_cols,
                toggle.expected_identity(),
                "{name} {store_index} 成功路径身份与用量字段"
            );
            let control_cols = wait_usage_identity(&gw.usage_path, &control_request_id).await;
            assert_eq!(
                control_cols,
                control_expected(),
                "{name} {store_index} 无关密钥身份与用量字段"
            );
            for cols in [&case_cols, &control_cols] {
                assert!(!format!("{cols:?}").contains(plain), "用量不得含明文哨兵");
                assert!(!format!("{cols:?}").contains(&hash), "用量不得含哈希哨兵");
                assert!(
                    !format!("{cols:?}").contains(&control_hash),
                    "用量不得含控制密钥哈希哨兵"
                );
            }
            expected_rows.push((store_index, case_cols, control_cols));
            drop(gw);
        }
        let sqlite_rows: Vec<_> = expected_rows
            .iter()
            .filter(|(index, _, _)| *index == 0)
            .map(|(_, case_cols, control_cols)| (case_cols, control_cols))
            .collect();
        let double_rows: Vec<_> = expected_rows
            .iter()
            .filter(|(index, _, _)| *index == 1)
            .map(|(_, case_cols, control_cols)| (case_cols, control_cols))
            .collect();
        assert_eq!(sqlite_rows, double_rows, "{name} 两存储恢复与用量一致");
    }
}

// ─── AC-3：存储不可用统一拒绝 ────────────────────────────────────────────────

/// AC-3：存储不可用（SQLite 启动后覆写/破坏库文件，替身切换不可用）统一 401、原因
/// `store_unavailable`、上游零请求、零用量、无底层细节与库路径泄露；两存储逐项一致。
#[tokio::test]
async fn ac3_store_unavailable_fails_closed_uniformly_on_sqlite_and_double() {
    let _guard = contract_lock().lock().await;
    install_log_capture();
    reset_logs();
    let root = TempRoot::new("unavailable");
    let (upstream, upstream_base) = start_upstream().await;
    let plain = std::str::from_utf8(PLAIN).expect("sentinel plaintext");
    let hash = digest(PLAIN);
    let facts = personal_facts();

    let sqlite_path = root.join("unavailable.db");
    create_sqlite_from_facts(&sqlite_path, &[&facts]).await;
    let (adapter, control) = TestStoreAdapter::loaded(vec![facts.clone()]);
    let stores = [
        FixtureStore::Sqlite {
            path: sqlite_path.clone(),
        },
        FixtureStore::Double(adapter),
    ];
    let path_text = sqlite_path.to_string_lossy().into_owned();
    let corruption = "agw-285-corrupted-store-sentinel-not-a-sqlite-db";

    let mut recorded: Vec<Vec<(String, Entry, Cred, RejectedRow)>> = vec![Vec::new(), Vec::new()];
    for (store_index, store) in stores.iter().enumerate() {
        let gw = start_gateway(&root.path, store, &upstream_base, None).await;

        // 前置：可用时放行。
        let before = upstream_count(&upstream).await;
        let ok = send_entry(Entry::Messages, &Cred::bearer(plain), &gw.base).await;
        assert_eq!(ok.status, 200, "{store_index} 不可用前应放行");
        assert_eq!(upstream_count(&upstream).await, before + 1);

        // 切换不可用：SQLite 覆写破坏库文件；替身切换不可用。
        if store_index == 0 {
            std::fs::write(&sqlite_path, corruption).expect("corrupt sqlite store");
        } else {
            control.set_available(false);
        }

        let mut request_ids = Vec::new();
        let mut planned: Vec<(String, Entry, Cred)> = Vec::new();
        for entry in Entry::ALL {
            for cred in [Cred::bearer(plain), Cred::api_key(plain)] {
                let request_id = assert_rejected(
                    entry,
                    &cred,
                    &gw.base,
                    &upstream,
                    "store_unavailable",
                    plain,
                    &hash,
                    &[path_text.as_str(), corruption],
                )
                .await;
                request_ids.push(request_id.clone());
                planned.push((request_id, entry, cred));
            }
        }
        let rows = wait_rejected_rows(&gw.usage_path, &request_ids).await;
        tokio::time::sleep(Duration::from_millis(100)).await;
        let log = logs_snapshot();
        for (request_id, entry, cred) in planned {
            let row = rows.get(&request_id).expect("被拒记录存在");
            assert_eq!(row.path, entry.path(), "{entry:?} 被拒记录 path");
            assert_eq!(row.status_code, 401, "{entry:?} 被拒记录 status_code");
            assert_eq!(row.reason, "store_unavailable", "{entry:?} 被拒记录 reason");
            assert_eq!(
                row.detail.as_deref(),
                Some("authentication failed"),
                "{entry:?} 被拒记录 detail 不得带底层细节"
            );
            assert_eq!(
                row.organization_id, None,
                "{entry:?} 被拒记录 organization_id"
            );
            assert_eq!(
                row.key_prefix,
                cred.expected_key_prefix(),
                "{entry:?} 被拒记录 key_prefix"
            );
            assert!(
                !format!("{row:?}").contains(&path_text)
                    && !format!("{row:?}").contains(corruption)
                    && !format!("{row:?}").contains("malformed")
                    && !format!("{row:?}").contains("not a database"),
                "{entry:?} 被拒记录不得泄露底层细节或路径"
            );
            assert_identity_rejection_logged(
                &log,
                &request_id,
                entry,
                "store_unavailable",
                plain,
                &hash,
                &gw.usage_path,
            );
            assert_eq!(
                usage_count_for(&gw.usage_path, &request_id).await,
                0,
                "{entry:?} 存储不可用不得产生用量记录"
            );
            recorded[store_index].push((request_id, entry, cred, row.clone()));
        }
        drop(gw);
    }

    let sqlite_rows: Vec<&RejectedRow> = recorded[0].iter().map(|(_, _, _, row)| row).collect();
    let double_rows: Vec<&RejectedRow> = recorded[1].iter().map(|(_, _, _, row)| row).collect();
    assert_eq!(
        sqlite_rows, double_rows,
        "SQLite 覆写与替身不可用两存储的统一拒绝字段必须一致"
    );
    assert_eq!(recorded[0].len(), Entry::ALL.len() * 2);
}

// ─── AC-1：管理面 `/admin/schema` 快照透传与非当前存储未配置口径 ──────────────

/// AC-1：`gateway_sees` 是不透明启动能力快照，管理面只透传；非当前存储（替身）不新增结构报告，
/// 按未配置口径返回；管理令牌守卫：已配置时缺失/错误令牌 401，未配置管理令牌时管理面关闭 404
/// `admin_surface_disabled`。
#[tokio::test]
async fn ac1_admin_schema_passes_sqlite_snapshot_and_marks_non_current_store_unconfigured() {
    let _guard = contract_lock().lock().await;
    install_log_capture();
    let root = TempRoot::new("admin-schema");
    let (_upstream, upstream_base) = start_upstream().await;
    let client = http_client();

    // SQLite：部分可选列（仅 expires_at），启动后加列不改变启动时快照。
    let sqlite_path = root.join("admin-schema.db");
    create_sqlite_from_facts(&sqlite_path, &[&personal_facts()]).await;
    exec_sql(&sqlite_path, "ALTER TABLE virtual_keys DROP COLUMN blocked").await;
    exec_sql(
        &sqlite_path,
        "ALTER TABLE virtual_keys DROP COLUMN allowed_models",
    )
    .await;
    exec_sql(
        &sqlite_path,
        "ALTER TABLE virtual_keys DROP COLUMN default_project_id",
    )
    .await;
    exec_sql(
        &sqlite_path,
        "ALTER TABLE virtual_keys DROP COLUMN default_application_id",
    )
    .await;
    exec_sql(
        &sqlite_path,
        "ALTER TABLE virtual_keys DROP COLUMN default_tool_id",
    )
    .await;
    let store = FixtureStore::Sqlite {
        path: sqlite_path.clone(),
    };
    let gw = start_gateway(&root.path, &store, &upstream_base, Some(ADMIN_TOKEN)).await;

    let fetch_schema = |base: String, token: Option<String>| {
        let client = client.clone();
        async move {
            let mut request = client.get(format!("{base}/admin/schema"));
            if let Some(token) = token {
                request = request.header("authorization", format!("Bearer {token}"));
            }
            let resp = request.send().await.expect("GET /admin/schema");
            let status = resp.status().as_u16();
            let body: Value = resp.json().await.expect("schema json");
            (status, body)
        }
    };

    let (no_token, no_token_body) = fetch_schema(gw.base.clone(), None).await;
    assert_eq!(no_token, 401, "已配置管理令牌时缺失令牌应 401");
    let (bad_token, bad_token_body) =
        fetch_schema(gw.base.clone(), Some("agw-285-wrong-token".into())).await;
    assert_eq!(bad_token, 401, "管理令牌错误应 401");
    assert_eq!(
        no_token_body, bad_token_body,
        "缺失与错误令牌返回同一 401 认证错误信封"
    );

    let (status, body) = fetch_schema(gw.base.clone(), Some(ADMIN_TOKEN.to_string())).await;
    assert_eq!(status, 200);
    assert_eq!(
        body["keys"]["gateway_sees"],
        json!({
            "default_project_id": false,
            "default_application_id": false,
            "default_tool_id": false,
            "expires_at": true,
            "allowed_models": false,
            "blocked": false,
        }),
        "SQLite 适配器生成的启动能力快照按既有字段透传"
    );
    assert!(
        body["registry"].get("gateway_sees").is_none(),
        "登记库报告永不出现 gateway_sees"
    );
    assert_eq!(body["write_allowed"], false, "未配置登记库不可写");

    // 启动后加列：tables 现查反映，gateway_sees 仍是启动时快照（不重新解释）。
    exec_sql(
        &sqlite_path,
        "ALTER TABLE virtual_keys ADD COLUMN blocked INTEGER NOT NULL DEFAULT 0",
    )
    .await;
    let (_, body) = fetch_schema(gw.base.clone(), Some(ADMIN_TOKEN.to_string())).await;
    assert_eq!(
        body["keys"]["gateway_sees"],
        json!({
            "default_project_id": false,
            "default_application_id": false,
            "default_tool_id": false,
            "expires_at": true,
            "allowed_models": false,
            "blocked": false,
        }),
        "启动能力快照不随库变化"
    );
    let virtual_keys = body["keys"]["tables"]
        .as_array()
        .expect("tables")
        .iter()
        .find(|table| table["name"] == "virtual_keys")
        .expect("virtual_keys 表存在");
    let columns: Vec<&str> = virtual_keys["columns"]
        .as_array()
        .expect("columns")
        .iter()
        .map(|column| column.as_str().expect("column name"))
        .collect();
    assert!(columns.contains(&"blocked"), "tables 应反映启动后新增列");
    drop(gw);

    // 未配置管理令牌：管理面关闭，404 admin_surface_disabled（与 admin.rs::authorize 一致）。
    let disabled_path = root.join("admin-schema-disabled.db");
    create_sqlite_from_facts(&disabled_path, &[&personal_facts()]).await;
    let disabled_store = FixtureStore::Sqlite {
        path: disabled_path,
    };
    let gw = start_gateway(&root.path, &disabled_store, &upstream_base, None).await;
    let (status, body) = fetch_schema(gw.base.clone(), None).await;
    assert_eq!(status, 404, "未配置管理令牌时管理面关闭");
    assert_eq!(body["error"], "admin_surface_disabled");
    drop(gw);

    // 替身（非当前存储）：不新增结构报告，密钥库报告按未配置口径，gateway_sees 省略。
    let (adapter, _control) = TestStoreAdapter::loaded(vec![personal_facts()]);
    let double_store = FixtureStore::Double(adapter);
    let gw = start_gateway(&root.path, &double_store, &upstream_base, Some(ADMIN_TOKEN)).await;
    let (status, body) = fetch_schema(gw.base.clone(), Some(ADMIN_TOKEN.to_string())).await;
    assert_eq!(status, 200);
    assert_eq!(
        body["keys"],
        json!({
            "configured": false,
            "error": null,
            "compatible": null,
            "user_version": null,
            "fingerprint": null,
            "required": [],
            "tables": [],
            "missing": [],
            "migration_version": null,
            "last_migration_at": null,
        }),
        "非当前存储仍返回未配置口径且省略 gateway_sees"
    );
    assert!(body["keys"].get("gateway_sees").is_none());
    assert!(body["registry"].get("gateway_sees").is_none());
    assert_eq!(body["write_allowed"], false);
}

/// 测试替身上游：POST 统一返回 Anthropic 成功响应；模型列表入口不触达上游。
async fn start_upstream() -> (MockServer, String) {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(ANTHROPIC_OK.as_bytes().to_vec(), "application/json"),
        )
        .mount(&server)
        .await;
    let base = server.uri();
    (server, base)
}
