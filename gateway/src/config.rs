//! T15 `Config` 启动快照 + 边界类型壳。
//!
//! 职责：
//! - 启动时把全部环境变量一次性读成只读 `Config`；跨模块不变量在构造时校验，错误只含**变量名**；
//! - `SecretString` 用类型系统保证密钥不会经 `Debug` / `Display` 泄露（原则 21）；
//! - L1 `EdgePolicy` / L6 `ClientProfile` 的**类型壳与默认值**（行为由 WP02 `edge.rs` / `body_limit.rs`、
//!   WP03 `upstream.rs` 填充）；
//! - 请求侧剥离谓词 `should_strip_request_header`：WP03 删请求头的唯一入口（纯函数、无 I/O）。
//!
//! 本文件不做鉴权、不做转发、不认识 `model`（L1 判据）。

use std::env;
use std::fmt;
use std::net::SocketAddr;
use std::path::PathBuf;
use std::time::Duration;

use subtle::ConstantTimeEq;
use url::{Host, Url};

use crate::edge::EdgePolicy;
use crate::identity::adapter::{StoreConfigError, StoreConfigRegistry};
use crate::secret::SecretString;

/// 默认监听地址（`GATEWAY_LISTEN_ADDR` 未设置时）。
pub const DEFAULT_LISTEN_ADDR: &str = "127.0.0.1:8080";
/// 默认上游基址（`GATEWAY_UPSTREAM_BASE_URL` 未设置时）。
pub const DEFAULT_UPSTREAM_BASE_URL: &str = "https://api.deepseek.com/anthropic";

// ─── ConfigError ───────────────────────────────────────────────────────────────

/// 启动校验错误。`Display` **只含变量名与原因**，永不含值。
#[derive(Debug, PartialEq, Eq)]
pub enum ConfigError {
    /// 环境变量未设置。
    Missing(&'static str),
    /// 环境变量为空，或不是合法 Unicode。
    Empty(&'static str),
    /// 不是合法 `SocketAddr`。
    InvalidAddr(&'static str),
    /// 不是合法 URL、非 https、缺 host，或 http 但未满足 loopback 放行条件。
    InvalidUrl(&'static str),
    /// `GATEWAY_TOKEN` 与 `DEEPSEEK_API_KEY` 相同。
    TokensEqual,
    /// `GATEWAY_ADMIN_TOKEN` 与 `GATEWAY_TOKEN` 相同。
    AdminTokensEqual,
    /// 数值类配置不是非负整数，或超时为 0。
    InvalidNumber(&'static str),
    /// 枚举类配置写了不支持的值。只报变量名与支持的值，不回显输入。
    InvalidChoice(&'static str),
    /// 存储类型或其连接配置错误：安全文案由存储配置描述符给出。
    Store(StoreConfigError),
    /// 浏览器来源白名单里有非法来源（只报变量名，不回显值）。
    InvalidOrigin(&'static str),
}

impl fmt::Display for ConfigError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Missing(var) => write!(f, "{var} is required but not set"),
            Self::Empty(var) => write!(f, "{var} is required to be a non-empty value"),
            Self::InvalidAddr(var) => {
                write!(f, "{var} must be a valid socket address (host:port)")
            }
            Self::InvalidUrl(var) => write!(
                f,
                "{var} must be a valid https URL with a host (plain http is only allowed when listening on loopback with GATEWAY_UPSTREAM_ALLOW_HTTP=1 and a loopback host)"
            ),
            Self::TokensEqual => write!(
                f,
                "GATEWAY_TOKEN and DEEPSEEK_API_KEY must not hold the same value"
            ),
            Self::AdminTokensEqual => write!(
                f,
                "GATEWAY_ADMIN_TOKEN and GATEWAY_TOKEN must not hold the same value"
            ),
            Self::InvalidNumber(var) => write!(
                f,
                "{var} must be a non-negative integer (timeouts must be greater than 0)"
            ),
            Self::InvalidChoice(var) => write!(f, "{var} must be one of: log, sqlite, both"),
            Self::Store(err) => write!(f, "{err}"),
            Self::InvalidOrigin(var) => write!(
                f,
                "{var} must be a comma-separated list of http(s) origins (scheme://host[:port])"
            ),
        }
    }
}

// ─── L6 ClientProfile ──────────────────────────────────────────────────────────

/// L6 出站客户端策略（T11），按「这类请求」分，不按 provider 分。
///
/// **只表达重定向策略**：关闭自动解压是 WP03 `build_client` 里所有客户端的底座，不归枚举管
/// （对齐 cc-switch `base_builder`）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ClientProfile {
    /// 跟随有限次重定向（v1 未用）。
    Provider,
    /// 解压关闭由底座保证；本变体仅表示 v1 可能的其它解码策略（v1 未用）。
    Undecoded,
    /// `redirect::Policy::none()`：带自定义鉴权头，防止跨域带走 `x-api-key`。本 spike 默认。
    NoRedirect,
    /// `Policy::none()` + 本机直连不走代理（v1 未用）。
    Direct,
}

impl ClientProfile {
    /// 本 spike 默认 `NoRedirect`（data-model「ClientProfile」）。
    pub fn passthrough_default() -> Self {
        Self::NoRedirect
    }
}

// ─── L6 UpstreamTiming（本 mission 新增） ────────────────────────────────────

/// 上游传输的时序与重试配置。启动时一次读取，只读。
///
/// 为什么 `headers_timeout` 与 body 无关：SSE 流可能任意长，非流式大响应可能数分钟，
/// 所以这里**只**给「连接建立」和「等待响应头」设超时，body 阶段不设（spec 的已知限制）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct UpstreamTiming {
    /// 连接建立超时（TCP / TLS 握手）。放在 `base_builder`，所有出站客户端共用。
    pub connect_timeout: Duration,
    /// 发出请求后等待**响应头**的超时。不含 body / SSE 流。
    pub headers_timeout: Duration,
    /// 最大重试次数，仅针对「没拿到响应头」的失败。0 = 不重试。
    pub max_retries: u32,
}

impl Default for UpstreamTiming {
    fn default() -> Self {
        Self {
            connect_timeout: Duration::from_millis(5000),
            headers_timeout: Duration::from_millis(60000),
            max_retries: 1,
        }
    }
}

impl UpstreamTiming {
    fn from_lookup(get: Lookup<'_>) -> Result<Self, ConfigError> {
        let d = Self::default();
        Ok(Self {
            connect_timeout: match read_ms(get, "GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS")? {
                Some(ms) => Duration::from_millis(ms),
                None => d.connect_timeout,
            },
            headers_timeout: match read_ms(get, "GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS")? {
                Some(ms) => Duration::from_millis(ms),
                None => d.headers_timeout,
            },
            max_retries: read_count(get, "GATEWAY_UPSTREAM_MAX_RETRIES")?.unwrap_or(d.max_retries),
        })
    }
}

// ─── T15 Config ────────────────────────────────────────────────────────────────

/// 启动时一次性读取的只读配置快照。热更新 = 整体替换 `Arc<Config>`，不允许运行时改单个字段。
pub struct Config {
    pub listen_addr: SocketAddr,
    pub upstream_base_url: Url,
    /// 启动时拼好的完整端点（含 `/v1/messages`）；WP03 只在其后追加客户端原始 query。
    pub upstream_endpoint: String,
    pub gateway_token: SecretString,
    pub upstream_api_key: SecretString,
    /// L1 入口边界策略（从 Config 派生，只读）。
    pub edge: EdgePolicy,
    /// L6 出站客户端策略（从 Config 派生，只读）。
    pub client_profile: ClientProfile,
    /// L6 上游时序与重试配置。
    pub upstream: UpstreamTiming,
    /// 主题1：身份存储配置。`None` = 未声明，沿用静态 `GATEWAY_TOKEN` 鉴权。
    pub keys_store: Option<KeysStoreConfig>,
    /// 主题2：用量事件有界队列容量。队列满时事件被丢弃并计数，请求路径不阻塞。
    pub usage_queue_capacity: usize,
    /// 主题2：用量事件落地端。存储层可替换——新增存储只加一个变体。
    pub usage_sink: UsageSinkConfig,
    /// 主题3：单上游熔断参数。
    pub circuit: CircuitBreakerConfig,
    /// 登记库路径。`None` = 未声明，沿用单上游行为（v1 默认）。
    pub registry_path: Option<PathBuf>,
    /// 管理面独立令牌（管理面写入设计的 `GATEWAY_ADMIN_TOKEN`）。
    /// `None` = 管理只读接口整体关闭（`/admin/snapshot` 返回 404）。
    pub admin_token: Option<SecretString>,
    /// OpenAI Chat Completions 入口的配置。
    pub chat: ChatEntryConfig,
    /// 浏览器直连网关的来源白名单（`GATEWAY_CORS_ORIGINS`）。空 = 不启用 CORS。
    pub cors_origins: Vec<String>,
}

/// 主题1：身份存储配置：存储类型 id + 该类型的不透明连接信息。
///
/// 存储类型 id 与连接信息的读取、校验都由适配器描述符提供，共享配置只负责选择与透传。
#[derive(Clone, PartialEq, Eq)]
pub struct KeysStoreConfig {
    kind: &'static str,
    connection: KeysStoreConnection,
}

impl KeysStoreConfig {
    pub(crate) fn new(kind: &'static str, connection: KeysStoreConnection) -> Self {
        Self { kind, connection }
    }

    /// 只暴露类型名，不暴露路径或将来的连接串（`Debug` 与日志共用）。
    pub fn kind(&self) -> &'static str {
        self.kind
    }

    /// 该类型描述符校验后的连接信息；共享配置不解释其形状。
    pub(crate) fn connection(&self) -> &KeysStoreConnection {
        &self.connection
    }
}

impl fmt::Debug for KeysStoreConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("KeysStoreConfig")
            .field("kind", &self.kind)
            .finish()
    }
}

