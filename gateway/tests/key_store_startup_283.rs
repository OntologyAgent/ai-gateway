//! 议题 #283：密钥库不可用时启动即失败（启动失败时机/不回退、旧库/空库口径、运行期库失效失败关闭）。
//!
//! 覆盖：
//! - AC-1：路径不存在、路径是目录、无读取权限（非 root）、非 SQLite 内容文件、真 WAL 库缺 `-wal`/`-shm`
//!   且目录不可写（非 root）→ 退出码 2、启动输出无 `listening`、监听端口从未可连接、`/healthz` 不可达、
//!   标准错误表达打不开/读不出来且不含库路径、文件内容或密钥材料；合法库正常启动并处理请求；
//! - AC-2：8 张必需表逐表缺失、每张表每个必需列缺失 → 退出码 2、错误输出点名具体表、不监听；
//!   缺可选列旧库（缺全部 9 个可选列，以及逐一缺每个可选列）与 8 张必需表齐全的空库可启动；
//!   旧库有效密钥到达上游、无效密钥按未知密钥拒绝；空库任意密钥经四入口统一 401、零上游、零用量；
//! - AC-3：启动失败发生在服务前且不回退静态令牌；配置边界（redis/非法值/缺路径/空白路径）现状不变；
//!   合法库启动并成功完成对照请求后，覆写/截断库文件内容使运行期读库失败：四个数据面入口
//!   统一 401 且同入口响应体与未知密钥 401 逐字一致、`store_unavailable` 可经 `x-request-id`
//!   连到身份失败日志/请求观测行/拒绝记录、上游零新增请求、零用量、`/healthz` 仍 200、
//!   不自动修复/迁移库文件、无明文/路径/底层细节泄露。
//!
//! 边界（不属本故事，归相邻议题）：启动失败文案措辞与归类细分归 #309；零字节文件归类归 #309；
//! 可选列探测遇锁/IO/损坏归 #309；WAL 其它形态归 #308；配置形状归 #286；静态令牌模式与未知 key
//! 口径归 #282。本方案不断言启动期数据页损坏（结构探测通过允许启动，运行期按 `store_unavailable`
//! 失败关闭已由覆写/截断样本覆盖）。
//!
//! 夹具只用明显测试哨兵（`agw-283-*`），不读本机库/口令；临时目录、临时库及 `-wal`/`-shm`/`-journal`
//! 与子进程日志在 Drop/收尾时自清；端口由系统分配、`NO_PROXY` 隔离；权限样本在 root/特权下打印
//! 可见 SKIP（权限探针自检）；不写绝对日期、不以固定 sleep 赌时序、不硬编码全局计数。

mod common;

use std::collections::{HashMap, HashSet};
use std::net::{SocketAddr, TcpStream};
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use common::{
    gateway_bin, log_reports_listening, mock_upstream, read_log, release_port, reserve_port,
    spawn_gateway, usage_facts, TestGateway,
};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::SqlitePool;
use wiremock::matchers::method;
use wiremock::{Mock, MockServer, ResponseTemplate};

const ANTHROPIC_OK: &str = r#"{"id":"msg_283","type":"message","role":"assistant","model":"claude-x","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":10,"output_tokens":7}}"#;
const AUTH_ANTHROPIC_BODY: &str =
    r#"{"type":"error","error":{"type":"authentication_error","message":"invalid gateway token"}}"#;
const AUTH_OPENAI_BODY: &str = r#"{"error":{"message":"invalid gateway token","type":"authentication_error","param":null,"code":null}}"#;

/// 启动失败三档语义的最小类别短语（不绑定 #309 负责的整句文案）。
/// 结构缺失按 #309 定稿 A3 细分缺表与缺列两类，并点名 `表` / `表.列`。
const OPEN_CATEGORY: &str = "cannot be opened";
const UNREADABLE_CATEGORY: &str = "cannot be read";
const MISSING_TABLE_CATEGORY: &str = "missing a required table";
const MISSING_COLUMN_CATEGORY: &str = "missing a required column";

/// #309 定稿 A3 缺表短语：类别短语 + 反引号点名的具体表。
fn missing_table_phrase(table: &str) -> String {
    format!("{MISSING_TABLE_CATEGORY} `{table}`")
}

/// #309 定稿 A3 缺列短语：类别短语 + 反引号点名的具体 `表.列`。
fn missing_column_phrase(table: &str, column: &str) -> String {
    format!("{MISSING_COLUMN_CATEGORY} `{table}.{column}`")
}

/// 结构不对（缺表或缺列）语义判定：命中任一 A3 类别短语即视为结构缺失输出。
fn reports_schema_category(stderr: &str) -> bool {
    stderr.contains(MISSING_TABLE_CATEGORY) || stderr.contains(MISSING_COLUMN_CATEGORY)
}

/// 启动失败子进程的显式哨兵凭据：只允许以 `set` 形式出现在 startup 摘要，值不得出现在任何输出里。
const STATIC_TOKEN: &str = "agw-283-static-token-sentinel-0001";
const UPSTREAM_KEY: &str = "agw-283-upstream-key-sentinel-0001";

/// 运行期失效样本写入库文件的垃圾内容（只作明显哨兵，不泄露到响应/日志）。
const CORRUPT_SENTINEL: &[u8] = b"agw283-corrupted-store-sentinel-not-a-sqlite-database";

