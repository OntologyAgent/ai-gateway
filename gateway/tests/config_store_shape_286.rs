//! 议题 #286 配置不再假设存储形状：配置判定矩阵、各存储连接配置分离、共享配置零存储假设与回归。
//!
//! 设计：`docs/design/286-配置不再假设存储形状.md`（C-1~C-4）。
//! 测试方案：`docs/test/286-配置不再假设存储形状.md`。
//!
//! 覆盖：
//! - AC-1：`GATEWAY_KEYS_STORE` 未设置（无论 `GATEWAY_KEYS_SQLITE_PATH`/`GATEWAY_KEYS_DB` 是否设置）
//!   保持静态令牌模式且路径不生效；显式空串/仅空白/不受支持取值/大小写不符 → 退出码 2、
//!   stderr 逐字 `GATEWAY_KEYS_STORE must be one of: sqlite, redis`、不监听、不回显输入；
//!   带首尾空白的合法值 trim 后生效；失败输出不含路径/地址/凭据/密钥材料。
//! - AC-2：`sqlite` 缺路径/空白路径逐字文案（即使旧名或他类型连接项有值也不替代、不混用）；
//!   `redis` 未实现文案且不回退、不读他类型连接项；生产二进制不识别测试编译替身 `standin`；
//!   合法 `sqlite` 只读自己的连接项。
//! - AC-3：共享配置 `gateway/src/config.rs` 生产代码不含存储专属连接项名/路径形状假设/硬编码支持值；
//!   SQLite 连接项元数据与说明归适配器描述符；`standin` 只存在于测试编译路径（生产源码零命中、
//!   生产二进制不识别、不进入生产 `/admin/config`）。
//! - AC-4：当前存储合法库/路径不存在/不可读（特权环境可见 SKIP）/缺表/缺列、`redis`、静态模式
//!   启动回归；`/admin/config` 项集合/顺序/五字段/`configured` 布尔、`GATEWAY_KEYS_SQLITE_PATH`
//!   元数据与说明、永不返回实际值、永不列出 `GATEWAY_KEYS_DB`；旧配置名不生效；无敏感泄露。
//!
//! 夹具只用明显测试哨兵（`agw286-*`），不读本机库/口令；临时目录、库文件与日志在 `Drop` 自清；
//! 端口由 `common` 动态分配、子进程 `env_clear` 不继承宿主环境；不写绝对日期、不硬编码全局计数。

mod common;

use std::collections::BTreeSet;
use std::net::SocketAddr;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use common::{
    chat_client, gateway_bin, log_reports_listening, read_log, release_port, reserve_port,
    wait_healthy, TestGateway,
};
use serde_json::Value;
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::SqlitePool;

// ─── 逐字文案（设计 §3 判定矩阵 / #309 定稿）─────────────────────────────────

const INVALID_CHOICE: &str = "GATEWAY_KEYS_STORE must be one of: sqlite, redis";
const REDIS_NOT_IMPLEMENTED: &str = "GATEWAY_KEYS_STORE=redis is not implemented in this version";
const MISSING_SQLITE_PATH: &str = "GATEWAY_KEYS_SQLITE_PATH is required but not set";
const EMPTY_SQLITE_PATH: &str = "GATEWAY_KEYS_SQLITE_PATH is required to be a non-empty value";
const A1_OPEN: &str = "GATEWAY_KEYS_SQLITE_PATH cannot be opened as a read-only SQLite database";
const A2_UNREADABLE: &str = "GATEWAY_KEYS_SQLITE_PATH cannot be read by a read-only connection (the database may be locked, corrupted or truncated, may not be a valid SQLite database, or a read failed with an I/O or read-only error; for a WAL database this also happens when the -wal/-shm files are absent and the directory is not writable)";
const A3_TABLE_PREFIX: &str = "GATEWAY_KEYS_SQLITE_PATH is missing a required table `";
const A3_COLUMN_PREFIX: &str = "GATEWAY_KEYS_SQLITE_PATH is missing a required column `";

/// `GATEWAY_KEYS_SQLITE_PATH` 的既有说明文案（生产清单对外口径不变）。
const SQLITE_PATH_DESCRIPTION: &str = "密钥库路径；GATEWAY_KEYS_STORE 为 sqlite 时必需";
/// `GATEWAY_KEYS_STORE` 的既有说明文案（生产清单对外口径不变）。
const STORE_DESCRIPTION: &str = "虚拟密钥存储类型；不设则用静态令牌";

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

const LOOPBACK_NO_PROXY: &[(&str, &str)] = &[
    ("NO_PROXY", "127.0.0.1,localhost"),
    ("no_proxy", "127.0.0.1,localhost"),
];

/// 不连任何上游的合法回环 http 上游基址；配置校验放行，/healthz 与 /v1/models 不需要上游。
const NO_UPSTREAM_BASE: &str = "http://127.0.0.1:9";

// ─── 临时目录与夹具 ──────────────────────────────────────────────────────────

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

struct RestoreMode {
    path: PathBuf,
    restore_mode: u32,
}

impl RestoreMode {
    fn set(path: &Path, mode: u32, restore_mode: u32) -> Self {
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode))
            .expect("chmod fixture");
        Self {
            path: path.to_path_buf(),
            restore_mode,
        }
    }
}

impl Drop for RestoreMode {
    fn drop(&mut self) {
        let _ = std::fs::set_permissions(
            &self.path,
            std::fs::Permissions::from_mode(self.restore_mode),
        );
    }
}

struct PortLease(SocketAddr);

impl Drop for PortLease {
    fn drop(&mut self) {
        release_port(self.0);
    }
}

/// 权限探针：当前进程是否能越过 000 文件权限位（root / CAP_DAC_OVERRIDE 等）。
fn can_read_mode_000_file() -> bool {
    let dir = TempDir::new("agw286-perm-probe");
    let probe = dir.join("probe-file");
    std::fs::write(&probe, b"probe").expect("write probe");
    std::fs::set_permissions(&probe, std::fs::Permissions::from_mode(0o000))
        .expect("chmod probe file");
    let bypass = std::fs::File::open(&probe).is_ok();
    let _ = std::fs::set_permissions(&probe, std::fs::Permissions::from_mode(0o600));
    bypass
}

