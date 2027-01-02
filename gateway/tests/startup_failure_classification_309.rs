//! 议题 #309 AC-1 至 AC-3：启动失败原因归类与文案（真实网关二进制 + 临时密钥库样本）。
//!
//! 覆盖：
//! - AC-1：探测阶段读错误（非 SQLite 文件、截断库、损坏 schema 页、WAL 缺 -wal/-shm 且目录只读、
//!   排他锁等待 5 秒忙超时、FTS 影子表损坏致元数据复核不可读）一律归「读不出来」文案 A2，
//!   不出现缺表或缺列字样，不含库路径、哨兵与底层错误原文；
//! - AC-2：8 张必需表逐表缺失、每表代表必需列缺失、按声明顺序报第一个缺失项、0 字节文件报缺
//!   `virtual_keys` 表；打不开保持 A1（路径不存在、路径是目录、无读取权限）；缺可选列旧库与
//!   合法库可启动并处理请求；
//! - AC-3：三类文案互不混淆、重复启动逐字稳定、退出码 2、不监听、无敏感信息泄露；
//!   配置错误与未实现存储文案不变。
//!
//! 夹具只用明显测试哨兵（`agw-309-*`），不读本机库/口令；临时目录与库文件（含 `-wal`/`-shm`/
//! `-journal`）在 Drop 自清；权限样本在 root 等特权环境打印可见 SKIP，不假通过；不写死绝对时间。

mod common;

use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use common::{gateway_bin, mock_upstream, spawn_gateway, TestGateway};
use serde_json::json;
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::SqlitePool;
use wiremock::matchers::method;
use wiremock::{Mock, MockServer, ResponseTemplate};

const A1_OPEN: &str = "GATEWAY_KEYS_SQLITE_PATH cannot be opened as a read-only SQLite database";
const A2_UNREADABLE: &str = "GATEWAY_KEYS_SQLITE_PATH cannot be read by a read-only connection (the database may be locked, corrupted or truncated, may not be a valid SQLite database, or a read failed with an I/O or read-only error; for a WAL database this also happens when the -wal/-shm files are absent and the directory is not writable)";
const A3_TABLE_PREFIX: &str = "GATEWAY_KEYS_SQLITE_PATH is missing a required table `";
const A3_COLUMN_PREFIX: &str = "GATEWAY_KEYS_SQLITE_PATH is missing a required column `";

/// 底层驱动错误原文与结构化提示：启动失败文案不得回显这些字样。
const DRIVER_ERROR_FRAGMENTS: [&str; 9] = [
    "no such table",
    "no such column",
    "database is locked",
    "disk image is malformed",
    "file is not a database",
    "unable to open database file",
    "vtable constructor",
    "unknown function",
    "no such module",
];

const ANTHROPIC_OK: &str = r#"{"id":"msg_309","type":"message","role":"assistant","model":"claude-x","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":10,"output_tokens":7}}"#;

const FULL_TABLES: [(&str, &str); 8] = [
    (
        "virtual_keys",
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, expires_at TEXT, allowed_models TEXT, blocked INTEGER NOT NULL DEFAULT 0, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0)",
    ),
    (
        "organizations",
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, models TEXT)",
    ),
    (
        "users",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
    ),
    (
        "organization_memberships",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
    ),
    (
        "teams",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, enabled INTEGER NOT NULL, models TEXT)",
    ),
    (
        "team_memberships",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
    ),
    (
        "projects",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, enabled INTEGER NOT NULL, models TEXT)",
    ),
    (
        "agents",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
    ),
];

/// 缺全部可选列的旧库：仍须正常启动并处理请求。
const LEGACY_TABLES: [(&str, &str); 8] = [
    (
        "virtual_keys",
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0)",
    ),
    (
        "organizations",
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)",
    ),
    (
        "users",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
    ),
    (
        "organization_memberships",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
    ),
    (
        "teams",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, enabled INTEGER NOT NULL)",
    ),
    (
        "team_memberships",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
    ),
    (
        "projects",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, enabled INTEGER NOT NULL)",
    ),
    (
        "agents",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
    ),
];

/// 8 张必需表各挑一列非主键必需列做缺列样本；顺序与静态必需清单声明顺序一致。
const REQUIRED_COLUMN_SAMPLES: [(&str, &str); 8] = [
    ("virtual_keys", "agent_id"),
    ("organizations", "kind"),
    ("users", "status"),
    ("organization_memberships", "enabled"),
    ("teams", "organization_id"),
    ("team_memberships", "enabled"),
    ("projects", "team_id"),
    ("agents", "kill_switch"),
];

