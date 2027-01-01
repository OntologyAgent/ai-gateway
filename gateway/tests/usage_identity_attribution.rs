//! #280 每把 key 都能认出调用者：数据面黑盒集成测试。
//!
//! 全部经真实网关子进程 + 可编程 TCP / wiremock 假上游 + 临时身份库 / 登记库 / 用量库：
//! - AC-1：五类密钥（个人、团队成员、团队、服务账号、Agent）经三个推理入口
//!   （Anthropic Messages、OpenAI Chat、OpenAI Responses）非流式与流式成功请求，
//!   `key_type` 与既有主体 / 组织 / 租户可区分、团队与服务账号不混、无敏感凭据；
//!   事件 JSON、SQLite 写入、用量库 v9→v10 迁移、未迁移库写失败计数不阻塞转发；
//! - AC-2：同一主体多把密钥识别一致、不同主体与组织不混淆、`virtual_key_id` 可分辨；
//! - AC-3：请求声明与伪造身份头不改变识别、`key_project_id` 保留密钥默认项目、
//!   项目组合口径、应用/工具不加密钥侧字段、统计 / 配额 / 审计面不变。
mod common;

use std::{
    collections::HashMap,
    net::SocketAddr,
    path::{Path, PathBuf},
    time::{Duration, Instant},
};

use common::{
    gateway_bin, mock_upstream, read_log, spawn_gateway, usage_facts, TempDb, TestGateway,
};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::{Row, SqlitePool};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpListener, TcpStream},
};
use wiremock::{matchers::method, Mock, ResponseTemplate};

const ANTHROPIC_OK: &str = r#"{"id":"msg_280","type":"message","role":"assistant","model":"deepseek-chat","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":3,"output_tokens":4}}"#;
const ERROR_500: &str =
    r#"{"type":"error","error":{"type":"server_error","message":"upstream failed"}}"#;
const ANTHROPIC_SSE: &str = concat!(
    "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_280\",\"model\":\"deepseek-chat\",\"usage\":{\"input_tokens\":3}}}\n\n",
    "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\n",
    "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"ok\"}}\n\n",
    "event: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":0}\n\n",
    "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":4}}\n\n",
    "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
);
const LOOPBACK: &[(&str, &str)] = &[
    ("NO_PROXY", "127.0.0.1,localhost"),
    ("no_proxy", "127.0.0.1,localhost"),
];

/// 既有用量事件字段（#279/#352/#98 口径），本议题只在末尾追加 key_type、key_project_id。
const BASE_FACT_KEYS: &[&str] = &[
    "ts",
    "request_id",
    "tenant_id",
    "virtual_key_id",
    "subject_kind",
    "subject_id",
    "org_id",
    "org_kind",
    "user_id",
    "team_id",
    "agent_id",
    "project_id",
    "project_source",
    "application_id",
    "application_source",
    "tool_id",
    "tool_source",
    "provider",
    "endpoint_id",
    "model",
    "tokens_in",
    "tokens_out",
    "cached_tokens",
    "usage_state",
    "latency_ms",
    "ttft_ms",
    "status_code",
    "upstream_attempts",
    "circuit_probe",
];

const FORBIDDEN_EVENT_FIELDS: &[&str] = &[
    "request_project_id",
    "key_application_id",
    "key_tool_id",
    "authorization",
    "key_hash",
    "prompt",
    "body",
    "content",
];

const KEY_TYPES: &[&str] = &[
    "personal",
    "team_member",
    "team",
    "service_account",
    "agent",
];

// ─── 可编程假上游 ────────────────────────────────────────────────────────────

#[derive(Clone, Copy)]
enum Behavior {
    /// 返回 200：按请求体是否 `"stream":true` 回 JSON 或 Anthropic SSE。
    RespondOk,
    /// 返回上游 500。
    Respond500,
    /// 读完请求立即断开（拿不到响应头）。
    CloseAfterRead,
}

async fn read_request_body(sock: &mut TcpStream) -> String {
    let mut buf = vec![0u8; 65536];
    let mut total = 0usize;
    let head_end = loop {
        let n = match sock.read(&mut buf[total..]).await {
            Ok(n) => n,
            Err(_) => return String::new(),
        };
        if n == 0 {
            return String::new();
        }
        total += n;
        if let Some(p) = buf[..total].windows(4).position(|w| w == b"\r\n\r\n") {
            break p + 4;
        }
    };
    let head = String::from_utf8_lossy(&buf[..head_end]).to_string();
    let content_length: usize = head
        .lines()
        .find(|l| l.to_ascii_lowercase().starts_with("content-length:"))
        .and_then(|l| l.split(':').nth(1).unwrap().trim().parse().ok())
        .unwrap_or(0);
    let mut got = total - head_end;
    while got < content_length {
        match sock.read(&mut buf).await {
            Ok(0) | Err(_) => break,
            Ok(n) => got += n,
        }
    }
    let end = (head_end + content_length).min(buf.len());
    let body = if head_end < end {
        &buf[head_end..end]
    } else {
        &[]
    };
    String::from_utf8_lossy(body).to_string()
}

async fn spawn_fake(script: Vec<Behavior>) -> SocketAddr {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move {
        let mut i = 0usize;
        loop {
            let (mut sock, _) = match listener.accept().await {
                Ok(v) => v,
                Err(_) => break,
            };
            let behavior = script
                .get(i)
                .or_else(|| script.last())
                .copied()
                .unwrap_or(Behavior::RespondOk);
            i += 1;
            tokio::spawn(async move {
                let body = read_request_body(&mut sock).await;
                match behavior {
                    Behavior::CloseAfterRead => {
                        let _ = sock.shutdown().await;
                    }
                    Behavior::RespondOk => {
                        let stream = body.contains("\"stream\":true");
                        let (content_type, payload) = if stream {
                            ("text/event-stream", ANTHROPIC_SSE)
                        } else {
                            ("application/json", ANTHROPIC_OK)
                        };
                        let resp = format!(
                            "HTTP/1.1 200 OK\r\ncontent-type: {content_type}\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{}",
                            payload.len(),
                            payload
                        );
                        let _ = sock.write_all(resp.as_bytes()).await;
                        let _ = sock.shutdown().await;
                    }
                    Behavior::Respond500 => {
                        let resp = format!(
                            "HTTP/1.1 500 Internal Server Error\r\ncontent-type: application/json\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{}",
                            ERROR_500.len(),
                            ERROR_500
                        );
                        let _ = sock.write_all(resp.as_bytes()).await;
                        let _ = sock.shutdown().await;
                    }
                }
            });
        }
    });
    addr
}

// ─── 身份库夹具（五类归属 + 内部 / 外部组织 + 多主体）────────────────────────

#[derive(Clone, Copy)]
struct KeySpec {
    id: &'static str,
    plaintext: &'static str,
    tenant: &'static str,
    user_id: Option<&'static str>,
    organization_id: Option<&'static str>,
    team_id: Option<&'static str>,
    /// 密钥所有者项目（`virtual_keys.project_id`）；只用于证明 `key_project_id` 取默认项目列。
    project_id: Option<&'static str>,
    agent_id: Option<&'static str>,
    is_service_account: bool,
    default_project_id: Option<&'static str>,
    default_application_id: Option<&'static str>,
    default_tool_id: Option<&'static str>,
}

impl KeySpec {
    fn base(
        id: &'static str,
        plaintext: &'static str,
        user_id: Option<&'static str>,
        organization_id: &'static str,
        team_id: Option<&'static str>,
    ) -> Self {
        Self {
            id,
            plaintext,
            tenant: "t1",
            user_id,
            organization_id: Some(organization_id),
            team_id,
            project_id: None,
            agent_id: None,
            is_service_account: false,
            default_project_id: None,
            default_application_id: None,
            default_tool_id: None,
        }
    }
}

