use std::path::{Path, PathBuf};

use sqlx::Row;

use super::engine::*;
use super::spec::*;
use super::store::*;
use super::usage_rebuild::*;

/// 登记库的权威形状：仓库里的建表脚本。
const REGISTRY_SCHEMA: &str = include_str!("../../registry-schema.sql");

/// 建表脚本里某张表的列名（按声明顺序）。
fn schema_file_columns(sql: &str, table: &str) -> Vec<String> {
    let marker = format!("CREATE TABLE IF NOT EXISTS {table} (");
    let rest = sql
        .split(&marker)
        .nth(1)
        .unwrap_or_else(|| panic!("{table} 不在 registry-schema.sql 里"));
    let mut columns = Vec::new();
    for line in rest.lines() {
        let trimmed = line.trim();
        if trimmed.starts_with(')') {
            break;
        }
        if trimmed.is_empty() || trimmed.starts_with("--") {
            continue;
        }
        if let Some(name) = trimmed.split_whitespace().next() {
            columns.push(name.to_string());
        }
    }
    columns
}

/// 迁移测试临时目录：离开作用域自动删除，失败/早退也清理，避免在系统 TMPDIR 留下大量目录。
struct TempDirGuard(PathBuf);

impl std::ops::Deref for TempDirGuard {
    type Target = Path;
    fn deref(&self) -> &Path {
        &self.0
    }
}

impl Drop for TempDirGuard {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn temp_store(tag: &str) -> (TempDirGuard, PathBuf) {
    let dir = std::env::temp_dir().join(format!(
        "m13-migrate-{tag}-{}",
        uuid::Uuid::new_v4().simple()
    ));
    std::fs::create_dir_all(&dir).expect("建临时目录");
    let path = dir.join("store.db");
    std::fs::File::create(&path).expect("建空库文件");
    (TempDirGuard(dir), path)
}

fn store(name: &'static str, path: &Path, migrations: &'static [Migration]) -> Store {
    Store {
        name,
        path: path.to_path_buf(),
        migrations,
    }
}

async fn columns_of(path: &Path, table: &str) -> Vec<String> {
    let pool = open(path, true).await.expect("只读打开");
    let mut conn = pool.acquire().await.expect("取连接");
    let columns = column_names(&mut conn, table).await.expect("读列");
    drop(conn);
    pool.close().await;
    columns
}

async fn tables_of(path: &Path) -> Vec<String> {
    let pool = open(path, true).await.expect("只读打开");
    let rows = sqlx::query("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")
        .fetch_all(&pool)
        .await
        .expect("读表");
    let names = rows
        .iter()
        .filter_map(|row| row.try_get::<String, _>("name").ok())
        .collect();
    pool.close().await;
    names
}

async fn exec(path: &Path, sql: &str) {
    let pool = open(path, false).await.expect("打开");
    sqlx::query(sqlx::AssertSqlSafe(sql))
        .execute(&pool)
        .await
        .expect("执行");
    pool.close().await;
}

/// 全新登记库：迁移完的列集合与建表脚本逐列一致（这是防漂移的那把尺子）。
#[tokio::test]
async fn fresh_registry_matches_the_schema_file() {
    let (_dir, path) = temp_store("fresh-registry");
    let report = run_store(&store("registry", &path, REGISTRY), false, None).await;
    assert!(report.ok, "{report:?}");
    assert_eq!(report.before_version, 0);
    assert_eq!(report.after_version, 13);
    assert_eq!(report.applied.len(), 13);
    for table in ["providers", "endpoints", "settings"] {
        assert_eq!(
            columns_of(&path, table).await,
            schema_file_columns(REGISTRY_SCHEMA, table),
            "{table} 的列与 registry-schema.sql 不一致"
        );
    }
    let tables = tables_of(&path).await;
    assert!(tables.contains(&"admin_changes".to_string()), "{tables:?}");
    assert!(
        tables.contains(&"schema_migrations".to_string()),
        "{tables:?}"
    );
    assert!(!tables.contains(&"model_prices".to_string()), "{tables:?}");
}

/// 全新身份库与用量库：列集合与管理面建库脚本、`usage::sink` 的 DDL 一致。
#[tokio::test]
async fn fresh_keys_and_usage_match_the_expected_columns() {
    let (_dir, keys) = temp_store("fresh-keys");
    let keys_report = run_store(&store("keys", &keys, KEYS), false, None).await;
    assert!(keys_report.ok, "{keys_report:?}");
    assert_eq!(keys_report.after_version, 14);
    assert_eq!(
        columns_of(&keys, "organizations").await,
        [
            "id",
            "tenant_id",
            "kind",
            "enabled",
            "name",
            "cost_center",
            "contact_name",
            "contact_email",
            "models"
        ]
    );
    assert_eq!(
        columns_of(&keys, "dictionary_entries").await,
        ["kind", "id", "tenant_id", "name", "enabled"]
    );
    assert_eq!(
        columns_of(&keys, "virtual_keys").await,
        [
            "id",
            "tenant_id",
            "key_hash",
            "enabled",
            "default_project_id",
            "default_application_id",
            "default_tool_id",
            "expires_at",
            "key_prefix",
            "created_at",
            "note",
            "allowed_models",
            "user_id",
            "organization_id",
            "team_id",
            "project_id",
            "agent_id",
            "is_service_account",
            "metadata",
            "blocked",
            "key_alias",
        ]
    );
    assert_eq!(
        columns_of(&keys, "users").await,
        [
            "id",
            "tenant_id",
            "kind",
            "login_name",
            "display_name",
            "password_hash",
            "enabled",
            "status",
            "must_change_password",
            "user_role",
            "budget_id",
            "spend_micros",
            "last_login_at",
            "name",
            "created_by",
            "created_at",
            "updated_by",
            "updated_at"
        ]
    );
    assert_eq!(
        columns_of(&keys, "organization_memberships").await,
        [
            "user_id",
            "organization_id",
            "user_role",
            "enabled",
            "spend_micros",
            "budget_id",
            "created_by",
            "created_at",
            "updated_by",
            "updated_at"
        ]
    );
    assert_eq!(
        columns_of(&keys, "teams").await,
        [
            "id",
            "tenant_id",
            "organization_id",
            "name",
            "team_alias",
            "description",
            "enabled",
            "budget_id",
            "spend_micros",
            "models",
            "created_by",
            "created_at",
            "updated_by",
            "updated_at"
        ]
    );
    assert_eq!(
        columns_of(&keys, "team_memberships").await,
        [
            "team_id",
            "user_id",
            "role",
            "enabled",
            "spend_micros",
            "budget_id",
            "created_by",
            "created_at",
            "updated_by",
            "updated_at"
        ]
    );
    assert_eq!(
        columns_of(&keys, "projects").await,
        [
            "id",
            "tenant_id",
            "team_id",
            "project_alias",
            "name",
            "description",
            "enabled",
            "budget_id",
            "spend_micros",
            "models",
            "created_by",
            "created_at",
            "updated_by",
            "updated_at"
        ]
    );
    assert_eq!(
        columns_of(&keys, "agents").await,
        [
            "id",
            "tenant_id",
            "name",
            "enabled",
            "kill_switch",
            "metadata",
            "prompt",
            "budget_id",
            "spend_micros",
            "created_by",
            "created_at",
            "updated_by",
            "updated_at"
        ]
    );
    let (_usage_dir, usage) = temp_store("fresh-usage");
    let usage_report = run_store(&store("usage", &usage, USAGE), false, None).await;
    assert!(usage_report.ok, "{usage_report:?}");
    assert_eq!(usage_report.after_version, 10);
    assert_eq!(
        columns_of(&usage, "usage_events").await,
        [
            "request_id",
            "ts",
            "tenant_id",
            "virtual_key_id",
            "subject_kind",
            "subject_id",
            "org_id",
            "org_kind",
            "project_id",
            "project_source",
            "application_id",
            "application_source",
            "tool_id",
            "tool_source",
            "provider",
            "model",
            "endpoint_id",
            "status_code",
            "tokens_in",
            "tokens_out",
            "cached_tokens",
            "usage_state",
            "latency_ms",
            "ttft_ms",
            "user_id",
            "team_id",
            "agent_id",
            "mcp_tool_calls",
            "mcp_rounds",
            "upstream_attempts",
            "circuit_probe",
            "key_type",
            "key_project_id",
        ]
    );
    assert_eq!(
        columns_of(&usage, "usage_daily").await,
        [
            "day",
            "org_id",
            "org_kind",
            "project_id",
            "application_id",
            "virtual_key_id",
            "model",
            "provider",
            "endpoint_id",
            "status_code",
            "calls",
            "failed",
            "rejected",
            "tokens_in",
            "tokens_out",
            "cached_tokens",
            "not_captured",
            "last_ts",
            "user_id",
            "team_id",
            "agent_id",
        ]
    );
    assert_eq!(columns_of(&usage, "usage_meta").await, ["key", "value"]);
    assert_eq!(
        columns_of(&usage, "rejected_requests").await,
        [
            "id",
            "ts",
            "request_id",
            "path",
            "status_code",
            "reason",
            "key_prefix",
            "source_ip",
            "client_id",
            "detail",
            "organization_id",
        ],
        "用量库 v7 给 rejected_requests 补组织归属列"
    );
}

/// 用量库 v1（已有 usage_events）升到 v2：建 usage_daily 并从明细回填；重复迁移空操作。
#[tokio::test]
async fn usage_v2_backfills_daily_from_existing_events() {
    let (_dir, path) = temp_store("usage-v1");
    exec(
            &path,
            "CREATE TABLE usage_events (
               request_id     TEXT PRIMARY KEY,
               ts             TEXT NOT NULL,
               tenant_id      TEXT NOT NULL,
               virtual_key_id TEXT,
               subject_kind   TEXT,
               subject_id     TEXT,
               org_id         TEXT,
               org_kind       TEXT,
               project_id     TEXT,
               project_source TEXT,
               application_id TEXT,
               application_source TEXT,
               tool_id        TEXT,
               tool_source    TEXT,
               provider       TEXT,
               model          TEXT,
               endpoint_id    TEXT,
               status_code    INTEGER,
               tokens_in      INTEGER,
               tokens_out     INTEGER,
               cached_tokens  INTEGER,
               usage_state    TEXT,
               latency_ms     INTEGER,
               ttft_ms        INTEGER
             );
             INSERT INTO usage_events VALUES ('e1','2026-12-15T01:00:00Z','t1','k1','person','s1','o1','internal','p1',NULL,'a1',NULL,NULL,NULL,'ds','m1','ep1',200,10,5,1,'captured',100,NULL);
             INSERT INTO usage_events VALUES ('e2','2026-12-15T02:00:00Z','t1','k1','person','s1','o1','internal','p1',NULL,'a1',NULL,NULL,NULL,'ds','m1','ep1',500,NULL,NULL,NULL,'not_captured',120,NULL);",
        )
        .await;
    let report = run_store(&store("usage", &path, USAGE), false, None).await;
    assert!(report.ok, "{report:?}");
    assert_eq!(report.after_version, 10);
    let pool = open(&path, true).await.expect("只读打开");
    let rows = sqlx::query("SELECT * FROM usage_daily ORDER BY status_code")
        .fetch_all(&pool)
        .await
        .expect("读日汇总");
    assert_eq!(rows.len(), 2, "两个状态码各一行");
    let ok = &rows[0];
    assert_eq!(ok.get::<String, _>("day"), "2026-12-15");
    assert_eq!(ok.get::<i64, _>("calls"), 1);
    assert_eq!(ok.get::<i64, _>("tokens_in"), 10);
    let fail = &rows[1];
    assert_eq!(fail.get::<i64, _>("failed"), 1);
    assert_eq!(fail.get::<i64, _>("not_captured"), 1);
    pool.close().await;

