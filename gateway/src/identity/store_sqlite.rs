//! 主题1 的 SQLite 存储适配器：只读连接、schema 探测、一次 `LEFT JOIN` 取三段。
//!
//! 边界：**不做链校验、不判定失败原因**——那是语义层（`mod.rs`）的事。
//! 这里只负责「把数据取出来」，以及启动阶段「能不能取」。
//!
//! 密钥表上有四个**可选**列（三个默认归属列 + 到期列 `expires_at`）：启动时逐列探测，
//! 列在才读。探测结果从 [`SqliteKeyResolver::open`] 交回装配点——解析器一进
//! `dyn VirtualKeyResolver`，外面就看不到它探到了什么；语义层自己始终不知道列在不在。

use std::fmt;
use std::path::Path;

use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions, SqliteRow};
use sqlx::{Row, SqlitePool};

use super::port::{
    IdentityRows, KeyStore, OrganizationRow, StoreFuture, StoreUnavailable, SubjectRow,
    VirtualKeyRow,
};
use super::KeyResolver;
use crate::schema::OptionalColumns;

/// 启动阶段的失败：库打不开、读不出来，或缺表 / 缺列。
///
/// 文案只含**本适配器自己的变量名**与表名，不含路径。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SqliteStartupError {
    /// 连接建不起来：文件不存在、不是 SQLite、无权限。
    Open,
    /// 连接建起来了但读不出来。
    ///
    /// 常见成因：库处于 WAL 模式、`-wal`/`-shm` 不在，且所在目录不可写——
    /// 只读连接无法建立 WAL 索引。此时**不是**表结构问题。
    Unreadable,
    /// 能读，但缺表或缺列。
    Schema(&'static str),
}

impl fmt::Display for SqliteStartupError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Open => f.write_str(
                "GATEWAY_KEYS_SQLITE_PATH cannot be opened as a read-only SQLite database",
            ),
            Self::Unreadable => f.write_str(
                "GATEWAY_KEYS_SQLITE_PATH cannot be read by a read-only connection (for a WAL database this usually means the -wal/-shm files are absent and the directory is not writable)",
            ),
            Self::Schema(table) => write!(
                f,
                "GATEWAY_KEYS_SQLITE_PATH is missing a required table or column in `{table}`"
            ),
        }
    }
}

/// 启动探测：三张表各做一次零行查询。缺表或缺列 → [`SqliteStartupError::Schema`]。
const REQUIRED_QUERIES: [(&str, &str); 3] = [
    (
        "virtual_keys",
        "SELECT id, tenant_id, subject_id, key_hash, enabled FROM virtual_keys LIMIT 0",
    ),
    (
        "subjects",
        "SELECT id, tenant_id, kind, org_id, enabled FROM subjects LIMIT 0",
    ),
    (
        "organizations",
        "SELECT id, tenant_id, kind, enabled FROM organizations LIMIT 0",
    ),
];

/// 本二进制对密钥库的结构要求（`/admin/schema` 用）：启动探测三张表的核心列。
/// 四个可选列（三个默认归属列 + 到期列）不在此列——缺了不算不兼容：归属列缺了只表示那一列无绑定，
/// 到期列缺了只表示这个库不判到期。
pub const REQUIRED_TABLES: [crate::schema::RequiredTable; 3] = [
    crate::schema::RequiredTable {
        name: "virtual_keys",
        columns: &["id", "tenant_id", "subject_id", "key_hash", "enabled"],
    },
    crate::schema::RequiredTable {
        name: "subjects",
        columns: &["id", "tenant_id", "kind", "org_id", "enabled"],
    },
    crate::schema::RequiredTable {
        name: "organizations",
        columns: &["id", "tenant_id", "kind", "enabled"],
    },
];

/// 密钥表上的四个**可选**列：(列名, 读取时的别名)。到期列排在三个归属列之后。
///
/// 与核心列分开：缺失不报错。**逐列**判断，不是全有或全无——管理面可能只补了项目列，
/// 此时项目绑定仍应生效；只有到期列、没有三个归属列的库同理。
///
/// 这里的顺序就是 [`load_sql`] 拼列的顺序，也是 [`SqliteKeyStore::probe_optional_columns`]
/// 往 [`OptionalColumns`] 里逐个填的顺序，三处一一对应。
const OPTIONAL_KEY_COLUMNS: [(&str, &str); 5] = [
    ("default_project_id", "k_project"),
    ("default_application_id", "k_application"),
    ("default_tool_id", "k_tool"),
    ("expires_at", "k_expires_at"),
    ("allowed_models", "k_allowed_models"),
];