/// 五类归属：个人、团队成员、团队、服务账号、Agent；另加对照主体 / 组织与项目组合所需密钥。
fn key_specs() -> Vec<KeySpec> {
    vec![
        KeySpec {
            default_project_id: Some("p-key-personal"),
            ..KeySpec::base(
                "k-personal",
                "agw-280-key-personal-0123456789",
                Some("u1"),
                "o1",
                None,
            )
        },
        KeySpec {
            default_project_id: Some("p-second"),
            ..KeySpec::base(
                "k-personal-2",
                "agw-280-key-personal2-0123456789",
                Some("u1"),
                "o1",
                None,
            )
        },
        KeySpec {
            default_project_id: Some("p-key-tm"),
            ..KeySpec::base(
                "k-team-member",
                "agw-280-key-team-member-0123456789",
                Some("u1"),
                "o1",
                Some("tm1"),
            )
        },
        KeySpec {
            default_project_id: Some("p-key-team"),
            ..KeySpec::base(
                "k-team",
                "agw-280-key-team-0123456789",
                None,
                "o1",
                Some("tm1"),
            )
        },
        KeySpec {
            default_project_id: Some("p-second"),
            ..KeySpec::base(
                "k-team-2",
                "agw-280-key-team2-0123456789",
                None,
                "o1",
                Some("tm1"),
            )
        },
        KeySpec {
            is_service_account: true,
            default_project_id: Some("p-key-sa"),
            ..KeySpec::base(
                "k-service-account",
                "agw-280-key-service-account-0123456789",
                None,
                "o1",
                Some("tm1"),
            )
        },
        KeySpec {
            agent_id: Some("a1"),
            default_project_id: Some("p-key-agent"),
            ..KeySpec::base("k-agent", "agw-280-key-agent-0123456789", None, "o1", None)
        },
        KeySpec {
            agent_id: Some("a1"),
            default_project_id: Some("p-key-agent-2"),
            ..KeySpec::base(
                "k-agent-2",
                "agw-280-key-agent2-0123456789",
                None,
                "o1",
                None,
            )
        },
        KeySpec {
            default_project_id: Some("p-ext"),
            ..KeySpec::base(
                "k-external",
                "agw-280-key-external-0123456789",
                Some("u4"),
                "o2",
                None,
            )
        },
        KeySpec {
            default_project_id: Some("p-u2"),
            ..KeySpec::base("k-u2", "agw-280-key-u2-0123456789", Some("u2"), "o1", None)
        },
        KeySpec {
            default_project_id: Some("p-u3"),
            ..KeySpec::base("k-u3", "agw-280-key-u3-0123456789", Some("u3"), "o3", None)
        },
        // 团队成员密钥：密钥默认归属项目 p-default 与所有者项目 p-owner 不同，
        // 用于证明 key_project_id 取 default_project_id 而不是所有者项目列。
        KeySpec {
            project_id: Some("p-owner"),
            default_project_id: Some("p-default"),
            default_application_id: Some("app-key"),
            default_tool_id: Some("tool-key"),
            ..KeySpec::base(
                "k-override",
                "agw-280-key-override-0123456789",
                Some("u1"),
                "o1",
                Some("tm1"),
            )
        },
        KeySpec {
            ..KeySpec::base(
                "k-no-binding",
                "agw-280-key-no-binding-0123456789",
                Some("u1"),
                "o1",
                None,
            )
        },
        KeySpec {
            default_project_id: Some("bad value"),
            ..KeySpec::base(
                "k-bad-binding",
                "agw-280-key-bad-binding-0123456789",
                Some("u1"),
                "o1",
                None,
            )
        },
        KeySpec {
            default_project_id: Some("   "),
            ..KeySpec::base(
                "k-blank-binding",
                "agw-280-key-blank-binding-0123456789",
                Some("u1"),
                "o1",
                None,
            )
        },
        KeySpec {
            default_project_id: Some("  p-trim  "),
            ..KeySpec::base(
                "k-trim-binding",
                "agw-280-key-trim-binding-0123456789",
                Some("u1"),
                "o1",
                None,
            )
        },
    ]
}

fn key_spec(id: &str) -> KeySpec {
    key_specs()
        .into_iter()
        .find(|key| key.id == id)
        .unwrap_or_else(|| panic!("测试夹具缺少密钥 {id}"))
}

fn key_hash(plaintext: &str) -> String {
    Sha256::digest(plaintext.as_bytes())
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

async fn build_identity_db(keys: &[KeySpec]) -> TempDb {
    let path = std::env::temp_dir().join(format!(
        "aigateway-280-keys-{}.db",
        uuid::Uuid::new_v4().simple()
    ));
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(&path)
                .create_if_missing(true),
        )
        .await
        .expect("open fixture key db");
    for ddl in [
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT)",
    ] {
        sqlx::query(ddl).execute(&pool).await.expect("create table");
    }
    for seed in [
        "INSERT INTO organizations VALUES ('o1','t1','internal',1)",
        "INSERT INTO organizations VALUES ('o2','t1','external',1)",
        "INSERT INTO organizations VALUES ('o3','t1','internal',1)",
        "INSERT INTO users VALUES ('u1','t1',1,'active')",
        "INSERT INTO users VALUES ('u2','t1',1,'active')",
        "INSERT INTO users VALUES ('u3','t1',1,'active')",
        "INSERT INTO users VALUES ('u4','t1',1,'active')",
        "INSERT INTO organization_memberships VALUES ('u1','o1',1)",
        "INSERT INTO organization_memberships VALUES ('u2','o1',1)",
        "INSERT INTO organization_memberships VALUES ('u3','o3',1)",
        "INSERT INTO organization_memberships VALUES ('u4','o2',1)",
        "INSERT INTO teams VALUES ('tm1','t1','o1',1)",
        "INSERT INTO teams VALUES ('tm2','t1','o1',1)",
        "INSERT INTO teams VALUES ('tm-ext','t1','o2',1)",
        "INSERT INTO team_memberships VALUES ('tm1','u1',1)",
        "INSERT INTO team_memberships VALUES ('tm2','u2',1)",
        "INSERT INTO team_memberships VALUES ('tm-ext','u4',1)",
        "INSERT INTO projects VALUES ('p-owner','t1','tm1',1)",
        "INSERT INTO projects VALUES ('p-default','t1','tm1',1)",
        "INSERT INTO projects VALUES ('p-second','t1','tm1',1)",
        "INSERT INTO projects VALUES ('p-ext','t1','tm-ext',1)",
        "INSERT INTO agents VALUES ('a1','t1',1,0)",
        "INSERT INTO agents VALUES ('a2','t1',1,0)",
    ] {
        sqlx::query(seed).execute(&pool).await.expect("seed");
    }
    for key in keys {
        sqlx::query(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id, team_id, project_id, agent_id, is_service_account, default_project_id, default_application_id, default_tool_id) \
             VALUES (?1,?2,?3,1,?4,?5,?6,?7,?8,?9,?10,?11,?12)",
        )
        .bind(key.id)
        .bind(key.tenant)
        .bind(key_hash(key.plaintext))
        .bind(key.user_id)
        .bind(key.organization_id)
        .bind(key.team_id)
        .bind(key.project_id)
        .bind(key.agent_id)
        .bind(i64::from(key.is_service_account))
        .bind(key.default_project_id)
        .bind(key.default_application_id)
        .bind(key.default_tool_id)
        .execute(&pool)
        .await
        .expect("insert key");
    }
    pool.close().await;
    TempDb { path }
}

// ─── 临时目录 / 网关 / SQLite 辅助 ───────────────────────────────────────────

struct TempDir {
    path: PathBuf,
}

impl TempDir {
    fn new(tag: &str) -> Self {
        let path = std::env::temp_dir().join(format!(
            "aigateway-280-{tag}-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&path).expect("建临时目录");
        Self { path }
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.path);
    }
}

fn client() -> reqwest::Client {
    reqwest::Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(10))
        .build()
        .unwrap()
}

async fn spawn_vk(upstream_base: &str, db: &TempDb, extra: &[(&str, &str)]) -> TestGateway {
    let path = db.path.to_string_lossy().into_owned();
    let mut env = vec![
        ("GATEWAY_KEYS_STORE", "sqlite"),
        ("GATEWAY_KEYS_SQLITE_PATH", path.as_str()),
        ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
        ("GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS", "500"),
        ("GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS", "1000"),
    ];
    env.extend_from_slice(LOOPBACK);
    env.extend_from_slice(extra);
    spawn_gateway(upstream_base, &env).await
}

async fn post_path(
    gw: &TestGateway,
    path: &str,
    key: &str,
    body: &str,
    headers: &[(&str, &str)],
) -> (u16, String, String) {
    let mut req = client()
        .post(format!("{}{path}", gw.base))
        .header("authorization", format!("Bearer {key}"))
        .header("content-type", "application/json")
        .body(body.to_string());
    for (name, value) in headers {
        req = req.header(*name, *value);
    }
    let resp = req.send().await.expect("send request");
    let status = resp.status().as_u16();
    let request_id = resp
        .headers()
        .get("x-request-id")
        .and_then(|v| v.to_str().ok())
        .unwrap_or_default()
        .to_string();
    let text = resp.text().await.unwrap_or_default();
    (status, text, request_id)
}

fn tail(s: &str, max: usize) -> &str {
    if s.len() <= max {
        s
    } else {
        let mut start = s.len() - max;
        while !s.is_char_boundary(start) {
            start += 1;
        }
        &s[start..]
    }
}

async fn wait_facts(gw: &TestGateway, ids: &[String]) -> HashMap<String, Value> {
    let deadline = Instant::now() + Duration::from_secs(60);
    loop {
        let facts = usage_facts(&read_log(gw).await);
        let mut found = HashMap::new();
        for fact in facts {
            if let Some(id) = fact.get("request_id").and_then(Value::as_str) {
                if ids.iter().any(|wanted| wanted == id) {
                    found.insert(id.to_string(), fact);
                }
            }
        }
        if ids.iter().all(|id| found.contains_key(id)) {
            return found;
        }
        assert!(
            Instant::now() < deadline,
            "等待 {} 条用量事件超时，已有 {}/{}；日志末尾：\n{}",
            ids.len(),
            found.len(),
            ids.len(),
            tail(&read_log(gw).await, 2048)
        );
        tokio::time::sleep(Duration::from_millis(25)).await;
    }
}

async fn wait_fact(gw: &TestGateway, request_id: &str) -> Value {
    let ids = vec![request_id.to_string()];
    let mut facts = wait_facts(gw, &ids).await;
    facts.remove(request_id).expect("事件存在")
}

async fn open_sqlite(path: &Path) -> SqlitePool {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("打开 SQLite")
}

async fn table_columns(path: &Path, table: &str) -> Vec<(String, String, bool)> {
    let pool = open_sqlite(path).await;
    let rows = sqlx::query(sqlx::AssertSqlSafe(format!(
        "PRAGMA table_info(\"{table}\")"
    )))
    .fetch_all(&pool)
    .await
    .expect("读表结构");
    pool.close().await;
    rows.iter()
        .map(|row| {
            (
                row.get::<String, _>("name"),
                row.get::<String, _>("type"),
                row.get::<i64, _>("notnull") == 0,
            )
        })
        .collect()
}