const VALID_SEED: &str = "
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o1','t1','internal',1);
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u1','t1',1,'active');
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u1','o1',1);
";

const STARTUP_KEY: &str = "agw-309-startup-key-0001";
const STARTUP_PATH_TIMEOUT: Duration = Duration::from_secs(10);
const LOCK_PATH_TIMEOUT: Duration = Duration::from_secs(20);

struct TempDir {
    path: PathBuf,
}

impl TempDir {
    fn new(prefix: &str) -> Self {
        let path = std::env::temp_dir().join(format!("{prefix}-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&path).expect("create temp dir");
        Self { path }
    }

    fn join(&self, name: impl AsRef<Path>) -> PathBuf {
        self.path.join(name)
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        fn make_writable(path: &Path) {
            let Ok(meta) = std::fs::symlink_metadata(path) else {
                return;
            };
            let mut perms = meta.permissions();
            if meta.is_dir() {
                perms.set_mode(0o700);
                let _ = std::fs::set_permissions(path, perms);
                if let Ok(entries) = std::fs::read_dir(path) {
                    for entry in entries.flatten() {
                        make_writable(&entry.path());
                    }
                }
            } else {
                perms.set_mode(0o600);
                let _ = std::fs::set_permissions(path, perms);
            }
        }
        make_writable(&self.path);
        let _ = std::fs::remove_dir_all(&self.path);
    }
}

/// 只读目录守卫：构造时 chmod 0555，Drop 时恢复 0755，保证失败路径也能清理临时目录。
struct ReadOnlyDir {
    path: PathBuf,
}

impl ReadOnlyDir {
    fn lock(path: &Path) -> Self {
        let mut perms = std::fs::metadata(path).expect("stat dir").permissions();
        perms.set_mode(0o555);
        std::fs::set_permissions(path, perms).expect("chmod dir");
        Self {
            path: path.to_path_buf(),
        }
    }
}

impl Drop for ReadOnlyDir {
    fn drop(&mut self) {
        let _ = std::fs::set_permissions(&self.path, std::fs::Permissions::from_mode(0o755));
    }
}

fn key_hash(plaintext: &str) -> String {
    Sha256::digest(plaintext.as_bytes())
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

async fn open_rw(path: &Path) -> SqlitePool {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(path)
                .create_if_missing(true),
        )
        .await
        .expect("open fixture db")
}

async fn write_db(
    path: &Path,
    tables: &[(&str, &str)],
    seed: &str,
    key: Option<(&str, &str)>,
    wal: bool,
) {
    let pool = open_rw(path).await;
    if wal {
        let mode = sqlx::query_scalar::<_, String>("PRAGMA journal_mode=WAL")
            .fetch_one(&pool)
            .await
            .expect("set WAL");
        assert_eq!(mode.to_lowercase(), "wal");
    }
    for (_, ddl) in tables {
        sqlx::query(sqlx::AssertSqlSafe(*ddl))
            .execute(&pool)
            .await
            .expect("create table");
    }
    for statement in seed.split(';') {
        let statement = statement.trim();
        if statement.is_empty() {
            continue;
        }
        sqlx::query(sqlx::AssertSqlSafe(statement))
            .execute(&pool)
            .await
            .expect("seed db");
    }
    if let Some((id, plaintext)) = key {
        sqlx::query(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id) VALUES (?1,'t1',?2,1,'u1','o1')",
        )
        .bind(id)
        .bind(key_hash(plaintext))
        .execute(&pool)
        .await
        .expect("insert startup key");
    }
    pool.close().await;
}

async fn drop_table(db: &Path, table: &str) {
    let pool = open_rw(db).await;
    sqlx::query(sqlx::AssertSqlSafe(format!("DROP TABLE {table}")))
        .execute(&pool)
        .await
        .expect("drop table");
    pool.close().await;
}

async fn drop_column(db: &Path, table: &str, column: &str) {
    let pool = open_rw(db).await;
    sqlx::query(sqlx::AssertSqlSafe(format!(
        "ALTER TABLE {table} DROP COLUMN {column}"
    )))
    .execute(&pool)
    .await
    .expect("drop column");
    pool.close().await;
}

struct StartupResult {
    exit_code: Option<i32>,
    stdout: String,
    stderr: String,
    elapsed: Duration,
}

fn base_env() -> Vec<(String, String)> {
    vec![
        ("GATEWAY_LISTEN_ADDR".into(), "127.0.0.1:0".into()),
        (
            "GATEWAY_UPSTREAM_BASE_URL".into(),
            "http://127.0.0.1:9".into(),
        ),
        ("GATEWAY_UPSTREAM_ALLOW_HTTP".into(), "1".into()),
        ("GATEWAY_TOKEN".into(), "test-client-placeholder-309".into()),
        (
            "DEEPSEEK_API_KEY".into(),
            "test-upstream-placeholder-309".into(),
        ),
        ("RUST_LOG".into(), "info".into()),
    ]
}

fn run_gateway_until_exit(extra: &[(&str, &str)], wait: Duration) -> StartupResult {
    let mut env = base_env();
    for (key, value) in extra {
        env.push(((*key).to_string(), (*value).to_string()));
    }
    let started = Instant::now();
    let mut child = Command::new(gateway_bin())
        .env_clear()
        .env("PATH", std::env::var("PATH").unwrap_or_default())
        .envs(env)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn gateway binary");
    let deadline = Instant::now() + wait;
    loop {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    panic!("网关 {wait:?} 内未退出（本应拒绝启动）；extra={extra:?}");
                }
                std::thread::sleep(Duration::from_millis(20));
            }
            Err(error) => panic!("try_wait 失败: {error}"),
        }
    }
    let elapsed = started.elapsed();
    let output = child.wait_with_output().expect("collect gateway output");
    StartupResult {
        exit_code: output.status.code(),
        stdout: String::from_utf8_lossy(&output.stdout).into_owned(),
        stderr: String::from_utf8_lossy(&output.stderr).into_owned(),
        elapsed,
    }
}

