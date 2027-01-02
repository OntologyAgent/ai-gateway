//! 议题 #285 换存储只换适配器：启动失败契约、未实现存储接缝、`/admin/schema` 逐字段不变与源码边界门禁。
//!
//! 设计：`docs/design/285-换存储只换适配器.md`（C-2 启动失败归类与文案沿用 #309 定稿）。
//! 测试方案：`docs/test/285-换存储只换适配器.md`。
//!
//! 覆盖：
//! - AC-1（启动失败契约）：SQLite 样本三类（打不开 / 读不出来 / 结构不对）启动退出码 2、不监听、
//!   stderr 逐字等于 #309 定稿文案（A1/A2/A3，缺表点表名、缺列点 `表.列`），不含库路径、连接串、
//!   凭据、底层驱动原文；未实现存储 `redis` 文案与退出码不变；合法库 / 缺可选列旧库 / 表齐空库正常启动。
//! - AC-1（边界检索）：入口 `main.rs`、`app.rs`、`admin.rs` 生产代码不引用身份 SQLite 适配器、
//!   结构类型、表名或 `KeysStoreConfig`；SQLite 专属符号只留在适配器（含共享结构探测助手之外的
//!   身份模块不得引用）；启动失败文案只在适配器与装配接缝产出、入口只原样输出。
//! - AC-2（测试替身隔离与真实装配证明）：契约套件在测试编译内、经真实装配函数与同一 `serve`
//!   路由注入（静态检查 `store_adapter_contract_285_tests.rs`，见同文件声明）；生产编译与配置形状
//!   不含替身符号、不新增 feature。
//! - AC-4（对外口径不变）：`/admin/schema` 的 `keys` 报告逐字段等于基线期望（全可选列 / 旧库 /
//!   部分可选列 + 启动后加列 / 启动后库文件移走 / 启动后缺必需列 / 未配置），`registry` 字段集与
//!   省略条件不变，管理令牌守卫不变；合法 / 旧库 / 空库启动与鉴权口径不变。
//!
//! 夹具只用明显测试哨兵（`agw-285-*`），不读本机库或口令；临时目录与库文件在 `Drop` 自清；
//! 不写绝对日期；端口由 `common` 动态分配，不写死。
//!
//! 与 #284 门禁的分工：语义层生产代码的驱动/表/列/行类型扫描归
//! `gateway/tests/identity_store_boundary_284.rs`（AC-1）；本文件只补入口/状态/管理面与启动装配
//! 的 SQLite 类型依赖、SQLite 专属符号收敛与启动文案归属，不重复扫描语义层。

mod common;

use std::collections::BTreeSet;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use common::{
    build_registry_db, gateway_bin, mock_upstream, random_token, read_log, spawn_gateway,
    RegistrySeed, TestGateway,
};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::SqlitePool;
use wiremock::matchers::method;
use wiremock::{Mock, ResponseTemplate};

// ─── 启动失败文案（#309 设计定稿 A1/A2/A3）────────────────────────────────────

const A1_OPEN: &str = "GATEWAY_KEYS_SQLITE_PATH cannot be opened as a read-only SQLite database";
const A2_UNREADABLE: &str = "GATEWAY_KEYS_SQLITE_PATH cannot be read by a read-only connection (the database may be locked, corrupted or truncated, may not be a valid SQLite database, or a read failed with an I/O or read-only error; for a WAL database this also happens when the -wal/-shm files are absent and the directory is not writable)";
const A3_TABLE_PREFIX: &str = "GATEWAY_KEYS_SQLITE_PATH is missing a required table `";
const A3_COLUMN_PREFIX: &str = "GATEWAY_KEYS_SQLITE_PATH is missing a required column `";
const REDIS_NOT_IMPLEMENTED: &str = "GATEWAY_KEYS_STORE=redis is not implemented in this version";

/// 底层驱动错误原文与结构化提示：启动失败文案不得回显这些字样。
const DRIVER_ERROR_FRAGMENTS: [&str; 8] = [
    "no such table",
    "no such column",
    "database is locked",
    "disk image is malformed",
    "file is not a database",
    "unable to open database file",
    "malformed",
    "cannot open",
];

const ANTHROPIC_OK: &str = r#"{"id":"msg_285","type":"message","role":"assistant","model":"claude-x","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":10,"output_tokens":7}}"#;
const AUTH_ANTHROPIC_BODY: &str =
    r#"{"type":"error","error":{"type":"authentication_error","message":"invalid gateway token"}}"#;

// ─── 身份库夹具（结构与 `store_sqlite` 静态必需清单一致）──────────────────────

const REQUIRED_TABLES: [(&str, &[&str]); 8] = [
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

/// 8 张必需表各挑一列非主键必需列做缺列样本；其余必需列由适配器静态必需清单覆盖。
const REQUIRED_TABLE_SAMPLE_COLUMN: [(&str, &str); 8] = [
    ("virtual_keys", "agent_id"),
    ("organizations", "kind"),
    ("users", "status"),
    ("organization_memberships", "enabled"),
    ("teams", "organization_id"),
    ("team_memberships", "enabled"),
    ("projects", "team_id"),
    ("agents", "kill_switch"),
];

fn ddl_full() -> Vec<&'static str> {
    vec![
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, expires_at TEXT, allowed_models TEXT, blocked INTEGER NOT NULL DEFAULT 0, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, models TEXT)",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, enabled INTEGER NOT NULL, models TEXT)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, enabled INTEGER NOT NULL, models TEXT)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
    ]
}

/// 缺全部可选列的旧库：仍须正常启动并处理请求。
fn ddl_legacy() -> Vec<&'static str> {
    vec![
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
    ]
}

const VALID_SEED: &str = "
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o1','t1','internal',1);
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u1','t1',1,'active');
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u1','o1',1);
";

struct TempDir {
    path: PathBuf,
}

