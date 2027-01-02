//! 议题 #308：WAL（预写日志）模式下只读解析的自动化证明（真实网关二进制 + 临时库 + 假上游）。
//!
//! 覆盖：
//! - AC-1：WAL 库干净关闭（无 -wal/-shm）且目录可写时，五类归属（个人、团队成员、团队、
//!   服务账号、Agent）密钥经三推理入口均 200、上游 +1、有用量；归属类别、主体、组织、租户等
//!   用量身份字段与同构回滚日志模式对照库逐项一致；
//! - AC-2：写入方连接全程持有旁路文件且关闭自动 checkpoint，网关先启动且全程不重启/不重载：
//!   新签发/新启用密钥下一请求立即 200，停用成员关系或团队下一请求立即 401、上游零新增、
//!   无用量，恢复后下一请求立即 200；
//! - AC-3：旁路文件齐全且可读、密钥库目录设为 0555（非 root）时只读目录仍能解析身份并请求成功；
//!   root/特权环境由权限探针自检并打印可见 SKIP 行后跳过断言，不假通过；
//! - AC-4：WAL 库与回滚日志模式对照库（同 schema 同种子）在断链样本上均 401、响应体逐字一致、
//!   拒绝记录与身份失败日志的 reason 逐项相等、上游零新增、无用量；有效对照组与恢复后两库一致
//!   200、上游 +1、有用量且身份字段一致。
//!
//! 夹具只用明显测试哨兵（`agw-308-*`），不读本机库/口令；临时目录与 WAL 旁路文件在 Drop 自清；
//! 不写死绝对日期（过期时间由 SQLite 按当前时刻相对生成）；不硬编码易漂移的全局计数；
//! 等待落盘一律按请求编号轮询/重试，不用 sleep 赌时序。

mod common;

use std::collections::{HashMap, HashSet};
use std::fs;
use std::io::{ErrorKind, Read, Write};
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use common::{mock_upstream, read_log, spawn_gateway, TestGateway};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::{Row, SqlitePool};
use wiremock::matchers::method;
use wiremock::{Mock, MockServer, ResponseTemplate};

const ANTHROPIC_OK: &str = r#"{"id":"msg_308","type":"message","role":"assistant","model":"claude-x","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":10,"output_tokens":7}}"#;
const AUTH_ANTHROPIC_BODY: &str =
    r#"{"type":"error","error":{"type":"authentication_error","message":"invalid gateway token"}}"#;
const AUTH_OPENAI_BODY: &str = r#"{"error":{"message":"invalid gateway token","type":"authentication_error","param":null,"code":null}}"#;

const POLL_TIMEOUT: Duration = Duration::from_secs(10);
const POLL_INTERVAL: Duration = Duration::from_millis(25);

/// 8 张必需表 + 测试用到的可选列（`expires_at`、`blocked`、`default_project_id`）。
const TABLES: [&str; 8] = [
    "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)",
    "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
    "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
    "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, enabled INTEGER NOT NULL)",
    "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
    "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, enabled INTEGER NOT NULL)",
    "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, blocked INTEGER NOT NULL DEFAULT 0, expires_at TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0, default_project_id TEXT)",
];

const SEED_AC1: &str = "
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o1','t1','internal',1);
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u1','t1',1,'active');
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u1','o1',1);
    INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm1','t1','o1',1);
    INSERT INTO team_memberships (team_id, user_id, enabled) VALUES ('tm1','u1',1);
    INSERT INTO projects (id, tenant_id, team_id, enabled) VALUES ('p1','t1','tm1',1);
    INSERT INTO agents (id, tenant_id, enabled, kill_switch) VALUES ('a1','t1',1,0);
";

const SEED_AC2: &str = "
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o1','t1','internal',1);
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u1','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_mem','t1',1,'active');
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u1','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_mem','o1',1);
    INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm1','t1','o1',1);
    INSERT INTO team_memberships (team_id, user_id, enabled) VALUES ('tm1','u_mem',1);
";

/// AC-4 两库共用种子：断链样本、五类有效对照、恢复样本与租户不一致样本的归属行一次备齐。
const SEED_AC4: &str = "
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o1','t1','internal',1);
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o2','t1','internal',1);
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o3','t1','external',1);
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o_dis','t1','internal',0);
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o_badkind','t1','Internal',1);
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o_emptykind','t1','',1);
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o_ctl','t1','internal',1);
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o_r11','t1','internal',1);
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u1','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_disabled_status','t1',1,'disabled');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_disabled_flag','t1',0,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_omissing','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_omdis','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_tm_missing','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_tm_dis','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_invited','t1',1,'invited');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_ext','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_od','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_ctl','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_r1','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_r2','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_r3','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_r4','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_r5','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_r6','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_r8','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_r11','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_t2','t2',1,'active');
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u1','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_disabled_status','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_disabled_flag','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_omdis','o1',0);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_tm_missing','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_tm_dis','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_invited','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_ext','o3',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_od','o_dis',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_ctl','o_ctl',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_r1','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_r2','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_r3','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_r4','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_r5','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_r6','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_r8','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_r11','o_r11',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_t2','o1',1);
    INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm1','t1','o1',1);
    INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm2','t1','o1',1);
    INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm_other','t1','o1',1);
    INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm_free','t1',NULL,1);
    INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm_dis','t1','o1',0);
    INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm_ctl','t1','o_ctl',1);
    INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm_r7','t1','o1',1);
    INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm_t2','t2','o1',1);
    INSERT INTO team_memberships (team_id, user_id, enabled) VALUES ('tm1','u1',1);
    INSERT INTO team_memberships (team_id, user_id, enabled) VALUES ('tm1','u_tm_dis',0);
    INSERT INTO team_memberships (team_id, user_id, enabled) VALUES ('tm1','u_r5',1);
    INSERT INTO team_memberships (team_id, user_id, enabled) VALUES ('tm1','u_r6',1);
    INSERT INTO team_memberships (team_id, user_id, enabled) VALUES ('tm1','u_r8',1);
    INSERT INTO team_memberships (team_id, user_id, enabled) VALUES ('tm_ctl','u_ctl',1);
    INSERT INTO projects (id, tenant_id, team_id, enabled) VALUES ('p1','t1','tm1',1);
    INSERT INTO projects (id, tenant_id, team_id, enabled) VALUES ('p_other','t1','tm_other',1);
    INSERT INTO projects (id, tenant_id, team_id, enabled) VALUES ('p_dis','t1','tm1',0);
    INSERT INTO projects (id, tenant_id, team_id, enabled) VALUES ('p_r8','t1','tm1',1);
    INSERT INTO projects (id, tenant_id, team_id, enabled) VALUES ('p_t2','t2','tm1',1);
    INSERT INTO agents (id, tenant_id, enabled, kill_switch) VALUES ('a1','t1',1,0);
    INSERT INTO agents (id, tenant_id, enabled, kill_switch) VALUES ('a_dis','t1',0,0);
    INSERT INTO agents (id, tenant_id, enabled, kill_switch) VALUES ('a_kill','t1',1,1);
    INSERT INTO agents (id, tenant_id, enabled, kill_switch) VALUES ('a_r9','t1',1,0);
    INSERT INTO agents (id, tenant_id, enabled, kill_switch) VALUES ('a_r10','t1',1,0);
    INSERT INTO agents (id, tenant_id, enabled, kill_switch) VALUES ('a_t2','t2',1,0);
";

// ─── 临时目录、权限与密钥库夹具 ──────────────────────────────────────────────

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
        let _ = fs::set_permissions(&self.path, fs::Permissions::from_mode(0o755));
        let _ = fs::remove_dir_all(&self.path);
    }
}

/// 只读目录守卫：构造时 chmod 0555，Drop 时恢复 0755，保证断言失败也能清理临时目录。
struct ReadOnlyDir {
    path: PathBuf,
}

impl ReadOnlyDir {
    fn lock(path: &Path) -> Self {
        let mut perms = fs::metadata(path).expect("stat dir").permissions();
        perms.set_mode(0o555);
        fs::set_permissions(path, perms).expect("chmod 0555 dir");
        Self {
            path: path.to_path_buf(),
        }
    }
}

impl Drop for ReadOnlyDir {
    fn drop(&mut self) {
        let _ = fs::set_permissions(&self.path, fs::Permissions::from_mode(0o755));
    }
}

/// 在目录内尝试创建探针文件；成功说明目录可写（或 0555 对 root/特权不生效）。
fn probe_dir_write(dir: &Path) -> std::io::Result<PathBuf> {
    let probe = dir.join(format!(".probe-{}", uuid::Uuid::new_v4().simple()));
    let mut file = fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&probe)?;
    let _ = file.write_all(b"probe");
    Ok(probe)
}

#[derive(Clone, Copy)]
enum JournalMode {
    Wal,
    Rollback,
}

struct KeysDb {
    // 声明顺序即 Drop 顺序：先关写入连接，再删临时目录。
    writer: Option<SqlitePool>,
    dir: TempDir,
    path: PathBuf,
}