fn run_keys_gateway_until_exit(path: &Path, wait: Duration) -> StartupResult {
    let path_text = path.to_string_lossy().into_owned();
    run_gateway_until_exit(
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", path_text.as_str()),
        ],
        wait,
    )
}

/// 断言启动失败：退出码 2、标准错误只有一行且与期望文案逐字一致、不监听、不回显底层错误原文。
fn assert_failure(result: &StartupResult, expected_line: &str, forbidden: &[&str]) {
    assert_eq!(
        result.exit_code,
        Some(2),
        "启动失败必须退出码 2；stderr={}",
        result.stderr
    );
    let stderr = result.stderr.trim_end();
    assert_eq!(
        stderr, expected_line,
        "stderr 应与期望文案逐字一致；实际 stderr={:?}",
        result.stderr
    );
    assert!(
        !stderr.contains('\n'),
        "标准错误应只有一行文案：{:?}",
        result.stderr
    );
    assert!(
        !result.stderr.contains("listening") && !result.stdout.contains("\"listening\""),
        "启动失败不得进入监听：stderr={} stdout={}",
        result.stderr,
        result.stdout
    );
    for fragment in DRIVER_ERROR_FRAGMENTS {
        assert!(
            !result.stderr.contains(fragment),
            "stderr 不得回显底层错误原文 `{fragment}`：{}",
            result.stderr
        );
    }
    for value in forbidden {
        assert!(!value.is_empty(), "forbidden 列表不得出现空串");
        assert!(
            !result.stderr.contains(value),
            "stderr 不得含 `{value}`：{}",
            result.stderr
        );
        assert!(
            !result.stdout.contains(value),
            "stdout 不得含 `{value}`：{}",
            result.stdout
        );
    }
}

fn assert_a1(result: &StartupResult, forbidden: &[&str]) {
    assert_failure(result, A1_OPEN, forbidden);
    let stderr = result.stderr.to_lowercase();
    for word in ["missing", "table", "column", "cannot be read"] {
        assert!(
            !stderr.contains(word),
            "打不开文案不得出现 `{word}`：{}",
            result.stderr
        );
    }
}

/// A2 文案不得出现缺表/缺列提示。
///
/// 已审定稿 A2 含 `writable`（内含子串 `table`），不能用裸子串禁止；改为词边界语义检查：
/// 独立词 `table`/`tables`/`column`/`columns` 与 `missing` 均不得出现（覆盖
/// `missing a required table`、`required column`、`no such table` 等缺表缺列短语），
/// `writable` 不命中。
fn contains_missing_schema_hint(text: &str) -> bool {
    let lower = text.to_lowercase();
    if lower.contains("missing") {
        return true;
    }
    lower
        .split(|c: char| !c.is_ascii_alphanumeric() && c != '_')
        .any(|token| matches!(token, "table" | "tables" | "column" | "columns"))
}

