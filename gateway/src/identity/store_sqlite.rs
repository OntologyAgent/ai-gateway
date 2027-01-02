//! 主题1 的 SQLite 存储适配器：只读连接、schema 探测、一次查询取密钥与归属关联行。
//!
//! 边界：**不做链校验、不判定失败原因**——那是语义层（`mod.rs`）的事。
//! 这里只负责「把数据取出来」，以及启动阶段「能不能取」。
//!
//! 密钥表上的五个可选列（三个默认归属列 + 到期列 `expires_at` + `allowed_models`）启动时逐列探测；
//! 列在才读。新归属列与 users / teams / projects / agents / 成员关系表是硬要求。

use std::fmt;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions, SqliteRow};
use sqlx::{Row, SqlitePool};

use super::adapter::{
    OpenedStore, StartupFailure, StartupFailureKind, StartupFuture, StoreAdapter,
    StoreConfigDescriptor, StoreConfigError, StoreSelection,
};
use super::port::{
    AgentFact, IdentityFacts, KeyFacts, KeyStore, OrgMembershipFact, OrganizationFact, ProjectFact,
    StoreFuture, StoreUnavailable, SubjectFacts, TeamFact, TeamMembershipFact, UserFact,
};
use super::KeyResolver;
use crate::config::{EnvItem, KeysStoreConnection};
use crate::schema::{CapabilitySnapshot, SchemaFuture, SchemaSource};

/// 密钥表上四个**可选**列的探测结果：每列在不在。
///
/// 由存储适配器在启动时逐列探测，随启动能力快照交给装配点，
/// `GET /admin/schema` 密钥库那一份原样报出；快照 JSON 键就是列名。
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct OptionalColumns {
    pub default_project_id: bool,
    pub default_application_id: bool,
    pub default_tool_id: bool,
    /// 到期列在不在。不在 = 老库，数据面完全不判到期。
    pub expires_at: bool,
    /// 密钥可用模型列（M4.7）在不在。不在 = 不限制模型可见性。
    pub allowed_models: bool,
    /// 密钥封禁列在不在。不在 = 不判封禁（老库兼容）。
    pub blocked: bool,
    /// teams.models / projects.models 列在不在（模型可见性约束；不进 gateway_sees 对外 JSON）。
    pub team_models: bool,
    pub project_models: bool,
    /// organizations.models 列在不在（组织级模型可见性上限）。
    pub org_models: bool,
}

/// 探测连接显式忙等待超时：与 sqlx 默认值及 `schema.rs` 探针一致。
const BUSY_TIMEOUT: Duration = Duration::from_secs(5);

/// 启动阶段的失败：库打不开、读不出来，或缺必需表 / 缺必需列。
///
/// 文案只含**本适配器自己的变量名**与静态表名/列名，不含路径或底层错误原文。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SqliteStartupError {
    /// 连接建不起来：路径不存在、是目录、无权限。
    Open,
    /// 连接建起来了但读不出来：锁等待超时、损坏或截断、非有效 SQLite、IO 或只读异常、WAL 缺旁路。
    Unreadable,
    /// 能读，但缺必需表。
    MissingTable(&'static str),
    /// 能读，但缺必需列。
    MissingColumn(&'static str, &'static str),
}

impl fmt::Display for SqliteStartupError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Open => f.write_str(
                "GATEWAY_KEYS_SQLITE_PATH cannot be opened as a read-only SQLite database",
            ),
            Self::Unreadable => f.write_str(
                "GATEWAY_KEYS_SQLITE_PATH cannot be read by a read-only connection (the database may be locked, corrupted or truncated, may not be a valid SQLite database, or a read failed with an I/O or read-only error; for a WAL database this also happens when the -wal/-shm files are absent and the directory is not writable)",
            ),
            Self::MissingTable(table) => write!(
                f,
                "GATEWAY_KEYS_SQLITE_PATH is missing a required table `{table}`"
            ),
            Self::MissingColumn(table, column) => write!(
                f,
                "GATEWAY_KEYS_SQLITE_PATH is missing a required column `{table}.{column}`"
            ),
        }
    }
}

/// 启动探测：每张必需表各做一次零行查询；失败后复核结构元数据归类（见 [`SqliteKeyStore::probe_schema`]）。
const REQUIRED_QUERIES: [(&str, &str); 8] = [
    (
        "virtual_keys",
        "SELECT id, tenant_id, key_hash, enabled, user_id, organization_id, team_id, project_id, agent_id, is_service_account FROM virtual_keys LIMIT 0",
    ),
    (
        "organizations",
        "SELECT id, tenant_id, kind, enabled FROM organizations LIMIT 0",
    ),
    (
        "users",
        "SELECT id, tenant_id, enabled, status FROM users LIMIT 0",
    ),
    (
        "organization_memberships",
        "SELECT user_id, organization_id, enabled FROM organization_memberships LIMIT 0",
    ),
    (
        "teams",
        "SELECT id, tenant_id, organization_id, enabled FROM teams LIMIT 0",
    ),
    (
        "team_memberships",
        "SELECT team_id, user_id, enabled FROM team_memberships LIMIT 0",
    ),
    (
        "projects",
        "SELECT id, tenant_id, team_id, enabled FROM projects LIMIT 0",
    ),
    (
        "agents",
        "SELECT id, tenant_id, enabled, kill_switch FROM agents LIMIT 0",
    ),
];