/// 8 张必需表及必需列（设计 §二；与 `store_sqlite.rs` 的 `REQUIRED_TABLES` 同口径）。
const REQUIRED_COLUMNS: [(&str, &[&str]); 8] = [
    (
        "virtual_keys",
        &[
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
    ),
    ("organizations", &["id", "tenant_id", "kind", "enabled"]),
    ("users", &["id", "tenant_id", "enabled", "status"]),
    (
        "organization_memberships",
        &["user_id", "organization_id", "enabled"],
    ),
    ("teams", &["id", "tenant_id", "organization_id", "enabled"]),
    ("team_memberships", &["team_id", "user_id", "enabled"]),
    ("projects", &["id", "tenant_id", "team_id", "enabled"]),
    ("agents", &["id", "tenant_id", "enabled", "kill_switch"]),
];

/// 9 个可选列（设计 §二；缺任一列不拒启，按对应约束不存在处理）。
const OPTIONAL_COLUMNS: [(&str, &str); 9] = [
    ("virtual_keys", "default_project_id"),
    ("virtual_keys", "default_application_id"),
    ("virtual_keys", "default_tool_id"),
    ("virtual_keys", "expires_at"),
    ("virtual_keys", "allowed_models"),
    ("virtual_keys", "blocked"),
    ("teams", "models"),
    ("projects", "models"),
    ("organizations", "models"),
];

/// 8 张表的完整列定义（必需列 + 可选列），夹具按需要整体/逐列裁剪。
const FULL_COLUMNS: [(&str, &[(&str, &str)]); 8] = [
    (
        "virtual_keys",
        &[
            ("id", "TEXT PRIMARY KEY"),
            ("tenant_id", "TEXT NOT NULL"),
            ("key_hash", "TEXT NOT NULL UNIQUE"),
            ("enabled", "INTEGER NOT NULL"),
            ("default_project_id", "TEXT"),
            ("default_application_id", "TEXT"),
            ("default_tool_id", "TEXT"),
            ("expires_at", "TEXT"),
            ("allowed_models", "TEXT"),
            ("blocked", "INTEGER NOT NULL DEFAULT 0"),
            ("user_id", "TEXT"),
            ("organization_id", "TEXT"),
            ("team_id", "TEXT"),
            ("project_id", "TEXT"),
            ("agent_id", "TEXT"),
            ("is_service_account", "INTEGER NOT NULL DEFAULT 0"),
        ],
    ),
    (
        "organizations",
        &[
            ("id", "TEXT PRIMARY KEY"),
            ("tenant_id", "TEXT NOT NULL"),
            ("kind", "TEXT NOT NULL"),
            ("enabled", "INTEGER NOT NULL"),
            ("models", "TEXT"),
        ],
    ),
    (
        "users",
        &[
            ("id", "TEXT PRIMARY KEY"),
            ("tenant_id", "TEXT NOT NULL"),
            ("enabled", "INTEGER NOT NULL"),
            ("status", "TEXT NOT NULL"),
        ],
    ),
    (
        "organization_memberships",
        &[
            ("user_id", "TEXT NOT NULL"),
            ("organization_id", "TEXT NOT NULL"),
            ("enabled", "INTEGER NOT NULL"),
            ("PRIMARY KEY (user_id, organization_id)", ""),
        ],
    ),
    (
        "teams",
        &[
            ("id", "TEXT PRIMARY KEY"),
            ("tenant_id", "TEXT NOT NULL"),
            ("organization_id", "TEXT"),
            ("enabled", "INTEGER NOT NULL"),
            ("models", "TEXT"),
        ],
    ),
    (
        "team_memberships",
        &[
            ("team_id", "TEXT NOT NULL"),
            ("user_id", "TEXT NOT NULL"),
            ("enabled", "INTEGER NOT NULL"),
            ("PRIMARY KEY (team_id, user_id)", ""),
        ],
    ),
    (
        "projects",
        &[
            ("id", "TEXT PRIMARY KEY"),
            ("tenant_id", "TEXT NOT NULL"),
            ("team_id", "TEXT"),
            ("enabled", "INTEGER NOT NULL"),
            ("models", "TEXT"),
        ],
    ),
    (
        "agents",
        &[
            ("id", "TEXT PRIMARY KEY"),
            ("tenant_id", "TEXT NOT NULL"),
            ("enabled", "INTEGER NOT NULL"),
            ("kill_switch", "INTEGER NOT NULL DEFAULT 0"),
        ],
    ),
];

const SEED_USER_ORG: &str = "
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o1','t1','internal',1);
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u1','t1',1,'active');
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u1','o1',1);
";

const SEED_FULL_CHAIN: &str = "
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o1','t1','internal',1);
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u1','t1',1,'active');
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u1','o1',1);
    INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm1','t1','o1',1);
    INSERT INTO team_memberships (team_id, user_id, enabled) VALUES ('tm1','u1',1);
    INSERT INTO projects (id, tenant_id, team_id, enabled) VALUES ('p1','t1','tm1',1);
    INSERT INTO agents (id, tenant_id, enabled, kill_switch) VALUES ('a1','t1',1,0);
";

// ─── 临时目录 / 权限与端口守卫 ────────────────────────────────────────────────

struct TempDir {
    path: PathBuf,
}

impl TempDir {
    fn new(prefix: &str) -> Self {
        let path = std::env::temp_dir().join(format!("{prefix}-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&path).expect("create temp dir");
        Self { path }
    }

    fn file(&self, name: &str) -> PathBuf {
        self.path.join(name)
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.path);
    }
}

/// 只读目录守卫：构造时 chmod 0555，Drop 时恢复 0755，失败路径也能清理临时目录。
struct ReadOnlyDir {
    path: PathBuf,
}

impl ReadOnlyDir {
    fn lock(path: &Path) -> Self {
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o555))
            .expect("chmod dir read-only");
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

/// 文件权限守卫：按样本设置权限，Drop 时恢复到可清理的权限。
struct RestoreMode {
    path: PathBuf,
    restore_mode: u32,
}

impl RestoreMode {
    fn set(path: &Path, mode: u32, restore_mode: u32) -> Self {
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode))
            .expect("chmod fixture file");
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

/// 权限探针：当前进程是否能越过 000 文件与 0555 目录的权限位（root / CAP_DAC_OVERRIDE 等）。
struct PermissionProbe {
    file_bypass: bool,
    dir_bypass: bool,
}

fn permission_probe() -> PermissionProbe {
    let dir = TempDir::new("aigateway-283-perm-probe");
    let file = dir.file("probe-file");
    std::fs::write(&file, b"probe").expect("write probe file");
    std::fs::set_permissions(&file, std::fs::Permissions::from_mode(0o000))
        .expect("chmod probe file");
    let file_bypass = std::fs::File::open(&file).is_ok();
    let _ = std::fs::set_permissions(&file, std::fs::Permissions::from_mode(0o600));

    let locked = dir.file("probe-dir");
    std::fs::create_dir_all(&locked).expect("create probe dir");
    std::fs::set_permissions(&locked, std::fs::Permissions::from_mode(0o555))
        .expect("chmod probe dir");
    let child = locked.join("child");
    let dir_bypass = std::fs::File::create(&child).is_ok();
    let _ = std::fs::remove_file(&child);
    let _ = std::fs::set_permissions(&locked, std::fs::Permissions::from_mode(0o755));
    PermissionProbe {
        file_bypass,
        dir_bypass,
    }
}

// ─── 数据库夹具 ────────────────────────────────────────────────────────────────

fn key_hash(plaintext: &str) -> String {
    Sha256::digest(plaintext.as_bytes())
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

fn is_optional_column(table: &str, column: &str) -> bool {
    OPTIONAL_COLUMNS.contains(&(table, column))
}

/// 生成建表语句：可按需去掉一张表（`missing_table`）、一列（`missing_column`）或全部可选列（`legacy`）。
fn build_tables(
    missing_table: Option<&str>,
    missing_column: Option<(&str, &str)>,
    legacy: bool,
) -> Vec<String> {
    let mut ddls = Vec::new();
    for &(table, columns) in FULL_COLUMNS.iter() {
        if missing_table == Some(table) {
            continue;
        }
        let defs: Vec<String> = columns
            .iter()
            .filter(|(name, ty)| {
                if ty.is_empty() {
                    // 表级约束（如联合主键）引用了被删列时一并去掉，否则建表本身失败。
                    !matches!(missing_column, Some((t, c)) if t == table && name.contains(c))
                } else {
                    !matches!(missing_column, Some((t, c)) if t == table && c == *name)
                }
            })
            .filter(|(name, _)| !(legacy && is_optional_column(table, name)))
            .map(|(name, ty)| {
                if ty.is_empty() {
                    name.to_string()
                } else {
                    format!("{name} {ty}")
                }
            })
            .collect();
        ddls.push(format!("CREATE TABLE {table} ({})", defs.join(", ")));
    }
    ddls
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

async fn open_ro(path: &Path) -> SqlitePool {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("open fixture db read connection")
}

async fn try_open_ro(path: &Path) -> Option<SqlitePool> {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .ok()
}

#[derive(Clone, Copy)]
struct KeySeed<'a> {
    id: &'a str,
    plaintext: &'a str,
    user_id: Option<&'a str>,
    organization_id: Option<&'a str>,
    team_id: Option<&'a str>,
    project_id: Option<&'a str>,
    agent_id: Option<&'a str>,
}

fn key_user_org<'a>(id: &'a str, plaintext: &'a str) -> KeySeed<'a> {
    KeySeed {
        id,
        plaintext,
        user_id: Some("u1"),
        organization_id: Some("o1"),
        team_id: None,
        project_id: None,
        agent_id: None,
    }
}

fn key_full_chain<'a>(id: &'a str, plaintext: &'a str) -> KeySeed<'a> {
    KeySeed {
        id,
        plaintext,
        user_id: Some("u1"),
        organization_id: Some("o1"),
        team_id: Some("tm1"),
        project_id: Some("p1"),
        agent_id: Some("a1"),
    }
}

async fn write_db(path: &Path, ddls: &[String], seed: &str, keys: &[KeySeed<'_>], wal: bool) {
    let pool = open_rw(path).await;
    if wal {
        let mode = sqlx::query_scalar::<_, String>("PRAGMA journal_mode=WAL")
            .fetch_one(&pool)
            .await
            .expect("set WAL");
        assert_eq!(mode.to_lowercase(), "wal");
    }
    for ddl in ddls {
        sqlx::query(sqlx::AssertSqlSafe(ddl.as_str()))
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
    for key in keys {
        sqlx::query(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id, team_id, project_id, agent_id, is_service_account) VALUES (?1,'t1',?2,1,?3,?4,?5,?6,?7,0)",
        )
        .bind(key.id)
        .bind(key_hash(key.plaintext))
        .bind(key.user_id)
        .bind(key.organization_id)
        .bind(key.team_id)
        .bind(key.project_id)
        .bind(key.agent_id)
        .execute(&pool)
        .await
        .expect("insert fixture key");
    }
    pool.close().await;
}

// ─── 启动失败黑盒夹具（子进程 + 端口监听观测） ─────────────────────────────────

struct StartupOutcome {
    exit_code: Option<i32>,
    stdout: String,
    stderr: String,
    listen_addr: SocketAddr,
    saw_listening: bool,
    port_open_after_exit: bool,
}

fn base_env() -> Vec<(String, String)> {
    vec![
        (
            "GATEWAY_UPSTREAM_BASE_URL".into(),
            "http://127.0.0.1:9".into(),
        ),
        ("GATEWAY_UPSTREAM_ALLOW_HTTP".into(), "1".into()),
        ("GATEWAY_TOKEN".into(), STATIC_TOKEN.into()),
        ("DEEPSEEK_API_KEY".into(), UPSTREAM_KEY.into()),
        ("RUST_LOG".into(), "info".into()),
    ]
}

/// 以系统分配的回环端口启动网关子进程，等它自行退出；期间轮询监听端口是否可连接。
fn run_gateway_until_exit(extra: &[(&str, &str)]) -> StartupOutcome {
    let addr = reserve_port();
    let lease = PortLease(addr);
    let mut env = base_env();
    env.push(("GATEWAY_LISTEN_ADDR".into(), addr.to_string()));
    for (key, value) in extra {
        env.push(((*key).to_string(), (*value).to_string()));
    }
    let mut child = Command::new(gateway_bin())
        .env_clear()
        .env("PATH", std::env::var("PATH").unwrap_or_default())
        .envs(env)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn gateway binary");

    let wait = Duration::from_secs(10);
    let deadline = Instant::now() + wait;
    let mut saw_listening = false;
    loop {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) => {
                if !saw_listening
                    && TcpStream::connect_timeout(&addr, Duration::from_millis(20)).is_ok()
                {
                    saw_listening = true;
                }
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    panic!("网关 10s 内未退出（本应拒绝启动）；extra={extra:?}");
                }
                std::thread::sleep(Duration::from_millis(2));
            }
            Err(error) => panic!("try_wait 失败: {error}"),
        }
    }
    let output = child.wait_with_output().expect("collect gateway output");
    let port_open_after_exit = TcpStream::connect_timeout(&addr, Duration::from_millis(50)).is_ok();
    drop(lease);
    StartupOutcome {
        exit_code: output.status.code(),
        stdout: String::from_utf8_lossy(&output.stdout).into_owned(),
        stderr: String::from_utf8_lossy(&output.stderr).into_owned(),
        listen_addr: addr,
        saw_listening,
        port_open_after_exit,
    }
}

fn json_events(log: &str, message: &str) -> Vec<Value> {
    log.lines()
        .filter_map(|line| serde_json::from_str::<Value>(line).ok())
        .filter(|value| {
            value
                .get("fields")
                .and_then(|fields| fields.get("message"))
                .and_then(Value::as_str)
                == Some(message)
        })
        .collect()
}

fn field_keys(value: &Value) -> Vec<String> {
    let mut keys: Vec<String> = value
        .get("fields")
        .and_then(|fields| fields.as_object())
        .map(|fields| fields.keys().cloned().collect())
        .unwrap_or_default();
    keys.sort();
    keys
}

/// 启动失败公共断言：退出码 2、stderr 含期望语义、不含敏感内容、无 `listening`、监听端口从未可连接。
fn assert_refused(extra: &[(&str, &str)], expected: &[&str], forbidden: &[&str]) -> StartupOutcome {
    let outcome = run_gateway_until_exit(extra);
    assert_eq!(
        outcome.exit_code,
        Some(2),
        "启动失败必须退出码 2；stderr={}",
        outcome.stderr
    );
    for part in expected {
        assert!(
            outcome.stderr.contains(part),
            "stderr 应含 `{part}`；实际 stderr={}",
            outcome.stderr
        );
    }
    let combined = format!("{}\n{}", outcome.stdout, outcome.stderr);
    for value in forbidden {
        assert!(
            !combined.contains(value),
            "启动输出不得含 `{value}`；stderr={} stdout={}",
            outcome.stderr,
            outcome.stdout
        );
    }
    assert!(
        !combined.contains(STATIC_TOKEN) && !combined.contains(UPSTREAM_KEY),
        "启动输出不得含凭据值：stderr={} stdout={}",
        outcome.stderr,
        outcome.stdout
    );
    assert!(
        !outcome.stderr.contains("listening") && !outcome.stdout.contains("\"listening\""),
        "启动失败不得进入监听：stderr={} stdout={}",
        outcome.stderr,
        outcome.stdout
    );
    assert!(
        !outcome.saw_listening,
        "启动失败期间配置的监听端口不得可连接（addr={}）",
        outcome.listen_addr
    );
    assert!(
        !outcome.port_open_after_exit,
        "启动失败退出后监听端口不得可连接（addr={}）",
        outcome.listen_addr
    );
    outcome
}

/// `startup` 摘录允许在打开密钥库前输出，但不是开始服务记录；只允许含 `set`，不得含路径与凭据。
fn assert_startup_excerpt_logged(outcome: &StartupOutcome, forbidden: &[&str]) {
    let startup = json_events(&outcome.stdout, "startup");
    assert_eq!(
        startup.len(),
        1,
        "配置合法时应在打开密钥库前输出一次 startup 摘录；stdout={}",
        outcome.stdout
    );
    assert_eq!(
        field_keys(&startup[0]),
        vec!["message", "startup"],
        "startup 摘要日志字段不变"
    );
    let summary = startup[0]
        .pointer("/fields/startup")
        .and_then(Value::as_str)
        .expect("startup 摘要字段");
    assert!(
        summary.contains("GATEWAY_TOKEN=set") && summary.contains("DEEPSEEK_API_KEY=set"),
        "startup 摘录只打变量名与 set：{summary}"
    );
    for value in forbidden {
        assert!(
            !summary.contains(value),
            "startup 摘录不得含 `{value}`：{summary}"
        );
    }
    assert!(
        !summary.contains(STATIC_TOKEN) && !summary.contains(UPSTREAM_KEY),
        "startup 摘录不得含凭据值：{summary}"
    );
}

async fn assert_healthz_unreachable(base: &str) {
    let client = reqwest::Client::builder()
        .no_proxy()
        .connect_timeout(Duration::from_millis(300))
        .timeout(Duration::from_millis(500))
        .build()
        .expect("build probe client");
    let result = client.get(format!("{base}/healthz")).send().await;
    assert!(result.is_err(), "启动失败后 /healthz 必须不可达");
}

// ─── 启动成功后的 HTTP / 日志 / 拒绝记录夹具 ───────────────────────────────────

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
enum Entry {
    Messages,
    Chat,
    Responses,
    ModelsOpenAi,
    ModelsAnthropic,
}

impl Entry {
    const ALL: [Entry; 5] = [
        Entry::Messages,
        Entry::Chat,
        Entry::Responses,
        Entry::ModelsOpenAi,
        Entry::ModelsAnthropic,
    ];

    fn path(self) -> &'static str {
        match self {
            Entry::Messages => "/v1/messages",
            Entry::Chat => "/v1/chat/completions",
            Entry::Responses => "/v1/responses",
            Entry::ModelsOpenAi | Entry::ModelsAnthropic => "/v1/models",
        }
    }

    fn expected_401_body(self) -> &'static str {
        match self {
            Entry::Messages | Entry::ModelsAnthropic => AUTH_ANTHROPIC_BODY,
            Entry::Chat | Entry::Responses | Entry::ModelsOpenAi => AUTH_OPENAI_BODY,
        }
    }
}