fn assert_a2(result: &StartupResult, forbidden: &[&str]) {
    assert_failure(result, A2_UNREADABLE, forbidden);
    assert!(
        !contains_missing_schema_hint(&result.stderr),
        "读不出来文案不得出现缺表/缺列提示：{}",
        result.stderr
    );
}

fn assert_a3(result: &StartupResult, expected_line: &str, forbidden: &[&str]) {
    assert_failure(result, expected_line, forbidden);
    let stderr = result.stderr.to_lowercase();
    for word in ["cannot be read", "cannot be opened"] {
        assert!(
            !stderr.contains(word),
            "结构不对文案不得出现 `{word}`：{}",
            result.stderr
        );
    }
}

fn dir_writable_despite_mode(dir: &Path) -> bool {
    let probe = dir.join(".agw-309-privilege-probe");
    match std::fs::write(&probe, b"x") {
        Ok(()) => {
            let _ = std::fs::remove_file(&probe);
            true
        }
        Err(_) => false,
    }
}

// ─── AC-1：探测阶段读错误归「读不出来」 ─────────────────────────────────────

#[tokio::test]
async fn ac1_non_sqlite_file_is_unreadable() {
    let root = TempDir::new("aigateway-309-garbage");
    let garbage = root.join("garbage.db");
    let garbage_sentinel = "agw-309-not-a-sqlite-sentinel";
    std::fs::write(&garbage, garbage_sentinel).expect("write garbage db");
    let result = run_keys_gateway_until_exit(&garbage, STARTUP_PATH_TIMEOUT);
    assert_a2(&result, &[&garbage.to_string_lossy(), garbage_sentinel]);
}

#[tokio::test]
async fn ac1_truncated_database_is_unreadable() {
    let root = TempDir::new("aigateway-309-truncated");
    let base = root.join("base.db");
    write_db(&base, &FULL_TABLES, VALID_SEED, None, false).await;
    let base_bytes = std::fs::read(&base).expect("read base db");

    // 截断库：只留前 100 字节 → sqlite_master 首查报 malformed → A2。
    let truncated = root.join("truncated.db");
    std::fs::write(&truncated, &base_bytes[..100]).expect("write truncated db");
    let result = run_keys_gateway_until_exit(&truncated, STARTUP_PATH_TIMEOUT);
    assert_a2(&result, &[&truncated.to_string_lossy()]);
}

#[tokio::test]
async fn ac1_corrupt_schema_page_is_unreadable() {
    let root = TempDir::new("aigateway-309-corrupt");
    let base = root.join("base.db");
    write_db(&base, &FULL_TABLES, VALID_SEED, None, false).await;
    let mut damaged = std::fs::read(&base).expect("read base db");

    // 损坏 schema 页：page 1 头部之后 40 字节改 0xFF → malformed → A2。
    for byte in &mut damaged[100..140] {
        *byte = 0xFF;
    }
    let corrupt = root.join("corrupt-page1.db");
    std::fs::write(&corrupt, &damaged).expect("write corrupt db");
    let result = run_keys_gateway_until_exit(&corrupt, STARTUP_PATH_TIMEOUT);
    assert_a2(&result, &[&corrupt.to_string_lossy()]);
}

#[tokio::test]
async fn ac1_fts_shadow_failure_is_unreadable_not_schema() {
    let root = TempDir::new("aigateway-309-fts");
    let base = root.join("base.db");
    write_db(&base, &FULL_TABLES, VALID_SEED, None, false).await;

    // FTS 影子表损坏：agents 表存在，但 vtable 构造失败；探测查询失败后元数据复核也不可读 → A2
    // （基线实现会把它误报成缺表或缺列）。
    let fts_broken = root.join("fts-broken.db");
    std::fs::copy(&base, &fts_broken).expect("copy base db");
    {
        let pool = open_rw(&fts_broken).await;
        sqlx::query("DROP TABLE agents")
            .execute(&pool)
            .await
            .expect("drop agents");
        sqlx::query("CREATE VIRTUAL TABLE agents USING fts5(id, tenant_id, enabled, kill_switch)")
            .execute(&pool)
            .await
            .expect("create fts agents");
        sqlx::query("DROP TABLE agents_config")
            .execute(&pool)
            .await
            .expect("drop fts config");
        pool.close().await;
    }
    let result = run_keys_gateway_until_exit(&fts_broken, STARTUP_PATH_TIMEOUT);
    assert_a2(&result, &[&fts_broken.to_string_lossy()]);
}

