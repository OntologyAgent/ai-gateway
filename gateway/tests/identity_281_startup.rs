//! 议题 #281 AC-6 启动期失败关闭与 AC-2 签发校验拒绝「服务账号 + Agent」端到端。
//!
//! 覆盖：
//! - AC-6：身份库打不开（路径不存在、目录）、读不出（非 SQLite 文件与 WAL 缺 -wal/-shm 且目录不可写，
//!   按 #309 设计均为「读不出来」文案 A2；原 281 设计 §四表格「非 SQLite 文件」归类为文档勘误，
//!   见需求设计QA 裁定 https://github.com/OntologyAgent/ai-gateway/issues/281#issuecomment-8287645159 与
//!   产品总监确认 8287184139 I；#309 设计 `docs/design/309-启动失败原因归类与文案.md` 定稿 A2/A3）、
//!   8 张必需表逐表缺失、每表代表必需列缺失（A3 缺表点名表、缺列点名 `表.列`）、存储类型 redis/非法值、
//!   sqlite 缺/空白路径：全部退出码 2、stderr 只含配置项名或固定表/列名且不含路径/密钥/文件内容、不监听；
//!   合法库、缺可选列的旧库可启动并处理请求（空库不算启动失败，全部按未知密钥拒绝）；
//! - AC-2（A）：签发预览与应用的 `key.create` 对「服务账号 + Agent」拒绝、零落库、无明文，
//!   既有「带用户/无团队」错误文案不变，合法「服务账号 + 项目」预览放行。
//!
//! 夹具只用明显测试哨兵，不读本机库/口令；临时目录与库文件在 Drop 自清；不写死绝对日期。

mod common;

use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use common::{build_registry_db, gateway_bin, mock_upstream, read_log, spawn_gateway, TestGateway};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::SqlitePool;
use wiremock::matchers::method;
use wiremock::{Mock, MockServer, ResponseTemplate};

const ANTHROPIC_OK: &str = r#"{"id":"msg_281","type":"message","role":"assistant","model":"claude-x","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":10,"output_tokens":7}}"#;
const AUTH_ANTHROPIC_BODY: &str =
    r#"{"type":"error","error":{"type":"authentication_error","message":"invalid gateway token"}}"#;

const OPEN_ERROR: &str = "GATEWAY_KEYS_SQLITE_PATH cannot be opened as a read-only SQLite database";
const UNREADABLE_ERROR: &str = "GATEWAY_KEYS_SQLITE_PATH cannot be read by a read-only connection (the database may be locked, corrupted or truncated, may not be a valid SQLite database, or a read failed with an I/O or read-only error; for a WAL database this also happens when the -wal/-shm files are absent and the directory is not writable)";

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
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT, login_name TEXT, display_name TEXT, name TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
    ),
    (
        "organization_memberships",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
    ),
    (
        "teams",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT)",
    ),
    (
        "team_memberships",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
    ),
    (
        "projects",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT)",
    ),
    (
        "agents",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
    ),
];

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

/// 8 张必需表各挑一列非主键必需列做缺列样本；其余必需列由同一 `REQUIRED_QUERIES` 探测逻辑覆盖。
const REQUIRED_TABLES: [(&str, &str); 8] = [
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

const SIGNING_SEED: &str = "
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o1','t1','internal',1);
    INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('u1','t1','internal','u1','用户一',1,'active');
    INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('u1','o1','org_admin',1);
    INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) VALUES ('tm1','t1','o1','团队一','tm1-alias','描述',1);
    INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm1','u1','admin',1);
    INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) VALUES ('p1','t1','tm1','p1-alias','项目一','描述',1);
    INSERT INTO agents (id, tenant_id, enabled, kill_switch) VALUES ('a1','t1',1,0);
";

const STARTUP_KEY: &str = "agw-281-startup-key-0001";
const EMPTY_DB_KEY: &str = "agw-281-empty-db-key-0001";

struct TempDir {
    path: PathBuf,
}