/// 某存储适配器校验后的连接信息（不透明键值对：连接项名 → 去空白后的值）。
///
/// 只由适配器描述符构造与读取；`Debug` 只列连接项名，不输出任何值。
#[derive(Clone, PartialEq, Eq)]
pub struct KeysStoreConnection {
    entries: Vec<(&'static str, String)>,
}

impl KeysStoreConnection {
    pub(crate) fn new(entries: Vec<(&'static str, String)>) -> Self {
        Self { entries }
    }

    pub(crate) fn value(&self, item: &str) -> Option<&str> {
        self.entries
            .iter()
            .find(|(name, _)| *name == item)
            .map(|(_, value)| value.as_str())
    }
}

impl fmt::Debug for KeysStoreConnection {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let names: Vec<&'static str> = self.entries.iter().map(|(name, _)| *name).collect();
        f.debug_struct("KeysStoreConnection")
            .field("items", &names)
            .finish()
    }
}

/// 用量事件落地端。`Log` 是 v1 默认；`Sqlite` 给管理面查询层用；`Both` 双写。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum UsageSinkConfig {
    Log,
    Sqlite { path: PathBuf },
    Both { path: PathBuf },
}

impl UsageSinkConfig {
    /// 只暴露类型名，不暴露路径。
    pub fn kind(&self) -> &'static str {
        match self {
            Self::Log => "log",
            Self::Sqlite { .. } => "sqlite",
            Self::Both { .. } => "both",
        }
    }
}

// ─── 运行配置项清单（规划 M0.5）──────────────────────────────────────────────

/// 一个运行配置项的**描述**：读哪个变量、干什么用、是不是必需。
/// 这里没有放值的地方——`GET /admin/config` 只报「是否已配置」，不是「过滤掉敏感值」。
#[derive(Debug, Clone, Copy)]
pub struct EnvItem {
    pub name: &'static str,
    pub description: &'static str,
    /// 没有它网关起不来。
    pub required: bool,
    /// 值是口令或密钥。只是给人看的标记：接口本来就不带任何值。
    pub secret: bool,
}

/// 共享运行配置项，按名字排序；各存储适配器自己的连接项由注册表聚合。
///
/// 聚合清单由 [`env_items_for`] 产出：共享项 + 全部适配器描述符声明的连接项。
/// 一个不漏、一个不多都由测试守着：`env_items_tests` 会扫 `src/` 下源码里出现的变量名。
/// 登记里各接入点引用的凭证变量（`providers.credential_ref`）是数据驱动的名字，不在这张表里，
/// 由 `Registry::credential_refs` 单独报。编译期的 `GATEWAY_BUILD_COMMIT` 不是运行配置。
const SHARED_ENV_ITEMS: &[EnvItem] = &[
    EnvItem {
        name: "AGW_KEK",
        description: "上游密钥的总钥匙（64 位十六进制）；库里存的密文靠它解开",
        required: false,
        secret: true,
    },
    EnvItem {
        name: "AGW_KEK_FILE",
        description: "总钥匙文件路径（32 字节原始值或 64 位十六进制）；不设 AGW_KEK 时用它",
        required: false,
        secret: true,
    },
    EnvItem {
        name: "DEEPSEEK_API_KEY",
        description: "上游凭证",
        required: true,
        secret: true,
    },
    EnvItem {
        name: "GATEWAY_ADMIN_TOKEN",
        description: "管理接口的独立令牌；不设则管理接口整体关闭",
        required: false,
        secret: true,
    },
    EnvItem {
        name: "GATEWAY_CHAT_DEFAULT_MAX_TOKENS",
        description: "Chat 入口缺省的 max_tokens",
        required: false,
        secret: false,
    },
    EnvItem {
        name: "GATEWAY_CIRCUIT_FAILURE_THRESHOLD",
        description: "熔断：连续失败多少次就打开",
        required: false,
        secret: false,
    },
    EnvItem {
        name: "GATEWAY_CIRCUIT_HALF_OPEN_PERMITS",
        description: "熔断：半开时同时放行的探测名额",
        required: false,
        secret: false,
    },
    EnvItem {
        name: "GATEWAY_CIRCUIT_HALF_OPEN_SUCCESSES",
        description: "熔断：半开时连续成功多少次就闭合",
        required: false,
        secret: false,
    },
    EnvItem {
        name: "GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS",
        description: "熔断：打开后多久进入半开（毫秒）",
        required: false,
        secret: false,
    },
    EnvItem {
        name: "GATEWAY_CORS_ORIGINS",
        description:
            "允许浏览器直连网关的来源白名单（逗号分隔的 scheme://host[:port]）；不设则关闭 CORS",
        required: false,
        secret: false,
    },
    EnvItem {
        name: "GATEWAY_KEYS_STORE",
        description: "虚拟密钥存储类型；不设则用静态令牌",
        required: false,
        secret: false,
    },
    EnvItem {
        name: "GATEWAY_LISTEN_ADDR",
        description: "监听地址",
        required: false,
        secret: false,
    },
    EnvItem {
        name: "GATEWAY_REGISTRY_SQLITE_PATH",
        description: "登记库路径；不设则不加载登记（单上游）",
        required: false,
        secret: false,
    },
    EnvItem {
        name: "GATEWAY_TOKEN",
        description: "客户端调用网关用的静态令牌",
        required: true,
        secret: true,
    },
    EnvItem {
        name: "GATEWAY_UPSTREAM_ALLOW_HTTP",
        description: "允许 http 上游（仅本机回环监听时生效）",
        required: false,
        secret: false,
    },
    EnvItem {
        name: "GATEWAY_UPSTREAM_BASE_URL",
        description: "单上游模式的上游基址",
        required: false,
        secret: false,
    },
    EnvItem {
        name: "GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS",
        description: "连接上游的超时（毫秒）",
        required: false,
        secret: false,
    },
    EnvItem {
        name: "GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS",
        description: "等上游响应头的超时（毫秒）",
        required: false,
        secret: false,
    },
    EnvItem {
        name: "GATEWAY_UPSTREAM_MAX_RETRIES",
        description: "单上游的重试次数",
        required: false,
        secret: false,
    },
    EnvItem {
        name: "GATEWAY_USAGE_QUEUE_CAPACITY",
        description: "用量事件队列容量",
        required: false,
        secret: false,
    },
    EnvItem {
        name: "GATEWAY_USAGE_SINK",
        description: "用量事件落地方式；不设则只进日志",
        required: false,
        secret: false,
    },
    EnvItem {
        name: "GATEWAY_USAGE_SQLITE_PATH",
        description: "用量库路径；GATEWAY_USAGE_SINK 含 sqlite 时必需",
        required: false,
        secret: false,
    },
    EnvItem {
        name: "RUST_LOG",
        description: "日志级别过滤；不设为 info",
        required: false,
        secret: false,
    },
];