impl KeysDb {
    async fn create(
        prefix: &str,
        mode: JournalMode,
        seed: &str,
        keys: &[KeySpec],
        keep_writer: bool,
    ) -> Self {
        let dir = TempDir::new(prefix);
        let path = dir.path.join("keys.db");
        let pool = open_rw(&path).await;
        match mode {
            JournalMode::Wal => {
                let got = sqlx::query_scalar::<_, String>("PRAGMA journal_mode=WAL")
                    .fetch_one(&pool)
                    .await
                    .expect("set WAL");
                assert_eq!(
                    got.to_lowercase(),
                    "wal",
                    "PRAGMA journal_mode=WAL 应返回 wal"
                );
                sqlx::query("PRAGMA wal_autocheckpoint=0")
                    .execute(&pool)
                    .await
                    .expect("disable autocheckpoint");
                let auto = sqlx::query_scalar::<_, i64>("PRAGMA wal_autocheckpoint")
                    .fetch_one(&pool)
                    .await
                    .expect("read autocheckpoint");
                assert_eq!(auto, 0, "写入方连接必须关闭自动 checkpoint");
            }
            JournalMode::Rollback => {
                let got = sqlx::query_scalar::<_, String>("PRAGMA journal_mode")
                    .fetch_one(&pool)
                    .await
                    .expect("read journal mode");
                assert_eq!(
                    got.to_lowercase(),
                    "delete",
                    "回滚日志对照库必须是默认 DELETE 日志模式"
                );
            }
        }
        for ddl in TABLES {
            sqlx::query(sqlx::AssertSqlSafe(ddl))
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
                .expect("seed keys db");
        }
        for key in keys {
            insert_key(&pool, key).await;
        }
        let mut db = Self {
            writer: Some(pool),
            dir,
            path,
        };
        if keep_writer {
            if matches!(mode, JournalMode::Wal) {
                let wal = db.wal_path();
                let shm = db.shm_path();
                assert!(
                    file_len(&wal) > 0,
                    "持有型 WAL 夹具的 -wal 文件必须存在且非空"
                );
                assert!(
                    shm.is_file() && file_len(&shm) > 0,
                    "持有型 WAL 夹具必须保留非空 -shm 文件"
                );
                assert_eq!(
                    header_mode(&db.path),
                    (2, 2),
                    "WAL 库文件头必须持久标记 WAL 模式"
                );
            } else {
                assert_eq!(
                    header_mode(&db.path),
                    (1, 1),
                    "回滚日志对照库文件头应为回滚日志模式"
                );
                assert!(!db.wal_path().exists(), "回滚日志对照库不应产生 -wal");
                assert!(!db.shm_path().exists(), "回滚日志对照库不应产生 -shm");
                assert!(!db.journal_path().exists(), "提交完成后不应残留 -journal");
            }
        } else {
            db.close_writer().await;
            if matches!(mode, JournalMode::Wal) {
                assert!(!db.wal_path().exists(), "WAL 库干净关闭后不应残留 -wal");
                assert!(!db.shm_path().exists(), "WAL 库干净关闭后不应残留 -shm");
                assert!(
                    !db.journal_path().exists(),
                    "WAL 库干净关闭后不应残留 -journal"
                );
                assert_eq!(
                    header_mode(&db.path),
                    (2, 2),
                    "干净关闭后库仍需处于 WAL 持久模式"
                );
            } else {
                assert!(!db.wal_path().exists(), "回滚日志库不应产生 -wal");
                assert!(!db.shm_path().exists(), "回滚日志库不应产生 -shm");
                assert!(
                    !db.journal_path().exists(),
                    "回滚日志库干净关闭后不应残留 -journal"
                );
                assert_eq!(
                    header_mode(&db.path),
                    (1, 1),
                    "回滚日志库文件头应为回滚日志模式"
                );
            }
        }
        db
    }

    async fn close_writer(&mut self) {
        if let Some(pool) = self.writer.take() {
            pool.close().await;
        }
    }

    fn wal_path(&self) -> PathBuf {
        PathBuf::from(format!("{}-wal", self.path.display()))
    }

    fn shm_path(&self) -> PathBuf {
        PathBuf::from(format!("{}-shm", self.path.display()))
    }

    fn journal_path(&self) -> PathBuf {
        PathBuf::from(format!("{}-journal", self.path.display()))
    }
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

/// 只读打开（不写、不触发 checkpoint）；用于读取用量库与检查夹具内容。
async fn open_read_only(path: &Path) -> Result<SqlitePool, sqlx::Error> {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(path)
                .read_only(true)
                .create_if_missing(false),
        )
        .await
}

fn file_len(path: &Path) -> u64 {
    fs::metadata(path).map(|m| m.len()).unwrap_or(0)
}

/// SQLite 文件头第 18/19 字节：`(2,2)` 为 WAL 持久模式，`(1,1)` 为回滚日志模式。
fn header_mode(path: &Path) -> (u8, u8) {
    let bytes = fs::read(path).expect("read db file");
    assert!(bytes.len() >= 100, "SQLite 库文件至少 100 字节");
    assert_eq!(
        &bytes[..16],
        b"SQLite format 3\0",
        "库文件必须是 SQLite 3 格式"
    );
    (bytes[18], bytes[19])
}

fn file_contains(path: &Path, needle: &[u8]) -> bool {
    let data = fs::read(path).unwrap_or_default();
    !needle.is_empty() && data.windows(needle.len()).any(|window| window == needle)
}

// ─── 密钥哨兵、哈希与模拟上游/网关/请求 ────────────────────────────────────

#[derive(Clone)]
struct KeySpec {
    id: &'static str,
    plaintext: String,
    tenant: &'static str,
    enabled: bool,
    blocked: bool,
    expires_at: Option<String>,
    user_id: Option<&'static str>,
    organization_id: Option<&'static str>,
    team_id: Option<&'static str>,
    project_id: Option<&'static str>,
    agent_id: Option<&'static str>,
    is_service_account: bool,
    default_project_id: Option<&'static str>,
}

impl KeySpec {
    fn new(id: &'static str, nonce: &str) -> Self {
        Self {
            id,
            plaintext: format!("agw-308-{id}-{nonce}"),
            tenant: "t1",
            enabled: true,
            blocked: false,
            expires_at: None,
            user_id: None,
            organization_id: None,
            team_id: None,
            project_id: None,
            agent_id: None,
            is_service_account: false,
            default_project_id: None,
        }
    }

    fn tenant(mut self, value: &'static str) -> Self {
        self.tenant = value;
        self
    }

    fn disabled(mut self) -> Self {
        self.enabled = false;
        self
    }

    fn blocked(mut self) -> Self {
        self.blocked = true;
        self
    }

    fn expires(mut self, value: impl Into<String>) -> Self {
        self.expires_at = Some(value.into());
        self
    }

    fn user(mut self, value: &'static str) -> Self {
        self.user_id = Some(value);
        self
    }

    fn org(mut self, value: &'static str) -> Self {
        self.organization_id = Some(value);
        self
    }

    fn team(mut self, value: &'static str) -> Self {
        self.team_id = Some(value);
        self
    }

    fn project(mut self, value: &'static str) -> Self {
        self.project_id = Some(value);
        self
    }

    fn agent(mut self, value: &'static str) -> Self {
        self.agent_id = Some(value);
        self
    }

    fn service_account(mut self) -> Self {
        self.is_service_account = true;
        self
    }

    fn default_project(mut self, value: &'static str) -> Self {
        self.default_project_id = Some(value);
        self
    }
}

fn key_hash(plaintext: &str) -> String {
    Sha256::digest(plaintext.as_bytes())
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

/// 哨兵密钥集合：断言响应、日志、用量、拒绝记录不含任何明文或哈希（报错不打印值）。
struct SecretSet {
    plaintexts: Vec<String>,
    hashes: Vec<String>,
}

impl SecretSet {
    fn from_keys(keys: &[KeySpec]) -> Self {
        let plaintexts: Vec<String> = keys.iter().map(|key| key.plaintext.clone()).collect();
        let hashes: Vec<String> = plaintexts
            .iter()
            .map(|plaintext| key_hash(plaintext.as_str()))
            .collect();
        Self { plaintexts, hashes }
    }

    fn assert_absent(&self, label: &str, text: &str) {
        for (index, plaintext) in self.plaintexts.iter().enumerate() {
            assert!(
                !text.contains(plaintext.as_str()),
                "{label} 泄露了哨兵密钥明文（第 {} 把）",
                index + 1
            );
            assert!(
                !text.contains(self.hashes[index].as_str()),
                "{label} 泄露了哨兵密钥哈希（第 {} 把）",
                index + 1
            );
        }
    }

    fn assert_usage_identities_clean(&self, label: &str, rows: &HashMap<String, UsageIdentity>) {
        for identity in rows.values() {
            let text = format!(
                "{}|{}|{}|{}|{}|{}|{}|{}|{}|{}|{}",
                identity.tenant_id,
                identity.virtual_key_id,
                identity.subject_kind,
                identity.subject_id,
                identity.user_id.clone().unwrap_or_default(),
                identity.team_id.clone().unwrap_or_default(),
                identity.agent_id.clone().unwrap_or_default(),
                identity.org_id,
                identity.org_kind,
                identity.key_type,
                identity.key_project_id.clone().unwrap_or_default(),
            );
            self.assert_absent(label, &text);
        }
    }
}

fn assert_no_paths(label: &str, text: &str, paths: &[&Path]) {
    for path in paths {
        let raw = path.to_string_lossy();
        assert!(
            !raw.is_empty() && !text.contains(raw.as_ref()),
            "{label} 不得包含临时库/旁路路径"
        );
    }
}

async fn insert_key(pool: &SqlitePool, key: &KeySpec) {
    sqlx::query(
        "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, blocked, expires_at, user_id, organization_id, team_id, project_id, agent_id, is_service_account, default_project_id) VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13)",
    )
    .bind(key.id)
    .bind(key.tenant)
    .bind(key_hash(&key.plaintext))
    .bind(i64::from(key.enabled))
    .bind(i64::from(key.blocked))
    .bind(key.expires_at.as_deref())
    .bind(key.user_id)
    .bind(key.organization_id)
    .bind(key.team_id)
    .bind(key.project_id)
    .bind(key.agent_id)
    .bind(i64::from(key.is_service_account))
    .bind(key.default_project_id)
    .execute(pool)
    .await
    .expect("insert fixture key");
}

async fn exec_sql(pool: &SqlitePool, sql: &str) {
    sqlx::query(sqlx::AssertSqlSafe(sql))
        .execute(pool)
        .await
        .unwrap_or_else(|error| panic!("exec fixture sql failed: {error}; sql={sql}"));
}

/// 在持有型 WAL 写入连接上提交一条写入，并断言 `-wal` 非空且随提交增长。
async fn write_and_assert_wal_grows(pool: &SqlitePool, wal: &Path, sql: &str) {
    let before = file_len(wal);
    assert!(before > 0, "写入前 -wal 应已存在且非空");
    exec_sql(pool, sql).await;
    let after = file_len(wal);
    assert!(
        after > before,
        "提交后 -wal 应增长（before={before}, after={after}）"
    );
}

/// 在持有型 WAL 写入连接上插入一把新密钥并断言 `-wal` 增长。
async fn insert_key_and_assert_wal_grows(pool: &SqlitePool, wal: &Path, key: &KeySpec) {
    let before = file_len(wal);
    assert!(before > 0, "插入前 -wal 应已存在且非空");
    insert_key(pool, key).await;
    let after = file_len(wal);
    assert!(
        after > before,
        "新密钥提交后 -wal 应增长（before={before}, after={after}）"
    );
}

struct Gateway(TestGateway);

impl std::ops::Deref for Gateway {
    type Target = TestGateway;

    fn deref(&self) -> &TestGateway {
        &self.0
    }
}

impl std::ops::DerefMut for Gateway {
    fn deref_mut(&mut self) -> &mut TestGateway {
        &mut self.0
    }
}

impl Drop for Gateway {
    fn drop(&mut self) {
        let _ = self.0.child.kill();
        let _ = self.0.child.wait();
        let _ = fs::remove_file(&self.0.log_path);
    }
}

async fn spawn_gateway_for(upstream: &MockServer, keys_path: &Path, usage_path: &Path) -> Gateway {
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(ANTHROPIC_OK.as_bytes().to_vec(), "application/json"),
        )
        .mount(upstream)
        .await;
    let keys = keys_path.to_string_lossy().into_owned();
    let usage = usage_path.to_string_lossy().into_owned();
    let upstream_base = upstream.uri();
    let gw = spawn_gateway(
        &upstream_base,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys.as_str()),
            ("GATEWAY_USAGE_SINK", "sqlite"),
            ("GATEWAY_USAGE_SQLITE_PATH", usage.as_str()),
        ],
    )
    .await;
    Gateway(gw)
}