    let again = run_store(&store("usage", &path, USAGE), false, None).await;
    assert!(again.ok, "{again:?}");
    assert!(again.pending.is_empty());
    assert!(again.applied.is_empty());
    assert_eq!(again.after_version, 10);
}

/// 用量迁移配合统计时区偏移：回填按偏移归日，meta 记录偏移；再迁一次不重算。
#[tokio::test]
async fn usage_daily_backfill_uses_the_configured_day_offset() {
    let (_dir, path) = temp_store("usage-offset");
    exec(
            &path,
            "CREATE TABLE usage_events (
               request_id TEXT PRIMARY KEY, ts TEXT NOT NULL, tenant_id TEXT NOT NULL,
               virtual_key_id TEXT, subject_kind TEXT, subject_id TEXT, org_id TEXT, org_kind TEXT,
               project_id TEXT, project_source TEXT, application_id TEXT, application_source TEXT,
               tool_id TEXT, tool_source TEXT, provider TEXT, model TEXT, endpoint_id TEXT,
               status_code INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
               usage_state TEXT, latency_ms INTEGER, ttft_ms INTEGER);
             INSERT INTO usage_events VALUES
               ('e1','2026-12-14T16:00:00Z','t1','k1','person','s1','o1','internal','',NULL,'',NULL,NULL,NULL,'ds','m1','ep1',200,10,5,1,'captured',100,NULL),
               ('e2','2026-12-14T15:59:59Z','t1','k1','person','s1','o1','internal','',NULL,'',NULL,NULL,NULL,'ds','m1','ep1',200,1,1,0,'captured',100,NULL);",
        )
        .await;
    let report = run_store_with(&store("usage", &path, USAGE), false, None, Some(480)).await;
    assert!(report.ok, "{report:?}");
    assert_eq!(report.after_version, 10);
    let pool = open(&path, true).await.expect("只读打开");
    let days: Vec<(String, i64)> = sqlx::query("SELECT day, calls FROM usage_daily ORDER BY day")
        .fetch_all(&pool)
        .await
        .expect("读日汇总")
        .iter()
        .map(|row| (row.get("day"), row.get("calls")))
        .collect();
    assert_eq!(
        days,
        vec![("2026-12-14".to_string(), 1), ("2026-12-15".to_string(), 1)]
    );
    let meta: String =
        sqlx::query_scalar("SELECT value FROM usage_meta WHERE key = 'day_offset_minutes'")
            .fetch_one(&pool)
            .await
            .expect("读 meta");
    assert_eq!(meta, "480");
    pool.close().await;

    let again = run_store_with(&store("usage", &path, USAGE), false, None, Some(480)).await;
    assert!(again.ok, "{again:?}");
    assert!(again.pending.is_empty());
}

/// 改时区后按新偏移重建日汇总：行归到新日期，meta 更新，重复重建幂等。
#[tokio::test]
async fn rebuild_daily_moves_rows_to_the_new_offset() {
    let (_dir, path) = temp_store("usage-rebuild");
    exec(
            &path,
            "CREATE TABLE usage_events (
               request_id TEXT PRIMARY KEY, ts TEXT NOT NULL, tenant_id TEXT NOT NULL,
               virtual_key_id TEXT, subject_kind TEXT, subject_id TEXT, org_id TEXT, org_kind TEXT,
               project_id TEXT, project_source TEXT, application_id TEXT, application_source TEXT,
               tool_id TEXT, tool_source TEXT, provider TEXT, model TEXT, endpoint_id TEXT,
               status_code INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
               usage_state TEXT, latency_ms INTEGER, ttft_ms INTEGER);
             INSERT INTO usage_events VALUES
               ('e1','2026-12-14T16:00:00Z','t1','k1','person','s1','o1','internal','',NULL,'',NULL,NULL,NULL,'ds','m1','ep1',200,10,5,1,'captured',100,NULL);",
        )
        .await;
    let report = run_store(&store("usage", &path, USAGE), false, None).await;
    assert!(report.ok, "{report:?}");
    let pool = open(&path, false).await.expect("打开");
    rebuild_usage_daily(&pool, 480).await.expect("重建");
    let day: String = sqlx::query_scalar("SELECT day FROM usage_daily")
        .fetch_one(&pool)
        .await
        .expect("读 day");
    assert_eq!(day, "2026-12-15");
    let meta: String =
        sqlx::query_scalar("SELECT value FROM usage_meta WHERE key = 'day_offset_minutes'")
            .fetch_one(&pool)
            .await
            .expect("读 meta");
    assert_eq!(meta, "480");
    let calls: i64 = sqlx::query_scalar("SELECT COALESCE(SUM(calls), 0) FROM usage_daily")
        .fetch_one(&pool)
        .await
        .expect("数 calls");
    assert_eq!(calls, 1);
    rebuild_usage_daily(&pool, 480).await.expect("重复重建");
    pool.close().await;
}

/// 只有核心列的老库：补齐缺的列，已有数据一行不动，重复跑是空操作。
#[tokio::test]
async fn legacy_store_is_completed_without_touching_rows() {
    let (_dir, path) = temp_store("legacy-keys");
    exec(
            &path,
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL);\
             CREATE TABLE subjects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, org_id TEXT NOT NULL, enabled INTEGER NOT NULL);\
             CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL);\
             INSERT INTO organizations VALUES ('o1', 't1', 'internal', 1);\
             INSERT INTO virtual_keys VALUES ('k1', 't1', 's1', 'hash-1', 1);",
        )
        .await;
    let report = run_store(&store("keys", &path, KEYS), false, None).await;
    assert!(report.ok, "{report:?}");
    assert_eq!(report.before_version, 0);
    assert_eq!(report.after_version, 14);
    assert_eq!(report.pending.len(), 14);
    assert_eq!(report.applied.len(), 14);
    // 老库的版本要全部补上：缺的列都到位。
    let keys_columns = columns_of(&path, "virtual_keys").await;
    for column in [
        "default_project_id",
        "expires_at",
        "key_prefix",
        "created_at",
        "note",
        "user_id",
        "organization_id",
        "team_id",
        "project_id",
        "agent_id",
        "is_service_account",
        "metadata",
    ] {
        assert!(
            keys_columns.contains(&column.to_string()),
            "缺列 {column}：{keys_columns:?}"
        );
    }
    // 已有行原样保留（迁移只加列）。
    let pool = open(&path, true).await.expect("只读打开");
    let row = sqlx::query("SELECT tenant_id, key_hash, enabled FROM virtual_keys WHERE id = 'k1'")
        .fetch_one(&pool)
        .await
        .expect("读老行");
    assert_eq!(row.get::<String, _>("key_hash"), "hash-1");
    assert_eq!(row.get::<i64, _>("enabled"), 1);
    assert!(!tables_of(&path).await.contains(&"subjects".to_string()));
    pool.close().await;

    // 再跑一次：空操作，不产生新备份。
    let again = run_store(&store("keys", &path, KEYS), false, None).await;
    assert!(again.ok, "{again:?}");
    assert!(again.pending.is_empty());
    assert!(again.applied.is_empty());
    assert!(again.backup.is_none());
    assert_eq!(again.after_version, 14);
}

/// 预览：一个字节都不写（连迁移记录表都不建）。
#[tokio::test]
async fn plan_mode_writes_nothing() {
    let (_dir, path) = temp_store("plan");
    exec(&path, "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL);").await;
    let before = std::fs::read(&path).expect("读文件");
    let report = run_store(&store("keys", &path, KEYS), true, None).await;
    assert!(report.ok, "{report:?}");
    assert_eq!(report.pending.len(), 14);
    assert!(report.applied.is_empty());
    assert!(report.backup.is_none());
    assert_eq!(
        std::fs::read(&path).expect("读文件"),
        before,
        "预览改动了库文件"
    );
    assert!(!tables_of(&path)
        .await
        .contains(&"schema_migrations".to_string()));
}

/// 备份目录不可用：报错、库一个字节不动。
#[tokio::test]
async fn backup_failure_leaves_the_store_untouched() {
    let (dir, path) = temp_store("backup-failure");
    exec(&path, "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL);").await;
    let before = std::fs::read(&path).expect("读文件");
    // 备份目录指到一个已存在的文件上：create_dir_all 必然失败。
    let blocker = dir.join("not-a-dir");
    std::fs::File::create(&blocker).expect("建占位文件");
    let report = run_store(&store("keys", &path, KEYS), false, Some(&blocker)).await;
    assert!(!report.ok);
    let error = report.error.clone().unwrap_or_default();
    assert!(error.contains("备份目录不可用"), "{error}");
    assert!(report.applied.is_empty());
    assert_eq!(
        std::fs::read(&path).expect("读文件"),
        before,
        "备份失败却改了库"
    );
    assert!(!tables_of(&path)
        .await
        .contains(&"schema_migrations".to_string()));
}

/// 某一步失败：整步回滚，库回到动手前的样子（版本与数据都没变），报告指名库与版本。
#[tokio::test]
async fn a_failing_step_rolls_back_and_names_the_version() {
    static BROKEN: &[Migration] = &[Migration {
        version: 1,
        name: "broken",
        steps: &[
            Step::Sql("CREATE TABLE half_done (id INTEGER)"),
            Step::Sql("THIS IS NOT SQL"),
        ],
    }];
    let (_dir, path) = temp_store("broken-step");
    exec(
            &path,
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL);\
             INSERT INTO organizations VALUES ('o1', 't1', 'internal', 1);",
        )
        .await;
    let report = run_store(&store("keys", &path, BROKEN), false, None).await;
    assert!(!report.ok);
    let error = report.error.clone().unwrap_or_default();
    assert!(error.contains("第 1 版"), "{error}");
    assert!(report.backup.is_some(), "动过库就必须有备份");
    // 逻辑等价：版本还是 0，建到一半的表不存在，老数据还在。
    assert_eq!(report.after_version, 0);
    let tables = tables_of(&path).await;
    assert!(!tables.contains(&"half_done".to_string()), "{tables:?}");
    assert!(
        !tables.contains(&"schema_migrations".to_string()),
        "{tables:?}"
    );
    let pool = open(&path, true).await.expect("只读打开");
    let count = sqlx::query_scalar::<_, i64>("SELECT COUNT(*) FROM organizations")
        .fetch_one(&pool)
        .await
        .expect("数行");
    pool.close().await;
    assert_eq!(count, 1, "失败后老数据不见了");
}

/// 还原函数本身：拿备份覆盖一个被改坏的文件，内容回到备份那一刻。
#[tokio::test]
async fn restore_backup_puts_the_snapshot_back() {
    let (_dir, path) = temp_store("restore");
    exec(
        &path,
        "CREATE TABLE t (id INTEGER); INSERT INTO t VALUES (1);",
    )
    .await;
    let pool = open(&path, false).await.expect("打开");
    let backup = backup_db(&pool, &path, None).await.expect("备份");
    pool.close().await;
    exec(&path, "INSERT INTO t VALUES (2);").await;
    restore_backup(&backup, &path).expect("还原");
    let pool = open(&path, true).await.expect("只读打开");
    let count = sqlx::query_scalar::<_, i64>("SELECT COUNT(*) FROM t")
        .fetch_one(&pool)
        .await
        .expect("数行");
    pool.close().await;
    assert_eq!(count, 1, "还原后应当只剩备份那一刻的那一行");
}