fn column_names(cols: &[(String, String, bool)]) -> Vec<&str> {
    cols.iter().map(|(name, _, _)| name.as_str()).collect()
}

fn assert_field(fact: &Value, name: &str, expected: Option<&str>, ctx: &str) {
    let obj = fact
        .as_object()
        .unwrap_or_else(|| panic!("事件必须是对象: {ctx}: {fact}"));
    assert!(obj.contains_key(name), "事件缺少字段 {name}: {ctx}: {fact}");
    assert_eq!(
        obj[name],
        json!(expected),
        "字段 {name} 不符: {ctx}: {fact}"
    );
}

fn assert_fact_shape(fact: &Value, ctx: &str) {
    let obj = fact
        .as_object()
        .unwrap_or_else(|| panic!("事件必须是对象: {ctx}: {fact}"));
    let mut keys: Vec<&str> = obj.keys().map(String::as_str).collect();
    keys.sort_unstable();
    let mut expected: Vec<&str> = BASE_FACT_KEYS
        .iter()
        .copied()
        .chain(["key_type", "key_project_id"])
        .collect();
    expected.sort_unstable();
    assert_eq!(
        keys, expected,
        "事件字段集合只能是既有字段 + key_type + key_project_id: {ctx}: {fact}"
    );
    for name in FORBIDDEN_EVENT_FIELDS {
        assert!(
            !obj.contains_key(*name),
            "事件不得出现字段 {name}: {ctx}: {fact}"
        );
    }
    let key_type = fact["key_type"]
        .as_str()
        .unwrap_or_else(|| panic!("key_type 必须是固定类别字符串: {ctx}: {fact}"));
    assert!(
        KEY_TYPES.contains(&key_type),
        "key_type 只能是五类之一: {ctx}: {fact}"
    );
    assert!(
        fact["key_project_id"].is_null() || fact["key_project_id"].is_string(),
        "key_project_id 只能是字符串或 null: {ctx}: {fact}"
    );
}

// ─── 三个推理入口 ────────────────────────────────────────────────────────────

struct EntryCase {
    name: &'static str,
    path: &'static str,
    body: &'static str,
    stream_body: &'static str,
}

const ENTRIES: &[EntryCase] = &[
    EntryCase {
        name: "messages",
        path: "/v1/messages",
        body: r#"{"model":"deepseek-chat","messages":[{"role":"user","content":"hi"}]}"#,
        stream_body: r#"{"model":"deepseek-chat","messages":[{"role":"user","content":"hi"}],"stream":true}"#,
    },
    EntryCase {
        name: "chat",
        path: "/v1/chat/completions",
        body: r#"{"model":"deepseek-chat","messages":[{"role":"user","content":"hi"}]}"#,
        stream_body: r#"{"model":"deepseek-chat","messages":[{"role":"user","content":"hi"}],"stream":true}"#,
    },
    EntryCase {
        name: "responses",
        path: "/v1/responses",
        body: r#"{"model":"gpt-5","input":"hi"}"#,
        stream_body: r#"{"model":"gpt-5","input":"hi","stream":true}"#,
    },
];

struct IdentityExpect {
    key_type: &'static str,
    subject_kind: &'static str,
    subject_id: &'static str,
    org_id: &'static str,
    org_kind: &'static str,
    tenant_id: &'static str,
    user_id: Option<&'static str>,
    team_id: Option<&'static str>,
    agent_id: Option<&'static str>,
    key_project_id: Option<&'static str>,
}

fn identity_for(key_id: &str) -> IdentityExpect {
    match key_id {
        "k-personal" => IdentityExpect {
            key_type: "personal",
            subject_kind: "person",
            subject_id: "u1",
            org_id: "o1",
            org_kind: "internal",
            tenant_id: "t1",
            user_id: Some("u1"),
            team_id: None,
            agent_id: None,
            key_project_id: Some("p-key-personal"),
        },
        "k-team-member" => IdentityExpect {
            key_type: "team_member",
            subject_kind: "person",
            subject_id: "u1",
            org_id: "o1",
            org_kind: "internal",
            tenant_id: "t1",
            user_id: Some("u1"),
            team_id: Some("tm1"),
            agent_id: None,
            key_project_id: Some("p-key-tm"),
        },
        "k-team" => IdentityExpect {
            key_type: "team",
            subject_kind: "team",
            subject_id: "tm1",
            org_id: "o1",
            org_kind: "internal",
            tenant_id: "t1",
            user_id: None,
            team_id: Some("tm1"),
            agent_id: None,
            key_project_id: Some("p-key-team"),
        },
        "k-service-account" => IdentityExpect {
            key_type: "service_account",
            subject_kind: "team",
            subject_id: "tm1",
            org_id: "o1",
            org_kind: "internal",
            tenant_id: "t1",
            user_id: None,
            team_id: Some("tm1"),
            agent_id: None,
            key_project_id: Some("p-key-sa"),
        },
        "k-agent" => IdentityExpect {
            key_type: "agent",
            subject_kind: "agent",
            subject_id: "a1",
            org_id: "o1",
            org_kind: "internal",
            tenant_id: "t1",
            user_id: None,
            team_id: None,
            agent_id: Some("a1"),
            key_project_id: Some("p-key-agent"),
        },
        "k-external" => IdentityExpect {
            key_type: "personal",
            subject_kind: "person",
            subject_id: "u4",
            org_id: "o2",
            org_kind: "external",
            tenant_id: "t1",
            user_id: Some("u4"),
            team_id: None,
            agent_id: None,
            key_project_id: Some("p-ext"),
        },
        other => panic!("identity_for 缺少 {other}"),
    }
}

// ─── AC-1：五类归属 × 三个推理入口 ────────────────────────────────────────────

