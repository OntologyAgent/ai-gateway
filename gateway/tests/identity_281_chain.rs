//! 议题 #281 AC-1 至 AC-5：身份链不成立必须失败关闭（真实网关二进制 + 临时身份库 + 假上游）。
//!
//! 覆盖：
//! - AC-1：四入口（Anthropic Messages / OpenAI Chat / OpenAI Responses / 模型列表两种协议头）
//!   × Bearer / x-api-key 出示方式，吊销、封禁、到期、到期不可解析、不存在与缺失/畸形凭证
//!   全部 401、同入口同协议响应体逐字一致、上游零请求、无用量；健康对照到达上游；
//! - AC-2：归属链全部断链类别（含服务账号带用户/无团队/带 Agent 的 A 拒绝）401 且原因正确；
//!   允许组合（个人、团队成员、团队、服务账号、服务账号+项目、Agent、用户+Agent 双列口径、
//!   团队未挂组织+显式组织、invited 且启用、external 组织）到达上游；
//! - AC-3：用户/成员关系/团队/项目/Agent/组织停用或缺失拒绝，恢复后不重载下一请求立即恢复，
//!   无关密钥不受影响；
//! - AC-4：密钥租户与组织、团队、项目、用户、Agent 任一行不一致拒绝；
//! - AC-5：多种断链原因统一 401 不泄露，x-request-id 对上身份失败日志、请求观测行与拒绝记录，
//!   被拒请求无用量，修复后不重载恢复。
//!
//! 夹具只用明显测试哨兵（`agw-281-*`），不读本机库/口令；临时库与 WAL 旁路文件在 Drop 自清；
//! 过期时间由 SQLite 按当前时刻相对生成，不写死绝对日期。

mod common;

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use common::{mock_upstream, read_log, spawn_gateway, TestGateway};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::{Row, SqlitePool};
use wiremock::matchers::method;
use wiremock::{Mock, MockServer, ResponseTemplate};

const ANTHROPIC_OK: &str = r#"{"id":"msg_281","type":"message","role":"assistant","model":"claude-x","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":10,"output_tokens":7}}"#;
const AUTH_ANTHROPIC_BODY: &str =
    r#"{"type":"error","error":{"type":"authentication_error","message":"invalid gateway token"}}"#;
const AUTH_OPENAI_BODY: &str = r#"{"error":{"message":"invalid gateway token","type":"authentication_error","param":null,"code":null}}"#;

struct TempFile {
    path: PathBuf,
}

impl TempFile {
    fn new(prefix: &str) -> Self {
        let path =
            std::env::temp_dir().join(format!("{prefix}-{}.db", uuid::Uuid::new_v4().simple()));
        Self { path }
    }
}

impl Drop for TempFile {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.path);
        for suffix in ["-wal", "-shm", "-journal"] {
            let _ = std::fs::remove_file(format!("{}{suffix}", self.path.display()));
        }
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

#[derive(Clone)]
struct LiteKey {
    id: &'static str,
    plaintext: &'static str,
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
}

impl LiteKey {
    fn new(id: &'static str, plaintext: &'static str) -> Self {
        Self {
            id,
            plaintext,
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
}

async fn build_db(seed: &str, keys: &[LiteKey]) -> TempFile {
    let file = TempFile::new("aigateway-identity281");
    let pool = open_rw(&file.path).await;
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
            .expect("seed lite db");
    }
    for key in keys {
        sqlx::query(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, blocked, expires_at, user_id, organization_id, team_id, project_id, agent_id, is_service_account) VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12)",
        )
        .bind(key.id)
        .bind(key.tenant)
        .bind(key_hash(key.plaintext))
        .bind(i64::from(key.enabled))
        .bind(i64::from(key.blocked))
        .bind(key.expires_at.as_deref())
        .bind(key.user_id)
        .bind(key.organization_id)
        .bind(key.team_id)
        .bind(key.project_id)
        .bind(key.agent_id)
        .bind(i64::from(key.is_service_account))
        .execute(&pool)
        .await
        .expect("insert lite key");
    }
    pool.close().await;
    file
}

async fn spawn_with_usage(keys: &TempFile, usage_path: &Path) -> (MockServer, TestGateway) {
    let (upstream, base) = mock_upstream().await;
    let keys_path = keys.path.to_string_lossy().into_owned();
    let usage = usage_path.to_string_lossy().into_owned();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys_path.as_str()),
            ("GATEWAY_USAGE_SINK", "sqlite"),
            ("GATEWAY_USAGE_SQLITE_PATH", usage.as_str()),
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

