//! 测试编译内替身存储描述符（#286）：仅 `cfg(test)` 存在，经 `identity/mod.rs` 末尾接线。
//!
//! 它证明新增存储只需适配器描述符 + 测试注册接线：类型 id、连接项元数据、连接校验与构建
//! 都归这里，共享配置不改。不进入生产注册表、生产可取值列表、生产二进制与生产 `/admin/config`。

use std::env;
use std::sync::Arc;

use super::{
    OpenedStore, StartupFuture, StoreAdapter, StoreConfigDescriptor, StoreConfigError,
    StoreSelection,
};
use crate::config::{EnvItem, KeysStoreConnection};
use crate::identity::{ResolveFuture, VirtualKeyResolver};

const ITEM_NAME: &str = "GATEWAY_KEYS_STANDIN_ENDPOINT";

const STANDIN_ENDPOINT_ITEM: EnvItem = EnvItem {
    name: ITEM_NAME,
    description: "测试编译替身存储连接地址（memory:// 前缀）",
    required: false,
    secret: false,
};

static STANDIN_ENDPOINT_ITEMS: [EnvItem; 1] = [STANDIN_ENDPOINT_ITEM];

/// 替身存储的配置描述符：连接项元数据与 SQLite 连接项同构，选中时必填且须 `memory://` 前缀。
pub(super) struct StandinConfigDescriptor;

impl StoreConfigDescriptor for StandinConfigDescriptor {
    fn id(&self) -> &'static str {
        "standin"
    }

    fn connection_items(&self) -> &'static [EnvItem] {
        &STANDIN_ENDPOINT_ITEMS
    }

    fn parse_connection(
        &self,
        get: &dyn Fn(&'static str) -> Result<String, env::VarError>,
    ) -> Result<KeysStoreConnection, StoreConfigError> {
        let raw = match get(ITEM_NAME) {
            Ok(value) => value,
            Err(env::VarError::NotPresent) => {
                return Err(StoreConfigError::new(format!(
                    "{ITEM_NAME} is required but not set"
                )))
            }
            Err(env::VarError::NotUnicode(_)) => {
                return Err(StoreConfigError::new(format!(
                    "{ITEM_NAME} is required to be a non-empty value"
                )))
            }
        };
        let value = raw.trim();
        if value.is_empty() {
            return Err(StoreConfigError::new(format!(
                "{ITEM_NAME} is required to be a non-empty value"
            )));
        }
        if !value.starts_with("memory://") {
            return Err(StoreConfigError::new(format!(
                "{ITEM_NAME} must be a memory:// endpoint"
            )));
        }
        Ok(KeysStoreConnection::new(vec![(
            ITEM_NAME,
            value.to_string(),
        )]))
    }

    fn selection(&self, connection: &KeysStoreConnection) -> StoreSelection {
        let endpoint = connection
            .value(ITEM_NAME)
            .expect("standin connection carries its validated endpoint");
        StoreSelection::Adapter(Arc::new(StandinStoreAdapter {
            _endpoint: endpoint.to_string(),
        }))
    }
}

/// 内存替身存储适配器：不提供能力快照与结构报告（非当前存储按未配置口径）。
struct StandinStoreAdapter {
    _endpoint: String,
}

impl StoreAdapter for StandinStoreAdapter {
    fn open(&self) -> StartupFuture<'_> {
        Box::pin(async move {
            Ok(OpenedStore {
                resolver: Arc::new(StandinResolver),
                capabilities: None,
                schema: None,
            })
        })
    }
}

/// 替身存储解析器：内存里没有密钥，一律返回未命中（失败关闭）。
struct StandinResolver;

impl VirtualKeyResolver for StandinResolver {
    fn resolve<'a>(&'a self, _presented: &'a [u8]) -> ResolveFuture<'a> {
        Box::pin(async move { Ok(None) })
    }
}
