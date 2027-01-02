//! 议题 #286 共享配置中性化单元测试（测试编译内，经 `config.rs` 末尾一行接线）：
//!
//! ```ignore
//! #[cfg(test)]
//! mod keys_store_286_tests;
//! ```
//!
//! 本文件只测 `Config::try_from_lookup` 对存储配置的对外可观察行为，不依赖内部函数命名：
//! - `KeysStoreConfig` 的 `Debug` 只输出存储类型名，不得暴露路径/连接值（设计 §2）；
//! - SQLite 连接项缺项/空白文案逐字不变，且不读旧名或他类型连接项（设计 §3）；
//! - 生产配置解析器（测试编译下也按生产注册表）不把测试替身 `standin` 当作可取值，
//!   支持取值列表仍为 `sqlite, redis`，不回显输入、不泄露连接项值（设计 §2/§3、C-2）；
//! - 旧名/仅路径未设类型仍是未声明（设计 §3、C-4）。
//!
//! 所有值均为明显测试哨兵（`agw286-*`），不读本机库/口令。

use std::collections::HashMap;
use std::env;

use super::{Config, ConfigError};

const TOKEN: &str = "agw286-config-token-sentinel";
const KEY: &str = "agw286-config-upstream-key-sentinel";
const VALID: &[(&'static str, &str)] = &[("GATEWAY_TOKEN", TOKEN), ("DEEPSEEK_API_KEY", KEY)];

const INVALID_CHOICE: &str = "GATEWAY_KEYS_STORE must be one of: sqlite, redis";
const MISSING_SQLITE_PATH: &str = "GATEWAY_KEYS_SQLITE_PATH is required but not set";
const EMPTY_SQLITE_PATH: &str = "GATEWAY_KEYS_SQLITE_PATH is required to be a non-empty value";

fn cfg<'a>(pairs: &[(&'static str, &'a str)]) -> Result<Config, ConfigError> {
    let map: HashMap<&'static str, String> =
        pairs.iter().map(|(k, v)| (*k, (*v).to_string())).collect();
    let get = move |key: &'static str| map.get(key).cloned().ok_or(env::VarError::NotPresent);
    Config::try_from_lookup(&get)
}

fn with_valid<'a>(extra: &[(&'static str, &'a str)]) -> Vec<(&'static str, &'a str)> {
    let mut v: Vec<(&'static str, &'a str)> = VALID.iter().map(|(k, value)| (*k, *value)).collect();
    v.extend_from_slice(extra);
    v
}

fn err_msg<'a>(pairs: &[(&'static str, &'a str)]) -> String {
    match cfg(pairs) {
        Ok(_) => panic!("配置应被拒绝：{pairs:?}"),
        Err(err) => err.to_string(),
    }
}

/// `KeysStoreConfig` 的 `Debug` 只输出类型名，不暴露路径或连接值；整份 Config 同样不暴露。
#[test]
fn debug_hides_connection_values() {
    let path_sentinel = "/secret-agw286-dir/keys.db";
    let c = cfg(&with_valid(&[
        ("GATEWAY_KEYS_STORE", "sqlite"),
        ("GATEWAY_KEYS_SQLITE_PATH", path_sentinel),
    ]))
    .expect("合法 sqlite 配置应通过");
    let store = c.keys_store.as_ref().expect("应声明存储配置");
    let dbg = format!("{store:?}");
    assert!(dbg.contains("sqlite"), "Debug 应包含存储类型名：{dbg}");
    assert!(
        !dbg.contains(path_sentinel) && !dbg.contains("/secret-agw286-dir"),
        "KeysStoreConfig 的 Debug 不得暴露路径或连接值：{dbg}"
    );
    let config_dbg = format!("{c:?}");
    assert!(config_dbg.contains("sqlite"), "{config_dbg}");
    assert!(
        !config_dbg.contains(path_sentinel),
        "Config 的 Debug 不得暴露存储连接值：{config_dbg}"
    );

    let redis_dbg = format!(
        "{:?}",
        cfg(&with_valid(&[("GATEWAY_KEYS_STORE", "redis")]))
            .expect("redis 配置层接受为未实现接缝")
            .keys_store
            .expect("redis 配置")
    );
    assert!(redis_dbg.contains("redis"), "{redis_dbg}");
}