#[tokio::test]
async fn ac1_wal_missing_sidecars_readonly_dir_is_unreadable() {
    let root = TempDir::new("aigateway-309-wal");
    let wal_marker = format!("agw-309-wal-{}", uuid::Uuid::new_v4().simple());
    let wal_dir = root.join(&wal_marker);
    std::fs::create_dir_all(&wal_dir).expect("create wal dir");
    let wal_db = wal_dir.join("keys.db");
    write_db(&wal_db, &FULL_TABLES, VALID_SEED, None, true).await;
    for suffix in ["-wal", "-shm"] {
        let _ = std::fs::remove_file(format!("{}{suffix}", wal_db.display()));
    }
    let read_only_dir = ReadOnlyDir::lock(&wal_dir);
    if dir_writable_despite_mode(&wal_dir) {
        eprintln!(
            "SKIP(AC-1 WAL 缺旁路且目录只读): 当前以 root/特权运行，0555 目录仍可写，样本无法构造"
        );
    } else {
        let result = run_keys_gateway_until_exit(&wal_db, STARTUP_PATH_TIMEOUT);
        assert_a2(&result, &[&wal_db.to_string_lossy(), wal_marker.as_str()]);
    }
    drop(read_only_dir);
}

#[tokio::test]
async fn ac1_exclusive_lock_reports_unreadable_after_busy_timeout() {
    let root = TempDir::new("aigateway-309-lock");
    let db = root.join("locked.db");
    write_db(&db, &FULL_TABLES, VALID_SEED, None, false).await;

    let locker = open_rw(&db).await;
    sqlx::query("BEGIN EXCLUSIVE")
        .execute(&locker)
        .await
        .expect("acquire exclusive lock");

    let result = run_keys_gateway_until_exit(&db, LOCK_PATH_TIMEOUT);

    sqlx::query("ROLLBACK")
        .execute(&locker)
        .await
        .expect("release exclusive lock");
    locker.close().await;

    assert_a2(&result, &[&db.to_string_lossy()]);
    assert!(
        result.elapsed >= Duration::from_secs(4),
        "排他锁样本应在等满 5 秒忙等待窗口后才失败，实际耗时 {:?}",
        result.elapsed
    );
}

// ─── AC-2：真缺表/缺列归结构不对并点名；打不开保持；旧库兼容 ─────────────────

#[tokio::test]
async fn ac2_missing_required_tables_are_named_in_order() {
    let root = TempDir::new("aigateway-309-missing-tables");
    let base = root.join("base.db");
    write_db(&base, &FULL_TABLES, VALID_SEED, None, false).await;

    for (table, _) in FULL_TABLES {
        let missing_table = root.join(format!("missing-table-{table}.db"));
        std::fs::copy(&base, &missing_table).expect("copy base db");
        drop_table(&missing_table, table).await;
        let expected = format!("{A3_TABLE_PREFIX}{table}`");
        let result = run_keys_gateway_until_exit(&missing_table, STARTUP_PATH_TIMEOUT);
        assert_a3(&result, &expected, &[&missing_table.to_string_lossy()]);
    }

    // 固定顺序：同时缺 virtual_keys 与 agents 表 → 报声明顺序在前的 virtual_keys。
    let order_tables = root.join("order-tables.db");
    std::fs::copy(&base, &order_tables).expect("copy base db");
    drop_table(&order_tables, "agents").await;
    drop_table(&order_tables, "virtual_keys").await;
    let result = run_keys_gateway_until_exit(&order_tables, STARTUP_PATH_TIMEOUT);
    assert_a3(
        &result,
        &format!("{A3_TABLE_PREFIX}virtual_keys`"),
        &[&order_tables.to_string_lossy()],
    );
}

