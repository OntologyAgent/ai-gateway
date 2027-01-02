//! 主题1 存储适配器生命周期接缝：只读存储的打开与启动校验经这里统一接入。
//!
//! 只认中性接口：适配器产出解析器、可选启动能力快照、可选结构报告来源，失败时产出
//! 三档中性类别、结构名与安全文案；装配点按配置选择适配器并把结果交给入口。
//! 入口、语义层与管理面不依赖任何具体存储引擎或其结构类型。
//!
//! 配置描述符与注册表也在同一接缝：每个适配器自描述存储类型 id、连接配置项元数据与连接校验；
//! 共享配置只选择存储类型并透传不透明连接信息，不假设任何存储的连接形状。
//!
//! 文件名用 `store_adapter.rs` 沿用 #284 门禁对 `identity/store*.rs` 的适配器归类，
//! 模块由 `identity/mod.rs` 以 `#[path]` 声明为 `identity::adapter`。

use std::env;
use std::fmt;
use std::future::Future;
use std::pin::Pin;
use std::sync::Arc;

use super::store_sqlite::SqliteConfigDescriptor;
use super::VirtualKeyResolver;
use crate::config::{EnvItem, KeysStoreConfig, KeysStoreConnection};
use crate::schema::{CapabilitySnapshot, SchemaSource};

/// 启动失败三档类别（与 #309 三类一致，不新增第四类）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StartupFailureKind {
    /// 打不开。
    Open,
    /// 读不出来。
    Unreadable,
    /// 结构不对。
    Schema,
}

/// 适配器产出的中性启动失败：类别、结构名与安全文案。
///
/// 安全文案只含该适配器自己的配置项名与静态结构名；`Display` 原样输出，
/// 入口只打印，不重新解释或改写。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StartupFailure {
    pub kind: StartupFailureKind,
    /// 缺表时为表名，缺列时为 `{table}.{column}`；打不开与读不出来为空。
    pub structure: Option<String>,
    pub message: String,
}

impl std::fmt::Display for StartupFailure {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.message)
    }
}

/// 存储配置错误：安全文案只含配置项名、支持取值或原因，不含任何实际值。
#[derive(Clone, PartialEq, Eq)]
pub struct StoreConfigError {
    message: String,
}

impl StoreConfigError {
    pub(crate) fn new(message: impl Into<String>) -> Self {
        Self {
            message: message.into(),
        }
    }
}

impl fmt::Debug for StoreConfigError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_tuple("StoreConfigError")
            .field(&self.message)
            .finish()
    }
}

impl fmt::Display for StoreConfigError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.message)
    }
}

/// 存储配置描述符：适配器自描述存储类型 id、连接项元数据、连接项读取与校验，并构建选择。
///
/// 无 I/O：只读环境变量、trim 与校验；打开与探测在 `StoreAdapter::open`。
pub trait StoreConfigDescriptor: Send + Sync {
    /// 存储类型 id（`GATEWAY_KEYS_STORE` 的精确取值）。
    fn id(&self) -> &'static str;
    /// 该类型声明的连接配置项元数据（进入 `/admin/config` 聚合清单）。
    fn connection_items(&self) -> &'static [EnvItem];
    /// 读取并校验自己连接项，返回该适配器可用的不透明连接信息或安全失败文案。
    fn parse_connection(
        &self,
        get: &dyn Fn(&'static str) -> Result<String, env::VarError>,
    ) -> Result<KeysStoreConnection, StoreConfigError>;
    /// 按已校验的连接信息构建装配选择（未实现存储返回接缝变体）。
    fn selection(&self, connection: &KeysStoreConnection) -> StoreSelection;
}

/// 存储配置注册表：存储类型选择、连接校验、清单聚合与装配选择的唯一来源。
pub struct StoreConfigRegistry {
    descriptors: Vec<Box<dyn StoreConfigDescriptor>>,
}

impl StoreConfigRegistry {
    /// 生产注册表：只含 `sqlite` 与 `redis`。
    pub fn production() -> Self {
        Self {
            descriptors: vec![
                Box::new(SqliteConfigDescriptor),
                Box::new(RedisConfigDescriptor),
            ],
        }
    }

    /// 生产注册表支持取值列表（按注册顺序），用于生成非法取值文案。
    fn supported_ids(&self) -> String {
        self.descriptors
            .iter()
            .map(|descriptor| descriptor.id())
            .collect::<Vec<_>>()
            .join(", ")
    }

    fn invalid_choice(&self) -> StoreConfigError {
        StoreConfigError::new(format!(
            "GATEWAY_KEYS_STORE must be one of: {}",
            self.supported_ids()
        ))
    }