/// 版本比二进制新：拒绝、不改库、不降级。
#[tokio::test]
async fn a_newer_store_is_refused_without_touching_it() {
    let (_dir, path) = temp_store("newer");
    exec(
            &path,
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL);\
             INSERT INTO schema_migrations VALUES (15, 'from the future', '2030-01-01T00:00:00Z');",
        )
        .await;
    let before = std::fs::read(&path).expect("读文件");
    let report = run_store(&store("keys", &path, KEYS), false, None).await;
    assert!(!report.ok);
    let error = report.error.clone().unwrap_or_default();
    assert!(error.contains("比本二进制新"), "{error}");
    assert_eq!(std::fs::read(&path).expect("读文件"), before);
}

/// 库文件不存在：报错，不替人建库。
#[tokio::test]
async fn a_missing_store_is_reported_not_created() {
    let dir = std::env::temp_dir().join(format!(
        "m13-migrate-missing-{}",
        uuid::Uuid::new_v4().simple()
    ));
    std::fs::create_dir_all(&dir).expect("建目录");
    let dir = TempDirGuard(dir);
    let path = dir.join("absent.db");
    let report = run_store(&store("keys", &path, KEYS), false, None).await;
    assert!(!report.ok);
    assert!(report.error.clone().unwrap_or_default().contains("不存在"));
    assert!(!path.exists(), "不该替人建库");
}

/// 手工加过部分列的老库（M4.1 时期手抄过 ALTER 的那种）：迁移跳过已存在的列，不撞「duplicate column」。
#[tokio::test]
async fn a_store_with_some_columns_already_added_is_completed() {
    let (_dir, path) = temp_store("partial-keys");
    exec(
            &path,
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, name TEXT);\
             CREATE TABLE subjects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, org_id TEXT NOT NULL, enabled INTEGER NOT NULL);\
             CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, default_project_id TEXT, expires_at TEXT);",
        )
        .await;
    let report = run_store(&store("keys", &path, KEYS), false, None).await;
    assert!(report.ok, "{report:?}");
    assert_eq!(report.after_version, 14);
    let columns = columns_of(&path, "virtual_keys").await;
    for column in [
        "default_project_id",
        "default_application_id",
        "default_tool_id",
        "expires_at",
        "key_prefix",
        "created_at",
        "note",
        "user_id",
        "organization_id",
        "team_id",
        "project_id",
        "agent_id",
        "is_service_account",
        "metadata",
    ] {
        assert_eq!(
            columns.iter().filter(|name| *name == column).count(),
            1,
            "{column} 应当恰好一列：{columns:?}"
        );
    }
}

/// keys v7 回填：旧 subjects 拆成 users/agents，字典项目搬进 projects，密钥归属列按 subject 回填；
/// 旧表旧列保留，重复跑是空操作。
#[tokio::test]
async fn keys_v7_backfills_identity_from_legacy_tables() {
    let (_dir, path) = temp_store("v7-backfill");
    exec(
            &path,
            "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL);\
             CREATE TABLE subjects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, org_id TEXT NOT NULL, enabled INTEGER NOT NULL, name TEXT);\
             CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL);\
             CREATE TABLE dictionary_entries (kind TEXT NOT NULL CHECK(kind IN ('project', 'application', 'tool')), id TEXT NOT NULL, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, PRIMARY KEY (kind, id));\
             INSERT INTO organizations VALUES ('o1', 't1', 'internal', 1);\
             INSERT INTO subjects (id, tenant_id, kind, org_id, enabled, name) VALUES ('u1', 't1', 'person', 'o1', 1, '张三');\
             INSERT INTO subjects (id, tenant_id, kind, org_id, enabled, name) VALUES ('a1', 't1', 'agent', 'o1', 0, '助手');\
             INSERT INTO dictionary_entries VALUES ('project', 'p-legacy', 't1', '老项目', 1);\
             INSERT INTO dictionary_entries VALUES ('application', 'app1', 't1', '应用一', 1);\
             INSERT INTO virtual_keys (id, tenant_id, subject_id, key_hash, enabled) VALUES ('k1', 't1', 'u1', 'hash-1', 1);\
             INSERT INTO virtual_keys (id, tenant_id, subject_id, key_hash, enabled) VALUES ('k2', 't1', 'a1', 'hash-2', 1);",
        )
        .await;
    let report = run_store(&store("keys", &path, KEYS), false, None).await;
    assert!(report.ok, "{report:?}");
    assert_eq!(report.after_version, 14);

    let pool = open(&path, true).await.expect("只读打开");
    // subjects 里的人 → users；agent → agents；旧 subjects 一行不动。
    let user: (String, String, String, i64) =
        sqlx::query_as("SELECT tenant_id, kind, status, enabled FROM users WHERE id = 'u1'")
            .fetch_one(&pool)
            .await
            .expect("u1 进了 users");
    assert_eq!(user, ("t1".into(), "internal".into(), "active".into(), 1));
    let user_name: Option<String> = sqlx::query_scalar("SELECT name FROM users WHERE id = 'u1'")
        .fetch_one(&pool)
        .await
        .expect("读 name");
    assert_eq!(user_name.as_deref(), Some("张三"));
    assert!(
        sqlx::query_scalar::<_, i64>("SELECT COUNT(*) FROM users WHERE id = 'a1'")
            .fetch_one(&pool)
            .await
            .expect("数 users")
            == 0,
        "agent 不该进 users"
    );
    let agent: (String, i64) = sqlx::query_as("SELECT name, enabled FROM agents WHERE id = 'a1'")
        .fetch_one(&pool)
        .await
        .expect("a1 进了 agents");
    assert_eq!(agent, ("助手".into(), 0));

    // 字典 project → projects（team_id 为空的历史项目）；application 不搬。
    let project: (Option<String>, String, i64) =
        sqlx::query_as("SELECT team_id, name, enabled FROM projects WHERE id = 'p-legacy'")
            .fetch_one(&pool)
            .await
            .expect("p-legacy 进了 projects");
    assert_eq!(project, (None, "老项目".into(), 1));
    assert!(
        sqlx::query_scalar::<_, i64>("SELECT COUNT(*) FROM projects WHERE id = 'app1'")
            .fetch_one(&pool)
            .await
            .expect("数 projects")
            == 0,
        "application 不该进 projects"
    );

    // 密钥归属回填：人 → user_id + organization_id；agent → agent_id + organization_id。
    let k1: (Option<String>, Option<String>, Option<String>, i64) = sqlx::query_as(
        "SELECT user_id, organization_id, agent_id, is_service_account FROM virtual_keys WHERE id = 'k1'",
    )
    .fetch_one(&pool)
    .await
    .expect("读 k1");
    assert_eq!(k1, (Some("u1".into()), Some("o1".into()), None, 0));
    let k2: (Option<String>, Option<String>, Option<String>) = sqlx::query_as(
        "SELECT user_id, organization_id, agent_id FROM virtual_keys WHERE id = 'k2'",
    )
    .fetch_one(&pool)
    .await
    .expect("读 k2");
    assert_eq!(k2, (None, Some("o1".into()), Some("a1".into())));
    // v9 已删掉旧 subjects 表与 subject_id 列；person 主体补上了组织成员关系（v8），agent 不补。
    assert!(!tables_of(&path).await.contains(&"subjects".to_string()));
    let member: (String, String, String, i64) = sqlx::query_as(
        "SELECT user_id, organization_id, user_role, enabled FROM organization_memberships WHERE user_id = 'u1'",
    )
    .fetch_one(&pool)
    .await
    .expect("u1 补了组织成员关系");
    assert_eq!(member, ("u1".into(), "o1".into(), "org_member".into(), 1));
    assert_eq!(
        sqlx::query_scalar::<_, i64>(
            "SELECT COUNT(*) FROM organization_memberships WHERE user_id = 'a1'"
        )
        .fetch_one(&pool)
        .await
        .expect("数成员"),
        0,
        "agent 不补组织成员关系"
    );
    pool.close().await;

    let again = run_store(&store("keys", &path, KEYS), false, None).await;
    assert!(again.ok, "{again:?}");
    assert!(again.pending.is_empty());
    assert_eq!(again.after_version, 14);
}

/// 用量库升到 v6：旧明细回填 user_id / agent_id，日汇总重建为新维度（team 留空），客户维度已删。
#[tokio::test]
async fn usage_v5_backfills_user_and_agent_dimensions() {
    let (_dir, path) = temp_store("usage-v5");
    exec(
            &path,
            "CREATE TABLE usage_events (
               request_id     TEXT PRIMARY KEY,
               ts             TEXT NOT NULL,
               tenant_id      TEXT NOT NULL,
               virtual_key_id TEXT,
               subject_kind   TEXT,
               subject_id     TEXT,
               org_id         TEXT,
               org_kind       TEXT,
               project_id     TEXT,
               project_source TEXT,
               application_id TEXT,
               application_source TEXT,
               tool_id        TEXT,
               tool_source    TEXT,
               provider       TEXT,
               model          TEXT,
               endpoint_id    TEXT,
               status_code    INTEGER,
               tokens_in      INTEGER,
               tokens_out     INTEGER,
               cached_tokens  INTEGER,
               usage_state    TEXT,
               latency_ms     INTEGER,
               ttft_ms        INTEGER
             );
             INSERT INTO usage_events VALUES
               ('e1','2026-12-15T01:00:00Z','t1','k1','person','u1','o1','internal','p1',NULL,'app1',NULL,NULL,NULL,'ds','m1','ep1',200,10,5,1,'captured',100,NULL),
               ('e2','2026-12-15T02:00:00Z','t1','k2','agent','a1','o1','internal','p1',NULL,'app1',NULL,NULL,NULL,'ds','m1','ep1',200,4,2,0,'captured',120,NULL);",
        )
        .await;
    let report = run_store(&store("usage", &path, USAGE), false, None).await;
    assert!(report.ok, "{report:?}");
    assert_eq!(report.after_version, 10);

    let pool = open(&path, true).await.expect("只读打开");
    let events = sqlx::query(
        "SELECT request_id, user_id, team_id, agent_id FROM usage_events ORDER BY request_id",
    )
    .fetch_all(&pool)
    .await
    .expect("读事件");
    let e1 = &events[0];
    assert_eq!(
        e1.get::<Option<String>, _>("user_id").as_deref(),
        Some("u1")
    );
    assert_eq!(e1.get::<Option<String>, _>("agent_id"), None);
    assert_eq!(e1.get::<Option<String>, _>("team_id"), None);
    let e2 = &events[1];
    assert_eq!(
        e2.get::<Option<String>, _>("agent_id").as_deref(),
        Some("a1")
    );
    assert_eq!(e2.get::<Option<String>, _>("user_id"), None);

    let daily = sqlx::query(
        "SELECT virtual_key_id, user_id, team_id, agent_id, calls FROM usage_daily ORDER BY virtual_key_id",
    )
    .fetch_all(&pool)
    .await
    .expect("读日汇总");
    assert_eq!(daily.len(), 2, "按新维度分桶");
    let u = &daily[0];
    assert_eq!(u.get::<String, _>("virtual_key_id"), "k1");
    assert_eq!(u.get::<String, _>("user_id"), "u1");
    assert_eq!(u.get::<String, _>("team_id"), "");
    assert_eq!(u.get::<String, _>("agent_id"), "");
    assert_eq!(u.get::<i64, _>("calls"), 1);
    let a = &daily[1];
    assert_eq!(a.get::<String, _>("agent_id"), "a1");
    assert_eq!(a.get::<String, _>("user_id"), "");
    pool.close().await;

    let again = run_store(&store("usage", &path, USAGE), false, None).await;
    assert!(again.ok, "{again:?}");
    assert!(again.pending.is_empty());
    assert_eq!(again.after_version, 10);
}

