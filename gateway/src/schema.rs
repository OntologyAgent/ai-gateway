//! 表结构报告（规划 M0.4）：两个库各自「本二进制要读、要写的表和列在不在」。
//!
//! 表结构迁移由 \`gateway admin migrate\` 写入 \`schema_migrations\`，这里不另发明版本号：
//! - 兼容与否只看一件事——所需表和列齐不齐。所需形状由各存储模块自己声明
//!   （\`registry::REQUIRED_TABLES\`、\`identity::store_sqlite::REQUIRED_TABLES\`），这里不另抄一份；
//! - \`PRAGMA user_version\` 与结构指纹只是信息，给人对比两个环境用，**不参与放行判断**
//!   （已迁移库的 user_version 可能仍是 0，按它卡会把能用的库全拦住）；
//! - 最近一次迁移时间取 \`schema_migrations\` 表里版本号最大的一行；表不在（老库）如实报 \`None\`。
//!   建库脚本写入的初始化标记不是真实迁移，报 \`None\`。
//!
//! 只读：一律只读连接打开，不建文件、不写库。

use std::future::Future;
use std::path::Path;
use std::pin::Pin;
use std::time::Duration;

use serde::Serialize;
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::{Row, SqlitePool};

/// 建库脚本写入的初始化标记名（与 `aigateway-admin/scripts/identity-schema.sql` 同步）：
/// 这条记录只声明库从当前最高版本起步，不算真实迁移，`last_migration_at` 对它报 `None`。
pub(crate) const INITIAL_SCHEMA_MARKER: &str = "__schema_init__";

/// 本二进制对某个库的结构要求：这张表必须存在，且这些列一列不能少。
pub struct RequiredTable {
    pub name: &'static str,
    pub columns: &'static [&'static str],
}

#[derive(Debug, Serialize)]
pub struct TableColumns {
    pub name: String,
    pub columns: Vec<String>,
}

/// 启动能力快照：由存储适配器按自身结构生成的不透明键值对象。
///
/// 装配点、应用状态与管理面只透传，不解释里面有哪些键；序列化结果就是适配器给出的
/// JSON 值（当前存储为密钥表可选列各在不在，字段名与既有 `gateway_sees` 一致）。
#[derive(Debug, Clone, PartialEq, Serialize)]
#[serde(transparent)]
pub struct CapabilitySnapshot(serde_json::Value);

impl CapabilitySnapshot {
    pub fn new(value: serde_json::Value) -> Self {
        Self(value)
    }
}

/// 结构报告的异步结果；与端口一致用 boxed future，不引入 `async-trait`。
pub type SchemaFuture<'a> = Pin<Box<dyn Future<Output = StoreSchema> + Send + 'a>>;

/// 结构报告来源：由存储适配器提供，管理面只调用取报告，不解释存储细节。
pub trait SchemaSource: Send + Sync {
    fn inspect<'a>(&'a self) -> SchemaFuture<'a>;
}

/// 一个库的结构报告。
#[derive(Debug, Serialize)]
pub struct StoreSchema {
    /// 进程有没有配这个库。
    pub configured: bool,
    /// 打不开时的原因；文案不含路径。
    pub error: Option<String>,
    /// 所需表和列齐不齐；没配或打不开时为 \`None\`。
    pub compatible: Option<bool>,
    /// 库自己声明的版本号（\`PRAGMA user_version\`）；0 表示没人声明过。仅作信息。
    pub user_version: Option<u32>,
    /// 所需各表实际列的确定性摘要，用来对比两个环境的结构是否一样。仅作信息，不是版本号。
    pub fingerprint: Option<String>,
    /// 本二进制需要的形状。
    pub required: Vec<TableColumns>,
    /// 库里实际的形状。
    pub tables: Vec<TableColumns>,
    /// 缺的表或列，形如 \`endpoints.max_output_tokens\`；整张表缺就只有表名。
    pub missing: Vec<String>,
    /// 最近一次迁移的版本号：取 \`schema_migrations\` 表里 version 最大的一行；没有记录表或表为空时为 \`None\`。
    pub migration_version: Option<u32>,
    /// 最近一次迁移时间：取 \`schema_migrations\` 表里版本号最大的一行的 \`applied_at\`；没有记录表时为 \`None\`。
    /// 最近一行是建库初始化标记（`INITIAL_SCHEMA_MARKER`）或时间为空时为 \`None\`。
    pub last_migration_at: Option<String>,
    /// 网关**启动时**在密钥库上看到的可选列（[`CapabilitySnapshot`]，由适配器生成的 JSON 对象）。
    ///
    /// 只有密钥库那一份有值，而且只来自装配点：启动时探的那一次是唯一来源，
    /// 之后手工加的列要重启网关才认。登记库那一份、写前校验临时查出来的那一份
    /// 都是 `None`，序列化时不出现这一项。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub gateway_sees: Option<CapabilitySnapshot>,
}