/// 一次逻辑读的 SELECT 列表（不含四个可选列，那部分由 [`load_sql`] 按探测结果拼）。
const LOAD_SELECT_CORE: &str = "SELECT \
     k.id AS k_id, k.tenant_id AS k_tenant, k.subject_id AS k_subject, \
     k.key_hash AS k_hash, k.enabled AS k_enabled, \
     s.id AS s_id, s.tenant_id AS s_tenant, s.kind AS s_kind, s.org_id AS s_org, s.enabled AS s_enabled, \
     o.id AS o_id, o.tenant_id AS o_tenant, o.kind AS o_kind, o.enabled AS o_enabled";

const LOAD_FROM_WHERE: &str = " FROM virtual_keys k \
     LEFT JOIN subjects s ON s.id = k.subject_id \
     LEFT JOIN organizations o ON o.id = s.org_id \
     WHERE k.key_hash = ?1";

/// 按库里有哪些可选列选择 SQL 形态。
///
/// **旧库绝不能执行引用不存在列的 SQL**——所以这里拼字符串，而不是查出 NULL。
fn load_sql(columns: OptionalColumns) -> String {
    let mut sql = String::from(LOAD_SELECT_CORE);
    let present = [
        columns.default_project_id,
        columns.default_application_id,
        columns.default_tool_id,
        columns.expires_at,
        columns.allowed_models,
    ];
    for ((column, alias), exists) in OPTIONAL_KEY_COLUMNS.iter().zip(present) {
        // 存在的列读真实值；不存在的列补 `NULL`，让读取侧只有一条路径。
        if exists {
            sql.push_str(&format!(", k.{column} AS {alias}"));
        } else {
            sql.push_str(&format!(", NULL AS {alias}"));
        }
    }
    sql.push_str(LOAD_FROM_WHERE);
    sql
}

/// 只读 SQLite key 库。
pub struct SqliteKeyStore {
    pool: SqlitePool,
    /// 四个可选列各自是否存在。启动时逐列探测一次，之后只读。
    optional_columns: OptionalColumns,
}

impl SqliteKeyStore {
    /// 以只读方式打开。文件不存在、不是 SQLite 或无权限都归为 [`SqliteStartupError::Open`]。
    pub async fn open_read_only(path: &Path) -> Result<Self, SqliteStartupError> {
        let options = SqliteConnectOptions::new()
            .filename(path)
            .read_only(true)
            .create_if_missing(false);
        let pool = SqlitePoolOptions::new()
            .max_connections(4)
            .connect_with(options)
            .await
            .map_err(|_| SqliteStartupError::Open)?;
        Ok(Self {
            pool,
            optional_columns: OptionalColumns::default(),
        })
    }

    /// 可选列探测，逐列各探一次零行查询。**不返回错误**：缺列只表示「该库没有这一列」，与旧库兼容。
    ///
    /// 必须在核心探测**之后**调用——库读不出来时由核心探测先报错。
    pub async fn probe_optional_columns(&mut self) {
        let mut columns = OptionalColumns::default();
        // 四个布尔按 OPTIONAL_KEY_COLUMNS 的顺序排开，与常量一一对应。
        let slots = [
            &mut columns.default_project_id,
            &mut columns.default_application_id,
            &mut columns.default_tool_id,
            &mut columns.expires_at,
            &mut columns.allowed_models,
        ];
        for (slot, (column, _)) in slots.into_iter().zip(OPTIONAL_KEY_COLUMNS.iter()) {
            let exists = sqlx::query(&format!("SELECT {column} FROM virtual_keys LIMIT 0"))
                .fetch_optional(&self.pool)
                .await
                .is_ok();
            *slot = exists;
        }
        self.optional_columns = columns;
    }

    /// 启动探测，两步：
    ///
    /// 1. **能不能读**：`SELECT count(*) FROM sqlite_master`——任何可读库都有这张表；
    ///    失败说明只读连接读不出来（[`SqliteStartupError::Unreadable`]），不是表结构问题。
    /// 2. **表对不对**：逐表零行查询，缺表或缺列 → [`SqliteStartupError::Schema`]（仍指出具体表名）。
    pub async fn probe_schema(&self) -> Result<(), SqliteStartupError> {
        sqlx::query("SELECT count(*) FROM sqlite_master")
            .fetch_optional(&self.pool)
            .await
            .map_err(|_| SqliteStartupError::Unreadable)?;

        for (table, sql) in REQUIRED_QUERIES {
            sqlx::query(sql)
                .fetch_optional(&self.pool)
                .await
                .map_err(|_| SqliteStartupError::Schema(table))?;
        }
        Ok(())
    }
}