/// 登记库 v9：quota_policies 作用域扩到身份模型六类，已有策略原样保留，新 scope 可写入。
#[tokio::test]
async fn registry_v9_extends_quota_scope_kinds_and_preserves_policies() {
    let (_dir, path) = temp_store("registry-v9");
    exec(
        &path,
        "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL);\
         INSERT INTO schema_migrations VALUES (8, 'model catalog, visibility and quotas', '2026-12-19T00:00:00Z');\
         CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER, input_modalities TEXT, effort_levels TEXT, effort_default TEXT, system_prompt_update TEXT, tool_update TEXT);\
         CREATE TABLE quota_policies (\
           scope_kind TEXT NOT NULL CHECK(scope_kind IN ('org','project','key')),\
           scope_id TEXT NOT NULL,\
           period TEXT NOT NULL DEFAULT 'month' CHECK(period IN ('day','month','total')),\
           max_amount_micros INTEGER, max_tokens INTEGER, max_requests INTEGER, rpm INTEGER, tpm INTEGER, concurrency INTEGER,\
           limit_mode TEXT NOT NULL DEFAULT 'soft' CHECK(limit_mode IN ('soft','hard')),\
           overage_action TEXT NOT NULL DEFAULT 'alert' CHECK(overage_action IN ('alert','reject','downgrade')),\
           reason TEXT NOT NULL DEFAULT '', updated_by TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '',\
           PRIMARY KEY (scope_kind, scope_id));\
         INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests, limit_mode, overage_action) VALUES ('org', 'org-a', 'month', 100, 'hard', 'reject');",
    )
    .await;
    let report = run_store(&store("registry", &path, REGISTRY), false, None).await;
    assert!(report.ok, "{report:?}");
    assert_eq!(report.before_version, 8);
    assert_eq!(report.after_version, 13);

    let pool = open(&path, true).await.expect("只读打开");
    let kept: (String, i64, String) = sqlx::query_as(
        "SELECT scope_kind, max_requests, limit_mode FROM quota_policies WHERE scope_id = 'org-a'",
    )
    .fetch_one(&pool)
    .await
    .expect("旧策略保留");
    assert_eq!(kept, ("org".into(), 100, "hard".into()));
    pool.close().await;

    // 新作用域 team / team_member / user 可写入
    let pool = open(&path, false).await.expect("打开");
    for (kind, id) in [
        ("team", "tm1"),
        ("team_member", "tm1:u1"),
        ("user", "u1"),
        ("agent", "agent-1"),
    ] {
        sqlx::query(
            "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests, limit_mode, overage_action) VALUES (?1, ?2, 'month', 10, 'hard', 'reject')",
        )
        .bind(kind)
        .bind(id)
        .execute(&pool)
        .await
        .unwrap_or_else(|error| panic!("{kind} 应可写入：{error}"));
    }
    assert!(
        sqlx::query(
            "INSERT INTO quota_policies (scope_kind, scope_id, period) VALUES ('bogus', 'x')"
        )
        .execute(&pool)
        .await
        .is_err(),
        "未登记作用域必须被 CHECK 拒绝"
    );
    pool.close().await;
}

// ─── #267 迁移失败还原与中断恢复 ─────────────────────────────────────────────

const HOOK_ENV_267: &str = "AIGATEWAY_MIGRATE_TEST_HOOK";
const READY_ENV_267: &str = "AIGATEWAY_MIGRATE_TEST_READY";
const CHILD_STORE_ENV_267: &str = "AIGATEWAY_MIGRATE_TEST_CHILD_STORE";
const CHILD_PATH_ENV_267: &str = "AIGATEWAY_MIGRATE_TEST_CHILD_PATH";
const CHILD_BACKUPS_ENV_267: &str = "AIGATEWAY_MIGRATE_TEST_CHILD_BACKUPS";
const CHILD_OFFSET_ENV_267: &str = "AIGATEWAY_MIGRATE_TEST_CHILD_OFFSET";

/// 子进程入口：只在测试构建的测试二进制里编译；钩子命中时停住等父进程强杀。
#[tokio::test]
#[ignore]
async fn migrate_interrupt_child() {
    let store_name = std::env::var(CHILD_STORE_ENV_267).expect("缺子进程库类型");
    let path = PathBuf::from(std::env::var(CHILD_PATH_ENV_267).expect("缺子进程库路径"));
    let backups = PathBuf::from(std::env::var(CHILD_BACKUPS_ENV_267).expect("缺子进程备份目录"));
    let offset = std::env::var(CHILD_OFFSET_ENV_267)
        .ok()
        .and_then(|value| value.parse::<i32>().ok());
    let (name, migrations): (&'static str, &'static [Migration]) = match store_name.as_str() {
        "registry" => ("registry", REGISTRY),
        "keys" => ("keys", KEYS),
        "usage" => ("usage", USAGE),
        other => panic!("未知子进程库类型：{other}"),
    };
    let report = run_store_with(
        &Store {
            name,
            path,
            migrations,
        },
        false,
        Some(&backups),
        offset,
    )
    .await;
    // 没命中中断点才会走到这里；父进程以“没有 ready 标记且提前退出”判失败。
    eprintln!(
        "MIGRATE_TEST_CHILD_FINISHED ok={} error={:?}",
        report.ok, report.error
    );
}

struct HookChild267 {
    child: std::process::Child,
    ready: PathBuf,
    log: PathBuf,
    hook: String,
}

async fn spawn_hook_child_267(
    case_dir: &Path,
    name: &'static str,
    path: &Path,
    backups: &Path,
    offset: Option<i32>,
    hook: &str,
) -> HookChild267 {
    let ready = case_dir.join(format!("ready-{}", uuid::Uuid::new_v4().simple()));
    let log = case_dir.join(format!("child-{}.log", uuid::Uuid::new_v4().simple()));
    let log_file = std::fs::File::create(&log).expect("建子进程日志");
    let exe = std::env::current_exe().expect("取当前测试二进制");
    let mut command = std::process::Command::new(exe);
    command
        .args(["--ignored", "--nocapture", "migrate_interrupt_child"])
        .env(CHILD_STORE_ENV_267, name)
        .env(CHILD_PATH_ENV_267, path)
        .env(CHILD_BACKUPS_ENV_267, backups)
        .env(HOOK_ENV_267, hook)
        .env(READY_ENV_267, &ready)
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::from(
            log_file.try_clone().expect("clone 日志句柄"),
        ))
        .stderr(std::process::Stdio::from(log_file));
    if let Some(offset) = offset {
        command.env(CHILD_OFFSET_ENV_267, offset.to_string());
    }
    let child = command.spawn().expect("启动迁移中断子进程");
    HookChild267 {
        child,
        ready,
        log,
        hook: hook.to_string(),
    }
}

async fn kill_at_hook_267(mut spawned: HookChild267, what: &str) {
    let deadline = tokio::time::Instant::now() + std::time::Duration::from_secs(15);
    loop {
        if let Ok(content) = std::fs::read_to_string(&spawned.ready) {
            if content.trim() == spawned.hook {
                spawned.child.kill().expect("强杀中断子进程");
                let status = spawned.child.wait().expect("等待中断子进程");
                assert!(
                    status.code().is_none(),
                    "{what}：中断子进程应被强杀，实际退出状态 {status}"
                );
                return;
            }
        }
        if let Some(status) = spawned.child.try_wait().expect("查中断子进程状态") {
            let log = std::fs::read_to_string(&spawned.log).unwrap_or_default();
            panic!(
                "{what}：预期在中断点 {} 停住，子进程却提前退出（{status}）；子进程日志：\n{log}",
                spawned.hook
            );
        }
        if tokio::time::Instant::now() >= deadline {
            let _ = spawned.child.kill();
            let _ = spawned.child.wait();
            let log = std::fs::read_to_string(&spawned.log).unwrap_or_default();
            panic!(
                "{what}：等待中断点 {} 超时；子进程日志：\n{log}",
                spawned.hook
            );
        }
        tokio::time::sleep(std::time::Duration::from_millis(10)).await;
    }
}

fn case_dir_267(tag: &str) -> TempDirGuard {
    let dir = std::env::temp_dir().join(format!(
        "m13-migrate-267-{tag}-{}",
        uuid::Uuid::new_v4().simple()
    ));
    std::fs::create_dir_all(&dir).expect("建用例目录");
    TempDirGuard(dir)
}

struct PreparedStore267 {
    dir: PathBuf,
    _temp: TempDirGuard,
    name: &'static str,
    path: PathBuf,
    reference: PathBuf,
    before_version: i32,
    latest_version: i32,
    migrations: &'static [Migration],
}

async fn exec_raw_267(path: &Path, sql: &str) {
    let pool = open(path, false).await.expect("打开库执行单条 SQL");
    sqlx::query(sqlx::AssertSqlSafe(sql))
        .execute(&pool)
        .await
        .unwrap_or_else(|error| panic!("执行 SQL 失败：{error}\n{sql}"));
    pool.close().await;
}