#[tokio::test]
async fn ac2_missing_required_columns_are_named_in_order() {
    let root = TempDir::new("aigateway-309-missing-columns");
    let base = root.join("base.db");
    write_db(&base, &FULL_TABLES, VALID_SEED, None, false).await;

    for (table, column) in REQUIRED_COLUMN_SAMPLES {
        let missing_column = root.join(format!("missing-column-{table}-{column}.db"));
        std::fs::copy(&base, &missing_column).expect("copy base db");
        drop_column(&missing_column, table, column).await;
        let expected = format!("{A3_COLUMN_PREFIX}{table}.{column}`");
        let result = run_keys_gateway_until_exit(&missing_column, STARTUP_PATH_TIMEOUT);
        assert_a3(&result, &expected, &[&missing_column.to_string_lossy()]);
    }

    // 固定顺序：同时缺 agents.kill_switch 与 virtual_keys.agent_id → 报 virtual_keys.agent_id。
    let order_columns = root.join("order-columns.db");
    std::fs::copy(&base, &order_columns).expect("copy base db");
    drop_column(&order_columns, "agents", "kill_switch").await;
    drop_column(&order_columns, "virtual_keys", "agent_id").await;
    let result = run_keys_gateway_until_exit(&order_columns, STARTUP_PATH_TIMEOUT);
    assert_a3(
        &result,
        &format!("{A3_COLUMN_PREFIX}virtual_keys.agent_id`"),
        &[&order_columns.to_string_lossy()],
    );

    // 同表多列缺失按列声明顺序：virtual_keys 缺 tenant_id 与 enabled → 报 virtual_keys.tenant_id。
    let order_same_table = root.join("order-same-table.db");
    std::fs::copy(&base, &order_same_table).expect("copy base db");
    drop_column(&order_same_table, "virtual_keys", "enabled").await;
    drop_column(&order_same_table, "virtual_keys", "tenant_id").await;
    let result = run_keys_gateway_until_exit(&order_same_table, STARTUP_PATH_TIMEOUT);
    assert_a3(
        &result,
        &format!("{A3_COLUMN_PREFIX}virtual_keys.tenant_id`"),
        &[&order_same_table.to_string_lossy()],
    );
}

#[tokio::test]
async fn ac2_zero_byte_database_is_missing_virtual_keys_table() {
    let root = TempDir::new("aigateway-309-zero");
    // 0 字节文件：SQLite 视为合法空库 → 结构不对（缺第一张必需表 virtual_keys）。
    let zero = root.join("zero-byte.db");
    std::fs::File::create(&zero).expect("create zero-byte db");
    let result = run_keys_gateway_until_exit(&zero, STARTUP_PATH_TIMEOUT);
    assert_a3(
        &result,
        &format!("{A3_TABLE_PREFIX}virtual_keys`"),
        &[&zero.to_string_lossy()],
    );
}

#[tokio::test]
async fn ac2_open_failures_keep_single_open_message() {
    let root = TempDir::new("aigateway-309-open");

    // 路径不存在（父目录不存在）。
    let missing_marker = format!("agw-309-missing-dir-{}", uuid::Uuid::new_v4().simple());
    let missing = root.join(&missing_marker).join("keys.db");
    let result = run_keys_gateway_until_exit(&missing, STARTUP_PATH_TIMEOUT);
    assert_a1(
        &result,
        &[missing.to_string_lossy().as_ref(), missing_marker.as_str()],
    );

    // 路径是目录。
    let dir_marker = format!("agw-309-dir-{}", uuid::Uuid::new_v4().simple());
    let dir = root.join(&dir_marker);
    std::fs::create_dir_all(&dir).expect("create dir fixture");
    let result = run_keys_gateway_until_exit(&dir, STARTUP_PATH_TIMEOUT);
    assert_a1(
        &result,
        &[dir.to_string_lossy().as_ref(), dir_marker.as_str()],
    );

    // 文件无读取权限（root 等特权环境打印可见 SKIP，不假通过）。
    let base = root.join("base.db");
    write_db(&base, &FULL_TABLES, VALID_SEED, None, false).await;
    let noperm = root.join("no-perm.db");
    std::fs::copy(&base, &noperm).expect("copy base db");
    std::fs::set_permissions(&noperm, std::fs::Permissions::from_mode(0o000)).expect("chmod 000");
    let privileged = std::fs::read(&noperm).is_ok();
    if privileged {
        eprintln!(
            "SKIP(AC-2 无读取权限文件): 当前以 root/特权运行，chmod 000 仍可读，样本无法构造"
        );
    } else {
        let result = run_keys_gateway_until_exit(&noperm, STARTUP_PATH_TIMEOUT);
        assert_a1(&result, &[noperm.to_string_lossy().as_ref()]);
    }
    let _ = std::fs::set_permissions(&noperm, std::fs::Permissions::from_mode(0o644));
}