struct HttpReply {
    status: u16,
    body: String,
    request_id: Option<String>,
    content_type: String,
}

fn http_client() -> reqwest::Client {
    reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .expect("build http client")
}

async fn send(entry: Entry, key: &str, base: &str) -> HttpReply {
    let client = http_client();
    let mut req = match entry {
        Entry::Messages => client
            .post(format!("{base}/v1/messages"))
            .header("content-type", "application/json")
            .body(
                json!({"model":"claude-x","max_tokens":8,"messages":[{"role":"user","content":"hi"}]})
                    .to_string(),
            ),
        Entry::Chat => client
            .post(format!("{base}/v1/chat/completions"))
            .header("content-type", "application/json")
            .body(
                json!({"model":"deepseek-chat","messages":[{"role":"user","content":"hi"}]})
                    .to_string(),
            ),
        Entry::Responses => client
            .post(format!("{base}/v1/responses"))
            .header("content-type", "application/json")
            .body(json!({"model":"gpt-5","input":"hi"}).to_string()),
        Entry::ModelsOpenAi | Entry::ModelsAnthropic => client.get(format!("{base}/v1/models")),
    };
    if entry == Entry::ModelsAnthropic {
        req = req.header("anthropic-version", "2023-06-01");
    }
    req = req.header("authorization", format!("Bearer {key}"));
    let resp = req.send().await.expect("send request");
    let status = resp.status().as_u16();
    let content_type = resp
        .headers()
        .get("content-type")
        .and_then(|value| value.to_str().ok())
        .unwrap_or_default()
        .to_string();
    let request_id = resp
        .headers()
        .get("x-request-id")
        .and_then(|value| value.to_str().ok())
        .map(str::to_string);
    let body = resp.text().await.unwrap_or_default();
    HttpReply {
        status,
        body,
        request_id,
        content_type,
    }
}

/// 与网关 `masked_bearer_prefix` 同口径：仅 `agw-` 开头保留前 14 字符加省略号，其余 NULL。
fn masked_prefix(key: &str) -> Option<String> {
    if !key.starts_with("agw-") {
        return None;
    }
    Some(format!("{}…", key.chars().take(14).collect::<String>()))
}

async fn mount_ok_upstream(upstream: &MockServer) {
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(ANTHROPIC_OK.as_bytes().to_vec(), "application/json"),
        )
        .mount(upstream)
        .await;
}

async fn upstream_count(upstream: &MockServer) -> usize {
    upstream.received_requests().await.expect("recorded").len()
}