async fn prepare_store_267(dir: TempDirGuard, kind: &'static str) -> PreparedStore267 {
    std::fs::create_dir_all(&*dir).expect("建样本目录");
    let (name, migrations, before_version, latest_version) = match kind {
        "registry" => ("registry", REGISTRY, 7, 13),
        "keys" => ("keys", KEYS, 9, 14),
        "usage" => ("usage", USAGE, 6, 10),
        "usage_v5" => ("usage", USAGE, 5, 10),
        "usage_v7" => ("usage", USAGE, 7, 10),
        other => panic!("未知样本类型：{other}"),
    };
    let reference = dir.join("reference.db");
    std::fs::File::create(&reference).expect("建参考库");
    let reference_report = run_store_with(
        &Store {
            name,
            path: reference.clone(),
            migrations,
        },
        false,
        Some(&dir.join("reference-backups")),
        None,
    )
    .await;
    assert!(
        reference_report.ok,
        "{kind} 参考库迁移失败：{reference_report:?}"
    );
    let path = dir.join("store.db");
    std::fs::copy(&reference, &path).expect("复制样本库");
    match kind {
        "registry" => {
            exec(
                &path,
                "DELETE FROM schema_migrations WHERE version > 7;
                 DROP TABLE model_groups;
                 DROP TABLE model_group_visibility;
                 DROP TABLE quota_policies;",
            )
            .await;
            exec(
                &path,
                "INSERT INTO providers (id, name, credential_ref, enabled)
                 VALUES ('p1', 'Provider One', 'DEEPSEEK_API_KEY', 1);",
            )
            .await;
        }
        "keys" => {
            exec(
                &path,
                "DELETE FROM schema_migrations WHERE version > 9;
                 ALTER TABLE virtual_keys DROP COLUMN blocked;
                 ALTER TABLE virtual_keys DROP COLUMN key_alias;
                 ALTER TABLE organizations DROP COLUMN models;",
            )
            .await;
            exec(
                &path,
                "INSERT INTO organizations (id, tenant_id, kind, enabled)
                 VALUES ('o1', 't1', 'internal', 1);
                 INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled)
                 VALUES ('k1', 't1', 'hash-1', 1);",
            )
            .await;
        }
        "usage" => {
            exec(
                &path,
                "DELETE FROM schema_migrations WHERE version > 6;
                 ALTER TABLE rejected_requests DROP COLUMN organization_id;
                 ALTER TABLE usage_events DROP COLUMN mcp_tool_calls;
                 ALTER TABLE usage_events DROP COLUMN mcp_rounds;
                 ALTER TABLE usage_events DROP COLUMN upstream_attempts;
                 ALTER TABLE usage_events DROP COLUMN circuit_probe;
                 ALTER TABLE usage_events DROP COLUMN key_type;
                 ALTER TABLE usage_events DROP COLUMN key_project_id;
                 DROP TABLE mcp_tool_calls;",
            )
            .await;
            insert_usage_rows_267(&path).await;
        }
        "usage_v7" => {
            exec(
                &path,
                "DELETE FROM schema_migrations WHERE version > 7;
                 ALTER TABLE usage_events DROP COLUMN mcp_tool_calls;
                 ALTER TABLE usage_events DROP COLUMN mcp_rounds;
                 ALTER TABLE usage_events DROP COLUMN upstream_attempts;
                 ALTER TABLE usage_events DROP COLUMN circuit_probe;
                 ALTER TABLE usage_events DROP COLUMN key_type;
                 ALTER TABLE usage_events DROP COLUMN key_project_id;
                 DROP TABLE mcp_tool_calls;",
            )
            .await;
            insert_usage_rows_267(&path).await;
        }
        "usage_v5" => {
            exec(
                &path,
                "DELETE FROM schema_migrations WHERE version > 5;
                 ALTER TABLE rejected_requests DROP COLUMN organization_id;
                 ALTER TABLE usage_events DROP COLUMN mcp_tool_calls;
                 ALTER TABLE usage_events DROP COLUMN mcp_rounds;
                 ALTER TABLE usage_events DROP COLUMN upstream_attempts;
                 ALTER TABLE usage_events DROP COLUMN circuit_probe;
                 ALTER TABLE usage_events DROP COLUMN key_type;
                 ALTER TABLE usage_events DROP COLUMN key_project_id;
                 DROP TABLE mcp_tool_calls;
                 ALTER TABLE usage_events ADD COLUMN customer_id TEXT;
                 DROP TABLE usage_daily;
                 CREATE TABLE usage_daily (
                   day TEXT NOT NULL,
                   org_id TEXT NOT NULL,
                   org_kind TEXT NOT NULL,
                   project_id TEXT NOT NULL,
                   application_id TEXT NOT NULL,
                   virtual_key_id TEXT NOT NULL,
                   model TEXT NOT NULL,
                   provider TEXT NOT NULL,
                   endpoint_id TEXT NOT NULL,
                   status_code INTEGER NOT NULL,
                   calls INTEGER NOT NULL,
                   failed INTEGER NOT NULL,
                   rejected INTEGER NOT NULL,
                   tokens_in INTEGER NOT NULL,
                   tokens_out INTEGER NOT NULL,
                   cached_tokens INTEGER NOT NULL,
                   not_captured INTEGER NOT NULL,
                   last_ts TEXT NOT NULL,
                   user_id TEXT NOT NULL DEFAULT '',
                   team_id TEXT NOT NULL DEFAULT '',
                   agent_id TEXT NOT NULL DEFAULT '',
                   customer_id TEXT NOT NULL DEFAULT '',
                   PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id, user_id, team_id, agent_id, customer_id, model, provider, endpoint_id, status_code)
                 );",
            )
            .await;
            insert_usage_rows_267(&path).await;
        }
        _ => unreachable!(),
    }
    let dir_path = dir.to_path_buf();
    PreparedStore267 {
        dir: dir_path,
        _temp: dir,
        name,
        path,
        reference,
        before_version,
        latest_version,
        migrations,
    }
}

async fn insert_usage_rows_267(path: &Path) {
    exec(
        path,
        "INSERT INTO usage_events (
           request_id, ts, tenant_id, virtual_key_id, subject_kind, subject_id,
           org_id, org_kind, project_id, application_id, provider, model, endpoint_id,
           status_code, tokens_in, tokens_out, cached_tokens, usage_state,
           user_id, team_id, agent_id
         ) VALUES (
           'e1', '2026-12-15T01:00:00Z', 't1', 'k1', 'person', 'u1',
           'o1', 'internal', 'p1', 'app1', 'ds', 'm1', 'ep1',
           200, 10, 5, 1, 'captured', 'u1', '', ''
         );",
    )
    .await;
    exec(
        path,
        "INSERT INTO rejected_requests (ts, request_id, path, status_code, reason)
         VALUES ('2026-12-01T00:00:00Z', 'r1', '/v1/messages', 401, 'bad key');",
    )
    .await;
}

/// 足够触发 SQLite 落盘的热回滚日志样本：默认缓存 2 MiB，事务里写进库文件的新页面超过缓存，
/// 未提交页面才会提前落盘、回滚日志头才写成有效魔数（首字节 0xD9）。每行用不同 model，
/// 收尾重建 `usage_daily` 时每行事件各成一行汇总，写放大最大，确保超过缓存。
const HOT_JOURNAL_USAGE_ROWS_267: usize = 50_000;

async fn prepare_usage_hot_journal_store_267(dir: TempDirGuard) -> PreparedStore267 {
    let case = prepare_store_267(dir, "usage_v7").await;
    let rows = HOT_JOURNAL_USAGE_ROWS_267;
    exec_raw_267(
        &case.path,
        &format!(
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < {rows})
             INSERT INTO usage_events (
               request_id, ts, tenant_id, virtual_key_id, subject_kind, subject_id,
               org_id, org_kind, project_id, application_id, provider, model, endpoint_id,
               status_code, tokens_in, tokens_out, cached_tokens, usage_state,
               user_id, team_id, agent_id
             )
             SELECT 'bulk-' || i, '2026-12-15T01:00:00Z', 't1', 'k1', 'person', 'u1',
                    'o1', 'internal', 'p1', 'app1', 'ds', 'm-' || i, 'ep1',
                    200, 10, 5, 1, 'captured', 'u1', '', ''
             FROM n"
        ),
    )
    .await;
    case
}

async fn logical_dump_267(path: &Path) -> String {
    let pool = open(path, true).await.expect("只读打开");
    let tables: Vec<String> = sqlx::query_scalar(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name",
    )
    .fetch_all(&pool)
    .await
    .expect("列出表");
    let mut out = String::new();
    for table in tables {
        let quoted = format!("\"{}\"", table.replace('"', "\"\""));
        let info = sqlx::query(sqlx::AssertSqlSafe(format!("PRAGMA table_info({quoted})")))
            .fetch_all(&pool)
            .await
            .expect("读列信息");
        let cols: Vec<String> = info.iter().map(|row| row.get("name")).collect();
        let selected = cols
            .iter()
            .map(|col| format!("quote(\"{}\")", col.replace('"', "\"\"")))
            .collect::<Vec<_>>()
            .join(", ");
        let rows = sqlx::query(sqlx::AssertSqlSafe(format!(
            "SELECT {selected} FROM {quoted}"
        )))
        .fetch_all(&pool)
        .await
        .expect("读表内容");
        let mut lines: Vec<String> = rows
            .iter()
            .map(|row| {
                (0..cols.len())
                    .map(|index| row.get::<String, _>(index))
                    .collect::<Vec<_>>()
                    .join("\u{1f}")
            })
            .collect();
        lines.sort();
        out.push_str(&format!("[{table}:{cols:?}]\n"));
        for line in lines {
            out.push_str(&line);
            out.push('\n');
        }
    }
    pool.close().await;
    out
}

async fn schema_signature_267(path: &Path) -> String {
    let pool = open(path, true).await.expect("只读打开");
    let tables: Vec<String> = sqlx::query_scalar(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name",
    )
    .fetch_all(&pool)
    .await
    .expect("列出表");
    let mut out = String::new();
    for table in tables {
        let quoted = format!("\"{}\"", table.replace('"', "\"\""));
        let info = sqlx::query(sqlx::AssertSqlSafe(format!("PRAGMA table_info({quoted})")))
            .fetch_all(&pool)
            .await
            .expect("读列信息");
        out.push_str(&format!("table {table}\n"));
        for row in info {
            let name: String = row.get("name");
            let ty: String = row.get("type");
            let notnull: i64 = row.get("notnull");
            let pk: i64 = row.get("pk");
            out.push_str(&format!("  {name} {ty} nn={notnull} pk={pk}\n"));
        }
    }
    let indexes: Vec<String> = sqlx::query_scalar(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL ORDER BY name",
    )
    .fetch_all(&pool)
    .await
    .expect("列索引");
    for index in indexes {
        out.push_str(&format!("index {index}\n"));
    }
    pool.close().await;
    out
}

async fn migration_version_267(path: &Path) -> i32 {
    let pool = open(path, true).await.expect("只读打开");
    let exists: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'",
    )
    .fetch_one(&pool)
    .await
    .expect("查迁移记录表");
    let version = if exists == 0 {
        0
    } else {
        sqlx::query_scalar::<_, i64>("SELECT COALESCE(MAX(version), 0) FROM schema_migrations")
            .fetch_one(&pool)
            .await
            .expect("读最大版本") as i32
    };
    pool.close().await;
    version
}

async fn integrity_check_267(path: &Path) -> String {
    let pool = open(path, true).await.expect("只读打开");
    let result: String = sqlx::query_scalar("PRAGMA integrity_check")
        .fetch_one(&pool)
        .await
        .expect("完整性检查");
    pool.close().await;
    result
}

/// 把库与旁路文件一起复制后恢复副本再检查，保留原目录里的脏状态给重跑用。
async fn recover_copy_267(db: &Path, probe_dir: &Path) -> PathBuf {
    std::fs::create_dir_all(probe_dir).expect("建检查副本目录");
    let file_name = db
        .file_name()
        .expect("库文件名")
        .to_string_lossy()
        .to_string();
    let copy = probe_dir.join(format!("{}-{file_name}", uuid::Uuid::new_v4().simple()));
    std::fs::copy(db, &copy).expect("复制库做检查");
    for suffix in ["-wal", "-shm", "-journal"] {
        let side = PathBuf::from(format!("{}{suffix}", db.display()));
        if side.exists() {
            std::fs::copy(&side, format!("{}{suffix}", copy.display()))
                .expect("复制旁路文件做检查");
        }
    }
    let pool = open(&copy, false).await.expect("打开检查副本触发恢复");
    sqlx::query_scalar::<_, i64>("PRAGMA schema_version")
        .fetch_one(&pool)
        .await
        .expect("检查副本恢复未提交事务");
    pool.close().await;
    copy
}

async fn applied_at_267(path: &Path, version: i32) -> String {
    let pool = open(path, true).await.expect("只读打开");
    let applied_at: String =
        sqlx::query_scalar("SELECT applied_at FROM schema_migrations WHERE version = ?1")
            .bind(version)
            .fetch_one(&pool)
            .await
            .expect("读迁移时间");
    pool.close().await;
    applied_at
}