/// 运行配置项聚合清单：共享运行配置项 + 注册表内各存储描述符声明的连接项，
/// 按名称排序、去重。`/admin/config` 与防漂移测试读同一份聚合源。
pub fn env_items_for(registry: &StoreConfigRegistry) -> Vec<EnvItem> {
    let mut items = SHARED_ENV_ITEMS.to_vec();
    items.extend(registry.connection_items());
    items.sort_by_key(|item| item.name);
    items.dedup_by_key(|item| item.name);
    items
}

/// 已配置 = 设置了且不是空白。只返回布尔：值在这一行就被丢掉，不可能再进响应。
fn is_configured(value: Option<std::ffi::OsString>) -> bool {
    value.is_some_and(|v| !v.to_string_lossy().trim().is_empty())
}

impl Config {
    /// 运行配置项是否已配置（规划 M0.5）。只返回布尔。
    pub fn env_is_set(name: &str) -> bool {
        is_configured(env::var_os(name))
    }
}

/// 明文 HTTP 上游允许的回环主机：`localhost`、`127.0.0.1`、`::1`。
///
/// 启动配置校验与登记库接入点校验共用这一判定，避免两处口径漂移。
pub(crate) fn is_loopback_http_host(url: &Url) -> bool {
    match url.host() {
        Some(Host::Domain(domain)) => domain.eq_ignore_ascii_case("localhost"),
        Some(Host::Ipv4(ip)) => ip.is_loopback(),
        Some(Host::Ipv6(ip)) => ip.is_loopback(),
        None => false,
    }
}