impl TempDir {
    fn new(prefix: &str) -> Self {
        let path = std::env::temp_dir().join(format!("{prefix}-{}", uuid::Uuid::new_v4().simple()));
        fs::create_dir_all(&path).expect("create temp dir");
        Self { path }
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.path);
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

async fn write_db(path: &Path, ddl: &[&str], seed: &str) {
    let pool = open_rw(path).await;
    for statement in ddl {
        sqlx::query(sqlx::AssertSqlSafe(*statement))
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
    pool.close().await;
}

async fn exec_sql(path: &Path, sql: &str) {
    let pool = open_rw(path).await;
    sqlx::query(sqlx::AssertSqlSafe(sql))
        .execute(&pool)
        .await
        .expect("exec fixture sql");
    pool.close().await;
}

async fn insert_key(path: &Path, id: &str, plaintext: &str) {
    let pool = open_rw(path).await;
    sqlx::query(
        "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id) VALUES (?1,'t1',?2,1,'u1','o1')",
    )
    .bind(id)
    .bind(key_hash(plaintext))
    .execute(&pool)
    .await
    .expect("insert fixture key");
    pool.close().await;
}

// ─── 启动失败样本 ────────────────────────────────────────────────────────────

struct StartupResult {
    exit_code: Option<i32>,
    stdout: String,
    stderr: String,
}

fn startup_base_env() -> Vec<(String, String)> {
    vec![
        ("GATEWAY_LISTEN_ADDR".into(), "127.0.0.1:0".into()),
        (
            "GATEWAY_UPSTREAM_BASE_URL".into(),
            "http://127.0.0.1:9".into(),
        ),
        ("GATEWAY_UPSTREAM_ALLOW_HTTP".into(), "1".into()),
        ("GATEWAY_TOKEN".into(), "agw-285-client-placeholder".into()),
        (
            "DEEPSEEK_API_KEY".into(),
            "agw-285-upstream-placeholder".into(),
        ),
    ]
}

fn run_gateway_until_exit(extra: &[(&str, &str)]) -> StartupResult {
    let mut env = startup_base_env();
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
    loop {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    panic!(
                        "网关 10s 内未退出（本应拒绝启动）；extra 标签={}",
                        redact(extra)
                    );
                }
                std::thread::sleep(Duration::from_millis(20));
            }
            Err(error) => panic!("try_wait 失败: {error}"),
        }
    }
    let output = child.wait_with_output().expect("collect gateway output");
    StartupResult {
        exit_code: output.status.code(),
        stdout: String::from_utf8_lossy(&output.stdout).into_owned(),
        stderr: String::from_utf8_lossy(&output.stderr).into_owned(),
    }
}

/// 失败信息只写变量名，不打印路径值。
fn redact(extra: &[(&str, &str)]) -> String {
    extra
        .iter()
        .map(|(key, _)| *key)
        .collect::<Vec<_>>()
        .join(",")
}

/// 启动拒绝断言：退出码 2、标准错误逐字等于适配器产出的安全文案、不监听、不含禁用片段。
fn assert_startup_refused(extra: &[(&str, &str)], expected_stderr: &str, forbidden: &[&str]) {
    let result = run_gateway_until_exit(extra);
    assert_eq!(
        result.exit_code,
        Some(2),
        "启动失败必须退出码 2（样本：{}）",
        redact(extra)
    );
    assert_eq!(
        result.stderr.trim_end(),
        expected_stderr,
        "入口只原样输出适配器安全文案、不拼接改写（样本：{}）",
        redact(extra)
    );
    for value in forbidden {
        assert!(
            !result.stderr.contains(value),
            "标准错误不得含禁用片段（样本：{}，片段长度 {}）",
            redact(extra),
            value.len()
        );
        assert!(
            !result.stdout.contains(value),
            "标准输出不得含禁用片段（样本：{}，片段长度 {}）",
            redact(extra),
            value.len()
        );
    }
    assert!(
        !result.stderr.contains("listening") && !result.stdout.contains("\"listening\""),
        "启动失败不得进入监听（样本：{}）",
        redact(extra)
    );
    for fragment in DRIVER_ERROR_FRAGMENTS {
        assert!(
            !result.stderr.contains(fragment),
            "标准错误不得回显底层错误原文 `{fragment}`（样本：{}）",
            redact(extra)
        );
    }
}

// ─── 启动、未实现存储与配置边界 ──────────────────────────────────────────────

/// AC-1 启动失败契约：三类样本按 #309 定稿文案逐字输出；退出码 2、不监听、无路径/凭据/底层原文。
#[tokio::test]
async fn ac1_sqlite_startup_failure_three_classes_match_309_wording_without_leak() {
    let root = TempDir::new("aigateway-adapter285-startup");

    // 打不开：路径不存在、路径是目录 → A1。
    let missing_marker = format!("agw285-missing-{}", uuid::Uuid::new_v4().simple());
    let missing_path = root.path.join(&missing_marker).join("keys.db");
    let missing_text = missing_path.to_string_lossy().into_owned();
    assert_startup_refused(
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", missing_text.as_str()),
        ],
        A1_OPEN,
        &[missing_text.as_str(), missing_marker.as_str()],
    );

    let dir_marker = format!("agw285-dir-{}", uuid::Uuid::new_v4().simple());
    let dir_path = root.path.join(&dir_marker);
    fs::create_dir_all(&dir_path).expect("create dir fixture");
    let dir_text = dir_path.to_string_lossy().into_owned();
    assert_startup_refused(
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", dir_text.as_str()),
        ],
        A1_OPEN,
        &[dir_text.as_str(), dir_marker.as_str()],
    );

    // 读不出来：非有效 SQLite 文件 → A2（不含缺表/缺列字样）。
    let garbage_path = root.path.join("not-a-db-285.db");
    let garbage_sentinel = "agw-285-not-a-sqlite-database-sentinel";
    fs::write(&garbage_path, garbage_sentinel).expect("write garbage db");
    let garbage_text = garbage_path.to_string_lossy().into_owned();
    assert_startup_refused(
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", garbage_text.as_str()),
        ],
        A2_UNREADABLE,
        &[garbage_text.as_str(), garbage_sentinel],
    );
    for word in ["missing", "required table", "required column"] {
        assert!(
            !A2_UNREADABLE.contains(word),
            "A2 文案不得出现缺表/缺列字样 `{word}`"
        );
    }

    // 结构不对：0 字节文件按 SQLite 语义是空库，缺 `virtual_keys` 表 → A3 缺表。
    let zero_path = root.path.join("zero-bytes-285.db");
    fs::write(&zero_path, b"").expect("write zero byte db");
    let zero_text = zero_path.to_string_lossy().into_owned();
    let expected_zero = format!("{A3_TABLE_PREFIX}virtual_keys`");
    assert_startup_refused(
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", zero_text.as_str()),
        ],
        &expected_zero,
        &[zero_text.as_str()],
    );

    // 8 张必需表逐表缺失 → A3 缺表点名表名；每表一个代表必需列缺失 → A3 缺列点名 `表.列`。
    let base_db = root.path.join("base.db");
    write_db(&base_db, &ddl_full(), VALID_SEED).await;

    for (table, _) in REQUIRED_TABLES {
        let copy = root.path.join(format!("missing-table-{table}.db"));
        fs::copy(&base_db, &copy).expect("copy base db");
        exec_sql(&copy, &format!("DROP TABLE {table}")).await;
        let path_text = copy.to_string_lossy().into_owned();
        let expected = format!("{A3_TABLE_PREFIX}{table}`");
        assert_startup_refused(
            &[
                ("GATEWAY_KEYS_STORE", "sqlite"),
                ("GATEWAY_KEYS_SQLITE_PATH", path_text.as_str()),
            ],
            &expected,
            &[path_text.as_str(), A1_OPEN, A2_UNREADABLE],
        );
    }

    for (table, column) in REQUIRED_TABLE_SAMPLE_COLUMN {
        let copy = root
            .path
            .join(format!("missing-column-{table}-{column}.db"));
        fs::copy(&base_db, &copy).expect("copy base db");
        exec_sql(&copy, &format!("ALTER TABLE {table} DROP COLUMN {column}")).await;
        let path_text = copy.to_string_lossy().into_owned();
        let expected = format!("{A3_COLUMN_PREFIX}{table}.{column}`");
        assert_startup_refused(
            &[
                ("GATEWAY_KEYS_STORE", "sqlite"),
                ("GATEWAY_KEYS_SQLITE_PATH", path_text.as_str()),
            ],
            &expected,
            &[path_text.as_str(), A1_OPEN, A2_UNREADABLE],
        );
    }
}