#[tokio::test]
async fn ac1_five_key_types_across_three_entries_non_stream_and_stream() {
    let db = build_identity_db(&key_specs()).await;
    let addr = spawn_fake(vec![Behavior::RespondOk]).await;
    let gw = spawn_vk(&format!("http://{addr}"), &db, &[]).await;

    let canonical = [
        "k-personal",
        "k-team-member",
        "k-team",
        "k-service-account",
        "k-agent",
        "k-external",
    ];
    let mut sent: Vec<(String, &'static str, bool, String)> = Vec::new();
    let mut ids = Vec::new();
    for key_id in canonical {
        let key = key_spec(key_id);
        for entry in ENTRIES {
            for stream in [false, true] {
                let body = if stream {
                    entry.stream_body
                } else {
                    entry.body
                };
                let (status, text, request_id) =
                    post_path(&gw, entry.path, key.plaintext, body, &[]).await;
                assert_eq!(
                    status, 200,
                    "{key_id} 经 {}（stream={stream}）应成功：{text}",
                    entry.name
                );
                assert!(!request_id.is_empty(), "响应应带 x-request-id");
                ids.push(request_id.clone());
                sent.push((key_id.to_string(), entry.name, stream, request_id));
            }
        }
    }
    let facts = wait_facts(&gw, &ids).await;
    for (key_id, entry, stream, request_id) in &sent {
        let fact = facts
            .get(request_id)
            .unwrap_or_else(|| panic!("缺少 {key_id}/{entry}/stream={stream} 的用量事件"));
        let ctx = format!("{key_id} {} stream={stream}", entry);
        assert_fact_shape(fact, &ctx);
        let exp = identity_for(key_id);
        assert_eq!(fact["virtual_key_id"], json!(key_id), "{ctx}");
        assert_eq!(fact["key_type"], json!(exp.key_type), "{ctx}");
        assert_eq!(fact["subject_kind"], json!(exp.subject_kind), "{ctx}");
        assert_eq!(fact["subject_id"], json!(exp.subject_id), "{ctx}");
        assert_eq!(fact["org_id"], json!(exp.org_id), "{ctx}");
        assert_eq!(fact["org_kind"], json!(exp.org_kind), "{ctx}");
        assert_eq!(fact["tenant_id"], json!(exp.tenant_id), "{ctx}");
        assert_field(fact, "user_id", exp.user_id, &ctx);
        assert_field(fact, "team_id", exp.team_id, &ctx);
        assert_field(fact, "agent_id", exp.agent_id, &ctx);
        assert_field(fact, "project_id", exp.key_project_id, &ctx);
        assert_field(fact, "project_source", Some("key"), &ctx);
        assert_field(fact, "key_project_id", exp.key_project_id, &ctx);
        assert_field(fact, "application_id", None, &ctx);
        assert_field(fact, "tool_id", None, &ctx);
        assert_eq!(fact["status_code"], json!(200), "{ctx}");
    }

    // 团队与服务账号（同一团队）主体字段相同但 key_type 必须可区分。
    let team_fact = sent
        .iter()
        .find(|(key_id, entry, stream, _)| key_id == "k-team" && *entry == "messages" && !*stream)
        .map(|(_, _, _, id)| facts.get(id).unwrap())
        .expect("team messages 事件");
    let sa_fact = sent
        .iter()
        .find(|(key_id, entry, stream, _)| {
            key_id == "k-service-account" && *entry == "messages" && !*stream
        })
        .map(|(_, _, _, id)| facts.get(id).unwrap())
        .expect("service_account messages 事件");
    assert_eq!(team_fact["subject_kind"], sa_fact["subject_kind"]);
    assert_eq!(team_fact["subject_id"], sa_fact["subject_id"]);
    assert_ne!(team_fact["key_type"], sa_fact["key_type"]);
}

#[tokio::test]
async fn ac1_error_and_disconnect_paths_record_key_fields() {
    let db = build_identity_db(&key_specs()).await;
    let key = key_spec("k-team-member");

    // 上游 500：三个入口都走同一收尾，仍写入归属类别与密钥项目。
    let addr = spawn_fake(vec![Behavior::Respond500]).await;
    let gw = spawn_vk(
        &format!("http://{addr}"),
        &db,
        &[
            ("GATEWAY_CIRCUIT_FAILURE_THRESHOLD", "10"),
            ("GATEWAY_UPSTREAM_MAX_RETRIES", "0"),
        ],
    )
    .await;
    let mut ids = Vec::new();
    let mut sent = Vec::new();
    for entry in ENTRIES {
        let (status, text, request_id) =
            post_path(&gw, entry.path, key.plaintext, entry.body, &[]).await;
        assert!(
            status == 500 || status == 502 || status == 503,
            "上游 500 应返回 5xx：{} {status} {text}",
            entry.name
        );
        ids.push(request_id.clone());
        sent.push((entry.name, status, request_id));
    }
    let facts = wait_facts(&gw, &ids).await;
    for (entry, status, request_id) in &sent {
        let fact = facts.get(request_id).expect("5xx 也应有事件");
        let ctx = format!("upstream500 {entry}");
        assert_fact_shape(fact, &ctx);
        assert_eq!(fact["key_type"], json!("team_member"), "{ctx}");
        assert_eq!(fact["key_project_id"], json!("p-key-tm"), "{ctx}");
        assert_eq!(fact["subject_id"], json!("u1"), "{ctx}");
        assert_eq!(
            fact["status_code"].as_u64(),
            Some(u64::from(*status)),
            "事件状态码应与响应一致：{ctx}"
        );
    }
    drop(gw);

    // 上游断连：转发失败（502）也必须留一条带身份字段的事件。
    let addr = spawn_fake(vec![Behavior::CloseAfterRead]).await;
    let gw = spawn_vk(&format!("http://{addr}"), &db, &[]).await;
    let (status, text, request_id) =
        post_path(&gw, "/v1/messages", key.plaintext, ENTRIES[0].body, &[]).await;
    assert_eq!(status, 502, "上游断连应返回 502：{text}");
    let fact = wait_fact(&gw, &request_id).await;
    assert_fact_shape(&fact, "disconnect");
    assert_eq!(fact["key_type"], json!("team_member"));
    assert_eq!(fact["key_project_id"], json!("p-key-tm"));
    assert_eq!(fact["status_code"], json!(502));
    assert_eq!(
        fact["provider"],
        Value::Null,
        "未拿到响应头 provider 为 null"
    );
}

#[tokio::test]
async fn ac1_usage_fact_shape_and_no_sensitive_values() {
    const REQUEST_SENTINEL: &str = "SENTINEL-REQUEST-BODY-280";
    let keys = key_specs();
    let db = build_identity_db(&keys).await;
    let addr = spawn_fake(vec![Behavior::RespondOk]).await;
    let gw = spawn_vk(&format!("http://{addr}"), &db, &[]).await;

    let mut ids = Vec::new();
    for key_id in [
        "k-personal",
        "k-team-member",
        "k-team",
        "k-service-account",
        "k-agent",
        "k-override",
    ] {
        let key = key_spec(key_id);
        let body = format!(
            r#"{{"model":"deepseek-chat","messages":[{{"role":"user","content":"{REQUEST_SENTINEL}"}}]}}"#
        );
        let (status, text, request_id) =
            post_path(&gw, "/v1/messages", key.plaintext, &body, &[]).await;
        assert_eq!(status, 200, "{key_id}: {text}");
        ids.push(request_id);
    }
    let facts = wait_facts(&gw, &ids).await;
    for fact in facts.values() {
        assert_fact_shape(fact, "shape");
    }

    let log = read_log(&gw).await;
    let event_lines: Vec<&str> = log
        .lines()
        .filter(|line| line.contains("\"usage_fact\""))
        .collect();
    assert_eq!(event_lines.len(), ids.len(), "每次请求恰好一条用量事件");
    let mut banned: Vec<String> = vec![
        REQUEST_SENTINEL.to_string(),
        gw.upstream_key.clone(),
        gw.gateway_token.clone(),
    ];
    for key in &keys {
        banned.push(key.plaintext.to_string());
        banned.push(key_hash(key.plaintext));
    }
    for sentinel in &banned {
        assert!(
            !log.contains(sentinel),
            "日志不得包含敏感值或请求正文哨兵 {sentinel}"
        );
    }
    for line in &event_lines {
        for forbidden in FORBIDDEN_EVENT_FIELDS {
            assert!(
                !line.contains(&format!("\"{forbidden}\"")),
                "事件行不得出现字段 {forbidden}: {line}"
            );
        }
    }
}

#[tokio::test]
async fn ac1_usage_events_sqlite_sink_persists_key_fields_and_keeps_daily_summary() {
    let db = build_identity_db(&key_specs()).await;
    let addr = spawn_fake(vec![Behavior::RespondOk]).await;
    let dir = TempDir::new("sink");
    let usage_path = dir.path.join("usage.db");
    let usage_text = usage_path.to_string_lossy().into_owned();
    let extra = [
        ("GATEWAY_USAGE_SINK", "both"),
        ("GATEWAY_USAGE_SQLITE_PATH", usage_text.as_str()),
    ];
    let gw = spawn_vk(&format!("http://{addr}"), &db, &extra).await;

    let mut sent: Vec<(&'static str, Option<&'static str>, String)> = Vec::new();
    for key_id in [
        "k-personal",
        "k-team-member",
        "k-team",
        "k-service-account",
        "k-agent",
        "k-override",
    ] {
        let key = key_spec(key_id);
        let headers: &[(&str, &str)] = if key_id == "k-override" {
            &[("x-ai-gateway-project-id", "p-req")]
        } else {
            &[]
        };
        let (status, text, request_id) =
            post_path(&gw, "/v1/messages", key.plaintext, ENTRIES[0].body, headers).await;
        assert_eq!(status, 200, "{key_id}: {text}");
        sent.push((
            key_id,
            if key_id == "k-override" {
                Some("p-req")
            } else {
                None
            },
            request_id,
        ));
    }
    let ids: Vec<String> = sent.iter().map(|(_, _, id)| id.clone()).collect();
    // 事件写入包含日志 + SQLite 双写，先等日志确认已处理，再等 SQLite 行落盘。
    let _ = wait_facts(&gw, &ids).await;

    let deadline = Instant::now() + Duration::from_secs(60);
    loop {
        let pool = open_sqlite(&usage_path).await;
        let count: i64 = sqlx::query_scalar(
            "SELECT COUNT(*) FROM usage_events WHERE request_id IN (?1,?2,?3,?4,?5,?6)",
        )
        .bind(&ids[0])
        .bind(&ids[1])
        .bind(&ids[2])
        .bind(&ids[3])
        .bind(&ids[4])
        .bind(&ids[5])
        .fetch_one(&pool)
        .await
        .expect("数写入行");
        pool.close().await;
        if count == ids.len() as i64 {
            break;
        }
        assert!(
            Instant::now() < deadline,
            "等待 SQLite 写入超时：{count}/{}",
            ids.len()
        );
        tokio::time::sleep(Duration::from_millis(50)).await;
    }

    let cols = table_columns(&usage_path, "usage_events").await;
    let names = column_names(&cols);
    assert_eq!(
        &names[names.len() - 2..],
        &["key_type", "key_project_id"],
        "新列追加在表尾：{names:?}"
    );
    for (name, kind, nullable) in &cols {
        if name == "key_type" || name == "key_project_id" {
            assert_eq!(kind, "TEXT", "{name} 应为 TEXT");
            assert!(*nullable, "{name} 必须可空");
        }
    }

    let pool = open_sqlite(&usage_path).await;
    for (key_id, _request_project, request_id) in &sent {
        let row = sqlx::query(
            "SELECT virtual_key_id, key_type, key_project_id, subject_kind, subject_id, org_id, org_kind, \
             tenant_id, user_id, team_id, agent_id, project_id, project_source, application_id, \
             application_source, tool_id, tool_source FROM usage_events WHERE request_id = ?1",
        )
        .bind(request_id)
        .fetch_one(&pool)
        .await
        .unwrap_or_else(|e| panic!("读 {key_id} 行失败：{e}"));
        assert_eq!(row.get::<String, _>("virtual_key_id"), *key_id);
        if *key_id == "k-override" {
            assert_eq!(
                row.get::<Option<String>, _>("key_type").as_deref(),
                Some("team_member")
            );
            assert_eq!(
                row.get::<Option<String>, _>("key_project_id").as_deref(),
                Some("p-default")
            );
            assert_eq!(
                row.get::<Option<String>, _>("project_id").as_deref(),
                Some("p-req")
            );
            assert_eq!(
                row.get::<Option<String>, _>("project_source").as_deref(),
                Some("request")
            );
            assert_eq!(
                row.get::<Option<String>, _>("application_id").as_deref(),
                Some("app-key")
            );
            assert_eq!(
                row.get::<Option<String>, _>("application_source")
                    .as_deref(),
                Some("key")
            );
            assert_eq!(
                row.get::<Option<String>, _>("tool_id").as_deref(),
                Some("tool-key")
            );
            assert_eq!(
                row.get::<Option<String>, _>("tool_source").as_deref(),
                Some("key")
            );
        } else {
            let exp = identity_for(key_id);
            assert_eq!(
                row.get::<Option<String>, _>("key_type").as_deref(),
                Some(exp.key_type)
            );
            assert_eq!(
                row.get::<Option<String>, _>("key_project_id").as_deref(),
                exp.key_project_id
            );
            assert_eq!(
                row.get::<Option<String>, _>("subject_kind").as_deref(),
                Some(exp.subject_kind)
            );
            assert_eq!(
                row.get::<Option<String>, _>("subject_id").as_deref(),
                Some(exp.subject_id)
            );
            assert_eq!(
                row.get::<Option<String>, _>("org_id").as_deref(),
                Some(exp.org_id)
            );
            assert_eq!(
                row.get::<Option<String>, _>("org_kind").as_deref(),
                Some(exp.org_kind)
            );
            assert_eq!(
                row.get::<Option<String>, _>("tenant_id").as_deref(),
                Some(exp.tenant_id)
            );
            assert_eq!(
                row.get::<Option<String>, _>("user_id").as_deref(),
                exp.user_id
            );
            assert_eq!(
                row.get::<Option<String>, _>("team_id").as_deref(),
                exp.team_id
            );
            assert_eq!(
                row.get::<Option<String>, _>("agent_id").as_deref(),
                exp.agent_id
            );
            assert_eq!(
                row.get::<Option<String>, _>("project_id").as_deref(),
                exp.key_project_id
            );
            assert_eq!(
                row.get::<Option<String>, _>("project_source").as_deref(),
                Some("key")
            );
            assert_eq!(row.get::<Option<String>, _>("application_id"), None);
            assert_eq!(row.get::<Option<String>, _>("tool_id"), None);
        }
    }

    // 日汇总与配额口径不变：不新增归属类别维度，project_id 仍是有效归属（请求声明优先）。
    let daily_cols = table_columns(&usage_path, "usage_daily").await;
    let daily_names = column_names(&daily_cols);
    assert!(!daily_names.contains(&"key_type"));
    assert!(!daily_names.contains(&"key_project_id"));
    let daily: Vec<(String, i64)> = sqlx::query_as(
        "SELECT project_id, SUM(calls) FROM usage_daily GROUP BY project_id ORDER BY project_id",
    )
    .fetch_all(&pool)
    .await
    .expect("读日汇总");
    assert_eq!(
        daily,
        vec![
            ("p-key-agent".to_string(), 1),
            ("p-key-personal".to_string(), 1),
            ("p-key-sa".to_string(), 1),
            ("p-key-team".to_string(), 1),
            ("p-key-tm".to_string(), 1),
            ("p-req".to_string(), 1),
        ],
        "日汇总按有效项目分组且 calls 不因新字段变化"
    );
    let quota_cols_raw = table_columns(&usage_path, "quota_usage").await;
    let quota_cols = column_names(&quota_cols_raw);
    assert_eq!(
        quota_cols,
        vec![
            "day",
            "org_id",
            "project_id",
            "virtual_key_id",
            "requests",
            "tokens",
            "updated_at"
        ],
        "配额表结构不变"
    );
    let quota_requests: i64 =
        sqlx::query_scalar("SELECT COALESCE(SUM(requests), 0) FROM quota_usage")
            .fetch_one(&pool)
            .await
            .expect("读配额计数");
    assert_eq!(quota_requests, 6, "配额请求计数与调用数一致");
    let meta_cols_raw = table_columns(&usage_path, "usage_meta").await;
    let meta_cols = column_names(&meta_cols_raw);
    assert_eq!(meta_cols, vec!["key", "value"]);
    let rejected_cols_raw = table_columns(&usage_path, "rejected_requests").await;
    let rejected_cols = column_names(&rejected_cols_raw);
    assert_eq!(
        rejected_cols,
        vec![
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
            "organization_id"
        ],
        "被拒记录表结构不变"
    );
    pool.close().await;
}

#[tokio::test]
async fn ac3_usage_statistics_quota_and_audit_surfaces_unchanged() {
    let db = build_identity_db(&key_specs()).await;
    let addr = spawn_fake(vec![Behavior::RespondOk]).await;
    let dir = TempDir::new("stats");
    let usage_path = dir.path.join("usage.db");
    let usage_text = usage_path.to_string_lossy().into_owned();
    let extra = [
        ("GATEWAY_USAGE_SINK", "both"),
        ("GATEWAY_USAGE_SQLITE_PATH", usage_text.as_str()),
    ];
    let gw = spawn_vk(&format!("http://{addr}"), &db, &extra).await;
    let key = key_spec("k-override");

    let (status, text, id_default) =
        post_path(&gw, "/v1/messages", key.plaintext, ENTRIES[0].body, &[]).await;
    assert_eq!(status, 200, "{text}");
    let (status, text, id_request) = post_path(
        &gw,
        "/v1/messages",
        key.plaintext,
        ENTRIES[0].body,
        &[("x-ai-gateway-project-id", "p-req")],
    )
    .await;
    assert_eq!(status, 200, "{text}");
    let ids = vec![id_default, id_request];
    let _ = wait_facts(&gw, &ids).await;

    let deadline = Instant::now() + Duration::from_secs(60);
    loop {
        let pool = open_sqlite(&usage_path).await;
        let count: i64 =
            sqlx::query_scalar("SELECT COUNT(*) FROM usage_events WHERE request_id IN (?1, ?2)")
                .bind(&ids[0])
                .bind(&ids[1])
                .fetch_one(&pool)
                .await
                .expect("数事件");
        if count == 2 {
            let daily_cols_raw = table_columns(&usage_path, "usage_daily").await;
            let daily_cols = column_names(&daily_cols_raw);
            assert_eq!(
                daily_cols,
                vec![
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
                    "agent_id"
                ],
                "用量日汇总列不变（不新增 key_type / key_project_id 维度）"
            );
            let daily: Vec<(String, i64, i64, i64)> = sqlx::query_as(
                "SELECT project_id, calls, tokens_in, tokens_out FROM usage_daily \
                 WHERE project_id IN ('p-default','p-req') ORDER BY project_id",
            )
            .fetch_all(&pool)
            .await
            .expect("读日汇总");
            assert_eq!(
                daily,
                vec![
                    ("p-default".to_string(), 1, 3, 4),
                    ("p-req".to_string(), 1, 3, 4),
                ],
                "日汇总仍按有效归属项目（请求声明优先）分开记"
            );
            let quota: Vec<(String, i64, i64)> = sqlx::query_as(
                "SELECT project_id, requests, tokens FROM quota_usage ORDER BY project_id",
            )
            .fetch_all(&pool)
            .await
            .expect("读配额");
            assert_eq!(
                quota,
                vec![("p-default".to_string(), 1, 7), ("p-req".to_string(), 1, 7),],
                "配额计数口径不变"
            );
            pool.close().await;
            break;
        }
        pool.close().await;
        assert!(Instant::now() < deadline, "等待两条事件落盘超时：{count}/2");
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
}

// ─── AC-2：同一主体多把密钥一致、不同主体不混淆 ──────────────────────────────

#[tokio::test]
async fn ac2_multiple_keys_same_subject_consistent_and_distinct_subjects_not_confused() {
    let db = build_identity_db(&key_specs()).await;
    let addr = spawn_fake(vec![Behavior::RespondOk]).await;
    let gw = spawn_vk(&format!("http://{addr}"), &db, &[]).await;

    let key_ids = [
        "k-personal",
        "k-personal-2",
        "k-team-member",
        "k-team",
        "k-team-2",
        "k-service-account",
        "k-agent",
        "k-agent-2",
        "k-u2",
        "k-u3",
        "k-external",
    ];
    let mut ids = Vec::new();
    let mut sent = Vec::new();
    for key_id in key_ids {
        let key = key_spec(key_id);
        let (status, text, request_id) =
            post_path(&gw, "/v1/messages", key.plaintext, ENTRIES[0].body, &[]).await;
        assert_eq!(status, 200, "{key_id}: {text}");
        ids.push(request_id.clone());
        sent.push((key_id, request_id));
    }
    let facts = wait_facts(&gw, &ids).await;
    let by_key: HashMap<&str, &Value> = sent
        .iter()
        .map(|(key_id, request_id)| (*key_id, facts.get(request_id).unwrap()))
        .collect();

    // 单条事件内：主体、组织、租户与归属类别相互一致，不出现矛盾组合。
    for (key_id, fact) in &by_key {
        assert_fact_shape(fact, key_id);
        let key_type = fact["key_type"].as_str().unwrap();
        match key_type {
            "personal" => {
                assert_eq!(fact["subject_kind"], json!("person"), "{key_id}");
                assert_eq!(fact["subject_id"], fact["user_id"], "{key_id}");
                assert_eq!(fact["team_id"], Value::Null, "{key_id}");
                assert_eq!(fact["agent_id"], Value::Null, "{key_id}");
            }
            "team_member" => {
                assert_eq!(fact["subject_kind"], json!("person"), "{key_id}");
                assert_eq!(fact["subject_id"], fact["user_id"], "{key_id}");
                assert!(fact["team_id"].is_string(), "{key_id}");
                assert_eq!(fact["agent_id"], Value::Null, "{key_id}");
            }
            "team" | "service_account" => {
                assert_eq!(fact["subject_kind"], json!("team"), "{key_id}");
                assert_eq!(fact["subject_id"], fact["team_id"], "{key_id}");
                assert_eq!(fact["user_id"], Value::Null, "{key_id}");
                assert_eq!(fact["agent_id"], Value::Null, "{key_id}");
            }
            "agent" => {
                assert_eq!(fact["subject_kind"], json!("agent"), "{key_id}");
                assert_eq!(fact["subject_id"], fact["agent_id"], "{key_id}");
                assert_eq!(fact["user_id"], Value::Null, "{key_id}");
            }
            other => panic!("未知 key_type: {other}"),
        }
    }

    let same_identity_fields = [
        "key_type",
        "subject_kind",
        "subject_id",
        "org_id",
        "org_kind",
        "tenant_id",
        "user_id",
        "team_id",
        "agent_id",
    ];
    for (left, right) in [
        ("k-personal", "k-personal-2"),
        ("k-team", "k-team-2"),
        ("k-agent", "k-agent-2"),
    ] {
        let a = by_key[left];
        let b = by_key[right];
        for field in same_identity_fields {
            assert_eq!(
                a[field], b[field],
                "{left} 与 {right} 的 {field} 应一致（同一主体多把密钥）：{a} / {b}"
            );
        }
        assert_ne!(
            a["virtual_key_id"], b["virtual_key_id"],
            "密钥标识必须可分辨"
        );
        assert_eq!(a["virtual_key_id"], json!(left));
        assert_eq!(b["virtual_key_id"], json!(right));
    }
    // 同一主体不同密钥仍保留各自的密钥默认项目。
    assert_eq!(
        by_key["k-personal"]["key_project_id"],
        json!("p-key-personal")
    );
    assert_eq!(by_key["k-personal-2"]["key_project_id"], json!("p-second"));
    assert_eq!(by_key["k-team"]["key_project_id"], json!("p-key-team"));
    assert_eq!(by_key["k-team-2"]["key_project_id"], json!("p-second"));
    assert_eq!(by_key["k-agent"]["key_project_id"], json!("p-key-agent"));
    assert_eq!(
        by_key["k-agent-2"]["key_project_id"],
        json!("p-key-agent-2")
    );

    // 对照主体 / 组织：不同主体不混淆，同组织不同用户也不是同一主体。
    assert_eq!(by_key["k-u2"]["subject_id"], json!("u2"));
    assert_eq!(by_key["k-u2"]["org_id"], json!("o1"));
    assert_ne!(
        by_key["k-u2"]["subject_id"],
        by_key["k-personal"]["subject_id"]
    );
    assert_eq!(by_key["k-u3"]["subject_id"], json!("u3"));
    assert_eq!(by_key["k-u3"]["org_id"], json!("o3"));
    assert_ne!(by_key["k-u3"]["org_id"], by_key["k-personal"]["org_id"]);
    assert_eq!(by_key["k-u3"]["org_kind"], json!("internal"));
    assert_eq!(by_key["k-external"]["subject_id"], json!("u4"));
    assert_eq!(by_key["k-external"]["org_id"], json!("o2"));
    assert_eq!(by_key["k-external"]["org_kind"], json!("external"));
    assert_eq!(by_key["k-external"]["tenant_id"], json!("t1"));

    // 同团队编号：团队成员、团队、服务账号归属类别必须分得开。
    let tm_member = by_key["k-team-member"];
    let tm_team = by_key["k-team"];
    let tm_sa = by_key["k-service-account"];
    assert_eq!(tm_member["key_type"], json!("team_member"));
    assert_eq!(tm_team["key_type"], json!("team"));
    assert_eq!(tm_sa["key_type"], json!("service_account"));
    assert_eq!(tm_team["subject_id"], tm_sa["subject_id"]);
    assert_eq!(tm_team["org_id"], tm_sa["org_id"]);
    assert_ne!(
        tm_team["key_type"], tm_sa["key_type"],
        "团队与服务账号不得混为同一类别"
    );
    assert_eq!(tm_member["team_id"], tm_team["team_id"]);
    assert_ne!(tm_member["key_type"], tm_team["key_type"]);
}

// ─── AC-3：项目组合、伪造声明与剥离 ──────────────────────────────────────────

#[tokio::test]
async fn ac3_project_combination_and_key_project_id_preservation() {
    let db = build_identity_db(&key_specs()).await;
    let addr = spawn_fake(vec![Behavior::RespondOk]).await;
    let gw = spawn_vk(&format!("http://{addr}"), &db, &[]).await;

    struct Case {
        name: &'static str,
        key_id: &'static str,
        project_header: Option<&'static str>,
        project_id: Option<&'static str>,
        project_source: Option<&'static str>,
        key_project_id: Option<&'static str>,
        application_id: Option<&'static str>,
        application_source: Option<&'static str>,
        tool_id: Option<&'static str>,
        tool_source: Option<&'static str>,
    }
    let cases = [
        Case {
            name: "no-header-key-default",
            key_id: "k-override",
            project_header: None,
            project_id: Some("p-default"),
            project_source: Some("key"),
            key_project_id: Some("p-default"),
            application_id: Some("app-key"),
            application_source: Some("key"),
            tool_id: Some("tool-key"),
            tool_source: Some("key"),
        },
        Case {
            name: "valid-request-overrides-effective-but-key-project-kept",
            key_id: "k-override",
            project_header: Some("p-req"),
            project_id: Some("p-req"),
            project_source: Some("request"),
            key_project_id: Some("p-default"),
            application_id: Some("app-key"),
            application_source: Some("key"),
            tool_id: Some("tool-key"),
            tool_source: Some("key"),
        },
        Case {
            name: "valid-request-without-key-binding",
            key_id: "k-no-binding",
            project_header: Some("p-req"),
            project_id: Some("p-req"),
            project_source: Some("request"),
            key_project_id: None,
            application_id: None,
            application_source: None,
            tool_id: None,
            tool_source: None,
        },
        Case {
            name: "no-header-no-key-binding",
            key_id: "k-no-binding",
            project_header: None,
            project_id: None,
            project_source: None,
            key_project_id: None,
            application_id: None,
            application_source: None,
            tool_id: None,
            tool_source: None,
        },
        Case {
            name: "blank-request-falls-back-to-key",
            key_id: "k-override",
            project_header: Some("   "),
            project_id: Some("p-default"),
            project_source: Some("key"),
            key_project_id: Some("p-default"),
            application_id: Some("app-key"),
            application_source: Some("key"),
            tool_id: Some("tool-key"),
            tool_source: Some("key"),
        },
        Case {
            name: "invalid-request-falls-back-to-key",
            key_id: "k-override",
            project_header: Some("bad value"),
            project_id: Some("p-default"),
            project_source: Some("key"),
            key_project_id: Some("p-default"),
            application_id: Some("app-key"),
            application_source: Some("key"),
            tool_id: Some("tool-key"),
            tool_source: Some("key"),
        },
        Case {
            name: "blank-request-without-key-binding",
            key_id: "k-no-binding",
            project_header: Some("   "),
            project_id: None,
            project_source: None,
            key_project_id: None,
            application_id: None,
            application_source: None,
            tool_id: None,
            tool_source: None,
        },
        Case {
            name: "invalid-request-without-key-binding",
            key_id: "k-no-binding",
            project_header: Some("bad value"),
            project_id: None,
            project_source: None,
            key_project_id: None,
            application_id: None,
            application_source: None,
            tool_id: None,
            tool_source: None,
        },
        Case {
            name: "invalid-key-binding-is-unbound",
            key_id: "k-bad-binding",
            project_header: None,
            project_id: None,
            project_source: None,
            key_project_id: None,
            application_id: None,
            application_source: None,
            tool_id: None,
            tool_source: None,
        },
        Case {
            name: "invalid-key-binding-with-request",
            key_id: "k-bad-binding",
            project_header: Some("p-req"),
            project_id: Some("p-req"),
            project_source: Some("request"),
            key_project_id: None,
            application_id: None,
            application_source: None,
            tool_id: None,
            tool_source: None,
        },
        Case {
            name: "blank-key-binding-with-request",
            key_id: "k-blank-binding",
            project_header: Some("p-req"),
            project_id: Some("p-req"),
            project_source: Some("request"),
            key_project_id: None,
            application_id: None,
            application_source: None,
            tool_id: None,
            tool_source: None,
        },
        Case {
            name: "trimmed-key-binding-is-valid",
            key_id: "k-trim-binding",
            project_header: None,
            project_id: Some("p-trim"),
            project_source: Some("key"),
            key_project_id: Some("p-trim"),
            application_id: None,
            application_source: None,
            tool_id: None,
            tool_source: None,
        },
    ];

    let mut ids = Vec::new();
    let mut sent = Vec::new();
    for case in &cases {
        let key = key_spec(case.key_id);
        let headers: Vec<(&str, &str)> = case
            .project_header
            .map(|value| vec![("x-ai-gateway-project-id", value)])
            .unwrap_or_default();
        let (status, text, request_id) = post_path(
            &gw,
            "/v1/messages",
            key.plaintext,
            ENTRIES[0].body,
            &headers,
        )
        .await;
        assert_eq!(status, 200, "{}: {text}", case.name);
        ids.push(request_id.clone());
        sent.push((case.name, request_id));
    }
    let facts = wait_facts(&gw, &ids).await;
    for (name, request_id) in &sent {
        let fact = facts.get(request_id).unwrap();
        let case = cases.iter().find(|c| c.name == *name).unwrap();
        let ctx = *name;
        assert_fact_shape(fact, ctx);
        assert_field(fact, "project_id", case.project_id, ctx);
        assert_field(fact, "project_source", case.project_source, ctx);
        assert_field(fact, "key_project_id", case.key_project_id, ctx);
        assert_field(fact, "application_id", case.application_id, ctx);
        assert_field(fact, "application_source", case.application_source, ctx);
        assert_field(fact, "tool_id", case.tool_id, ctx);
        assert_field(fact, "tool_source", case.tool_source, ctx);
        if case.key_id == "k-override" {
            assert_ne!(
                fact["key_project_id"],
                json!("p-owner"),
                "{ctx}: key_project_id 取密钥默认归属项目列 default_project_id，不取所有者项目 project_id"
            );
        }
    }
}

#[tokio::test]
async fn ac3_forged_identity_declarations_do_not_change_identification() {
    let db = build_identity_db(&key_specs()).await;
    let (upstream, base) = mock_upstream().await;
    let gw = spawn_vk(&base, &db, &[]).await;
    Mock::given(method("POST"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(ANTHROPIC_OK.as_bytes().to_vec(), "application/json"),
        )
        .mount(&upstream)
        .await;

    let key = key_spec("k-team-member");
    let forged = [
        ("x-ai-gateway-tenant-id", "t-evil-280"),
        ("x-ai-gateway-org-id", "o2-evil-280"),
        ("x-ai-gateway-user-id", "u2-evil-280"),
        ("x-ai-gateway-team-id", "tm2-evil-280"),
        ("x-ai-gateway-agent-id", "a1-evil-280"),
        ("x-ai-gateway-subject-id", "u2-evil-280"),
        ("x-ai-gateway-subject-kind", "agent"),
        ("x-ai-gateway-key-type", "service_account"),
        ("x-ai-gateway-project-id", "p-req-280"),
    ];
    let body = r#"{"model":"deepseek-chat","messages":[{"role":"user","content":"forged"}]}"#;
    let (status, text, request_id) =
        post_path(&gw, "/v1/messages", key.plaintext, body, &forged).await;
    assert_eq!(status, 200, "伪造头不得影响鉴权/转发：{text}");
    let fact = wait_fact(&gw, &request_id).await;
    assert_fact_shape(&fact, "forged");
    assert_eq!(fact["tenant_id"], json!("t1"), "伪造租户头不得改变识别");
    assert_eq!(fact["subject_kind"], json!("person"));
    assert_eq!(
        fact["subject_id"],
        json!("u1"),
        "伪造用户/主体头不得改变识别"
    );
    assert_eq!(fact["org_id"], json!("o1"), "伪造组织头不得改变识别");
    assert_eq!(fact["org_kind"], json!("internal"));
    assert_eq!(
        fact["key_type"],
        json!("team_member"),
        "伪造类别头不得改变识别"
    );
    assert_eq!(fact["user_id"], json!("u1"));
    assert_eq!(fact["team_id"], json!("tm1"));
    assert_eq!(fact["agent_id"], Value::Null);
    assert_eq!(fact["virtual_key_id"], json!("k-team-member"));
    // 项目声明只改变有效项目与来源，密钥自身默认项目仍保留。
    assert_eq!(fact["project_id"], json!("p-req-280"));
    assert_eq!(fact["project_source"], json!("request"));
    assert_eq!(fact["key_project_id"], json!("p-key-tm"));

    // 所有 x-ai-gateway-* 头一律剥离，不得到达上游。
    let recorded = upstream.received_requests().await.expect("上游请求记录");
    assert_eq!(recorded.len(), 1, "应只有一次上游请求");
    let req = &recorded[0];
    for (name, value) in req.headers.iter() {
        let header_name = name.as_str().to_ascii_lowercase();
        let header_value = value.to_str().unwrap_or_default();
        assert!(
            !header_name.starts_with("x-ai-gateway-"),
            "x-ai-gateway-* 头不得转发到上游：{header_name}"
        );
        for (_, forged_value) in &forged {
            assert_ne!(
                header_value, *forged_value,
                "伪造头值 {forged_value} 不得出现在上游请求头"
            );
        }
    }
}

// ─── 用量库迁移 v10 与未迁移库写入容错 ──────────────────────────────────────

const LEGACY_V9_DDL: &str = "
CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL);
INSERT INTO schema_migrations VALUES
  (1, 'usage events table', '2026-12-01T00:00:00Z'),
  (2, 'usage daily summary', '2026-12-01T00:00:00Z'),
  (3, 'usage meta', '2026-12-01T00:00:00Z'),
  (4, 'rejected requests and quota usage', '2026-12-01T00:00:00Z'),
  (5, 'team, user, agent and customer dimensions', '2026-12-01T00:00:00Z'),
  (6, 'remove customer dimension', '2026-12-01T00:00:00Z'),
  (7, 'rejected requests organization attribution', '2026-12-01T00:00:00Z'),
  (8, 'mcp tool call accounting', '2026-12-01T00:00:00Z'),
  (9, 'usage event attempts and circuit probe', '2026-12-01T00:00:00Z');
CREATE TABLE usage_events (
  request_id TEXT PRIMARY KEY, ts TEXT NOT NULL, tenant_id TEXT NOT NULL,
  virtual_key_id TEXT, subject_kind TEXT, subject_id TEXT, org_id TEXT, org_kind TEXT,
  project_id TEXT, project_source TEXT, application_id TEXT, application_source TEXT,
  tool_id TEXT, tool_source TEXT, provider TEXT, model TEXT, endpoint_id TEXT,
  status_code INTEGER, tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
  usage_state TEXT, latency_ms INTEGER, ttft_ms INTEGER,
  user_id TEXT, team_id TEXT, agent_id TEXT,
  mcp_tool_calls INTEGER, mcp_rounds INTEGER, upstream_attempts INTEGER, circuit_probe TEXT
);
CREATE TABLE usage_daily (
  day TEXT NOT NULL, org_id TEXT NOT NULL, org_kind TEXT NOT NULL, project_id TEXT NOT NULL,
  application_id TEXT NOT NULL, virtual_key_id TEXT NOT NULL, model TEXT NOT NULL, provider TEXT NOT NULL,
  endpoint_id TEXT NOT NULL, status_code INTEGER NOT NULL, calls INTEGER NOT NULL, failed INTEGER NOT NULL,
  rejected INTEGER NOT NULL, tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL, cached_tokens INTEGER NOT NULL,
  not_captured INTEGER NOT NULL, last_ts TEXT NOT NULL,
  user_id TEXT NOT NULL DEFAULT '', team_id TEXT NOT NULL DEFAULT '', agent_id TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id, user_id, team_id, agent_id, model, provider, endpoint_id, status_code)
);
CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO usage_meta VALUES ('day_offset_minutes', '0');
CREATE TABLE rejected_requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, request_id TEXT NOT NULL,
  path TEXT NOT NULL, status_code INTEGER NOT NULL, reason TEXT NOT NULL,
  key_prefix TEXT, source_ip TEXT, client_id TEXT, detail TEXT, organization_id TEXT
);
CREATE TABLE quota_usage (
  day TEXT NOT NULL, org_id TEXT NOT NULL, project_id TEXT NOT NULL, virtual_key_id TEXT NOT NULL,
  requests INTEGER NOT NULL DEFAULT 0, tokens INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
  PRIMARY KEY (day, org_id, project_id, virtual_key_id)
);
CREATE TABLE mcp_tool_calls (
  request_id TEXT NOT NULL, call_index INTEGER NOT NULL, round INTEGER NOT NULL,
  server_name TEXT NOT NULL, tool_name TEXT NOT NULL, outcome TEXT NOT NULL, duration_ms INTEGER NOT NULL,
  PRIMARY KEY (request_id, call_index)
);
INSERT INTO usage_events (request_id, ts, tenant_id, virtual_key_id, subject_kind, subject_id, org_id, org_kind, project_id, project_source, provider, model, endpoint_id, status_code, tokens_in, tokens_out, cached_tokens, usage_state, latency_ms, ttft_ms, user_id, team_id, agent_id, upstream_attempts, circuit_probe)
VALUES ('legacy-280', '2026-12-20T00:00:00Z', 't1', 'k-old', 'person', 'u1', 'o1', 'internal', 'p-legacy', 'key', 'api.example', 'deepseek-chat', 'e1', 200, 1, 2, 0, 'captured', 50, 10, 'u1', NULL, NULL, 1, NULL);
";