impl StoreSchema {
    pub fn not_configured() -> Self {
        StoreSchema {
            configured: false,
            error: None,
            compatible: None,
            user_version: None,
            fingerprint: None,
            required: Vec::new(),
            tables: Vec::new(),
            missing: Vec::new(),
            migration_version: None,
            last_migration_at: None,
            gateway_sees: None,
        }
    }
}

fn shape(required: &[RequiredTable]) -> Vec<TableColumns> {
    required
        .iter()
        .map(|t| TableColumns {
            name: t.name.to_string(),
            columns: t.columns.iter().map(|c| c.to_string()).collect(),
        })
        .collect()
}

/// 只读打开并检查。文件不存在时**不会**被创建。
pub async fn inspect(path: &Path, required: &[RequiredTable]) -> StoreSchema {
    let options = SqliteConnectOptions::new()
        .filename(path)
        .read_only(true)
        .busy_timeout(Duration::from_secs(5));
    let pool = match SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(options)
        .await
    {
        Ok(pool) => pool,
        Err(_) => {
            return StoreSchema {
                configured: true,
                error: Some("cannot be opened as a read-only SQLite database".into()),
                compatible: None,
                user_version: None,
                fingerprint: None,
                required: shape(required),
                tables: Vec::new(),
                missing: Vec::new(),
                migration_version: None,
                last_migration_at: None,
                gateway_sees: None,
            }
        }
    };
    let report = inspect_pool(&pool, required).await;
    pool.close().await;
    report
}

/// 已经有连接时检查（\`admin apply\` 用它自己的连接，写前校验不再另开一个库）。
pub async fn inspect_pool(pool: &SqlitePool, required: &[RequiredTable]) -> StoreSchema {
    let user_version = sqlx::query("PRAGMA user_version")
        .fetch_one(pool)
        .await
        .ok()
        .and_then(|row| row.try_get::<i64, _>(0).ok())
        .map(|v| v.max(0) as u32);

    let mut tables = Vec::new();
    if let Ok(rows) = sqlx::query(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name",
    )
    .fetch_all(pool)
    .await
    {
        for row in rows {
            let name: String = row.try_get("name").unwrap_or_default();
            let columns = table_columns(pool, &name).await;
            tables.push(TableColumns { name, columns });
        }
    }

    let mut missing = Vec::new();
    for need in required {
        match tables.iter().find(|t| t.name == need.name) {
            None => missing.push(need.name.to_string()),
            Some(actual) => {
                for column in need.columns {
                    if !actual.columns.iter().any(|c| c == column) {
                        missing.push(format!("{}.{}", need.name, column));
                    }
                }
            }
        }
    }

    // 指纹只描述所需各表实际存在的列：无关的表不影响它，缺一张表则这张表不参与。
    let mut material = String::new();
    for need in required {
        if let Some(actual) = tables.iter().find(|t| t.name == need.name) {
            material.push_str(need.name);
            material.push('(');
            material.push_str(&actual.columns.join(","));
            material.push_str(")\n");
        }
    }
    let digest = Sha256::digest(material.as_bytes());
    let fingerprint: String = digest.iter().map(|b| format!("{b:02x}")).collect();

    // 迁移版本与时间只有一个来源：库里的 `schema_migrations` 表按 version 取最后一行。
    // 不能按 MAX(applied_at) 取——系统时钟回拨时 applied_at 可能乱序，会报成旧版本的时间。
    // 表不在就是没有迁移记录（老库），如实报 None——它不进 `missing`，也不是必填形状的一部分。
    // 建库脚本的初始化标记不算真实迁移：版本照报，迁移时间报 None。
    let (migration_version, last_migration_at) = match sqlx::query(
        "SELECT version, name, applied_at AS at FROM schema_migrations ORDER BY version DESC LIMIT 1",
    )
    .fetch_one(pool)
    .await
    {
        Ok(row) => {
            let version = row
                .try_get::<i64, _>("version")
                .ok()
                .map(|v| v.max(0) as u32);
            let name: Option<String> = row.try_get("name").ok();
            let applied_at: Option<String> = row.try_get::<Option<String>, _>("at").ok().flatten();
            let is_initialization = name.as_deref() == Some(INITIAL_SCHEMA_MARKER)
                || applied_at.as_deref().is_none_or(str::is_empty);
            (version, if is_initialization { None } else { applied_at })
        }
        Err(_) => (None, None),
    };

    StoreSchema {
        configured: true,
        error: None,
        compatible: Some(missing.is_empty()),
        user_version,
        fingerprint: Some(fingerprint[..16].to_string()),
        required: shape(required),
        tables,
        missing,
        migration_version,
        last_migration_at,
        gateway_sees: None,
    }
}