fn key_hash(plaintext: &str) -> String {
    Sha256::digest(plaintext.as_bytes())
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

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

const VALID_SEED: &str = "
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o1','t1','internal',1);
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u1','t1',1,'active');
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u1','o1',1);
";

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

/// 建 8 张必需表齐全的合法身份库，按需插入密钥（`id`, 明文）。
async fn write_db(path: &Path, keys: &[(&str, &str)]) {
    let pool = open_rw(path).await;
    for (_, ddl) in FULL_TABLES {
        sqlx::query(sqlx::AssertSqlSafe(ddl))
            .execute(&pool)
            .await
            .expect("create table");
    }
    for statement in VALID_SEED.split(';') {
        let statement = statement.trim();
        if statement.is_empty() {
            continue;
        }
        sqlx::query(sqlx::AssertSqlSafe(statement))
            .execute(&pool)
            .await
            .expect("seed db");
    }
    for (id, plaintext) in keys {
        sqlx::query(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id) VALUES (?1,'t1',?2,1,'u1','o1')",
        )
        .bind(id)
        .bind(key_hash(plaintext))
        .execute(&pool)
        .await
        .expect("insert key");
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

fn unique(prefix: &str) -> String {
    format!("agw286-{prefix}-{}", uuid::Uuid::new_v4().simple())
}

/// 用 `env_clear` 起真实网关子进程（环境完全显式，不继承宿主变量），等 `/healthz` 就绪。
async fn spawn_clean_gateway(
    dir: &TempDir,
    gateway_token: &str,
    extra: &[(&str, &str)],
) -> TestGateway {
    let addr = reserve_port();
    let upstream_key = unique("upstream-key");
    let log_path = dir.join(format!("gateway-{}.log", uuid::Uuid::new_v4().simple()));
    let log_file = std::fs::File::create(&log_path).expect("create gateway log file");
    let mut cmd = Command::new(gateway_bin());
    cmd.env_clear()
        .env("PATH", std::env::var("PATH").unwrap_or_default())
        .env("GATEWAY_LISTEN_ADDR", addr.to_string())
        .env("GATEWAY_UPSTREAM_BASE_URL", NO_UPSTREAM_BASE)
        .env("GATEWAY_UPSTREAM_ALLOW_HTTP", "1")
        .env("GATEWAY_TOKEN", gateway_token)
        .env("DEEPSEEK_API_KEY", &upstream_key)
        .env("RUST_LOG", "info");
    for &(key, value) in LOOPBACK_NO_PROXY {
        cmd.env(key, value);
    }
    for &(key, value) in extra {
        cmd.env(key, value);
    }
    let child = cmd
        .stdout(Stdio::from(log_file.try_clone().expect("clone log handle")))
        .stderr(Stdio::from(log_file))
        .spawn()
        .expect("spawn gateway binary");
    let mut gw = TestGateway {
        addr,
        base: format!("http://{addr}"),
        child,
        log_path,
        gateway_token: gateway_token.to_string(),
        upstream_key,
    };
    if let Err(error) = wait_healthy(&mut gw).await {
        let log = std::fs::read_to_string(&gw.log_path).unwrap_or_default();
        panic!("网关未就绪: {error:?}; log={log}");
    }
    gw
}

struct StartupResult {
    exit_code: Option<i32>,
    stdout: String,
    stderr: String,
    listen_addr: SocketAddr,
    saw_listening: bool,
    port_open_after_exit: bool,
    token: String,
    upstream_key: String,
}

/// 以系统分配的回环端口启动网关子进程，等它自行退出；期间轮询端口是否可连接。
fn run_gateway_until_exit(extra: &[(&str, &str)]) -> StartupResult {
    let addr = reserve_port();
    let lease = PortLease(addr);
    let token = unique("token");
    let upstream_key = unique("upstream-key");
    let mut env = vec![
        ("GATEWAY_LISTEN_ADDR".to_string(), addr.to_string()),
        (
            "GATEWAY_UPSTREAM_BASE_URL".to_string(),
            NO_UPSTREAM_BASE.to_string(),
        ),
        ("GATEWAY_UPSTREAM_ALLOW_HTTP".to_string(), "1".to_string()),
        ("GATEWAY_TOKEN".to_string(), token.clone()),
        ("DEEPSEEK_API_KEY".to_string(), upstream_key.clone()),
        ("RUST_LOG".to_string(), "info".to_string()),
    ];
    for &(key, value) in LOOPBACK_NO_PROXY {
        env.push((key.to_string(), value.to_string()));
    }
    for &(key, value) in extra {
        env.retain(|(existing, _)| existing != key);
        env.push((key.to_string(), value.to_string()));
    }
    let mut child = Command::new(gateway_bin())
        .env_clear()
        .env("PATH", std::env::var("PATH").unwrap_or_default())
        .envs(env)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn gateway binary");

    // 仅作失败兜底：45s 远离 30s 与 5min 等周期阈值，避免 time-assumptions R4 误命中。
    let deadline = Instant::now() + Duration::from_secs(45);
    let mut saw_listening = false;
    loop {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) => {
                if !saw_listening
                    && std::net::TcpStream::connect_timeout(&addr, Duration::from_millis(20))
                        .is_ok()
                {
                    saw_listening = true;
                }
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    panic!("网关 45s 内未退出（本应拒绝启动）；extra={extra:?}");
                }
                std::thread::sleep(Duration::from_millis(2));
            }
            Err(error) => panic!("try_wait 失败: {error}"),
        }
    }
    let output = child.wait_with_output().expect("collect gateway output");
    let port_open_after_exit =
        std::net::TcpStream::connect_timeout(&addr, Duration::from_millis(50)).is_ok();
    drop(lease);
    StartupResult {
        exit_code: output.status.code(),
        stdout: String::from_utf8_lossy(&output.stdout).into_owned(),
        stderr: String::from_utf8_lossy(&output.stderr).into_owned(),
        listen_addr: addr,
        saw_listening,
        port_open_after_exit,
        token,
        upstream_key,
    }
}

/// 启动失败公共断言：退出码 2、stderr 单行逐字等于期望、不监听、不回显禁止值/凭据、无底层错误原文。
fn assert_refused(
    extra: &[(&str, &str)],
    expected_stderr: &str,
    forbidden: &[&str],
) -> StartupResult {
    let result = run_gateway_until_exit(extra);
    assert_eq!(
        result.exit_code,
        Some(2),
        "启动失败必须退出码 2；extra={extra:?} stderr={}",
        result.stderr
    );
    let stderr = result.stderr.trim_end();
    assert_eq!(
        stderr, expected_stderr,
        "stderr 必须逐字等于 `{expected_stderr}`；实际 stderr={:?}",
        result.stderr
    );
    assert!(
        !stderr.contains('\n'),
        "启动失败标准错误应只有一行：{:?}",
        result.stderr
    );
    let combined = format!("{}\n{}", result.stdout, result.stderr);
    for value in forbidden {
        assert!(!value.is_empty(), "forbidden 列表不得出现空串");
        assert!(
            !combined.contains(value),
            "启动输出不得含 `{value}`；stderr={} stdout={}",
            result.stderr,
            result.stdout
        );
    }
    for secret in [result.token.as_str(), result.upstream_key.as_str()] {
        assert!(
            !combined.contains(secret),
            "启动输出不得含凭据值 `{secret}`；stderr={} stdout={}",
            result.stderr,
            result.stdout
        );
    }
    for fragment in DRIVER_ERROR_FRAGMENTS {
        assert!(
            !result.stderr.contains(fragment),
            "stderr 不得回显底层错误原文 `{fragment}`：{}",
            result.stderr
        );
    }
    assert!(
        !result.stderr.contains("listening") && !result.stdout.contains("\"listening\""),
        "启动失败不得进入监听：stderr={} stdout={}",
        result.stderr,
        result.stdout
    );
    assert!(
        !result.saw_listening,
        "启动失败期间监听端口不得可连接（addr={}）",
        result.listen_addr
    );
    assert!(
        !result.port_open_after_exit,
        "启动失败退出后监听端口不得可连接（addr={}）",
        result.listen_addr
    );
    result
}