async fn spawn_keys_gateway(db: &Path) -> (MockServer, TestGateway) {
    let (upstream, base) = mock_upstream().await;
    let db_path = db.to_string_lossy().into_owned();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", db_path.as_str()),
        ],
    )
    .await;
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(ANTHROPIC_OK.as_bytes().to_vec(), "application/json"),
        )
        .mount(&upstream)
        .await;
    (upstream, gw)
}

async fn assert_healthz_ok(gw: &TestGateway) {
    let resp = reqwest::Client::builder()
        .no_proxy()
        .build()
        .expect("build client")
        .get(format!("{}/healthz", gw.base))
        .send()
        .await
        .expect("GET /healthz");
    assert_eq!(resp.status(), 200, "合法身份库启动后 /healthz 应 200");
    assert_eq!(resp.text().await.expect("healthz body"), "ok");
}

async fn post_messages(gw: &TestGateway, key: &str) -> (u16, String) {
    let resp = reqwest::Client::builder()
        .no_proxy()
        .build()
        .expect("build client")
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {key}"))
        .header("content-type", "application/json")
        .body(
            json!({"model":"claude-x","max_tokens":8,"messages":[{"role":"user","content":"hi"}]})
                .to_string(),
        )
        .send()
        .await
        .expect("send messages request");
    let status = resp.status().as_u16();
    (status, resp.text().await.unwrap_or_default())
}

#[tokio::test]
async fn ac2_legacy_and_valid_keys_store_start_and_serve() {
    let root = TempDir::new("aigateway-309-ok");
    for (label, tables) in [("full", &FULL_TABLES[..]), ("legacy", &LEGACY_TABLES[..])] {
        let db = root.join(format!("{label}.db"));
        write_db(
            &db,
            tables,
            VALID_SEED,
            Some(("k-startup", STARTUP_KEY)),
            false,
        )
        .await;
        let (upstream, gw) = spawn_keys_gateway(&db).await;
        assert_healthz_ok(&gw).await;
        let (status, body) = post_messages(&gw, STARTUP_KEY).await;
        assert_eq!(status, 200, "{label} 库健康密钥应到达上游: {body}");
        assert_eq!(
            upstream.received_requests().await.expect("recorded").len(),
            1,
            "{label} 库应把健康密钥的请求送到上游"
        );
        drop(gw);
        drop(upstream);
    }
}

// ─── AC-3：三类稳定可区分、无敏感信息泄露、配置文案不变 ─────────────────────

fn assert_config_failure(extra: &[(&str, &str)], expected_line: &str, forbidden: &[&str]) {
    let result = run_gateway_until_exit(extra, STARTUP_PATH_TIMEOUT);
    assert_failure(&result, expected_line, forbidden);
}