async fn spawn_keys_gateway(
    keys_path: &Path,
    usage_path: Option<&Path>,
    upstream_base: &str,
) -> TestGateway {
    let keys = keys_path.to_string_lossy().into_owned();
    let mut env: Vec<(String, String)> = vec![
        ("GATEWAY_KEYS_STORE".into(), "sqlite".into()),
        ("GATEWAY_KEYS_SQLITE_PATH".into(), keys),
    ];
    if let Some(usage_path) = usage_path {
        env.push(("GATEWAY_USAGE_SINK".into(), "sqlite".into()));
        env.push((
            "GATEWAY_USAGE_SQLITE_PATH".into(),
            usage_path.to_string_lossy().into_owned(),
        ));
    }
    let env_refs: Vec<(&str, &str)> = env.iter().map(|(k, v)| (k.as_str(), v.as_str())).collect();
    spawn_gateway(upstream_base, &env_refs).await
}

async fn read_log_then_stop(gw: TestGateway) -> String {
    let log = read_log(&gw).await;
    let log_path = gw.log_path.clone();
    drop(gw);
    let _ = std::fs::remove_file(log_path);
    log
}

async fn assert_healthz_ok(gw: &TestGateway) {
    let resp = http_client()
        .get(format!("{}/healthz", gw.base))
        .send()
        .await
        .expect("GET /healthz");
    assert_eq!(resp.status(), 200, "合法身份库启动后 /healthz 应 200");
    assert_eq!(resp.text().await.expect("healthz body"), "ok");
}

struct Rejection {
    request_id: String,
    entry: Entry,
    reason: &'static str,
    expected_key_prefix: Option<String>,
}

struct RejectedRow {
    path: String,
    status_code: i64,
    reason: String,
    detail: Option<String>,
    organization_id: Option<String>,
    key_prefix: Option<String>,
}

type RejectedTuple = (
    String,
    String,
    i64,
    String,
    Option<String>,
    Option<String>,
    Option<String>,
);

/// 轮询等拒绝记录落盘到期望条数（事件驱动、带截止时间，不以固定 sleep 赌时序）。
async fn wait_rejected_rows(usage: &Path, expected: usize) -> HashMap<String, RejectedRow> {
    let wait = Duration::from_secs(5);
    let deadline = Instant::now() + wait;
    loop {
        if let Some(pool) = try_open_ro(usage).await {
            let rows = sqlx::query_as::<_, RejectedTuple>(
                "SELECT request_id, path, status_code, reason, detail, organization_id, key_prefix FROM rejected_requests",
            )
            .fetch_all(&pool)
            .await;
            pool.close().await;
            if let Ok(rows) = rows {
                if rows.len() >= expected {
                    let mut map = HashMap::new();
                    for (
                        request_id,
                        path,
                        status_code,
                        reason,
                        detail,
                        organization_id,
                        key_prefix,
                    ) in rows
                    {
                        map.insert(
                            request_id,
                            RejectedRow {
                                path,
                                status_code,
                                reason,
                                detail,
                                organization_id,
                                key_prefix,
                            },
                        );
                    }
                    return map;
                }
            }
        }
        assert!(
            Instant::now() < deadline,
            "等待 rejected_requests 落盘超时（期望 {expected} 行）"
        );
        tokio::time::sleep(Duration::from_millis(25)).await;
    }
}

async fn wait_usage_has(usage: &Path, request_id: &str) {
    let wait = Duration::from_secs(5);
    let deadline = Instant::now() + wait;
    loop {
        if let Some(pool) = try_open_ro(usage).await {
            let found = sqlx::query_scalar::<_, i64>(
                "SELECT COUNT(*) FROM usage_events WHERE request_id = ?1",
            )
            .bind(request_id)
            .fetch_one(&pool)
            .await;
            pool.close().await;
            if let Ok(count) = found {
                if count >= 1 {
                    return;
                }
            }
        }
        assert!(
            Instant::now() < deadline,
            "等待 usage_events 落盘超时 request_id={request_id}"
        );
        tokio::time::sleep(Duration::from_millis(25)).await;
    }
}

async fn usage_request_ids(usage: &Path) -> Vec<String> {
    let pool = open_ro(usage).await;
    let ids = sqlx::query_scalar::<_, String>("SELECT request_id FROM usage_events")
        .fetch_all(&pool)
        .await
        .expect("read usage_events");
    pool.close().await;
    ids
}

async fn usage_count(usage: &Path) -> i64 {
    let pool = open_ro(usage).await;
    let count = sqlx::query_scalar::<_, i64>("SELECT COUNT(*) FROM usage_events")
        .fetch_one(&pool)
        .await
        .expect("count usage_events");
    pool.close().await;
    count
}

/// 逐请求核对 `x-request-id` 三处追溯、日志/拒绝记录字段不变、响应体不泄露、被拒请求零用量。
async fn verify_trace(
    rejections: &[Rejection],
    log: &str,
    rows: &HashMap<String, RejectedRow>,
    usage: &Path,
) {
    assert_eq!(
        rows.len(),
        rejections.len(),
        "每个 401 恰好一条被拒记录（多出说明有请求被误记或漏记）"
    );
    let identity_events = json_events(log, "identity rejected");
    let rejection_events = json_events(log, "request_rejected");
    let observations = json_events(log, "request");
    for rejection in rejections {
        let row = rows
            .get(&rejection.request_id)
            .unwrap_or_else(|| panic!("缺少被拒记录 request_id={}", rejection.request_id));
        assert_eq!(row.path, rejection.entry.path(), "被拒记录 path");
        assert_eq!(row.status_code, 401, "被拒记录 status_code");
        assert_eq!(row.reason, rejection.reason, "被拒记录 reason");
        assert_eq!(
            row.detail.as_deref(),
            Some("authentication failed"),
            "被拒记录 detail"
        );
        assert_eq!(
            row.organization_id, None,
            "认证失败 organization_id 必须为 NULL"
        );
        assert_eq!(
            row.key_prefix, rejection.expected_key_prefix,
            "key_prefix 规则（仅 agw- 开头 Bearer 前 14 字符加省略号，其余 NULL）"
        );

        let identity = identity_events
            .iter()
            .find(|event| {
                event.pointer("/fields/request_id").and_then(Value::as_str)
                    == Some(rejection.request_id.as_str())
            })
            .unwrap_or_else(|| {
                panic!(
                    "日志缺少 identity rejected 事件 request_id={}",
                    rejection.request_id
                )
            });
        assert_eq!(
            identity.pointer("/fields/reason").and_then(Value::as_str),
            Some(rejection.reason),
            "身份失败日志 reason"
        );
        assert_eq!(
            field_keys(identity),
            vec!["message", "reason", "request_id"],
            "身份失败日志字段不变（只含 request_id 与 reason）"
        );

        let rejected_event = rejection_events
            .iter()
            .find(|event| {
                event.pointer("/fields/request_id").and_then(Value::as_str)
                    == Some(rejection.request_id.as_str())
            })
            .unwrap_or_else(|| {
                panic!(
                    "日志缺少 request_rejected 事件 request_id={}",
                    rejection.request_id
                )
            });
        assert_eq!(
            rejected_event
                .pointer("/fields/reason")
                .and_then(Value::as_str),
            Some(rejection.reason),
            "request_rejected 日志 reason"
        );
        assert_eq!(
            rejected_event
                .pointer("/fields/status")
                .and_then(Value::as_u64),
            Some(401),
            "request_rejected 日志 status"
        );
        assert_eq!(
            rejected_event
                .pointer("/fields/path")
                .and_then(Value::as_str),
            Some(rejection.entry.path()),
            "request_rejected 日志 path"
        );

        let observation = observations
            .iter()
            .find(|event| {
                event.pointer("/fields/request_id").and_then(Value::as_str)
                    == Some(rejection.request_id.as_str())
            })
            .unwrap_or_else(|| panic!("日志缺少请求观测行 request_id={}", rejection.request_id));
        assert_eq!(
            observation
                .pointer("/fields/status")
                .and_then(Value::as_u64),
            Some(401),
            "观测行 status"
        );
        assert_eq!(
            observation.pointer("/fields/path").and_then(Value::as_str),
            Some(rejection.entry.path()),
            "观测行 path"
        );
        assert_eq!(
            observation
                .pointer("/fields/upstream_ms")
                .and_then(Value::as_str),
            Some("None"),
            "认证失败观测行 upstream_ms 保持基线输出 None"
        );
        assert_eq!(
            observation
                .pointer("/fields/outcome")
                .and_then(Value::as_str),
            Some("Completed"),
            "认证失败观测行 outcome"
        );
        assert_eq!(
            field_keys(observation),
            vec![
                "first_byte_ms",
                "message",
                "outcome",
                "path",
                "request_id",
                "status",
                "stream",
                "total_ms",
                "upstream_ms",
            ],
            "请求观测行 8 字段（不新增字段）"
        );
    }

    let usage_ids = usage_request_ids(usage).await;
    let rejected_ids: HashSet<&str> = rejections
        .iter()
        .map(|rejection| rejection.request_id.as_str())
        .collect();
    for id in usage_ids {
        assert!(
            !rejected_ids.contains(id.as_str()),
            "被拒请求不得产生用量记录 request_id={id}"
        );
    }
    for fact in usage_facts(log) {
        if let Some(id) = fact.get("request_id").and_then(Value::as_str) {
            assert!(
                !rejected_ids.contains(id),
                "被拒请求不得产生 usage_fact 日志 request_id={id}"
            );
        }
    }
}