    /// 读取 `GATEWAY_KEYS_STORE` 并按注册表选择存储类型，交由对应描述符校验连接项。
    ///
    /// 未设置 → `Ok(None)`（未声明，静态令牌模式）；显式空/空白/未知值 → 安全文案失败。
    pub fn resolve_keys_store(
        &self,
        get: &dyn Fn(&'static str) -> Result<String, env::VarError>,
    ) -> Result<Option<KeysStoreConfig>, StoreConfigError> {
        let raw = match get("GATEWAY_KEYS_STORE") {
            Ok(value) => value,
            Err(env::VarError::NotPresent) => return Ok(None),
            Err(env::VarError::NotUnicode(_)) => return Err(self.invalid_choice()),
        };
        let kind = raw.trim();
        let Some(descriptor) = self
            .descriptors
            .iter()
            .find(|descriptor| descriptor.id() == kind)
        else {
            return Err(self.invalid_choice());
        };
        let connection = descriptor.parse_connection(get)?;
        Ok(Some(KeysStoreConfig::new(descriptor.id(), connection)))
    }

    /// 按中性配置构建装配选择：未声明 → 未配置；已声明 → 对应描述符构建适配器或接缝。
    pub fn selection(&self, config: Option<&KeysStoreConfig>) -> StoreSelection {
        let Some(config) = config else {
            return StoreSelection::Unconfigured;
        };
        match self
            .descriptors
            .iter()
            .find(|descriptor| descriptor.id() == config.kind())
        {
            Some(descriptor) => descriptor.selection(config.connection()),
            None => StoreSelection::Unconfigured,
        }
    }

    /// 注册表内全部描述符声明的连接项（供配置清单聚合与防漂移测试使用）。
    pub fn connection_items(&self) -> Vec<EnvItem> {
        self.descriptors
            .iter()
            .flat_map(|descriptor| descriptor.connection_items().iter().copied())
            .collect()
    }
}

/// 未实现存储 `redis` 的配置描述符：只声明类型 id 与空连接项，不读任何连接项。
struct RedisConfigDescriptor;

impl StoreConfigDescriptor for RedisConfigDescriptor {
    fn id(&self) -> &'static str {
        "redis"
    }

    fn connection_items(&self) -> &'static [EnvItem] {
        &[]
    }

    fn parse_connection(
        &self,
        _get: &dyn Fn(&'static str) -> Result<String, env::VarError>,
    ) -> Result<KeysStoreConnection, StoreConfigError> {
        Ok(KeysStoreConnection::new(Vec::new()))
    }

    fn selection(&self, _connection: &KeysStoreConnection) -> StoreSelection {
        StoreSelection::Redis
    }
}

/// 适配器打开与启动校验的异步结果；用 boxed future，不引入 `async-trait`。
pub type StartupFuture<'a> =
    Pin<Box<dyn Future<Output = Result<OpenedStore, StartupFailure>> + Send + 'a>>;

/// 只读存储适配器：打开存储并完成启动校验。
pub trait StoreAdapter: Send + Sync {
    fn open(&self) -> StartupFuture<'_>;
}

/// 装配点拿到的已打开存储：解析器 + 可选启动能力快照 + 可选结构报告来源。
pub struct OpenedStore {
    pub resolver: Arc<dyn VirtualKeyResolver>,
    pub capabilities: Option<CapabilitySnapshot>,
    pub schema: Option<Arc<dyn SchemaSource>>,
}

/// 存储选择：装配的唯一接线处。
pub enum StoreSelection {
    /// 未声明存储：静态令牌模式。
    Unconfigured,
    /// 已选定的适配器（生产由配置生成；测试只在选择处注入替身）。
    Adapter(Arc<dyn StoreAdapter>),
    /// 尚未实现的存储类型接缝。
    Redis,
}

impl StoreSelection {
    pub fn from_config(config: Option<&KeysStoreConfig>) -> Self {
        StoreConfigRegistry::production().selection(config)
    }
}

/// 装配打开失败：适配器的中性启动失败，或未实现存储的接缝文案。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum OpenError {
    Startup(StartupFailure),
    NotImplemented(&'static str),
}

impl std::fmt::Display for OpenError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Startup(failure) => f.write_str(&failure.message),
            Self::NotImplemented(message) => f.write_str(message),
        }
    }
}

/// 唯一装配接线：按选择打开存储；未声明返回 `None`；未实现存储保留既有接缝文案。
pub async fn open_store(selection: StoreSelection) -> Result<Option<OpenedStore>, OpenError> {
    match selection {
        StoreSelection::Unconfigured => Ok(None),
        StoreSelection::Adapter(adapter) => {
            adapter.open().await.map(Some).map_err(OpenError::Startup)
        }
        StoreSelection::Redis => Err(OpenError::NotImplemented(
            "GATEWAY_KEYS_STORE=redis is not implemented in this version",
        )),
    }
}

#[cfg(test)]
impl StoreConfigRegistry {
    /// 测试编译注册表：生产注册表 + 仅测试编译的替身存储描述符。
    pub fn with_standin() -> Self {
        let mut registry = Self::production();
        registry
            .descriptors
            .push(Box::new(store_standin::StandinConfigDescriptor));
        registry
    }
}

#[cfg(test)]
#[path = "store_standin_286_tests.rs"]
mod store_standin;