/// 本二进制对密钥库的结构要求（`/admin/schema` 与 admin_apply 共用）。
pub const REQUIRED_TABLES: [crate::schema::RequiredTable; 8] = [
    crate::schema::RequiredTable {
        name: "virtual_keys",
        columns: &[
            "id",
            "tenant_id",
            "key_hash",
            "enabled",
            "user_id",
            "organization_id",
            "team_id",
            "project_id",
            "agent_id",
            "is_service_account",
        ],
    },
    crate::schema::RequiredTable {
        name: "organizations",
        columns: &["id", "tenant_id", "kind", "enabled"],
    },
    crate::schema::RequiredTable {
        name: "users",
        columns: &["id", "tenant_id", "enabled", "status"],
    },
    crate::schema::RequiredTable {
        name: "organization_memberships",
        columns: &["user_id", "organization_id", "enabled"],
    },
    crate::schema::RequiredTable {
        name: "teams",
        columns: &["id", "tenant_id", "organization_id", "enabled"],
    },
    crate::schema::RequiredTable {
        name: "team_memberships",
        columns: &["team_id", "user_id", "enabled"],
    },
    crate::schema::RequiredTable {
        name: "projects",
        columns: &["id", "tenant_id", "team_id", "enabled"],
    },
    crate::schema::RequiredTable {
        name: "agents",
        columns: &["id", "tenant_id", "enabled", "kill_switch"],
    },
];

/// 密钥表上的六个**可选**列：(列名, 读取时的别名)。
const OPTIONAL_KEY_COLUMNS: [(&str, &str); 6] = [
    ("default_project_id", "k_project"),
    ("default_application_id", "k_application"),
    ("default_tool_id", "k_tool"),
    ("expires_at", "k_expires_at"),
    ("allowed_models", "k_allowed_models"),
    ("blocked", "k_blocked"),
];

const LOAD_SELECT_CORE: &str = "SELECT k.id AS k_id, k.tenant_id AS k_tenant, k.key_hash AS k_hash, k.enabled AS k_enabled, \
     k.user_id AS k_own_user, k.organization_id AS k_own_org, k.team_id AS k_own_team, \
     k.project_id AS k_own_project, k.agent_id AS k_own_agent, k.is_service_account AS k_service_account";

/// 按库里有哪些可选列选择 SQL 形态。旧库绝不能执行引用不存在列的 SQL。
fn load_sql(columns: OptionalColumns) -> String {
    let mut sql = String::from(LOAD_SELECT_CORE);
    let present = [
        columns.default_project_id,
        columns.default_application_id,
        columns.default_tool_id,
        columns.expires_at,
        columns.allowed_models,
        columns.blocked,
    ];
    for ((column, alias), exists) in OPTIONAL_KEY_COLUMNS.iter().zip(present) {
        if exists {
            sql.push_str(&format!(", k.{column} AS {alias}"));
        } else {
            sql.push_str(&format!(", NULL AS {alias}"));
        }
    }
    sql.push_str(" FROM virtual_keys k WHERE k.key_hash = ?1");
    sql
}

/// 只读 SQLite key 库。
pub struct SqliteKeyStore {
    pool: SqlitePool,
    optional_columns: OptionalColumns,
}

