//! 议题 #282 AC-1 至 AC-4：未知 key 与既有部署都不回退（真实网关二进制 + 临时身份库 +
//! 临时用量库 + wiremock 假上游，配置边界用子进程黑盒启动）。
//!
//! 覆盖：
//! - AC-1：未声明密钥库（`GATEWAY_KEYS_STORE` 变量不存在）保持共享静态令牌行为：四入口
//!   （Anthropic Messages / OpenAI Chat / OpenAI Responses / 模型列表两种协议头）× 两种出示方式
//!   正/负向矩阵、错误/缺失/畸形/库密钥形状凭证 401 统一信封、上游零请求、零用量事件、观测行
//!   保留、拒绝记录 `reason=invalid_static_token`、无身份失败日志、无明文/哈希；只填
//!   `GATEWAY_KEYS_SQLITE_PATH`（有效库或不存在路径）仍为静态模式、路径不生效；
//! - AC-2：声明合法密钥库（含有效密钥库与表齐全空库）后，共享静态令牌在四入口 × 两出示方式
//!   全部 401、与未知密钥/伪造库密钥形状密钥响应逐字一致、上游零请求、零用量、不读请求体
//!   （非法 JSON、不支持 Content-Encoding、超限 Content-Length 仍 401）；库内有效密钥正常到达
//!   上游并产生用量；空库不回退静态模式；
//! - AC-3：未知密钥、伪造库密钥形状密钥与停用/封禁/到期密钥、共享静态令牌被拒响应逐字一致；
//!   缺失/畸形凭证拒绝且不重试另一出示方式（畸形 Authorization + 有效 x-api-key、错误
//!   Authorization + 有效 x-api-key 均拒绝）；按 `x-request-id` 串联响应头、身份失败日志
//!   （仅 request_id/reason）、`request_rejected` 日志、观测行与拒绝记录，原因可区分且不记录
//!   明文/哈希；
//! - AC-4：逐情形黑盒启动：未设置类型（静态行为、路径不生效）；显式空串、仅空白（空格/制表符）、
//!   不受支持取值（含大小写不符与唯一标记，不回显输入）、`sqlite` 缺/空白/制表符路径、`redis`
//!   与带首尾空白的 ` redis ` → 退出码 2、既有文案、不监听、不含路径或密钥材料；两种模式下
//!   `GATEWAY_TOKEN`、`DEEPSEEK_API_KEY` 仍必填；带首尾空白的 ` sqlite ` 与路径被 trim 后正常
//!   启动并按声明模式处理请求；启动摘要日志不含鉴权模式或密钥库字段。
//!
//! 夹具只用明显测试哨兵（`agw-282-*` 等），不读本机库/口令；临时目录在 Drop 自清；过期时间
//! 由 SQLite 按当前时刻相对生成，不写死绝对日期；随机端口 + `NO_PROXY`。

mod common;

use std::collections::{HashMap, HashSet};
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use common::{gateway_bin, mock_upstream, read_log, reserve_port, wait_healthy, TestGateway};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::SqlitePool;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use wiremock::matchers::method;
use wiremock::{Mock, MockServer, ResponseTemplate};

const ANTHROPIC_OK: &str = r#"{"id":"msg_282","type":"message","role":"assistant","model":"claude-x","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":10,"output_tokens":7}}"#;
const AUTH_ANTHROPIC_BODY: &str =
    r#"{"type":"error","error":{"type":"authentication_error","message":"invalid gateway token"}}"#;
const AUTH_OPENAI_BODY: &str = r#"{"error":{"message":"invalid gateway token","type":"authentication_error","param":null,"code":null}}"#;

const LOOPBACK_NO_PROXY: &[(&str, &str)] = &[
    ("NO_PROXY", "127.0.0.1,localhost"),
    ("no_proxy", "127.0.0.1,localhost"),
];

// ─── 临时目录与夹具 ──────────────────────────────────────────────────────────

/// 测试专用临时目录，`Drop` 时整目录删除（含 SQLite `-wal`/`-shm`/`-journal` 与日志文件）。
struct TempDir {
    path: PathBuf,
}

impl TempDir {
    fn new(prefix: &str) -> Self {
        let path = std::env::temp_dir().join(format!("{prefix}-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&path).expect("create temp dir");
        Self { path }
    }

    fn join(&self, name: &str) -> PathBuf {
        self.path.join(name)
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.path);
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

async fn open_ro(path: &Path) -> SqlitePool {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("open fixture db")
}

/// 用 SQLite 按当前时刻相对生成时间戳，避免测试写死绝对日期。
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

#[derive(Clone)]
struct LiteKey {
    id: &'static str,
    plaintext: &'static str,
    enabled: bool,
    blocked: bool,
    expires_at: Option<String>,
    user_id: Option<&'static str>,
    organization_id: Option<&'static str>,
}

impl LiteKey {
    fn new(id: &'static str, plaintext: &'static str) -> Self {
        Self {
            id,
            plaintext,
            enabled: true,
            blocked: false,
            expires_at: None,
            user_id: None,
            organization_id: None,
        }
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
}

const SEED_OK: &str = "
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o1','t1','internal',1);
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u1','t1',1,'active');
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u1','o1',1);
";

/// 建身份库（8 张必需表齐全；`seed` 为空串即表齐全的空库）。
async fn build_db(path: &Path, seed: &str, keys: &[LiteKey]) {
    let pool = open_rw(path).await;
    for ddl in [
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, blocked INTEGER NOT NULL DEFAULT 0, expires_at TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0)",
    ] {
        sqlx::query(ddl).execute(&pool).await.expect("create table");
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
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, blocked, expires_at, user_id, organization_id, team_id, project_id, agent_id, is_service_account) VALUES (?1,'t1',?2,?3,?4,?5,?6,?7,NULL,NULL,NULL,0)",
        )
        .bind(key.id)
        .bind(key_hash(key.plaintext))
        .bind(i64::from(key.enabled))
        .bind(i64::from(key.blocked))
        .bind(key.expires_at.as_deref())
        .bind(key.user_id)
        .bind(key.organization_id)
        .execute(&pool)
        .await
        .expect("insert key");
    }
    pool.close().await;
}

/// 用 `env_clear` 起真实网关子进程（环境完全显式，不继承宿主变量），等 `/healthz` 就绪。
async fn spawn_clean_gateway(
    dir: &TempDir,
    upstream_base: &str,
    gateway_token: &str,
    extra: &[(&str, &str)],
) -> TestGateway {
    let addr = reserve_port();
    let upstream_key = format!("agw282-upstream-key-{}", uuid::Uuid::new_v4().simple());
    let log_path = dir.join(&format!("gateway-{}.log", uuid::Uuid::new_v4().simple()));
    let log_file = std::fs::File::create(&log_path).expect("create gateway log file");
    let mut cmd = Command::new(gateway_bin());
    cmd.env_clear()
        .env("PATH", std::env::var("PATH").unwrap_or_default())
        .env("GATEWAY_LISTEN_ADDR", addr.to_string())
        .env("GATEWAY_UPSTREAM_BASE_URL", upstream_base)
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

async fn spawn_static_with_usage(
    dir: &TempDir,
    upstream_base: &str,
    static_token: &str,
) -> (PathBuf, TestGateway) {
    let usage_path = dir.join("usage.db");
    let usage_text = usage_path.to_string_lossy().into_owned();
    let gw = spawn_clean_gateway(
        dir,
        upstream_base,
        static_token,
        &[
            ("GATEWAY_USAGE_SINK", "sqlite"),
            ("GATEWAY_USAGE_SQLITE_PATH", usage_text.as_str()),
        ],
    )
    .await;
    (usage_path, gw)
}

async fn spawn_declared_with_usage(
    dir: &TempDir,
    upstream_base: &str,
    static_token: &str,
    keys_db: &Path,
    usage_db: &Path,
) -> TestGateway {
    let keys_text = keys_db.to_string_lossy().into_owned();
    let usage_text = usage_db.to_string_lossy().into_owned();
    spawn_clean_gateway(
        dir,
        upstream_base,
        static_token,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys_text.as_str()),
            ("GATEWAY_USAGE_SINK", "sqlite"),
            ("GATEWAY_USAGE_SQLITE_PATH", usage_text.as_str()),
        ],
    )
    .await
}