/// 请求 `/v1/models` 并返回状态码与响应体；用于核对鉴权模式（静态令牌 vs 虚拟密钥）。
async fn get_models(gw: &TestGateway, bearer: &str) -> (u16, String) {
    let resp = chat_client()
        .get(format!("{}/v1/models", gw.base))
        .header("authorization", format!("Bearer {bearer}"))
        .send()
        .await
        .expect("GET /v1/models");
    let status = resp.status().as_u16();
    let body = resp.text().await.unwrap_or_default();
    (status, body)
}

// ─── AC-1：未设置/空/非法/trim/旧名/路径 ─────────────────────────────────────

#[tokio::test]
async fn ac1_unset_store_stays_static_and_ignores_sqlite_path_and_legacy_db() {
    let dir = TempDir::new("aigateway-286-ac1-unset");
    let db_key = unique("db-key");
    let db_path = dir.join("ignored-keys.db");
    write_db(&db_path, &[("k-db", db_key.as_str())]).await;
    let db_text = db_path.to_string_lossy().into_owned();

    let legacy_key = unique("legacy-key");
    let legacy_path = dir.join("legacy-keys.db");
    write_db(&legacy_path, &[("k-legacy", legacy_key.as_str())]).await;
    let legacy_text = legacy_path.to_string_lossy().into_owned();

    let missing_marker = unique("missing-path");
    let missing_text = dir
        .join(&missing_marker)
        .join("keys.db")
        .to_string_lossy()
        .into_owned();

    let cases: Vec<(&str, Vec<(&str, &str)>)> = vec![
        ("未设置类型与路径", vec![]),
        (
            "只填 GATEWAY_KEYS_SQLITE_PATH（有效库）",
            vec![("GATEWAY_KEYS_SQLITE_PATH", db_text.as_str())],
        ),
        (
            "只填旧名 GATEWAY_KEYS_DB（有效库）",
            vec![("GATEWAY_KEYS_DB", legacy_text.as_str())],
        ),
        (
            "同时填路径与旧名",
            vec![
                ("GATEWAY_KEYS_SQLITE_PATH", db_text.as_str()),
                ("GATEWAY_KEYS_DB", legacy_text.as_str()),
            ],
        ),
        (
            "只填不存在路径",
            vec![("GATEWAY_KEYS_SQLITE_PATH", missing_text.as_str())],
        ),
    ];

    for (label, extra) in cases {
        let static_token = unique("static-token");
        let gw = spawn_clean_gateway(&dir, &static_token, &extra).await;

        let (status, body) = get_models(&gw, &static_token).await;
        assert_eq!(status, 200, "{label} 静态模式应放行共享令牌: {body}");
        for ignored in [db_key.as_str(), legacy_key.as_str()] {
            let (status, body) = get_models(&gw, ignored).await;
            assert_eq!(
                status, 401,
                "{label} 未设置存储类型时库内密钥必须被拒（路径/旧名不生效）: {body}"
            );
        }

        let log = read_log(&gw).await;
        for value in [
            db_text.as_str(),
            legacy_text.as_str(),
            missing_text.as_str(),
        ] {
            assert!(
                !log.contains(value),
                "{label} 日志不得暴露未生效的密钥库路径 `{value}`"
            );
        }
        assert!(
            !log.contains(&db_key) && !log.contains(&legacy_key),
            "{label} 日志不得含密钥明文"
        );
        assert!(
            log_reports_listening(&log, gw.addr),
            "{label} 启动成功应出现本进程 listening 记录"
        );
        drop(gw);
    }
}

#[test]
fn ac1_store_selection_validation_matrix_exits_2_with_exact_message() {
    let dir_marker = unique("bad-store");
    let path_marker = unique("path-marker");
    let path_text = format!("/tmp/{path_marker}/keys.db");
    let legacy_marker = unique("legacy-marker");
    let legacy_text = format!("/tmp/{legacy_marker}/legacy.db");

    for bad in [
        "",
        "   ",
        "\t",
        "mysql",
        "MySQL",
        "SQLITE",
        " sqlitex ",
        dir_marker.as_str(),
    ] {
        let mut forbidden = vec![
            path_text.as_str(),
            path_marker.as_str(),
            legacy_text.as_str(),
            legacy_marker.as_str(),
        ];
        if !bad.trim().is_empty() {
            forbidden.push(bad);
        }
        let first = assert_refused(
            &[
                ("GATEWAY_KEYS_STORE", bad),
                ("GATEWAY_KEYS_SQLITE_PATH", path_text.as_str()),
                ("GATEWAY_KEYS_DB", legacy_text.as_str()),
            ],
            INVALID_CHOICE,
            &forbidden,
        );
        // 重复启动逐字稳定。
        let second = assert_refused(
            &[
                ("GATEWAY_KEYS_STORE", bad),
                ("GATEWAY_KEYS_SQLITE_PATH", path_text.as_str()),
                ("GATEWAY_KEYS_DB", legacy_text.as_str()),
            ],
            INVALID_CHOICE,
            &forbidden,
        );
        assert_eq!(
            first.stderr, second.stderr,
            "非法取值 {bad:?} 重复启动输出应一致"
        );
    }
}

#[tokio::test]
async fn ac1_store_trim_and_valid_declaration_take_effect() {
    let dir = TempDir::new("aigateway-286-ac1-trim");
    let db_key = unique("db-key");
    let db_path = dir.join("keys.db");
    write_db(&db_path, &[("k-trim", db_key.as_str())]).await;
    let db_text = db_path.to_string_lossy().into_owned();
    let padded_path = format!("  {db_text}  ");

    let static_token = unique("static-token");
    let gw = spawn_clean_gateway(
        &dir,
        &static_token,
        &[
            ("GATEWAY_KEYS_STORE", " sqlite "),
            ("GATEWAY_KEYS_SQLITE_PATH", padded_path.as_str()),
        ],
    )
    .await;

    let (status, body) = get_models(&gw, &db_key).await;
    assert_eq!(status, 200, "trim 后声明的 sqlite 库应放行库内密钥: {body}");
    let (status, body) = get_models(&gw, &static_token).await;
    assert_eq!(status, 401, "声明存储类型后共享静态令牌必须被拒: {body}");

    let log = read_log(&gw).await;
    assert!(!log.contains(&db_text), "日志不得暴露密钥库路径");
    assert!(!log.contains(&db_key), "日志不得含密钥明文");
}