impl SqliteKeyStore {
    pub async fn open_read_only(path: &Path) -> Result<Self, SqliteStartupError> {
        let options = SqliteConnectOptions::new()
            .filename(path)
            .read_only(true)
            .create_if_missing(false)
            .busy_timeout(BUSY_TIMEOUT);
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

    /// 读取表的列名元数据；元数据本身读不出来（锁、损坏、虚拟表构造失败等）归读不出来。
    async fn table_columns(&self, table: &str) -> Result<Vec<String>, SqliteStartupError> {
        sqlx::query_scalar::<_, String>("SELECT name FROM pragma_table_info(?1)")
            .bind(table)
            .fetch_all(&self.pool)
            .await
            .map_err(|_| SqliteStartupError::Unreadable)
    }

    /// 必需表探测失败后的结构复核：不解析驱动错误文案，只认只读元数据。
    ///
    /// 返回 `Ok(None)` 表示元数据齐全（探测失败仍归读不出来）；元数据查询本身失败也归读不出来。
    async fn required_metadata_problem(
        &self,
        table: &'static str,
    ) -> Result<Option<SqliteStartupError>, ()> {
        let exists = sqlx::query_scalar::<_, i64>(
            "SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name = ?1",
        )
        .bind(table)
        .fetch_one(&self.pool)
        .await
        .map_err(|_| ())?
            > 0;
        if !exists {
            return Ok(Some(SqliteStartupError::MissingTable(table)));
        }
        let present = self.table_columns(table).await.map_err(|_| ())?;
        let declared = REQUIRED_TABLES
            .iter()
            .find(|entry| entry.name == table)
            .ok_or(())?;
        for column in declared.columns {
            if !present.iter().any(|name| name == *column) {
                return Ok(Some(SqliteStartupError::MissingColumn(table, column)));
            }
        }
        Ok(None)
    }

    /// 元数据确认列存在时跑一次零行查询：查询失败是读错误，不能当作缺列吞掉。
    async fn optional_column_available(
        &self,
        table: &'static str,
        column: &'static str,
        metadata_columns: &[String],
    ) -> Result<bool, SqliteStartupError> {
        if !metadata_columns.iter().any(|name| name == column) {
            return Ok(false);
        }
        sqlx::query(sqlx::AssertSqlSafe(format!(
            "SELECT {column} FROM {table} LIMIT 0"
        )))
        .fetch_optional(&self.pool)
        .await
        .map(|_| true)
        .map_err(|_| SqliteStartupError::Unreadable)
    }

    async fn probe_table_optional_column(
        &self,
        table: &'static str,
        column: &'static str,
    ) -> Result<bool, SqliteStartupError> {
        let metadata_columns = self.table_columns(table).await?;
        self.optional_column_available(table, column, &metadata_columns)
            .await
    }

    /// 可选列探测：真缺可选列仍按缺席（旧库兼容）；元数据不可读或列存在但查询失败归读不出来并启动失败。
    pub async fn probe_optional_columns(&mut self) -> Result<(), SqliteStartupError> {
        let mut columns = OptionalColumns::default();
        let key_metadata = self.table_columns("virtual_keys").await?;
        let slots = [
            &mut columns.default_project_id,
            &mut columns.default_application_id,
            &mut columns.default_tool_id,
            &mut columns.expires_at,
            &mut columns.allowed_models,
            &mut columns.blocked,
        ];
        for (slot, (column, _)) in slots.into_iter().zip(OPTIONAL_KEY_COLUMNS.iter()) {
            *slot = self
                .optional_column_available("virtual_keys", column, &key_metadata)
                .await?;
        }
        columns.team_models = self.probe_table_optional_column("teams", "models").await?;
        columns.project_models = self
            .probe_table_optional_column("projects", "models")
            .await?;
        columns.org_models = self
            .probe_table_optional_column("organizations", "models")
            .await?;
        self.optional_columns = columns;
        Ok(())
    }

    /// 启动探测：先确认库能读，再逐表零行查询确认表与必需列齐全。
    ///
    /// 逐表查询失败后按只读结构元数据复核归类：元数据不可读或齐全仍失败归读不出来；
    /// 确认缺表/缺列才报结构不对并点第一个缺失项，不解析驱动错误文案。
    pub async fn probe_schema(&self) -> Result<(), SqliteStartupError> {
        sqlx::query("SELECT count(*) FROM sqlite_master")
            .fetch_optional(&self.pool)
            .await
            .map_err(|_| SqliteStartupError::Unreadable)?;
        for (table, sql) in REQUIRED_QUERIES {
            if sqlx::query(sql).fetch_optional(&self.pool).await.is_ok() {
                continue;
            }
            match self.required_metadata_problem(table).await {
                Ok(Some(problem)) => return Err(problem),
                Ok(None) | Err(()) => return Err(SqliteStartupError::Unreadable),
            }
        }
        Ok(())
    }
}

fn text(row: &SqliteRow, column: &str) -> Result<Option<String>, StoreUnavailable> {
    row.try_get::<Option<String>, _>(column)
        .map_err(|_| StoreUnavailable)
}

fn flag(row: &SqliteRow, column: &str) -> Result<Option<bool>, StoreUnavailable> {
    row.try_get::<Option<i64>, _>(column)
        .map(|v| v.map(|n| n != 0))
        .map_err(|_| StoreUnavailable)
}

fn required<T>(value: Option<T>) -> Result<T, StoreUnavailable> {
    value.ok_or(StoreUnavailable)
}

fn optional_flag(row: &SqliteRow, column: &str) -> Result<Option<bool>, StoreUnavailable> {
    match row.try_get::<Option<i64>, _>(column) {
        Ok(value) => Ok(value.map(|n| n != 0)),
        Err(sqlx::Error::ColumnNotFound(_)) => Ok(None),
        Err(_) => Err(StoreUnavailable),
    }
}

fn optional_text(row: &SqliteRow, column: &str) -> Result<Option<String>, StoreUnavailable> {
    match row.try_get::<Option<String>, _>(column) {
        Ok(value) => Ok(value),
        Err(sqlx::Error::ColumnNotFound(_)) => Ok(None),
        Err(_) => Err(StoreUnavailable),
    }
}

/// 按密钥声明的归属引用逐项取回主体事实、候选组织与成员关系记录。
///
/// 只做取数：不预选有效组织、不判断成员关系是否必需、不对空值或可缺列折叠业务默认。
/// 必需列缺失或为空按存储不可用失败关闭；可缺列或可空标志只交回无值。
async fn load_subject_facts(
    pool: &SqlitePool,
    key: &KeyFacts,
    columns: OptionalColumns,
) -> Result<IdentityFacts, StoreUnavailable> {
    let team = match key.team_ref.as_deref() {
        Some(id) => {
            let sql = if columns.team_models {
                "SELECT id, tenant_id, organization_id, enabled, models FROM teams WHERE id = ?1"
            } else {
                "SELECT id, tenant_id, organization_id, enabled, NULL AS models FROM teams WHERE id = ?1"
            };
            sqlx::query(sql)
                .bind(id)
                .fetch_optional(pool)
                .await
                .map_err(|_| StoreUnavailable)?
                .map(|row| {
                    Ok::<TeamFact, StoreUnavailable>(TeamFact {
                        id: required(text(&row, "id")?)?,
                        tenant: required(text(&row, "tenant_id")?)?,
                        organization_ref: text(&row, "organization_id")?,
                        active: required(flag(&row, "enabled")?)?,
                        model_limit_raw: optional_text(&row, "models")?,
                    })
                })
                .transpose()?
        }
        None => None,
    };
    let project = match key.project_ref.as_deref() {
        Some(id) => {
            let sql = if columns.project_models {
                "SELECT id, tenant_id, team_id, enabled, models FROM projects WHERE id = ?1"
            } else {
                "SELECT id, tenant_id, team_id, enabled, NULL AS models FROM projects WHERE id = ?1"
            };
            sqlx::query(sql)
                .bind(id)
                .fetch_optional(pool)
                .await
                .map_err(|_| StoreUnavailable)?
                .map(|row| {
                    Ok::<ProjectFact, StoreUnavailable>(ProjectFact {
                        id: required(text(&row, "id")?)?,
                        tenant: required(text(&row, "tenant_id")?)?,
                        team_ref: text(&row, "team_id")?,
                        active: required(flag(&row, "enabled")?)?,
                        model_limit_raw: optional_text(&row, "models")?,
                    })
                })
                .transpose()?
        }
        None => None,
    };
    let user = match key.user_ref.as_deref() {
        Some(id) => sqlx::query("SELECT id, tenant_id, enabled, status FROM users WHERE id = ?1")
            .bind(id)
            .fetch_optional(pool)
            .await
            .map_err(|_| StoreUnavailable)?
            .map(|row| {
                Ok::<UserFact, StoreUnavailable>(UserFact {
                    id: required(text(&row, "id")?)?,
                    tenant: required(text(&row, "tenant_id")?)?,
                    active: required(flag(&row, "enabled")?)?,
                    account_state_raw: required(text(&row, "status")?)?,
                })
            })
            .transpose()?,
        None => None,
    };
    let agent = match key.agent_ref.as_deref() {
        Some(id) => {
            sqlx::query("SELECT id, tenant_id, enabled, kill_switch FROM agents WHERE id = ?1")
                .bind(id)
                .fetch_optional(pool)
                .await
                .map_err(|_| StoreUnavailable)?
                .map(|row| {
                    Ok::<AgentFact, StoreUnavailable>(AgentFact {
                        id: required(text(&row, "id")?)?,
                        tenant: required(text(&row, "tenant_id")?)?,
                        active: required(flag(&row, "enabled")?)?,
                        stop_switch: flag(&row, "kill_switch")?,
                    })
                })
                .transpose()?
        }
        None => None,
    };
    // 候选组织引用：密钥声明的组织引用与团队声明的组织引用，去重后逐项取回，不预选。
    let mut candidate_refs: Vec<String> = Vec::new();
    if let Some(id) = key.organization_ref.as_deref() {
        candidate_refs.push(id.to_string());
    }
    if let Some(id) = team
        .as_ref()
        .and_then(|team| team.organization_ref.as_deref())
    {
        if !candidate_refs.iter().any(|known| known == id) {
            candidate_refs.push(id.to_string());
        }
    }
    let mut candidate_organizations = Vec::new();
    for id in &candidate_refs {
        let sql = if columns.org_models {
            "SELECT id, tenant_id, kind, enabled, models FROM organizations WHERE id = ?1"
        } else {
            "SELECT id, tenant_id, kind, enabled, NULL AS models FROM organizations WHERE id = ?1"
        };
        let found = sqlx::query(sql)
            .bind(id)
            .fetch_optional(pool)
            .await
            .map_err(|_| StoreUnavailable)?
            .map(|row| {
                Ok::<OrganizationFact, StoreUnavailable>(OrganizationFact {
                    id: required(text(&row, "id")?)?,
                    tenant: required(text(&row, "tenant_id")?)?,
                    org_type_raw: required(text(&row, "kind")?)?,
                    active: required(flag(&row, "enabled")?)?,
                    model_limit_raw: optional_text(&row, "models")?,
                })
            })
            .transpose()?;
        if let Some(organization) = found {
            candidate_organizations.push(organization);
        }
    }
    // 组织成员关系：已声明用户 × 各候选组织，逐项取回，不判断是否必需。
    let mut org_membership_records = Vec::new();
    if let Some(user) = key.user_ref.as_deref() {
        for org in &candidate_refs {
            let record = sqlx::query(
                "SELECT enabled FROM organization_memberships WHERE user_id = ?1 AND organization_id = ?2",
            )
            .bind(user)
            .bind(org)
            .fetch_optional(pool)
            .await
            .map_err(|_| StoreUnavailable)?
            .map(|row| {
                Ok::<OrgMembershipFact, StoreUnavailable>(OrgMembershipFact {
                    organization_ref: org.clone(),
                    active: required(flag(&row, "enabled")?)?,
                })
            })
            .transpose()?;
            if let Some(record) = record {
                org_membership_records.push(record);
            }
        }
    }
    // 团队成员关系：已声明团队 × 已声明用户，逐项取回，不判断是否必需。
    let mut team_membership_records = Vec::new();
    if let (Some(team_id), Some(user_id)) = (key.team_ref.as_deref(), key.user_ref.as_deref()) {
        let record =
            sqlx::query("SELECT enabled FROM team_memberships WHERE team_id = ?1 AND user_id = ?2")
                .bind(team_id)
                .bind(user_id)
                .fetch_optional(pool)
                .await
                .map_err(|_| StoreUnavailable)?
                .map(|row| {
                    Ok::<TeamMembershipFact, StoreUnavailable>(TeamMembershipFact {
                        team_ref: team_id.to_string(),
                        active: required(flag(&row, "enabled")?)?,
                    })
                })
                .transpose()?;
        if let Some(record) = record {
            team_membership_records.push(record);
        }
    }
    Ok(IdentityFacts {
        key: None,
        subject: Some(SubjectFacts {
            user,
            team,
            project,
            agent,
            org_membership_records,
            team_membership_records,
        }),
        candidate_organizations,
    })
}

impl KeyStore for SqliteKeyStore {
    fn load<'a>(&'a self, query_digest: &'a str) -> StoreFuture<'a, IdentityFacts> {
        Box::pin(async move {
            let Some(row) = sqlx::query(sqlx::AssertSqlSafe(load_sql(self.optional_columns)))
                .bind(query_digest)
                .fetch_optional(&self.pool)
                .await
                .map_err(|_| StoreUnavailable)?
            else {
                return Ok(IdentityFacts::default());
            };

            let key = KeyFacts {
                id: required(text(&row, "k_id")?)?,
                tenant: required(text(&row, "k_tenant")?)?,
                query_digest: required(text(&row, "k_hash")?)?,
                active: required(flag(&row, "k_enabled")?)?,
                banned: optional_flag(&row, "k_blocked")?,
                expiry_raw: optional_text(&row, "k_expires_at")?,
                model_allowlist_raw: optional_text(&row, "k_allowed_models")?,
                default_project_ref: optional_text(&row, "k_project")?,
                default_application_ref: optional_text(&row, "k_application")?,
                default_tool_ref: optional_text(&row, "k_tool")?,
                user_ref: optional_text(&row, "k_own_user")?,
                organization_ref: optional_text(&row, "k_own_org")?,
                team_ref: optional_text(&row, "k_own_team")?,
                project_ref: optional_text(&row, "k_own_project")?,
                agent_ref: optional_text(&row, "k_own_agent")?,
                service_account: optional_flag(&row, "k_service_account")?,
            };
            let mut facts = load_subject_facts(&self.pool, &key, self.optional_columns).await?;
            facts.key = Some(key);
            Ok(facts)
        })
    }
}

/// 主题1 当前的 SQLite 解析器。
pub type SqliteKeyResolver = KeyResolver<SqliteKeyStore>;

impl SqliteKeyResolver {
    /// 打开 key 库并探测表结构，连同「可选列各在不在」一起交回装配点。
    pub async fn open(path: &Path) -> Result<(Self, OptionalColumns), SqliteStartupError> {
        let mut store = SqliteKeyStore::open_read_only(path).await?;
        store.probe_schema().await?;
        store.probe_optional_columns().await?;
        let optional_columns = store.optional_columns;
        Ok((Self::new(store), optional_columns))
    }
}

/// 启动能力快照：把可选列探测结果按既有 JSON 字段原样交出去。
fn capability_snapshot(columns: OptionalColumns) -> CapabilitySnapshot {
    CapabilitySnapshot::new(serde_json::json!({
        "default_project_id": columns.default_project_id,
        "default_application_id": columns.default_application_id,
        "default_tool_id": columns.default_tool_id,
        "expires_at": columns.expires_at,
        "allowed_models": columns.allowed_models,
        "blocked": columns.blocked,
    }))
}

/// SQLite 结构报告来源：现查库结构，并附启动时能力快照（启动后加列不改变快照）。
struct SqliteSchemaSource {
    path: PathBuf,
    snapshot: CapabilitySnapshot,
}

impl SchemaSource for SqliteSchemaSource {
    fn inspect<'a>(&'a self) -> SchemaFuture<'a> {
        Box::pin(async move {
            let mut report = crate::schema::inspect(&self.path, &REQUIRED_TABLES).await;
            report.gateway_sees = Some(self.snapshot.clone());
            report
        })
    }
}