async fn send(entry: Entry, cred: &Cred, base: &str) -> (u16, String, Option<String>, String) {
    let client = reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .expect("build client");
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

struct Rejection {
    request_id: String,
    entry: Entry,
    reason: &'static str,
    cred: Cred,
}

async fn assert_rejected(
    entry: Entry,
    cred: Cred,
    gw: &TestGateway,
    upstream: &MockServer,
    reason: &'static str,
    forbidden: &[&str],
    out: &mut Vec<Rejection>,
) {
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
    out.push(Rejection {
        request_id: rid,
        entry,
        reason,
        cred,
    });
}

async fn assert_allowed(
    entry: Entry,
    cred: &Cred,
    gw: &TestGateway,
    upstream: &MockServer,
    label: &str,
) -> Option<String> {
    let before = upstream.received_requests().await.expect("recorded").len();
    let (status, body, request_id, _) = send(entry, cred, &gw.base).await;
    assert_eq!(status, 200, "{label} {entry:?} 应放行: {body}");
    let after = upstream.received_requests().await.expect("recorded").len();
    if entry.is_inference() {
        assert_eq!(after, before + 1, "{label} {entry:?} 应恰好触达上游一次");
    } else {
        assert_eq!(after, before, "{label} {entry:?} 模型列表不触达上游");
    }
    request_id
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

async fn wait_usage_count(usage: &Path, expected: i64) {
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
                    return;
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
            row.key_prefix,
            rejection.cred.expected_key_prefix(),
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
            "身份失败日志只含 request_id 与 reason"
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
            "认证失败观测行 upstream_ms 保持基线输出 None（设计不改运维日志字段与输出）"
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
            "请求观测行 8 字段（不含新增身份字段）"
        );
    }

    let pool = open_ro(usage).await;
    let usage_ids: Vec<String> = sqlx::query_scalar("SELECT request_id FROM usage_events")
        .fetch_all(&pool)
        .await
        .expect("read usage_events");
    pool.close().await;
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
}

async fn exec_sql(path: &Path, sql: &str) {
    let pool = open_rw(path).await;
    sqlx::query(sqlx::AssertSqlSafe(sql))
        .execute(&pool)
        .await
        .expect("exec fixture sql");
    pool.close().await;
}

// ─── AC-1：密钥状态与缺失/畸形凭证 ───────────────────────────────────────────

const SEED_AC1: &str = "
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o1','t1','internal',1);
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u1','t1',1,'active');
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u1','o1',1);
";