fn assert_json_401(reply: &HttpReply, entry: Entry, label: &str) {
    assert_eq!(reply.status, 401, "{label} {entry:?} 应 401");
    assert_eq!(
        reply.body,
        entry.expected_401_body(),
        "{label} {entry:?} 响应体应为固定认证失败信封"
    );
    assert!(
        reply.content_type.contains("application/json"),
        "{label} {entry:?} 401 content-type 应为 JSON，实际 {}",
        reply.content_type
    );
}

// ─── AC-1：打不开 / 读不出来启动失败、不监听、不服务、无泄露；合法库正常 ──────────

#[tokio::test]
async fn ac1_startup_refuses_missing_path_directory_and_non_sqlite_store() {
    let root = TempDir::new("aigateway-283-ac1");

    // 路径不存在（父目录不存在）→ 打不开。
    let missing_marker = format!("agw283-missing-{}", uuid::Uuid::new_v4().simple());
    let missing_path = root.file(&missing_marker).join("keys.db");
    let missing_text = missing_path.to_string_lossy().into_owned();
    let outcome = assert_refused(
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", missing_text.as_str()),
        ],
        &["GATEWAY_KEYS_SQLITE_PATH", OPEN_CATEGORY],
        &[missing_text.as_str(), missing_marker.as_str()],
    );
    assert!(
        !reports_schema_category(&outcome.stderr) && !outcome.stderr.contains(UNREADABLE_CATEGORY),
        "路径不存在应归打不开而非缺表或读不出来：{}",
        outcome.stderr
    );
    assert_startup_excerpt_logged(&outcome, &[missing_text.as_str(), missing_marker.as_str()]);

    // 路径是目录 → 打不开。
    let dir_marker = format!("agw283-dir-{}", uuid::Uuid::new_v4().simple());
    let dir_path = root.file(&dir_marker);
    std::fs::create_dir_all(&dir_path).expect("create dir fixture");
    let dir_text = dir_path.to_string_lossy().into_owned();
    let outcome = assert_refused(
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", dir_text.as_str()),
        ],
        &["GATEWAY_KEYS_SQLITE_PATH", OPEN_CATEGORY],
        &[dir_text.as_str(), dir_marker.as_str()],
    );
    assert!(
        !reports_schema_category(&outcome.stderr) && !outcome.stderr.contains(UNREADABLE_CATEGORY),
        "路径是目录应归打不开：{}",
        outcome.stderr
    );
    assert_startup_excerpt_logged(&outcome, &[dir_text.as_str(), dir_marker.as_str()]);

    // 非 SQLite 内容文件 → 读不出来，不得回显文件内容。
    let garbage_path = root.file("not-a-db-283.db");
    let garbage_sentinel = "agw283-not-a-sqlite-content-sentinel";
    std::fs::write(&garbage_path, garbage_sentinel).expect("write garbage fixture");
    let garbage_text = garbage_path.to_string_lossy().into_owned();
    let outcome = assert_refused(
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", garbage_text.as_str()),
        ],
        &["GATEWAY_KEYS_SQLITE_PATH", UNREADABLE_CATEGORY],
        &[garbage_text.as_str(), garbage_sentinel],
    );
    assert!(
        !reports_schema_category(&outcome.stderr),
        "非 SQLite 文件应归读不出来而非缺表：{}",
        outcome.stderr
    );
    assert_startup_excerpt_logged(&outcome, &[garbage_text.as_str(), garbage_sentinel]);
}

#[tokio::test]
async fn ac1_permission_denied_store_samples_skip_when_privileged() {
    let probe = permission_probe();
    assert_eq!(
        probe.file_bypass, probe.dir_bypass,
        "权限探针自检：文件 000 与目录 0555 探针结果必须一致"
    );
    if probe.file_bypass {
        eprintln!(
            "SKIP ac1_permission_denied_store_samples: 当前进程可越过 000 文件与 0555 目录权限（root/特权），权限受限样本无法成立；file_bypass={} dir_bypass={}",
            probe.file_bypass, probe.dir_bypass
        );
        return;
    }

    let root = TempDir::new("aigateway-283-perm");
    let base_db = root.file("base.db");
    write_db(
        &base_db,
        &build_tables(None, None, false),
        SEED_USER_ORG,
        &[key_user_org("k1", "agw-283-perm-key-0001")],
        false,
    )
    .await;

    // 文件无读取权限（000）→ 打不开。
    let noperm = root.file("no-perm-283.db");
    std::fs::copy(&base_db, &noperm).expect("copy fixture db");
    let _restore = RestoreMode::set(&noperm, 0o000, 0o600);
    let noperm_text = noperm.to_string_lossy().into_owned();
    let outcome = assert_refused(
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", noperm_text.as_str()),
        ],
        &["GATEWAY_KEYS_SQLITE_PATH", OPEN_CATEGORY],
        &[noperm_text.as_str()],
    );
    assert!(
        !reports_schema_category(&outcome.stderr) && !outcome.stderr.contains(UNREADABLE_CATEGORY),
        "无读取权限应归打不开：{}",
        outcome.stderr
    );
    assert_startup_excerpt_logged(&outcome, &[noperm_text.as_str()]);
    drop(_restore);

    // 真 WAL 库删 -wal/-shm 且目录不可写 → 读不出来（非 root）；不得报成缺表。
    let wal_marker = format!("agw283-wal-{}", uuid::Uuid::new_v4().simple());
    let wal_dir = root.file(&wal_marker);
    std::fs::create_dir_all(&wal_dir).expect("create wal dir");
    let wal_db = wal_dir.join("keys.db");
    write_db(
        &wal_db,
        &build_tables(None, None, false),
        SEED_USER_ORG,
        &[key_user_org("k1", "agw-283-wal-key-0001")],
        true,
    )
    .await;
    for suffix in ["-wal", "-shm"] {
        let _ = std::fs::remove_file(format!("{}{suffix}", wal_db.display()));
    }
    let wal_db_text = wal_db.to_string_lossy().into_owned();
    let lock = ReadOnlyDir::lock(&wal_dir);
    let outcome = assert_refused(
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", wal_db_text.as_str()),
        ],
        &["GATEWAY_KEYS_SQLITE_PATH", UNREADABLE_CATEGORY],
        &[wal_db_text.as_str(), wal_marker.as_str()],
    );
    assert!(
        !reports_schema_category(&outcome.stderr),
        "WAL 缺旁路且目录不可写应归读不出来而非缺表：{}",
        outcome.stderr
    );
    assert_startup_excerpt_logged(&outcome, &[wal_db_text.as_str(), wal_marker.as_str()]);
    drop(lock);
}

#[tokio::test]
async fn ac1_valid_store_starts_listens_and_serves_request() {
    let root = TempDir::new("aigateway-283-valid");
    let keys_path = root.file("keys.db");
    let key = "agw-283-valid-key-0001";
    write_db(
        &keys_path,
        &build_tables(None, None, false),
        SEED_USER_ORG,
        &[key_user_org("k-valid", key)],
        false,
    )
    .await;
    let keys_text = keys_path.to_string_lossy().into_owned();
    let key_hash_hex = key_hash(key);

    let (upstream, base) = mock_upstream().await;
    mount_ok_upstream(&upstream).await;
    let gw = spawn_keys_gateway(&keys_path, None, &base).await;
    assert_healthz_ok(&gw).await;

    let reply = send(Entry::Messages, key, &gw.base).await;
    assert_eq!(
        reply.status, 200,
        "合法库有效密钥应到达上游: {}",
        reply.body
    );
    assert!(reply.request_id.is_some(), "成功响应应带 x-request-id");
    assert_eq!(
        upstream_count(&upstream).await,
        1,
        "合法库请求应恰好触达上游一次"
    );

    let addr = gw.addr;
    let gateway_token = gw.gateway_token.clone();
    let upstream_token = gw.upstream_key.clone();
    let log = read_log_then_stop(gw).await;
    assert!(
        log_reports_listening(&log, addr),
        "启动成功后日志应出现本进程 listening 记录"
    );
    let startup = json_events(&log, "startup");
    assert_eq!(startup.len(), 1, "启动成功应有一次 startup 摘录");
    let summary = startup[0]
        .pointer("/fields/startup")
        .and_then(Value::as_str)
        .expect("startup 摘要字段");
    assert!(
        summary.contains("GATEWAY_TOKEN=set") && summary.contains("DEEPSEEK_API_KEY=set"),
        "startup 摘录只打变量名与 set：{summary}"
    );
    for value in [
        keys_text.as_str(),
        key,
        key_hash_hex.as_str(),
        gateway_token.as_str(),
        upstream_token.as_str(),
    ] {
        assert!(!log.contains(value), "启动与请求日志不得含 `{value}`");
    }
    drop(upstream);
}