/// 与 `std::env::var` 同形的查找函数；单测用闭包替身，不碰进程环境。
type Lookup<'a> = &'a dyn Fn(&'static str) -> Result<String, env::VarError>;

impl Config {
    /// 从进程环境读取并校验。失败原因见 [`ConfigError`]，永不含任何值。
    pub fn try_from_env() -> Result<Self, ConfigError> {
        Self::try_from_lookup(&|key| env::var(key))
    }

    /// 读取顺序与 data-model「Config」一致：listen → base url → token → key。
    /// 校验顺序：先「空」再「相等」，避免缺一个变量时误报相等。
    fn try_from_lookup(get: Lookup<'_>) -> Result<Self, ConfigError> {
        let listen_raw = read_optional(get, "GATEWAY_LISTEN_ADDR", ConfigError::InvalidAddr)?;
        let base_raw = read_optional(get, "GATEWAY_UPSTREAM_BASE_URL", ConfigError::InvalidUrl)?;
        let gateway_token = read_secret(get, "GATEWAY_TOKEN")?;
        let upstream_api_key = read_secret(get, "DEEPSEEK_API_KEY")?;
        // 管理面独立令牌：未设置 = 管理只读接口整体关闭。
        let admin_token = read_admin_token(get)?;
        // 主题1：共享配置只选择存储类型并透传该类型的不透明连接信息；连接项读取、校验与
        // 失败文案由注册表内对应存储描述符提供。这里只读配置，不打开存储——打开与探测在装配点做。
        let keys_store = StoreConfigRegistry::production()
            .resolve_keys_store(get)
            .map_err(ConfigError::Store)?;

        if gateway_token
            .expose()
            .as_bytes()
            .ct_eq(upstream_api_key.expose().as_bytes())
            .into()
        {
            return Err(ConfigError::TokensEqual);
        }

        // 管理令牌与客户端令牌同值：客户端持有人将同时打开管理只读面，等于没有管理面。
        if let Some(admin) = admin_token.as_ref() {
            if admin
                .expose()
                .as_bytes()
                .ct_eq(gateway_token.expose().as_bytes())
                .into()
            {
                return Err(ConfigError::AdminTokensEqual);
            }
        }

        let listen_addr: SocketAddr = listen_raw
            .as_deref()
            .unwrap_or(DEFAULT_LISTEN_ADDR)
            .parse()
            .map_err(|_| ConfigError::InvalidAddr("GATEWAY_LISTEN_ADDR"))?;

        let upstream_base_url =
            Url::parse(base_raw.as_deref().unwrap_or(DEFAULT_UPSTREAM_BASE_URL))
                .map_err(|_| ConfigError::InvalidUrl("GATEWAY_UPSTREAM_BASE_URL"))?;

        // http 上游只给集成测试夹具用：必须同时满足 loopback 监听 + 显式开关 + 回环上游主机。
        // 产品面默认拒绝（C-004）。
        let allow_http = listen_addr.ip().is_loopback()
            && matches!(get("GATEWAY_UPSTREAM_ALLOW_HTTP"), Ok(v) if v == "1");
        let scheme_ok = match upstream_base_url.scheme() {
            "https" => upstream_base_url.host_str().is_some(),
            "http" => allow_http && is_loopback_http_host(&upstream_base_url),
            _ => false,
        };
        if !scheme_ok {
            return Err(ConfigError::InvalidUrl("GATEWAY_UPSTREAM_BASE_URL"));
        }

        // 禁止 Url::join：基址无尾斜杠会丢掉 `anthropic` 段（plan IC-03）。
        let upstream_endpoint = format!(
            "{}/v1/messages",
            upstream_base_url.as_str().trim_end_matches('/')
        );

        Ok(Self {
            listen_addr,
            upstream_base_url,
            upstream_endpoint,
            gateway_token,
            upstream_api_key,
            edge: EdgePolicy::passthrough_default(),
            client_profile: ClientProfile::passthrough_default(),
            upstream: UpstreamTiming::from_lookup(get)?,
            keys_store,
            usage_queue_capacity: read_usage_queue_capacity(get)?,
            usage_sink: read_usage_sink(get)?,
            circuit: read_circuit_config(get)?,
            registry_path: read_registry_path(get)?,
            admin_token,
            chat: read_chat_config(get)?,
            cors_origins: read_cors_origins(get)?,
        })
    }
}

/// 可选变量：未设置 → `None`（用默认值）；非 Unicode → 视为非法值，只报变量名。
fn read_optional(
    get: Lookup<'_>,
    key: &'static str,
    invalid: fn(&'static str) -> ConfigError,
) -> Result<Option<String>, ConfigError> {
    match get(key) {
        Ok(v) => Ok(Some(v)),
        Err(env::VarError::NotPresent) => Ok(None),
        Err(env::VarError::NotUnicode(_)) => Err(invalid(key)),
    }
}

/// 毫秒数：未设置 → `None`；非数字 / 负数 / 0 → `InvalidNumber`（只报变量名）。
fn read_ms(get: Lookup<'_>, key: &'static str) -> Result<Option<u64>, ConfigError> {
    match get(key) {
        Ok(v) => {
            let n: u64 = v
                .trim()
                .parse()
                .map_err(|_| ConfigError::InvalidNumber(key))?;
            if n == 0 {
                return Err(ConfigError::InvalidNumber(key));
            }
            Ok(Some(n))
        }
        Err(env::VarError::NotPresent) => Ok(None),
        Err(env::VarError::NotUnicode(_)) => Err(ConfigError::InvalidNumber(key)),
    }
}

/// 非负整数（允许 0，用于重试次数）：未设置 → `None`；非数字 / 负数 / 超出 u32 → `InvalidNumber`。
fn read_count(get: Lookup<'_>, key: &'static str) -> Result<Option<u32>, ConfigError> {
    match get(key) {
        Ok(v) => {
            let n: u32 = v
                .trim()
                .parse()
                .map_err(|_| ConfigError::InvalidNumber(key))?;
            Ok(Some(n))
        }
        Err(env::VarError::NotPresent) => Ok(None),
        Err(env::VarError::NotUnicode(_)) => Err(ConfigError::InvalidNumber(key)),
    }
}

/// 用量事件队列容量的默认值与上限。
pub const DEFAULT_USAGE_QUEUE_CAPACITY: usize = 1024;
pub const MAX_USAGE_QUEUE_CAPACITY: usize = 65536;

/// 队列容量：未设置 → 1024；非数字 / 0 / 超上限 → `InvalidNumber`（只报变量名）。
///
/// 调大只能降低丢弃概率，**不构成可靠投递保证**；v1 不用于计费。
/// `GATEWAY_USAGE_SINK`：log（默认）/ sqlite / both。选后两者时路径必填。
fn read_usage_sink(get: Lookup<'_>) -> Result<UsageSinkConfig, ConfigError> {
    let raw = read_optional(get, "GATEWAY_USAGE_SINK", ConfigError::InvalidChoice)?
        .unwrap_or_else(|| "log".to_string());
    match raw.trim() {
        "log" => Ok(UsageSinkConfig::Log),
        "sqlite" | "both" => {
            let path = read_optional(get, "GATEWAY_USAGE_SQLITE_PATH", ConfigError::Empty)?
                .ok_or(ConfigError::Missing("GATEWAY_USAGE_SQLITE_PATH"))?;
            if path.trim().is_empty() {
                return Err(ConfigError::Empty("GATEWAY_USAGE_SQLITE_PATH"));
            }
            let path = PathBuf::from(path.trim());
            Ok(if raw.trim() == "sqlite" {
                UsageSinkConfig::Sqlite { path }
            } else {
                UsageSinkConfig::Both { path }
            })
        }
        _ => Err(ConfigError::InvalidChoice("GATEWAY_USAGE_SINK")),
    }
}

fn read_usage_queue_capacity(get: Lookup<'_>) -> Result<usize, ConfigError> {
    const KEY: &str = "GATEWAY_USAGE_QUEUE_CAPACITY";
    match get(KEY) {
        Ok(v) => {
            let n: usize = v
                .trim()
                .parse()
                .map_err(|_| ConfigError::InvalidNumber(KEY))?;
            if n == 0 || n > MAX_USAGE_QUEUE_CAPACITY {
                return Err(ConfigError::InvalidNumber(KEY));
            }
            Ok(n)
        }
        Err(env::VarError::NotPresent) => Ok(DEFAULT_USAGE_QUEUE_CAPACITY),
        Err(env::VarError::NotUnicode(_)) => Err(ConfigError::InvalidNumber(KEY)),
    }
}

/// 熔断参数。四个值都可由 GATEWAY_CIRCUIT_* 覆盖。
#[derive(Debug, Clone)]
pub struct CircuitBreakerConfig {
    /// 连续「拿不到响应头」多少次后打开。
    pub failure_threshold: u32,
    /// Open 持续多久后允许 HalfOpen 探测。0 = 立即可探测。
    pub open_cooldown: Duration,
    /// HalfOpen 连续成功多少次后关闭。
    pub half_open_successes: u32,
    /// HalfOpen 同时允许多少个探测请求。
    pub half_open_permits: u32,
}

impl Default for CircuitBreakerConfig {
    fn default() -> Self {
        Self {
            failure_threshold: 5,
            open_cooldown: Duration::from_secs(30),
            half_open_successes: 2,
            half_open_permits: 1,
        }
    }
}

/// 正整数（≥1）：未设置 → `None`；非数字 / 0 / 负数 / 超 u32 → `InvalidNumber`（只报变量名）。
fn read_positive(get: Lookup<'_>, key: &'static str) -> Result<Option<u32>, ConfigError> {
    match read_count(get, key)? {
        Some(0) => Err(ConfigError::InvalidNumber(key)),
        other => Ok(other),
    }
}

/// 熔断参数：阈值 / 半开成功数 / 半开名额 ≥ 1；冷却允许 0（立即可探测）。
fn read_circuit_config(get: Lookup<'_>) -> Result<CircuitBreakerConfig, ConfigError> {
    let d = CircuitBreakerConfig::default();
    let cooldown_ms = read_count(get, "GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS")?
        .unwrap_or(d.open_cooldown.as_millis() as u32);
    Ok(CircuitBreakerConfig {
        failure_threshold: read_positive(get, "GATEWAY_CIRCUIT_FAILURE_THRESHOLD")?
            .unwrap_or(d.failure_threshold),
        open_cooldown: Duration::from_millis(u64::from(cooldown_ms)),
        half_open_successes: read_positive(get, "GATEWAY_CIRCUIT_HALF_OPEN_SUCCESSES")?
            .unwrap_or(d.half_open_successes),
        half_open_permits: read_positive(get, "GATEWAY_CIRCUIT_HALF_OPEN_PERMITS")?
            .unwrap_or(d.half_open_permits),
    })
}

/// OpenAI Chat Completions 入口的配置。启动时一次读取，只读。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ChatEntryConfig {
    /// 客户端缺省 `max_tokens` 时填的默认值。
    pub default_max_tokens: u32,
}

/// `GATEWAY_CHAT_DEFAULT_MAX_TOKENS` 的默认值。
pub const DEFAULT_CHAT_MAX_TOKENS: u32 = 4096;

/// Chat 入口配置：未设置 → 默认值 4096；非数字 / 0 / 负数 → `InvalidNumber`（只报变量名）。
///
/// 解析风格与 `GATEWAY_CIRCUIT_*` 同一套（`read_positive`）。变量名与默认值在
/// spec / plan 里写死，**不得**改动：这是新的公开配置契约。
fn read_chat_config(get: Lookup<'_>) -> Result<ChatEntryConfig, ConfigError> {
    const KEY: &str = "GATEWAY_CHAT_DEFAULT_MAX_TOKENS";
    Ok(ChatEntryConfig {
        default_max_tokens: read_positive(get, KEY)?.unwrap_or(DEFAULT_CHAT_MAX_TOKENS),
    })
}

/// 登记库路径：未设置 → `None`（沿用单上游）；空白 → `Empty`。
///
/// 不校验文件是否存在——那是启动装配阶段的事（`registry::Registry::load`）。
fn read_registry_path(get: Lookup<'_>) -> Result<Option<PathBuf>, ConfigError> {
    const KEY: &str = "GATEWAY_REGISTRY_SQLITE_PATH";
    match read_optional(get, KEY, ConfigError::Empty)? {
        None => Ok(None),
        Some(raw) => {
            let path = raw.trim();
            if path.is_empty() {
                return Err(ConfigError::Empty(KEY));
            }
            Ok(Some(PathBuf::from(path)))
        }
    }
}

/// 管理面独立令牌：未设置 → `None`（管理只读接口整体关闭）；设成空白 → `Empty`。
///
/// 与 `read_secret` 一致**不 trim**——鉴权端本就拒绝首尾空白的凭据头，trim 会掩盖配置失误。
/// 允许与 `DEEPSEEK_API_KEY` 相同（互不相干），但**不允许与 `GATEWAY_TOKEN` 相同**
///（见装配校验段的 `AdminTokensEqual`）。
fn read_admin_token(get: Lookup<'_>) -> Result<Option<SecretString>, ConfigError> {
    const KEY: &str = "GATEWAY_ADMIN_TOKEN";
    match get(KEY) {
        Ok(v) if v.trim().is_empty() => Err(ConfigError::Empty(KEY)),
        Ok(v) => Ok(Some(SecretString::new(v))),
        Err(env::VarError::NotPresent) => Ok(None),
        Err(env::VarError::NotUnicode(_)) => Err(ConfigError::Empty(KEY)),
    }
}

/// 浏览器来源白名单（`GATEWAY_CORS_ORIGINS`）：逗号分隔，空值表示不启用。
/// 每项必须是 http(s) 的 origin（没有路径、查询、片段与用户信息）；规范化后去重。
fn read_cors_origins(get: Lookup<'_>) -> Result<Vec<String>, ConfigError> {
    const KEY: &str = "GATEWAY_CORS_ORIGINS";
    let Some(raw) = read_optional(get, KEY, ConfigError::InvalidOrigin)? else {
        return Ok(Vec::new());
    };
    if raw.trim().is_empty() {
        return Ok(Vec::new());
    }
    let mut origins = Vec::new();
    for item in raw.split(',') {
        let item = item.trim();
        if item.is_empty() {
            return Err(ConfigError::InvalidOrigin(KEY));
        }
        let parsed = Url::parse(item).map_err(|_| ConfigError::InvalidOrigin(KEY))?;
        if !matches!(parsed.scheme(), "http" | "https")
            || parsed.host_str().is_none()
            || !matches!(parsed.path(), "" | "/")
            || parsed.query().is_some()
            || parsed.fragment().is_some()
            || !parsed.username().is_empty()
            || parsed.password().is_some()
        {
            return Err(ConfigError::InvalidOrigin(KEY));
        }
        let origin = parsed.origin().ascii_serialization();
        if !origins.contains(&origin) {
            origins.push(origin);
        }
    }
    Ok(origins)
}

/// 密钥变量：缺失 → `Missing`；空或非 Unicode → `Empty`。密钥**不** trim，允许任意非空字节。
fn read_secret(get: Lookup<'_>, key: &'static str) -> Result<SecretString, ConfigError> {
    match get(key) {
        Ok(v) if v.is_empty() => Err(ConfigError::Empty(key)),
        Ok(v) => Ok(SecretString::new(v)),
        Err(env::VarError::NotPresent) => Err(ConfigError::Missing(key)),
        Err(env::VarError::NotUnicode(_)) => Err(ConfigError::Empty(key)),
    }
}

impl fmt::Debug for Config {
    /// 逐字段输出；密钥借 `SecretString` 的 `Debug`，URL 只输出 `upstream_endpoint`。
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Config")
            .field("listen_addr", &self.listen_addr)
            .field("upstream_endpoint", &self.upstream_endpoint)
            .field("gateway_token", &self.gateway_token)
            .field("upstream_api_key", &self.upstream_api_key)
            .field("edge", &self.edge)
            .field("client_profile", &self.client_profile)
            .field("upstream", &self.upstream)
            .field("registry_configured", &self.registry_path.is_some())
            .field("usage_sink", &self.usage_sink.kind())
            // 只暴露存储类型，不暴露路径或将来的连接串。
            .field(
                "keys_store",
                &self.keys_store.as_ref().map(KeysStoreConfig::kind),
            )
            .finish()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::edge::STRIP_REQUEST;
    use std::collections::HashMap;

    const TOKEN: &str = "gateway-token-0123456789abcdef";
    const KEY: &str = "sk-upstream-0123456789abcdef";
    const VALID: &[(&str, &str)] = &[("GATEWAY_TOKEN", TOKEN), ("DEEPSEEK_API_KEY", KEY)];

    fn cfg(pairs: &[(&'static str, &str)]) -> Result<Config, ConfigError> {
        let map: HashMap<&'static str, String> =
            pairs.iter().map(|(k, v)| (*k, (*v).to_string())).collect();
        let get = move |key: &'static str| map.get(key).cloned().ok_or(env::VarError::NotPresent);
        Config::try_from_lookup(&get)
    }

    fn with_valid(extra: &[(&'static str, &'static str)]) -> Vec<(&'static str, &'static str)> {
        let mut v = VALID.to_vec();
        v.extend_from_slice(extra);
        v
    }

    // ─── OpenAI Chat 入口：max_tokens 缺省值 ───

    /// 缺省填 4096（spec / plan 写死的默认值）。
    #[test]
    fn chat_default_max_tokens_defaults_to_4096() {
        assert_eq!(cfg(VALID).unwrap().chat.default_max_tokens, 4096);
        assert_eq!(DEFAULT_CHAT_MAX_TOKENS, 4096);
    }
    /// 合法值生效（下界是 1）。
    #[test]
    fn chat_default_max_tokens_accepts_valid_value() {
        let c = cfg(&with_valid(&[("GATEWAY_CHAT_DEFAULT_MAX_TOKENS", "1024")])).unwrap();
        assert_eq!(c.chat.default_max_tokens, 1024);
        let one = cfg(&with_valid(&[("GATEWAY_CHAT_DEFAULT_MAX_TOKENS", "1")])).unwrap();
        assert_eq!(one.chat.default_max_tokens, 1);
    }
    /// 非法值（0 / 负数 / 非数字）→ 启动失败，只报变量名，不回显值。
    #[test]
    fn chat_default_max_tokens_rejects_invalid_values_by_name_only() {
        for bad in ["0", "-1", "abc", "", "1.5"] {
            let err = cfg(&with_valid(&[("GATEWAY_CHAT_DEFAULT_MAX_TOKENS", bad)])).unwrap_err();
            assert_eq!(
                err,
                ConfigError::InvalidNumber("GATEWAY_CHAT_DEFAULT_MAX_TOKENS"),
                "{bad}"
            );
            let msg = err.to_string();
            assert!(msg.contains("GATEWAY_CHAT_DEFAULT_MAX_TOKENS"), "{msg}");
            // 值不得回显（检查 "key=value" 这个形状，那才是泄露）。
            assert!(!msg.contains(&format!("={bad}")), "{msg}");
        }
    }
    /// 错误文案里既没有值，也没有身份信息。
    #[test]
    fn chat_default_max_tokens_error_never_echoes_the_value() {
        let probe = "not-a-number-xyz";
        let err = cfg(&with_valid(&[("GATEWAY_CHAT_DEFAULT_MAX_TOKENS", probe)])).unwrap_err();
        assert!(!err.to_string().contains(probe), "{err}");
        assert!(!format!("{err:?}").contains(probe), "{err:?}");
    }

    // ─── 主题2：用量队列容量 ───
    #[test]
    fn circuit_config_defaults() {
        let c = cfg(VALID).unwrap();
        assert_eq!(c.circuit.failure_threshold, 5);
        assert_eq!(c.circuit.open_cooldown, Duration::from_secs(30));
        assert_eq!(c.circuit.half_open_successes, 2);
        assert_eq!(c.circuit.half_open_permits, 1);
    }
    #[test]
    fn circuit_config_accepts_valid_values() {
        let c = cfg(&with_valid(&[
            ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "3"),
            ("GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS", "200"),
            ("GATEWAY_CIRCUIT_HALF_OPEN_SUCCESSES", "1"),
            ("GATEWAY_CIRCUIT_HALF_OPEN_PERMITS", "4"),
        ]))
        .unwrap();
        assert_eq!(c.circuit.failure_threshold, 3);
        assert_eq!(c.circuit.open_cooldown, Duration::from_millis(200));
        assert_eq!(c.circuit.half_open_successes, 1);
        assert_eq!(c.circuit.half_open_permits, 4);
        // 冷却允许 0（立即可探测）。
        let zero = cfg(&with_valid(&[("GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS", "0")])).unwrap();
        assert_eq!(zero.circuit.open_cooldown, Duration::ZERO);
    }
    #[test]
    fn circuit_config_rejects_invalid_values() {
        for (key, bad) in [
            ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "0"),
            ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "abc"),
            ("GATEWAY_CIRCUIT_HALF_OPEN_SUCCESSES", "0"),
            ("GATEWAY_CIRCUIT_HALF_OPEN_PERMITS", "-1"),
            ("GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS", "xyz"),
        ] {
            let err = cfg(&with_valid(&[(key, bad)])).unwrap_err();
            assert_eq!(err, ConfigError::InvalidNumber(key), "{key}={bad}");
        }
    }
    #[test]
    fn usage_sink_defaults_to_log() {
        assert_eq!(cfg(VALID).unwrap().usage_sink, UsageSinkConfig::Log);
    }

    #[test]
    fn usage_sink_sqlite_requires_path() {
        let err = cfg(&[
            ("GATEWAY_TOKEN", TOKEN),
            ("DEEPSEEK_API_KEY", KEY),
            ("GATEWAY_USAGE_SINK", "sqlite"),
        ])
        .unwrap_err();
        assert_eq!(err, ConfigError::Missing("GATEWAY_USAGE_SQLITE_PATH"));
    }

    #[test]
    fn usage_sink_accepts_sqlite_and_both() {
        let one = cfg(&[
            ("GATEWAY_TOKEN", TOKEN),
            ("DEEPSEEK_API_KEY", KEY),
            ("GATEWAY_USAGE_SINK", "sqlite"),
            ("GATEWAY_USAGE_SQLITE_PATH", "/tmp/u.db"),
        ])
        .unwrap();
        assert_eq!(
            one.usage_sink,
            UsageSinkConfig::Sqlite {
                path: PathBuf::from("/tmp/u.db")
            }
        );

        let two = cfg(&[
            ("GATEWAY_TOKEN", TOKEN),
            ("DEEPSEEK_API_KEY", KEY),
            ("GATEWAY_USAGE_SINK", "both"),
            ("GATEWAY_USAGE_SQLITE_PATH", "/tmp/u.db"),
        ])
        .unwrap();
        assert_eq!(
            two.usage_sink,
            UsageSinkConfig::Both {
                path: PathBuf::from("/tmp/u.db")
            }
        );
    }

    #[test]
    fn usage_sink_rejects_unknown_value() {
        let err = cfg(&[
            ("GATEWAY_TOKEN", TOKEN),
            ("DEEPSEEK_API_KEY", KEY),
            ("GATEWAY_USAGE_SINK", "kafka"),
        ])
        .unwrap_err();
        assert_eq!(err, ConfigError::InvalidChoice("GATEWAY_USAGE_SINK"));
    }

    #[test]
    fn usage_queue_capacity_defaults_to_1024() {
        assert_eq!(cfg(VALID).unwrap().usage_queue_capacity, 1024);
    }
    #[test]
    fn usage_queue_capacity_accepts_valid_value() {
        let c = cfg(&with_valid(&[("GATEWAY_USAGE_QUEUE_CAPACITY", "16")])).unwrap();
        assert_eq!(c.usage_queue_capacity, 16);
        let max = cfg(&with_valid(&[("GATEWAY_USAGE_QUEUE_CAPACITY", "65536")])).unwrap();
        assert_eq!(max.usage_queue_capacity, 65536);
    }
    #[test]
    fn usage_queue_capacity_rejects_invalid_values() {
        for bad in ["abc", "0", "-1", "65537", "1.5", ""] {
            let err = cfg(&with_valid(&[("GATEWAY_USAGE_QUEUE_CAPACITY", bad)])).unwrap_err();
            assert_eq!(
                err,
                ConfigError::InvalidNumber("GATEWAY_USAGE_QUEUE_CAPACITY"),
                "{bad}"
            );
        }
        // 回显检查用一个绝不会出现在文案里的值（文案本身含「greater than 0」，不能拿 0 来查）。
        let err = cfg(&with_valid(&[(
            "GATEWAY_USAGE_QUEUE_CAPACITY",
            "not-a-number-xyz",
        )]))
        .unwrap_err();
        assert!(!err.to_string().contains("not-a-number-xyz"));
    }

    // ─── 主题2：自有头剥离 ───
    #[test]
    fn debug_and_display_never_expose_secrets() {
        let cfg = cfg(VALID).unwrap();
        let dbg = format!("{cfg:?}");
        assert!(dbg.contains("SecretString(<redacted>)"), "{dbg}");
        assert!(!dbg.contains(TOKEN), "{dbg}");
        assert!(!dbg.contains(KEY), "{dbg}");
        assert_eq!(cfg.gateway_token.to_string(), "<redacted>");
    }
    #[test]
    fn endpoint_is_concatenated_not_joined() {
        let from_default = cfg(VALID).unwrap();
        assert_eq!(
            from_default.upstream_endpoint,
            "https://api.deepseek.com/anthropic/v1/messages"
        );
        assert!(from_default
            .upstream_endpoint
            .ends_with("/anthropic/v1/messages"));

        let trailing = cfg(&with_valid(&[(
            "GATEWAY_UPSTREAM_BASE_URL",
            "https://api.deepseek.com/anthropic/",
        )]))
        .unwrap();
        assert_eq!(trailing.upstream_endpoint, from_default.upstream_endpoint);
    }
    #[test]
    fn defaults_apply_when_unset() {
        let cfg = cfg(VALID).unwrap();
        assert_eq!(cfg.listen_addr.to_string(), "127.0.0.1:8080");
        assert_eq!(
            cfg.upstream_base_url.as_str(),
            "https://api.deepseek.com/anthropic"
        );
    }
    #[test]
    fn missing_token_is_reported_first() {
        let err = cfg(&[("DEEPSEEK_API_KEY", KEY)]).unwrap_err();
        assert_eq!(err, ConfigError::Missing("GATEWAY_TOKEN"));
    }
    #[test]
    fn empty_is_reported_before_equality() {
        let both = cfg(&[("GATEWAY_TOKEN", ""), ("DEEPSEEK_API_KEY", "")]).unwrap_err();
        assert_eq!(both, ConfigError::Empty("GATEWAY_TOKEN"));
        let key = cfg(&[("GATEWAY_TOKEN", "abc"), ("DEEPSEEK_API_KEY", "")]).unwrap_err();
        assert_eq!(key, ConfigError::Empty("DEEPSEEK_API_KEY"));
    }

    // ─── 管理面独立令牌 ───
    #[test]
    fn admin_token_defaults_to_unset() {
        let c = cfg(VALID).unwrap();
        assert!(c.admin_token.is_none());
    }
    #[test]
    fn admin_token_must_differ_from_gateway_token_and_not_be_blank() {
        let ok = cfg(&with_valid(&[("GATEWAY_ADMIN_TOKEN", "admin-secret")])).unwrap();
        assert!(ok.admin_token.is_some());

        // 与客户端令牌同值 → 拒绝（客户端持有人将同时打开管理只读面）。
        let same = cfg(&[
            ("GATEWAY_TOKEN", TOKEN),
            ("DEEPSEEK_API_KEY", KEY),
            ("GATEWAY_ADMIN_TOKEN", TOKEN),
        ])
        .unwrap_err();
        assert_eq!(same, ConfigError::AdminTokensEqual);
        let msg = same.to_string();
        assert!(
            msg.contains("GATEWAY_ADMIN_TOKEN") && msg.contains("GATEWAY_TOKEN"),
            "{msg}"
        );

        // 空白（含空串）→ Empty：设了一个用不了的令牌，宁可启动报错。
        for blank in ["", "   "] {
            let err = cfg(&with_valid(&[("GATEWAY_ADMIN_TOKEN", blank)])).unwrap_err();
            assert_eq!(err, ConfigError::Empty("GATEWAY_ADMIN_TOKEN"), "{blank}");
        }
    }
    #[test]
    fn equal_tokens_are_rejected_without_leaking() {
        let err = cfg(&[("GATEWAY_TOKEN", KEY), ("DEEPSEEK_API_KEY", KEY)]).unwrap_err();
        assert_eq!(err, ConfigError::TokensEqual);
        let msg = err.to_string();
        assert!(
            msg.contains("GATEWAY_TOKEN") && msg.contains("DEEPSEEK_API_KEY"),
            "{msg}"
        );
        assert!(!msg.contains(KEY), "{msg}");
    }
    #[test]
    fn invalid_addr_is_rejected_by_name_only() {
        let err = cfg(&with_valid(&[("GATEWAY_LISTEN_ADDR", "not-an-addr")])).unwrap_err();
        assert_eq!(err, ConfigError::InvalidAddr("GATEWAY_LISTEN_ADDR"));
        assert!(!err.to_string().contains("not-an-addr"), "{err}");
    }
    #[test]
    fn non_https_upstream_requires_loopback_opt_in() {
        const HTTP: (&str, &str) = ("GATEWAY_UPSTREAM_BASE_URL", "http://127.0.0.1:1234");
        let name = "GATEWAY_UPSTREAM_BASE_URL";

        // 默认拒绝 http（C-004）
        assert_eq!(
            cfg(&with_valid(&[HTTP])).unwrap_err(),
            ConfigError::InvalidUrl(name)
        );
        // 非 loopback 监听 + 开关=1 → 仍拒绝
        let e = cfg(&with_valid(&[
            ("GATEWAY_LISTEN_ADDR", "0.0.0.0:8080"),
            ("GATEWAY_UPSTREAM_ALLOW_HTTP", "1"),
            HTTP,
        ]))
        .unwrap_err();
        assert_eq!(e, ConfigError::InvalidUrl(name));
        // loopback 监听但未开开关 → 仍拒绝
        let e = cfg(&with_valid(&[
            ("GATEWAY_LISTEN_ADDR", "127.0.0.1:9090"),
            HTTP,
        ]))
        .unwrap_err();
        assert_eq!(e, ConfigError::InvalidUrl(name));
        // loopback + 开关=1 → 放行
        let ok = cfg(&with_valid(&[("GATEWAY_UPSTREAM_ALLOW_HTTP", "1"), HTTP])).unwrap();
        assert_eq!(ok.upstream_endpoint, "http://127.0.0.1:1234/v1/messages");
        // 其它 scheme 或缺 host → 拒绝
        for bad in [
            "https://",
            "ftp://api.deepseek.com/anthropic",
            "api.deepseek.com/anthropic",
        ] {
            assert_eq!(
                cfg(&with_valid(&[("GATEWAY_UPSTREAM_BASE_URL", bad)])).unwrap_err(),
                ConfigError::InvalidUrl(name),
                "{bad}"
            );
        }
    }
    #[test]
    fn every_error_display_omits_values() {
        let probe = "sk-leak-probe-0123456789";
        let cases: Vec<Vec<(&'static str, &str)>> = vec![
            vec![("GATEWAY_TOKEN", probe), ("DEEPSEEK_API_KEY", "")],
            vec![("GATEWAY_TOKEN", probe), ("DEEPSEEK_API_KEY", probe)],
            vec![
                ("GATEWAY_TOKEN", probe),
                ("DEEPSEEK_API_KEY", "other"),
                ("GATEWAY_LISTEN_ADDR", probe),
            ],
            vec![
                ("GATEWAY_TOKEN", probe),
                ("DEEPSEEK_API_KEY", "other"),
                ("GATEWAY_UPSTREAM_BASE_URL", probe),
            ],
        ];
        for pairs in cases {
            let err = cfg(&pairs).unwrap_err();
            assert!(!err.to_string().contains(probe), "{err}");
            assert!(!format!("{err:?}").contains(probe), "{err:?}");
        }
    }
    #[test]
    fn edge_policy_passthrough_defaults() {
        let e = EdgePolicy::passthrough_default();
        assert_eq!(e.max_request_body, 64 << 20);
        assert_eq!(e.max_decompressed_body, 50 << 20);
        assert_eq!(e.max_decompression_ratio, 200);
        assert!(e.force_identity_encoding);
        assert!(std::ptr::eq(
            e.strip_request_headers.as_ptr(),
            STRIP_REQUEST.as_ptr()
        ));

        let strip: Vec<&str> = e.strip_request_headers.iter().map(|n| n.as_str()).collect();
        for required in [
            "authorization",
            "x-api-key",
            "host",
            "content-length",
            "accept-encoding",
        ] {
            assert!(
                strip.contains(&required),
                "{required} missing from STRIP_REQUEST"
            );
        }
        let fwd: Vec<&str> = e
            .must_forward_response_headers
            .iter()
            .map(|n| n.as_str())
            .collect();
        for required in [
            "content-type",
            "content-encoding",
            "cache-control",
            "request-id",
            "retry-after",
            "x-should-retry",
        ] {
            assert!(
                fwd.contains(&required),
                "{required} missing from must-forward list"
            );
        }
        // Config 从同一条默认派生，不允许运行时单独改（data-model「派生」）
        assert!(std::ptr::eq(
            cfg(VALID).unwrap().edge.strip_request_headers.as_ptr(),
            STRIP_REQUEST.as_ptr()
        ));
    }
    #[test]
    fn client_profile_defaults_to_no_redirect() {
        assert_eq!(
            ClientProfile::passthrough_default(),
            ClientProfile::NoRedirect
        );
        assert_eq!(
            cfg(VALID).unwrap().client_profile,
            ClientProfile::NoRedirect
        );
    }
    #[test]
    fn upstream_timing_defaults() {
        let t = cfg(VALID).unwrap().upstream;
        assert_eq!(t.connect_timeout, Duration::from_millis(5000));
        assert_eq!(t.headers_timeout, Duration::from_millis(60000));
        assert_eq!(t.max_retries, 1);
    }
    #[test]
    fn upstream_timing_accepts_valid_overrides() {
        let t = cfg(&with_valid(&[
            ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "1500"),
            ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "300"),
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
        ]))
        .unwrap()
        .upstream;
        assert_eq!(t.connect_timeout, Duration::from_millis(1500));
        assert_eq!(t.headers_timeout, Duration::from_millis(300));
        assert_eq!(t.max_retries, 0);
    }
    #[test]
    fn upstream_timing_rejects_invalid_values_by_name_only() {
        for (key, bad) in [
            ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "0"),
            ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "abc"),
            ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "-5"),
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "many"),
        ] {
            let err = cfg(&with_valid(&[(key, bad)])).unwrap_err();
            assert_eq!(err, ConfigError::InvalidNumber(key), "{key}={bad}");
            // 不能直接 contains(bad)：bad="0" 时，合法文案「greater than 0」里也含 0。
            // 检查「值被回显」的形状（`key=value`），这才是泄露。
            assert!(!err.to_string().contains(&format!("={bad}")), "{err}");
        }
    }
    /// 主题1：未声明 `GATEWAY_KEYS_STORE` → 静态 token 模式。
    #[test]
    fn keys_store_is_none_when_unset() {
        assert!(cfg(VALID).unwrap().keys_store.is_none());
    }
    /// `sqlite`：路径只 trim 空白，不校验文件是否存在——那是启动阶段的事。
    #[test]
    fn sqlite_store_reads_path() {
        let c = cfg(&with_valid(&[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", "  /tmp/keys.db  "),
        ]))
        .unwrap();
        let store = c.keys_store.as_ref().expect("应声明 sqlite 存储");
        assert_eq!(store.kind(), "sqlite");
        assert_eq!(
            store.connection().value("GATEWAY_KEYS_SQLITE_PATH"),
            Some("/tmp/keys.db")
        );
    }
    /// `sqlite` 但没给路径 → 配置错误，只报变量名。
    #[test]
    fn sqlite_store_without_path_is_rejected_by_name_only() {
        let err = cfg(&with_valid(&[("GATEWAY_KEYS_STORE", "sqlite")])).unwrap_err();
        assert_eq!(
            err.to_string(),
            "GATEWAY_KEYS_SQLITE_PATH is required but not set"
        );

        for blank in ["", "   "] {
            let err = cfg(&with_valid(&[
                ("GATEWAY_KEYS_STORE", "sqlite"),
                ("GATEWAY_KEYS_SQLITE_PATH", blank),
            ]))
            .unwrap_err();
            assert_eq!(
                err.to_string(),
                "GATEWAY_KEYS_SQLITE_PATH is required to be a non-empty value"
            );
            assert!(!err.to_string().contains(blank) || blank.is_empty());
        }
    }
    /// `redis` 是接缝：配置层接受，选中即由装配点启动失败。
    #[test]
    fn redis_store_is_accepted_as_seam() {
        let c = cfg(&with_valid(&[("GATEWAY_KEYS_STORE", "redis")])).unwrap();
        assert_eq!(
            c.keys_store.as_ref().map(KeysStoreConfig::kind),
            Some("redis")
        );
    }
    /// 未知存储类型 → 配置错误，只报变量名与支持的值，不回显输入。
    #[test]
    fn unknown_store_is_rejected_without_echoing_value() {
        for bad in ["mysql", "SQLITE", ""] {
            let err = cfg(&with_valid(&[("GATEWAY_KEYS_STORE", bad)])).unwrap_err();
            assert_eq!(
                err.to_string(),
                "GATEWAY_KEYS_STORE must be one of: sqlite, redis"
            );
            let msg = err.to_string();
            assert!(msg.contains("GATEWAY_KEYS_STORE"), "{msg}");
            assert!(msg.contains("sqlite") && msg.contains("redis"), "{msg}");
            assert!(!msg.contains("mysql") && !msg.contains("SQLITE"), "{msg}");
        }
    }
    /// `Debug` 只暴露存储类型，不暴露库路径。
    #[test]
    fn debug_does_not_expose_store_path() {
        let c = cfg(&with_valid(&[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", "/secret-dir/keys.db"),
        ]))
        .unwrap();
        let dbg = format!("{c:?}");
        assert!(dbg.contains("sqlite"), "{dbg}");
        assert!(!dbg.contains("/secret-dir/keys.db"), "{dbg}");
    }
    // ─── Playground：CORS 来源白名单 ───

    #[test]
    fn cors_origins_default_off_when_unset_or_blank() {
        assert!(cfg(VALID).unwrap().cors_origins.is_empty());
        let blank = cfg(&with_valid(&[("GATEWAY_CORS_ORIGINS", "  ")])).unwrap();
        assert!(blank.cors_origins.is_empty());
    }

    #[test]
    fn cors_origins_parses_normalized_deduped_list() {
        let c = cfg(&with_valid(&[(
            "GATEWAY_CORS_ORIGINS",
            " http://127.0.0.1:8788/ , https://admin.example.com ,http://127.0.0.1:8788 ",
        )]))
        .unwrap();
        assert_eq!(
            c.cors_origins,
            vec!["http://127.0.0.1:8788", "https://admin.example.com"]
        );
    }

    #[test]
    fn cors_origins_rejects_bad_origins_by_name_only() {
        for bad in [
            "not-a-url",
            "ftp://example.com",
            "http://example.com/path",
            "http://example.com?q=1",
            "http://user:pass@example.com",
            "http://example.com,",
        ] {
            let err = cfg(&with_valid(&[("GATEWAY_CORS_ORIGINS", bad)])).unwrap_err();
            assert_eq!(
                err,
                ConfigError::InvalidOrigin("GATEWAY_CORS_ORIGINS"),
                "{bad}"
            );
            let msg = err.to_string();
            assert!(msg.contains("GATEWAY_CORS_ORIGINS"), "{msg}");
            assert!(!msg.contains(bad), "{msg}");
        }
    }
}