#[tokio::test]
async fn ac1_key_states_and_malformed_credentials_fail_closed_across_entries_and_presentations() {
    let past = relative_timestamp("-1 day").await;
    let control = "agw-281-ctl-0000000000";
    let unknown = "agw-281-unknown-000000";
    let revoked = "agw-281-revoked-000000";
    let blocked = "agw-281-blocked-000000";
    let expired = "agw-281-expired-000000";
    let bad_expiry = "agw-281-bad-expiry-000";
    let keys = [
        LiteKey::new("k-ctl", control).user("u1").org("o1"),
        LiteKey::new("k-revoked", revoked)
            .user("u1")
            .org("o1")
            .disabled(),
        LiteKey::new("k-blocked", blocked)
            .user("u1")
            .org("o1")
            .blocked(),
        LiteKey::new("k-expired", expired)
            .user("u1")
            .org("o1")
            .expires(past),
        LiteKey::new("k-bad-expiry", bad_expiry)
            .user("u1")
            .org("o1")
            .expires("not-a-timestamp"),
    ];
    let db = build_db(SEED_AC1, &keys).await;
    let usage = TempFile::new("aigateway-usage281-ac1");
    let (upstream, gw) = spawn_with_usage(&db, &usage.path).await;
    let forbidden = [control, unknown, revoked, blocked, expired, bad_expiry];
    let mut rejections = Vec::new();

    for entry in Entry::ALL {
        for (key, reason) in [
            (unknown, "unknown_key"),
            (revoked, "key_disabled"),
            (blocked, "key_blocked"),
            (expired, "key_expired"),
            (bad_expiry, "key_expiry_invalid"),
        ] {
            for cred in [Cred::bearer(key), Cred::api_key(key)] {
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
        let malformed = [
            Cred::none(),
            Cred::auth_only(&format!("Basic {control}")),
            Cred::auth_only(&format!("Bearer  {control}")),
            Cred::auth_only("Bearer"),
            Cred::auth_only("Bearer "),
            Cred::api_key(""),
            Cred::both(format!("Basic {control}"), control),
            Cred::both(format!("Bearer  {control}"), control),
        ];
        for cred in malformed {
            assert_rejected(
                entry,
                cred,
                &gw,
                &upstream,
                "malformed_authorization",
                &forbidden,
                &mut rejections,
            )
            .await;
        }
        let allowed = [
            Cred::bearer(control),
            Cred::api_key(control),
            Cred::both(format!("Bearer {control}"), "different-x-api-key-281"),
            Cred::auth_only(&format!("bearer {control}")),
        ];
        for cred in allowed {
            let _ = assert_allowed(entry, &cred, &gw, &upstream, "AC-1 健康对照").await;
        }
    }

    let rows = wait_rejected_rows(&usage.path, rejections.len()).await;
    wait_usage_count(&usage.path, 12).await;
    tokio::time::sleep(Duration::from_millis(150)).await;
    let log = read_log(&gw).await;
    verify_trace(&rejections, &log, &rows, &usage.path).await;
    let pool = open_ro(&usage.path).await;
    let usage_total: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM usage_events")
        .fetch_one(&pool)
        .await
        .expect("count usage_events");
    pool.close().await;
    assert_eq!(
        usage_total, 12,
        "仅健康对照请求产生用量记录（3 推理入口 × 4 次）"
    );
    for key in forbidden {
        assert!(!log.contains(key), "网关日志不得含密钥明文 {key}");
    }
    let row_text: String = rows
        .values()
        .flat_map(|row| {
            [
                row.path.clone(),
                row.reason.clone(),
                row.key_prefix.clone().unwrap_or_default(),
            ]
        })
        .collect::<Vec<_>>()
        .join("|");
    for key in forbidden {
        assert!(!row_text.contains(key), "拒绝记录不得含密钥明文 {key}");
    }
    assert_eq!(
        upstream.received_requests().await.expect("recorded").len(),
        12,
        "仅健康对照推理请求到达上游"
    );
}

// ─── AC-2：归属链全部断链类别与允许组合 ─────────────────────────────────────

const SEED_AC2: &str = "
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o1','t1','internal',1);
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o2','t1','internal',1);
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o3','t1','external',1);
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o_dis','t1','internal',0);
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o_badkind','t1','Internal',1);
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o_emptykind','t1','',1);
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
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u1','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_disabled_status','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_disabled_flag','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_omdis','o1',0);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_tm_missing','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_tm_dis','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_invited','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_ext','o3',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_od','o_dis',1);
    INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm1','t1','o1',1);
    INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm2','t1','o1',1);
    INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm_other','t1','o1',1);
    INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm_free','t1',NULL,1);
    INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm_dis','t1','o1',0);
    INSERT INTO team_memberships (team_id, user_id, enabled) VALUES ('tm1','u1',1);
    INSERT INTO team_memberships (team_id, user_id, enabled) VALUES ('tm1','u_tm_dis',0);
    INSERT INTO projects (id, tenant_id, team_id, enabled) VALUES ('p1','t1','tm1',1);
    INSERT INTO projects (id, tenant_id, team_id, enabled) VALUES ('p_other','t1','tm_other',1);
    INSERT INTO projects (id, tenant_id, team_id, enabled) VALUES ('p_dis','t1','tm1',0);
    INSERT INTO agents (id, tenant_id, enabled, kill_switch) VALUES ('a1','t1',1,0);
    INSERT INTO agents (id, tenant_id, enabled, kill_switch) VALUES ('a_dis','t1',0,0);
    INSERT INTO agents (id, tenant_id, enabled, kill_switch) VALUES ('a_kill','t1',1,1);
";

#[tokio::test]
async fn ac2_all_chain_reasons_fail_closed_and_allowed_combinations_reach_upstream() {
    let broken_keys = [
        (
            LiteKey::new("k-owner-missing", "agw-281-owner-missing").org("o1"),
            "key_owner_missing",
        ),
        (
            LiteKey::new("k-sa-user", "agw-281-sa-user")
                .user("u1")
                .team("tm1")
                .org("o1")
                .service_account(),
            "service_account_invalid",
        ),
        (
            LiteKey::new("k-sa-no-team", "agw-281-sa-no-team")
                .org("o1")
                .service_account(),
            "service_account_invalid",
        ),
        (
            LiteKey::new("k-sa-agent", "agw-281-sa-agent")
                .team("tm1")
                .agent("a1")
                .org("o1")
                .service_account(),
            "service_account_invalid",
        ),
        (
            LiteKey::new("k-user-missing", "agw-281-user-missing")
                .user("u_missing")
                .org("o1"),
            "user_missing",
        ),
        (
            LiteKey::new("k-team-missing", "agw-281-team-missing")
                .user("u1")
                .team("tm_missing")
                .org("o1"),
            "team_missing",
        ),
        (
            LiteKey::new("k-project-missing", "agw-281-project-missing")
                .user("u1")
                .team("tm1")
                .project("p_missing")
                .org("o1"),
            "project_missing",
        ),
        (
            LiteKey::new("k-project-other-team", "agw-281-project-other-team")
                .user("u1")
                .team("tm1")
                .project("p_other")
                .org("o1"),
            "project_team_mismatch",
        ),
        (
            LiteKey::new("k-project-no-team", "agw-281-project-no-team")
                .user("u1")
                .project("p1")
                .org("o1"),
            "project_team_mismatch",
        ),
        (
            LiteKey::new("k-agent-missing", "agw-281-agent-missing")
                .agent("a_missing")
                .org("o1"),
            "agent_missing",
        ),
        (
            LiteKey::new("k-team-free-no-org", "agw-281-team-free-no-org").team("tm_free"),
            "organization_missing",
        ),
        (
            LiteKey::new("k-org-row-missing", "agw-281-org-row-missing")
                .user("u1")
                .org("o_missing"),
            "organization_missing",
        ),
        (
            LiteKey::new("k-org-team-mismatch", "agw-281-org-team-mismatch")
                .user("u1")
                .team("tm1")
                .org("o2"),
            "organization_team_mismatch",
        ),
        (
            LiteKey::new("k-org-kind-mixed", "agw-281-org-kind-mixed")
                .user("u1")
                .org("o_badkind"),
            "organization_kind_invalid",
        ),
        (
            LiteKey::new("k-org-kind-empty", "agw-281-org-kind-empty")
                .user("u1")
                .org("o_emptykind"),
            "organization_kind_invalid",
        ),
        (
            LiteKey::new("k-user-disabled-status", "agw-281-user-disabled-status")
                .user("u_disabled_status")
                .org("o1"),
            "user_disabled",
        ),
        (
            LiteKey::new("k-user-disabled-flag", "agw-281-user-disabled-flag")
                .user("u_disabled_flag")
                .org("o1"),
            "user_disabled",
        ),
        (
            LiteKey::new("k-org-member-missing", "agw-281-org-member-missing")
                .user("u_omissing")
                .org("o1"),
            "org_member_missing",
        ),
        (
            LiteKey::new("k-org-member-disabled", "agw-281-org-member-disabled")
                .user("u_omdis")
                .org("o1"),
            "org_member_disabled",
        ),
        (
            LiteKey::new("k-team-member-missing", "agw-281-team-member-missing")
                .user("u1")
                .team("tm2")
                .org("o1"),
            "team_member_missing",
        ),
        (
            LiteKey::new("k-team-member-disabled", "agw-281-team-member-disabled")
                .user("u_tm_dis")
                .team("tm1")
                .org("o1"),
            "team_member_disabled",
        ),
        (
            LiteKey::new("k-team-disabled", "agw-281-team-disabled")
                .team("tm_dis")
                .org("o1"),
            "team_disabled",
        ),
        (
            LiteKey::new("k-project-disabled", "agw-281-project-disabled")
                .user("u1")
                .team("tm1")
                .project("p_dis")
                .org("o1"),
            "project_disabled",
        ),
        (
            LiteKey::new("k-agent-disabled", "agw-281-agent-disabled")
                .agent("a_dis")
                .org("o1"),
            "agent_disabled",
        ),
        (
            LiteKey::new("k-agent-kill-switch", "agw-281-agent-kill-switch")
                .agent("a_kill")
                .org("o1"),
            "agent_disabled",
        ),
        (
            LiteKey::new("k-org-disabled", "agw-281-org-disabled")
                .user("u_od")
                .org("o_dis"),
            "organization_disabled",
        ),
    ];
    let allowed_keys = [
        LiteKey::new("k-ok-personal", "agw-281-ok-personal")
            .user("u1")
            .org("o1"),
        LiteKey::new("k-ok-team-member", "agw-281-ok-team-member")
            .user("u1")
            .team("tm1")
            .org("o1"),
        LiteKey::new("k-ok-team", "agw-281-ok-team").team("tm1"),
        LiteKey::new("k-ok-sa", "agw-281-ok-sa")
            .team("tm1")
            .service_account(),
        LiteKey::new("k-ok-sa-project", "agw-281-ok-sa-project")
            .team("tm1")
            .project("p1")
            .service_account(),
        LiteKey::new("k-ok-agent", "agw-281-ok-agent")
            .agent("a1")
            .org("o1"),
        LiteKey::new("k-ok-user-agent", "agw-281-ok-user-agent")
            .user("u1")
            .agent("a1")
            .org("o1"),
        LiteKey::new("k-ok-team-free-org", "agw-281-ok-team-free-org")
            .team("tm_free")
            .org("o1"),
        LiteKey::new("k-ok-invited", "agw-281-ok-invited")
            .user("u_invited")
            .org("o1"),
        LiteKey::new("k-ok-external-org", "agw-281-ok-external-org")
            .user("u_ext")
            .org("o3"),
    ];

    let mut keys: Vec<LiteKey> = broken_keys.iter().map(|(key, _)| key.clone()).collect();
    keys.extend(allowed_keys.iter().cloned());
    let db = build_db(SEED_AC2, &keys).await;
    let usage = TempFile::new("aigateway-usage281-ac2");
    let (upstream, gw) = spawn_with_usage(&db, &usage.path).await;
    let forbidden: Vec<&str> = keys.iter().map(|key| key.plaintext).collect();
    let mut rejections = Vec::new();

    for entry in Entry::INFERENCE {
        for (key, reason) in &broken_keys {
            let reason: &'static str = *reason;
            for cred in [Cred::bearer(key.plaintext), Cred::api_key(key.plaintext)] {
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
    }

    let mut user_agent_rids: HashMap<Entry, String> = HashMap::new();
    for entry in Entry::INFERENCE {
        for key in &allowed_keys {
            let cred = match entry {
                Entry::Messages => Cred::bearer(key.plaintext),
                Entry::Chat => Cred::api_key(key.plaintext),
                _ => Cred::bearer(key.plaintext),
            };
            let rid = assert_allowed(entry, &cred, &gw, &upstream, key.id).await;
            if key.id == "k-ok-user-agent" {
                user_agent_rids.insert(entry, rid.unwrap_or_default());
            }
        }
    }

    let rows = wait_rejected_rows(&usage.path, rejections.len()).await;
    wait_usage_count(&usage.path, 30).await;
    tokio::time::sleep(Duration::from_millis(150)).await;
    let log = read_log(&gw).await;
    verify_trace(&rejections, &log, &rows, &usage.path).await;

    // 用户 + Agent 双列口径：主体按用户优先（subject_kind=person），用量记录同时保留用户与 Agent 两列；
    // usage_events.key_type=agent 属 #280 新增字段（见 docs/design/280-每把key都能认出调用者.md），
    // 管理面 key_type_of=agent 由后端测试 test_281_identity_chain_fail_closed.py 断言。
    let pool = open_ro(&usage.path).await;
    for (entry, rid) in &user_agent_rids {
        let row = sqlx::query(
            "SELECT tenant_id, virtual_key_id, subject_kind, subject_id, user_id, team_id, agent_id, org_id, org_kind FROM usage_events WHERE request_id = ?1",
        )
        .bind(rid)
        .fetch_one(&pool)
        .await
        .unwrap_or_else(|error| panic!("缺少用户+Agent 用量记录 {entry:?}: {error}"));
        assert_eq!(row.get::<String, _>("tenant_id"), "t1");
        assert_eq!(row.get::<String, _>("virtual_key_id"), "k-ok-user-agent");
        assert_eq!(row.get::<String, _>("subject_kind"), "person");
        assert_eq!(row.get::<String, _>("subject_id"), "u1");
        assert_eq!(
            row.get::<Option<String>, _>("user_id").as_deref(),
            Some("u1")
        );
        assert_eq!(row.get::<Option<String>, _>("team_id"), None);
        assert_eq!(
            row.get::<Option<String>, _>("agent_id").as_deref(),
            Some("a1")
        );
        assert_eq!(row.get::<String, _>("org_id"), "o1");
        assert_eq!(row.get::<String, _>("org_kind"), "internal");
    }
    let usage_total: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM usage_events")
        .fetch_one(&pool)
        .await
        .expect("count usage_events");
    pool.close().await;
    assert_eq!(usage_total, 30, "允许组合 10 把 × 3 推理入口各一条用量记录");
    for key in &forbidden {
        assert!(!log.contains(*key), "网关日志不得含密钥明文 {key}");
    }
}

// ─── AC-3：停用或成员关系异常拒绝、恢复免重载 ───────────────────────────────

const SEED_AC3: &str = "
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o1','t1','internal',1);
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o_ctl','t1','internal',1);
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o_r11','t1','internal',1);
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u1','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_ctl','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_r1','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_r2','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_r3','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_r4','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_r5','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_r6','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_r8','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_r11','t1',1,'active');
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u1','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_ctl','o_ctl',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_r1','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_r2','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_r3','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_r4','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_r5','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_r6','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_r8','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_r11','o_r11',1);
    INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm1','t1','o1',1);
    INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm_ctl','t1','o_ctl',1);
    INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm_r7','t1','o1',1);
    INSERT INTO team_memberships (team_id, user_id, enabled) VALUES ('tm1','u1',1);
    INSERT INTO team_memberships (team_id, user_id, enabled) VALUES ('tm1','u_r5',1);
    INSERT INTO team_memberships (team_id, user_id, enabled) VALUES ('tm1','u_r6',1);
    INSERT INTO team_memberships (team_id, user_id, enabled) VALUES ('tm1','u_r8',1);
    INSERT INTO team_memberships (team_id, user_id, enabled) VALUES ('tm_ctl','u_ctl',1);
    INSERT INTO projects (id, tenant_id, team_id, enabled) VALUES ('p_r8','t1','tm1',1);
    INSERT INTO agents (id, tenant_id, enabled, kill_switch) VALUES ('a_r9','t1',1,0);
    INSERT INTO agents (id, tenant_id, enabled, kill_switch) VALUES ('a_r10','t1',1,0);
";

struct DisableCase {
    name: &'static str,
    key: &'static str,
    reason: &'static str,
    off_sql: &'static str,
    on_sql: &'static str,
}

const DISABLE_CASES: [DisableCase; 11] = [
    DisableCase {
        name: "user_enabled_flag",
        key: "agw-281-r1-user-flag",
        reason: "user_disabled",
        off_sql: "UPDATE users SET enabled=0 WHERE id='u_r1'",
        on_sql: "UPDATE users SET enabled=1 WHERE id='u_r1'",
    },
    DisableCase {
        name: "user_status_disabled",
        key: "agw-281-r2-user-status",
        reason: "user_disabled",
        off_sql: "UPDATE users SET status='disabled' WHERE id='u_r2'",
        on_sql: "UPDATE users SET status='active' WHERE id='u_r2'",
    },
    DisableCase {
        name: "org_member_missing",
        key: "agw-281-r3-org-member-missing",
        reason: "org_member_missing",
        off_sql: "DELETE FROM organization_memberships WHERE user_id='u_r3' AND organization_id='o1'",
        on_sql: "INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_r3','o1',1)",
    },
    DisableCase {
        name: "org_member_disabled",
        key: "agw-281-r4-org-member-disabled",
        reason: "org_member_disabled",
        off_sql: "UPDATE organization_memberships SET enabled=0 WHERE user_id='u_r4' AND organization_id='o1'",
        on_sql: "UPDATE organization_memberships SET enabled=1 WHERE user_id='u_r4' AND organization_id='o1'",
    },
    DisableCase {
        name: "team_member_missing",
        key: "agw-281-r5-team-member-missing",
        reason: "team_member_missing",
        off_sql: "DELETE FROM team_memberships WHERE team_id='tm1' AND user_id='u_r5'",
        on_sql: "INSERT INTO team_memberships (team_id, user_id, enabled) VALUES ('tm1','u_r5',1)",
    },
    DisableCase {
        name: "team_member_disabled",
        key: "agw-281-r6-team-member-disabled",
        reason: "team_member_disabled",
        off_sql: "UPDATE team_memberships SET enabled=0 WHERE team_id='tm1' AND user_id='u_r6'",
        on_sql: "UPDATE team_memberships SET enabled=1 WHERE team_id='tm1' AND user_id='u_r6'",
    },
    DisableCase {
        name: "team_disabled",
        key: "agw-281-r7-team-disabled",
        reason: "team_disabled",
        off_sql: "UPDATE teams SET enabled=0 WHERE id='tm_r7'",
        on_sql: "UPDATE teams SET enabled=1 WHERE id='tm_r7'",
    },
    DisableCase {
        name: "project_disabled",
        key: "agw-281-r8-project-disabled",
        reason: "project_disabled",
        off_sql: "UPDATE projects SET enabled=0 WHERE id='p_r8'",
        on_sql: "UPDATE projects SET enabled=1 WHERE id='p_r8'",
    },
    DisableCase {
        name: "agent_disabled",
        key: "agw-281-r9-agent-disabled",
        reason: "agent_disabled",
        off_sql: "UPDATE agents SET enabled=0 WHERE id='a_r9'",
        on_sql: "UPDATE agents SET enabled=1 WHERE id='a_r9'",
    },
    DisableCase {
        name: "agent_kill_switch",
        key: "agw-281-r10-agent-kill",
        reason: "agent_disabled",
        off_sql: "UPDATE agents SET kill_switch=1 WHERE id='a_r10'",
        on_sql: "UPDATE agents SET kill_switch=0 WHERE id='a_r10'",
    },
    DisableCase {
        name: "organization_disabled",
        key: "agw-281-r11-org-disabled",
        reason: "organization_disabled",
        off_sql: "UPDATE organizations SET enabled=0 WHERE id='o_r11'",
        on_sql: "UPDATE organizations SET enabled=1 WHERE id='o_r11'",
    },
];

#[tokio::test]
async fn ac3_disable_or_missing_member_fails_closed_and_recovers_without_reload() {
    let control = "agw-281-ctl-ac3";
    let keys = [
        LiteKey::new("k-ctl", control)
            .user("u_ctl")
            .team("tm_ctl")
            .org("o_ctl"),
        LiteKey::new("k-r1", "agw-281-r1-user-flag")
            .user("u_r1")
            .org("o1"),
        LiteKey::new("k-r2", "agw-281-r2-user-status")
            .user("u_r2")
            .org("o1"),
        LiteKey::new("k-r3", "agw-281-r3-org-member-missing")
            .user("u_r3")
            .org("o1"),
        LiteKey::new("k-r4", "agw-281-r4-org-member-disabled")
            .user("u_r4")
            .org("o1"),
        LiteKey::new("k-r5", "agw-281-r5-team-member-missing")
            .user("u_r5")
            .team("tm1")
            .org("o1"),
        LiteKey::new("k-r6", "agw-281-r6-team-member-disabled")
            .user("u_r6")
            .team("tm1")
            .org("o1"),
        LiteKey::new("k-r7", "agw-281-r7-team-disabled").team("tm_r7"),
        LiteKey::new("k-r8", "agw-281-r8-project-disabled")
            .user("u_r8")
            .team("tm1")
            .project("p_r8")
            .org("o1"),
        LiteKey::new("k-r9", "agw-281-r9-agent-disabled")
            .agent("a_r9")
            .org("o1"),
        LiteKey::new("k-r10", "agw-281-r10-agent-kill")
            .agent("a_r10")
            .org("o1"),
        LiteKey::new("k-r11", "agw-281-r11-org-disabled")
            .user("u_r11")
            .org("o_r11"),
    ];
    let db = build_db(SEED_AC3, &keys).await;
    let usage = TempFile::new("aigateway-usage281-ac3");
    let (upstream, mut gw) = spawn_with_usage(&db, &usage.path).await;
    let process_id = gw.child.id();
    let forbidden: Vec<&str> = keys.iter().map(|key| key.plaintext).collect();
    let mut rejections = Vec::new();

    for case in &DISABLE_CASES {
        exec_sql(&db.path, case.off_sql).await;
        for entry in Entry::INFERENCE {
            let cred = match entry {
                Entry::Messages => Cred::bearer(case.key),
                Entry::Chat => Cred::api_key(case.key),
                _ => Cred::bearer(case.key),
            };
            assert_rejected(
                entry,
                cred,
                &gw,
                &upstream,
                case.reason,
                &forbidden,
                &mut rejections,
            )
            .await;
            let _ = assert_allowed(
                entry,
                &Cred::bearer(control),
                &gw,
                &upstream,
                "AC-3 无关对照密钥",
            )
            .await;
        }
        exec_sql(&db.path, case.on_sql).await;
        for entry in Entry::INFERENCE {
            let cred = match entry {
                Entry::Messages => Cred::api_key(case.key),
                Entry::Chat => Cred::bearer(case.key),
                _ => Cred::api_key(case.key),
            };
            let _ = assert_allowed(entry, &cred, &gw, &upstream, case.name).await;
        }
    }

    let rows = wait_rejected_rows(&usage.path, rejections.len()).await;
    wait_usage_count(&usage.path, 66).await;
    tokio::time::sleep(Duration::from_millis(150)).await;
    let log = read_log(&gw).await;
    verify_trace(&rejections, &log, &rows, &usage.path).await;
    for reason in [
        "user_disabled",
        "org_member_missing",
        "org_member_disabled",
        "team_member_missing",
        "team_member_disabled",
        "team_disabled",
        "project_disabled",
        "agent_disabled",
        "organization_disabled",
    ] {
        assert!(log.contains(reason), "日志应记录失败原因 {reason}");
    }
    for key in &forbidden {
        assert!(!log.contains(*key), "网关日志不得含密钥明文 {key}");
    }
    assert_eq!(
        gw.child.id(),
        process_id,
        "网关进程不得被重启（恢复免重载）"
    );
    assert!(
        gw.child.try_wait().expect("try_wait").is_none(),
        "网关进程应仍在运行"
    );
}

// ─── AC-4：租户不一致 ────────────────────────────────────────────────────────

const SEED_AC4: &str = "
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o1','t1','internal',1);
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u1','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_t2','t2',1,'active');
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u1','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_t2','o1',1);
    INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm1','t1','o1',1);
    INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm_t2','t2','o1',1);
    INSERT INTO team_memberships (team_id, user_id, enabled) VALUES ('tm1','u1',1);
    INSERT INTO projects (id, tenant_id, team_id, enabled) VALUES ('p1','t1','tm1',1);
    INSERT INTO projects (id, tenant_id, team_id, enabled) VALUES ('p_t2','t2','tm1',1);
    INSERT INTO agents (id, tenant_id, enabled, kill_switch) VALUES ('a1','t1',1,0);
    INSERT INTO agents (id, tenant_id, enabled, kill_switch) VALUES ('a_t2','t2',1,0);
";

#[tokio::test]
async fn ac4_tenant_mismatch_fails_closed_across_inference_entries_and_presentations() {
    // 5 类租户不一致：密钥租户分别与组织、团队、项目、用户、Agent 行不一致。
    let mismatch_keys = [
        LiteKey::new("k-tenant-org", "agw-281-tenant-org")
            .tenant("t2")
            .team("tm1"),
        LiteKey::new("k-tenant-team", "agw-281-tenant-team")
            .user("u1")
            .team("tm_t2")
            .org("o1"),
        LiteKey::new("k-tenant-project", "agw-281-tenant-project")
            .user("u1")
            .team("tm1")
            .project("p_t2")
            .org("o1"),
        LiteKey::new("k-tenant-user", "agw-281-tenant-user")
            .user("u_t2")
            .org("o1"),
        LiteKey::new("k-tenant-agent", "agw-281-tenant-agent")
            .agent("a_t2")
            .org("o1"),
    ];
    let allowed_keys = [
        LiteKey::new("k-ok-team", "agw-281-ok-team-ac4").team("tm1"),
        LiteKey::new("k-ok-full", "agw-281-ok-full-ac4")
            .user("u1")
            .team("tm1")
            .project("p1")
            .agent("a1")
            .org("o1"),
    ];
    let mut keys: Vec<LiteKey> = mismatch_keys.to_vec();
    keys.extend(allowed_keys.iter().cloned());
    let db = build_db(SEED_AC4, &keys).await;
    let usage = TempFile::new("aigateway-usage281-ac4");
    let (upstream, gw) = spawn_with_usage(&db, &usage.path).await;
    let forbidden: Vec<&str> = keys.iter().map(|key| key.plaintext).collect();
    let mut rejections = Vec::new();

    for entry in Entry::INFERENCE {
        for key in &mismatch_keys {
            for cred in [Cred::bearer(key.plaintext), Cred::api_key(key.plaintext)] {
                assert_rejected(
                    entry,
                    cred,
                    &gw,
                    &upstream,
                    "tenant_mismatch",
                    &forbidden,
                    &mut rejections,
                )
                .await;
            }
        }
        for key in &allowed_keys {
            for cred in [Cred::bearer(key.plaintext), Cred::api_key(key.plaintext)] {
                let _ = assert_allowed(entry, &cred, &gw, &upstream, key.id).await;
            }
        }
    }

    let rows = wait_rejected_rows(&usage.path, rejections.len()).await;
    wait_usage_count(&usage.path, 12).await;
    tokio::time::sleep(Duration::from_millis(150)).await;
    let log = read_log(&gw).await;
    verify_trace(&rejections, &log, &rows, &usage.path).await;
    for key in &forbidden {
        assert!(!log.contains(*key), "网关日志不得含密钥明文 {key}");
    }
    assert_eq!(
        rejections.len(),
        30,
        "5 类租户不一致 × 3 推理入口 × 2 出示方式"
    );
    assert_eq!(
        upstream.received_requests().await.expect("recorded").len(),
        12,
        "租户一致对照 2 把 × 3 入口 × 2 出示方式到达上游"
    );
}

// ─── AC-5：统一拒绝、按请求编号追溯、无用量、修复恢复 ───────────────────────

const SEED_AC5: &str = "
    INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o1','t1','internal',1);
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u1','t1',1,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_dis','t1',0,'active');
    INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u_fix','t1',1,'disabled');
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u1','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_dis','o1',1);
    INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u_fix','o1',1);
    INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm1','t1','o1',1);
    INSERT INTO team_memberships (team_id, user_id, enabled) VALUES ('tm1','u1',1);
    INSERT INTO agents (id, tenant_id, enabled, kill_switch) VALUES ('a1','t1',1,0);
";

#[tokio::test]
async fn ac5_unified_rejection_trace_no_usage_and_repair_recovers_without_reload() {
    let keys = [
        LiteKey::new("k-disabled", "agw-281-ac5-disabled")
            .user("u1")
            .org("o1")
            .disabled(),
        LiteKey::new("k-owner-missing", "agw-281-ac5-owner-missing").org("o1"),
        LiteKey::new("k-tenant", "agw-281-ac5-tenant")
            .tenant("t2")
            .user("u1")
            .org("o1"),
        LiteKey::new("k-user-disabled", "agw-281-ac5-user-disabled")
            .user("u_dis")
            .org("o1"),
        LiteKey::new("k-fix", "agw-281-ac5-fix")
            .user("u_fix")
            .org("o1"),
    ];
    let db = build_db(SEED_AC5, &keys).await;
    let usage = TempFile::new("aigateway-usage281-ac5");
    let (upstream, gw) = spawn_with_usage(&db, &usage.path).await;
    let unknown = "agw-281-ac5-unknown";
    let forbidden = [
        "agw-281-ac5-unknown",
        "agw-281-ac5-disabled",
        "agw-281-ac5-owner-missing",
        "agw-281-ac5-tenant",
        "agw-281-ac5-user-disabled",
        "agw-281-ac5-fix",
    ];
    let cases = [
        (unknown, "unknown_key"),
        ("agw-281-ac5-disabled", "key_disabled"),
        ("agw-281-ac5-owner-missing", "key_owner_missing"),
        ("agw-281-ac5-tenant", "tenant_mismatch"),
        ("agw-281-ac5-user-disabled", "user_disabled"),
    ];
    let mut rejections = Vec::new();

    for entry in Entry::ALL {
        let mut bodies: HashSet<String> = HashSet::new();
        for (index, (key, reason)) in cases.iter().enumerate() {
            let key: &'static str = *key;
            let reason: &'static str = *reason;
            let cred = if index % 2 == 0 {
                Cred::bearer(key)
            } else {
                Cred::api_key(key)
            };
            let before = upstream.received_requests().await.expect("recorded").len();
            let (status, body, request_id, _) = send(entry, &cred, &gw.base).await;
            assert_eq!(status, 401, "{entry:?} {reason} 应 401");
            assert_eq!(body, entry.expected_401_body(), "{entry:?} 统一 401 信封");
            bodies.insert(body.clone());
            assert!(!body.contains(reason), "响应不得泄露原因 {reason}: {body}");
            for secret in forbidden {
                assert!(!body.contains(secret), "响应不得泄露密钥 {secret}");
            }
            assert_eq!(
                upstream.received_requests().await.expect("recorded").len(),
                before,
                "{entry:?} 认证失败不得触达上游"
            );
            let rid = request_id.expect("401 应带 x-request-id");
            assert!(!rid.is_empty());
            rejections.push(Rejection {
                request_id: rid,
                entry,
                reason,
                cred,
            });
        }
        assert_rejected(
            entry,
            Cred::none(),
            &gw,
            &upstream,
            "malformed_authorization",
            &forbidden,
            &mut rejections,
        )
        .await;
        bodies.insert(entry.expected_401_body().to_string());
        assert_eq!(
            bodies.len(),
            1,
            "{entry:?} 同入口同协议下不同断链原因响应体必须逐字一致"
        );
    }
    assert_eq!(rejections.len(), 30, "5 入口 ×（5 类原因 + 缺凭据）");

    // 修复某个断链原因（用户状态改回 active），不重载立即恢复。
    exec_sql(
        &db.path,
        "UPDATE users SET status='active' WHERE id='u_fix'",
    )
    .await;
    let rid = assert_allowed(
        Entry::Messages,
        &Cred::bearer("agw-281-ac5-fix"),
        &gw,
        &upstream,
        "AC-5 修复后恢复",
    )
    .await
    .expect("成功响应应带 x-request-id");

    let rows = wait_rejected_rows(&usage.path, rejections.len()).await;
    wait_usage_count(&usage.path, 1).await;
    tokio::time::sleep(Duration::from_millis(150)).await;
    let log = read_log(&gw).await;
    verify_trace(&rejections, &log, &rows, &usage.path).await;
    assert_eq!(
        json_events(&log, "identity rejected").len(),
        rejections.len(),
        "每次拒绝恰有一条身份失败日志"
    );
    assert_eq!(
        json_events(&log, "request_rejected").len(),
        rejections.len(),
        "每次拒绝恰有一条 request_rejected 日志"
    );
    for secret in forbidden {
        assert!(!log.contains(secret), "网关日志不得含密钥明文 {secret}");
    }
    let pool = open_ro(&usage.path).await;
    let row =
        sqlx::query("SELECT subject_kind, subject_id FROM usage_events WHERE request_id = ?1")
            .bind(&rid)
            .fetch_one(&pool)
            .await
            .expect("修复后应有用量记录");
    assert_eq!(row.get::<String, _>("subject_kind"), "person");
    assert_eq!(row.get::<String, _>("subject_id"), "u_fix");
    let rejected_leak: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM rejected_requests WHERE request_id = ?1 OR reason NOT IN ('unknown_key','key_disabled','key_owner_missing','tenant_mismatch','user_disabled','malformed_authorization')",
    )
    .bind(&rid)
    .fetch_one(&pool)
    .await
    .expect("计数校验");
    pool.close().await;
    assert_eq!(
        rejected_leak, 0,
        "成功请求不得写拒绝记录，拒绝原因必须在固定集合内"
    );
}