// ─── AC-2：缺必需表/列启动失败并点名表；缺可选列旧库与空库可启动 ────────────────

#[tokio::test]
async fn ac2_startup_refuses_each_missing_required_table_and_column() {
    let root = TempDir::new("aigateway-283-schema");
    let mut column_cases = 0usize;

    for &(table, columns) in REQUIRED_COLUMNS.iter() {
        // 逐张必需表缺失：退出码 2、点名该表、不监听。
        let missing_table_db = root.file(&format!("missing-table-{table}.db"));
        write_db(
            &missing_table_db,
            &build_tables(Some(table), None, false),
            "",
            &[],
            false,
        )
        .await;
        let path_text = missing_table_db.to_string_lossy().into_owned();
        let expected_table_phrase = missing_table_phrase(table);
        let outcome = assert_refused(
            &[
                ("GATEWAY_KEYS_STORE", "sqlite"),
                ("GATEWAY_KEYS_SQLITE_PATH", path_text.as_str()),
            ],
            &["GATEWAY_KEYS_SQLITE_PATH", expected_table_phrase.as_str()],
            &[path_text.as_str()],
        );
        assert!(
            !outcome.stderr.contains(OPEN_CATEGORY)
                && !outcome.stderr.contains(UNREADABLE_CATEGORY)
                && !outcome.stderr.contains(MISSING_COLUMN_CATEGORY),
            "缺表 {table} 应归结构缺失（缺表）而非缺列/打不开/读不出来：{}",
            outcome.stderr
        );
        assert_startup_excerpt_logged(&outcome, &[path_text.as_str()]);

        // 该表每一个必需列缺失：同样结构缺失并点名该表与该列（A3 缺列短语 `表.列`）。
        for column in columns {
            let missing_column_db = root.file(&format!("missing-column-{table}-{column}.db"));
            write_db(
                &missing_column_db,
                &build_tables(None, Some((table, column)), false),
                "",
                &[],
                false,
            )
            .await;
            let path_text = missing_column_db.to_string_lossy().into_owned();
            let expected_column_phrase = missing_column_phrase(table, column);
            let outcome = assert_refused(
                &[
                    ("GATEWAY_KEYS_STORE", "sqlite"),
                    ("GATEWAY_KEYS_SQLITE_PATH", path_text.as_str()),
                ],
                &["GATEWAY_KEYS_SQLITE_PATH", expected_column_phrase.as_str()],
                &[path_text.as_str()],
            );
            assert!(
                !outcome.stderr.contains(OPEN_CATEGORY)
                    && !outcome.stderr.contains(UNREADABLE_CATEGORY)
                    && !outcome.stderr.contains(MISSING_TABLE_CATEGORY),
                "缺列 {table}.{column} 应归结构缺失（缺列）而非缺表/打不开/读不出来：{}",
                outcome.stderr
            );
            assert_startup_excerpt_logged(&outcome, &[path_text.as_str()]);
            column_cases += 1;
        }
    }

    let expected_columns: usize = REQUIRED_COLUMNS.iter().map(|(_, cols)| cols.len()).sum();
    assert_eq!(
        column_cases, expected_columns,
        "每张表的每个必需列都应有一个缺列样本"
    );
}

#[tokio::test]
async fn ac2_legacy_db_missing_each_optional_column_starts_and_serves() {
    let root = TempDir::new("aigateway-283-optional");
    let key = "agw-283-optional-key-0001";
    for (index, &(table, column)) in OPTIONAL_COLUMNS.iter().enumerate() {
        let db_path = root.file(&format!("missing-optional-{index}-{table}-{column}.db"));
        write_db(
            &db_path,
            &build_tables(None, Some((table, column)), false),
            SEED_FULL_CHAIN,
            &[key_full_chain("k-full", key)],
            false,
        )
        .await;
        let (upstream, base) = mock_upstream().await;
        mount_ok_upstream(&upstream).await;
        let gw = spawn_keys_gateway(&db_path, None, &base).await;
        assert_healthz_ok(&gw).await;
        let reply = send(Entry::Messages, key, &gw.base).await;
        assert_eq!(
            reply.status, 200,
            "缺可选列 {table}.{column} 的旧库应可启动并处理有效密钥请求: {}",
            reply.body
        );
        assert_eq!(
            upstream_count(&upstream).await,
            1,
            "缺可选列 {table}.{column} 的旧库请求应到达上游"
        );
        let log = read_log_then_stop(gw).await;
        assert!(!log.contains(key), "日志不得含密钥明文");
        drop(upstream);
    }
}

#[tokio::test]
async fn ac2_legacy_db_missing_all_optional_columns_starts_with_valid_and_invalid_key() {
    let root = TempDir::new("aigateway-283-legacy");
    let keys_path = root.file("legacy.db");
    let usage_path = root.file("usage.db");
    let valid_key = "agw-283-legacy-valid-0001";
    let invalid_key = "agw-283-legacy-invalid-0002";
    write_db(
        &keys_path,
        &build_tables(None, None, true),
        SEED_USER_ORG,
        &[key_user_org("k-legacy", valid_key)],
        false,
    )
    .await;
    let valid_hash = key_hash(valid_key);

    let (upstream, base) = mock_upstream().await;
    mount_ok_upstream(&upstream).await;
    let gw = spawn_keys_gateway(&keys_path, Some(&usage_path), &base).await;
    assert_healthz_ok(&gw).await;

    // 有效密钥：既有口径放行，到达上游并产生用量。
    let valid = send(Entry::Messages, valid_key, &gw.base).await;
    assert_eq!(
        valid.status, 200,
        "缺全部可选列的旧库有效密钥应放行: {}",
        valid.body
    );
    let valid_rid = valid.request_id.expect("成功响应应带 x-request-id");
    assert_eq!(upstream_count(&upstream).await, 1, "有效密钥请求应到达上游");
    wait_usage_has(&usage_path, &valid_rid).await;

    // 无效密钥：既有口径按未知密钥拒绝，零新增上游请求。
    let invalid = send(Entry::Messages, invalid_key, &gw.base).await;
    assert_json_401(&invalid, Entry::Messages, "旧库无效密钥");
    let invalid_rid = invalid.request_id.expect("401 应带 x-request-id");
    assert_eq!(
        upstream_count(&upstream).await,
        1,
        "无效密钥不得新增上游请求"
    );

    let rejections = vec![Rejection {
        request_id: invalid_rid,
        entry: Entry::Messages,
        reason: "unknown_key",
        expected_key_prefix: masked_prefix(invalid_key),
    }];
    let rows = wait_rejected_rows(&usage_path, rejections.len()).await;
    let log = read_log_then_stop(gw).await;
    verify_trace(&rejections, &log, &rows, &usage_path).await;

    for value in [valid_key, invalid_key, valid_hash.as_str()] {
        assert!(!log.contains(value), "日志不得含 `{value}`");
    }
    let usage_ids = usage_request_ids(&usage_path).await;
    assert_eq!(
        usage_ids,
        vec![valid_rid],
        "仅有效密钥请求产生一条用量，无效密钥零用量"
    );
    drop(upstream);
}