// ─── AC-2：连接配置分离与各存储校验 ──────────────────────────────────────────

#[tokio::test]
async fn ac2_sqlite_connection_validation_and_item_isolation() {
    let dir = TempDir::new("aigateway-286-ac2-sqlite");
    let legacy_marker = unique("legacy-db");
    let legacy_text = format!("/tmp/{legacy_marker}/legacy.db");
    let endpoint_marker = unique("standin-endpoint");
    let endpoint_text = format!("memory://{endpoint_marker}");

    // `sqlite` 缺自己的连接项：旧名、他类型连接项都不替代。
    let combos: Vec<Vec<(&str, &str)>> = vec![
        vec![("GATEWAY_KEYS_STORE", "sqlite")],
        vec![
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_DB", legacy_text.as_str()),
        ],
        vec![
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_STANDIN_ENDPOINT", endpoint_text.as_str()),
        ],
        vec![
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_DB", legacy_text.as_str()),
            ("GATEWAY_KEYS_STANDIN_ENDPOINT", endpoint_text.as_str()),
        ],
    ];
    for extra in combos {
        assert_refused(
            &extra,
            MISSING_SQLITE_PATH,
            &[
                legacy_text.as_str(),
                legacy_marker.as_str(),
                endpoint_text.as_str(),
                endpoint_marker.as_str(),
            ],
        );
    }

    // `sqlite` 连接项为空白：逐字文案，不读他类型项。
    for blank in ["", "   ", "\t", " \t "] {
        assert_refused(
            &[
                ("GATEWAY_KEYS_STORE", " sqlite "),
                ("GATEWAY_KEYS_SQLITE_PATH", blank),
                ("GATEWAY_KEYS_DB", legacy_text.as_str()),
                ("GATEWAY_KEYS_STANDIN_ENDPOINT", endpoint_text.as_str()),
            ],
            EMPTY_SQLITE_PATH,
            &[
                legacy_text.as_str(),
                legacy_marker.as_str(),
                endpoint_text.as_str(),
                endpoint_marker.as_str(),
            ],
        );
    }

    // 合法 `sqlite` 只读自己的连接项：他类型连接项给非法值也不影响，旧名不生效。
    let db_key = unique("db-key");
    let db_path = dir.join("keys.db");
    write_db(&db_path, &[("k-iso", db_key.as_str())]).await;
    let db_text = db_path.to_string_lossy().into_owned();
    let invalid_endpoint_marker = unique("standin-not-memory");
    let invalid_endpoint = format!("http://{invalid_endpoint_marker}:9/endpoint");

    let static_token = unique("static-token");
    let gw = spawn_clean_gateway(
        &dir,
        &static_token,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", db_text.as_str()),
            ("GATEWAY_KEYS_STANDIN_ENDPOINT", invalid_endpoint.as_str()),
            ("GATEWAY_KEYS_DB", legacy_text.as_str()),
        ],
    )
    .await;
    let (status, body) = get_models(&gw, &db_key).await;
    assert_eq!(status, 200, "sqlite 合法配置应忽略他类型连接项: {body}");
    let (status, body) = get_models(&gw, &static_token).await;
    assert_eq!(status, 401, "声明 sqlite 后共享静态令牌必须被拒: {body}");

    let log = read_log(&gw).await;
    for value in [
        db_text.as_str(),
        legacy_text.as_str(),
        invalid_endpoint.as_str(),
        invalid_endpoint_marker.as_str(),
        db_key.as_str(),
    ] {
        assert!(!log.contains(value), "日志不得含 `{value}`");
    }
}

#[test]
fn ac2_redis_unimplemented_does_not_mix_or_fall_back() {
    let path_marker = unique("redis-path");
    let path_text = format!("/tmp/{path_marker}/keys.db");
    let legacy_marker = unique("redis-legacy");
    let legacy_text = format!("/tmp/{legacy_marker}/legacy.db");
    let endpoint_marker = unique("redis-standin");
    let endpoint_text = format!("memory://{endpoint_marker}");

    for store in ["redis", " redis "] {
        assert_refused(
            &[
                ("GATEWAY_KEYS_STORE", store),
                ("GATEWAY_KEYS_SQLITE_PATH", path_text.as_str()),
                ("GATEWAY_KEYS_DB", legacy_text.as_str()),
                ("GATEWAY_KEYS_STANDIN_ENDPOINT", endpoint_text.as_str()),
            ],
            REDIS_NOT_IMPLEMENTED,
            &[
                path_text.as_str(),
                path_marker.as_str(),
                legacy_text.as_str(),
                legacy_marker.as_str(),
                endpoint_text.as_str(),
                endpoint_marker.as_str(),
            ],
        );
    }
}

#[test]
fn ac2_standin_config_item_is_rejected_by_production_binary() {
    let endpoint_marker = unique("prod-standin-endpoint");
    let endpoint_text = format!("memory://{endpoint_marker}");
    let path_marker = unique("prod-standin-path");
    let path_text = format!("/tmp/{path_marker}/keys.db");

    for store in ["standin", " standin "] {
        for endpoint in [
            None,
            Some(endpoint_text.as_str()),
            Some("http://127.0.0.1:9/x"),
        ] {
            let mut extra = vec![
                ("GATEWAY_KEYS_STORE", store),
                ("GATEWAY_KEYS_SQLITE_PATH", path_text.as_str()),
            ];
            if let Some(endpoint) = endpoint {
                extra.push(("GATEWAY_KEYS_STANDIN_ENDPOINT", endpoint));
            }
            let mut forbidden = vec![
                path_text.as_str(),
                path_marker.as_str(),
                endpoint_marker.as_str(),
                "standin",
            ];
            if let Some(endpoint) = endpoint {
                forbidden.push(endpoint);
            }
            assert_refused(&extra, INVALID_CHOICE, &forbidden);
        }
    }
}

// ─── AC-3：共享配置零存储假设与 standin 仅测试编译 ───────────────────────────

fn gateway_src_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("src")
}

fn raw_string_at(bytes: &[u8], i: usize) -> Option<(usize, usize)> {
    let mut j = i;
    if bytes.get(j) == Some(&b'b') {
        j += 1;
    }
    if bytes.get(j) != Some(&b'r') {
        return None;
    }
    j += 1;
    let mut hashes = 0usize;
    while bytes.get(j) == Some(&b'#') {
        hashes += 1;
        j += 1;
    }
    if bytes.get(j) != Some(&b'"') {
        return None;
    }
    Some((j + 1, hashes))
}