#[cfg(test)]
mod env_items_tests {
    use super::*;
    use std::path::Path;

    /// 测试编译内的聚合清单：共享项 + 全部描述符（含仅测试编译的替身描述符），
    /// 与源码扫描口径一致；生产 `/admin/config` 只聚合生产注册表。
    fn test_items() -> Vec<EnvItem> {
        let registry = crate::identity::adapter::StoreConfigRegistry::with_standin();
        env_items_for(&registry)
    }

    /// 源码里出现、但不在清单聚合源里的名字。每条都要写明理由，不许悄悄加。
    const NOT_RUNTIME_CONFIG: [(&str, &str); 4] = [
        (
            "GATEWAY_BUILD_COMMIT",
            "编译期变量（build.rs 嵌进二进制），进程启动后不再读",
        ),
        (
            "GATEWAY_KEYS_DB",
            "单测里的反例：断言报错文案不提这个不存在的变量名",
        ),
        ("DEEPSEEK_API_KEY_2", "单测里 credential_ref 的示例值"),
        (
            "GATEWAY_CIRCUIT_",
            "文档里的前缀写法（GATEWAY_CIRCUIT_*），不是完整变量名",
        ),
    ];

    /// 像一个完整的变量名。光秃秃的前缀（文档里的 GATEWAY_CIRCUIT_* 这种写法）不算。
    fn looks_like_env_name(token: &str) -> bool {
        let is_full_name = |prefix: &str| token.starts_with(prefix) && token.len() > prefix.len();
        is_full_name("GATEWAY_") || is_full_name("DEEPSEEK_API_KEY") || token == "RUST_LOG"
    }