/// SQLite 生命周期适配器：打开只读库、探测结构，把解析器、能力快照与结构报告来源交给装配点。
pub(crate) struct SqliteStoreAdapter {
    path: PathBuf,
}

impl SqliteStoreAdapter {
    pub(crate) fn new(path: PathBuf) -> Self {
        Self { path }
    }
}

impl StoreAdapter for SqliteStoreAdapter {
    fn open(&self) -> StartupFuture<'_> {
        Box::pin(async move {
            let (resolver, columns) = SqliteKeyResolver::open(&self.path)
                .await
                .map_err(StartupFailure::from)?;
            let capabilities = capability_snapshot(columns);
            Ok(OpenedStore {
                resolver: Arc::new(resolver),
                capabilities: Some(capabilities.clone()),
                schema: Some(Arc::new(SqliteSchemaSource {
                    path: self.path.clone(),
                    snapshot: capabilities,
                })),
            })
        })
    }
}

/// SQLite 存储的配置描述符：独占自己的连接项元数据、读取、trim 与校验。
pub(crate) struct SqliteConfigDescriptor;

/// SQLite 连接项元数据（对外清单口径不变：`required=false`、`secret=false`）。
const SQLITE_PATH_ITEM: EnvItem = EnvItem {
    name: "GATEWAY_KEYS_SQLITE_PATH",
    description: "密钥库路径；GATEWAY_KEYS_STORE 为 sqlite 时必需",
    required: false,
    secret: false,
};