async fn assert_sample_rows_267(name: &str, path: &Path) {
    match name {
        "registry" => {
            let pool = open(path, true).await.expect("只读打开");
            let count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM providers WHERE id = 'p1'")
                .fetch_one(&pool)
                .await
                .expect("数登记库样本行");
            pool.close().await;
            assert_eq!(count, 1, "登记库原有数据行丢失");
        }
        "keys" => {
            let pool = open(path, true).await.expect("只读打开");
            let org: i64 = sqlx::query_scalar(
                "SELECT COUNT(*) FROM organizations WHERE id = 'o1' AND tenant_id = 't1'",
            )
            .fetch_one(&pool)
            .await
            .expect("数身份库组织行");
            let key: i64 = sqlx::query_scalar(
                "SELECT COUNT(*) FROM virtual_keys WHERE id = 'k1' AND key_hash = 'hash-1'",
            )
            .fetch_one(&pool)
            .await
            .expect("数身份库密钥行");
            pool.close().await;
            assert_eq!(org, 1, "身份库原有组织行丢失");
            assert_eq!(key, 1, "身份库原有密钥行丢失");
        }
        "usage" => {
            let pool = open(path, true).await.expect("只读打开");
            let events: i64 =
                sqlx::query_scalar("SELECT COUNT(*) FROM usage_events WHERE request_id = 'e1'")
                    .fetch_one(&pool)
                    .await
                    .expect("数用量事件行");
            let rejected: i64 = sqlx::query_scalar(
                "SELECT COUNT(*) FROM rejected_requests WHERE request_id = 'r1'",
            )
            .fetch_one(&pool)
            .await
            .expect("数被拒请求行");
            pool.close().await;
            assert_eq!(events, 1, "用量库原有明细行丢失");
            assert_eq!(rejected, 1, "用量库原有被拒请求行丢失");
        }
        other => panic!("未知库类型：{other}"),
    }
}

fn applied_versions_267(report: &StoreReport) -> Vec<i32> {
    report.applied.iter().map(|item| item.version).collect()
}

fn files_in_267(dir: &Path) -> Vec<(String, Vec<u8>)> {
    let mut files: Vec<(String, Vec<u8>)> = std::fs::read_dir(dir)
        .map(|entries| {
            entries
                .filter_map(|entry| entry.ok())
                .filter(|entry| entry.path().is_file())
                .map(|entry| {
                    (
                        entry.file_name().to_string_lossy().to_string(),
                        std::fs::read(entry.path()).expect("读目录内文件"),
                    )
                })
                .collect()
        })
        .unwrap_or_default();
    files.sort_by(|left, right| left.0.cmp(&right.0));
    files
}

fn only_file_in_267(dir: &Path) -> PathBuf {
    let mut files: Vec<PathBuf> = std::fs::read_dir(dir)
        .unwrap_or_else(|error| panic!("读目录 {}：{error}", dir.display()))
        .filter_map(|entry| entry.ok())
        .map(|entry| entry.path())
        .filter(|path| path.is_file())
        .collect();
    files.sort();
    assert_eq!(files.len(), 1, "备份目录应只有一份备份：{files:?}");
    files.remove(0)
}

fn dir_empty_267(dir: &Path) -> bool {
    match std::fs::read_dir(dir) {
        Ok(mut entries) => entries.next().is_none(),
        Err(_) => true,
    }
}

async fn assert_between_step_state_267(kind: &str, path: &Path) {
    match kind {
        "registry" => {
            let tables = tables_of(path).await;
            assert!(
                tables.contains(&"model_groups".to_string()),
                "第 8 版已提交，应存在 model_groups：{tables:?}"
            );
            assert!(
                tables.contains(&"quota_policies".to_string()),
                "第 8 版已提交，应存在 quota_policies：{tables:?}"
            );
            assert!(
                !tables.contains(&"quota_policies_v9".to_string()),
                "第 9 版尚未开始，不应存在 quota_policies_v9：{tables:?}"
            );
        }
        "keys" => {
            let columns = columns_of(path, "virtual_keys").await;
            assert!(
                columns.contains(&"blocked".to_string()),
                "第 10 版已提交，virtual_keys 应有 blocked 列：{columns:?}"
            );
            assert!(
                !columns.contains(&"key_alias".to_string()),
                "第 13 版尚未开始，virtual_keys 不应有 key_alias 列：{columns:?}"
            );
        }
        "usage_v5" => {
            let events = columns_of(path, "usage_events").await;
            assert!(
                !events.contains(&"customer_id".to_string()),
                "第 6 版已提交，usage_events 应已去掉 customer_id：{events:?}"
            );
            let rejected = columns_of(path, "rejected_requests").await;
            assert!(
                !rejected.contains(&"organization_id".to_string()),
                "第 7 版尚未开始，rejected_requests 不应有 organization_id：{rejected:?}"
            );
        }
        other => panic!("未知类型：{other}"),
    }
}

async fn assert_uncommitted_step_rolled_back_267(kind: &str, path: &Path) {
    match kind {
        "registry" => {
            let tables = tables_of(path).await;
            assert!(
                !tables.contains(&"model_groups".to_string()),
                "第 8 版未提交，不应留下 model_groups：{tables:?}"
            );
            assert!(
                !tables.contains(&"quota_policies".to_string()),
                "第 8 版未提交，不应留下 quota_policies：{tables:?}"
            );
        }
        "keys" => {
            let columns = columns_of(path, "virtual_keys").await;
            assert!(
                !columns.contains(&"blocked".to_string()),
                "第 10 版未提交，不应留下 blocked 列：{columns:?}"
            );
        }
        "usage" => {
            let rejected = columns_of(path, "rejected_requests").await;
            assert!(
                !rejected.contains(&"organization_id".to_string()),
                "第 7 版未提交，不应留下 organization_id 列：{rejected:?}"
            );
            let events = columns_of(path, "usage_events").await;
            for column in [
                "mcp_tool_calls",
                "mcp_rounds",
                "upstream_attempts",
                "circuit_probe",
                "key_type",
                "key_project_id",
            ] {
                assert!(
                    !events.contains(&column.to_string()),
                    "第 7 版未提交，不应留下 {column} 列：{events:?}"
                );
            }
            let pool = open(path, true).await.expect("只读打开");
            let version: i32 =
                sqlx::query_scalar("SELECT COALESCE(MAX(version), 0) FROM schema_migrations")
                    .fetch_one(&pool)
                    .await
                    .expect("读迁移版本");
            let offset: Option<String> =
                sqlx::query_scalar("SELECT value FROM usage_meta WHERE key = 'day_offset_minutes'")
                    .fetch_optional(&pool)
                    .await
                    .expect("读 usage_meta");
            pool.close().await;
            assert_eq!(version, 6, "第 7 版未提交，版本应停在 6");
            assert_ne!(
                offset.as_deref(),
                Some("480"),
                "收尾未提交，usage_meta 不应留下新偏移"
            );
        }
        "usage_v7" => {
            let events = columns_of(path, "usage_events").await;
            for column in [
                "mcp_tool_calls",
                "mcp_rounds",
                "upstream_attempts",
                "circuit_probe",
            ] {
                assert!(
                    events.contains(&column.to_string()),
                    "第 9 版已提交，应保留 {column} 列：{events:?}"
                );
            }
            for column in ["key_type", "key_project_id"] {
                assert!(
                    !events.contains(&column.to_string()),
                    "第 10 版未提交，不应留下 {column} 列：{events:?}"
                );
            }
            let tables = tables_of(path).await;
            assert!(
                tables.contains(&"mcp_tool_calls".to_string()),
                "第 8 版已提交，应保留 mcp_tool_calls 表：{tables:?}"
            );
            let pool = open(path, true).await.expect("只读打开");
            let version: i32 =
                sqlx::query_scalar("SELECT COALESCE(MAX(version), 0) FROM schema_migrations")
                    .fetch_one(&pool)
                    .await
                    .expect("读迁移版本");
            let offset: Option<String> =
                sqlx::query_scalar("SELECT value FROM usage_meta WHERE key = 'day_offset_minutes'")
                    .fetch_optional(&pool)
                    .await
                    .expect("读 usage_meta");
            pool.close().await;
            assert_eq!(version, 9, "第 10 版未提交，版本应停在 9");
            assert_ne!(
                offset.as_deref(),
                Some("480"),
                "收尾未提交，usage_meta 不应留下新偏移"
            );
        }
        other => panic!("未知类型：{other}"),
    }
}

async fn assert_failed_version_not_applied_267(kind: &str, fail_version: i32, path: &Path) {
    match (kind, fail_version) {
        ("registry", 11) => {
            let tables = tables_of(path).await;
            assert!(
                !tables.contains(&"quota_policies_v11".to_string()),
                "失败的第 11 版不应留下 quota_policies_v11：{tables:?}"
            );
        }
        ("keys", 13) => {
            let columns = columns_of(path, "virtual_keys").await;
            assert!(
                !columns.contains(&"key_alias".to_string()),
                "失败的第 13 版不应留下 key_alias 列：{columns:?}"
            );
        }
        ("usage_v5", 7) | ("usage", 7) => {
            let rejected = columns_of(path, "rejected_requests").await;
            assert!(
                !rejected.contains(&"organization_id".to_string()),
                "失败的第 7 版不应留下 organization_id 列：{rejected:?}"
            );
        }
        other => panic!("未知失败步骤：{other:?}"),
    }
}

/// AC-3 终止时机一：备份完成后、开始改库前被杀，库保持动手前原样，重跑补齐。
#[tokio::test]
async fn interrupt_after_backup_leaves_store_untouched_and_rerun_completes() {
    for kind in ["registry", "keys", "usage"] {
        let case = prepare_store_267(case_dir_267(&format!("after-backup-{kind}")), kind).await;
        let pre_dump = logical_dump_267(&case.path).await;
        let pre_schema = schema_signature_267(&case.path).await;
        let child_backups = case.dir.join("child-backups");
        let spawned = spawn_hook_child_267(
            &case.dir,
            case.name,
            &case.path,
            &child_backups,
            None,
            "after_backup",
        )
        .await;
        kill_at_hook_267(spawned, kind).await;

        let probe = recover_copy_267(&case.path, &case.dir.join("probe")).await;
        assert_eq!(
            integrity_check_267(&probe).await,
            "ok",
            "{kind} 被杀后库应可完整打开"
        );
        assert_eq!(
            migration_version_267(&probe).await,
            case.before_version,
            "{kind} 备份后改库前被杀，版本应保持动手前"
        );
        assert_eq!(
            logical_dump_267(&probe).await,
            pre_dump,
            "{kind} 备份后改库前被杀，库内容应与动手前一致"
        );
        assert_eq!(schema_signature_267(&probe).await, pre_schema);
        let old_backups = files_in_267(&child_backups);
        assert_eq!(old_backups.len(), 1, "{kind} 备份后被杀应已有一份备份");
        let backup = only_file_in_267(&child_backups);
        assert_eq!(
            logical_dump_267(&backup).await,
            pre_dump,
            "{kind} 备份应是动手前快照"
        );

        let rerun_backups = case.dir.join("rerun-backups");
        let report = run_store_with(
            &Store {
                name: case.name,
                path: case.path.clone(),
                migrations: case.migrations,
            },
            false,
            Some(&rerun_backups),
            None,
        )
        .await;
        assert!(report.ok, "{kind} 重跑应成功：{report:?}");
        assert_eq!(report.before_version, case.before_version, "{kind}");
        assert_eq!(report.after_version, case.latest_version, "{kind}");
        assert_eq!(
            applied_versions_267(&report),
            (case.before_version + 1..=case.latest_version).collect::<Vec<_>>(),
            "{kind} 重跑应执行全部待执行步骤"
        );
        assert_eq!(
            files_in_267(&child_backups),
            old_backups,
            "{kind} 重跑不应改动旧备份"
        );
        assert_eq!(
            schema_signature_267(&case.path).await,
            schema_signature_267(&case.reference).await,
            "{kind} 重跑后结构应到最新"
        );
        assert_eq!(migration_version_267(&case.path).await, case.latest_version);
        assert_eq!(integrity_check_267(&case.path).await, "ok");
        assert_sample_rows_267(case.name, &case.path).await;
    }
}