/// 去掉注释（`blank_strings` 为真时连字符串内容一起抹成空格），保持字节偏移与换行不变。
fn strip_comments(src: &str, blank_strings: bool) -> String {
    let bytes = src.as_bytes();
    let mut out = bytes.to_vec();
    let blank = |out: &mut Vec<u8>, from: usize, to: usize| {
        for slot in out.iter_mut().take(to).skip(from) {
            if *slot != b'\n' {
                *slot = b' ';
            }
        }
    };
    let mut i = 0usize;
    while i < bytes.len() {
        let b = bytes[i];
        if b == b'/' && bytes.get(i + 1) == Some(&b'/') {
            let start = i;
            while i < bytes.len() && bytes[i] != b'\n' {
                i += 1;
            }
            blank(&mut out, start, i);
            continue;
        }
        if b == b'/' && bytes.get(i + 1) == Some(&b'*') {
            let start = i;
            let mut depth = 1usize;
            i += 2;
            while i < bytes.len() && depth > 0 {
                if bytes[i] == b'/' && bytes.get(i + 1) == Some(&b'*') {
                    depth += 1;
                    i += 2;
                } else if bytes[i] == b'*' && bytes.get(i + 1) == Some(&b'/') {
                    depth -= 1;
                    i += 2;
                } else {
                    i += 1;
                }
            }
            blank(&mut out, start, i);
            continue;
        }
        if let Some((content, hashes)) = raw_string_at(bytes, i) {
            let mut j = content;
            while j < bytes.len() {
                if bytes[j] == b'"' {
                    let mut k = j + 1;
                    let mut matched = 0usize;
                    while matched < hashes && bytes.get(k) == Some(&b'#') {
                        matched += 1;
                        k += 1;
                    }
                    if matched == hashes {
                        j = k;
                        break;
                    }
                }
                j += 1;
            }
            if blank_strings {
                let body_start = content.min(j);
                blank(
                    &mut out,
                    body_start,
                    j.saturating_sub(hashes + 1).max(body_start),
                );
            }
            i = j;
            continue;
        }
        if b == b'"' {
            let start = i + 1;
            let mut j = start;
            while j < bytes.len() {
                if bytes[j] == b'\\' {
                    j += 2;
                    continue;
                }
                if bytes[j] == b'"' {
                    break;
                }
                j += 1;
            }
            if blank_strings {
                blank(&mut out, start, j.min(bytes.len()));
            }
            i = (j + 1).min(bytes.len());
            continue;
        }
        if b == b'\'' {
            if bytes.get(i + 1) == Some(&b'\\') {
                let mut j = i + 2;
                while j < bytes.len() && j < i + 10 && bytes[j] != b'\'' && bytes[j] != b'\n' {
                    j += 1;
                }
                if bytes.get(j) == Some(&b'\'') {
                    i = j + 1;
                    continue;
                }
            } else if bytes.get(i + 2) == Some(&b'\'') && bytes.get(i + 1) != Some(&b'\n') {
                i += 3;
                continue;
            }
        }
        i += 1;
    }
    match String::from_utf8(out) {
        Ok(text) => text,
        Err(err) => String::from_utf8_lossy(err.as_bytes()).into_owned(),
    }
}

fn cfg_test_offset(src: &str) -> Option<usize> {
    let stripped = strip_comments(src, true);
    let bytes = stripped.as_bytes();
    let mut i = 0usize;
    while i + 1 < bytes.len() {
        if bytes[i] == b'#' && bytes[i + 1] == b'[' {
            let start = i;
            let mut j = i + 2;
            while j < bytes.len() && bytes[j] != b']' {
                j += 1;
            }
            if j < bytes.len() {
                let inner: String = stripped[i + 2..j]
                    .chars()
                    .filter(|c| !c.is_whitespace())
                    .collect();
                if inner == "cfg(test)" {
                    return Some(start);
                }
                i = j + 1;
                continue;
            }
        }
        i += 1;
    }
    None
}

fn production_text(src: &str) -> String {
    let no_comments = strip_comments(src, false);
    let end = cfg_test_offset(&no_comments).unwrap_or(no_comments.len());
    no_comments[..end].to_string()
}

fn production_code_only(src: &str) -> String {
    let code_only = strip_comments(src, true);
    let end = cfg_test_offset(&code_only).unwrap_or(code_only.len());
    code_only[..end].to_string()
}

fn collect_rs(dir: &Path, out: &mut Vec<PathBuf>) {
    let entries = std::fs::read_dir(dir)
        .unwrap_or_else(|err| panic!("读取目录 {} 失败：{err}", dir.display()));
    let mut paths: Vec<PathBuf> = entries
        .filter_map(|entry| entry.ok().map(|entry| entry.path()))
        .collect();
    paths.sort();
    for path in paths {
        if path.is_dir() {
            collect_rs(&path, out);
        } else if path.extension().and_then(|ext| ext.to_str()) == Some("rs") {
            out.push(path);
        }
    }
}

/// 源码中 `#[cfg(test)] mod <name>;`（可带 `#[path]`）声明的测试模块名。
fn collect_cfg_test_mod_names(src: &str, out: &mut BTreeSet<String>) {
    let stripped = strip_comments(src, false);
    let bytes = stripped.as_bytes();
    let needle = "#[cfg(test)]";
    let mut search = 0usize;
    while let Some(rel) = stripped[search..].find(needle) {
        let mut i = search + rel + needle.len();
        loop {
            while i < bytes.len() && bytes[i].is_ascii_whitespace() {
                i += 1;
            }
            if i + 1 < bytes.len() && bytes[i] == b'#' && bytes[i + 1] == b'[' {
                i += 2;
                while i < bytes.len() && bytes[i] != b']' {
                    i += 1;
                }
                if i < bytes.len() {
                    i += 1;
                }
                continue;
            }
            break;
        }
        if stripped[i..].starts_with("mod ") {
            let mut j = i + 4;
            while j < bytes.len() && bytes[j].is_ascii_whitespace() {
                j += 1;
            }
            let start = j;
            while j < bytes.len() && (bytes[j].is_ascii_alphanumeric() || bytes[j] == b'_') {
                j += 1;
            }
            if j > start {
                out.insert(stripped[start..j].to_string());
            }
        }
        search += rel + needle.len();
    }
}