// ─── 请求与断言 ──────────────────────────────────────────────────────────────

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
enum Entry {
    Messages,
    Chat,
    Responses,
}

impl Entry {
    const INFERENCE: [Entry; 3] = [Entry::Messages, Entry::Chat, Entry::Responses];

    fn path(self) -> &'static str {
        match self {
            Entry::Messages => "/v1/messages",
            Entry::Chat => "/v1/chat/completions",
            Entry::Responses => "/v1/responses",
        }
    }

    fn expected_401_body(self) -> &'static str {
        match self {
            Entry::Messages => AUTH_ANTHROPIC_BODY,
            Entry::Chat | Entry::Responses => AUTH_OPENAI_BODY,
        }
    }
}

#[derive(Clone, Debug)]
struct Cred {
    authorization: Option<String>,
    api_key: Option<String>,
}

impl Cred {
    fn bearer(key: &str) -> Self {
        Self {
            authorization: Some(format!("Bearer {key}")),
            api_key: None,
        }
    }

    fn api_key(key: &str) -> Self {
        Self {
            authorization: None,
            api_key: Some(key.to_string()),
        }
    }

    /// 与网关 `masked_bearer_prefix` 同口径：仅 `Bearer `/`bearer ` 开头且 token 以 `agw-`
    /// 时保留前 14 字符加省略号；`x-api-key` 出示方式不记前缀。
    fn expected_key_prefix(&self) -> Option<String> {
        let raw = self.authorization.as_deref()?;
        let token = raw
            .strip_prefix("Bearer ")
            .or_else(|| raw.strip_prefix("bearer "))?;
        if !token.starts_with("agw-") {
            return None;
        }
        let short: String = token.chars().take(14).collect();
        Some(format!("{short}…"))
    }
}

struct Resp {
    status: u16,
    body: String,
    request_id: String,
    content_type: String,
}

fn http_client() -> reqwest::Client {
    reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .expect("build client")
}

async fn send(client: &reqwest::Client, entry: Entry, cred: &Cred, base: &str) -> Resp {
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
    };
    if let Some(authorization) = &cred.authorization {
        req = req.header("authorization", authorization);
    }
    if let Some(api_key) = &cred.api_key {
        req = req.header("x-api-key", api_key);
    }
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
        .map(str::to_string)
        .unwrap_or_default();
    let body = resp.text().await.unwrap_or_default();
    Resp {
        status,
        body,
        request_id,
        content_type,
    }
}

async fn upstream_count(upstream: &MockServer) -> usize {
    upstream.received_requests().await.expect("recorded").len()
}

async fn assert_allowed_request(
    client: &reqwest::Client,
    entry: Entry,
    cred: &Cred,
    gw: &TestGateway,
    upstream: &MockServer,
    secrets: &SecretSet,
    label: &str,
) -> Resp {
    let before = upstream_count(upstream).await;
    let resp = send(client, entry, cred, &gw.base).await;
    assert_eq!(
        resp.status, 200,
        "{label} {entry:?} 应 200，实际 {}",
        resp.status
    );
    assert!(
        !resp.request_id.is_empty(),
        "{label} {entry:?} 200 应带 x-request-id"
    );
    secrets.assert_absent(&format!("{label} {entry:?} 200 响应"), &resp.body);
    let after = upstream_count(upstream).await;
    assert_eq!(after, before + 1, "{label} {entry:?} 应恰好触达上游一次");
    resp
}

async fn assert_rejected_request(
    client: &reqwest::Client,
    entry: Entry,
    cred: &Cred,
    gw: &TestGateway,
    upstream: &MockServer,
    secrets: &SecretSet,
    expected_reason: &'static str,
) -> Resp {
    let before = upstream_count(upstream).await;
    let resp = send(client, entry, cred, &gw.base).await;
    assert_eq!(
        resp.status, 401,
        "{entry:?} 断链样本应 401（reason={expected_reason}），实际 {}",
        resp.status
    );
    assert_eq!(
        resp.body,
        entry.expected_401_body(),
        "{entry:?} 401 响应体必须逐字一致（reason={expected_reason}）"
    );
    assert!(
        resp.content_type.contains("application/json"),
        "{entry:?} 401 content-type 应为 JSON，实际 {}",
        resp.content_type
    );
    assert!(
        !resp.request_id.is_empty(),
        "{entry:?} 401 必须带 x-request-id（reason={expected_reason}）"
    );
    assert!(
        !resp.body.contains(expected_reason),
        "{entry:?} 401 响应不得泄露内部原因 {expected_reason}"
    );
    secrets.assert_absent(&format!("{entry:?} 401 响应"), &resp.body);
    let after = upstream_count(upstream).await;
    assert_eq!(
        after, before,
        "{entry:?} 断链拒绝不得新增上游请求（reason={expected_reason}）"
    );
    resp
}

// ─── 用量、拒绝记录与日志轮询 ────────────────────────────────────────────────

#[derive(Clone, Debug, PartialEq, Eq)]
struct UsageIdentity {
    tenant_id: String,
    virtual_key_id: String,
    subject_kind: String,
    subject_id: String,
    user_id: Option<String>,
    team_id: Option<String>,
    agent_id: Option<String>,
    org_id: String,
    org_kind: String,
    key_type: String,
    key_project_id: Option<String>,
}

#[allow(clippy::too_many_arguments)]
fn expected_identity(
    virtual_key_id: &str,
    subject_kind: &str,
    subject_id: &str,
    user_id: Option<&str>,
    team_id: Option<&str>,
    agent_id: Option<&str>,
    key_type: &str,
    key_project_id: Option<&str>,
) -> UsageIdentity {
    UsageIdentity {
        tenant_id: "t1".to_string(),
        virtual_key_id: virtual_key_id.to_string(),
        subject_kind: subject_kind.to_string(),
        subject_id: subject_id.to_string(),
        user_id: user_id.map(str::to_string),
        team_id: team_id.map(str::to_string),
        agent_id: agent_id.map(str::to_string),
        org_id: "o1".to_string(),
        org_kind: "internal".to_string(),
        key_type: key_type.to_string(),
        key_project_id: key_project_id.map(str::to_string),
    }
}

#[derive(Clone, Debug)]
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

async fn wait_rejected_rows(
    usage: &Path,
    expected: &HashSet<String>,
) -> HashMap<String, RejectedRow> {
    let deadline = Instant::now() + POLL_TIMEOUT;
    loop {
        if let Ok(pool) = open_read_only(usage).await {
            let rows = sqlx::query_as::<_, RejectedTuple>(
                "SELECT request_id, path, status_code, reason, detail, organization_id, key_prefix FROM rejected_requests",
            )
            .fetch_all(&pool)
            .await;
            pool.close().await;
            if let Ok(rows) = rows {
                if rows.len() >= expected.len() {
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
                    assert!(
                        expected.iter().all(|id| map.contains_key(id)),
                        "rejected_requests 缺少期望的 request_id（期望 {} 行，实际 {} 行）",
                        expected.len(),
                        map.len()
                    );
                    return map;
                }
            }
        }
        assert!(
            Instant::now() < deadline,
            "等待 rejected_requests 落盘超时（期望 {} 行）",
            expected.len()
        );
        tokio::time::sleep(POLL_INTERVAL).await;
    }
}

async fn read_usage_map_once(usage: &Path) -> Result<HashMap<String, UsageIdentity>, sqlx::Error> {
    let pool = open_read_only(usage).await?;
    let rows = sqlx::query(
        "SELECT request_id, tenant_id, virtual_key_id, subject_kind, subject_id, user_id, team_id, agent_id, org_id, org_kind, key_type, key_project_id FROM usage_events",
    )
    .fetch_all(&pool)
    .await;
    pool.close().await;
    let mut map = HashMap::new();
    for row in rows? {
        let request_id: String = row.get("request_id");
        let identity = UsageIdentity {
            tenant_id: row.get("tenant_id"),
            virtual_key_id: row.get("virtual_key_id"),
            subject_kind: row.get("subject_kind"),
            subject_id: row.get("subject_id"),
            user_id: row.get("user_id"),
            team_id: row.get("team_id"),
            agent_id: row.get("agent_id"),
            org_id: row.get("org_id"),
            org_kind: row.get("org_kind"),
            key_type: row.get("key_type"),
            key_project_id: row.get("key_project_id"),
        };
        map.insert(request_id, identity);
    }
    Ok(map)
}

async fn wait_usage_rows(
    usage: &Path,
    expected: &HashSet<String>,
) -> HashMap<String, UsageIdentity> {
    let deadline = Instant::now() + POLL_TIMEOUT;
    loop {
        if let Ok(map) = read_usage_map_once(usage).await {
            if expected.iter().all(|id| map.contains_key(id)) {
                return map;
            }
        }
        assert!(
            Instant::now() < deadline,
            "等待 usage_events 落盘超时（期望 {} 条）",
            expected.len()
        );
        tokio::time::sleep(POLL_INTERVAL).await;
    }
}

fn identity_reasons_once(log: &str) -> HashMap<String, String> {
    let mut map = HashMap::new();
    for line in log.lines() {
        let Ok(value) = serde_json::from_str::<Value>(line) else {
            continue;
        };
        if value.pointer("/fields/message").and_then(Value::as_str) != Some("identity rejected") {
            continue;
        }
        let Some(request_id) = value.pointer("/fields/request_id").and_then(Value::as_str) else {
            continue;
        };
        let Some(reason) = value.pointer("/fields/reason").and_then(Value::as_str) else {
            continue;
        };
        map.insert(request_id.to_string(), reason.to_string());
    }
    map
}

async fn wait_identity_reasons(
    gw: &TestGateway,
    expected: &HashSet<String>,
) -> HashMap<String, String> {
    let deadline = Instant::now() + POLL_TIMEOUT;
    loop {
        let log = read_log(gw).await;
        let map = identity_reasons_once(&log);
        if expected.iter().all(|id| map.contains_key(id)) {
            return map;
        }
        assert!(
            Instant::now() < deadline,
            "等待 identity rejected 日志超时（期望 {} 条）",
            expected.len()
        );
        tokio::time::sleep(POLL_INTERVAL).await;
    }
}