async fn build_legacy_v9_usage_db(path: &Path) {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(path)
                .create_if_missing(true),
        )
        .await
        .expect("建旧用量库");
    for stmt in LEGACY_V9_DDL.split(';') {
        let stmt = stmt.trim();
        if stmt.is_empty() {
            continue;
        }
        sqlx::query(sqlx::AssertSqlSafe(stmt))
            .execute(&pool)
            .await
            .unwrap_or_else(|error| panic!("执行旧库 DDL 失败：{error}\n{stmt}"));
    }
    pool.close().await;
}

async fn migrate_usage(path: &Path, backups: &Path) -> Value {
    let out = tokio::process::Command::new(gateway_bin())
        .arg("admin")
        .arg("migrate")
        .arg("--usage")
        .arg(path)
        .arg("--backup-dir")
        .arg(backups)
        .output()
        .await
        .expect("运行 admin migrate --usage");
    let stdout = String::from_utf8_lossy(&out.stdout).to_string();
    let stderr = String::from_utf8_lossy(&out.stderr).to_string();
    assert_eq!(
        out.status.code(),
        Some(0),
        "usage 迁移应成功：stdout={stdout} stderr={stderr}"
    );
    serde_json::from_str(&stdout).unwrap_or_else(|e| panic!("迁移报告不是 JSON: {e}: {stdout}"))
}