/// 可选列在启动时探测一次：启动后新增的可选列重启前不识别，重启后生效（设计 §二口径）。
#[tokio::test]
async fn ac2_optional_column_added_after_startup_is_recognized_only_after_restart() {
    let root = TempDir::new("aigateway-283-optional-restart");
    let keys_path = root.file("keys.db");
    let key = "agw-283-optional-restart-0001";
    write_db(
        &keys_path,
        &build_tables(None, Some(("virtual_keys", "expires_at")), false),
        SEED_USER_ORG,
        &[key_user_org("k-restart", key)],
        false,
    )
    .await;

    let (upstream, base) = mock_upstream().await;
    mount_ok_upstream(&upstream).await;
    let gw = spawn_keys_gateway(&keys_path, None, &base).await;
    assert_healthz_ok(&gw).await;
    let first = send(Entry::Messages, key, &gw.base).await;
    assert_eq!(
        first.status, 200,
        "新增可选列前有效密钥应放行: {}",
        first.body
    );
    assert_eq!(upstream_count(&upstream).await, 1);

    // 运行期给库补上 expires_at 并写入已到期时间（由 SQLite 相对当前时刻生成，不写绝对日期）。
    let pool = open_rw(&keys_path).await;
    sqlx::query("ALTER TABLE virtual_keys ADD COLUMN expires_at TEXT")
        .execute(&pool)
        .await
        .expect("add optional column after startup");
    let expired_at =
        sqlx::query_scalar::<_, String>("SELECT strftime('%Y-%m-%dT%H:%M:%SZ','now','-1 day')")
            .fetch_one(&pool)
            .await
            .expect("relative expired timestamp");
    sqlx::query("UPDATE virtual_keys SET expires_at = ?1 WHERE id = 'k-restart'")
        .bind(&expired_at)
        .execute(&pool)
        .await
        .expect("set expired timestamp");
    pool.close().await;

    let same_process = send(Entry::Messages, key, &gw.base).await;
    assert_eq!(
        same_process.status, 200,
        "启动后新增的可选列重启前不应被识别（启动时探测一次）: {}",
        same_process.body
    );
    assert_eq!(
        upstream_count(&upstream).await,
        2,
        "重启前请求仍按旧口径到达上游"
    );
    let log_first = read_log_then_stop(gw).await;
    assert!(!log_first.contains(key), "日志不得含密钥明文");

    // 重启后识别 expires_at，按已到期拒绝并记录 key_expired。
    let gw2 = spawn_keys_gateway(&keys_path, None, &base).await;
    assert_healthz_ok(&gw2).await;
    let restarted = send(Entry::Messages, key, &gw2.base).await;
    assert_json_401(&restarted, Entry::Messages, "重启后识别新增可选列");
    let rid = restarted.request_id.expect("401 应带 x-request-id");
    let log_second = read_log_then_stop(gw2).await;
    let identity = json_events(&log_second, "identity rejected");
    assert!(
        identity.iter().any(|event| {
            event.pointer("/fields/request_id").and_then(Value::as_str) == Some(rid.as_str())
                && event.pointer("/fields/reason").and_then(Value::as_str) == Some("key_expired")
        }),
        "重启后新增可选列应生效并记录 key_expired: {log_second}"
    );
    assert_eq!(
        upstream_count(&upstream).await,
        2,
        "已到期密钥不得新增上游请求"
    );
    assert!(!log_second.contains(key), "日志不得含密钥明文");
    drop(upstream);
}

#[tokio::test]
async fn ac2_empty_db_starts_and_rejects_any_key_across_entries() {
    let root = TempDir::new("aigateway-283-empty");
    let keys_path = root.file("empty.db");
    let usage_path = root.file("usage.db");
    let arbitrary_key = "agw-283-empty-db-any-key-0001";
    write_db(&keys_path, &build_tables(None, None, false), "", &[], false).await;
    let arbitrary_hash = key_hash(arbitrary_key);

    let (upstream, base) = mock_upstream().await;
    mount_ok_upstream(&upstream).await;
    let gw = spawn_keys_gateway(&keys_path, Some(&usage_path), &base).await;
    assert_healthz_ok(&gw).await;

    let mut rejections = Vec::new();
    for entry in Entry::ALL {
        let reply = send(entry, arbitrary_key, &gw.base).await;
        assert_json_401(&reply, entry, "空库任意密钥");
        let rid = reply.request_id.expect("401 应带 x-request-id");
        assert!(!rid.is_empty(), "{entry:?} 401 必须带 x-request-id");
        assert!(
            !rejections
                .iter()
                .any(|rejection: &Rejection| rejection.request_id == rid),
            "{entry:?} 每次请求应有独立 x-request-id"
        );
        for value in ["unknown_key", arbitrary_key, "sqlite"] {
            assert!(
                !reply.body.contains(value),
                "{entry:?} 401 响应不得泄露 `{value}`: {}",
                reply.body
            );
        }
        rejections.push(Rejection {
            request_id: rid,
            entry,
            reason: "unknown_key",
            expected_key_prefix: masked_prefix(arbitrary_key),
        });
    }
    assert_eq!(
        upstream_count(&upstream).await,
        0,
        "空库任意密钥不得触达上游"
    );

    let rows = wait_rejected_rows(&usage_path, rejections.len()).await;
    let log = read_log_then_stop(gw).await;
    verify_trace(&rejections, &log, &rows, &usage_path).await;
    assert!(!log.contains(arbitrary_key), "日志不得含密钥明文");
    assert!(!log.contains(&arbitrary_hash), "日志不得含密钥哈希");
    assert_eq!(
        usage_count(&usage_path).await,
        0,
        "空库被拒请求不得产生用量"
    );
    assert!(
        usage_facts(&log).is_empty(),
        "空库被拒请求不得产生 usage_fact 日志"
    );
    drop(upstream);
}

// ─── AC-3：启动失败在服务前且不回退；运行期库失效仍失败关闭 ────────────────────

#[tokio::test]
async fn ac3_startup_failures_exit_before_listening_and_do_not_fall_back_to_static_token() {
    let root = TempDir::new("aigateway-283-ac3-startup");
    let missing_table_db = root.file("missing-agents.db");
    write_db(
        &missing_table_db,
        &build_tables(Some("agents"), None, false),
        "",
        &[],
        false,
    )
    .await;
    let garbage_path = root.file("garbage-ac3.db");
    let garbage_sentinel = "agw283-ac3-not-a-sqlite-sentinel";
    std::fs::write(&garbage_path, garbage_sentinel).expect("write garbage fixture");
    let missing_path = root.file("absent-dir-ac3").join("keys.db");

    let garbage_text = garbage_path.to_string_lossy().into_owned();
    let missing_table_text = missing_table_db.to_string_lossy().into_owned();
    let missing_path_text = missing_path.to_string_lossy().into_owned();

    let missing_table_phrase_text = missing_table_phrase("agents");
    let cases: Vec<(&str, Vec<&str>, Vec<String>)> = vec![
        (
            missing_path_text.as_str(),
            vec!["GATEWAY_KEYS_SQLITE_PATH", OPEN_CATEGORY],
            vec![missing_path_text.clone()],
        ),
        (
            garbage_text.as_str(),
            vec!["GATEWAY_KEYS_SQLITE_PATH", UNREADABLE_CATEGORY],
            vec![garbage_text.clone(), garbage_sentinel.to_string()],
        ),
        (
            missing_table_text.as_str(),
            vec![
                "GATEWAY_KEYS_SQLITE_PATH",
                missing_table_phrase_text.as_str(),
            ],
            vec![missing_table_text.clone()],
        ),
    ];

    for (path_text, expected, forbidden) in cases {
        let forbidden_refs: Vec<&str> = forbidden.iter().map(String::as_str).collect();
        let outcome = assert_refused(
            &[
                ("GATEWAY_KEYS_STORE", "sqlite"),
                ("GATEWAY_KEYS_SQLITE_PATH", path_text),
            ],
            &expected,
            &forbidden_refs,
        );
        // startup 摘录允许出现但不是开始服务记录；无 listening、端口从未可连接。
        assert_startup_excerpt_logged(&outcome, &forbidden_refs);
        assert!(
            !outcome.stderr.contains("listening") && !outcome.stdout.contains("\"listening\""),
            "启动失败输出不得出现 listening：stderr={} stdout={}",
            outcome.stderr,
            outcome.stdout
        );
        // 不回退：静态令牌模式下网关会监听端口并接受 GATEWAY_TOKEN；此处端口从未可连接。
        let base = format!("http://{}", outcome.listen_addr);
        assert_healthz_unreachable(&base).await;
    }
}

#[tokio::test]
async fn ac3_config_boundary_refuses_before_listening() {
    let root = TempDir::new("aigateway-283-config");
    let path_text = root.file("absent.db").to_string_lossy().into_owned();
    let path_ref = path_text.as_str();

    // 未实现的存储类型：明确失败，不静默回退静态令牌。
    assert_refused(
        &[
            ("GATEWAY_KEYS_STORE", "redis"),
            ("GATEWAY_KEYS_SQLITE_PATH", path_ref),
        ],
        &["GATEWAY_KEYS_STORE", "not implemented"],
        &[path_ref],
    );

    // 非法存储类型：不回显非法取值。
    let outcome = assert_refused(
        &[
            ("GATEWAY_KEYS_STORE", "mysql"),
            ("GATEWAY_KEYS_SQLITE_PATH", path_ref),
        ],
        &["GATEWAY_KEYS_STORE", "must be one of"],
        &[path_ref, "mysql"],
    );
    assert!(
        !outcome.stderr.contains("mysql"),
        "非法存储类型不得回显输入值: {}",
        outcome.stderr
    );

    // sqlite 缺路径、空白路径：配置边界，现状不变（配置形状归 #286）。
    assert_refused(
        &[("GATEWAY_KEYS_STORE", "sqlite")],
        &["GATEWAY_KEYS_SQLITE_PATH", "required"],
        &[path_ref],
    );
    assert_refused(
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", "   "),
        ],
        &["GATEWAY_KEYS_SQLITE_PATH", "non-empty"],
        &[path_ref],
    );
    // 合法配置形状进入启动流程：此样本库不存在，按打不开在监听前拒绝。
    let outcome = assert_refused(
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", path_ref),
        ],
        &["GATEWAY_KEYS_SQLITE_PATH", OPEN_CATEGORY],
        &[path_ref],
    );
    assert_startup_excerpt_logged(&outcome, &[path_ref]);
}