fn count_message_events(log: &str, message: &str) -> usize {
    log.lines()
        .filter_map(|line| serde_json::from_str::<Value>(line).ok())
        .filter(|value| value.pointer("/fields/message").and_then(Value::as_str) == Some(message))
        .count()
}

/// 轮询等到本次全部请求的观测行落盘，返回最终日志快照。
async fn wait_observation_count(gw: &TestGateway, expected: usize) -> String {
    let deadline = Instant::now() + POLL_TIMEOUT;
    loop {
        let log = read_log(gw).await;
        if count_message_events(&log, "request") >= expected {
            return log;
        }
        assert!(
            Instant::now() < deadline,
            "等待请求观测日志超时（期望 {expected} 条）"
        );
        tokio::time::sleep(POLL_INTERVAL).await;
    }
}

/// 用 SQLite 相对当前时刻生成时间戳，避免测试写死绝对日期。
async fn relative_timestamp(modifier: &str) -> String {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("memory sqlite");
    let sql = format!("SELECT strftime('%Y-%m-%dT%H:%M:%SZ','now','{modifier}')");
    let value = sqlx::query_scalar::<_, String>(sqlx::AssertSqlSafe(sql))
        .fetch_one(&pool)
        .await
        .expect("relative timestamp");
    pool.close().await;
    value
}

// ─── AC-1：WAL 库干净关闭、无旁路、目录可写 ──────────────────────────────────