fn usage_store_report(report: &Value) -> &Value {
    report["stores"]
        .as_array()
        .and_then(|stores| stores.iter().find(|s| s["store"] == json!("usage")))
        .unwrap_or_else(|| panic!("报告缺少 usage 存储：{report}"))
}

#[tokio::test]
async fn ac1_usage_v10_migration_adds_columns_without_backfill() {
    let dir = TempDir::new("migrate-v10");
    let path = dir.path.join("usage.db");
    let backups = dir.path.join("backups");
    std::fs::create_dir_all(&backups).expect("建备份目录");
    build_legacy_v9_usage_db(&path).await;

    let report = migrate_usage(&path, &backups).await;
    let store = usage_store_report(&report);
    assert_eq!(store["after_version"], json!(10), "{store}");
    assert_eq!(store["before_version"], json!(9), "{store}");

    let cols = table_columns(&path, "usage_events").await;
    let names = column_names(&cols);
    assert_eq!(
        &names[names.len() - 2..],
        &["key_type", "key_project_id"],
        "v10 在 usage_events 末尾加两列：{names:?}"
    );
    for (name, kind, nullable) in &cols {
        if name == "key_type" || name == "key_project_id" {
            assert_eq!(kind, "TEXT", "{name} 应为 TEXT");
            assert!(*nullable, "{name} 必须可空");
        }
    }
    let pool = open_sqlite(&path).await;
    let indexes: Vec<String> = sqlx::query_scalar(
        "SELECT COALESCE(sql, '') FROM sqlite_master WHERE type = 'index' AND tbl_name = 'usage_events'",
    )
    .fetch_all(&pool)
    .await
    .expect("读索引");
    assert!(
        indexes
            .iter()
            .all(|sql| !sql.contains("key_type") && !sql.contains("key_project_id")),
        "新列不建索引：{indexes:?}"
    );
    let row = sqlx::query(
        "SELECT key_type, key_project_id, status_code, tokens_in, project_id, project_source, subject_kind, subject_id FROM usage_events WHERE request_id = 'legacy-280'",
    )
    .fetch_one(&pool)
    .await
    .expect("读历史行");
    assert_eq!(
        row.get::<Option<String>, _>("key_type"),
        None,
        "历史行不得回填 key_type"
    );
    assert_eq!(
        row.get::<Option<String>, _>("key_project_id"),
        None,
        "历史行不得回填 key_project_id"
    );
    assert_eq!(row.get::<i64, _>("status_code"), 200);
    assert_eq!(row.get::<Option<i64>, _>("tokens_in"), Some(1));
    assert_eq!(
        row.get::<Option<String>, _>("project_id").as_deref(),
        Some("p-legacy")
    );
    assert_eq!(
        row.get::<Option<String>, _>("project_source").as_deref(),
        Some("key")
    );
    assert_eq!(
        row.get::<Option<String>, _>("subject_kind").as_deref(),
        Some("person")
    );
    assert_eq!(
        row.get::<Option<String>, _>("subject_id").as_deref(),
        Some("u1")
    );
    let max_version: i32 = sqlx::query_scalar("SELECT MAX(version) FROM schema_migrations")
        .fetch_one(&pool)
        .await
        .expect("读迁移版本");
    assert_eq!(max_version, 10);
    let daily_cols_raw = table_columns(&path, "usage_daily").await;
    let daily_cols = column_names(&daily_cols_raw);
    assert!(!daily_cols.contains(&"key_type"));
    assert!(!daily_cols.contains(&"key_project_id"));
    let quota_cols_raw = table_columns(&path, "quota_usage").await;
    let quota_cols = column_names(&quota_cols_raw);
    assert_eq!(
        quota_cols,
        vec![
            "day",
            "org_id",
            "project_id",
            "virtual_key_id",
            "requests",
            "tokens",
            "updated_at"
        ]
    );
    let meta_cols_raw = table_columns(&path, "usage_meta").await;
    let meta_cols = column_names(&meta_cols_raw);
    assert_eq!(meta_cols, vec!["key", "value"]);
    let rejected_cols_raw = table_columns(&path, "rejected_requests").await;
    let rejected_cols = column_names(&rejected_cols_raw);
    assert_eq!(
        rejected_cols,
        vec![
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
            "organization_id"
        ]
    );
    pool.close().await;

    // 可重复执行：再次迁移仍是 v10，不重复加列也不改历史行。
    let again = migrate_usage(&path, &backups).await;
    assert_eq!(
        usage_store_report(&again)["after_version"],
        json!(10),
        "{again}"
    );
    let pool = open_sqlite(&path).await;
    let row_count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM usage_events")
        .fetch_one(&pool)
        .await
        .expect("数事件");
    assert_eq!(row_count, 1, "迁移不得伪造或回填事件");
    let cols = table_columns(&path, "usage_events").await;
    let names = column_names(&cols);
    assert_eq!(
        names
            .iter()
            .filter(|name| **name == "key_type" || **name == "key_project_id")
            .count(),
        2,
        "重复迁移不得重复加列：{names:?}"
    );
    pool.close().await;
}