/// 一张表的列（按建表顺序）。表名来自 \`sqlite_master\`，加了引号防注入。
pub(crate) async fn table_columns(pool: &SqlitePool, table: &str) -> Vec<String> {
    let quoted = format!("\"{}\"", table.replace('"', "\"\""));
    let Ok(rows) = sqlx::query(sqlx::AssertSqlSafe(format!("PRAGMA table_info({quoted})")))
        .fetch_all(pool)
        .await
    else {
        return Vec::new();
    };
    rows.iter()
        .filter_map(|row| row.try_get::<String, _>("name").ok())
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    const NEED: [RequiredTable; 2] = [
        RequiredTable {
            name: "t",
            columns: &["id", "a", "b"],
        },
        RequiredTable {
            name: "u",
            columns: &["id"],
        },
    ];

    async fn pool(ddl: &[&str]) -> SqlitePool {
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .expect("memory sqlite");
        for stmt in ddl {
            sqlx::query(sqlx::AssertSqlSafe(*stmt))
                .execute(&pool)
                .await
                .expect("ddl");
        }
        pool
    }

    #[tokio::test]
    async fn missing_lists_absent_columns_then_absent_tables() {
        let pool = pool(&["CREATE TABLE t (id TEXT PRIMARY KEY, a TEXT)"]).await;
        let report = inspect_pool(&pool, &NEED).await;
        assert_eq!(report.compatible, Some(false));
        assert_eq!(report.missing, vec!["t.b", "u"]);
        assert_eq!(report.required[0].columns, vec!["id", "a", "b"]);
        pool.close().await;
    }

    #[tokio::test]
    async fn last_migration_time_comes_from_highest_version_not_latest_clock() {
        let pool = pool(&[
            "CREATE TABLE t (id TEXT, a TEXT, b TEXT)",
            "CREATE TABLE u (id TEXT)",
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT, applied_at TEXT)",
            "INSERT INTO schema_migrations VALUES (1, 'one', '2026-12-20T00:00:00Z'), (2, 'two', '2026-12-10T00:00:00Z')",
        ])
        .await;
        let report = inspect_pool(&pool, &NEED).await;
        assert_eq!(report.migration_version, Some(2));
        assert_eq!(
            report.last_migration_at.as_deref(),
            Some("2026-12-10T00:00:00Z"),
            "按 version 取最后一行，时钟回拨不乱序"
        );
        pool.close().await;
    }

    /// 迁移记录表在但一行都没有：没有版本也没有时间，不报错。
    #[tokio::test]
    async fn empty_migration_table_reports_no_version() {
        let pool = pool(&[
            "CREATE TABLE t (id TEXT, a TEXT, b TEXT)",
            "CREATE TABLE u (id TEXT)",
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT, applied_at TEXT)",
        ])
        .await;
        let report = inspect_pool(&pool, &NEED).await;
        assert!(report.migration_version.is_none());
        assert!(report.last_migration_at.is_none());
        assert_eq!(report.compatible, Some(true));
        pool.close().await;
    }

    /// 多版本多行时按 version 取最大的一行，而不是按插入顺序或时间。
    #[tokio::test]
    async fn multiple_migration_rows_report_the_highest_version() {
        let pool = pool(&[
            "CREATE TABLE t (id TEXT, a TEXT, b TEXT)",
            "CREATE TABLE u (id TEXT)",
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT, applied_at TEXT)",
            "INSERT INTO schema_migrations VALUES (10, 'ten', '2026-12-01T00:00:00Z'), (2, 'two', '2026-12-30T00:00:00Z'), (7, 'seven', '2026-12-15T00:00:00Z')",
        ])
        .await;
        let report = inspect_pool(&pool, &NEED).await;
        assert_eq!(report.migration_version, Some(10));
        assert_eq!(
            report.last_migration_at.as_deref(),
            Some("2026-12-01T00:00:00Z")
        );
        pool.close().await;
    }

    /// 现有库比所需形状多出不少展示用列，多列不算不兼容。
    #[tokio::test]
    async fn extra_columns_do_not_break_compatibility() {
        let pool = pool(&[
            "CREATE TABLE t (id TEXT, a TEXT, b TEXT, extra TEXT)",
            "CREATE TABLE u (id TEXT)",
        ])
        .await;
        let report = inspect_pool(&pool, &NEED).await;
        assert_eq!(report.compatible, Some(true));
        assert!(report.missing.is_empty());
        pool.close().await;
    }

    #[tokio::test]
    async fn fingerprint_tracks_required_tables_only_and_user_version_round_trips() {
        let one = pool(&[
            "CREATE TABLE t (id TEXT, a TEXT, b TEXT)",
            "CREATE TABLE u (id TEXT)",
        ])
        .await;
        let two = pool(&[
            "CREATE TABLE t (id TEXT, a TEXT, b TEXT)",
            "CREATE TABLE u (id TEXT)",
            "CREATE TABLE unrelated (x TEXT)",
        ])
        .await;
        let first = inspect_pool(&one, &NEED).await;
        let second = inspect_pool(&two, &NEED).await;
        assert_eq!(first.fingerprint, second.fingerprint, "无关的表不影响指纹");
        assert_eq!(first.fingerprint.as_deref().map(str::len), Some(16));
        assert_eq!(first.user_version, Some(0), "没人声明过就是 0");
        assert!(first.migration_version.is_none());
        assert!(first.last_migration_at.is_none());

        sqlx::query("ALTER TABLE t ADD COLUMN c TEXT")
            .execute(&two)
            .await
            .unwrap();
        assert_ne!(
            first.fingerprint,
            inspect_pool(&two, &NEED).await.fingerprint
        );

        sqlx::query("PRAGMA user_version = 7")
            .execute(&one)
            .await
            .unwrap();
        assert_eq!(inspect_pool(&one, &NEED).await.user_version, Some(7));
        one.close().await;
        two.close().await;
    }

    #[tokio::test]
    async fn inspecting_a_missing_file_never_creates_it() {
        let path = std::env::temp_dir().join(format!(
            "aigateway-absent-{}.db",
            uuid::Uuid::new_v4().simple()
        ));
        let report = inspect(&path, &NEED).await;
        assert!(report.configured);
        assert_eq!(report.compatible, None);
        assert!(report.error.is_some());
        assert_eq!(report.required.len(), 2, "打不开也要说清需要什么");
        assert!(!path.exists(), "只读探测不得把库建出来");
        assert!(
            serde_json::to_value(&report)
                .expect("serialize")
                .get("gateway_sees")
                .is_none(),
            "打不开的那一份也不带 gateway_sees"
        );
    }

    /// `gateway_sees` 只增不改：没人填就不出现；填了就是四个列名各一个布尔，既有字段原样。
    #[tokio::test]
    async fn gateway_sees_is_omitted_until_the_assembly_point_fills_it_in() {
        let pool = pool(&[
            "CREATE TABLE t (id TEXT, a TEXT, b TEXT)",
            "CREATE TABLE u (id TEXT)",
        ])
        .await;
        let probed = inspect_pool(&pool, &NEED).await;
        let plain = serde_json::to_value(&probed).expect("serialize");
        assert!(
            plain.get("gateway_sees").is_none(),
            "临时查出来的那一份不带这一项: {plain}"
        );
        assert!(serde_json::to_value(StoreSchema::not_configured())
            .expect("serialize")
            .get("gateway_sees")
            .is_none());

        let filled = serde_json::to_value(StoreSchema {
            gateway_sees: Some(CapabilitySnapshot::new(serde_json::json!({
                "default_project_id": false,
                "default_application_id": false,
                "default_tool_id": false,
                "expires_at": true,
                "allowed_models": false,
                "blocked": false,
            }))),
            ..probed
        })
        .expect("serialize");
        assert_eq!(
            filled["gateway_sees"],
            serde_json::json!({
                "default_project_id": false,
                "default_application_id": false,
                "default_tool_id": false,
                "expires_at": true,
                "allowed_models": false,
                "blocked": false,
            })
        );
        // 既有字段原样。
        assert_eq!(filled["compatible"], true);
        assert_eq!(filled["missing"], serde_json::json!([]));
        assert_eq!(filled["migration_version"], serde_json::Value::Null);
        assert_eq!(filled["last_migration_at"], serde_json::Value::Null);
        pool.close().await;
    }

    const IDENTITY_SCHEMA: &str = include_str!("../../aigateway-admin/scripts/identity-schema.sql");

    async fn pool_from_identity_schema() -> SqlitePool {
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .expect("memory sqlite");
        let cleaned: String = IDENTITY_SCHEMA
            .lines()
            .filter(|line| !line.trim_start().starts_with("--"))
            .collect::<Vec<_>>()
            .join("\n");
        for statement in cleaned.split(';') {
            let statement = statement.trim();
            if statement.is_empty() {
                continue;
            }
            sqlx::query(sqlx::AssertSqlSafe(statement))
                .execute(&pool)
                .await
                .unwrap_or_else(|error| panic!("初始化脚本语句执行失败：{statement}：{error}"));
        }
        pool
    }

    /// 建库脚本写入的 v14 记录是初始化标记：版本照报，但不是真实迁移，不报迁移时间。
    #[tokio::test]
    async fn identity_schema_script_initialization_is_not_a_real_migration() {
        let pool = pool_from_identity_schema().await;
        let report = inspect_pool(&pool, &[]).await;
        assert_eq!(report.migration_version, Some(14));
        assert!(
            report.last_migration_at.is_none(),
            "初始化脚本不能留下假迁移时间：{:?}",
            report.last_migration_at
        );
        let (name, applied_at): (String, String) =
            sqlx::query_as("SELECT name, applied_at FROM schema_migrations WHERE version = 14")
                .fetch_one(&pool)
                .await
                .expect("初始化标记行");
        assert_eq!(
            name, INITIAL_SCHEMA_MARKER,
            "标记名要与 gateway 识别的常量一致"
        );
        assert!(
            applied_at.is_empty(),
            "初始化记录不能写迁移时间：{applied_at:?}"
        );
        pool.close().await;
    }

    /// 真实迁移写入的 v14 记录仍按原样报出迁移时间，不被初始化标记误伤。
    #[tokio::test]
    async fn real_migration_record_keeps_its_time_next_to_the_init_marker() {
        let pool = pool(&[
            "CREATE TABLE t (id TEXT, a TEXT, b TEXT)",
            "CREATE TABLE u (id TEXT)",
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)",
            "INSERT INTO schema_migrations VALUES (14, 'display names and dictionary cleanup', '2026-12-28T12:34:56Z')",
        ])
        .await;
        let report = inspect_pool(&pool, &NEED).await;
        assert_eq!(report.migration_version, Some(14));
        assert_eq!(
            report.last_migration_at.as_deref(),
            Some("2026-12-28T12:34:56Z"),
            "真实迁移记录照常报出时间"
        );
        pool.close().await;
    }
}