/// 文本列。`LEFT JOIN` 没命中时是 `NULL` → `None`（表示「这一段缺」）。
fn text(row: &SqliteRow, column: &str) -> Result<Option<String>, StoreUnavailable> {
    row.try_get::<Option<String>, _>(column)
        .map_err(|_| StoreUnavailable)
}

/// 0/1 整数列；`NULL` → `None`。
fn flag(row: &SqliteRow, column: &str) -> Result<Option<bool>, StoreUnavailable> {
    row.try_get::<Option<i64>, _>(column)
        .map(|v| v.map(|n| n != 0))
        .map_err(|_| StoreUnavailable)
}

/// key 行的列必须齐全：命中了 `virtual_keys` 就不该有 `NULL`。
fn required<T>(value: Option<T>) -> Result<T, StoreUnavailable> {
    value.ok_or(StoreUnavailable)
}

/// 可选文本列（归属列与到期列）。列不存在（旧库）或值为 `NULL` 都读作 `None`。
fn optional_text(row: &SqliteRow, column: &str) -> Result<Option<String>, StoreUnavailable> {
    match row.try_get::<Option<String>, _>(column) {
        Ok(value) => Ok(value),
        // 列不存在 → 旧库，按没有这一列处理；真正的读取失败不应被吞掉，
        // 因此只放过「没有这一列」这一种错误。
        Err(sqlx::Error::ColumnNotFound(_)) => Ok(None),
        Err(_) => Err(StoreUnavailable),
    }
}

impl KeyStore for SqliteKeyStore {
    fn load<'a>(&'a self, key_hash: &'a str) -> StoreFuture<'a, IdentityRows> {
        Box::pin(async move {
            let Some(row) = sqlx::query(&load_sql(self.optional_columns))
                .bind(key_hash)
                .fetch_optional(&self.pool)
                .await
                .map_err(|_| StoreUnavailable)?
            else {
                return Ok(IdentityRows::default());
            };

            let key = VirtualKeyRow {
                id: required(text(&row, "k_id")?)?,
                tenant_id: required(text(&row, "k_tenant")?)?,
                subject_id: required(text(&row, "k_subject")?)?,
                key_hash: required(text(&row, "k_hash")?)?,
                enabled: required(flag(&row, "k_enabled")?)?,
                default_project_id: optional_text(&row, "k_project")?,
                default_application_id: optional_text(&row, "k_application")?,
                default_tool_id: optional_text(&row, "k_tool")?,
                expires_at: optional_text(&row, "k_expires_at")?,
                allowed_models: optional_text(&row, "k_allowed_models")?,
            };

            let subject = match text(&row, "s_id")? {
                Some(id) => Some(SubjectRow {
                    id,
                    tenant_id: required(text(&row, "s_tenant")?)?,
                    kind: required(text(&row, "s_kind")?)?,
                    org_id: required(text(&row, "s_org")?)?,
                    enabled: required(flag(&row, "s_enabled")?)?,
                }),
                None => None,
            };

            let organization = match text(&row, "o_id")? {
                Some(id) => Some(OrganizationRow {
                    id,
                    tenant_id: required(text(&row, "o_tenant")?)?,
                    kind: required(text(&row, "o_kind")?)?,
                    enabled: required(flag(&row, "o_enabled")?)?,
                }),
                None => None,
            };

            Ok(IdentityRows {
                key: Some(key),
                subject,
                organization,
            })
        })
    }
}

/// 主题1 当前的 SQLite 解析器。
pub type SqliteKeyResolver = KeyResolver<SqliteKeyStore>;