#[tokio::test]
async fn ac1_unmigrated_usage_db_write_is_counted_not_blocking() {
    let db = build_identity_db(&key_specs()).await;
    let addr = spawn_fake(vec![Behavior::RespondOk]).await;
    let dir = TempDir::new("unmigrated");
    let usage_path = dir.path.join("usage.db");
    build_legacy_v9_usage_db(&usage_path).await;
    let usage_text = usage_path.to_string_lossy().into_owned();
    let admin = common::random_token();
    let extra = [
        ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ("GATEWAY_USAGE_SINK", "both"),
        ("GATEWAY_USAGE_SQLITE_PATH", usage_text.as_str()),
    ];
    let gw = spawn_vk(&format!("http://{addr}"), &db, &extra).await;
    let key = key_spec("k-team-member");

    let (status, body, request_id) =
        post_path(&gw, "/v1/messages", key.plaintext, ENTRIES[0].body, &[]).await;
    assert_eq!(status, 200, "未迁移用量库写入失败不得阻塞转发：{body}");

    // 日志侧事件仍带新字段（不因 SQLite 旧库失败而丢身份信息）。
    let fact = wait_fact(&gw, &request_id).await;
    assert_eq!(fact["key_type"], json!("team_member"));
    assert_eq!(fact["key_project_id"], json!("p-key-tm"));

    let deadline = Instant::now() + Duration::from_secs(60);
    loop {
        let resp = client()
            .get(format!("{}/admin/usage-health", gw.base))
            .header("authorization", format!("Bearer {admin}"))
            .send()
            .await
            .expect("读 usage-health");
        let health: Value = resp.json().await.expect("usage-health JSON");
        let write = &health["write"];
        if write["failed"].as_u64().unwrap_or(0) >= 1 {
            assert!(
                write["count"].as_u64().unwrap_or(0) >= 1,
                "失败也要计入写库次数：{health}"
            );
            break;
        }
        assert!(
            Instant::now() < deadline,
            "未迁移库写入失败应计入 usage-health write.failed：{health}"
        );
        tokio::time::sleep(Duration::from_millis(50)).await;
    }

    // 不自动迁移：老库没有新列、版本停在 9、也不落新事件行。
    let cols = table_columns(&usage_path, "usage_events").await;
    let names = column_names(&cols);
    assert!(!names.contains(&"key_type"));
    assert!(!names.contains(&"key_project_id"));
    let pool = open_sqlite(&usage_path).await;
    let version: i32 = sqlx::query_scalar("SELECT MAX(version) FROM schema_migrations")
        .fetch_one(&pool)
        .await
        .expect("读迁移版本");
    assert_eq!(version, 9, "启动不得自动迁移用量库");
    let count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM usage_events")
        .fetch_one(&pool)
        .await
        .expect("数事件");
    assert_eq!(count, 1, "只有历史行；新事件写库失败未落库");
    pool.close().await;
}