/// AC-1 / AC-4：未实现存储 `redis` 接缝文案与退出码不变；配置边界文案不变。
#[tokio::test]
async fn ac1_redis_seam_and_config_shape_unchanged() {
    let root = TempDir::new("aigateway-adapter285-redis");
    let marker = format!("agw285-redis-path-{}", uuid::Uuid::new_v4().simple());
    let path_text = root
        .path
        .join(&marker)
        .join("keys.db")
        .to_string_lossy()
        .into_owned();

    assert_startup_refused(
        &[
            ("GATEWAY_KEYS_STORE", "redis"),
            ("GATEWAY_KEYS_SQLITE_PATH", path_text.as_str()),
        ],
        REDIS_NOT_IMPLEMENTED,
        &[path_text.as_str(), marker.as_str()],
    );

    for bad in ["mysql", "SQLITE", ""] {
        let result = run_gateway_until_exit(&[
            ("GATEWAY_KEYS_STORE", bad),
            ("GATEWAY_KEYS_SQLITE_PATH", path_text.as_str()),
        ]);
        assert_eq!(result.exit_code, Some(2), "非法存储类型应退出码 2");
        assert_eq!(
            result.stderr.trim_end(),
            "GATEWAY_KEYS_STORE must be one of: sqlite, redis"
        );
        if !bad.is_empty() {
            assert!(!result.stderr.contains(bad), "非法存储类型不得回显输入值");
        }
        assert!(!result.stderr.contains("listening"));
    }

    assert_startup_refused(
        &[("GATEWAY_KEYS_STORE", "sqlite")],
        "GATEWAY_KEYS_SQLITE_PATH is required but not set",
        &[path_text.as_str(), marker.as_str()],
    );
    assert_startup_refused(
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", "   "),
        ],
        "GATEWAY_KEYS_SQLITE_PATH is required to be a non-empty value",
        &[path_text.as_str(), marker.as_str()],
    );
}

// ─── 合法库 / 旧库 / 空库行为守卫 ─────────────────────────────────────────────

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