/// AC-3 终止时机二：两个步骤之间被杀，已提交步骤完整保留，重跑不重复执行已完成步骤。
#[tokio::test]
async fn interrupt_between_steps_keeps_committed_version_and_rerun_skips_it() {
    let cases = [
        ("registry", "registry", "after_version:8", 8),
        ("keys", "keys", "after_version:10", 10),
        ("usage_v5", "usage", "after_version:6", 6),
    ];
    for (kind, name, hook, committed_version) in cases {
        let case = prepare_store_267(case_dir_267(&format!("between-{kind}")), kind).await;
        let child_backups = case.dir.join("child-backups");
        let spawned =
            spawn_hook_child_267(&case.dir, case.name, &case.path, &child_backups, None, hook)
                .await;
        kill_at_hook_267(spawned, kind).await;

        let probe = recover_copy_267(&case.path, &case.dir.join("probe")).await;
        assert_eq!(
            integrity_check_267(&probe).await,
            "ok",
            "{kind} 被杀后库应可完整打开"
        );
        assert_eq!(
            migration_version_267(&probe).await,
            committed_version,
            "{kind} 应停在已提交的第 {committed_version} 版"
        );
        assert_between_step_state_267(kind, &probe).await;
        assert_sample_rows_267(name, &probe).await;
        let committed_at = applied_at_267(&probe, committed_version).await;
        let old_backups = files_in_267(&child_backups);

        let report = run_store_with(
            &Store {
                name: case.name,
                path: case.path.clone(),
                migrations: case.migrations,
            },
            false,
            Some(&case.dir.join("rerun-backups")),
            None,
        )
        .await;
        assert!(report.ok, "{kind} 重跑应成功：{report:?}");
        assert_eq!(
            report.before_version, committed_version,
            "{kind} 重跑应从已提交版本继续"
        );
        assert_eq!(report.after_version, case.latest_version, "{kind}");
        assert_eq!(
            applied_versions_267(&report),
            (committed_version + 1..=case.latest_version).collect::<Vec<_>>(),
            "{kind} 已完成的步骤不应被重复执行"
        );
        assert_eq!(
            applied_at_267(&case.path, committed_version).await,
            committed_at,
            "{kind} 已完成步骤的迁移时间不应被改写"
        );
        assert_eq!(files_in_267(&child_backups), old_backups);
        assert_eq!(
            schema_signature_267(&case.path).await,
            schema_signature_267(&case.reference).await,
            "{kind} 重跑后结构应到最新"
        );
        assert_eq!(migration_version_267(&case.path).await, case.latest_version);
        assert_eq!(integrity_check_267(&case.path).await, "ok");
        assert_sample_rows_267(name, &case.path).await;
    }
}

/// AC-3 终止时机三：步骤执行中途被杀，未提交事务全部撤销，重跑重做该版本（含收尾）。
#[tokio::test]
async fn interrupt_mid_step_rolls_back_uncommitted_version_and_rerun_redoes_it() {
    let cases = [
        ("registry", "registry", "before_version_commit:8", None),
        ("keys", "keys", "before_version_commit:10", None),
        ("usage", "usage", "before_version_commit:7", Some(480)),
    ];
    for (kind, name, hook, offset) in cases {
        let case = prepare_store_267(case_dir_267(&format!("mid-step-{kind}")), kind).await;
        // 最后一步（含收尾）只能是最新版本；被杀时它之前的版本已提交。
        let committed_before = if hook == "before_finalize_commit" {
            case.latest_version - 1
        } else {
            case.before_version
        };
        let pre_dump = logical_dump_267(&case.path).await;
        let child_backups = case.dir.join("child-backups");
        let spawned = spawn_hook_child_267(
            &case.dir,
            case.name,
            &case.path,
            &child_backups,
            offset,
            hook,
        )
        .await;
        kill_at_hook_267(spawned, kind).await;

        let probe = recover_copy_267(&case.path, &case.dir.join("probe")).await;
        assert_eq!(
            integrity_check_267(&probe).await,
            "ok",
            "{kind} 被杀后库应可完整打开"
        );
        assert_eq!(
            migration_version_267(&probe).await,
            committed_before,
            "{kind} 未提交步骤应随事务撤销，版本停在最后一个已提交版本"
        );
        if committed_before == case.before_version {
            assert_eq!(
                logical_dump_267(&probe).await,
                pre_dump,
                "{kind} 未提交步骤不应留下任何改动"
            );
        } else {
            assert_ne!(
                logical_dump_267(&probe).await,
                pre_dump,
                "{kind} 已提交的先前版本应保留"
            );
        }
        assert_uncommitted_step_rolled_back_267(kind, &probe).await;
        assert_sample_rows_267(name, &probe).await;
        let old_backups = files_in_267(&child_backups);

        let report = run_store_with(
            &Store {
                name: case.name,
                path: case.path.clone(),
                migrations: case.migrations,
            },
            false,
            Some(&case.dir.join("rerun-backups")),
            offset,
        )
        .await;
        assert!(report.ok, "{kind} 重跑应成功：{report:?}");
        assert_eq!(report.before_version, committed_before, "{kind}");
        assert_eq!(report.after_version, case.latest_version, "{kind}");
        assert_eq!(
            applied_versions_267(&report),
            (committed_before + 1..=case.latest_version).collect::<Vec<_>>(),
            "{kind} 重跑应把被撤销的步骤重做一遍"
        );
        assert_eq!(files_in_267(&child_backups), old_backups);
        assert_eq!(
            schema_signature_267(&case.path).await,
            schema_signature_267(&case.reference).await,
            "{kind} 重跑后结构应到最新"
        );
        assert_eq!(migration_version_267(&case.path).await, case.latest_version);
        assert_eq!(integrity_check_267(&case.path).await, "ok");
        assert_sample_rows_267(name, &case.path).await;
        if let Some(offset) = offset {
            let pool = open(&case.path, true).await.expect("只读打开");
            let meta: String =
                sqlx::query_scalar("SELECT value FROM usage_meta WHERE key = 'day_offset_minutes'")
                    .fetch_one(&pool)
                    .await
                    .expect("读 usage_meta");
            let calls: i64 = sqlx::query_scalar("SELECT COALESCE(SUM(calls), 0) FROM usage_daily")
                .fetch_one(&pool)
                .await
                .expect("数日汇总");
            pool.close().await;
            assert_eq!(meta, offset.to_string(), "重跑应补齐收尾偏移");
            assert_eq!(calls, 1, "重跑收尾应重建日汇总");
        }
    }
}

/// AC-3 终止时机三（热回滚日志样本）：大用量库在收尾事务中途被杀，未提交页面已写进库文件并留下
/// 有效回滚日志头；完整实现重跑必须先完成崩溃恢复再预检，成功后清理全部旁路文件。
/// 小样本写不满缓存，杀后库文件没变、日志头为 0，删掉恢复代码仍会通过，不能替代本样本。
#[tokio::test]
async fn interrupt_mid_step_with_hot_journal_rerun_recovers_and_cleans_sidecars() {
    let case = prepare_usage_hot_journal_store_267(case_dir_267("hot-journal")).await;
    // 收尾只并入最新版本；被杀时它之前的版本已提交。
    let committed_before = case.latest_version - 1;
    let expected_events = HOT_JOURNAL_USAGE_ROWS_267 as i64 + 1;
    let pre_dump = logical_dump_267(&case.path).await;
    let pre_len = std::fs::metadata(&case.path).expect("读样本库大小").len();
    let child_backups = case.dir.join("child-backups");
    let spawned = spawn_hook_child_267(
        &case.dir,
        case.name,
        &case.path,
        &child_backups,
        Some(480),
        "before_finalize_commit",
    )
    .await;
    kill_at_hook_267(spawned, "usage 热回滚日志样本").await;

    let journal = PathBuf::from(format!("{}-journal", case.path.display()));
    let journal_len = std::fs::metadata(&journal)
        .expect("强杀后应留下回滚日志文件")
        .len();
    assert!(
        journal_len > 512,
        "强杀后的回滚日志应有页面记录，实际只有 {journal_len} 字节"
    );
    let journal_header = std::fs::read(&journal).expect("读回滚日志");
    assert_eq!(
        &journal_header[..8],
        &[0xd9, 0xd5, 0x05, 0xf9, 0x20, 0xa1, 0x63, 0xd7],
        "回滚日志头应为 SQLite 热日志魔数，否则样本没有形成热回滚日志"
    );
    let post_len = std::fs::metadata(&case.path).expect("读库大小").len();
    assert!(
        post_len > pre_len,
        "强杀时未提交的新页面应已写进库文件（{pre_len} → {post_len} 字节）"
    );

    let probe = recover_copy_267(&case.path, &case.dir.join("probe")).await;
    assert_eq!(
        integrity_check_267(&probe).await,
        "ok",
        "热回滚日志样本被杀后库应可完整打开"
    );
    assert_eq!(
        migration_version_267(&probe).await,
        committed_before,
        "未提交步骤应随热回滚日志撤销，版本停在最后一个已提交版本"
    );
    assert_ne!(
        logical_dump_267(&probe).await,
        pre_dump,
        "已提交的先前版本应保留"
    );
    assert_uncommitted_step_rolled_back_267("usage_v7", &probe).await;
    assert_sample_rows_267(case.name, &probe).await;
    let old_backups = files_in_267(&child_backups);

    let report = run_store_with(
        &Store {
            name: case.name,
            path: case.path.clone(),
            migrations: case.migrations,
        },
        false,
        Some(&case.dir.join("rerun-backups")),
        Some(480),
    )
    .await;
    assert!(report.ok, "热回滚日志样本重跑应成功：{report:?}");
    for suffix in ["-journal", "-wal", "-shm"] {
        let sidecar = PathBuf::from(format!("{}{suffix}", case.path.display()));
        assert!(
            !sidecar.exists(),
            "重跑成功后不应残留旁路文件 {}",
            sidecar.display()
        );
    }
    assert_eq!(report.before_version, committed_before);
    assert_eq!(report.after_version, case.latest_version);
    assert_eq!(
        applied_versions_267(&report),
        (committed_before + 1..=case.latest_version).collect::<Vec<_>>(),
        "重跑应把被撤销的步骤重做一遍"
    );
    assert_eq!(files_in_267(&child_backups), old_backups);
    assert_eq!(
        schema_signature_267(&case.path).await,
        schema_signature_267(&case.reference).await,
        "重跑后结构应到最新"
    );
    assert_eq!(migration_version_267(&case.path).await, case.latest_version);
    assert_eq!(integrity_check_267(&case.path).await, "ok");
    assert_sample_rows_267(case.name, &case.path).await;
    let pool = open(&case.path, true).await.expect("只读打开");
    let events: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM usage_events")
        .fetch_one(&pool)
        .await
        .expect("数用量明细");
    let daily_rows: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM usage_daily")
        .fetch_one(&pool)
        .await
        .expect("数日汇总行");
    let calls: i64 = sqlx::query_scalar("SELECT COALESCE(SUM(calls), 0) FROM usage_daily")
        .fetch_one(&pool)
        .await
        .expect("数日汇总调用");
    let meta: String =
        sqlx::query_scalar("SELECT value FROM usage_meta WHERE key = 'day_offset_minutes'")
            .fetch_one(&pool)
            .await
            .expect("读 usage_meta");
    pool.close().await;
    assert_eq!(events, expected_events, "重跑后明细应完整保留");
    assert_eq!(daily_rows, expected_events, "收尾应按偏移重建全部日汇总行");
    assert_eq!(calls, expected_events, "收尾应重建日汇总调用数");
    assert_eq!(meta, "480", "重跑应补齐收尾偏移");
}