static SQLITE_PATH_ITEMS: [EnvItem; 1] = [SQLITE_PATH_ITEM];

impl StoreConfigDescriptor for SqliteConfigDescriptor {
    fn id(&self) -> &'static str {
        "sqlite"
    }

    fn connection_items(&self) -> &'static [EnvItem] {
        &SQLITE_PATH_ITEMS
    }

    fn parse_connection(
        &self,
        get: &dyn Fn(&'static str) -> Result<String, std::env::VarError>,
    ) -> Result<KeysStoreConnection, StoreConfigError> {
        let raw = match get(SQLITE_PATH_ITEM.name) {
            Ok(value) => value,
            Err(std::env::VarError::NotPresent) => {
                return Err(StoreConfigError::new(format!(
                    "{} is required but not set",
                    SQLITE_PATH_ITEM.name
                )))
            }
            Err(std::env::VarError::NotUnicode(_)) => {
                return Err(StoreConfigError::new(format!(
                    "{} is required to be a non-empty value",
                    SQLITE_PATH_ITEM.name
                )))
            }
        };
        let value = raw.trim();
        if value.is_empty() {
            return Err(StoreConfigError::new(format!(
                "{} is required to be a non-empty value",
                SQLITE_PATH_ITEM.name
            )));
        }
        Ok(KeysStoreConnection::new(vec![(
            SQLITE_PATH_ITEM.name,
            value.to_string(),
        )]))
    }

    fn selection(&self, connection: &KeysStoreConnection) -> StoreSelection {
        match connection.value(SQLITE_PATH_ITEM.name) {
            Some(path) => {
                StoreSelection::Adapter(Arc::new(SqliteStoreAdapter::new(PathBuf::from(path))))
            }
            None => StoreSelection::Unconfigured,
        }
    }
}