/// SQLite 连接项缺项/空白文案逐字不变；不读旧名与他类型连接项，不回显任何值。
#[test]
fn production_config_sqlite_validation_messages_exact() {
    let legacy_path = "/tmp/agw286-legacy-sentinel/legacy.db";
    let endpoint = "memory://agw286-standin-endpoint-sentinel";
    let forbidden = [
        legacy_path,
        "agw286-legacy-sentinel",
        endpoint,
        "agw286-standin-endpoint-sentinel",
    ];
    let base = [
        ("GATEWAY_KEYS_DB", legacy_path),
        ("GATEWAY_KEYS_STANDIN_ENDPOINT", endpoint),
    ];

    let mut pairs = with_valid(&base);
    pairs.push(("GATEWAY_KEYS_STORE", "sqlite"));
    let msg = err_msg(&pairs);
    assert_eq!(msg, MISSING_SQLITE_PATH, "缺路径文案必须逐字一致");
    for value in forbidden {
        assert!(!msg.contains(value), "缺路径错误不得回显 `{value}`：{msg}");
    }

    for blank in ["", "   ", "\t", " \t "] {
        let mut pairs = with_valid(&base);
        pairs.push(("GATEWAY_KEYS_STORE", "sqlite"));
        pairs.push(("GATEWAY_KEYS_SQLITE_PATH", blank));
        let msg = err_msg(&pairs);
        assert_eq!(msg, EMPTY_SQLITE_PATH, "空白路径文案必须逐字一致");
        for value in forbidden {
            assert!(
                !msg.contains(value),
                "空白路径错误不得回显 `{value}`：{msg}"
            );
        }
    }

    // 合法路径只 trim 空白，不校验文件存在；路径与他类型连接项同时存在时只取自己的项。
    let valid_path = "  /tmp/agw286-valid-sentinel/keys.db  ";
    let mut pairs = with_valid(&base);
    pairs.push(("GATEWAY_KEYS_STORE", " sqlite "));
    pairs.push(("GATEWAY_KEYS_SQLITE_PATH", valid_path));
    let c = cfg(&pairs).expect("合法 sqlite 配置应通过");
    let dbg = format!("{:?}", c.keys_store.as_ref().expect("sqlite 配置"));
    assert!(dbg.contains("sqlite"), "{dbg}");
    assert!(!dbg.contains("agw286-valid-sentinel"), "{dbg}");
    assert!(!dbg.contains(endpoint), "{dbg}");
}

/// 生产配置解析器不把 `standin` 当作可取值：逐字旧文案、支持值仍为 `sqlite, redis`、不回显输入与值。
#[test]
fn production_config_choice_list_unchanged_and_rejects_standin_without_echo() {
    let path_marker = "agw286-choice-path-sentinel";
    let path_text = format!("/tmp/{path_marker}/keys.db");
    let endpoint_marker = "agw286-choice-endpoint-sentinel";
    let endpoint = format!("memory://{endpoint_marker}");
    let bad_marker = "agw286-unknown-store-sentinel";

    let bad_values: Vec<&str> = vec![
        "",
        "   ",
        "\t",
        "mysql",
        "MySQL",
        "SQLITE",
        "standin",
        " standin ",
        bad_marker,
    ];
    for bad in bad_values {
        let pairs = with_valid(&[
            ("GATEWAY_KEYS_STORE", bad),
            ("GATEWAY_KEYS_SQLITE_PATH", path_text.as_str()),
            ("GATEWAY_KEYS_DB", path_text.as_str()),
            ("GATEWAY_KEYS_STANDIN_ENDPOINT", endpoint.as_str()),
        ]);
        let err = cfg(&pairs).expect_err("生产配置解析器不得接受该取值");
        assert_eq!(
            err.to_string(),
            INVALID_CHOICE,
            "取值 {bad:?} 必须按既有文案拒绝"
        );
        let msg = err.to_string();
        for forbidden in [
            path_text.as_str(),
            path_marker,
            endpoint.as_str(),
            endpoint_marker,
            bad_marker,
            "standin",
        ] {
            assert!(
                !msg.contains(forbidden),
                "错误文案不得回显 `{forbidden}`：{msg}"
            );
        }
        assert!(
            !msg.contains("MySQL"),
            "错误文案不得回显大小写不符输入：{msg}"
        );
        let dbg = format!("{err:?}");
        assert!(
            !dbg.contains(path_text.as_str()) && !dbg.contains(endpoint.as_str()),
            "错误 Debug 不得携带连接项值：{dbg}"
        );
    }
}

/// 未设置存储类型时，旧名与路径都不声明密钥库（静态令牌模式），Debug 也不暴露路径。
#[test]
fn old_name_and_path_only_do_not_declare_store() {
    let path_sentinel = "/tmp/agw286-unset-path-sentinel/keys.db";
    let legacy_sentinel = "/tmp/agw286-unset-legacy-sentinel/legacy.db";
    for extra in [
        vec![],
        vec![("GATEWAY_KEYS_SQLITE_PATH", path_sentinel)],
        vec![("GATEWAY_KEYS_DB", legacy_sentinel)],
        vec![
            ("GATEWAY_KEYS_SQLITE_PATH", path_sentinel),
            ("GATEWAY_KEYS_DB", legacy_sentinel),
        ],
    ] {
        let c = cfg(&with_valid(&extra)).expect("未设置存储类型应正常解析为静态令牌模式");
        assert!(
            c.keys_store.is_none(),
            "未设置类型不得声明密钥库：{extra:?}"
        );
        let dbg = format!("{c:?}");
        assert!(
            !dbg.contains(path_sentinel) && !dbg.contains(legacy_sentinel),
            "Debug 不得暴露未生效路径：{dbg}"
        );
    }
}