#[tokio::test]
async fn ac3_three_classes_are_distinguishable_stable_and_leak_free() {
    let root = TempDir::new("aigateway-309-ac3");
    let base = root.join("base.db");
    write_db(&base, &FULL_TABLES, VALID_SEED, None, false).await;

    // 打不开样本：路径不存在（父目录名带哨兵）。
    let open_marker = format!("agw-309-open-{}", uuid::Uuid::new_v4().simple());
    let open_path = root.join(&open_marker).join("keys.db");

    // 读不出来样本：非 SQLite 文本文件（哨兵）。
    let unreadable_path = root.join("garbage.db");
    let garbage_sentinel = "agw-309-garbage-sentinel";
    std::fs::write(&unreadable_path, garbage_sentinel).expect("write garbage db");

    // 结构不对（缺表）：删 users 表。
    let missing_table_path = root.join("missing-users.db");
    std::fs::copy(&base, &missing_table_path).expect("copy base db");
    drop_table(&missing_table_path, "users").await;

    // 结构不对（缺列）：删 agents.kill_switch 列。
    let missing_column_path = root.join("missing-agents-kill-switch.db");
    std::fs::copy(&base, &missing_column_path).expect("copy base db");
    drop_column(&missing_column_path, "agents", "kill_switch").await;

    let cases: Vec<(&str, PathBuf, String, Vec<String>)> = vec![
        (
            "打不开",
            open_path.clone(),
            A1_OPEN.to_string(),
            vec![
                open_path.to_string_lossy().into_owned(),
                open_marker.clone(),
            ],
        ),
        (
            "读不出来",
            unreadable_path.clone(),
            A2_UNREADABLE.to_string(),
            vec![
                unreadable_path.to_string_lossy().into_owned(),
                garbage_sentinel.to_string(),
            ],
        ),
        (
            "结构不对-缺表",
            missing_table_path.clone(),
            format!("{A3_TABLE_PREFIX}users`"),
            vec![missing_table_path.to_string_lossy().into_owned()],
        ),
        (
            "结构不对-缺列",
            missing_column_path.clone(),
            format!("{A3_COLUMN_PREFIX}agents.kill_switch`"),
            vec![missing_column_path.to_string_lossy().into_owned()],
        ),
    ];

    let mut observed: Vec<(String, String)> = Vec::new();
    for (name, path, expected, forbidden) in &cases {
        let forbidden_refs: Vec<&str> = forbidden.iter().map(String::as_str).collect();
        let first = run_keys_gateway_until_exit(path, STARTUP_PATH_TIMEOUT);
        assert_failure(&first, expected, &forbidden_refs);
        let second = run_keys_gateway_until_exit(path, STARTUP_PATH_TIMEOUT);
        assert_failure(&second, expected, &forbidden_refs);
        assert_eq!(
            first.stderr, second.stderr,
            "{name} 重复启动的错误输出必须逐字一致"
        );
        assert_eq!(
            first.exit_code, second.exit_code,
            "{name} 重复启动的退出码必须一致"
        );
        observed.push((name.to_string(), first.stderr.trim_end().to_string()));
    }

    // 四类样本文案两两不同，仅凭错误输出即可区分。
    for i in 0..observed.len() {
        for j in (i + 1)..observed.len() {
            assert_ne!(
                observed[i].1, observed[j].1,
                "{} 与 {} 的文案不得混淆",
                observed[i].0, observed[j].0
            );
        }
    }
    // 缺表与缺列文案不同且都点名具体表/列。
    assert!(observed[2].1.contains("`users`"), "{:?}", observed[2].1);
    assert!(
        observed[3].1.contains("`agents.kill_switch`"),
        "{:?}",
        observed[3].1
    );
    // 三类互不混淆的关键语义。
    assert!(!observed[0].1.contains("cannot be read"));
    assert!(!observed[0].1.contains("missing"));
    // A2 已审定稿含 `writable`（内含子串 `table`），按缺表/缺列语义检查而非裸子串。
    assert!(
        !contains_missing_schema_hint(&observed[1].1),
        "读不出来文案不得出现缺表/缺列提示：{:?}",
        observed[1].1
    );
    assert!(!observed[2].1.contains("cannot be read"));
    assert!(!observed[3].1.contains("cannot be read"));

    // 配置错误与未实现存储文案不变（AC-3 既有行为不回归）。
    let path_marker = format!("agw-309-config-path-{}", uuid::Uuid::new_v4().simple());
    let config_path_text = format!("/tmp/{path_marker}/keys.db");
    let config_forbidden = [config_path_text.as_str(), path_marker.as_str()];

    assert_config_failure(
        &[
            ("GATEWAY_KEYS_STORE", "redis"),
            ("GATEWAY_KEYS_SQLITE_PATH", config_path_text.as_str()),
        ],
        "GATEWAY_KEYS_STORE=redis is not implemented in this version",
        &config_forbidden,
    );

    for bad in ["mysql", "SQLITE", ""] {
        let result = run_gateway_until_exit(
            &[
                ("GATEWAY_KEYS_STORE", bad),
                ("GATEWAY_KEYS_SQLITE_PATH", config_path_text.as_str()),
            ],
            STARTUP_PATH_TIMEOUT,
        );
        assert_failure(
            &result,
            "GATEWAY_KEYS_STORE must be one of: sqlite, redis",
            &config_forbidden,
        );
        if !bad.is_empty() {
            assert!(
                !result.stderr.contains(bad),
                "非法存储类型不得回显输入值 {bad}：{}",
                result.stderr
            );
        }
    }

    assert_config_failure(
        &[("GATEWAY_KEYS_STORE", "sqlite")],
        "GATEWAY_KEYS_SQLITE_PATH is required but not set",
        &config_forbidden,
    );

    assert_config_failure(
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", "   "),
        ],
        "GATEWAY_KEYS_SQLITE_PATH is required to be a non-empty value",
        &config_forbidden,
    );
}