impl From<SqliteStartupError> for StartupFailure {
    fn from(error: SqliteStartupError) -> Self {
        let (kind, structure) = match error {
            SqliteStartupError::Open => (StartupFailureKind::Open, None),
            SqliteStartupError::Unreadable => (StartupFailureKind::Unreadable, None),
            SqliteStartupError::MissingTable(table) => {
                (StartupFailureKind::Schema, Some(table.to_string()))
            }
            SqliteStartupError::MissingColumn(table, column) => (
                StartupFailureKind::Schema,
                Some(format!("{table}.{column}")),
            ),
        };
        Self {
            kind,
            structure,
            message: error.to_string(),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    // 启动失败三类文案（#309 设计 A1/A2/A3）：只含配置项名与静态表/列名。
    const OPEN_ERROR: &str =
        "GATEWAY_KEYS_SQLITE_PATH cannot be opened as a read-only SQLite database";
    const UNREADABLE_ERROR: &str = "GATEWAY_KEYS_SQLITE_PATH cannot be read by a read-only connection (the database may be locked, corrupted or truncated, may not be a valid SQLite database, or a read failed with an I/O or read-only error; for a WAL database this also happens when the -wal/-shm files are absent and the directory is not writable)";

    /// 失败路径也要自清临时库文件。
    struct RemoveFileOnDrop(PathBuf);

    impl Drop for RemoveFileOnDrop {
        fn drop(&mut self) {
            let _ = std::fs::remove_file(&self.0);
        }
    }

    async fn drop_table(path: &Path, table: &str) {
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect_with(SqliteConnectOptions::new().filename(path))
            .await
            .expect("open fixture");
        sqlx::query(sqlx::AssertSqlSafe(format!("DROP TABLE {table}")))
            .execute(&pool)
            .await
            .expect("drop table");
        pool.close().await;
    }

    async fn drop_column(path: &Path, table: &str, column: &str) {
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect_with(SqliteConnectOptions::new().filename(path))
            .await
            .expect("open fixture");
        sqlx::query(sqlx::AssertSqlSafe(format!(
            "ALTER TABLE {table} DROP COLUMN {column}"
        )))
        .execute(&pool)
        .await
        .expect("drop column");
        pool.close().await;
    }

    /// 走公开入口 `open` 取失败文案，不依赖错误枚举的内部形状。
    async fn open_error_text(path: &Path) -> String {
        match SqliteKeyResolver::open(path).await {
            Ok(_) => panic!("must fail: {}", path.display()),
            Err(err) => err.to_string(),
        }
    }

    #[tokio::test]
    async fn startup_error_names_own_variable_and_table_only() {
        let open = SqliteStartupError::Open.to_string();
        assert_eq!(open, OPEN_ERROR);
        assert!(open.contains("GATEWAY_KEYS_SQLITE_PATH"), "{open}");
        assert!(!open.contains("GATEWAY_KEYS_DB"), "{open}");

        let path = attribution_db(&[], None).await;
        let _guard = RemoveFileOnDrop(path.clone());
        drop_table(&path, "users").await;
        let schema = open_error_text(&path).await;
        assert_eq!(
            schema,
            "GATEWAY_KEYS_SQLITE_PATH is missing a required table `users`"
        );
        assert!(!schema.contains("GATEWAY_KEYS_DB"), "{schema}");
    }

    /// A2 文案不得出现缺表/缺列提示。
    ///
    /// 已审定稿 A2 含 `writable`（内含子串 `table`），不能用裸子串禁止；改为词边界语义检查：
    /// 独立词 `table`/`tables`/`column`/`columns` 与 `missing` 均不得出现，`writable` 不命中。
    fn contains_missing_schema_hint(text: &str) -> bool {
        let lower = text.to_lowercase();
        if lower.contains("missing") {
            return true;
        }
        lower
            .split(|c: char| !c.is_ascii_alphanumeric() && c != '_')
            .any(|token| matches!(token, "table" | "tables" | "column" | "columns"))
    }

    #[tokio::test]
    async fn unreadable_error_is_distinct_from_schema_error() {
        let garbage = std::env::temp_dir().join(format!(
            "aigateway-309-garbage-{}.db",
            uuid::Uuid::new_v4().simple()
        ));
        let _garbage_guard = RemoveFileOnDrop(garbage.clone());
        std::fs::write(&garbage, "agw-309-not-a-sqlite-sentinel").expect("write garbage");

        let unreadable = open_error_text(&garbage).await;
        assert_eq!(unreadable, UNREADABLE_ERROR);
        assert!(
            unreadable.contains("GATEWAY_KEYS_SQLITE_PATH"),
            "{unreadable}"
        );
        assert!(unreadable.contains("cannot be read"), "{unreadable}");
        assert!(!contains_missing_schema_hint(&unreadable), "{unreadable}");
        assert!(!unreadable.contains("cannot be opened"), "{unreadable}");

        let path = attribution_db(&[], None).await;
        let _guard = RemoveFileOnDrop(path.clone());
        drop_table(&path, "users").await;
        let schema = open_error_text(&path).await;
        assert_eq!(
            schema,
            "GATEWAY_KEYS_SQLITE_PATH is missing a required table `users`"
        );
        assert!(!schema.contains("cannot be read"), "{schema}");
        assert!(!schema.contains("cannot be opened"), "{schema}");
        assert_ne!(unreadable, schema);
    }

    use crate::identity::port::{IdentityFacts, KeyStore};
    use crate::identity::query_digest;
    use sqlx::sqlite::SqliteConnectOptions;
    use std::path::PathBuf;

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
        for sql in [
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)",
            "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
            "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
            "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, enabled INTEGER NOT NULL)",
            "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
            "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, enabled INTEGER NOT NULL)",
            "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
            "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0)",
        ] {
            sqlx::query(sql).execute(&pool).await.expect("create table");
        }
        for column in columns {
            sqlx::query(sqlx::AssertSqlSafe(format!(
                "ALTER TABLE virtual_keys ADD COLUMN {column} TEXT"
            )))
            .execute(&pool)
            .await
            .expect("add optional column");
        }
        for seed in [
            "INSERT INTO organizations VALUES ('o1','t1','internal',1)",
            "INSERT INTO users VALUES ('u1','t1',1,'active')",
            "INSERT INTO organization_memberships VALUES ('u1','o1',1)",
            "INSERT INTO teams VALUES ('tm1','t1','o1',1)",
            "INSERT INTO team_memberships VALUES ('tm1','u1',1)",
            "INSERT INTO projects VALUES ('p1','t1','tm1',1)",
            "INSERT INTO agents VALUES ('a1','t1',1,0)",
        ] {
            sqlx::query(seed).execute(&pool).await.expect("seed");
        }
        sqlx::query("INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id) VALUES ('k1','t1',?1,1,'u1','o1')")
            .bind(query_digest(b"plain"))
            .execute(&pool)
            .await
            .expect("seed key");
        if let Some((project, application, tool)) = values {
            for (column, value) in [
                ("default_project_id", project),
                ("default_application_id", application),
                ("default_tool_id", tool),
            ] {
                if columns.contains(&column) {
                    sqlx::query(sqlx::AssertSqlSafe(format!(
                        "UPDATE virtual_keys SET {column}=?1 WHERE id='k1'"
                    )))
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

    async fn open_and_load(path: &Path) -> (OptionalColumns, IdentityFacts) {
        let (resolver, columns) = SqliteKeyResolver::open(path)
            .await
            .expect("open read-only resolver");
        let facts = resolver
            .store
            .load(&query_digest(b"plain"))
            .await
            .expect("load");
        let _ = std::fs::remove_file(path);
        (columns, facts)
    }

    const ALL_OPTIONAL_COLUMNS: &[&str] = &[
        "default_project_id",
        "default_application_id",
        "default_tool_id",
        "expires_at",
        "allowed_models",
        "blocked",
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
                allowed_models: true,
                blocked: true,
                team_models: false,
                project_models: false,
                org_models: false,
            }
        );
        let key = rows.key.expect("key facts");
        assert_eq!(key.default_project_ref.as_deref(), Some("proj-1"));
        assert_eq!(key.default_application_ref.as_deref(), Some("app-1"));
        assert_eq!(key.default_tool_ref.as_deref(), Some("tool-1"));
        assert_eq!(key.expiry_raw.as_deref(), Some("2999-12-31T23:59:59Z"));
    }

    #[tokio::test]
    async fn missing_optional_columns_read_as_absent() {
        let path = attribution_db(&[], None).await;
        let (columns, rows) = open_and_load(&path).await;
        assert_eq!(columns, OptionalColumns::default());
        let key = rows.key.expect("key facts");
        assert_eq!(key.default_project_ref, None);
        assert_eq!(key.expiry_raw, None);
    }

    #[tokio::test]
    async fn null_optional_columns_read_as_absent() {
        let path = attribution_db(ALL_OPTIONAL_COLUMNS, None).await;
        let (columns, rows) = open_and_load(&path).await;
        assert!(columns.expires_at);
        let key = rows.key.expect("key facts");
        assert_eq!(key.default_project_ref, None);
        assert_eq!(key.expiry_raw, None);
    }

    #[tokio::test]
    async fn partial_attribution_column_is_read_independently() {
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
        let key = rows.key.expect("key facts");
        assert_eq!(key.default_project_ref.as_deref(), Some("proj-1"));
        assert_eq!(key.default_application_ref, None);
        assert_eq!(key.expiry_raw, None);
    }

    #[tokio::test]
    async fn expires_at_column_is_probed_and_read_on_its_own() {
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
        let key = rows.key.expect("key facts");
        let expiry = key.expiry_raw.as_deref();
        assert_eq!(expiry, Some("2000-01-01T00:00:00Z"));
        assert_eq!(key.default_project_ref, None);
    }

    #[test]
    fn load_sql_never_references_absent_optional_columns() {
        let legacy = load_sql(OptionalColumns::default());
        assert!(!legacy.contains("default_project_id"), "{legacy}");
        assert!(!legacy.contains(".expires_at"), "{legacy}");
        assert!(legacy.contains("NULL AS k_project"), "{legacy}");
        let modern = load_sql(OptionalColumns {
            default_project_id: true,
            default_application_id: true,
            default_tool_id: true,
            expires_at: true,
            allowed_models: true,
            blocked: true,
            team_models: false,
            project_models: false,
            org_models: false,
        });
        assert!(modern.contains("k.expires_at AS k_expires_at"), "{modern}");
        assert!(modern.contains("k.user_id AS k_own_user"), "{modern}");
        assert!(!modern.contains("subject_id"), "{modern}");
        assert!(!modern.contains("subjects"), "{modern}");
        for sql in [&legacy, &modern] {
            assert!(sql.contains("k.key_hash AS k_hash"), "{sql}");
            for alias in ["k_project", "k_application", "k_tool", "k_expires_at"] {
                assert_eq!(sql.matches(alias).count(), 1, "{alias} in {sql}");
            }
        }
    }

    #[tokio::test]
    async fn load_reads_new_model_related_rows() {
        let path = attribution_db(&[], None).await;
        let (_, rows) = open_and_load(&path).await;
        let key = rows.key.expect("key facts");
        assert_eq!(key.user_ref.as_deref(), Some("u1"));
        assert_eq!(key.organization_ref.as_deref(), Some("o1"));
        let subject = rows.subject.expect("subject facts");
        assert_eq!(subject.user.expect("user").id, "u1");
        assert!(subject.org_membership_records[0].active);
        assert_eq!(rows.candidate_organizations[0].id, "o1");
    }

    #[tokio::test]
    async fn probe_schema_rejects_missing_required_table_or_column() {
        let path = attribution_db(&[], None).await;
        let _guard = RemoveFileOnDrop(path.clone());
        drop_table(&path, "agents").await;
        assert_eq!(
            open_error_text(&path).await,
            "GATEWAY_KEYS_SQLITE_PATH is missing a required table `agents`"
        );

        let column_path = attribution_db(&[], None).await;
        let _column_guard = RemoveFileOnDrop(column_path.clone());
        drop_column(&column_path, "agents", "kill_switch").await;
        assert_eq!(
            open_error_text(&column_path).await,
            "GATEWAY_KEYS_SQLITE_PATH is missing a required column `agents.kill_switch`"
        );
    }
}

#[cfg(test)]
mod schema_drift_tests {
    use super::*;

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