// ─── 历史守卫（CI 覆盖）：既有身份与归属字段不变 ──────────────────────────────

#[tokio::test]
async fn history_guard_existing_identity_and_attribution_fields_unchanged() {
    let db = build_identity_db(&key_specs()).await;
    let addr = spawn_fake(vec![Behavior::RespondOk]).await;
    let gw = spawn_vk(&format!("http://{addr}"), &db, &[]).await;
    let key = key_spec("k-override");

    let (status, text, request_id) = post_path(
        &gw,
        "/v1/messages",
        key.plaintext,
        ENTRIES[0].body,
        &[("x-ai-gateway-project-id", "p-req")],
    )
    .await;
    assert_eq!(status, 200, "{text}");
    let fact = wait_fact(&gw, &request_id).await;
    // 只断言既有字段语义与固定列前缀，不依赖本议题新增字段。
    assert_eq!(fact["tenant_id"], json!("t1"));
    assert_eq!(fact["virtual_key_id"], json!("k-override"));
    assert_eq!(fact["subject_kind"], json!("person"));
    assert_eq!(fact["subject_id"], json!("u1"));
    assert_eq!(fact["org_id"], json!("o1"));
    assert_eq!(fact["org_kind"], json!("internal"));
    assert_eq!(fact["user_id"], json!("u1"));
    assert_eq!(fact["team_id"], json!("tm1"));
    assert_eq!(fact["agent_id"], Value::Null);
    assert_eq!(fact["project_id"], json!("p-req"));
    assert_eq!(fact["project_source"], json!("request"));
    assert_eq!(fact["application_id"], json!("app-key"));
    assert_eq!(fact["application_source"], json!("key"));
    assert_eq!(fact["tool_id"], json!("tool-key"));
    assert_eq!(fact["tool_source"], json!("key"));
    let obj = fact.as_object().expect("事件是对象");
    for field in BASE_FACT_KEYS {
        assert!(obj.contains_key(*field), "既有字段 {field} 缺失：{fact}");
    }
    for field in FORBIDDEN_EVENT_FIELDS {
        assert!(!obj.contains_key(*field), "不得新增字段 {field}：{fact}");
    }
}