async fn mount_ok(upstream: &MockServer) {
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(ANTHROPIC_OK.as_bytes().to_vec(), "application/json"),
        )
        .mount(upstream)
        .await;
}

// ─── 四入口与出示方式 ────────────────────────────────────────────────────────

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
    const INFERENCE: [Entry; 3] = [Entry::Messages, Entry::Chat, Entry::Responses];

    fn path(self) -> &'static str {
        match self {
            Entry::Messages => "/v1/messages",
            Entry::Chat => "/v1/chat/completions",
            Entry::Responses => "/v1/responses",
            Entry::ModelsOpenAi | Entry::ModelsAnthropic => "/v1/models",
        }
    }

    fn is_inference(self) -> bool {
        matches!(self, Entry::Messages | Entry::Chat | Entry::Responses)
    }

    fn expected_401_body(self) -> &'static str {
        match self {
            Entry::Messages | Entry::ModelsAnthropic => AUTH_ANTHROPIC_BODY,
            Entry::Chat | Entry::Responses | Entry::ModelsOpenAi => AUTH_OPENAI_BODY,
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

    fn auth_only(value: &str) -> Self {
        Self {
            authorization: Some(value.to_string()),
            api_key: None,
        }
    }

    fn api_key(key: &str) -> Self {
        Self {
            authorization: None,
            api_key: Some(key.to_string()),
        }
    }

    fn both(authorization: impl Into<String>, api_key: &str) -> Self {
        Self {
            authorization: Some(authorization.into()),
            api_key: Some(api_key.to_string()),
        }
    }

    fn none() -> Self {
        Self {
            authorization: None,
            api_key: None,
        }
    }

    /// 与网关 `masked_bearer_prefix` 同口径：仅 `Bearer `/`bearer ` 开头且 token 以 `agw-`
    /// 时保留前 14 字符加省略号，其余为 NULL。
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

async fn send_full(
    entry: Entry,
    cred: &Cred,
    base: &str,
    body_override: Option<&str>,
    content_encoding: Option<&str>,
) -> (u16, String, Option<String>, String) {
    let client = reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .expect("build client");
    let default_body = match entry {
        Entry::Messages => Some(
            json!({"model":"claude-x","max_tokens":8,"messages":[{"role":"user","content":"hi"}]})
                .to_string(),
        ),
        Entry::Chat => Some(
            json!({"model":"deepseek-chat","messages":[{"role":"user","content":"hi"}]})
                .to_string(),
        ),
        Entry::Responses => Some(json!({"model":"gpt-5","input":"hi"}).to_string()),
        Entry::ModelsOpenAi | Entry::ModelsAnthropic => None,
    };
    let body = match body_override {
        Some(raw) => Some(raw.to_string()),
        None => default_body,
    };
    let mut req = match entry {
        Entry::Messages => client.post(format!("{base}/v1/messages")),
        Entry::Chat => client.post(format!("{base}/v1/chat/completions")),
        Entry::Responses => client.post(format!("{base}/v1/responses")),
        Entry::ModelsOpenAi | Entry::ModelsAnthropic => client.get(format!("{base}/v1/models")),
    };
    if entry == Entry::ModelsAnthropic {
        req = req.header("anthropic-version", "2023-06-01");
    }
    if let Some(encoding) = content_encoding {
        req = req.header("content-encoding", encoding);
    }
    if let Some(raw) = &body {
        req = req
            .header("content-type", "application/json")
            .body(raw.clone());
    }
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
        .map(str::to_string);
    let body = resp.text().await.unwrap_or_default();
    (status, body, request_id, content_type)
}

async fn send(entry: Entry, cred: &Cred, base: &str) -> (u16, String, Option<String>, String) {
    send_full(entry, cred, base, None, None).await
}

struct Rejection {
    request_id: String,
    entry: Entry,
    reason: &'static str,
    cred: Cred,
}

struct Allowed {
    request_id: String,
    entry: Entry,
}

async fn assert_rejected(
    entry: Entry,
    cred: Cred,
    gw: &TestGateway,
    upstream: &MockServer,
    reason: &'static str,
    forbidden: &[&str],
    rejections: &mut Vec<Rejection>,
) -> String {
    let before = upstream.received_requests().await.expect("recorded").len();
    let (status, body, request_id, content_type) = send(entry, &cred, &gw.base).await;
    assert_eq!(status, 401, "{entry:?} 应 401（reason={reason}）");
    assert_eq!(
        body,
        entry.expected_401_body(),
        "{entry:?} 同入口同协议 401 响应体必须逐字一致（reason={reason}）"
    );
    assert!(
        content_type.contains("application/json"),
        "{entry:?} 401 content-type 应为 JSON，实际 {content_type}"
    );
    let rid = request_id.unwrap_or_default();
    assert!(!rid.is_empty(), "{entry:?} 401 必须带 x-request-id");
    for secret in forbidden {
        assert!(
            !body.contains(secret),
            "{entry:?} 401 响应不得泄露 {secret}"
        );
    }
    assert!(
        !body.contains(reason),
        "{entry:?} 401 响应不得泄露内部原因 {reason}: {body}"
    );
    let after = upstream.received_requests().await.expect("recorded").len();
    assert_eq!(
        after, before,
        "{entry:?} 认证失败不得新增上游请求（reason={reason}）"
    );
    rejections.push(Rejection {
        request_id: rid,
        entry,
        reason,
        cred,
    });
    body
}

async fn assert_allowed(
    entry: Entry,
    cred: &Cred,
    gw: &TestGateway,
    upstream: &MockServer,
    label: &str,
    allowed: &mut Vec<Allowed>,
) -> String {
    let before = upstream.received_requests().await.expect("recorded").len();
    let (status, body, request_id, _) = send(entry, cred, &gw.base).await;
    assert_eq!(status, 200, "{label} {entry:?} 应放行: {body}");
    let after = upstream.received_requests().await.expect("recorded").len();
    if entry.is_inference() {
        assert_eq!(after, before + 1, "{label} {entry:?} 应恰好触达上游一次");
    } else {
        assert_eq!(after, before, "{label} {entry:?} 模型列表不触达上游");
        let parsed: Value = serde_json::from_str(&body).expect("models 响应应为 JSON");
        match entry {
            Entry::ModelsOpenAi => {
                assert_eq!(parsed["object"], "list", "OpenAI 模型列表协议形状");
                assert!(parsed["data"].is_array(), "OpenAI 模型列表 data 应为数组");
            }
            Entry::ModelsAnthropic => {
                assert!(
                    parsed["data"].is_array(),
                    "Anthropic 模型列表 data 应为数组"
                );
                assert_eq!(parsed["has_more"], false, "Anthropic 模型列表 has_more");
            }
            _ => unreachable!(),
        }
    }
    let rid = request_id.expect("成功响应应带 x-request-id");
    assert!(!rid.is_empty(), "{label} {entry:?} x-request-id 非空");
    allowed.push(Allowed {
        request_id: rid.clone(),
        entry,
    });
    rid
}

// ─── 观测、拒绝记录与日志核对 ────────────────────────────────────────────────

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

async fn wait_rejected_rows(usage: &Path, expected: usize) -> HashMap<String, RejectedRow> {
    let wait = Duration::from_secs(5);
    let deadline = Instant::now() + wait;
    loop {
        if let Ok(pool) = SqlitePoolOptions::new()
            .max_connections(1)
            .connect_with(SqliteConnectOptions::new().filename(usage))
            .await
        {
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

async fn settle_usage(usage: &Path, expected: i64) {
    if expected > 0 {
        let wait = Duration::from_secs(5);
        let deadline = Instant::now() + wait;
        loop {
            if let Ok(pool) = SqlitePoolOptions::new()
                .max_connections(1)
                .connect_with(SqliteConnectOptions::new().filename(usage))
                .await
            {
                let count = sqlx::query_scalar::<_, i64>("SELECT COUNT(*) FROM usage_events")
                    .fetch_one(&pool)
                    .await;
                pool.close().await;
                if let Ok(count) = count {
                    if count >= expected {
                        break;
                    }
                }
            }
            assert!(
                Instant::now() < deadline,
                "等待 usage_events 落盘超时（期望至少 {expected} 条）"
            );
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
    }
    // 给旁路队列与日志落盘留出稳定窗口（非时序断言）。
    tokio::time::sleep(Duration::from_millis(200)).await;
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
        .and_then(Value::as_object)
        .map(|fields| fields.keys().cloned().collect())
        .unwrap_or_default();
    keys.sort();
    keys
}

fn ms_present(v: &Value) -> bool {
    match v {
        Value::Number(_) => true,
        Value::String(s) => s.starts_with("Some("),
        _ => false,
    }
}

fn assert_ms_none(v: &Value, label: &str) {
    assert!(
        v.is_null() || v == "None",
        "{label}: 不应记录上游耗时，实际 {v}"
    );
}

fn assert_no_secret_material(text: &str, secrets: &[&str], label: &str) {
    for secret in secrets {
        assert!(!text.contains(secret), "{label} 不得含密钥明文 `{secret}`");
        let hash = key_hash(secret);
        assert!(!text.contains(&hash), "{label} 不得含密钥哈希");
    }
}

/// 逐请求核对：拒绝记录、身份失败日志、`request_rejected` 与观测行，且被拒请求零用量。
/// 返回用量记录 `(request_id, subject_kind, subject_id)` 供用例追加断言。
async fn verify_trace(
    rejections: &[Rejection],
    allowed: &[Allowed],
    log: &str,
    rows: &HashMap<String, RejectedRow>,
    usage_path: &Path,
    identity_log_expected: bool,
    expected_usage_events: usize,
) -> Vec<(String, Option<String>, Option<String>)> {
    assert_eq!(
        rows.len(),
        rejections.len(),
        "每个 401 恰好一条被拒记录（多出说明有请求被误记或漏记）"
    );
    let identity_events = json_events(log, "identity rejected");
    let rejection_events = json_events(log, "request_rejected");
    let observations = json_events(log, "request");
    let expected_obs_keys = vec![
        "first_byte_ms",
        "message",
        "outcome",
        "path",
        "request_id",
        "status",
        "stream",
        "total_ms",
        "upstream_ms",
    ];
    if !identity_log_expected {
        assert!(
            identity_events.is_empty(),
            "未声明（静态）模式不得发身份失败日志: {identity_events:?}"
        );
    }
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
            row.key_prefix,
            rejection.cred.expected_key_prefix(),
            "key_prefix 规则（仅 agw- 开头 Bearer 前 14 字符加省略号，其余 NULL）"
        );

        if identity_log_expected {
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
                "身份失败日志只含 request_id 与 reason"
            );
        }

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
        assert_ms_none(
            &observation["fields"]["upstream_ms"],
            "认证失败观测行 upstream_ms",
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
            expected_obs_keys,
            "请求观测行 8 字段（不含新增身份字段）"
        );
    }
    if identity_log_expected {
        assert_eq!(
            identity_events.len(),
            rejections.len(),
            "每次拒绝恰有一条身份失败日志"
        );
    }
    assert_eq!(
        rejection_events.len(),
        rejections.len(),
        "每次拒绝恰有一条 request_rejected 日志"
    );
    for allowed_item in allowed {
        let observation = observations
            .iter()
            .find(|event| {
                event.pointer("/fields/request_id").and_then(Value::as_str)
                    == Some(allowed_item.request_id.as_str())
            })
            .unwrap_or_else(|| {
                panic!(
                    "日志缺少放行请求的观测行 request_id={}",
                    allowed_item.request_id
                )
            });
        assert_eq!(
            observation
                .pointer("/fields/status")
                .and_then(Value::as_u64),
            Some(200),
            "放行观测行 status"
        );
        assert_eq!(
            observation.pointer("/fields/path").and_then(Value::as_str),
            Some(allowed_item.entry.path()),
            "放行观测行 path"
        );
        assert_eq!(
            observation
                .pointer("/fields/outcome")
                .and_then(Value::as_str),
            Some("Completed"),
            "放行观测行 outcome"
        );
        assert_eq!(
            field_keys(observation),
            expected_obs_keys,
            "放行请求观测行 8 字段"
        );
        if allowed_item.entry.is_inference() {
            assert!(
                ms_present(&observation["fields"]["upstream_ms"]),
                "到达上游的推理请求应记录 upstream_ms"
            );
        } else {
            assert_ms_none(&observation["fields"]["upstream_ms"], "模型列表不触达上游");
        }
    }
    assert_eq!(
        observations.len(),
        rejections.len() + allowed.len(),
        "每次请求恰好一条观测行"
    );

    let pool = open_ro(usage_path).await;
    let usage_rows: Vec<(String, Option<String>, Option<String>)> =
        sqlx::query_as("SELECT request_id, subject_kind, subject_id FROM usage_events")
            .fetch_all(&pool)
            .await
            .expect("read usage_events");
    pool.close().await;
    let rejected_ids: HashSet<&str> = rejections
        .iter()
        .map(|rejection| rejection.request_id.as_str())
        .collect();
    let allowed_inference_ids: HashSet<&str> = allowed
        .iter()
        .filter(|item| item.entry.is_inference())
        .map(|item| item.request_id.as_str())
        .collect();
    for (request_id, _, _) in &usage_rows {
        assert!(
            !rejected_ids.contains(request_id.as_str()),
            "被拒请求不得产生用量记录 request_id={request_id}"
        );
        assert!(
            allowed_inference_ids.contains(request_id.as_str()),
            "用量记录只应来自放行的推理请求 request_id={request_id}"
        );
    }
    assert_eq!(
        usage_rows.len(),
        expected_usage_events,
        "用量事件总数（静态模式恒 0；声明模式仅放行的推理请求）"
    );
    usage_rows
}

// ─── 启动配置边界夹具 ────────────────────────────────────────────────────────

struct StartupResult {
    exit_code: Option<i32>,
    stdout: String,
    stderr: String,
}

fn run_gateway_until_exit(env: &[(String, String)]) -> StartupResult {
    let mut child = Command::new(gateway_bin())
        .env_clear()
        .env("PATH", std::env::var("PATH").unwrap_or_default())
        .envs(
            env.iter()
                .map(|(key, value)| (key.as_str(), value.as_str())),
        )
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
                        "网关 10s 内未退出（本应拒绝启动）；env keys={:?}",
                        env.iter().map(|(k, _)| k.as_str()).collect::<Vec<_>>()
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

fn startup_env(token: &str, upstream_key: &str) -> Vec<(String, String)> {
    vec![
        ("GATEWAY_LISTEN_ADDR".into(), "127.0.0.1:0".into()),
        (
            "GATEWAY_UPSTREAM_BASE_URL".into(),
            "http://127.0.0.1:9".into(),
        ),
        ("GATEWAY_UPSTREAM_ALLOW_HTTP".into(), "1".into()),
        ("GATEWAY_TOKEN".into(), token.into()),
        ("DEEPSEEK_API_KEY".into(), upstream_key.into()),
    ]
}

fn env_with(mut env: Vec<(String, String)>, extra: &[(&str, &str)]) -> Vec<(String, String)> {
    for &(key, value) in extra {
        env.retain(|(existing, _)| existing.as_str() != key);
        env.push((key.to_string(), value.to_string()));
    }
    env
}

fn env_without(mut env: Vec<(String, String)>, omit: &[&str]) -> Vec<(String, String)> {
    env.retain(|(key, _)| !omit.contains(&key.as_str()));
    env
}

fn assert_refused(
    env: Vec<(String, String)>,
    expected_stderr: &str,
    forbidden: &[&str],
) -> StartupResult {
    let result = run_gateway_until_exit(&env);
    assert_eq!(
        result.exit_code,
        Some(2),
        "启动失败必须退出码 2；stderr={}",
        result.stderr
    );
    assert_eq!(
        result.stderr.trim_end(),
        expected_stderr,
        "stderr 必须只含既有文案 `{expected_stderr}`；实际 stderr={}",
        result.stderr
    );
    for value in forbidden {
        assert!(
            !result.stderr.contains(value),
            "stderr 不得含 `{value}`；实际 stderr={}",
            result.stderr
        );
        assert!(
            !result.stdout.contains(value),
            "stdout 不得含 `{value}`；实际 stdout={}",
            result.stdout
        );
    }
    assert!(
        !result.stderr.contains("listening") && !result.stdout.contains("listening"),
        "启动失败不得进入监听：stderr={} stdout={}",
        result.stderr,
        result.stdout
    );
    result
}

fn assert_startup_summary_has_no_mode(log: &str) {
    let startups = json_events(log, "startup");
    assert_eq!(startups.len(), 1, "应有且只有一条启动摘要日志");
    let summary = startups[0]
        .pointer("/fields/startup")
        .and_then(Value::as_str)
        .expect("启动摘要字段");
    assert!(
        summary.contains("GATEWAY_TOKEN=set") && summary.contains("DEEPSEEK_API_KEY=set"),
        "启动摘要仍只报告令牌已设置：{summary}"
    );
    for forbidden in [
        "keys_store",
        "GATEWAY_KEYS_STORE",
        "keys_sqlite",
        "auth_mode",
        "sqlite",
    ] {
        assert!(
            !summary.contains(forbidden),
            "启动摘要不得新增鉴权模式/密钥库字段 `{forbidden}`：{summary}"
        );
    }
}

// ─── AC-1：未声明密钥库保持静态令牌行为 ─────────────────────────────────────

#[tokio::test]
async fn ac1_unset_store_static_mode_matrix_preserves_behavior_zero_usage_and_no_leak() {
    let dir = TempDir::new("aigateway-mode282-ac1");
    let (upstream, base) = mock_upstream().await;
    let static_token = format!("static282-token-{}", uuid::Uuid::new_v4().simple());
    let (usage_path, gw) = spawn_static_with_usage(&dir, &base, &static_token).await;
    mount_ok(&upstream).await;

    let wrong = format!("agw-282-wrong-{}", uuid::Uuid::new_v4().simple());
    let shape_key = "agw-282-shape-key-0001";
    let unknown_plain = format!("unknown282-key-{}", uuid::Uuid::new_v4().simple());
    let forbidden = [
        static_token.as_str(),
        wrong.as_str(),
        shape_key,
        unknown_plain.as_str(),
    ];
    let mut rejections = Vec::new();
    let mut allowed = Vec::new();

    for entry in Entry::ALL {
        // 正向：共享静态令牌 Bearer / x-api-key / 小写 scheme / 合法 Bearer + 异值 x-api-key。
        for cred in [
            Cred::bearer(&static_token),
            Cred::api_key(&static_token),
            Cred::auth_only(&format!("bearer {static_token}")),
            Cred::both(format!("Bearer {static_token}"), "stale-x-api-key-282"),
        ] {
            assert_allowed(entry, &cred, &gw, &upstream, "AC-1 静态令牌", &mut allowed).await;
        }
        // 负向：错误令牌、库密钥形状凭证、缺失与畸形凭证、畸形 Authorization 不回退 x-api-key、
        // 错误 Bearer 不被有效 x-api-key 救回。
        let rejected_cases: Vec<(Cred, &'static str)> = vec![
            (Cred::bearer(&wrong), "invalid_static_token"),
            (Cred::api_key(&wrong), "invalid_static_token"),
            (Cred::bearer(shape_key), "invalid_static_token"),
            (Cred::api_key(shape_key), "invalid_static_token"),
            (Cred::none(), "invalid_static_token"),
            (
                Cred::auth_only(&format!("Basic {static_token}")),
                "invalid_static_token",
            ),
            (
                Cred::auth_only(&format!("Bearer  {static_token}")),
                "invalid_static_token",
            ),
            (Cred::auth_only("Bearer"), "invalid_static_token"),
            (Cred::auth_only("Bearer "), "invalid_static_token"),
            (Cred::api_key(""), "invalid_static_token"),
            (
                Cred::both(format!("Basic {static_token}"), &static_token),
                "invalid_static_token",
            ),
            (
                Cred::both(format!("Bearer  {static_token}"), &static_token),
                "invalid_static_token",
            ),
            (
                Cred::both(format!("Bearer {wrong}"), &static_token),
                "invalid_static_token",
            ),
        ];
        for (cred, reason) in rejected_cases {
            assert_rejected(
                entry,
                cred,
                &gw,
                &upstream,
                reason,
                &forbidden,
                &mut rejections,
            )
            .await;
        }
    }

    let rows = wait_rejected_rows(&usage_path, rejections.len()).await;
    settle_usage(&usage_path, 0).await;
    let log = read_log(&gw).await;
    // 静态模式零用量事件：即使有成功请求也不产 UsageFact。
    verify_trace(&rejections, &allowed, &log, &rows, &usage_path, false, 0).await;
    assert!(
        !log.contains("\"usage_fact\""),
        "静态模式不得出现 UsageFact 日志: {log}"
    );
    assert_startup_summary_has_no_mode(&log);
    assert_eq!(
        upstream.received_requests().await.expect("recorded").len(),
        Entry::INFERENCE.len() * 4,
        "仅三推理入口 × 4 个正向凭证到达上游"
    );
    assert_no_secret_material(&log, &forbidden, "网关日志");
    let rows_text: String = rows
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
    assert_no_secret_material(&rows_text, &forbidden, "拒绝记录");
}

#[tokio::test]
async fn ac1_path_only_without_store_stays_static_and_path_not_effective() {
    let dir = TempDir::new("aigateway-mode282-pathonly");
    let db_key = "agw-282-db-valid-0001";
    let db_path = dir.join("ignored-keys.db");
    build_db(
        &db_path,
        SEED_OK,
        &[LiteKey::new("k-valid", db_key).user("u1").org("o1")],
    )
    .await;
    let missing_path = dir.join("missing-subdir").join("keys.db");

    for (case, path) in [("有效身份库路径", &db_path), ("不存在路径", &missing_path)] {
        let (upstream, base) = mock_upstream().await;
        let static_token = format!("static282-pathonly-{}", uuid::Uuid::new_v4().simple());
        let usage_path = dir.join(&format!("usage-{}.db", uuid::Uuid::new_v4().simple()));
        let path_text = path.to_string_lossy().into_owned();
        let usage_text = usage_path.to_string_lossy().into_owned();
        let gw = spawn_clean_gateway(
            &dir,
            &base,
            &static_token,
            &[
                ("GATEWAY_KEYS_SQLITE_PATH", path_text.as_str()),
                ("GATEWAY_USAGE_SINK", "sqlite"),
                ("GATEWAY_USAGE_SQLITE_PATH", usage_text.as_str()),
            ],
        )
        .await;
        mount_ok(&upstream).await;

        let unknown = format!("unknown282-pathonly-{}", uuid::Uuid::new_v4().simple());
        let forbidden = [static_token.as_str(), db_key, unknown.as_str()];
        let mut rejections = Vec::new();
        let mut allowed = Vec::new();
        for entry in Entry::ALL {
            for cred in [Cred::bearer(&static_token), Cred::api_key(&static_token)] {
                assert_allowed(
                    entry,
                    &cred,
                    &gw,
                    &upstream,
                    &format!("AC-1 仅填路径（{case}）"),
                    &mut allowed,
                )
                .await;
            }
            for (cred, reason) in [
                (Cred::bearer(db_key), "invalid_static_token"),
                (Cred::api_key(db_key), "invalid_static_token"),
                (Cred::bearer(&unknown), "invalid_static_token"),
            ] {
                assert_rejected(
                    entry,
                    cred,
                    &gw,
                    &upstream,
                    reason,
                    &forbidden,
                    &mut rejections,
                )
                .await;
            }
        }
        let rows = wait_rejected_rows(&usage_path, rejections.len()).await;
        settle_usage(&usage_path, 0).await;
        let log = read_log(&gw).await;
        verify_trace(&rejections, &allowed, &log, &rows, &usage_path, false, 0).await;
        assert_startup_summary_has_no_mode(&log);
        assert_no_secret_material(&log, &forbidden, &format!("{case} 日志"));
        let rows_text: String = rows
            .values()
            .map(|row| format!("{}|{}", row.path, row.reason))
            .collect::<Vec<_>>()
            .join("|");
        assert_no_secret_material(&rows_text, &forbidden, &format!("{case} 拒绝记录"));
        drop(gw);
        drop(upstream);
    }
}

// ─── AC-2：声明密钥库后共享静态令牌不再通过 ──────────────────────────────────

async fn raw_post_huge_content_length(
    addr: SocketAddr,
    entry: Entry,
    key: &str,
) -> (u16, String, Option<String>) {
    let mut stream = tokio::net::TcpStream::connect(addr)
        .await
        .expect("connect gateway");
    let head = format!(
        "POST {} HTTP/1.1\r\nhost: {}\r\ncontent-type: application/json\r\ncontent-length: 67108865\r\nauthorization: Bearer {key}\r\nconnection: close\r\n\r\n",
        entry.path(),
        addr
    );
    stream
        .write_all(head.as_bytes())
        .await
        .expect("write request head");
    let mut buf = Vec::new();
    let mut header_end: Option<usize> = None;
    let mut content_length: Option<usize> = None;
    let wait = Duration::from_secs(5);
    let deadline = tokio::time::Instant::now() + wait;
    let mut chunk = [0u8; 4096];
    loop {
        if header_end.is_none() {
            if let Some(pos) = buf.windows(4).position(|window| window == b"\r\n\r\n") {
                header_end = Some(pos + 4);
                let head_text = String::from_utf8_lossy(&buf[..pos]).to_ascii_lowercase();
                content_length = head_text.lines().find_map(|line| {
                    line.strip_prefix("content-length:")
                        .and_then(|value| value.trim().parse::<usize>().ok())
                });
            }
        }
        if let (Some(end), Some(length)) = (header_end, content_length) {
            if buf.len() >= end + length {
                break;
            }
        }
        match tokio::time::timeout_at(deadline, stream.read(&mut chunk)).await {
            Ok(Ok(0)) => break,
            Ok(Ok(n)) => buf.extend_from_slice(&chunk[..n]),
            Ok(Err(error)) => panic!("读取原始响应失败: {error}"),
            Err(_) => panic!(
                "网关 5s 内未返回 401（疑似等请求体读完才鉴权）；已读 {} 字节",
                buf.len()
            ),
        }
    }
    let end = header_end.expect("响应头应已到达");
    let head_text = String::from_utf8_lossy(&buf[..end]).to_string();
    let body = String::from_utf8_lossy(&buf[end..]).to_string();
    let status = head_text
        .lines()
        .next()
        .and_then(|line| line.split_whitespace().nth(1))
        .and_then(|code| code.parse::<u16>().ok())
        .unwrap_or(0);
    let request_id = head_text.lines().find_map(|line| {
        let lower = line.to_ascii_lowercase();
        lower
            .strip_prefix("x-request-id:")
            .map(|value| value.trim().to_string())
    });
    (status, body, request_id)
}

#[tokio::test]
async fn ac2_declared_store_rejects_shared_static_token_like_unknown_across_entries_and_presentations(
) {
    let dir = TempDir::new("aigateway-mode282-ac2");
    let past = relative_timestamp("-1 day").await;
    let valid_key = "agw-282-valid-0001";
    let disabled_key = "agw-282-disabled-0001";
    let blocked_key = "agw-282-blocked-0001";
    let expired_key = "agw-282-expired-0001";
    let keys_db = dir.join("keys.db");
    build_db(
        &keys_db,
        SEED_OK,
        &[
            LiteKey::new("k-valid", valid_key).user("u1").org("o1"),
            LiteKey::new("k-disabled", disabled_key)
                .user("u1")
                .org("o1")
                .disabled(),
            LiteKey::new("k-blocked", blocked_key)
                .user("u1")
                .org("o1")
                .blocked(),
            LiteKey::new("k-expired", expired_key)
                .user("u1")
                .org("o1")
                .expires(past),
        ],
    )
    .await;

    let (upstream, base) = mock_upstream().await;
    let shared = format!("static282-shared-{}", uuid::Uuid::new_v4().simple());
    let unknown = format!("unknown282-key-{}", uuid::Uuid::new_v4().simple());
    let forged = "agw-282-forged-key-0001";
    let usage_path = dir.join("usage.db");
    let gw = spawn_declared_with_usage(&dir, &base, &shared, &keys_db, &usage_path).await;
    mount_ok(&upstream).await;

    let forbidden = [
        shared.as_str(),
        unknown.as_str(),
        forged,
        valid_key,
        disabled_key,
        blocked_key,
        expired_key,
    ];
    let mut rejections = Vec::new();
    let mut allowed = Vec::new();

    for entry in Entry::ALL {
        let mut bodies = HashSet::new();
        // 共享静态令牌、未知密钥、伪造库密钥形状密钥 × 两出示方式：统一拒绝、逐字一致。
        for key in [shared.as_str(), unknown.as_str(), forged] {
            for cred in [Cred::bearer(key), Cred::api_key(key)] {
                let body = assert_rejected(
                    entry,
                    cred,
                    &gw,
                    &upstream,
                    "unknown_key",
                    &forbidden,
                    &mut rejections,
                )
                .await;
                bodies.insert(body);
            }
        }
        assert_eq!(
            bodies.len(),
            1,
            "{entry:?} 共享静态令牌/未知密钥/伪造密钥响应体必须逐字一致"
        );
        // 对照：库内有效密钥正常放行并到达上游。
        for cred in [Cred::bearer(valid_key), Cred::api_key(valid_key)] {
            assert_allowed(
                entry,
                &cred,
                &gw,
                &upstream,
                "AC-2 库内有效密钥",
                &mut allowed,
            )
            .await;
        }
    }

    // 不读请求体：非法 JSON、不支持的 Content-Encoding 与超限 Content-Length 均在鉴权处 401，
    // 不会先返回 400 / 415 / 413。
    for entry in Entry::INFERENCE {
        // 非法 JSON。
        let before = upstream.received_requests().await.expect("recorded").len();
        let (status, body, request_id, content_type) = send_full(
            entry,
            &Cred::bearer(&shared),
            &gw.base,
            Some("{this is not valid json"),
            None,
        )
        .await;
        assert_eq!(status, 401, "{entry:?} 非法请求体不应改变 401 鉴权结果");
        assert_eq!(
            body,
            entry.expected_401_body(),
            "{entry:?} 非法请求体 401 信封"
        );
        assert!(content_type.contains("application/json"));
        assert_eq!(
            upstream.received_requests().await.expect("recorded").len(),
            before,
            "{entry:?} 非法请求体不得触达上游"
        );
        rejections.push(Rejection {
            request_id: request_id.expect("非法请求体 401 应带 x-request-id"),
            entry,
            reason: "unknown_key",
            cred: Cred::bearer(&shared),
        });

        // 不支持的 Content-Encoding（若先读体会得到 415）。
        let before = upstream.received_requests().await.expect("recorded").len();
        let (status, body, request_id, content_type) = send_full(
            entry,
            &Cred::bearer(&shared),
            &gw.base,
            Some("not-a-compressed-body"),
            Some("br"),
        )
        .await;
        assert_eq!(status, 401, "{entry:?} 不支持的 Content-Encoding 应先 401");
        assert_eq!(
            body,
            entry.expected_401_body(),
            "{entry:?} 编码探测 401 信封"
        );
        assert!(content_type.contains("application/json"));
        assert_eq!(
            upstream.received_requests().await.expect("recorded").len(),
            before,
            "{entry:?} 编码探测不得触达上游"
        );
        rejections.push(Rejection {
            request_id: request_id.expect("编码探测 401 应带 x-request-id"),
            entry,
            reason: "unknown_key",
            cred: Cred::bearer(&shared),
        });

        // 超限 Content-Length（若先做 body 上限预检会得到 413）。
        let before = upstream.received_requests().await.expect("recorded").len();
        let (status, body, request_id) =
            raw_post_huge_content_length(gw.addr, entry, &shared).await;
        assert_eq!(
            status, 401,
            "{entry:?} 超限 Content-Length 应先 401（不读体）"
        );
        assert_eq!(
            body,
            entry.expected_401_body(),
            "{entry:?} 超限请求体 401 信封"
        );
        let rid = request_id.expect("超限请求体 401 应带 x-request-id");
        assert!(!rid.is_empty());
        assert_eq!(
            upstream.received_requests().await.expect("recorded").len(),
            before,
            "{entry:?} 超限请求体不得触达上游"
        );
        rejections.push(Rejection {
            request_id: rid,
            entry,
            reason: "unknown_key",
            cred: Cred::bearer(&shared),
        });
    }

    let rows = wait_rejected_rows(&usage_path, rejections.len()).await;
    let allowed_inference = allowed
        .iter()
        .filter(|item| item.entry.is_inference())
        .count();
    settle_usage(&usage_path, allowed_inference as i64).await;
    let log = read_log(&gw).await;
    let usage_rows = verify_trace(
        &rejections,
        &allowed,
        &log,
        &rows,
        &usage_path,
        true,
        allowed_inference,
    )
    .await;
    assert_eq!(
        usage_rows.len(),
        allowed_inference,
        "仅放行的有效密钥推理请求产生用量"
    );
    for (_, subject_kind, subject_id) in &usage_rows {
        assert_eq!(subject_kind.as_deref(), Some("person"));
        assert_eq!(subject_id.as_deref(), Some("u1"));
    }

    // 共享静态令牌与未知密钥的拒绝记录除 request_id/ts 外逐字段一致（均无 agw- 前缀）。
    for entry in Entry::ALL {
        for presentation in 0..2 {
            // 每个入口先压入 3 个密钥 × 2 出示方式；共享令牌 index 0，未知密钥 index 2。
            let entry_base = rejections
                .iter()
                .position(|rejection| rejection.entry == entry)
                .expect("entry 存在");
            let index_for_key = entry_base + presentation; // 共享静态令牌
            let unknown_index = entry_base + 2 + presentation; // 未知密钥
            let shared_row = rows
                .get(&rejections[index_for_key].request_id)
                .expect("共享静态令牌被拒记录");
            let unknown_row = rows
                .get(&rejections[unknown_index].request_id)
                .expect("未知密钥被拒记录");
            assert_eq!(shared_row.path, unknown_row.path);
            assert_eq!(shared_row.status_code, unknown_row.status_code);
            assert_eq!(shared_row.reason, unknown_row.reason);
            assert_eq!(shared_row.detail, unknown_row.detail);
            assert_eq!(shared_row.organization_id, unknown_row.organization_id);
            assert_eq!(shared_row.key_prefix, unknown_row.key_prefix);
            assert_eq!(shared_row.reason, "unknown_key");
        }
    }

    assert_no_secret_material(&log, &forbidden, "网关日志");
    let rows_text: String = rows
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
    assert_no_secret_material(&rows_text, &forbidden, "拒绝记录");
}

#[tokio::test]
async fn ac2_declared_empty_store_rejects_static_token_and_unknown_without_fallback() {
    let dir = TempDir::new("aigateway-mode282-empty");
    let keys_db = dir.join("empty-keys.db");
    build_db(&keys_db, "", &[]).await;

    let (upstream, base) = mock_upstream().await;
    let shared = format!("static282-empty-{}", uuid::Uuid::new_v4().simple());
    let unknown = format!("unknown282-empty-{}", uuid::Uuid::new_v4().simple());
    let usage_path = dir.join("usage.db");
    let gw = spawn_declared_with_usage(&dir, &base, &shared, &keys_db, &usage_path).await;
    mount_ok(&upstream).await;

    let forbidden = [shared.as_str(), unknown.as_str()];
    let mut rejections = Vec::new();
    for entry in Entry::ALL {
        let mut bodies = HashSet::new();
        for key in [shared.as_str(), unknown.as_str()] {
            for cred in [Cred::bearer(key), Cred::api_key(key)] {
                let body = assert_rejected(
                    entry,
                    cred,
                    &gw,
                    &upstream,
                    "unknown_key",
                    &forbidden,
                    &mut rejections,
                )
                .await;
                bodies.insert(body);
            }
        }
        assert_eq!(
            bodies.len(),
            1,
            "{entry:?} 空库下共享静态令牌与未知密钥响应必须逐字一致"
        );
    }

    let rows = wait_rejected_rows(&usage_path, rejections.len()).await;
    settle_usage(&usage_path, 0).await;
    let log = read_log(&gw).await;
    verify_trace(&rejections, &[], &log, &rows, &usage_path, true, 0).await;
    for rejection in &rejections {
        let row = rows.get(&rejection.request_id).expect("被拒记录");
        assert_eq!(
            row.reason, "unknown_key",
            "空库下共享静态令牌也必须按 unknown_key 拒绝（不回退静态模式）"
        );
    }
    assert_no_secret_material(&log, &forbidden, "网关日志");
}

// ─── AC-3：未知密钥一律被拒、与无效密钥不可区分、可追溯、不重试另一方式 ─────

#[tokio::test]
async fn ac3_unknown_forged_and_invalid_keys_indistinguishable_with_trace_and_no_retry_other_credential(
) {
    let dir = TempDir::new("aigateway-mode282-ac3");
    let past = relative_timestamp("-1 day").await;
    let valid_key = "agw-282-ac3-valid-0001";
    let unknown = format!("unknown282-ac3-{}", uuid::Uuid::new_v4().simple());
    let forged = "agw-282-ac3-forged-key-0001";
    let disabled_key = "agw-282-ac3-disabled-0001";
    let blocked_key = "agw-282-ac3-blocked-0001";
    let expired_key = "agw-282-ac3-expired-0001";
    let keys_db = dir.join("keys.db");
    build_db(
        &keys_db,
        SEED_OK,
        &[
            LiteKey::new("k-valid", valid_key).user("u1").org("o1"),
            LiteKey::new("k-disabled", disabled_key)
                .user("u1")
                .org("o1")
                .disabled(),
            LiteKey::new("k-blocked", blocked_key)
                .user("u1")
                .org("o1")
                .blocked(),
            LiteKey::new("k-expired", expired_key)
                .user("u1")
                .org("o1")
                .expires(past),
        ],
    )
    .await;

    let (upstream, base) = mock_upstream().await;
    let shared = format!("static282-ac3-{}", uuid::Uuid::new_v4().simple());
    let usage_path = dir.join("usage.db");
    let gw = spawn_declared_with_usage(&dir, &base, &shared, &keys_db, &usage_path).await;
    mount_ok(&upstream).await;

    let forbidden = [
        shared.as_str(),
        unknown.as_str(),
        forged,
        valid_key,
        disabled_key,
        blocked_key,
        expired_key,
    ];
    let mut rejections = Vec::new();
    let mut allowed = Vec::new();

    for entry in Entry::ALL {
        let mut bodies = HashSet::new();
        let invalid_cases = [
            (unknown.as_str(), "unknown_key"),
            (forged, "unknown_key"),
            (shared.as_str(), "unknown_key"),
            (disabled_key, "key_disabled"),
            (blocked_key, "key_blocked"),
            (expired_key, "key_expired"),
        ];
        for (key, reason) in invalid_cases {
            for cred in [Cred::bearer(key), Cred::api_key(key)] {
                let body = assert_rejected(
                    entry,
                    cred,
                    &gw,
                    &upstream,
                    reason,
                    &forbidden,
                    &mut rejections,
                )
                .await;
                bodies.insert(body);
            }
        }

        // 缺失/畸形凭证（含畸形 Authorization + 合法库密钥 x-api-key）：拒绝且不重试另一方式。
        let malformed_cases = [
            Cred::none(),
            Cred::auth_only(&format!("Basic {valid_key}")),
            Cred::auth_only(&format!("Bearer  {valid_key}")),
            Cred::auth_only("Bearer"),
            Cred::auth_only("Bearer "),
            Cred::api_key(""),
            Cred::both(format!("Basic {valid_key}"), valid_key),
            Cred::both(format!("Bearer  {valid_key}"), valid_key),
        ];
        for cred in malformed_cases {
            let body = assert_rejected(
                entry,
                cred,
                &gw,
                &upstream,
                "malformed_authorization",
                &forbidden,
                &mut rejections,
            )
            .await;
            bodies.insert(body);
        }

        // Authorization 合法但为未知密钥 + x-api-key 为有效库密钥：Authorization 优先、不退回。
        let body = assert_rejected(
            entry,
            Cred::both(format!("Bearer {unknown}"), valid_key),
            &gw,
            &upstream,
            "unknown_key",
            &forbidden,
            &mut rejections,
        )
        .await;
        bodies.insert(body);
        assert_eq!(
            bodies.len(),
            1,
            "{entry:?} 未知密钥/伪造密钥/共享令牌/停用/封禁/到期/畸形凭证响应必须逐字一致"
        );

        // 正向对照：有效库密钥（Bearer / x-api-key / Bearer 优先覆盖异值 x-api-key / 小写 scheme）。
        for cred in [
            Cred::bearer(valid_key),
            Cred::api_key(valid_key),
            Cred::both(format!("Bearer {valid_key}"), "stale-x-api-key-282"),
            Cred::auth_only(&format!("bearer {valid_key}")),
        ] {
            assert_allowed(
                entry,
                &cred,
                &gw,
                &upstream,
                "AC-3 有效库密钥",
                &mut allowed,
            )
            .await;
        }
    }

    let rows = wait_rejected_rows(&usage_path, rejections.len()).await;
    let allowed_inference = allowed
        .iter()
        .filter(|item| item.entry.is_inference())
        .count();
    settle_usage(&usage_path, allowed_inference as i64).await;
    let log = read_log(&gw).await;
    let usage_rows = verify_trace(
        &rejections,
        &allowed,
        &log,
        &rows,
        &usage_path,
        true,
        allowed_inference,
    )
    .await;
    assert_eq!(usage_rows.len(), allowed_inference);
    for (_, subject_kind, subject_id) in &usage_rows {
        assert_eq!(subject_kind.as_deref(), Some("person"));
        assert_eq!(subject_id.as_deref(), Some("u1"));
    }
    assert_no_secret_material(&log, &forbidden, "网关日志");
    let rows_text: String = rows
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
    assert_no_secret_material(&rows_text, &forbidden, "拒绝记录");
}

// ─── AC-4：配置与启动边界 ────────────────────────────────────────────────────

#[tokio::test]
async fn ac4_unset_store_starts_and_behaves_static_while_path_is_ignored() {
    let dir = TempDir::new("aigateway-mode282-ac4unset");
    let db_key = "agw-282-ac4-db-valid-0001";
    let db_path = dir.join("ignored-keys.db");
    build_db(
        &db_path,
        SEED_OK,
        &[LiteKey::new("k-valid", db_key).user("u1").org("o1")],
    )
    .await;
    let db_text = db_path.to_string_lossy().into_owned();

    // 情形一：未设置存储类型、未填路径；情形二：未设置存储类型、只填有效身份库路径（路径不生效）。
    for (case, extra) in [
        ("未设置类型且未填路径", Vec::<(&str, &str)>::new()),
        (
            "未设置类型但只填路径",
            vec![("GATEWAY_KEYS_SQLITE_PATH", db_text.as_str())],
        ),
    ] {
        let (upstream, base) = mock_upstream().await;
        let static_token = format!("static282-ac4-{}", uuid::Uuid::new_v4().simple());
        let gw = spawn_clean_gateway(&dir, &base, &static_token, &extra).await;
        mount_ok(&upstream).await;

        let (status, body, request_id, _) =
            send(Entry::Messages, &Cred::bearer(&static_token), &gw.base).await;
        assert_eq!(status, 200, "{case} 应保持静态模式放行共享令牌: {body}");
        assert!(request_id.is_some());
        assert_eq!(
            upstream.received_requests().await.expect("recorded").len(),
            1,
            "{case} 共享令牌应到达上游"
        );

        let (status, body, request_id, _) =
            send(Entry::Messages, &Cred::bearer(db_key), &gw.base).await;
        assert_eq!(status, 401, "{case} 库内密钥在静态模式必须被拒");
        assert_eq!(body, AUTH_ANTHROPIC_BODY);
        assert!(request_id.is_some());
        assert_eq!(
            upstream.received_requests().await.expect("recorded").len(),
            1,
            "{case} 被拒请求不得触达上游"
        );

        let (status, body, _, _) =
            send(Entry::ModelsOpenAi, &Cred::bearer(&static_token), &gw.base).await;
        assert_eq!(status, 200, "{case} 模型列表应放行共享令牌: {body}");

        let log = read_log(&gw).await;
        assert_startup_summary_has_no_mode(&log);
        assert!(
            !log.contains(&db_text),
            "{case} 日志不得暴露被忽略的密钥库路径"
        );
    }
}

#[tokio::test]
async fn ac4_invalid_or_incomplete_store_config_refuses_startup_by_name_only() {
    let dir = TempDir::new("aigateway-mode282-ac4invalid");
    let token = format!("agw282-token-{}", uuid::Uuid::new_v4().simple());
    let upstream_key = format!("agw282-upkey-{}", uuid::Uuid::new_v4().simple());
    let path_marker = format!("agw282-path-{}", uuid::Uuid::new_v4().simple());
    let path_text = dir
        .join(&path_marker)
        .join("keys.db")
        .to_string_lossy()
        .into_owned();
    let invalid_marker = format!("mysql-agw282-{}", uuid::Uuid::new_v4().simple());
    let base_env = startup_env(&token, &upstream_key);

    let invalid_choice = "GATEWAY_KEYS_STORE must be one of: sqlite, redis";
    let missing_path = "GATEWAY_KEYS_SQLITE_PATH is required but not set";
    let empty_path = "GATEWAY_KEYS_SQLITE_PATH is required to be a non-empty value";
    let redis_unimplemented = "GATEWAY_KEYS_STORE=redis is not implemented in this version";
    let common_forbidden = [
        path_text.as_str(),
        path_marker.as_str(),
        token.as_str(),
        upstream_key.as_str(),
    ];

    // 显式空串 / 仅空白（空格、制表符）/ 不受支持取值（含大小写不符与唯一标记）：非法取值。
    for bad in ["", "   ", "\t", "mysql", "SQLITE", invalid_marker.as_str()] {
        let mut forbidden = common_forbidden.to_vec();
        if !bad.is_empty() {
            forbidden.push(bad);
        }
        let env = env_with(
            base_env.clone(),
            &[
                ("GATEWAY_KEYS_STORE", bad),
                ("GATEWAY_KEYS_SQLITE_PATH", path_text.as_str()),
            ],
        );
        assert_refused(env, invalid_choice, &forbidden);
    }

    // sqlite 缺路径 / 空串 / 仅空白（空格、制表符）：配置不完整。
    let env = env_with(base_env.clone(), &[("GATEWAY_KEYS_STORE", "sqlite")]);
    assert_refused(env, missing_path, &common_forbidden);
    for blank in ["", "   ", "\t"] {
        let env = env_with(
            base_env.clone(),
            &[
                ("GATEWAY_KEYS_STORE", "sqlite"),
                ("GATEWAY_KEYS_SQLITE_PATH", blank),
            ],
        );
        assert_refused(env, empty_path, &common_forbidden);
    }

    // redis（含带首尾空白的 trim 后 redis）：未实现接缝，不静默回退静态令牌。
    for redis in ["redis", " redis "] {
        let env = env_with(
            base_env.clone(),
            &[
                ("GATEWAY_KEYS_STORE", redis),
                ("GATEWAY_KEYS_SQLITE_PATH", path_text.as_str()),
            ],
        );
        assert_refused(env, redis_unimplemented, &common_forbidden);
    }
}

#[tokio::test]
async fn ac4_tokens_remain_required_in_both_modes() {
    let dir = TempDir::new("aigateway-mode282-ac4tokens");
    let token = format!("agw282-token-{}", uuid::Uuid::new_v4().simple());
    let upstream_key = format!("agw282-upkey-{}", uuid::Uuid::new_v4().simple());
    let path_marker = format!("agw282-dbtoken-{}", uuid::Uuid::new_v4().simple());
    let keys_db = dir.join(&path_marker);
    build_db(&keys_db, SEED_OK, &[]).await;
    let keys_text = keys_db.to_string_lossy().into_owned();
    let base_env = startup_env(&token, &upstream_key);
    let forbidden = [
        keys_text.as_str(),
        path_marker.as_str(),
        token.as_str(),
        upstream_key.as_str(),
    ];

    let missing_token = "GATEWAY_TOKEN is required but not set";
    let empty_token = "GATEWAY_TOKEN is required to be a non-empty value";
    let missing_upkey = "DEEPSEEK_API_KEY is required but not set";
    let empty_upkey = "DEEPSEEK_API_KEY is required to be a non-empty value";

    // 未声明（静态）模式：两令牌必填。
    assert_refused(
        env_without(base_env.clone(), &["GATEWAY_TOKEN"]),
        missing_token,
        &forbidden,
    );
    assert_refused(
        env_with(base_env.clone(), &[("GATEWAY_TOKEN", "")]),
        empty_token,
        &forbidden,
    );
    assert_refused(
        env_without(base_env.clone(), &["DEEPSEEK_API_KEY"]),
        missing_upkey,
        &forbidden,
    );
    assert_refused(
        env_with(base_env.clone(), &[("DEEPSEEK_API_KEY", "")]),
        empty_upkey,
        &forbidden,
    );

    // 声明密钥库模式：两令牌同样必填，且错误输出不含密钥库路径。
    let declared = env_with(
        base_env.clone(),
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys_text.as_str()),
        ],
    );
    assert_refused(
        env_without(declared.clone(), &["GATEWAY_TOKEN"]),
        missing_token,
        &forbidden,
    );
    assert_refused(
        env_with(declared.clone(), &[("GATEWAY_TOKEN", "")]),
        empty_token,
        &forbidden,
    );
    assert_refused(
        env_without(declared.clone(), &["DEEPSEEK_API_KEY"]),
        missing_upkey,
        &forbidden,
    );
    assert_refused(
        env_with(declared, &[("DEEPSEEK_API_KEY", "")]),
        empty_upkey,
        &forbidden,
    );
}

#[tokio::test]
async fn ac4_declared_store_with_trimmed_values_starts_and_enforces_declared_mode() {
    let dir = TempDir::new("aigateway-mode282-ac4trim");
    let db_key = "agw-282-ac4-trim-valid-0001";
    let keys_db = dir.join("trimmed-keys.db");
    build_db(
        &keys_db,
        SEED_OK,
        &[LiteKey::new("k-valid", db_key).user("u1").org("o1")],
    )
    .await;
    let keys_text = keys_db.to_string_lossy().into_owned();
    let padded_path = format!("  {keys_text}  ");

    let (upstream, base) = mock_upstream().await;
    let static_token = format!("static282-ac4trim-{}", uuid::Uuid::new_v4().simple());
    let gw = spawn_clean_gateway(
        &dir,
        &base,
        &static_token,
        &[
            ("GATEWAY_KEYS_STORE", " sqlite "),
            ("GATEWAY_KEYS_SQLITE_PATH", padded_path.as_str()),
        ],
    )
    .await;
    mount_ok(&upstream).await;

    // 共享静态令牌按未知密钥拒绝（声明模式生效）。
    let (status, body, request_id, content_type) =
        send(Entry::Messages, &Cred::bearer(&static_token), &gw.base).await;
    assert_eq!(status, 401, "带首尾空白的 sqlite 也应按声明模式生效");
    assert_eq!(body, AUTH_ANTHROPIC_BODY);
    assert!(request_id.is_some());
    assert!(content_type.contains("application/json"));

    let (status, body, _, _) = send(
        Entry::ModelsAnthropic,
        &Cred::api_key(&static_token),
        &gw.base,
    )
    .await;
    assert_eq!(status, 401, "模型列表同样按声明模式拒绝共享令牌");
    assert_eq!(body, AUTH_ANTHROPIC_BODY);

    // 库内有效密钥放行并到达上游。
    let (status, body, _, _) = send(Entry::Messages, &Cred::bearer(db_key), &gw.base).await;
    assert_eq!(status, 200, "库内有效密钥应放行: {body}");
    assert_eq!(
        upstream.received_requests().await.expect("recorded").len(),
        1
    );
    let (status, body, _, _) = send(Entry::ModelsOpenAi, &Cred::api_key(db_key), &gw.base).await;
    assert_eq!(status, 200, "模型列表有效密钥应 200: {body}");

    let log = read_log(&gw).await;
    assert_startup_summary_has_no_mode(&log);
    assert!(!log.contains(&keys_text), "日志不得暴露密钥库路径");
    let identity_events = json_events(&log, "identity rejected");
    assert!(
        identity_events.iter().any(
            |event| event.pointer("/fields/reason").and_then(Value::as_str) == Some("unknown_key")
        ),
        "声明模式共享令牌应以 unknown_key 记身份失败日志: {identity_events:?}"
    );
}
