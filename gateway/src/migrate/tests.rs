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

fn temp_store(tag: &str) -> (PathBuf, PathBuf) {
    let dir = std::env::temp_dir().join(format!(
        "m13-migrate-{tag}-{}",
        uuid::Uuid::new_v4().simple()
    ));
    std::fs::create_dir_all(&dir).expect("建临时目录");
    let path = dir.join("store.db");
    std::fs::File::create(&path).expect("建空库文件");
    (dir, path)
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
    sqlx::query(sql).execute(&pool).await.expect("执行");
    pool.close().await;
}

/// 全新登记库：迁移完的列集合与建表脚本逐列一致（这是防漂移的那把尺子）。
#[tokio::test]
async fn fresh_registry_matches_the_schema_file() {
    let (_dir, path) = temp_store("fresh-registry");
    let report = run_store(&store("registry", &path, REGISTRY), false, None).await;
    assert!(report.ok, "{report:?}");
    assert_eq!(report.before_version, 0);
    assert_eq!(report.after_version, 9);
    assert_eq!(report.applied.len(), 9);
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
    assert_eq!(keys_report.after_version, 8);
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
            "contact_email"
        ]
    );
    assert_eq!(
        columns_of(&keys, "dictionary_entries").await,
        ["kind", "id", "tenant_id", "name", "enabled"]
    );
    assert_eq!(
        columns_of(&keys, "subjects").await,
        ["id", "tenant_id", "kind", "org_id", "enabled", "name"]
    );
    assert_eq!(
        columns_of(&keys, "virtual_keys").await,
        [
            "id",
            "tenant_id",
            "subject_id",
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
    assert_eq!(
        columns_of(&keys, "customers").await,
        [
            "id",
            "tenant_id",
            "name",
            "alias",
            "metadata",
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
    assert_eq!(usage_report.after_version, 5);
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
            "customer_id",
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
            "customer_id",
        ]
    );
    assert_eq!(columns_of(&usage, "usage_meta").await, ["key", "value"]);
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
    assert_eq!(report.after_version, 5);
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
    assert_eq!(again.after_version, 5);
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
    assert_eq!(report.after_version, 5);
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
    assert_eq!(report.after_version, 8);
    assert_eq!(report.pending.len(), 8);
    assert_eq!(report.applied.len(), 8);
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
    let row = sqlx::query(
        "SELECT tenant_id, subject_id, key_hash, enabled FROM virtual_keys WHERE id = 'k1'",
    )
    .fetch_one(&pool)
    .await
    .expect("读老行");
    assert_eq!(row.get::<String, _>("key_hash"), "hash-1");
    assert_eq!(row.get::<i64, _>("enabled"), 1);
    pool.close().await;

    // 再跑一次：空操作，不产生新备份。
    let again = run_store(&store("keys", &path, KEYS), false, None).await;
    assert!(again.ok, "{again:?}");
    assert!(again.pending.is_empty());
    assert!(again.applied.is_empty());
    assert!(again.backup.is_none());
    assert_eq!(again.after_version, 8);
}

/// 预览：一个字节都不写（连迁移记录表都不建）。
#[tokio::test]
async fn plan_mode_writes_nothing() {
    let (_dir, path) = temp_store("plan");
    exec(&path, "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL);").await;
    let before = std::fs::read(&path).expect("读文件");
    let report = run_store(&store("keys", &path, KEYS), true, None).await;
    assert!(report.ok, "{report:?}");
    assert_eq!(report.pending.len(), 8);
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
             INSERT INTO schema_migrations VALUES (9, 'from the future', '2030-01-01T00:00:00Z');",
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
    assert_eq!(report.after_version, 8);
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
    assert_eq!(report.after_version, 8);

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
    // 旧表旧列保留；person 主体补上了组织成员关系（v8），agent 不补。
    assert_eq!(
        sqlx::query_scalar::<_, i64>("SELECT COUNT(*) FROM subjects")
            .fetch_one(&pool)
            .await
            .expect("数 subjects"),
        2
    );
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
    assert_eq!(again.after_version, 8);
}

/// 用量库 v5：旧明细回填 user_id / agent_id，日汇总重建出四维新维度（team/customer 留空）。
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
    assert_eq!(report.after_version, 5);

    let pool = open(&path, true).await.expect("只读打开");
    let events = sqlx::query(
        "SELECT request_id, user_id, team_id, agent_id, customer_id FROM usage_events ORDER BY request_id",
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
    assert_eq!(e1.get::<Option<String>, _>("customer_id"), None);
    let e2 = &events[1];
    assert_eq!(
        e2.get::<Option<String>, _>("agent_id").as_deref(),
        Some("a1")
    );
    assert_eq!(e2.get::<Option<String>, _>("user_id"), None);

    let daily = sqlx::query(
        "SELECT virtual_key_id, user_id, team_id, agent_id, customer_id, calls FROM usage_daily ORDER BY virtual_key_id",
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
    assert_eq!(u.get::<String, _>("customer_id"), "");
    assert_eq!(u.get::<i64, _>("calls"), 1);
    let a = &daily[1];
    assert_eq!(a.get::<String, _>("agent_id"), "a1");
    assert_eq!(a.get::<String, _>("user_id"), "");
    pool.close().await;

    let again = run_store(&store("usage", &path, USAGE), false, None).await;
    assert!(again.ok, "{again:?}");
    assert!(again.pending.is_empty());
    assert_eq!(again.after_version, 5);
}

/// 登记库 v9：quota_policies 作用域扩到身份模型六类，已有策略原样保留，新 scope 可写入。
#[tokio::test]
async fn registry_v9_extends_quota_scope_kinds_and_preserves_policies() {
    let (_dir, path) = temp_store("registry-v9");
    exec(
        &path,
        "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL);\
         INSERT INTO schema_migrations VALUES (8, 'model catalog, visibility and quotas', '2026-12-19T00:00:00Z');\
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
    assert_eq!(report.after_version, 9);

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
    for (kind, id) in [("team", "tm1"), ("team_member", "tm1:u1"), ("user", "u1")] {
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