#[tokio::test]
async fn ac1_clean_closed_wal_parses_five_key_types_like_rollback_journal() {
    let nonce = common::random_token();
    let cases: [(&'static str, KeySpec, UsageIdentity); 5] = [
        (
            "personal",
            KeySpec::new("k-personal", &nonce)
                .user("u1")
                .org("o1")
                .default_project("p1"),
            expected_identity(
                "k-personal",
                "person",
                "u1",
                Some("u1"),
                None,
                None,
                "personal",
                Some("p1"),
            ),
        ),
        (
            "team_member",
            KeySpec::new("k-team-member", &nonce)
                .user("u1")
                .team("tm1")
                .org("o1")
                .default_project("p1"),
            expected_identity(
                "k-team-member",
                "person",
                "u1",
                Some("u1"),
                Some("tm1"),
                None,
                "team_member",
                Some("p1"),
            ),
        ),
        (
            "team",
            KeySpec::new("k-team", &nonce)
                .team("tm1")
                .default_project("p1"),
            expected_identity(
                "k-team",
                "team",
                "tm1",
                None,
                Some("tm1"),
                None,
                "team",
                Some("p1"),
            ),
        ),
        (
            "service_account",
            KeySpec::new("k-service-account", &nonce)
                .team("tm1")
                .service_account()
                .default_project("p1"),
            expected_identity(
                "k-service-account",
                "team",
                "tm1",
                None,
                Some("tm1"),
                None,
                "service_account",
                Some("p1"),
            ),
        ),
        (
            "agent",
            KeySpec::new("k-agent", &nonce)
                .agent("a1")
                .org("o1")
                .default_project("p1"),
            expected_identity(
                "k-agent",
                "agent",
                "a1",
                None,
                None,
                Some("a1"),
                "agent",
                Some("p1"),
            ),
        ),
    ];
    let specs: Vec<KeySpec> = cases.iter().map(|(_, spec, _)| spec.clone()).collect();
    let secrets = SecretSet::from_keys(&specs);

    let wal_db = KeysDb::create(
        "aigateway-wal308-ac1-wal",
        JournalMode::Wal,
        SEED_AC1,
        &specs,
        false,
    )
    .await;
    let rb_db = KeysDb::create(
        "aigateway-wal308-ac1-rb",
        JournalMode::Rollback,
        SEED_AC1,
        &specs,
        false,
    )
    .await;

    // AC-1 前提：WAL 库干净关闭后无旁路文件、仍为 WAL 持久模式、目录可写；对照库为回滚日志模式。
    assert!(!wal_db.wal_path().exists(), "AC-1 WAL 库不得残留 -wal");
    assert!(!wal_db.shm_path().exists(), "AC-1 WAL 库不得残留 -shm");
    assert_eq!(header_mode(&wal_db.path), (2, 2), "AC-1 WAL 库头应为 WAL");
    let probe = probe_dir_write(&wal_db.dir.path).expect("AC-1 WAL 库目录必须可写");
    let _ = fs::remove_file(&probe);
    assert!(!rb_db.wal_path().exists(), "AC-1 对照库不得有 -wal");
    assert_eq!(
        header_mode(&rb_db.path),
        (1, 1),
        "AC-1 对照库头应为回滚日志模式"
    );

    let usage_wal_dir = TempDir::new("aigateway-wal308-ac1-usage-wal");
    let usage_wal = usage_wal_dir.path.join("usage.db");
    let usage_rb_dir = TempDir::new("aigateway-wal308-ac1-usage-rb");
    let usage_rb = usage_rb_dir.path.join("usage.db");
    let (upstream_wal, _) = mock_upstream().await;
    let (upstream_rb, _) = mock_upstream().await;
    let gw_wal = spawn_gateway_for(&upstream_wal, &wal_db.path, &usage_wal).await;
    let gw_rb = spawn_gateway_for(&upstream_rb, &rb_db.path, &usage_rb).await;
    let client = http_client();

    let mut pairs: Vec<(Entry, &'static str, String, String)> = Vec::new();
    let mut wal_expected_ids = HashSet::new();
    let mut rb_expected_ids = HashSet::new();
    for entry in Entry::INFERENCE {
        for (label, key, _) in &cases {
            let label: &'static str = label;
            let cred = match entry {
                Entry::Messages => Cred::bearer(&key.plaintext),
                Entry::Chat => Cred::api_key(&key.plaintext),
                Entry::Responses => Cred::bearer(&key.plaintext),
            };
            let resp_wal = assert_allowed_request(
                &client,
                entry,
                &cred,
                &gw_wal,
                &upstream_wal,
                &secrets,
                label,
            )
            .await;
            let resp_rb = assert_allowed_request(
                &client,
                entry,
                &cred,
                &gw_rb,
                &upstream_rb,
                &secrets,
                label,
            )
            .await;
            wal_expected_ids.insert(resp_wal.request_id.clone());
            rb_expected_ids.insert(resp_rb.request_id.clone());
            pairs.push((entry, label, resp_wal.request_id, resp_rb.request_id));
        }
    }

    let wal_usage_map = wait_usage_rows(&usage_wal, &wal_expected_ids).await;
    let rb_usage_map = wait_usage_rows(&usage_rb, &rb_expected_ids).await;
    assert_eq!(
        wal_usage_map.len(),
        wal_expected_ids.len(),
        "AC-1 WAL 库用量记录应与成功请求一一对应"
    );
    assert_eq!(
        rb_usage_map.len(),
        rb_expected_ids.len(),
        "AC-1 回滚日志库用量记录应与成功请求一一对应"
    );
    for (entry, label, wal_rid, rb_rid) in &pairs {
        let expected = &cases
            .iter()
            .find(|(case_label, _, _)| *case_label == *label)
            .expect("case")
            .2;
        let wal_identity = wal_usage_map
            .get(wal_rid)
            .unwrap_or_else(|| panic!("AC-1 WAL 库缺少用量记录 key={label} entry={entry:?}"));
        let rb_identity = rb_usage_map
            .get(rb_rid)
            .unwrap_or_else(|| panic!("AC-1 回滚日志库缺少用量记录 key={label} entry={entry:?}"));
        assert_eq!(
            wal_identity, expected,
            "AC-1 WAL 库用量身份字段 key={label} entry={entry:?}"
        );
        assert_eq!(
            rb_identity, expected,
            "AC-1 回滚日志库用量身份字段 key={label} entry={entry:?}"
        );
    }

    let log_wal = wait_observation_count(&gw_wal, pairs.len()).await;
    let log_rb = wait_observation_count(&gw_rb, pairs.len()).await;
    secrets.assert_absent("AC-1 WAL 库网关日志", &log_wal);
    secrets.assert_absent("AC-1 回滚日志库网关日志", &log_rb);
    assert_no_paths(
        "AC-1 WAL 库网关日志",
        &log_wal,
        &[&wal_db.path, &wal_db.dir.path, &usage_wal],
    );
    assert_no_paths(
        "AC-1 回滚日志库网关日志",
        &log_rb,
        &[&rb_db.path, &rb_db.dir.path, &usage_rb],
    );
    secrets.assert_usage_identities_clean("AC-1 WAL 库用量身份字段", &wal_usage_map);
    secrets.assert_usage_identities_clean("AC-1 回滚日志库用量身份字段", &rb_usage_map);
    assert_eq!(
        listening_count(&log_wal),
        1,
        "AC-1 WAL 库网关日志应只有一次 listening"
    );
    assert_eq!(
        listening_count(&log_rb),
        1,
        "AC-1 回滚日志库网关日志应只有一次 listening"
    );
}

fn listening_count(log: &str) -> usize {
    count_message_events(log, "listening")
}

// ─── AC-2：持有型写入方，最新提交免重启可见与失败关闭 ───────────────────────

#[tokio::test]
async fn ac2_held_wal_latest_commit_visible_without_restart_and_disable_fails_closed() {
    let nonce = common::random_token();
    let control = KeySpec::new("k-ac2-ctl", &nonce).user("u1").org("o1");
    let enable = KeySpec::new("k-ac2-enable", &nonce)
        .user("u1")
        .org("o1")
        .disabled();
    let member = KeySpec::new("k-ac2-member", &nonce)
        .user("u_mem")
        .team("tm1")
        .org("o1");
    let team = KeySpec::new("k-ac2-team", &nonce).team("tm1");
    let new_key = KeySpec::new("k-ac2-new", &nonce).user("u1").org("o1");
    let seeded = [
        control.clone(),
        enable.clone(),
        member.clone(),
        team.clone(),
    ];
    let secrets = SecretSet::from_keys(&[
        control.clone(),
        enable.clone(),
        member.clone(),
        team.clone(),
        new_key.clone(),
    ]);

    let mut db = KeysDb::create(
        "aigateway-wal308-ac2",
        JournalMode::Wal,
        SEED_AC2,
        &seeded,
        true,
    )
    .await;
    let wal = db.wal_path();
    let main_db = db.path.clone();
    let initial_wal = file_len(&wal);
    assert!(initial_wal > 0, "AC-2 持有型 WAL 夹具的 -wal 必须非空");
    let writer = db.writer.clone().expect("held writer pool");

    let usage_dir = TempDir::new("aigateway-wal308-ac2-usage");
    let usage = usage_dir.path.join("usage.db");
    let (upstream, _) = mock_upstream().await;
    let mut gw = spawn_gateway_for(&upstream, &db.path, &usage).await;
    let pid = gw.child.id();
    let client = http_client();

    let mut accepted: Vec<(Entry, &'static str, String, UsageIdentity)> = Vec::new();
    let mut accepted_ids = HashSet::new();
    let mut rejected: Vec<(Entry, &'static str, String)> = Vec::new();
    let mut rejected_ids = HashSet::new();

    // 初始对照：网关先于后续写入启动，读得到初始 WAL 夹具中的密钥。
    let resp = assert_allowed_request(
        &client,
        Entry::Messages,
        &Cred::bearer(&control.plaintext),
        &gw,
        &upstream,
        &secrets,
        "AC-2 初始对照",
    )
    .await;
    accepted_ids.insert(resp.request_id.clone());
    accepted.push((
        Entry::Messages,
        "k-ac2-ctl",
        resp.request_id,
        expected_identity(
            "k-ac2-ctl",
            "person",
            "u1",
            Some("u1"),
            None,
            None,
            "personal",
            None,
        ),
    ));

    // 新签发密钥：提交后下一请求立即 200，且提交只落在 -wal 未合并回主库。
    insert_key_and_assert_wal_grows(&writer, &wal, &new_key).await;
    let new_hash = key_hash(&new_key.plaintext);
    assert!(
        file_contains(&wal, new_hash.as_bytes()),
        "AC-2 新签发密钥的提交应位于 -wal"
    );
    assert!(
        !file_contains(&main_db, new_hash.as_bytes()),
        "AC-2 未 checkpoint 的提交不应出现在主库"
    );
    let resp = assert_allowed_request(
        &client,
        Entry::Chat,
        &Cred::api_key(&new_key.plaintext),
        &gw,
        &upstream,
        &secrets,
        "AC-2 新签发密钥免重启",
    )
    .await;
    accepted_ids.insert(resp.request_id.clone());
    accepted.push((
        Entry::Chat,
        "k-ac2-new",
        resp.request_id,
        expected_identity(
            "k-ac2-new",
            "person",
            "u1",
            Some("u1"),
            None,
            None,
            "personal",
            None,
        ),
    ));

    // 新启用密钥：停用态先 401，启用提交后下一请求立即 200。
    let enable_cred = Cred::bearer(&enable.plaintext);
    let resp = assert_rejected_request(
        &client,
        Entry::Responses,
        &enable_cred,
        &gw,
        &upstream,
        &secrets,
        "key_disabled",
    )
    .await;
    rejected_ids.insert(resp.request_id.clone());
    rejected.push((Entry::Responses, "key_disabled", resp.request_id));
    write_and_assert_wal_grows(
        &writer,
        &wal,
        "UPDATE virtual_keys SET enabled=1 WHERE id='k-ac2-enable'",
    )
    .await;
    let resp = assert_allowed_request(
        &client,
        Entry::Responses,
        &enable_cred,
        &gw,
        &upstream,
        &secrets,
        "AC-2 新启用密钥免重启",
    )
    .await;
    accepted_ids.insert(resp.request_id.clone());
    accepted.push((
        Entry::Responses,
        "k-ac2-enable",
        resp.request_id,
        expected_identity(
            "k-ac2-enable",
            "person",
            "u1",
            Some("u1"),
            None,
            None,
            "personal",
            None,
        ),
    ));

    // 停用成员关系：立即 401、零上游、无用量；恢复后立即 200。
    write_and_assert_wal_grows(
        &writer,
        &wal,
        "UPDATE organization_memberships SET enabled=0 WHERE user_id='u_mem' AND organization_id='o1'",
    )
    .await;
    let member_cred = Cred::bearer(&member.plaintext);
    let resp = assert_rejected_request(
        &client,
        Entry::Chat,
        &member_cred,
        &gw,
        &upstream,
        &secrets,
        "org_member_disabled",
    )
    .await;
    rejected_ids.insert(resp.request_id.clone());
    rejected.push((Entry::Chat, "org_member_disabled", resp.request_id));
    write_and_assert_wal_grows(
        &writer,
        &wal,
        "UPDATE organization_memberships SET enabled=1 WHERE user_id='u_mem' AND organization_id='o1'",
    )
    .await;
    let resp = assert_allowed_request(
        &client,
        Entry::Chat,
        &member_cred,
        &gw,
        &upstream,
        &secrets,
        "AC-2 恢复成员关系免重启",
    )
    .await;
    accepted_ids.insert(resp.request_id.clone());
    accepted.push((
        Entry::Chat,
        "k-ac2-member",
        resp.request_id,
        expected_identity(
            "k-ac2-member",
            "person",
            "u_mem",
            Some("u_mem"),
            Some("tm1"),
            None,
            "team_member",
            None,
        ),
    ));

    // 停用团队：立即 401、零上游、无用量；恢复后立即 200。
    write_and_assert_wal_grows(&writer, &wal, "UPDATE teams SET enabled=0 WHERE id='tm1'").await;
    let team_cred = Cred::api_key(&team.plaintext);
    let resp = assert_rejected_request(
        &client,
        Entry::Messages,
        &team_cred,
        &gw,
        &upstream,
        &secrets,
        "team_disabled",
    )
    .await;
    rejected_ids.insert(resp.request_id.clone());
    rejected.push((Entry::Messages, "team_disabled", resp.request_id));
    write_and_assert_wal_grows(&writer, &wal, "UPDATE teams SET enabled=1 WHERE id='tm1'").await;
    let resp = assert_allowed_request(
        &client,
        Entry::Messages,
        &team_cred,
        &gw,
        &upstream,
        &secrets,
        "AC-2 恢复团队免重启",
    )
    .await;
    accepted_ids.insert(resp.request_id.clone());
    accepted.push((
        Entry::Messages,
        "k-ac2-team",
        resp.request_id,
        expected_identity(
            "k-ac2-team",
            "team",
            "tm1",
            None,
            Some("tm1"),
            None,
            "team",
            None,
        ),
    ));

    // 写入方全程持有旁路文件，-wal 非空且增长。
    let final_wal = file_len(&wal);
    assert!(final_wal > initial_wal, "AC-2 -wal 应在全程持续增长");
    assert!(wal.is_file() && final_wal > 0, "AC-2 -wal 应存在且非空");
    assert!(db.shm_path().is_file(), "AC-2 -shm 应随写入方保留");

    // 网关全程未重启/未重载。
    assert_eq!(gw.child.id(), pid, "AC-2 网关进程号必须全程不变");
    assert!(
        gw.child.try_wait().expect("try_wait").is_none(),
        "AC-2 网关进程应仍在运行"
    );

    let rows = wait_rejected_rows(&usage, &rejected_ids).await;
    let reasons = wait_identity_reasons(&gw, &rejected_ids).await;
    assert_eq!(
        rows.len(),
        rejected_ids.len(),
        "AC-2 每次拒绝恰有一条被拒记录"
    );
    for (entry, reason, request_id) in &rejected {
        let row = rows
            .get(request_id)
            .unwrap_or_else(|| panic!("AC-2 缺少被拒记录 entry={entry:?}"));
        assert_eq!(row.reason, *reason, "AC-2 被拒记录 reason");
        assert_eq!(row.path, entry.path(), "AC-2 被拒记录 path");
        assert_eq!(row.status_code, 401, "AC-2 被拒记录 status_code");
        assert_eq!(
            row.detail.as_deref(),
            Some("authentication failed"),
            "AC-2 被拒记录 detail"
        );
        assert_eq!(row.organization_id, None, "AC-2 被拒记录 organization_id");
        assert_eq!(
            reasons.get(request_id).map(String::as_str),
            Some(*reason),
            "AC-2 identity rejected 日志 reason"
        );
    }
    let usage_map = wait_usage_rows(&usage, &accepted_ids).await;
    assert_eq!(
        usage_map.len(),
        accepted_ids.len(),
        "AC-2 成功请求与用量记录一一对应"
    );
    for (_, key_id, request_id, expected) in &accepted {
        let actual = usage_map
            .get(request_id)
            .unwrap_or_else(|| panic!("AC-2 缺少用量记录 key={key_id}"));
        assert_eq!(actual, expected, "AC-2 用量身份字段 key={key_id}");
    }
    for request_id in &rejected_ids {
        assert!(
            !usage_map.contains_key(request_id),
            "AC-2 被拒绝请求不得产生用量记录"
        );
    }

    let log = wait_observation_count(&gw, accepted.len() + rejected.len()).await;
    assert_eq!(
        listening_count(&log),
        1,
        "AC-2 日志只应有一次 listening（无重启/无重载）"
    );
    secrets.assert_absent("AC-2 网关日志", &log);
    assert_no_paths("AC-2 网关日志", &log, &[&db.path, &db.dir.path, &usage]);
    secrets.assert_usage_identities_clean("AC-2 用量身份字段", &usage_map);
    let rejected_text: String = rows
        .values()
        .flat_map(|row| {
            [
                row.path.clone(),
                row.reason.clone(),
                row.detail.clone().unwrap_or_default(),
                row.key_prefix.clone().unwrap_or_default(),
            ]
        })
        .collect::<Vec<_>>()
        .join("|");
    secrets.assert_absent("AC-2 拒绝记录", &rejected_text);

    drop(gw);
    drop(writer);
    db.close_writer().await;
}

// ─── AC-3：旁路齐全、目录只读 ────────────────────────────────────────────────

#[tokio::test]
async fn ac3_readonly_dir_with_present_wal_sidecars_parses_identity_or_skips_when_privileged() {
    let nonce = common::random_token();
    let key = KeySpec::new("k-ac3-member", &nonce)
        .user("u1")
        .team("tm1")
        .org("o1")
        .default_project("p1");
    let secrets = SecretSet::from_keys(std::slice::from_ref(&key));
    let mut db = KeysDb::create(
        "aigateway-wal308-ac3",
        JournalMode::Wal,
        SEED_AC1,
        std::slice::from_ref(&key),
        true,
    )
    .await;
    let wal = db.wal_path();
    let shm = db.shm_path();

    // 先确认 -wal/-shm 存在且可读，再把密钥库所在目录设为 0555。
    assert!(file_len(&wal) > 0, "AC-3 前提：-wal 必须存在且非空");
    assert!(shm.is_file(), "AC-3 前提：-shm 必须存在");
    for path in [&wal, &shm] {
        let mut file = fs::File::open(path).expect("AC-3 旁路文件必须可读");
        let mut byte = [0u8; 1];
        assert_eq!(
            file.read(&mut byte).expect("AC-3 读取旁路文件"),
            1,
            "AC-3 旁路文件应可读且非空"
        );
    }
    let wal_before = file_len(&wal);

    let usage_dir = TempDir::new("aigateway-wal308-ac3-usage");
    let usage = usage_dir.path.join("usage.db");
    let (upstream, _) = mock_upstream().await;

    let lock = ReadOnlyDir::lock(&db.dir.path);
    let mode = fs::metadata(&db.dir.path)
        .expect("stat locked dir")
        .permissions()
        .mode()
        & 0o777;
    assert_eq!(mode, 0o555, "AC-3 密钥库目录权限位应为 0555");

    // 权限生效自检：目录内创建探针。成功说明 root/特权下 0555 不生效 → 恢复权限、打印 SKIP、提前返回。
    match probe_dir_write(&db.dir.path) {
        Ok(probe) => {
            let _ = fs::remove_file(&probe);
            drop(lock);
            eprintln!(
                "SKIP: ac3_readonly_dir_with_present_wal_sidecars_parses_identity_or_skips_when_privileged 以 root/特权运行，0555 权限位不生效，已跳过只读目录断言"
            );
            db.close_writer().await;
            return;
        }
        Err(error) if error.kind() == ErrorKind::PermissionDenied => {
            eprintln!(
                "AC-3 permission probe: create denied (non-root), proceeding with readonly-dir assertions"
            );
        }
        Err(error) => panic!("AC-3 权限探针异常失败: {error}"),
    }

    let mut gw = spawn_gateway_for(&upstream, &db.path, &usage).await;
    let client = http_client();
    let resp = assert_allowed_request(
        &client,
        Entry::Messages,
        &Cred::bearer(&key.plaintext),
        &gw,
        &upstream,
        &secrets,
        "AC-3 只读目录",
    )
    .await;
    let expected = expected_identity(
        "k-ac3-member",
        "person",
        "u1",
        Some("u1"),
        Some("tm1"),
        None,
        "team_member",
        Some("p1"),
    );
    let expected_ids = HashSet::from([resp.request_id.clone()]);
    let usage_map = wait_usage_rows(&usage, &expected_ids).await;
    let actual = usage_map
        .get(&resp.request_id)
        .expect("AC-3 只读目录下应有用量记录");
    assert_eq!(actual, &expected, "AC-3 只读目录下用量身份字段");

    assert!(file_len(&wal) > 0, "AC-3 读取后 -wal 应仍然存在且非空");
    assert_eq!(
        file_len(&wal),
        wal_before,
        "AC-3 只读目录下读取不应改写或 checkpoint -wal"
    );
    assert!(shm.is_file(), "AC-3 读取后 -shm 应仍然存在");
    assert!(
        gw.child.try_wait().expect("try_wait").is_none(),
        "AC-3 网关应仍在运行"
    );

    let log = wait_observation_count(&gw, 1).await;
    assert_eq!(listening_count(&log), 1, "AC-3 日志应只有一次 listening");
    secrets.assert_absent("AC-3 网关日志", &log);
    assert_no_paths("AC-3 网关日志", &log, &[&db.path, &db.dir.path, &usage]);
    secrets.assert_usage_identities_clean("AC-3 用量身份字段", &usage_map);

    drop(gw);
    drop(lock);
    db.close_writer().await;
}

// ─── AC-4：断链失败关闭与恢复和回滚日志模式一致 ──────────────────────────────

struct PairRejection {
    entry: Entry,
    expected_reason: &'static str,
    expected_key_prefix: Option<String>,
    wal_rid: String,
    rb_rid: String,
}

struct PairAcceptance {
    key_id: &'static str,
    entry: Entry,
    expected: Option<UsageIdentity>,
    wal_rid: String,
    rb_rid: String,
}

#[allow(clippy::too_many_arguments)]
async fn reject_on_both(
    client: &reqwest::Client,
    entry: Entry,
    cred: &Cred,
    gw_wal: &TestGateway,
    wal_upstream: &MockServer,
    gw_rb: &TestGateway,
    rb_upstream: &MockServer,
    secrets: &SecretSet,
    expected_reason: &'static str,
    rejections: &mut Vec<PairRejection>,
) {
    let wal_resp = assert_rejected_request(
        client,
        entry,
        cred,
        gw_wal,
        wal_upstream,
        secrets,
        expected_reason,
    )
    .await;
    let rb_resp = assert_rejected_request(
        client,
        entry,
        cred,
        gw_rb,
        rb_upstream,
        secrets,
        expected_reason,
    )
    .await;
    assert_eq!(
        wal_resp.body, rb_resp.body,
        "AC-4 WAL 与回滚日志 401 响应体必须逐字一致 {entry:?} reason={expected_reason}"
    );
    rejections.push(PairRejection {
        entry,
        expected_reason,
        expected_key_prefix: cred.expected_key_prefix(),
        wal_rid: wal_resp.request_id,
        rb_rid: rb_resp.request_id,
    });
}

struct RecoverCase {
    key: KeySpec,
    reason: &'static str,
    off_sql: &'static str,
    on_sql: &'static str,
}

#[tokio::test]
async fn ac4_broken_chain_fail_closed_and_recovery_match_rollback_journal() {
    let nonce = common::random_token();
    let past = relative_timestamp("-1 day").await;

    let mut broken: Vec<(KeySpec, &'static str)> = vec![
        (
            KeySpec::new("k-owner-missing", &nonce).org("o1"),
            "key_owner_missing",
        ),
        (
            KeySpec::new("k-sa-user", &nonce)
                .user("u1")
                .team("tm1")
                .org("o1")
                .service_account(),
            "service_account_invalid",
        ),
        (
            KeySpec::new("k-sa-no-team", &nonce)
                .org("o1")
                .service_account(),
            "service_account_invalid",
        ),
        (
            KeySpec::new("k-sa-agent", &nonce)
                .team("tm1")
                .agent("a1")
                .org("o1")
                .service_account(),
            "service_account_invalid",
        ),
        (
            KeySpec::new("k-user-missing", &nonce)
                .user("u_missing")
                .org("o1"),
            "user_missing",
        ),
        (
            KeySpec::new("k-team-missing", &nonce)
                .user("u1")
                .team("tm_missing")
                .org("o1"),
            "team_missing",
        ),
        (
            KeySpec::new("k-project-missing", &nonce)
                .user("u1")
                .team("tm1")
                .project("p_missing")
                .org("o1"),
            "project_missing",
        ),
        (
            KeySpec::new("k-project-other-team", &nonce)
                .user("u1")
                .team("tm1")
                .project("p_other")
                .org("o1"),
            "project_team_mismatch",
        ),
        (
            KeySpec::new("k-project-no-team", &nonce)
                .user("u1")
                .project("p1")
                .org("o1"),
            "project_team_mismatch",
        ),
        (
            KeySpec::new("k-agent-missing", &nonce)
                .agent("a_missing")
                .org("o1"),
            "agent_missing",
        ),
        (
            KeySpec::new("k-team-free-no-org", &nonce).team("tm_free"),
            "organization_missing",
        ),
        (
            KeySpec::new("k-org-row-missing", &nonce)
                .user("u1")
                .org("o_missing"),
            "organization_missing",
        ),
        (
            KeySpec::new("k-org-team-mismatch", &nonce)
                .user("u1")
                .team("tm1")
                .org("o2"),
            "organization_team_mismatch",
        ),
        (
            KeySpec::new("k-org-kind-mixed", &nonce)
                .user("u1")
                .org("o_badkind"),
            "organization_kind_invalid",
        ),
        (
            KeySpec::new("k-org-kind-empty", &nonce)
                .user("u1")
                .org("o_emptykind"),
            "organization_kind_invalid",
        ),
        (
            KeySpec::new("k-user-disabled-status", &nonce)
                .user("u_disabled_status")
                .org("o1"),
            "user_disabled",
        ),
        (
            KeySpec::new("k-user-disabled-flag", &nonce)
                .user("u_disabled_flag")
                .org("o1"),
            "user_disabled",
        ),
        (
            KeySpec::new("k-org-member-missing", &nonce)
                .user("u_omissing")
                .org("o1"),
            "org_member_missing",
        ),
        (
            KeySpec::new("k-org-member-disabled", &nonce)
                .user("u_omdis")
                .org("o1"),
            "org_member_disabled",
        ),
        (
            KeySpec::new("k-team-member-missing", &nonce)
                .user("u1")
                .team("tm2")
                .org("o1"),
            "team_member_missing",
        ),
        (
            KeySpec::new("k-team-member-disabled", &nonce)
                .user("u_tm_dis")
                .team("tm1")
                .org("o1"),
            "team_member_disabled",
        ),
        (
            KeySpec::new("k-team-disabled", &nonce)
                .team("tm_dis")
                .org("o1"),
            "team_disabled",
        ),
        (
            KeySpec::new("k-project-disabled", &nonce)
                .user("u1")
                .team("tm1")
                .project("p_dis")
                .org("o1"),
            "project_disabled",
        ),
        (
            KeySpec::new("k-agent-disabled", &nonce)
                .agent("a_dis")
                .org("o1"),
            "agent_disabled",
        ),
        (
            KeySpec::new("k-agent-kill-switch", &nonce)
                .agent("a_kill")
                .org("o1"),
            "agent_disabled",
        ),
        (
            KeySpec::new("k-org-disabled", &nonce)
                .user("u_od")
                .org("o_dis"),
            "organization_disabled",
        ),
        (
            KeySpec::new("k-tenant-org", &nonce)
                .tenant("t2")
                .team("tm1"),
            "tenant_mismatch",
        ),
        (
            KeySpec::new("k-tenant-team", &nonce)
                .user("u1")
                .team("tm_t2")
                .org("o1"),
            "tenant_mismatch",
        ),
        (
            KeySpec::new("k-tenant-project", &nonce)
                .user("u1")
                .team("tm1")
                .project("p_t2")
                .org("o1"),
            "tenant_mismatch",
        ),
        (
            KeySpec::new("k-tenant-user", &nonce).user("u_t2").org("o1"),
            "tenant_mismatch",
        ),
        (
            KeySpec::new("k-tenant-agent", &nonce)
                .agent("a_t2")
                .org("o1"),
            "tenant_mismatch",
        ),
        (
            KeySpec::new("k-key-disabled", &nonce)
                .user("u1")
                .org("o1")
                .disabled(),
            "key_disabled",
        ),
        (
            KeySpec::new("k-key-blocked", &nonce)
                .user("u1")
                .org("o1")
                .blocked(),
            "key_blocked",
        ),
        (
            KeySpec::new("k-key-expired", &nonce)
                .user("u1")
                .org("o1")
                .expires(past),
            "key_expired",
        ),
        (
            KeySpec::new("k-key-expiry-invalid", &nonce)
                .user("u1")
                .org("o1")
                .expires("not-a-timestamp"),
            "key_expiry_invalid",
        ),
    ];
    let unknown_key = KeySpec::new("k-unknown", &nonce).user("u1").org("o1");
    broken.push((unknown_key.clone(), "unknown_key"));

    let allowed: [(KeySpec, UsageIdentity); 5] = [
        (
            KeySpec::new("k-ok-personal", &nonce)
                .user("u1")
                .org("o1")
                .default_project("p1"),
            expected_identity(
                "k-ok-personal",
                "person",
                "u1",
                Some("u1"),
                None,
                None,
                "personal",
                Some("p1"),
            ),
        ),
        (
            KeySpec::new("k-ok-team-member", &nonce)
                .user("u1")
                .team("tm1")
                .org("o1")
                .default_project("p1"),
            expected_identity(
                "k-ok-team-member",
                "person",
                "u1",
                Some("u1"),
                Some("tm1"),
                None,
                "team_member",
                Some("p1"),
            ),
        ),
        (
            KeySpec::new("k-ok-team", &nonce)
                .team("tm1")
                .default_project("p1"),
            expected_identity(
                "k-ok-team",
                "team",
                "tm1",
                None,
                Some("tm1"),
                None,
                "team",
                Some("p1"),
            ),
        ),
        (
            KeySpec::new("k-ok-service-account", &nonce)
                .team("tm1")
                .service_account()
                .default_project("p1"),
            expected_identity(
                "k-ok-service-account",
                "team",
                "tm1",
                None,
                Some("tm1"),
                None,
                "service_account",
                Some("p1"),
            ),
        ),
        (
            KeySpec::new("k-ok-agent", &nonce)
                .agent("a1")
                .org("o1")
                .default_project("p1"),
            expected_identity(
                "k-ok-agent",
                "agent",
                "a1",
                None,
                None,
                Some("a1"),
                "agent",
                Some("p1"),
            ),
        ),
    ];

    let recovery_cases = [
        RecoverCase {
            key: KeySpec::new("k-r1", &nonce).user("u_r1").org("o1"),
            reason: "user_disabled",
            off_sql: "UPDATE users SET enabled=0 WHERE id='u_r1'",
            on_sql: "UPDATE users SET enabled=1 WHERE id='u_r1'",
        },
        RecoverCase {
            key: KeySpec::new("k-r2", &nonce).user("u_r2").org("o1"),
            reason: "user_disabled",
            off_sql: "UPDATE users SET status='disabled' WHERE id='u_r2'",
            on_sql: "UPDATE users SET status='active' WHERE id='u_r2'",
        },
        RecoverCase {
            key: KeySpec::new("k-r3", &nonce).user("u_r3").org("o1"),
            reason: "org_member_missing",
            off_sql: "DELETE FROM organization_memberships WHERE user_id='u_r3' AND organization_id='o1'",
            on_sql: "INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_r3','o1',1)",
        },
        RecoverCase {
            key: KeySpec::new("k-r4", &nonce).user("u_r4").org("o1"),
            reason: "org_member_disabled",
            off_sql: "UPDATE organization_memberships SET enabled=0 WHERE user_id='u_r4' AND organization_id='o1'",
            on_sql: "UPDATE organization_memberships SET enabled=1 WHERE user_id='u_r4' AND organization_id='o1'",
        },
        RecoverCase {
            key: KeySpec::new("k-r5", &nonce)
                .user("u_r5")
                .team("tm1")
                .org("o1"),
            reason: "team_member_missing",
            off_sql: "DELETE FROM team_memberships WHERE team_id='tm1' AND user_id='u_r5'",
            on_sql: "INSERT INTO team_memberships (team_id, user_id, enabled) VALUES ('tm1','u_r5',1)",
        },
        RecoverCase {
            key: KeySpec::new("k-r6", &nonce)
                .user("u_r6")
                .team("tm1")
                .org("o1"),
            reason: "team_member_disabled",
            off_sql: "UPDATE team_memberships SET enabled=0 WHERE team_id='tm1' AND user_id='u_r6'",
            on_sql: "UPDATE team_memberships SET enabled=1 WHERE team_id='tm1' AND user_id='u_r6'",
        },
        RecoverCase {
            key: KeySpec::new("k-r7", &nonce).team("tm_r7"),
            reason: "team_disabled",
            off_sql: "UPDATE teams SET enabled=0 WHERE id='tm_r7'",
            on_sql: "UPDATE teams SET enabled=1 WHERE id='tm_r7'",
        },
        RecoverCase {
            key: KeySpec::new("k-r8", &nonce)
                .user("u_r8")
                .team("tm1")
                .project("p_r8")
                .org("o1"),
            reason: "project_disabled",
            off_sql: "UPDATE projects SET enabled=0 WHERE id='p_r8'",
            on_sql: "UPDATE projects SET enabled=1 WHERE id='p_r8'",
        },
        RecoverCase {
            key: KeySpec::new("k-r9", &nonce).agent("a_r9").org("o1"),
            reason: "agent_disabled",
            off_sql: "UPDATE agents SET enabled=0 WHERE id='a_r9'",
            on_sql: "UPDATE agents SET enabled=1 WHERE id='a_r9'",
        },
        RecoverCase {
            key: KeySpec::new("k-r10", &nonce).agent("a_r10").org("o1"),
            reason: "agent_disabled",
            off_sql: "UPDATE agents SET kill_switch=1 WHERE id='a_r10'",
            on_sql: "UPDATE agents SET kill_switch=0 WHERE id='a_r10'",
        },
        RecoverCase {
            key: KeySpec::new("k-r11", &nonce).user("u_r11").org("o_r11"),
            reason: "organization_disabled",
            off_sql: "UPDATE organizations SET enabled=0 WHERE id='o_r11'",
            on_sql: "UPDATE organizations SET enabled=1 WHERE id='o_r11'",
        },
    ];

    let mut inserted: Vec<KeySpec> = broken
        .iter()
        .filter(|(key, _)| key.id != "k-unknown")
        .map(|(key, _)| key.clone())
        .collect();
    inserted.extend(allowed.iter().map(|(key, _)| key.clone()));
    inserted.extend(recovery_cases.iter().map(|case| case.key.clone()));

    let mut all_key_specs: Vec<KeySpec> = broken.iter().map(|(key, _)| key.clone()).collect();
    all_key_specs.extend(allowed.iter().map(|(key, _)| key.clone()));
    all_key_specs.extend(recovery_cases.iter().map(|case| case.key.clone()));
    let secrets = SecretSet::from_keys(&all_key_specs);

    let mut wal_db = KeysDb::create(
        "aigateway-wal308-ac4-wal",
        JournalMode::Wal,
        SEED_AC4,
        &inserted,
        true,
    )
    .await;
    let mut rb_db = KeysDb::create(
        "aigateway-wal308-ac4-rb",
        JournalMode::Rollback,
        SEED_AC4,
        &inserted,
        true,
    )
    .await;
    let wal_path = wal_db.wal_path();
    assert!(file_len(&wal_path) > 0, "AC-4 持有型 WAL 的 -wal 必须非空");
    let marker = key_hash(&allowed[0].0.plaintext);
    assert!(
        file_contains(&wal_path, marker.as_bytes()),
        "AC-4 初始种子数据应位于 -wal"
    );
    assert!(
        !file_contains(&wal_db.path, marker.as_bytes()),
        "AC-4 未 checkpoint 的种子数据不应出现在主库"
    );
    let wal_writer = wal_db.writer.clone().expect("WAL writer pool");
    let rb_writer = rb_db.writer.clone().expect("rollback writer pool");

    let wal_usage_dir = TempDir::new("aigateway-wal308-ac4-usage-wal");
    let wal_usage = wal_usage_dir.path.join("usage.db");
    let rb_usage_dir = TempDir::new("aigateway-wal308-ac4-usage-rb");
    let rb_usage = rb_usage_dir.path.join("usage.db");
    let (wal_upstream, _) = mock_upstream().await;
    let (rb_upstream, _) = mock_upstream().await;
    let mut gw_wal = spawn_gateway_for(&wal_upstream, &wal_db.path, &wal_usage).await;
    let mut gw_rb = spawn_gateway_for(&rb_upstream, &rb_db.path, &rb_usage).await;
    let wal_pid = gw_wal.child.id();
    let rb_pid = gw_rb.child.id();
    let client = http_client();

    let mut rejections: Vec<PairRejection> = Vec::new();
    let mut acceptances: Vec<PairAcceptance> = Vec::new();
    let mut wal_accepted: HashSet<String> = HashSet::new();
    let mut rb_accepted: HashSet<String> = HashSet::new();

    // 断链样本：三推理入口 × 两种出示方式 × 两库。
    for (key, reason) in &broken {
        let reason: &'static str = reason;
        for entry in Entry::INFERENCE {
            for cred in [Cred::bearer(&key.plaintext), Cred::api_key(&key.plaintext)] {
                reject_on_both(
                    &client,
                    entry,
                    &cred,
                    &gw_wal,
                    &wal_upstream,
                    &gw_rb,
                    &rb_upstream,
                    &secrets,
                    reason,
                    &mut rejections,
                )
                .await;
            }
        }
    }

    // 五类有效对照：两库均 200、上游 +1、有用量且身份字段一致。
    for (key, expected) in &allowed {
        for entry in Entry::INFERENCE {
            for cred in [Cred::bearer(&key.plaintext), Cred::api_key(&key.plaintext)] {
                let wal_resp = assert_allowed_request(
                    &client,
                    entry,
                    &cred,
                    &gw_wal,
                    &wal_upstream,
                    &secrets,
                    key.id,
                )
                .await;
                let rb_resp = assert_allowed_request(
                    &client,
                    entry,
                    &cred,
                    &gw_rb,
                    &rb_upstream,
                    &secrets,
                    key.id,
                )
                .await;
                // 200 响应体由上游转码生成，含生成时刻时间戳（如 Responses 的 created_at），
                // 不跨请求逐字比较；一致性按状态码、上游计数与用量身份字段判定。
                wal_accepted.insert(wal_resp.request_id.clone());
                rb_accepted.insert(rb_resp.request_id.clone());
                acceptances.push(PairAcceptance {
                    key_id: key.id,
                    entry,
                    expected: Some(expected.clone()),
                    wal_rid: wal_resp.request_id,
                    rb_rid: rb_resp.request_id,
                });
            }
        }
    }

    // 停用与成员关系缺失类样本：两库先关闭 → 401，恢复提交后立即 200（WAL 不重启/不重载）。
    for case in &recovery_cases {
        write_and_assert_wal_grows(&wal_writer, &wal_path, case.off_sql).await;
        exec_sql(&rb_writer, case.off_sql).await;
        for entry in Entry::INFERENCE {
            let cred = match entry {
                Entry::Messages => Cred::bearer(&case.key.plaintext),
                Entry::Chat => Cred::api_key(&case.key.plaintext),
                Entry::Responses => Cred::bearer(&case.key.plaintext),
            };
            reject_on_both(
                &client,
                entry,
                &cred,
                &gw_wal,
                &wal_upstream,
                &gw_rb,
                &rb_upstream,
                &secrets,
                case.reason,
                &mut rejections,
            )
            .await;
        }
        write_and_assert_wal_grows(&wal_writer, &wal_path, case.on_sql).await;
        exec_sql(&rb_writer, case.on_sql).await;
        for entry in Entry::INFERENCE {
            let cred = match entry {
                Entry::Messages => Cred::bearer(&case.key.plaintext),
                Entry::Chat => Cred::api_key(&case.key.plaintext),
                Entry::Responses => Cred::bearer(&case.key.plaintext),
            };
            let wal_resp = assert_allowed_request(
                &client,
                entry,
                &cred,
                &gw_wal,
                &wal_upstream,
                &secrets,
                case.key.id,
            )
            .await;
            let rb_resp = assert_allowed_request(
                &client,
                entry,
                &cred,
                &gw_rb,
                &rb_upstream,
                &secrets,
                case.key.id,
            )
            .await;
            wal_accepted.insert(wal_resp.request_id.clone());
            rb_accepted.insert(rb_resp.request_id.clone());
            acceptances.push(PairAcceptance {
                key_id: case.key.id,
                entry,
                expected: None,
                wal_rid: wal_resp.request_id,
                rb_rid: rb_resp.request_id,
            });
        }
    }

    let wal_rej_ids: HashSet<String> = rejections.iter().map(|pair| pair.wal_rid.clone()).collect();
    let rb_rej_ids: HashSet<String> = rejections.iter().map(|pair| pair.rb_rid.clone()).collect();
    let wal_rows = wait_rejected_rows(&wal_usage, &wal_rej_ids).await;
    let rb_rows = wait_rejected_rows(&rb_usage, &rb_rej_ids).await;
    let wal_log_reasons = wait_identity_reasons(&gw_wal, &wal_rej_ids).await;
    let rb_log_reasons = wait_identity_reasons(&gw_rb, &rb_rej_ids).await;
    assert_eq!(
        wal_rows.len(),
        wal_rej_ids.len(),
        "AC-4 WAL 库每次拒绝恰有一条被拒记录"
    );
    assert_eq!(
        rb_rows.len(),
        rb_rej_ids.len(),
        "AC-4 回滚日志库每次拒绝恰有一条被拒记录"
    );
    for pair in &rejections {
        let wal_row = wal_rows
            .get(&pair.wal_rid)
            .unwrap_or_else(|| panic!("AC-4 WAL 库缺少被拒记录 entry={:?}", pair.entry));
        let rb_row = rb_rows
            .get(&pair.rb_rid)
            .unwrap_or_else(|| panic!("AC-4 回滚日志库缺少被拒记录 entry={:?}", pair.entry));
        assert_eq!(
            wal_row.reason.as_str(),
            pair.expected_reason,
            "AC-4 WAL 库被拒记录 reason（entry={:?}）",
            pair.entry
        );
        assert_eq!(
            rb_row.reason.as_str(),
            pair.expected_reason,
            "AC-4 回滚日志库被拒记录 reason（entry={:?}）",
            pair.entry
        );
        assert_eq!(
            wal_row.reason, rb_row.reason,
            "AC-4 两库被拒记录 reason 必须逐项相等"
        );
        assert_eq!(
            wal_log_reasons.get(&pair.wal_rid).map(String::as_str),
            Some(pair.expected_reason),
            "AC-4 WAL 库 identity rejected 日志 reason（entry={:?}）",
            pair.entry
        );
        assert_eq!(
            rb_log_reasons.get(&pair.rb_rid).map(String::as_str),
            Some(pair.expected_reason),
            "AC-4 回滚日志库 identity rejected 日志 reason（entry={:?}）",
            pair.entry
        );
        for (label, row) in [("WAL", wal_row), ("回滚日志", rb_row)] {
            assert_eq!(row.path, pair.entry.path(), "AC-4 {label} 被拒记录 path");
            assert_eq!(row.status_code, 401, "AC-4 {label} 被拒记录 status_code");
            assert_eq!(
                row.detail.as_deref(),
                Some("authentication failed"),
                "AC-4 {label} 被拒记录 detail"
            );
            assert_eq!(
                row.organization_id, None,
                "AC-4 {label} 被拒记录 organization_id"
            );
            assert_eq!(
                row.key_prefix, pair.expected_key_prefix,
                "AC-4 {label} 被拒记录 key_prefix"
            );
        }
    }

    let wal_usage_map = wait_usage_rows(&wal_usage, &wal_accepted).await;
    let rb_usage_map = wait_usage_rows(&rb_usage, &rb_accepted).await;
    assert_eq!(
        wal_usage_map.len(),
        wal_accepted.len(),
        "AC-4 WAL 库成功请求与用量记录一一对应"
    );
    assert_eq!(
        rb_usage_map.len(),
        rb_accepted.len(),
        "AC-4 回滚日志库成功请求与用量记录一一对应"
    );
    for request_id in &wal_rej_ids {
        assert!(
            !wal_usage_map.contains_key(request_id),
            "AC-4 WAL 库被拒请求不得产生用量记录"
        );
    }
    for request_id in &rb_rej_ids {
        assert!(
            !rb_usage_map.contains_key(request_id),
            "AC-4 回滚日志库被拒请求不得产生用量记录"
        );
    }
    for pair in &acceptances {
        let wal_identity = wal_usage_map.get(&pair.wal_rid).unwrap_or_else(|| {
            panic!(
                "AC-4 WAL 库缺少用量记录 key={} entry={:?}",
                pair.key_id, pair.entry
            )
        });
        let rb_identity = rb_usage_map.get(&pair.rb_rid).unwrap_or_else(|| {
            panic!(
                "AC-4 回滚日志库缺少用量记录 key={} entry={:?}",
                pair.key_id, pair.entry
            )
        });
        assert_eq!(
            wal_identity, rb_identity,
            "AC-4 两库用量身份字段必须逐项一致 key={} entry={:?}",
            pair.key_id, pair.entry
        );
        if let Some(expected) = &pair.expected {
            assert_eq!(
                wal_identity, expected,
                "AC-4 有效对照 WAL 库用量身份字段 key={}",
                pair.key_id
            );
            assert_eq!(
                rb_identity, expected,
                "AC-4 有效对照回滚日志库用量身份字段 key={}",
                pair.key_id
            );
        } else {
            assert_eq!(
                wal_identity.virtual_key_id, pair.key_id,
                "AC-4 恢复后用量 virtual_key_id"
            );
            assert_eq!(wal_identity.tenant_id, "t1", "AC-4 恢复后用量 tenant_id");
            assert!(
                !wal_identity.subject_kind.is_empty() && !wal_identity.subject_id.is_empty(),
                "AC-4 恢复后用量主体应完整"
            );
            assert_eq!(
                wal_identity.key_project_id, None,
                "AC-4 恢复用例未设置默认归属项目"
            );
        }
    }

    // 上游请求总数 = 成功请求数（被拒请求零上游，不硬编码全局计数）。
    assert_eq!(
        upstream_count(&wal_upstream).await,
        wal_accepted.len(),
        "AC-4 WAL 库上游请求总数应等于成功请求数"
    );
    assert_eq!(
        upstream_count(&rb_upstream).await,
        rb_accepted.len(),
        "AC-4 回滚日志库上游请求总数应等于成功请求数"
    );

    // 网关全程未重启/未重载；WAL 写入方全程持有旁路文件且 -wal 增长；对照库保持回滚日志模式。
    assert_eq!(gw_wal.child.id(), wal_pid, "AC-4 WAL 网关进程号必须不变");
    assert_eq!(gw_rb.child.id(), rb_pid, "AC-4 回滚日志网关进程号必须不变");
    assert!(
        gw_wal.child.try_wait().expect("try_wait").is_none(),
        "AC-4 WAL 网关应仍在运行"
    );
    assert!(
        gw_rb.child.try_wait().expect("try_wait").is_none(),
        "AC-4 回滚日志网关应仍在运行"
    );
    assert!(file_len(&wal_path) > 0, "AC-4 -wal 全程应存在且非空");
    assert_eq!(
        header_mode(&rb_db.path),
        (1, 1),
        "AC-4 回滚日志对照库在写入后仍为回滚日志模式"
    );

    let wal_log = wait_observation_count(&gw_wal, rejections.len() + acceptances.len()).await;
    let rb_log = wait_observation_count(&gw_rb, rejections.len() + acceptances.len()).await;
    assert_eq!(
        listening_count(&wal_log),
        1,
        "AC-4 WAL 网关日志应只有一次 listening（无重启/无重载）"
    );
    assert_eq!(
        listening_count(&rb_log),
        1,
        "AC-4 回滚日志网关日志应只有一次 listening（无重启/无重载）"
    );
    secrets.assert_absent("AC-4 WAL 库网关日志", &wal_log);
    secrets.assert_absent("AC-4 回滚日志库网关日志", &rb_log);
    assert_no_paths(
        "AC-4 WAL 库网关日志",
        &wal_log,
        &[&wal_db.path, &wal_db.dir.path, &wal_usage],
    );
    assert_no_paths(
        "AC-4 回滚日志库网关日志",
        &rb_log,
        &[&rb_db.path, &rb_db.dir.path, &rb_usage],
    );
    secrets.assert_usage_identities_clean("AC-4 WAL 库用量身份字段", &wal_usage_map);
    secrets.assert_usage_identities_clean("AC-4 回滚日志库用量身份字段", &rb_usage_map);
    let wal_rejected_text: String = wal_rows
        .values()
        .flat_map(|row| {
            [
                row.path.clone(),
                row.reason.clone(),
                row.detail.clone().unwrap_or_default(),
                row.key_prefix.clone().unwrap_or_default(),
            ]
        })
        .collect::<Vec<_>>()
        .join("|");
    let rb_rejected_text: String = rb_rows
        .values()
        .flat_map(|row| {
            [
                row.path.clone(),
                row.reason.clone(),
                row.detail.clone().unwrap_or_default(),
                row.key_prefix.clone().unwrap_or_default(),
            ]
        })
        .collect::<Vec<_>>()
        .join("|");
    secrets.assert_absent("AC-4 WAL 库拒绝记录", &wal_rejected_text);
    secrets.assert_absent("AC-4 回滚日志库拒绝记录", &rb_rejected_text);

    drop(gw_wal);
    drop(gw_rb);
    drop(wal_writer);
    drop(rb_writer);
    wal_db.close_writer().await;
    rb_db.close_writer().await;
}