async fn restore_case_267(kind: &'static str) -> (PreparedStore267, i32, &'static str) {
    match kind {
        "registry" => (
            prepare_store_267(case_dir_267("restore-registry"), "registry").await,
            11,
            "remove customer quota scope",
        ),
        "keys" => (
            prepare_store_267(case_dir_267("restore-keys"), "keys").await,
            13,
            "virtual key alias",
        ),
        "usage" => (
            prepare_store_267(case_dir_267("restore-usage"), "usage_v5").await,
            7,
            "rejected requests organization attribution",
        ),
        other => panic!("未知还原类型：{other}"),
    }
}

/// AC-3 终止时机四（改名前）：失败还原途中在暂存完成、旁路清理后或原子改名前被杀，库保持还原前的一致状态，重跑补齐。
#[tokio::test]
async fn interrupt_during_restore_before_rename_leaves_consistent_state_and_rerun_completes() {
    for stage in [
        "restore_staged",
        "restore_after_sidecar_cleanup",
        "restore_before_rename",
    ] {
        for kind in ["registry", "keys", "usage"] {
            let label = format!("{kind}/{stage}");
            let (case, fail_version, _) = restore_case_267(kind).await;
            let pre_dump = logical_dump_267(&case.path).await;
            let trigger = format!("fail_migration_{fail_version}");
            exec_raw_267(
                &case.path,
                &format!(
                    "CREATE TRIGGER {trigger} BEFORE INSERT ON schema_migrations \
                     WHEN NEW.version = {fail_version} \
                     BEGIN SELECT RAISE(ABORT, 'forced {kind} failure'); END"
                ),
            )
            .await;
            let expected_before_rename = match kind {
                "registry" => 10,
                "keys" => 12,
                "usage" => 6,
                _ => unreachable!(),
            };
            let child_backups = case.dir.join("child-backups");
            let spawned = spawn_hook_child_267(
                &case.dir,
                case.name,
                &case.path,
                &child_backups,
                None,
                stage,
            )
            .await;
            kill_at_hook_267(spawned, &label).await;

            let probe = recover_copy_267(&case.path, &case.dir.join("probe")).await;
            assert_eq!(
                integrity_check_267(&probe).await,
                "ok",
                "{label} 还原改名前被杀后库应可完整打开"
            );
            assert_eq!(
                migration_version_267(&probe).await,
                expected_before_rename,
                "{label} 改名前目标应保持失败步骤已回滚、已完成版本完整的状态"
            );
            assert_failed_version_not_applied_267(kind, fail_version, &probe).await;
            assert_sample_rows_267(case.name, &probe).await;
            assert!(
                logical_dump_267(&probe).await != pre_dump,
                "{label} 改名前应保留已提交的先前版本"
            );
            let old_backups = files_in_267(&child_backups);
            let backup = only_file_in_267(&child_backups);
            assert_eq!(
                logical_dump_267(&backup).await,
                pre_dump,
                "{label} 还原源备份应保持动手前快照"
            );

            exec_raw_267(&case.path, &format!("DROP TRIGGER IF EXISTS {trigger}")).await;
            let report = run_store_with(
                &Store {
                    name: case.name,
                    path: case.path.clone(),
                    migrations: case.migrations,
                },
                false,
                Some(&case.dir.join("rerun-backups")),
                None,
            )
            .await;
            assert!(report.ok, "{label} 重跑应成功：{report:?}");
            assert_eq!(report.before_version, expected_before_rename, "{label}");
            assert_eq!(report.after_version, case.latest_version, "{label}");
            assert_eq!(
                applied_versions_267(&report),
                (fail_version..=case.latest_version).collect::<Vec<_>>(),
                "{label} 重跑应从失败步骤补齐到最新"
            );
            assert_eq!(files_in_267(&child_backups), old_backups);
            assert_eq!(
                schema_signature_267(&case.path).await,
                schema_signature_267(&case.reference).await,
                "{label} 重跑后结构应到最新"
            );
            assert_eq!(migration_version_267(&case.path).await, case.latest_version);
            assert_eq!(integrity_check_267(&case.path).await, "ok");
            assert_sample_rows_267(case.name, &case.path).await;
        }
    }
}

/// AC-3 终止时机四（改名后）：失败还原途中在原子改名之后被杀，库是完整动手前备份快照，重跑补齐。
#[tokio::test]
async fn interrupt_during_restore_after_rename_leaves_backup_snapshot_and_rerun_completes() {
    for kind in ["registry", "keys", "usage"] {
        let (case, fail_version, _) = restore_case_267(kind).await;
        let pre_dump = logical_dump_267(&case.path).await;
        let trigger = format!("fail_migration_{fail_version}");
        exec_raw_267(
            &case.path,
            &format!(
                "CREATE TRIGGER {trigger} BEFORE INSERT ON schema_migrations \
                 WHEN NEW.version = {fail_version} \
                 BEGIN SELECT RAISE(ABORT, 'forced {kind} failure'); END"
            ),
        )
        .await;
        let child_backups = case.dir.join("child-backups");
        let spawned = spawn_hook_child_267(
            &case.dir,
            case.name,
            &case.path,
            &child_backups,
            None,
            "restore_after_rename",
        )
        .await;
        kill_at_hook_267(spawned, kind).await;

        let probe = recover_copy_267(&case.path, &case.dir.join("probe")).await;
        assert_eq!(
            integrity_check_267(&probe).await,
            "ok",
            "{kind} 还原改名后被杀后库应可完整打开"
        );
        assert_eq!(
            migration_version_267(&probe).await,
            case.before_version,
            "{kind} 改名后库应是完整的动手前备份快照"
        );
        assert_eq!(
            logical_dump_267(&probe).await,
            pre_dump,
            "{kind} 改名后库内容应与动手前备份一致"
        );
        assert_failed_version_not_applied_267(kind, fail_version, &probe).await;
        assert_sample_rows_267(case.name, &probe).await;
        let old_backups = files_in_267(&child_backups);
        let backup = only_file_in_267(&child_backups);
        assert_eq!(
            logical_dump_267(&backup).await,
            pre_dump,
            "{kind} 还原源备份不应被改动"
        );

        exec_raw_267(&case.path, &format!("DROP TRIGGER IF EXISTS {trigger}")).await;
        let report = run_store_with(
            &Store {
                name: case.name,
                path: case.path.clone(),
                migrations: case.migrations,
            },
            false,
            Some(&case.dir.join("rerun-backups")),
            None,
        )
        .await;
        assert!(report.ok, "{kind} 重跑应成功：{report:?}");
        assert_eq!(report.before_version, case.before_version, "{kind}");
        assert_eq!(report.after_version, case.latest_version, "{kind}");
        assert_eq!(
            applied_versions_267(&report),
            (case.before_version + 1..=case.latest_version).collect::<Vec<_>>(),
            "{kind} 重跑应从动手前备份补齐全部步骤"
        );
        assert_eq!(files_in_267(&child_backups), old_backups);
        assert_eq!(
            schema_signature_267(&case.path).await,
            schema_signature_267(&case.reference).await,
            "{kind} 重跑后结构应到最新"
        );
        assert_eq!(migration_version_267(&case.path).await, case.latest_version);
        assert_eq!(integrity_check_267(&case.path).await, "ok");
        assert_sample_rows_267(case.name, &case.path).await;
    }
}

/// AC-3 收尾提交后被杀：收尾已随最后版本提交，库完整到最新，重跑为空操作。
#[tokio::test]
async fn interrupt_after_finalize_commit_leaves_complete_store_and_rerun_is_noop() {
    let case = prepare_store_267(case_dir_267("after-finalize"), "usage").await;
    let pre_dump = logical_dump_267(&case.path).await;
    let child_backups = case.dir.join("child-backups");
    let spawned = spawn_hook_child_267(
        &case.dir,
        case.name,
        &case.path,
        &child_backups,
        Some(480),
        "after_finalize_commit",
    )
    .await;
    kill_at_hook_267(spawned, "usage").await;

    let probe = recover_copy_267(&case.path, &case.dir.join("probe")).await;
    assert_eq!(integrity_check_267(&probe).await, "ok");
    assert_eq!(migration_version_267(&probe).await, 10);
    let rejected = columns_of(&probe, "rejected_requests").await;
    assert!(
        rejected.contains(&"organization_id".to_string()),
        "收尾提交后最新版应已生效：{rejected:?}"
    );
    let pool = open(&probe, true).await.expect("只读打开");
    let meta: String =
        sqlx::query_scalar("SELECT value FROM usage_meta WHERE key = 'day_offset_minutes'")
            .fetch_one(&pool)
            .await
            .expect("读 usage_meta");
    let calls: i64 = sqlx::query_scalar("SELECT COALESCE(SUM(calls), 0) FROM usage_daily")
        .fetch_one(&pool)
        .await
        .expect("数日汇总");
    pool.close().await;
    assert_eq!(meta, "480", "收尾应已随最后版本提交");
    assert_eq!(calls, 1);
    assert_sample_rows_267(case.name, &probe).await;
    assert_ne!(logical_dump_267(&probe).await, pre_dump);
    let old_backups = files_in_267(&child_backups);
    let before_bytes = std::fs::read(&case.path).expect("读库");

    let rerun_backups = case.dir.join("rerun-backups");
    let report = run_store_with(
        &Store {
            name: case.name,
            path: case.path.clone(),
            migrations: case.migrations,
        },
        false,
        Some(&rerun_backups),
        Some(480),
    )
    .await;
    assert!(report.ok, "重跑应成功：{report:?}");
    assert_eq!(report.before_version, 10);
    assert_eq!(report.after_version, 10);
    assert!(report.pending.is_empty(), "{report:?}");
    assert!(report.applied.is_empty(), "{report:?}");
    assert!(report.backup.is_none(), "空操作不应再生成备份：{report:?}");
    assert!(dir_empty_267(&rerun_backups), "空操作不应写入备份目录");
    assert_eq!(std::fs::read(&case.path).expect("读库"), before_bytes);
    assert_eq!(files_in_267(&child_backups), old_backups);
    assert_eq!(
        schema_signature_267(&case.path).await,
        schema_signature_267(&case.reference).await
    );
    assert_eq!(integrity_check_267(&case.path).await, "ok");
}