impl SqliteKeyResolver {
    /// 打开 key 库并探测表结构，连同「四个可选列各在不在」一起交回装配点。
    ///
    /// 任一步失败都返回 [`SqliteStartupError`]，由装配点终止启动。
    /// 探测结果只能从这里交出来：解析器一进 `dyn VirtualKeyResolver`，管理接口就看不到它探到了什么。
    pub async fn open(path: &Path) -> Result<(Self, OptionalColumns), SqliteStartupError> {
        let mut store = SqliteKeyStore::open_read_only(path).await?;
        store.probe_schema().await?;
        // 核心探测通过之后才探可选列；缺列不是错误。
        store.probe_optional_columns().await;
        let optional_columns = store.optional_columns;
        Ok((Self::new(store), optional_columns))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn startup_error_names_own_variable_and_table_only() {
        let open = SqliteStartupError::Open.to_string();
        assert!(open.contains("GATEWAY_KEYS_SQLITE_PATH"), "{open}");
        assert!(!open.contains("GATEWAY_KEYS_DB"), "{open}");
        let schema = SqliteStartupError::Schema("subjects").to_string();
        assert!(
            schema.contains("GATEWAY_KEYS_SQLITE_PATH") && schema.contains("subjects"),
            "{schema}"
        );
    }

    /// 「读不出来」必须与「缺表」可区分，且文案不含路径。
    #[test]
    fn unreadable_error_is_distinct_from_schema_error() {
        let unreadable = SqliteStartupError::Unreadable.to_string();
        assert!(
            unreadable.contains("GATEWAY_KEYS_SQLITE_PATH"),
            "{unreadable}"
        );
        assert!(unreadable.contains("cannot be read"), "{unreadable}");
        assert!(
            !unreadable.contains("missing a required table"),
            "读不出来不得说成缺表: {unreadable}"
        );
        assert!(!unreadable.contains("GATEWAY_KEYS_DB"), "{unreadable}");

        let schema = SqliteStartupError::Schema("subjects").to_string();
        assert!(schema.contains("missing a required table"), "{schema}");
        assert!(!schema.contains("cannot be read"), "{schema}");
    }

    // ─── 可选列：三个默认归属列 + 到期列 ───
    //
    // 归属值在黑盒事件里要到 WP02 才可见，到期值则根本不随身份流转，所以「读出来是什么」
    // 在这里直接从端口断言：带列读得到值、旧库（无列）读作没有、NULL 读作没有；
    // 启动探测到的结果与库的实际列一致。

    use crate::identity::key_hash;
    use crate::identity::port::{IdentityRows, KeyStore};
    use sqlx::sqlite::SqliteConnectOptions;
    use std::path::PathBuf;

    /// 建一张完整身份链的 key 库。columns 是 virtual_keys 上要补的可选列（四个里的任意几个）。
    async fn attribution_db(columns: &[&str], values: Option<(&str, &str, &str)>) -> PathBuf {
        let path = std::env::temp_dir().join(format!(
            "aigateway-attribution-{}.db",
            uuid::Uuid::new_v4().simple()
        ));
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect_with(
                SqliteConnectOptions::new()
                    .filename(&path)
                    .create_if_missing(true),
            )
            .await
            .expect("open fixture db");
        sqlx::query("CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)")
            .execute(&pool).await.expect("create organizations");
        sqlx::query("CREATE TABLE subjects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, org_id TEXT NOT NULL, enabled INTEGER NOT NULL)")
            .execute(&pool).await.expect("create subjects");
        sqlx::query("CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL)")
            .execute(&pool).await.expect("create virtual_keys");
        {
            for column in columns {
                sqlx::query(&format!(
                    "ALTER TABLE virtual_keys ADD COLUMN {column} TEXT"
                ))
                .execute(&pool)
                .await
                .expect("add optional column");
            }
        }
        sqlx::query("INSERT INTO organizations VALUES ('o1','t1','internal',1)")
            .execute(&pool)
            .await
            .expect("seed org");
        sqlx::query("INSERT INTO subjects VALUES ('u1','t1','person','o1',1)")
            .execute(&pool)
            .await
            .expect("seed subject");
        sqlx::query("INSERT INTO virtual_keys (id, tenant_id, subject_id, key_hash, enabled) VALUES ('k1','t1','u1',?1,1)")
            .bind(key_hash(b"plain"))
            .execute(&pool).await.expect("seed key");
        if let Some((project, application, tool)) = values {
            // 只更新夹具里**存在**的列——部分列的用例因此也能种子数据。
            for (column, value) in [
                ("default_project_id", project),
                ("default_application_id", application),
                ("default_tool_id", tool),
            ] {
                if columns.contains(&column) {
                    sqlx::query(&format!(
                        "UPDATE virtual_keys SET {column}=?1 WHERE id='k1'"
                    ))
                    .bind(value)
                    .execute(&pool)
                    .await
                    .expect("seed attribution");
                }
            }
        }
        pool.close().await;
        path
    }

    /// 直接写到期值（列必须已经补上）。到期值**原样**进库，不经过任何解析——
    /// 库里是规范写法还是坏格式，由各用例自己决定。
    async fn set_expiry(path: &Path, expires_at: &str) {
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect_with(SqliteConnectOptions::new().filename(path))
            .await
            .expect("reopen fixture db");
        sqlx::query("UPDATE virtual_keys SET expires_at=?1 WHERE id='k1'")
            .bind(expires_at)
            .execute(&pool)
            .await
            .expect("seed expiry");
        pool.close().await;
    }

    /// 打开夹具库，返回两样东西：启动时探测到的可选列，以及从端口直接读出的一行
    /// （语义层判定之前的原始值，到期时间就停在这一层，不进 `VirtualKey`）。
    async fn open_and_load(path: &Path) -> (OptionalColumns, IdentityRows) {
        let (resolver, columns) = SqliteKeyResolver::open(path)
            .await
            .expect("open read-only resolver");
        let rows = resolver
            .store
            .load(&key_hash(b"plain"))
            .await
            .expect("load");
        let _ = std::fs::remove_file(path);
        (columns, rows)
    }

    const ALL_OPTIONAL_COLUMNS: &[&str] = &[
        "default_project_id",
        "default_application_id",
        "default_tool_id",
        "expires_at",
    ];

    #[tokio::test]
    async fn all_optional_columns_are_read_when_present() {
        let path = attribution_db(ALL_OPTIONAL_COLUMNS, Some(("proj-1", "app-1", "tool-1"))).await;
        set_expiry(&path, "2999-12-31T23:59:59Z").await;
        let (columns, rows) = open_and_load(&path).await;
        assert_eq!(
            columns,
            OptionalColumns {
                default_project_id: true,
                default_application_id: true,
                default_tool_id: true,
                expires_at: true,
                allowed_models: false,
            }
        );
        let key = rows.key.expect("key row");
        assert_eq!(key.default_project_id.as_deref(), Some("proj-1"));
        assert_eq!(key.default_application_id.as_deref(), Some("app-1"));
        assert_eq!(key.default_tool_id.as_deref(), Some("tool-1"));
        assert_eq!(key.expires_at.as_deref(), Some("2999-12-31T23:59:59Z"));
    }

    #[tokio::test]
    async fn missing_optional_columns_read_as_absent() {
        // 旧库：四个可选列一个都没有。open 不得报「缺表 / 缺列」，读取不得引用不存在的列。
        let path = attribution_db(&[], None).await;
        let (columns, rows) = open_and_load(&path).await;
        assert_eq!(columns, OptionalColumns::default());
        let key = rows.key.expect("key row");
        assert_eq!(key.default_project_id, None);
        assert_eq!(key.default_application_id, None);
        assert_eq!(key.default_tool_id, None);
        assert_eq!(key.expires_at, None, "没有到期列 = 没有到期时间");
    }

    #[tokio::test]
    async fn null_optional_columns_read_as_absent() {
        // 四列都在、值全是 NULL：列在（探测得到），但读出来都是「没有」。
        let path = attribution_db(ALL_OPTIONAL_COLUMNS, None).await;
        let (columns, rows) = open_and_load(&path).await;
        assert!(columns.expires_at);
        let key = rows.key.expect("key row");
        assert_eq!(key.default_project_id, None);
        assert_eq!(key.default_application_id, None);
        assert_eq!(key.default_tool_id, None);
        assert_eq!(key.expires_at, None, "到期值为 NULL = 永不过期");
    }

    #[tokio::test]
    async fn partial_attribution_column_is_read_independently() {
        // 管理面只补了项目列：项目绑定必须生效，其余三个可选列按没有处理。
        let path =
            attribution_db(&["default_project_id"], Some(("proj-1", "app-1", "tool-1"))).await;
        let (columns, rows) = open_and_load(&path).await;
        assert_eq!(
            columns,
            OptionalColumns {
                default_project_id: true,
                ..OptionalColumns::default()
            }
        );
        let key = rows.key.expect("key row");
        assert_eq!(key.default_project_id.as_deref(), Some("proj-1"));
        assert_eq!(key.default_application_id, None);
        assert_eq!(key.default_tool_id, None);
        assert_eq!(key.expires_at, None);
    }

    #[tokio::test]
    async fn expires_at_column_is_probed_and_read_on_its_own() {
        // 反过来的部分列：只有到期列、没有三个归属列。四列各自独立判断，谁在谁生效。
        let path = attribution_db(&["expires_at"], None).await;
        set_expiry(&path, "2000-01-01T00:00:00Z").await;
        let (columns, rows) = open_and_load(&path).await;
        assert_eq!(
            columns,
            OptionalColumns {
                expires_at: true,
                ..OptionalColumns::default()
            }
        );
        let key = rows.key.expect("key row");
        assert_eq!(key.expires_at.as_deref(), Some("2000-01-01T00:00:00Z"));
        assert_eq!(key.default_project_id, None);
    }

    #[test]
    fn load_sql_never_references_optional_columns_for_legacy_db() {
        let legacy = load_sql(OptionalColumns::default());
        assert!(!legacy.contains("default_project_id"), "{legacy}");
        assert!(!legacy.contains("default_application_id"), "{legacy}");
        assert!(!legacy.contains("default_tool_id"), "{legacy}");
        assert!(
            // 查的是有没有引用**真实列**：别名 k_expires_at 本身就带 expires_at 这几个字母，不能直接搜。
            !legacy.contains(".expires_at"),
            "老库的查询不得引用到期列: {legacy}"
        );
        assert!(legacy.contains("NULL AS k_project"), "{legacy}");
        assert!(legacy.contains("NULL AS k_expires_at"), "{legacy}");

        let modern = load_sql(OptionalColumns {
            default_project_id: true,
            default_application_id: true,
            default_tool_id: true,
            expires_at: true,
            allowed_models: false,
        });
        assert!(modern.contains("default_project_id"), "{modern}");
        assert!(modern.contains("k.expires_at AS k_expires_at"), "{modern}");

        // 只有项目列：项目读真实列，其余补 NULL。
        let partial = load_sql(OptionalColumns {
            default_project_id: true,
            ..OptionalColumns::default()
        });
        assert!(
            partial.contains("k.default_project_id AS k_project"),
            "{partial}"
        );
        assert!(!partial.contains("default_application_id"), "{partial}");
        assert!(partial.contains("NULL AS k_application"), "{partial}");

        // 只有到期列：到期读真实列，三个归属列补 NULL。
        let expiry_only = load_sql(OptionalColumns {
            expires_at: true,
            ..OptionalColumns::default()
        });
        assert!(
            expiry_only.contains("k.expires_at AS k_expires_at"),
            "{expiry_only}"
        );
        assert!(!expiry_only.contains("default_tool_id"), "{expiry_only}");
        assert!(expiry_only.contains("NULL AS k_tool"), "{expiry_only}");

        // 几种形态的核心列必须一致，否则身份语义会随库结构漂移。
        for sql in [&legacy, &modern, &partial, &expiry_only] {
            assert!(sql.contains("k.key_hash AS k_hash"), "{sql}");
        }
        // 四个可选列的别名在每种形态里都有且只有一个：读取侧因此只有一条路径。
        for sql in [&legacy, &modern, &partial, &expiry_only] {
            for alias in ["k_project", "k_application", "k_tool", "k_expires_at"] {
                assert_eq!(sql.matches(alias).count(), 1, "{alias} in {sql}");
            }
        }
    }
}

#[cfg(test)]
mod schema_drift_tests {
    use super::*;

    /// SELECT a, b FROM t … 里选了哪些列。
    fn selected_columns(sql: &str) -> Vec<String> {
        sql.split("SELECT ")
            .nth(1)
            .and_then(|rest| rest.split(" FROM ").next())
            .unwrap_or_default()
            .split(',')
            .map(|column| column.trim().to_string())
            .filter(|column| !column.is_empty())
            .collect()
    }

    /// 所需清单不能落后于实际读的列：启动探测查询引用到的每一列都得声明。
    #[test]
    fn required_tables_cover_every_column_the_store_reads() {
        for (table, query) in REQUIRED_QUERIES {
            let declared = REQUIRED_TABLES
                .iter()
                .find(|t| t.name == table)
                .unwrap_or_else(|| panic!("{table} 没在 REQUIRED_TABLES 里声明"));
            for column in selected_columns(query) {
                assert!(
                    declared.columns.contains(&column.as_str()),
                    "{table}.{column} 被启动探测读取，但没在 REQUIRED_TABLES 里声明"
                );
            }
        }
    }
}