/// 生产源码文件（排除测试编译路径：`*_tests.rs`、`tests/` 目录、`#[cfg(test)] mod ...;` 声明的模块文件）
/// 及其「首个 `#[cfg(test)]` 之前、注释已抹去」的生产文本。
fn production_source_files() -> Vec<(String, String)> {
    let root = gateway_src_root();
    let mut paths = Vec::new();
    collect_rs(&root, &mut paths);
    let mut stems = BTreeSet::new();
    for path in &paths {
        if let Ok(src) = std::fs::read_to_string(path) {
            collect_cfg_test_mod_names(&src, &mut stems);
        }
    }
    let mut files = Vec::new();
    for path in paths {
        let rel = path
            .strip_prefix(&root)
            .expect("源码应在 gateway/src 下")
            .to_string_lossy()
            .replace('\\', "/");
        let file_name = path
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or_default();
        let components: Vec<&str> = rel.split('/').collect();
        let stem = file_name.strip_suffix(".rs").unwrap_or(file_name);
        let is_test_only = components.contains(&"tests")
            || file_name.ends_with("_tests.rs")
            || file_name == "test_support.rs"
            || stems.contains(stem)
            || (file_name == "mod.rs"
                && components.len() >= 2
                && stems.contains(components[components.len() - 2]));
        if is_test_only {
            continue;
        }
        let src = std::fs::read_to_string(&path).expect("读取源码");
        files.push((rel, production_text(&src)));
    }
    files
}

fn extract_type_block(code_only: &str, name: &str) -> Option<String> {
    for keyword in ["enum ", "struct "] {
        let needle = format!("{keyword}{name}");
        let Some(pos) = code_only.find(&needle) else {
            continue;
        };
        let bytes = code_only.as_bytes();
        let mut i = pos + needle.len();
        while i < bytes.len() && bytes[i] != b'{' && bytes[i] != b';' {
            i += 1;
        }
        if i >= bytes.len() || bytes[i] == b';' {
            return Some(String::new());
        }
        let start = i;
        let mut depth = 0i32;
        while i < bytes.len() {
            if bytes[i] == b'{' {
                depth += 1;
            } else if bytes[i] == b'}' {
                depth -= 1;
                if depth == 0 {
                    return Some(code_only[start..=i].to_string());
                }
            }
            i += 1;
        }
    }
    None
}

#[test]
fn ac3_shared_config_production_has_no_storage_connection_items_or_shape() {
    let path = gateway_src_root().join("config.rs");
    let src = std::fs::read_to_string(&path).expect("读取 gateway/src/config.rs");
    let prod = production_text(&src);
    let prod_code = production_code_only(&src);

    for forbidden in ["GATEWAY_KEYS_SQLITE_PATH", "GATEWAY_KEYS_STANDIN_ENDPOINT"] {
        assert!(
            !prod.contains(forbidden),
            "共享配置生产代码不得出现存储专属连接项名 `{forbidden}`（连接项归适配器描述符）"
        );
    }
    // 旧名只允许留在测试模块的防漂移排除表反例里，生产代码不得读取。
    assert!(
        !prod.contains("GATEWAY_KEYS_DB"),
        "共享配置生产代码不得读取或提及旧配置名 GATEWAY_KEYS_DB"
    );
    let full_no_comments = strip_comments(&src, false);
    let test_start = cfg_test_offset(&full_no_comments).unwrap_or(full_no_comments.len());
    assert!(
        full_no_comments[test_start..].contains("GATEWAY_KEYS_DB"),
        "旧配置名应保留在测试模块的防漂移排除表反例中，不得为通过检查而删除"
    );

    // `KeysStoreConfig` 为中性配置（类型 + 不透明连接信息），不再含 SQLite 路径形状。
    let block = extract_type_block(&prod_code, "KeysStoreConfig")
        .expect("config.rs 应定义 KeysStoreConfig");
    for forbidden in ["Sqlite", "PathBuf", "GATEWAY_KEYS_SQLITE_PATH"] {
        assert!(
            !block.contains(forbidden),
            "KeysStoreConfig 不得假设 SQLite 路径形状（命中 `{forbidden}`）：{block}"
        );
    }

    // 支持取值列表由注册表生成，不在共享配置硬编码。
    assert!(
        !prod.contains("must be one of: sqlite, redis") && !prod.contains("\"sqlite, redis\""),
        "支持取值列表应由存储注册表生成，不得在共享配置硬编码"
    );

    // 连接项说明与校验归适配器描述符，共享配置只保留通用选择项。
    assert!(
        !prod.contains(SQLITE_PATH_DESCRIPTION),
        "GATEWAY_KEYS_SQLITE_PATH 的说明应归适配器描述符，不应留在 config.rs 生产代码"
    );

    // 通用选择项本身允许存在。
    assert!(
        prod.contains("GATEWAY_KEYS_STORE"),
        "共享配置应保留通用选择项 GATEWAY_KEYS_STORE"
    );
}

#[test]
fn ac3_adapter_owns_connection_metadata_and_no_production_source_knows_standin() {
    let files = production_source_files();
    assert!(!files.is_empty(), "应扫描到 gateway/src 生产源码");

    let mut identity_prod = String::new();
    for (rel, prod) in &files {
        assert!(
            !prod.contains("GATEWAY_KEYS_STANDIN_ENDPOINT"),
            "生产源码 `{rel}` 不得引用测试编译替身连接项 GATEWAY_KEYS_STANDIN_ENDPOINT"
        );
        assert!(
            !prod.to_ascii_lowercase().contains("standin"),
            "生产源码 `{rel}` 不得出现 standin（仅允许测试编译路径）"
        );
        assert!(
            !prod.contains("KeysStoreConfig::Sqlite"),
            "生产源码 `{rel}` 不得按 SQLite 变体匹配存储配置"
        );
        assert!(
            !prod.contains("KeysStoreConfig::Redis"),
            "生产源码 `{rel}` 不得按内置存储变体匹配存储配置（应由注册表驱动）"
        );
        if rel.starts_with("identity/") {
            identity_prod.push_str(prod);
            identity_prod.push('\n');
        }
    }

    assert!(
        identity_prod.contains("GATEWAY_KEYS_SQLITE_PATH"),
        "SQLite 连接项名称应由身份存储适配器描述符声明"
    );
    assert!(
        identity_prod.contains(SQLITE_PATH_DESCRIPTION),
        "SQLite 连接项说明应由身份存储适配器描述符声明"
    );
    assert!(
        !identity_prod.contains("GATEWAY_KEYS_STANDIN_ENDPOINT"),
        "生产身份适配器不得声明测试编译替身连接项"
    );
}

// ─── AC-4：当前存储与运维可观察行为不回归 ────────────────────────────────────