impl TempDir {
    fn new(prefix: &str) -> Self {
        let path = std::env::temp_dir().join(format!("{prefix}-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&path).expect("create temp dir");
        Self { path }
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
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

struct StartupResult {
    exit_code: Option<i32>,
    stdout: String,
    stderr: String,
}

fn base_env() -> Vec<(String, String)> {
    vec![
        ("GATEWAY_LISTEN_ADDR".into(), "127.0.0.1:0".into()),
        (
            "GATEWAY_UPSTREAM_BASE_URL".into(),
            "http://127.0.0.1:9".into(),
        ),
        ("GATEWAY_UPSTREAM_ALLOW_HTTP".into(), "1".into()),
        ("GATEWAY_TOKEN".into(), "test-client-placeholder-281".into()),
        (
            "DEEPSEEK_API_KEY".into(),
            "test-upstream-placeholder-281".into(),
        ),
    ]
}

fn run_gateway_until_exit(extra: &[(&str, &str)]) -> StartupResult {
    let mut env = base_env();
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
                    panic!("网关 10s 内未退出（本应拒绝启动）；extra={extra:?}");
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

fn assert_refused(extra: &[(&str, &str)], expected: &[&str], forbidden: &[&str]) -> StartupResult {
    let result = run_gateway_until_exit(extra);
    assert_eq!(
        result.exit_code,
        Some(2),
        "启动失败必须退出码 2；stderr={}",
        result.stderr
    );
    for part in expected {
        assert!(
            result.stderr.contains(part),
            "stderr 应含 `{part}`；实际 stderr={}",
            result.stderr
        );
    }
    for value in forbidden {
        assert!(
            !result.stderr.contains(value),
            "stderr 不得含 `{value}`；实际 stderr={}",
            result.stderr
        );
    }
    assert!(
        !result.stderr.contains("listening") && !result.stdout.contains("\"listening\""),
        "启动失败不得进入监听：stderr={} stdout={}",
        result.stderr,
        result.stdout
    );
    result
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

// ─── AC-6：身份库不可读 / 结构不兼容 ────────────────────────────────────────

#[tokio::test]
async fn ac6_startup_refuses_unreadable_or_incompatible_keys_store() {
    let root = TempDir::new("aigateway-startup281");

    // 路径不存在（连接建立失败）→ Open 文案。
    let missing_marker = format!("agw281-missing-dir-{}", uuid::Uuid::new_v4().simple());
    let missing_path = root.path.join(&missing_marker).join("keys.db");
    let missing_text = missing_path.to_string_lossy().into_owned();
    assert_refused(
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", missing_text.as_str()),
        ],
        &[OPEN_ERROR],
        &[missing_text.as_str(), missing_marker.as_str()],
    );

    // 路径是目录 → Open 文案。
    let dir_marker = format!("agw281-dir-{}", uuid::Uuid::new_v4().simple());
    let dir_path = root.path.join(&dir_marker);
    std::fs::create_dir_all(&dir_path).expect("create dir fixture");
    let dir_text = dir_path.to_string_lossy().into_owned();
    assert_refused(
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", dir_text.as_str()),
        ],
        &[OPEN_ERROR],
        &[dir_text.as_str(), dir_marker.as_str()],
    );

    // 非 SQLite 文件：连接建立后首个 SELECT sqlite_master 失败归 Unreadable；
    // #309 设计定稿 A2 文案（原 281 设计 §四表格该格为文档勘误，需求设计QA 裁定 8287645159）。
    let garbage_path = root.path.join("not-a-db-281.db");
    let garbage_sentinel = "not-a-sqlite-database-agw281-sentinel";
    std::fs::write(&garbage_path, garbage_sentinel).expect("write garbage db");
    let garbage_text = garbage_path.to_string_lossy().into_owned();
    assert_refused(
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", garbage_text.as_str()),
        ],
        &[UNREADABLE_ERROR],
        &[garbage_text.as_str(), garbage_sentinel],
    );

    // 能打开但读不出：WAL 库缺 -wal/-shm 且目录不可写 → Unreadable 文案。
    let wal_marker = format!("agw281-wal-{}", uuid::Uuid::new_v4().simple());
    let wal_dir = root.path.join(&wal_marker);
    std::fs::create_dir_all(&wal_dir).expect("create wal dir");
    let wal_db = wal_dir.join("keys.db");
    write_db(&wal_db, &FULL_TABLES, VALID_SEED, None, true).await;
    for suffix in ["-wal", "-shm"] {
        let _ = std::fs::remove_file(format!("{}{suffix}", wal_db.display()));
    }
    let wal_text = wal_db.to_string_lossy().into_owned();
    let _lock = ReadOnlyDir::lock(&wal_dir);
    assert_refused(
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", wal_text.as_str()),
        ],
        &[UNREADABLE_ERROR],
        &[wal_text.as_str(), wal_marker.as_str()],
    );
    drop(_lock);

    // 8 张必需表逐表缺失 + 每表一个必需列缺失：#309 设计 A3 区分缺表（点名表）与缺列（点名 `表.列`），
    // 不含库路径、读不出来文案或底层错误原文。
    let base_db = root.path.join("base.db");
    write_db(&base_db, &FULL_TABLES, VALID_SEED, None, false).await;

    // 文件无读取权限 → Open 文案（非 root 运行环境；root/特权环境打印可见 SKIP，不假通过）。
    let noperm_path = root.path.join("no-perm-281.db");
    std::fs::copy(&base_db, &noperm_path).expect("copy base db");
    std::fs::set_permissions(&noperm_path, std::fs::Permissions::from_mode(0o000))
        .expect("chmod 000");
    let noperm_text = noperm_path.to_string_lossy().into_owned();
    if std::fs::read(&noperm_path).is_ok() {
        eprintln!(
            "SKIP(#281 无读取权限文件): 当前以 root/特权运行，chmod 000 仍可读，样本无法构造"
        );
    } else {
        assert_refused(
            &[
                ("GATEWAY_KEYS_STORE", "sqlite"),
                ("GATEWAY_KEYS_SQLITE_PATH", noperm_text.as_str()),
            ],
            &[OPEN_ERROR],
            &[noperm_text.as_str()],
        );
    }
    let _ = std::fs::set_permissions(&noperm_path, std::fs::Permissions::from_mode(0o644));
    for (table, column) in REQUIRED_TABLES {
        let table_copy = root.path.join(format!("missing-table-{table}.db"));
        std::fs::copy(&base_db, &table_copy).expect("copy base db");
        let pool = open_rw(&table_copy).await;
        sqlx::query(sqlx::AssertSqlSafe(format!("DROP TABLE {table}")))
            .execute(&pool)
            .await
            .expect("drop table");
        pool.close().await;
        let path_text = table_copy.to_string_lossy().into_owned();
        let expected = format!("GATEWAY_KEYS_SQLITE_PATH is missing a required table `{table}`");
        assert_refused(
            &[
                ("GATEWAY_KEYS_STORE", "sqlite"),
                ("GATEWAY_KEYS_SQLITE_PATH", path_text.as_str()),
            ],
            &[expected.as_str()],
            &[path_text.as_str(), UNREADABLE_ERROR, OPEN_ERROR],
        );

        let column_copy = root
            .path
            .join(format!("missing-column-{table}-{column}.db"));
        std::fs::copy(&base_db, &column_copy).expect("copy base db");
        let pool = open_rw(&column_copy).await;
        sqlx::query(sqlx::AssertSqlSafe(format!(
            "ALTER TABLE {table} DROP COLUMN {column}"
        )))
        .execute(&pool)
        .await
        .expect("drop column");
        pool.close().await;
        let path_text = column_copy.to_string_lossy().into_owned();
        let expected =
            format!("GATEWAY_KEYS_SQLITE_PATH is missing a required column `{table}.{column}`");
        assert_refused(
            &[
                ("GATEWAY_KEYS_STORE", "sqlite"),
                ("GATEWAY_KEYS_SQLITE_PATH", path_text.as_str()),
            ],
            &[expected.as_str()],
            &[path_text.as_str(), UNREADABLE_ERROR, OPEN_ERROR],
        );
    }
}

#[tokio::test]
async fn ac6_startup_refuses_unsupported_or_incomplete_keys_store_config() {
    let path_marker = format!("agw281-config-path-{}", uuid::Uuid::new_v4().simple());
    let path_text = format!("/tmp/{path_marker}/keys.db");

    assert_refused(
        &[
            ("GATEWAY_KEYS_STORE", "redis"),
            ("GATEWAY_KEYS_SQLITE_PATH", path_text.as_str()),
        ],
        &["GATEWAY_KEYS_STORE=redis is not implemented in this version"],
        &[path_text.as_str(), path_marker.as_str()],
    );

    for bad in ["mysql", "SQLITE", ""] {
        let result = assert_refused(
            &[
                ("GATEWAY_KEYS_STORE", bad),
                ("GATEWAY_KEYS_SQLITE_PATH", path_text.as_str()),
            ],
            &["GATEWAY_KEYS_STORE must be one of: sqlite, redis"],
            &[path_text.as_str(), path_marker.as_str()],
        );
        if !bad.is_empty() {
            assert!(
                !result.stderr.contains(bad),
                "非法存储类型不得回显输入值 {bad}: {}",
                result.stderr
            );
        }
    }

    assert_refused(
        &[("GATEWAY_KEYS_STORE", "sqlite")],
        &["GATEWAY_KEYS_SQLITE_PATH is required but not set"],
        &[path_text.as_str(), path_marker.as_str()],
    );
    assert_refused(
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", "   "),
        ],
        &["GATEWAY_KEYS_SQLITE_PATH is required to be a non-empty value"],
        &[path_text.as_str(), path_marker.as_str()],
    );
}

#[tokio::test]
async fn ac6_valid_legacy_and_empty_keys_store_starts_and_serves() {
    let root = TempDir::new("aigateway-startup-ok281");

    // 合法身份库：正常监听、/healthz 200 ok、正常处理请求。
    let full_db = root.path.join("full.db");
    write_db(
        &full_db,
        &FULL_TABLES,
        VALID_SEED,
        Some(("k-startup", STARTUP_KEY)),
        false,
    )
    .await;
    let (upstream, gw) = spawn_keys_gateway(&full_db).await;
    assert_healthz_ok(&gw).await;
    let (status, body) = post_messages(&gw, STARTUP_KEY).await;
    assert_eq!(status, 200, "合法库健康密钥应到达上游: {body}");
    assert_eq!(
        upstream.received_requests().await.expect("recorded").len(),
        1
    );
    drop(gw);
    drop(upstream);

    // 缺可选列的旧库：不拒启；健康密钥正常到达上游（可选约束按不存在处理）。
    let legacy_db = root.path.join("legacy.db");
    write_db(
        &legacy_db,
        &LEGACY_TABLES,
        VALID_SEED,
        Some(("k-startup", STARTUP_KEY)),
        false,
    )
    .await;
    let (upstream, gw) = spawn_keys_gateway(&legacy_db).await;
    assert_healthz_ok(&gw).await;
    let (status, body) = post_messages(&gw, STARTUP_KEY).await;
    assert_eq!(status, 200, "缺可选列的旧库应可启动并处理请求: {body}");
    assert_eq!(
        upstream.received_requests().await.expect("recorded").len(),
        1
    );
    drop(gw);
    drop(upstream);

    // 空库（表列齐全、无数据）不算启动失败：启动成功，任意密钥按 unknown_key 401 且零上游。
    let empty_db = root.path.join("empty.db");
    write_db(&empty_db, &FULL_TABLES, "", None, false).await;
    let (upstream, gw) = spawn_keys_gateway(&empty_db).await;
    assert_healthz_ok(&gw).await;
    let (status, body) = post_messages(&gw, EMPTY_DB_KEY).await;
    assert_eq!(status, 401, "空库任意密钥应 401: {body}");
    assert_eq!(body, AUTH_ANTHROPIC_BODY);
    assert_eq!(
        upstream.received_requests().await.expect("recorded").len(),
        0
    );
    let log = read_log(&gw).await;
    assert!(
        log.contains("unknown_key"),
        "空库密钥应记录 unknown_key: {log}"
    );
    assert!(!log.contains(EMPTY_DB_KEY), "日志不得含密钥明文");
}

// ─── AC-2（A）：签发预览与应用拒绝「服务账号 + Agent」 ──────────────────────

async fn run_admin_apply(
    registry: &Path,
    keys: &Path,
    plan_only: bool,
    doc: &Value,
) -> (i32, Value, String, String) {
    use tokio::io::AsyncWriteExt;
    let mut args = vec![
        "admin".to_string(),
        "apply".to_string(),
        "--registry".to_string(),
        registry.to_string_lossy().into_owned(),
        "--keys".to_string(),
        keys.to_string_lossy().into_owned(),
    ];
    if plan_only {
        args.push("--plan".to_string());
    }
    let mut child = tokio::process::Command::new(gateway_bin())
        .args(&args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn admin apply");
    child
        .stdin
        .as_mut()
        .expect("stdin")
        .write_all(doc.to_string().as_bytes())
        .await
        .expect("write change doc");
    let output = child.wait_with_output().await.expect("admin apply exits");
    let stdout = String::from_utf8_lossy(&output.stdout).to_string();
    let stderr = String::from_utf8_lossy(&output.stderr).to_string();
    let report: Value = serde_json::from_str(&stdout).unwrap_or(Value::Null);
    (output.status.code().unwrap_or(-1), report, stdout, stderr)
}

fn key_create_doc(change_id: &str, fields: Value) -> Value {
    let mut op = json!({"op": "key.create"});
    if let (Some(map), Some(extra)) = (op.as_object_mut(), fields.as_object()) {
        for (key, value) in extra {
            map.insert(key.clone(), value.clone());
        }
    }
    json!({
        "change_id": change_id,
        "actor": "test-281",
        "reason": "身份链失败关闭 281",
        "source_ip": "127.0.0.1",
        "ops": [op],
    })
}

fn report_errors(report: &Value) -> Vec<String> {
    report["errors"]
        .as_array()
        .map(|items| {
            items
                .iter()
                .filter_map(Value::as_str)
                .map(str::to_string)
                .collect()
        })
        .unwrap_or_default()
}

async fn key_count(keys: &Path) -> i64 {
    let pool = open_rw(keys).await;
    let count = sqlx::query_scalar::<_, i64>("SELECT COUNT(*) FROM virtual_keys")
        .fetch_one(&pool)
        .await
        .expect("count keys");
    pool.close().await;
    count
}

#[tokio::test]
async fn ac2_signing_preview_and_apply_reject_service_account_with_agent_keep_old_messages() {
    let root = TempDir::new("aigateway-signing281");
    let registry = build_registry_db(&[]).await;
    let keys = root.path.join("keys.db");
    write_db(&keys, &FULL_TABLES, SIGNING_SEED, None, false).await;

    // 预览拒绝：服务账号 + Agent（A 新增拒绝），错误指向 agent_id，零落库，无明文。
    let plan_doc = key_create_doc(
        "c_281_sa_agent_plan",
        json!({
            "id": "k-sa-agent",
            "service_account": true,
            "team_id": "tm1",
            "organization_id": "o1",
            "agent_id": "a1",
        }),
    );
    let (code, report, stdout, stderr) =
        run_admin_apply(&registry.path, &keys, true, &plan_doc).await;
    assert_eq!(
        code, 2,
        "预览应拒绝（exit 2）；stderr={stderr} report={report}"
    );
    assert_eq!(report["ok"], false, "report={report}");
    assert_eq!(report["mode"], "plan");
    assert_eq!(report["exit_code"], 2);
    let errors = report_errors(&report);
    assert!(!errors.is_empty(), "拒绝必须给出可读原因");
    assert!(
        errors
            .iter()
            .any(|error| error.to_lowercase().contains("agent")),
        "新增拒绝原因应点名 agent_id / Agent：{errors:?}"
    );
    assert!(
        !errors
            .iter()
            .any(|error| error.as_str() == "服务账号密钥必须指定 team_id，且 user_id 必须为空"),
        "服务账号 + Agent 不应复用「带用户/无团队」旧文案：{errors:?}"
    );
    assert!(!stdout.contains("\"secret\""), "预览不得返回明文");
    assert_eq!(key_count(&keys).await, 0, "预览拒绝零落库");

    // 应用拒绝：同一组合 apply 同样 exit 2、零落库、无明文。
    let apply_doc = key_create_doc(
        "c_281_sa_agent_apply",
        json!({
            "id": "k-sa-agent",
            "service_account": true,
            "team_id": "tm1",
            "organization_id": "o1",
            "agent_id": "a1",
        }),
    );
    let (code, report, stdout, stderr) =
        run_admin_apply(&registry.path, &keys, false, &apply_doc).await;
    assert_eq!(
        code, 2,
        "应用应拒绝（exit 2）；stderr={stderr} report={report}"
    );
    assert_eq!(report["ok"], false, "report={report}");
    assert_eq!(report["mode"], "apply");
    assert_eq!(report["exit_code"], 2);
    let errors = report_errors(&report);
    assert!(
        errors
            .iter()
            .any(|error| error.to_lowercase().contains("agent")),
        "应用拒绝原因应点名 agent_id / Agent：{errors:?}"
    );
    assert!(!stdout.contains("\"secret\""), "拒绝应用不得返回明文");
    assert_eq!(key_count(&keys).await, 0, "应用拒绝零落库");

    // 既有「带用户 / 无团队」错误文案不变。
    for (change_id, fields) in [
        (
            "c_281_sa_with_user",
            json!({"user_id": "u1", "team_id": "tm1", "organization_id": "o1", "service_account": true}),
        ),
        (
            "c_281_sa_no_team",
            json!({"organization_id": "o1", "service_account": true}),
        ),
    ] {
        let doc = key_create_doc(change_id, fields);
        let (code, report, stdout, _) = run_admin_apply(&registry.path, &keys, true, &doc).await;
        assert_eq!(code, 2, "{change_id} 应拒绝");
        assert_eq!(report["ok"], false, "{change_id}: {report}");
        let errors = report_errors(&report);
        assert!(
            errors
                .iter()
                .any(|error| error.as_str() == "服务账号密钥必须指定 team_id，且 user_id 必须为空"),
            "{change_id} 旧错误文案必须保持不变：{errors:?}"
        );
        assert!(
            !stdout.contains("\"secret\""),
            "{change_id} 预览不得返回明文"
        );
    }

    // 对照：合法「服务账号 + 项目」预览仍放行（确认 C），不因 A 误伤。
    let allowed_doc = key_create_doc(
        "c_281_sa_project_ok",
        json!({
            "id": "k-sa-project",
            "service_account": true,
            "team_id": "tm1",
            "organization_id": "o1",
            "project_id": "p1",
        }),
    );
    let (code, report, stdout, stderr) =
        run_admin_apply(&registry.path, &keys, true, &allowed_doc).await;
    assert_eq!(
        code, 0,
        "服务账号 + 项目预览应通过；stderr={stderr} report={report}"
    );
    assert_eq!(report["ok"], true, "report={report}");
    assert_eq!(report["mode"], "plan");
    assert!(!stdout.contains("\"secret\""), "预览不得返回明文");
}