/// 运行期库失效方式：覆写库文件内容或截断为 0 字节（不以纯删除路径作为唯一失效判定）。
#[derive(Clone, Copy)]
enum Corruption {
    Overwrite,
    Truncate,
}

impl Corruption {
    fn label(self) -> &'static str {
        match self {
            Corruption::Overwrite => "overwrite",
            Corruption::Truncate => "truncate",
        }
    }

    /// 施加失效并返回此刻库文件的期望字节内容。
    fn apply(self, path: &Path) -> Vec<u8> {
        match self {
            Corruption::Overwrite => {
                std::fs::write(path, CORRUPT_SENTINEL).expect("overwrite keys store");
                CORRUPT_SENTINEL.to_vec()
            }
            Corruption::Truncate => {
                let file = std::fs::OpenOptions::new()
                    .write(true)
                    .open(path)
                    .expect("open keys store for truncate");
                file.set_len(0).expect("truncate keys store");
                file.sync_all().expect("sync truncated keys store");
                Vec::new()
            }
        }
    }

    fn sentinel_text(self) -> Option<&'static str> {
        match self {
            Corruption::Overwrite => {
                Some(std::str::from_utf8(CORRUPT_SENTINEL).expect("sentinel utf8"))
            }
            Corruption::Truncate => None,
        }
    }
}

async fn run_runtime_store_failure(corruption: Corruption) {
    let root = TempDir::new(&format!("aigateway-283-runtime-{}", corruption.label()));
    let keys_path = root.file("keys.db");
    let usage_path = root.file("usage.db");
    let valid_key = "agw-283-runtime-valid-0001";
    let invalid_key = "agw-283-runtime-invalid-0002";
    write_db(
        &keys_path,
        &build_tables(None, None, false),
        SEED_USER_ORG,
        &[key_user_org("k-valid", valid_key)],
        false,
    )
    .await;
    let valid_hash = key_hash(valid_key);
    let invalid_hash = key_hash(invalid_key);

    let (upstream, base) = mock_upstream().await;
    mount_ok_upstream(&upstream).await;
    let gw = spawn_keys_gateway(&keys_path, Some(&usage_path), &base).await;
    assert_healthz_ok(&gw).await;

    // 合法控制请求：有效密钥经 Messages 到达上游并产生一条用量。
    let control = send(Entry::Messages, valid_key, &gw.base).await;
    assert_eq!(
        control.status, 200,
        "合法库对照请求应到达上游: {}",
        control.body
    );
    let control_rid = control.request_id.expect("成功响应应带 x-request-id");
    assert_eq!(
        upstream_count(&upstream).await,
        1,
        "对照请求应恰好触达上游一次"
    );
    wait_usage_has(&usage_path, &control_rid).await;

    // 篡改前同一入口的未知密钥 401 作为响应体逐字一致对照（不区分原因）。
    let mut rejections = Vec::new();
    let mut reference_bodies: HashMap<Entry, String> = HashMap::new();
    for entry in Entry::ALL {
        let reply = send(entry, invalid_key, &gw.base).await;
        assert_json_401(&reply, entry, "未知密钥对照");
        let rid = reply.request_id.expect("401 应带 x-request-id");
        assert!(!rid.is_empty(), "{entry:?} 401 必须带 x-request-id");
        reference_bodies.insert(entry, reply.body);
        rejections.push(Rejection {
            request_id: rid,
            entry,
            reason: "unknown_key",
            expected_key_prefix: masked_prefix(invalid_key),
        });
    }
    assert_eq!(
        upstream_count(&upstream).await,
        1,
        "认证失败不得新增上游请求"
    );

    // 运行期使库失效：覆写或截断库文件内容，使下一次读取查询失败。
    let expected_bytes = corruption.apply(&keys_path);
    assert_eq!(
        std::fs::read(&keys_path).expect("read corrupted store"),
        expected_bytes,
        "运行期失效样本应已写入库文件"
    );

    let mut response_forbidden: Vec<String> = vec![
        "store_unavailable".to_string(),
        keys_path.to_string_lossy().into_owned(),
        valid_key.to_string(),
        invalid_key.to_string(),
        valid_hash.clone(),
        invalid_hash.clone(),
        "no such table".to_string(),
        "database disk image".to_string(),
        "disk I/O".to_string(),
        "file is not a database".to_string(),
        "sqlite".to_string(),
        "malformed".to_string(),
    ];
    if let Some(sentinel) = corruption.sentinel_text() {
        response_forbidden.push(sentinel.to_string());
    }
    let mut log_forbidden: Vec<String> = vec![
        keys_path.to_string_lossy().into_owned(),
        valid_key.to_string(),
        invalid_key.to_string(),
        valid_hash.clone(),
        invalid_hash.clone(),
        "no such table".to_string(),
        "database disk image".to_string(),
        "disk I/O".to_string(),
        "file is not a database".to_string(),
    ];
    if let Some(sentinel) = corruption.sentinel_text() {
        log_forbidden.push(sentinel.to_string());
    }

    // 四个数据面入口（模型列表含两种协议头）：统一 401、同入口响应体逐字一致、零上游、无泄露。
    let mut runtime_ids = Vec::new();
    for entry in Entry::ALL {
        let reply = send(entry, valid_key, &gw.base).await;
        assert_json_401(&reply, entry, "运行期存储失效");
        assert_eq!(
            reply.body, reference_bodies[&entry],
            "{entry:?} 运行期存储失效响应体应与同入口未知密钥 401 逐字一致（不区分原因）"
        );
        let rid = reply.request_id.expect("401 应带 x-request-id");
        assert!(!rid.is_empty(), "{entry:?} 401 必须带 x-request-id");
        assert!(
            !runtime_ids.contains(&rid),
            "{entry:?} 每次请求应有独立 x-request-id"
        );
        for value in &response_forbidden {
            assert!(
                !reply.body.contains(value),
                "{entry:?} 401 响应不得泄露 `{value}`: {}",
                reply.body
            );
        }
        assert_eq!(
            upstream_count(&upstream).await,
            1,
            "{entry:?} 运行期存储失效不得新增上游请求"
        );
        runtime_ids.push(rid.clone());
        rejections.push(Rejection {
            request_id: rid,
            entry,
            reason: "store_unavailable",
            expected_key_prefix: masked_prefix(valid_key),
        });
    }

    // 不自动重连/自愈/修复/迁移：后续请求仍失败关闭，库文件保持失效样本原样。
    let retry = send(Entry::Messages, valid_key, &gw.base).await;
    assert_json_401(&retry, Entry::Messages, "运行期存储失效重试");
    assert_eq!(
        retry.body,
        reference_bodies[&Entry::Messages],
        "重试响应体仍应与同入口未知密钥 401 逐字一致"
    );
    let retry_rid = retry.request_id.expect("401 应带 x-request-id");
    rejections.push(Rejection {
        request_id: retry_rid,
        entry: Entry::Messages,
        reason: "store_unavailable",
        expected_key_prefix: masked_prefix(valid_key),
    });
    assert_eq!(
        upstream_count(&upstream).await,
        1,
        "存储失效重试仍不得触达上游"
    );
    assert_eq!(
        std::fs::read(&keys_path).expect("reread corrupted store"),
        expected_bytes,
        "网关不得自动修复、迁移或重建库文件"
    );

    // /healthz 恒 200 ok，不读身份库，运行期库失效时仍返回 200。
    assert_healthz_ok(&gw).await;

    let rows = wait_rejected_rows(&usage_path, rejections.len()).await;
    let log = read_log_then_stop(gw).await;
    verify_trace(&rejections, &log, &rows, &usage_path).await;

    for value in &log_forbidden {
        assert!(!log.contains(value), "运行日志不得泄露 `{value}`");
    }
    // 只有合法对照请求产生一条用量；所有被拒请求（未知密钥与存储失效）都零用量。
    let usage_ids = usage_request_ids(&usage_path).await;
    assert_eq!(
        usage_ids,
        vec![control_rid],
        "仅合法对照请求产生一条用量；被拒请求零用量"
    );
    // 拒绝记录/日志/响应均不含底层库错误细节；运维用请求编号 + store_unavailable 识别。
    for entry in Entry::ALL {
        let expected_envelope = entry.expected_401_body();
        assert!(
            !expected_envelope.contains("store_unavailable")
                && !expected_envelope.contains("sqlite"),
            "{entry:?} 固定信封不含内部原因或存储细节"
        );
    }
    drop(upstream);
}

#[tokio::test]
async fn ac3_runtime_overwritten_store_fails_closed_across_entries() {
    run_runtime_store_failure(Corruption::Overwrite).await;
}

#[tokio::test]
async fn ac3_runtime_truncated_store_fails_closed_across_entries() {
    run_runtime_store_failure(Corruption::Truncate).await;
}
