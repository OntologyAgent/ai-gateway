//! 主题1 存储适配器生命周期接缝：只读存储的打开与启动校验经这里统一接入。
//!
//! 只认中性接口：适配器产出解析器、可选启动能力快照、可选结构报告来源，失败时产出
//! 三档中性类别、结构名与安全文案；装配点按配置选择适配器并把结果交给入口。
//! 入口、语义层与管理面不依赖任何具体存储引擎或其结构类型。
//!
//! 文件名用 `store_adapter.rs` 沿用 #284 门禁对 `identity/store*.rs` 的适配器归类，
//! 模块由 `identity/mod.rs` 以 `#[path]` 声明为 `identity::adapter`。

use std::future::Future;
use std::pin::Pin;
use std::sync::Arc;

use super::store_sqlite::SqliteStoreAdapter;
use super::VirtualKeyResolver;
use crate::config::KeysStoreConfig;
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
        match config {
            None => Self::Unconfigured,
            Some(KeysStoreConfig::Sqlite { path }) => {
                Self::Adapter(Arc::new(SqliteStoreAdapter::new(path.clone())))
            }
            Some(KeysStoreConfig::Redis) => Self::Redis,
        }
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