#[tokio::test]
async fn ac4_current_store_valid_and_unusable_samples_keep_existing_messages() {
    let dir = TempDir::new("aigateway-286-ac4-startup");
    let valid_key = unique("valid-key");
    let base_db = dir.join("valid.db");
    write_db(&base_db, &[("k-valid", valid_key.as_str())]).await;
    let base_text = base_db.to_string_lossy().into_owned();

    // 合法库：启动、监听、虚拟密钥模式生效、处理请求，日志无路径/明文。
    let static_token = unique("static-token");
    let gw = spawn_clean_gateway(
        &dir,
        &static_token,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", base_text.as_str()),
        ],
    )
    .await;
    let (status, body) = get_models(&gw, &valid_key).await;
    assert_eq!(status, 200, "合法库有效密钥应被放行: {body}");
    let (status, body) = get_models(&gw, &static_token).await;
    assert_eq!(status, 401, "声明存储后共享静态令牌必须被拒: {body}");
    let log = read_log(&gw).await;
    assert!(log_reports_listening(&log, gw.addr));
    assert!(!log.contains(&base_text), "日志不得含密钥库路径");
    assert!(!log.contains(&valid_key), "日志不得含密钥明文");
    drop(gw);

    // 路径不存在 → 打不开。
    let missing_marker = unique("missing-db");
    let missing_path = dir.join(&missing_marker).join("keys.db");
    let missing_text = missing_path.to_string_lossy().into_owned();
    assert_refused(
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", missing_text.as_str()),
        ],
        A1_OPEN,
        &[missing_text.as_str(), missing_marker.as_str()],
    );

    // 路径不可读（chmod 000）→ 打不开；root/特权环境可见 SKIP，不假通过。
    if can_read_mode_000_file() {
        eprintln!(
            "SKIP ac4 unreadable-store sample: 当前进程可越过 000 文件权限（root/特权），权限受限样本无法成立"
        );
    } else {
        let noperm = dir.join("no-perm.db");
        std::fs::copy(&base_db, &noperm).expect("copy fixture db");
        let _restore = RestoreMode::set(&noperm, 0o000, 0o600);
        let noperm_text = noperm.to_string_lossy().into_owned();
        assert_refused(
            &[
                ("GATEWAY_KEYS_STORE", "sqlite"),
                ("GATEWAY_KEYS_SQLITE_PATH", noperm_text.as_str()),
            ],
            A1_OPEN,
            &[noperm_text.as_str()],
        );
        drop(_restore);
    }

    // 缺表 → 结构不对，点名表。
    let missing_table_db = dir.join("missing-users.db");
    std::fs::copy(&base_db, &missing_table_db).expect("copy fixture db");
    drop_table(&missing_table_db, "users").await;
    let missing_table_text = missing_table_db.to_string_lossy().into_owned();
    assert_refused(
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", missing_table_text.as_str()),
        ],
        &format!("{A3_TABLE_PREFIX}users`"),
        &[missing_table_text.as_str()],
    );

    // 缺列 → 结构不对，点名 `表.列`。
    let missing_column_db = dir.join("missing-kill-switch.db");
    std::fs::copy(&base_db, &missing_column_db).expect("copy fixture db");
    drop_column(&missing_column_db, "agents", "kill_switch").await;
    let missing_column_text = missing_column_db.to_string_lossy().into_owned();
    assert_refused(
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", missing_column_text.as_str()),
        ],
        &format!("{A3_COLUMN_PREFIX}agents.kill_switch`"),
        &[missing_column_text.as_str()],
    );

    // 非 SQLite 内容 → 读不出来（#309 A2 文案不变）。
    let garbage_sentinel = unique("garbage");
    let garbage_path = dir.join("garbage.db");
    std::fs::write(&garbage_path, &garbage_sentinel).expect("write garbage file");
    let garbage_text = garbage_path.to_string_lossy().into_owned();
    assert_refused(
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", garbage_text.as_str()),
        ],
        A2_UNREADABLE,
        &[garbage_text.as_str(), garbage_sentinel.as_str()],
    );

    // `redis` 未实现：不回退静态令牌，不读路径/他类型项。
    let endpoint_sentinel = unique("redis-endpoint");
    let endpoint_text = format!("memory://{endpoint_sentinel}");
    assert_refused(
        &[
            ("GATEWAY_KEYS_STORE", "redis"),
            ("GATEWAY_KEYS_SQLITE_PATH", base_text.as_str()),
            ("GATEWAY_KEYS_STANDIN_ENDPOINT", endpoint_text.as_str()),
        ],
        REDIS_NOT_IMPLEMENTED,
        &[
            base_text.as_str(),
            endpoint_text.as_str(),
            endpoint_sentinel.as_str(),
        ],
    );
}

#[tokio::test]
async fn ac4_legacy_db_name_is_ignored_in_declared_mode_too() {
    let dir = TempDir::new("aigateway-286-ac4-legacy");
    let live_key = unique("live-key");
    let live_path = dir.join("live.db");
    write_db(&live_path, &[("k-live", live_key.as_str())]).await;
    let live_text = live_path.to_string_lossy().into_owned();

    let legacy_key = unique("legacy-key");
    let legacy_path = dir.join("legacy.db");
    write_db(&legacy_path, &[("k-legacy", legacy_key.as_str())]).await;
    let legacy_text = legacy_path.to_string_lossy().into_owned();

    let static_token = unique("static-token");
    let gw = spawn_clean_gateway(
        &dir,
        &static_token,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", live_text.as_str()),
            ("GATEWAY_KEYS_DB", legacy_text.as_str()),
        ],
    )
    .await;

    let (status, body) = get_models(&gw, &live_key).await;
    assert_eq!(status, 200, "声明的 sqlite 库密钥应放行: {body}");
    let (status, body) = get_models(&gw, &legacy_key).await;
    assert_eq!(status, 401, "旧配置名指向的库不得生效: {body}");
    let (status, body) = get_models(&gw, &static_token).await;
    assert_eq!(status, 401, "声明存储后共享静态令牌必须被拒: {body}");

    let log = read_log(&gw).await;
    assert!(!log.contains(&legacy_text), "日志不得含旧配置名指向的路径");
    assert!(
        !log.contains(&legacy_key) && !log.contains(&live_key),
        "日志不得含密钥明文"
    );
}

async fn get_admin_config(gw: &TestGateway, token: &str) -> (u16, String, Value) {
    let resp = chat_client()
        .get(format!("{}/admin/config", gw.base))
        .header("authorization", format!("Bearer {token}"))
        .send()
        .await
        .expect("GET /admin/config");
    let status = resp.status().as_u16();
    let raw = resp.text().await.unwrap_or_default();
    let body = serde_json::from_str(&raw).unwrap_or(Value::Null);
    (status, raw, body)
}

fn find_item<'a>(body: &'a Value, name: &str) -> Option<&'a Value> {
    body["items"]
        .as_array()
        .and_then(|items| items.iter().find(|item| item["name"] == name))
}