async fn spawn_keys_gateway(db: &Path) -> (wiremock::MockServer, TestGateway) {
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

async fn healthz(gw: &TestGateway) -> u16 {
    reqwest::Client::builder()
        .no_proxy()
        .build()
        .expect("build client")
        .get(format!("{}/healthz", gw.base))
        .send()
        .await
        .expect("GET /healthz")
        .status()
        .as_u16()
}

/// AC-4：合法库、缺可选列旧库、表齐空库启动与鉴权口径不变（历史守卫）。
#[tokio::test]
async fn ac4_valid_legacy_and_empty_keys_store_still_start_and_serve() {
    let root = TempDir::new("aigateway-adapter285-serve");
    let valid_key = "agw-285-valid-key-0001";
    let legacy_key = "agw-285-legacy-key-0001";
    let empty_key = "agw-285-empty-key-0001";

    // 合法库：健康、有效密钥到达上游一次、日志无明文。
    let full_db = root.path.join("full.db");
    write_db(&full_db, &ddl_full(), VALID_SEED).await;
    insert_key(&full_db, "k-full", valid_key).await;
    let (upstream, gw) = spawn_keys_gateway(&full_db).await;
    assert_eq!(healthz(&gw).await, 200, "合法库启动后 /healthz 应 200");
    let (status, body) = post_messages(&gw, valid_key).await;
    assert_eq!(status, 200, "合法库健康密钥应到达上游: {body}");
    assert_eq!(
        upstream.received_requests().await.expect("recorded").len(),
        1
    );
    let log = read_log(&gw).await;
    assert!(!log.contains(valid_key), "日志不得含密钥明文");
    assert!(!log.contains(&key_hash(valid_key)), "日志不得含密钥哈希");
    drop(gw);
    drop(upstream);

    // 缺可选列的旧库：不拒启；健康密钥到达上游一次。
    let legacy_db = root.path.join("legacy.db");
    write_db(&legacy_db, &ddl_legacy(), VALID_SEED).await;
    insert_key(&legacy_db, "k-legacy", legacy_key).await;
    let (upstream, gw) = spawn_keys_gateway(&legacy_db).await;
    assert_eq!(healthz(&gw).await, 200, "旧库应可启动");
    let (status, body) = post_messages(&gw, legacy_key).await;
    assert_eq!(status, 200, "旧库健康密钥应到达上游: {body}");
    assert_eq!(
        upstream.received_requests().await.expect("recorded").len(),
        1
    );
    drop(gw);
    drop(upstream);

    // 空库（表齐无数据）：启动成功，任意密钥按 unknown_key 401 且零上游。
    let empty_db = root.path.join("empty.db");
    write_db(&empty_db, &ddl_full(), "").await;
    let (upstream, gw) = spawn_keys_gateway(&empty_db).await;
    assert_eq!(healthz(&gw).await, 200, "表齐空库应可启动");
    let (status, body) = post_messages(&gw, empty_key).await;
    assert_eq!(status, 401, "空库任意密钥应 401: {body}");
    assert_eq!(body, AUTH_ANTHROPIC_BODY);
    assert_eq!(
        upstream.received_requests().await.expect("recorded").len(),
        0
    );
    let log = read_log(&gw).await;
    assert!(log.contains("unknown_key"), "空库密钥应记录 unknown_key");
    assert!(!log.contains(empty_key), "日志不得含密钥明文");
}

// ─── `/admin/schema` 基线等价 ────────────────────────────────────────────────

fn sees(
    project: bool,
    application: bool,
    tool: bool,
    expires_at: bool,
    all_models: bool,
    blocked: bool,
) -> Value {
    json!({
        "default_project_id": project,
        "default_application_id": application,
        "default_tool_id": tool,
        "expires_at": expires_at,
        "allowed_models": all_models,
        "blocked": blocked,
    })
}

fn sees_all(value: bool) -> Value {
    sees(value, value, value, value, value, value)
}

fn required_json() -> Value {
    Value::Array(
        REQUIRED_TABLES
            .iter()
            .map(|(name, columns)| json!({"name": name, "columns": columns}))
            .collect(),
    )
}

fn tables_json(tables: &[(&str, Vec<&str>)]) -> Value {
    Value::Array(
        tables
            .iter()
            .map(|(name, columns)| json!({"name": name, "columns": columns}))
            .collect(),
    )
}

fn expected_missing(tables: &[(&str, Vec<&str>)]) -> Vec<String> {
    let mut out = Vec::new();
    for (table, columns) in REQUIRED_TABLES {
        match tables.iter().find(|(name, _)| *name == table) {
            None => out.push(table.to_string()),
            Some((_, actual)) => {
                for column in columns {
                    if !actual.contains(column) {
                        out.push(format!("{table}.{column}"));
                    }
                }
            }
        }
    }
    out
}

/// 与 `/admin/schema` 的指纹算法一致：按必需清单顺序拼接实际列名后取 SHA-256 前 16 位。
fn expected_fingerprint(tables: &[(&str, Vec<&str>)]) -> String {
    let mut material = String::new();
    for (table, _) in REQUIRED_TABLES {
        if let Some((_, actual)) = tables.iter().find(|(name, _)| *name == table) {
            material.push_str(table);
            material.push('(');
            material.push_str(&actual.join(","));
            material.push_str(")\n");
        }
    }
    let digest = Sha256::digest(material.as_bytes());
    digest[..8]
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect::<String>()
}

fn tables_full() -> Vec<(&'static str, Vec<&'static str>)> {
    vec![
        ("agents", vec!["id", "tenant_id", "enabled", "kill_switch"]),
        (
            "organization_memberships",
            vec!["user_id", "organization_id", "enabled"],
        ),
        (
            "organizations",
            vec!["id", "tenant_id", "kind", "enabled", "models"],
        ),
        (
            "projects",
            vec!["id", "tenant_id", "team_id", "enabled", "models"],
        ),
        ("team_memberships", vec!["team_id", "user_id", "enabled"]),
        (
            "teams",
            vec!["id", "tenant_id", "organization_id", "enabled", "models"],
        ),
        ("users", vec!["id", "tenant_id", "enabled", "status"]),
        (
            "virtual_keys",
            vec![
                "id",
                "tenant_id",
                "key_hash",
                "enabled",
                "default_project_id",
                "default_application_id",
                "default_tool_id",
                "expires_at",
                "allowed_models",
                "blocked",
                "user_id",
                "organization_id",
                "team_id",
                "project_id",
                "agent_id",
                "is_service_account",
            ],
        ),
    ]
}

fn tables_legacy() -> Vec<(&'static str, Vec<&'static str>)> {
    vec![
        ("agents", vec!["id", "tenant_id", "enabled", "kill_switch"]),
        (
            "organization_memberships",
            vec!["user_id", "organization_id", "enabled"],
        ),
        ("organizations", vec!["id", "tenant_id", "kind", "enabled"]),
        ("projects", vec!["id", "tenant_id", "team_id", "enabled"]),
        ("team_memberships", vec!["team_id", "user_id", "enabled"]),
        (
            "teams",
            vec!["id", "tenant_id", "organization_id", "enabled"],
        ),
        ("users", vec!["id", "tenant_id", "enabled", "status"]),
        (
            "virtual_keys",
            vec![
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
    ]
}

/// 基线期望：密钥库结构报告逐字段（字段名、取值与省略条件）。
fn expected_keys_report(
    tables: &[(&str, Vec<&str>)],
    gateway_sees: Option<Value>,
    error: Option<&str>,
) -> Value {
    if let Some(error) = error {
        let mut obj = serde_json::Map::new();
        obj.insert("configured".into(), json!(true));
        obj.insert("error".into(), json!(error));
        obj.insert("compatible".into(), Value::Null);
        obj.insert("user_version".into(), Value::Null);
        obj.insert("fingerprint".into(), Value::Null);
        obj.insert("required".into(), required_json());
        obj.insert("tables".into(), json!([]));
        obj.insert("missing".into(), json!([]));
        obj.insert("migration_version".into(), Value::Null);
        obj.insert("last_migration_at".into(), Value::Null);
        if let Some(sees) = gateway_sees {
            obj.insert("gateway_sees".into(), sees);
        }
        return Value::Object(obj);
    }
    let missing = expected_missing(tables);
    let mut obj = serde_json::Map::new();
    obj.insert("configured".into(), json!(true));
    obj.insert("error".into(), Value::Null);
    obj.insert("compatible".into(), json!(missing.is_empty()));
    obj.insert("user_version".into(), json!(0));
    obj.insert("fingerprint".into(), json!(expected_fingerprint(tables)));
    obj.insert("required".into(), required_json());
    obj.insert("tables".into(), tables_json(tables));
    obj.insert("missing".into(), json!(missing));
    obj.insert("migration_version".into(), Value::Null);
    obj.insert("last_migration_at".into(), Value::Null);
    if let Some(sees) = gateway_sees {
        obj.insert("gateway_sees".into(), sees);
    }
    Value::Object(obj)
}

fn not_configured_report() -> Value {
    json!({
        "configured": false,
        "error": null,
        "compatible": null,
        "user_version": null,
        "fingerprint": null,
        "required": [],
        "tables": [],
        "missing": [],
        "migration_version": null,
        "last_migration_at": null,
    })
}

fn sorted_keys(value: &Value) -> Vec<String> {
    let mut keys: Vec<String> = value
        .as_object()
        .expect("JSON object expected")
        .keys()
        .cloned()
        .collect();
    keys.sort();
    keys
}

fn assert_registry_schema_shape(reg: &Value) {
    assert_eq!(
        sorted_keys(reg),
        vec![
            "compatible",
            "configured",
            "error",
            "fingerprint",
            "last_migration_at",
            "migration_version",
            "missing",
            "required",
            "tables",
            "user_version",
        ],
        "登记库报告字段集与基线一致，且永不出现 gateway_sees"
    );
    assert!(reg.get("gateway_sees").is_none());
}

async fn get_schema(base: &str, token: Option<&str>) -> (u16, Value) {
    let mut req = reqwest::Client::builder()
        .no_proxy()
        .build()
        .expect("build client")
        .get(format!("{base}/admin/schema"));
    if let Some(token) = token {
        req = req.header("authorization", format!("Bearer {token}"));
    }
    let resp = req.send().await.expect("send schema request");
    let status = resp.status().as_u16();
    let body = resp.json().await.expect("schema body is json");
    (status, body)
}

fn assert_top_level_shape(body: &Value) {
    assert_eq!(
        sorted_keys(body),
        vec!["keys", "registry", "write_allowed"],
        "顶层字段集固定为 keys / registry / write_allowed"
    );
}

/// AC-4：`keys` 报告在配置齐全 / 旧库 / 部分可选列 / 启动后加列 / 启动后移走 / 启动后缺列 /
/// 未配置下逐字段与改造前一致；`gateway_sees` 只反映启动时快照，省略条件不变。
#[tokio::test]
async fn ac4_admin_schema_keys_report_matches_baseline_field_by_field() {
    let root = TempDir::new("aigateway-adapter285-schema");

    // 1) 配置齐全（两端都齐）：keys 逐字段等于基线；registry 字段集不变、无 gateway_sees；令牌守卫不变。
    let full_db = root.path.join("full.db");
    write_db(&full_db, &ddl_full(), VALID_SEED).await;
    let registry = build_registry_db(&[RegistrySeed::chat("d1", "m1", 10)]).await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let full_text = full_db.to_string_lossy().into_owned();
    let admin = random_token();
    let (_up, base) = mock_upstream().await;
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", full_text.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;
    let (status, body) = get_schema(&gw.base, Some(&admin)).await;
    assert_eq!(status, 200);
    assert_top_level_shape(&body);
    assert_eq!(
        body["keys"],
        expected_keys_report(&tables_full(), Some(sees_all(true)), None),
        "密钥库报告逐字段与基线一致（全可选列）"
    );
    assert_registry_schema_shape(&body["registry"]);
    assert_eq!(body["registry"]["configured"], true);
    assert_eq!(body["registry"]["compatible"], true);
    assert_eq!(body["registry"]["missing"], json!([]));
    assert_eq!(body["write_allowed"], true);
    let (no_token, _) = get_schema(&gw.base, None).await;
    assert_eq!(no_token, 401, "管理令牌已配置但请求未带令牌应 401");
    let (bad_token, _) = get_schema(&gw.base, Some("agw-285-wrong-admin-token")).await;
    assert_eq!(bad_token, 401, "管理令牌错误应 401");
    drop(gw);

    // 2) 旧库（无任何可选列）+ 未配置登记库：keys 四个 gateway_sees 全 false；registry 未配置口径。
    let legacy_db = root.path.join("legacy.db");
    write_db(&legacy_db, &ddl_legacy(), VALID_SEED).await;
    let legacy_text = legacy_db.to_string_lossy().into_owned();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", legacy_text.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;
    let (status, body) = get_schema(&gw.base, Some(&admin)).await;
    assert_eq!(status, 200);
    assert_top_level_shape(&body);
    assert_eq!(
        body["keys"],
        expected_keys_report(&tables_legacy(), Some(sees_all(false)), None),
        "旧库密钥库报告逐字段与基线一致"
    );
    assert_eq!(body["registry"], not_configured_report());
    assert_eq!(body["write_allowed"], false);
    drop(gw);

    // 3) 部分可选列（仅 expires_at）：启动后加 blocked 列，gateway_sees 仍为启动时快照，tables 现查。
    let partial_db = root.path.join("partial.db");
    write_db(&partial_db, &ddl_legacy(), VALID_SEED).await;
    exec_sql(
        &partial_db,
        "ALTER TABLE virtual_keys ADD COLUMN expires_at TEXT",
    )
    .await;
    let partial_text = partial_db.to_string_lossy().into_owned();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", partial_text.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;
    let (status, body) = get_schema(&gw.base, Some(&admin)).await;
    assert_eq!(status, 200);
    let mut partial_tables = tables_legacy();
    partial_tables
        .iter_mut()
        .find(|(name, _)| *name == "virtual_keys")
        .expect("virtual_keys")
        .1
        .push("expires_at");
    let startup_sees = sees(false, false, false, true, false, false);
    assert_eq!(
        body["keys"],
        expected_keys_report(&partial_tables, Some(startup_sees.clone()), None),
        "部分可选列逐项独立判断"
    );
    exec_sql(
        &partial_db,
        "ALTER TABLE virtual_keys ADD COLUMN blocked INTEGER NOT NULL DEFAULT 0",
    )
    .await;
    let (_, body) = get_schema(&gw.base, Some(&admin)).await;
    let mut grown_tables = partial_tables;
    grown_tables
        .iter_mut()
        .find(|(name, _)| *name == "virtual_keys")
        .expect("virtual_keys")
        .1
        .push("blocked");
    assert_eq!(
        body["keys"],
        expected_keys_report(&grown_tables, Some(startup_sees), None),
        "启动后加列：tables 现查反映，gateway_sees 仍是启动时快照"
    );
    drop(gw);

    // 4) 启动后移走库文件：打不开口径，gateway_sees 仍报启动时快照（基线行为）。
    let gone_db = root.path.join("gone.db");
    write_db(&gone_db, &ddl_full(), VALID_SEED).await;
    let gone_text = gone_db.to_string_lossy().into_owned();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", gone_text.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;
    fs::remove_file(&gone_db).expect("remove keys db after startup");
    let (status, body) = get_schema(&gw.base, Some(&admin)).await;
    assert_eq!(status, 200);
    assert!(!gone_db.exists(), "只读探测不得把库建出来");
    assert_eq!(
        body["keys"],
        expected_keys_report(
            &[],
            Some(sees_all(true)),
            Some("cannot be opened as a read-only SQLite database"),
        ),
        "启动后打不开：报错口径与启动时能力快照与基线一致"
    );
    for secret in [&gone_text, &admin] {
        assert!(
            !body.to_string().contains(secret.as_str()),
            "结构报告不得含库路径或管理令牌"
        );
    }
    drop(gw);

    // 5) 启动后缺必需列：compatible=false + missing 点名 `表.列`；gateway_sees 仍为启动时快照。
    let dropped_db = root.path.join("dropped.db");
    write_db(&dropped_db, &ddl_full(), VALID_SEED).await;
    let dropped_text = dropped_db.to_string_lossy().into_owned();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", dropped_text.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;
    exec_sql(&dropped_db, "ALTER TABLE virtual_keys DROP COLUMN agent_id").await;
    let (status, body) = get_schema(&gw.base, Some(&admin)).await;
    assert_eq!(status, 200);
    let mut dropped_tables = tables_full();
    dropped_tables
        .iter_mut()
        .find(|(name, _)| *name == "virtual_keys")
        .expect("virtual_keys")
        .1
        .retain(|column| *column != "agent_id");
    let mut expected = expected_keys_report(&dropped_tables, Some(sees_all(true)), None);
    expected["compatible"] = json!(false);
    expected["missing"] = json!(["virtual_keys.agent_id"]);
    assert_eq!(
        body["keys"], expected,
        "启动后缺必需列：缺列点名与快照口径与基线一致"
    );
    assert_eq!(body["write_allowed"], false);
    drop(gw);

    // 6) 未配置密钥库：keys 为未配置口径且省略 gateway_sees；registry 同样未配置且无 gateway_sees。
    let gw = spawn_gateway(&base, &[("GATEWAY_ADMIN_TOKEN", admin.as_str())]).await;
    let (status, body) = get_schema(&gw.base, Some(&admin)).await;
    assert_eq!(status, 200);
    assert_top_level_shape(&body);
    assert_eq!(body["keys"], not_configured_report());
    assert!(body["keys"].get("gateway_sees").is_none());
    assert_eq!(body["registry"], not_configured_report());
    assert_eq!(body["write_allowed"], false);
    drop(gw);

    // 7) 服务端未配置管理令牌：管理面整体关闭（404 admin_surface_disabled），与基线守卫一致。
    let gw = spawn_gateway(&base, &[]).await;
    let (status, body) = get_schema(&gw.base, None).await;
    assert_eq!(status, 404, "未配置管理令牌时管理面关闭");
    assert_eq!(body["error"], "admin_surface_disabled");
}

// ─── 源码边界门禁（AC-1 / AC-2）─────────────────────────────────────────────

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("CARGO_MANIFEST_DIR 应在 gateway/ 下，存在仓库根目录")
        .to_path_buf()
}

fn read_repo_file(root: &Path, rel: &str) -> String {
    fs::read_to_string(root.join(rel)).unwrap_or_else(|err| panic!("读取 {rel} 失败：{err}"))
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

/// 去掉注释（保留换行与字符串内容），用于按 `#[cfg(test)]` 切分生产/测试段。
fn strip_comments(src: &str) -> String {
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
            i = j;
            continue;
        }
        if b == b'"' {
            let mut j = i + 1;
            while j < bytes.len() {
                if bytes[j] == b'\\' {
                    j += 2;
                    continue;
                }
                if bytes[j] == b'"' {
                    j += 1;
                    break;
                }
                j += 1;
            }
            i = j.min(bytes.len());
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
    String::from_utf8_lossy(&out).into_owned()
}

/// 生产部分：注释剔除后、首个 `#[cfg(test)]` 之前；测试模块与接线统一放文件末尾。
fn production_part(src: &str) -> String {
    let stripped = strip_comments(src);
    match stripped.find("#[cfg(test)]") {
        Some(index) => stripped[..index].to_string(),
        None => stripped,
    }
}

fn is_ident_start(byte: u8) -> bool {
    byte.is_ascii_alphabetic() || byte == b'_'
}

fn is_ident_continue(byte: u8) -> bool {
    byte.is_ascii_alphanumeric() || byte == b'_'
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct Hit {
    file: String,
    line: usize,
    token: String,
}

fn find_hits(rel: &str, text: &str, forbidden: &[&str]) -> Vec<Hit> {
    let bytes = text.as_bytes();
    let mut hits = Vec::new();
    let mut i = 0usize;
    let mut line = 1usize;
    while i < bytes.len() {
        if bytes[i] == b'\n' {
            line += 1;
            i += 1;
            continue;
        }
        if is_ident_start(bytes[i]) {
            let start = i;
            while i < bytes.len() && is_ident_continue(bytes[i]) {
                i += 1;
            }
            let token = &text[start..i];
            if forbidden.contains(&token) {
                hits.push(Hit {
                    file: rel.to_string(),
                    line,
                    token: token.to_string(),
                });
            }
            continue;
        }
        i += 1;
    }
    hits
}

fn assert_no_hits(label: &str, hits: &[Hit]) {
    if hits.is_empty() {
        return;
    }
    let mut lines = vec![format!("{label}命中 {} 处（应全部为 0）：", hits.len())];
    for hit in hits.iter().take(40) {
        lines.push(format!(
            "  - {}:{} 命中 `{}`",
            hit.file, hit.line, hit.token
        ));
    }
    if hits.len() > 40 {
        lines.push(format!("  …其余 {} 处省略", hits.len() - 40));
    }
    panic!("{}", lines.join("\n"));
}

fn collect_rs(dir: &Path, out: &mut Vec<PathBuf>) {
    let entries =
        fs::read_dir(dir).unwrap_or_else(|err| panic!("读取目录 {} 失败：{err}", dir.display()));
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

fn is_test_file(name: &str) -> bool {
    name == "tests.rs"
        || name == "test_support.rs"
        || name.starts_with("test_")
        || name.starts_with("tests_")
        || name.ends_with("_tests.rs")
}

fn gateway_src_files(root: &Path) -> Vec<(String, PathBuf)> {
    let mut paths = Vec::new();
    collect_rs(&root.join("gateway/src"), &mut paths);
    paths
        .into_iter()
        .map(|path| {
            let rel = path
                .strip_prefix(root)
                .expect("源码应在仓库根下")
                .to_string_lossy()
                .replace('\\', "/");
            (rel, path)
        })
        .collect()
}

/// 入口/状态/管理面禁止的身份 SQLite 依赖（`SqlitePool` registry 池、共享 `schema` 探测助手、
/// 登记库 `REQUIRED_TABLES` 不在禁用范围，属既有登记库/用量路径，不是身份存储）。
const ENTRY_FORBIDDEN: &[&str] = &[
    "SqliteKeyResolver",
    "SqliteKeyStore",
    "SqliteStartupError",
    "SqliteStoreAdapter",
    "SqliteConnectOptions",
    "SqliteRow",
    "OptionalColumns",
    "store_sqlite",
    "KeysStoreConfig",
    "key_columns",
    "virtual_keys",
    "organizations",
    "users",
    "organization_memberships",
    "teams",
    "team_memberships",
    "projects",
    "agents",
];

/// 身份模块非适配器生产代码禁止引用的 SQLite 专属符号（#284 门禁已扫驱动/表/列/SQL 关键词，
/// 这里只补 SQLite 类型与结构常量依赖；适配器 `store_sqlite.rs` 与装配接线构造适配器本身除外）。
const IDENTITY_NON_ADAPTER_FORBIDDEN: &[&str] = &[
    "SqliteKeyResolver",
    "SqliteKeyStore",
    "SqliteStartupError",
    "OptionalColumns",
    "SqliteConnectOptions",
    "SqlitePool",
    "SqliteRow",
    "REQUIRED_TABLES",
    "sqlx",
];

/// AC-1：入口 `main.rs`、应用状态 `app.rs`、管理面 `admin.rs` 生产代码不依赖身份 SQLite 适配器/
/// 结构类型/表名，也不在入口或管理面匹配存储配置（唯一装配接线在装配模块）。
#[test]
fn ac1_boundary_entry_app_admin_have_no_sqlite_store_dependency() {
    let root = repo_root();
    let mut hits = Vec::new();
    for rel in [
        "gateway/src/main.rs",
        "gateway/src/app.rs",
        "gateway/src/admin.rs",
    ] {
        let src = read_repo_file(&root, rel);
        let production = production_part(&src);
        hits.extend(find_hits(rel, &production, ENTRY_FORBIDDEN));
    }
    assert_no_hits("AC-1 入口/应用状态/管理面身份 SQLite 依赖", &hits);
}

/// AC-1：身份模块生产代码中 SQLite 类型与结构常量依赖只允许出现在适配器 `store_sqlite.rs`
/// （以及测试编译内的替身模块）；语义层、端口与生命周期接缝模块保持存储中性。
#[test]
fn ac1_boundary_identity_sqlite_details_confined_to_adapter() {
    let root = repo_root();
    let files = gateway_src_files(&root);
    let mut hits = Vec::new();
    let mut scanned = 0usize;
    for (rel, path) in &files {
        if !rel.starts_with("gateway/src/identity/") {
            continue;
        }
        let name = Path::new(rel)
            .file_name()
            .and_then(|name| name.to_str())
            .unwrap_or_default();
        if name == "store_sqlite.rs" || is_test_file(name) {
            continue;
        }
        let src = fs::read_to_string(path).unwrap_or_else(|err| panic!("读取 {rel} 失败：{err}"));
        let production = production_part(&src);
        scanned += 1;
        hits.extend(find_hits(rel, &production, IDENTITY_NON_ADAPTER_FORBIDDEN));
    }
    assert!(
        scanned > 0,
        "应至少扫描到身份模块生产文件（mod.rs / port.rs 等）"
    );
    assert_no_hits("AC-1 身份非适配器生产代码 SQLite 依赖", &hits);
}

fn occurrence_count(haystack: &str, needle: &str) -> usize {
    haystack.matches(needle).count()
}

/// AC-1：SQLite 三类安全文案由适配器产出；入口/装配只原样输出，不拼接不改写；未实现存储
/// `redis` 文案只在装配接线处出现一次、不进入适配器私有失败。
#[test]
fn ac1_boundary_startup_messages_live_in_adapter_and_entry_prints_verbatim() {
    let root = repo_root();
    let files = gateway_src_files(&root);

    let adapter_rel = "gateway/src/identity/store_sqlite.rs";
    let adapter_prod = production_part(&read_repo_file(&root, adapter_rel));
    // 静态归属检查只用三类文案前缀（完整定稿文字由黑盒启动用例逐字断言，承接 #309）。
    for prefix in [
        "GATEWAY_KEYS_SQLITE_PATH cannot be opened as a read-only SQLite database",
        "GATEWAY_KEYS_SQLITE_PATH cannot be read by a read-only connection",
        "GATEWAY_KEYS_SQLITE_PATH is missing a required table",
    ] {
        assert!(
            adapter_prod.contains(prefix),
            "适配器应包含启动失败文案前缀 `{prefix}`"
        );
    }

    let mut message_hits = Vec::new();
    let mut redis_locations = Vec::new();
    let mut redis_total = 0usize;
    for (rel, path) in &files {
        let name = Path::new(rel)
            .file_name()
            .and_then(|name| name.to_str())
            .unwrap_or_default();
        if is_test_file(name) {
            continue;
        }
        let src = fs::read_to_string(path).unwrap_or_else(|err| panic!("读取 {rel} 失败：{err}"));
        let production = production_part(&src);
        if rel != adapter_rel {
            for prefix in [
                "GATEWAY_KEYS_SQLITE_PATH cannot be opened as a read-only SQLite database",
                "GATEWAY_KEYS_SQLITE_PATH cannot be read by a read-only connection",
                "GATEWAY_KEYS_SQLITE_PATH is missing a required table",
                "GATEWAY_KEYS_SQLITE_PATH is missing a required column",
            ] {
                let count = occurrence_count(&production, prefix);
                for _ in 0..count {
                    message_hits.push(Hit {
                        file: rel.clone(),
                        line: 0,
                        token: prefix.to_string(),
                    });
                }
            }
        }
        let redis = occurrence_count(&production, REDIS_NOT_IMPLEMENTED);
        if redis > 0 {
            redis_total += redis;
            redis_locations.push(rel.clone());
            if rel == adapter_rel {
                message_hits.push(Hit {
                    file: rel.clone(),
                    line: 0,
                    token: "redis 未实现文案进了适配器".to_string(),
                });
            }
        }
    }
    assert_no_hits("AC-1 启动失败文案应只在适配器与装配接缝产出", &message_hits);
    assert_eq!(
        redis_total, 1,
        "未实现存储文案应只在装配处出现一次，实际位置：{redis_locations:?}"
    );
    assert_eq!(
        redis_locations.len(),
        1,
        "未实现存储文案应只在一个生产文件出现"
    );
}

/// AC-2：契约套件确实经真实装配函数与同一入口路由注入，不绕过入口直接调解析器或鉴权函数。
#[test]
fn ac2_boundary_contract_suite_runs_through_real_assembly_and_entry() {
    let root = repo_root();
    let rel = "gateway/src/identity/store_adapter_contract_285_tests.rs";
    assert!(
        is_test_file("store_adapter_contract_285_tests.rs") && rel.ends_with("_tests.rs"),
        "契约套件路径须保持 *_tests.rs 命名，供 #284 门禁归类为测试套件而非适配器生产代码"
    );
    let src = read_repo_file(&root, rel);
    for needle in [
        "open_store(",
        "crate::serve(",
        "StoreSelection::from_config(",
        "StoreSelection::Adapter(",
        "TestStoreAdapter",
    ] {
        assert!(
            src.contains(needle),
            "契约套件必须经真实装配与同一入口注入，缺少 `{needle}`"
        );
    }
    for forbidden in ["verify_virtual_key(", ".resolve("] {
        assert!(
            !src.contains(forbidden),
            "契约套件不得绕过入口直接调用 `{forbidden}`"
        );
    }
}

/// AC-2 / AC-4：替身只在测试编译内：生产代码不出现替身符号，配置形状不新增 feature 或存储取值。
#[test]
fn ac4_test_double_stays_out_of_production_compilation_and_config_shape() {
    let root = repo_root();
    let files = gateway_src_files(&root);
    let mut hits = Vec::new();
    for (rel, path) in &files {
        let name = Path::new(rel)
            .file_name()
            .and_then(|name| name.to_str())
            .unwrap_or_default();
        if is_test_file(name) {
            continue;
        }
        let src = fs::read_to_string(path).unwrap_or_else(|err| panic!("读取 {rel} 失败：{err}"));
        let production = production_part(&src);
        hits.extend(find_hits(
            rel,
            &production,
            &[
                "TestStoreAdapter",
                "TestKeyStore",
                "TestStoreControl",
                "FakeKeyStore",
                "store_adapter_contract_285_tests",
            ],
        ));
    }
    assert_no_hits("AC-2 生产代码替身符号", &hits);

    let cargo = read_repo_file(&root, "gateway/Cargo.toml");
    assert!(
        !cargo.lines().any(|line| line.trim() == "[features]"),
        "不得新增 feature 来开启替身存储（配置形状不变）"
    );

    // `KeysStoreConfig` 仍只有 Sqlite / Redis 两个变体。
    let config_prod = production_part(&read_repo_file(&root, "gateway/src/config.rs"));
    let start = config_prod
        .find("pub enum KeysStoreConfig")
        .expect("config.rs 应有 KeysStoreConfig");
    let bytes = config_prod.as_bytes();
    let open = config_prod[start..]
        .find('{')
        .map(|offset| start + offset)
        .expect("KeysStoreConfig 应有方法体");
    let mut depth = 0usize;
    let mut end = None;
    for (index, &byte) in bytes.iter().enumerate().skip(open) {
        if byte == b'{' {
            depth += 1;
        } else if byte == b'}' {
            depth -= 1;
            if depth == 0 {
                end = Some(index);
                break;
            }
        }
    }
    let body = &config_prod[open + 1..end.expect("KeysStoreConfig 花括号闭合")];
    let mut variants = BTreeSet::new();
    for line in body.lines() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('#') || line.starts_with("//") {
            continue;
        }
        let name: String = line
            .chars()
            .take_while(|c| c.is_ascii_alphanumeric() || *c == '_')
            .collect();
        if name.chars().next().is_some_and(|c| c.is_ascii_uppercase()) {
            variants.insert(name);
        }
    }
    assert_eq!(
        variants,
        BTreeSet::from(["Redis".to_string(), "Sqlite".to_string()]),
        "KeysStoreConfig 只能有 Sqlite / Redis 两个变体，不新增替身配置取值"
    );
}

/// 门禁扫描器自检：能命中禁止标识、忽略注释、不误伤字符串里的非整词片段。
#[test]
fn boundary_scanner_self_check() {
    let sample = production_part(
        "fn f() { let _ = SqliteKeyResolver::open; } // OptionalColumns\n/* KeysStoreConfig */\n",
    );
    let hits = find_hits("sample.rs", &sample, ENTRY_FORBIDDEN);
    assert_eq!(
        hits.len(),
        1,
        "注释剔除后应只命中真实代码中的符号：{hits:?}"
    );
    assert_eq!(hits[0].token, "SqliteKeyResolver");
    assert_eq!(hits[0].line, 1);

    let clean = production_part("struct S { sqlx: u8 } // virtual_keys users\n");
    let hits = find_hits("clean.rs", &clean, ENTRY_FORBIDDEN);
    assert!(hits.is_empty(), "注释内容不得误判：{hits:?}");

    let test_only =
        production_part("pub fn f() {}\n#[cfg(test)]\nmod tests { use SqliteKeyResolver; }\n");
    let hits = find_hits("test_only.rs", &test_only, ENTRY_FORBIDDEN);
    assert!(
        hits.is_empty(),
        "首个 #[cfg(test)] 之后的测试段不参与生产扫描：{hits:?}"
    );
}