    /// `src/` 下全部 Rust 源码，合成一段文本（注释、字符串、代码都算）。
    fn source_text(dir: &Path, out: &mut String) {
        let Ok(entries) = std::fs::read_dir(dir) else {
            return;
        };
        for entry in entries.flatten() {
            let path = entry.path();
            if path.is_dir() {
                source_text(&path, out);
            } else if path.extension().is_some_and(|ext| ext == "rs") {
                if let Ok(text) = std::fs::read_to_string(&path) {
                    out.push_str(&text);
                    out.push('\n');
                }
            }
        }
    }

    /// 一个不漏：源码里任何地方提到的环境变量名，要么在聚合清单里，要么在排除表里写明原因。
    #[test]
    fn every_env_name_in_source_is_declared_or_explained() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("src");
        let mut source = String::new();
        source_text(&root, &mut source);
        assert!(source.len() > 10_000, "源码没读进来: {} 字节", source.len());
        let items = test_items();

        for token in source.split(|c: char| !(c.is_ascii_alphanumeric() || c == '_')) {
            if token.len() < 4 || !looks_like_env_name(token) {
                continue;
            }
            let declared = items.iter().any(|item| item.name == token);
            let explained = NOT_RUNTIME_CONFIG.iter().any(|(name, _)| *name == token);
            assert!(
                declared || explained,
                "源码里出现了没登记的环境变量名 {token}：加进清单聚合源，或在排除表里写明原因"
            );
        }
    }

    /// 一个不多：清单里的每一项，源码里都得真的在读。
    #[test]
    fn every_declared_item_is_actually_read_somewhere() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("src");
        let mut source = String::new();
        source_text(&root, &mut source);
        for item in test_items() {
            assert!(
                source.contains(item.name),
                "{} 在清单里，但源码里没有任何地方读它",
                item.name
            );
        }
    }

    #[test]
    fn items_are_sorted_unique_and_well_formed() {
        let items = test_items();
        let names: Vec<&str> = items.iter().map(|item| item.name).collect();
        let mut sorted = names.clone();
        sorted.sort_unstable();
        assert_eq!(names, sorted, "按名字排序，界面上顺序稳定");
        sorted.dedup();
        assert_eq!(sorted.len(), names.len(), "名字不能重复");
        assert!(
            names.len() >= 20,
            "21 个运行配置项，少了就是漏了: {}",
            names.len()
        );
        for item in &items {
            assert!(
                item.name
                    .chars()
                    .all(|c| c.is_ascii_uppercase() || c.is_ascii_digit() || c == '_'),
                "{} 不像环境变量名",
                item.name
            );
            assert!(!item.description.trim().is_empty(), "{} 缺说明", item.name);
        }
        for name in ["GATEWAY_TOKEN", "DEEPSEEK_API_KEY"] {
            let item = items.iter().find(|item| item.name == name).expect("必需项");
            assert!(item.required && item.secret, "{name} 是必需的密钥");
        }
    }

    /// 「已配置」= 设置了且不是空白；空白和没设置一视同仁。
    #[test]
    fn configured_means_set_and_not_blank() {
        assert!(!is_configured(None));
        assert!(!is_configured(Some("".into())));
        assert!(!is_configured(Some("   ".into())));
        assert!(is_configured(Some("x".into())));
    }
}

#[cfg(test)]
mod keys_store_286_tests;