#[tokio::test]
async fn ac4_admin_config_contract_unchanged_and_never_exposes_values_or_legacy_name() {
    let dir = TempDir::new("aigateway-286-ac4-admin-config");
    let db_key = unique("admin-db-key");
    let keys_path = dir.join("keys.db");
    write_db(&keys_path, &[("k-admin", db_key.as_str())]).await;
    let keys_text = keys_path.to_string_lossy().into_owned();
    let padded_keys_path = format!("  {keys_text}  ");
    let keys_marker = keys_path
        .file_name()
        .unwrap()
        .to_string_lossy()
        .into_owned();

    let admin_token = unique("admin-token");
    let legacy_marker = unique("legacy-admin-db");
    let legacy_path = format!("/tmp/{legacy_marker}/legacy.db");
    let blank_origin = "   ";

    let gw = spawn_clean_gateway(
        &dir,
        &unique("static-token"),
        &[
            ("GATEWAY_ADMIN_TOKEN", admin_token.as_str()),
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", padded_keys_path.as_str()),
            ("GATEWAY_KEYS_DB", legacy_path.as_str()),
            ("GATEWAY_CORS_ORIGINS", blank_origin),
        ],
    )
    .await;

    let (status, raw, body) = get_admin_config(&gw, &admin_token).await;
    assert_eq!(status, 200, "管理配置接口应返回 200: {raw}");

    let items = body["items"].as_array().expect("items 列表");
    // `GATEWAY_KEYS_DB` 永不列出；生产清单不出现测试编译替身项。
    for item in items {
        let name = item["name"].as_str().expect("name");
        assert_ne!(name, "GATEWAY_KEYS_DB", "旧配置名不得进入生产清单");
        assert_ne!(
            name, "GATEWAY_KEYS_STANDIN_ENDPOINT",
            "测试编译替身连接项不得进入生产清单"
        );
        assert!(
            !name.contains("STANDIN"),
            "生产清单不得出现测试编译替身项: {name}"
        );
    }
    // 项集按名称严格升序且不重复（顺序稳定）。
    let names: Vec<&str> = items
        .iter()
        .map(|item| item["name"].as_str().expect("name"))
        .collect();
    let mut sorted = names.clone();
    sorted.sort_unstable();
    assert_eq!(names, sorted, "运行配置项清单应按名称排序、顺序稳定");
    sorted.dedup();
    assert_eq!(sorted.len(), names.len(), "运行配置项名称不得重复");

    // 每项恰好五个字段，布尔字段类型正确，说明非空。
    for item in items {
        let object = item.as_object().expect("item 是对象");
        let mut fields: Vec<&str> = object.keys().map(String::as_str).collect();
        fields.sort_unstable();
        assert_eq!(
            fields,
            ["configured", "description", "name", "required", "secret"],
            "条目只能有这五个字段，多一个放值的字段都不行: {item}"
        );
        assert!(
            item["configured"].is_boolean(),
            "configured 必须是布尔: {item}"
        );
        assert!(item["required"].is_boolean(), "required 必须是布尔: {item}");
        assert!(item["secret"].is_boolean(), "secret 必须是布尔: {item}");
        let description = item["description"].as_str().expect("description");
        assert!(!description.trim().is_empty(), "缺说明: {item}");
    }

    // `GATEWAY_KEYS_SQLITE_PATH` 的元数据与说明逐字不变，设置后报已配置。
    let sqlite_item = find_item(&body, "GATEWAY_KEYS_SQLITE_PATH").expect("SQLite 路径项在清单里");
    assert_eq!(sqlite_item["description"], SQLITE_PATH_DESCRIPTION);
    assert_eq!(sqlite_item["required"], false);
    assert_eq!(sqlite_item["secret"], false);
    assert_eq!(
        sqlite_item["configured"], true,
        "设置且非空白的路径应报已配置"
    );

    let store_item = find_item(&body, "GATEWAY_KEYS_STORE").expect("存储类型项在清单里");
    assert_eq!(store_item["description"], STORE_DESCRIPTION);
    assert_eq!(store_item["required"], false);
    assert_eq!(store_item["secret"], false);
    assert_eq!(store_item["configured"], true);

    // 空白算未配置；未设置算未配置；管理令牌已配置。
    assert_eq!(
        find_item(&body, "GATEWAY_CORS_ORIGINS").expect("CORS 项")["configured"],
        false,
        "仅空白应报未配置"
    );
    assert_eq!(
        find_item(&body, "GATEWAY_USAGE_SINK").expect("usage sink 项")["configured"],
        false
    );
    let admin_item = find_item(&body, "GATEWAY_ADMIN_TOKEN").expect("管理令牌项");
    assert_eq!(admin_item["configured"], true);
    assert_eq!(admin_item["secret"], true);
    assert_eq!(admin_item["required"], false);

    // 零泄露：响应原文不出现任何值与旧配置名。
    let listen = gw.addr.to_string();
    for (what, value) in [
        ("管理令牌", admin_token.as_str()),
        ("客户端令牌", gw.gateway_token.as_str()),
        ("上游密钥", gw.upstream_key.as_str()),
        ("密钥库路径", keys_text.as_str()),
        ("带空白密钥库路径", padded_keys_path.as_str()),
        ("密钥库文件名", keys_marker.as_str()),
        ("旧配置名路径", legacy_path.as_str()),
        ("旧配置名标记", legacy_marker.as_str()),
        ("监听地址", listen.as_str()),
        ("上游地址", NO_UPSTREAM_BASE),
    ] {
        assert!(
            !raw.contains(value),
            "配置响应不得出现{what}的值（{value}）: {raw}"
        );
    }
    assert!(
        !raw.contains("GATEWAY_KEYS_DB"),
        "响应不得列出旧配置名: {raw}"
    );
    assert!(!raw.contains('='), "响应不该出现赋值形态: {raw}");
    assert!(!raw.contains("/tmp/"), "响应不该带任何路径: {raw}");
    drop(gw);

    // 未设置存储类型时：存储类型/路径均报未配置；路径为空白也报未配置。
    let second_dir = TempDir::new("aigateway-286-ac4-admin-config-unset");
    let admin_token_2 = unique("admin-token");
    let gw2 = spawn_clean_gateway(
        &second_dir,
        &unique("static-token"),
        &[
            ("GATEWAY_ADMIN_TOKEN", admin_token_2.as_str()),
            ("GATEWAY_KEYS_SQLITE_PATH", "   "),
        ],
    )
    .await;
    let (status, raw2, body2) = get_admin_config(&gw2, &admin_token_2).await;
    assert_eq!(status, 200, "{raw2}");
    assert_eq!(
        find_item(&body2, "GATEWAY_KEYS_STORE").expect("存储类型项")["configured"],
        false,
        "未设置存储类型应报未配置"
    );
    assert_eq!(
        find_item(&body2, "GATEWAY_KEYS_SQLITE_PATH").expect("路径项")["configured"],
        false,
        "仅空白的路径应报未配置"
    );
    assert!(
        !raw2.contains(admin_token_2.as_str()),
        "响应不得出现管理令牌"
    );
    assert!(!raw2.contains("GATEWAY_KEYS_DB"), "响应不得列出旧配置名");
}
