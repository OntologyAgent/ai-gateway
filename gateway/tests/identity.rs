//! 虚拟密钥身份解析端到端（新身份模型）：真实二进制 + 临时身份库 + 假上游。
//! 覆盖个人 / 团队成员 / 团队（含服务账号）/ Agent 密钥放行、各类归属断裂失败关闭与日志原因、
//! 密钥状态（吊销 / 过期 / 坏到期）、未知 key 与未带凭证、启动结构校验、日志零泄露。

mod common;

use std::process::Stdio;

use common::{gateway_bin, mock_upstream, spawn_gateway, TempDb, TestGateway};
use serde_json::json;
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::SqlitePool;
use wiremock::matchers::method;
use wiremock::{Mock, MockServer, ResponseTemplate};

fn key_hash(plaintext: &str) -> String {
    Sha256::digest(plaintext.as_bytes())
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

struct LiteKey {
    id: &'static str,
    plaintext: &'static str,
    tenant: &'static str,
    enabled: bool,
    expires_at: Option<&'static str>,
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
            expires_at: None,
            user_id: None,
            organization_id: None,
            team_id: None,
            project_id: None,
            agent_id: None,
            is_service_account: false,
        }
    }
}

async fn open_db(path: &std::path::Path) -> SqlitePool {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("open fixture db")
}

async fn build_lite_db(seed_sql: &str, keys: &[LiteKey]) -> TempDb {
    let path = std::env::temp_dir().join(format!(
        "aigateway-lite-{}.db",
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
        .expect("open fixture db");
    for sql in [
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, expires_at TEXT, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, allowed_models TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
    ] {
        sqlx::query(sql).execute(&pool).await.expect("create table");
    }
    for statement in seed_sql.split(';') {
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
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, user_id, organization_id, team_id, project_id, agent_id, is_service_account) VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11)",
        )
        .bind(key.id)
        .bind(key.tenant)
        .bind(key_hash(key.plaintext))
        .bind(i64::from(key.enabled))
        .bind(key.expires_at)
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
    TempDb { path }
}

async fn spawn_with_keys(db: &TempDb) -> (MockServer, TestGateway) {
    let (upstream, base) = mock_upstream().await;
    let keys_path = db.path.to_string_lossy().into_owned();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys_path.as_str()),
        ],
    )
    .await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({"ok": true})))
        .mount(&upstream)
        .await;
    (upstream, gw)
}

fn probe() -> reqwest::Client {
    reqwest::Client::builder().no_proxy().build().unwrap()
}

fn run_gateway_expect_failure(extra: &[(&str, &str)]) -> (bool, String) {
    let output = std::process::Command::new(gateway_bin())
        .env("GATEWAY_LISTEN_ADDR", "127.0.0.1:0")
        .env("GATEWAY_UPSTREAM_BASE_URL", "http://127.0.0.1:9")
        .env("GATEWAY_UPSTREAM_ALLOW_HTTP", "1")
        .env("GATEWAY_TOKEN", "test-client-placeholder")
        .env("DEEPSEEK_API_KEY", "test-upstream-placeholder")
        .envs(extra.iter().copied())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .output()
        .expect("spawn gateway");
    (
        output.status.success(),
        String::from_utf8_lossy(&output.stderr).into_owned(),
    )
}

async fn assert_401_and_upstream_untouched(
    gw: &TestGateway,
    upstream: &MockServer,
    auth: Option<(&str, String)>,
    must_not_leak: &[&str],
) {
    let before = upstream.received_requests().await.expect("recorded").len();
    let mut req = probe()
        .post(format!("{}/v1/messages", gw.base))
        .header("content-type", "application/json")
        .body(
            json!({"model":"claude-x","max_tokens":8,"messages":[{"role":"user","content":"hi"}]})
                .to_string(),
        );
    if let Some((name, value)) = auth {
        req = req.header(name, value);
    }
    let resp = req.send().await.expect("send");
    assert_eq!(resp.status(), reqwest::StatusCode::UNAUTHORIZED);
    let body = resp.text().await.expect("body");
    for secret in must_not_leak {
        assert!(!body.contains(secret), "401 body must not echo secrets");
    }
    assert_eq!(
        upstream.received_requests().await.expect("recorded").len(),
        before,
        "401 不得新增上游请求"
    );
}

async fn assert_key_reaches_upstream(gw: &TestGateway, upstream: &MockServer, key: &str) {
    let before = upstream.received_requests().await.expect("recorded").len();
    let resp = probe()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {key}"))
        .header("content-type", "application/json")
        .body(
            json!({"model":"claude-x","max_tokens":8,"messages":[{"role":"user","content":"hi"}]})
                .to_string(),
        )
        .send()
        .await
        .expect("send");
    assert_eq!(resp.status(), reqwest::StatusCode::OK);
    resp.text().await.expect("body");
    assert_eq!(
        upstream.received_requests().await.expect("recorded").len(),
        before + 1
    );
}

const LITE_SEED_OK: &str = "
    INSERT INTO organizations VALUES ('o1','t1','internal',1);
    INSERT INTO users VALUES ('u1','t1',1,'active');
    INSERT INTO organization_memberships VALUES ('u1','o1',1);
    INSERT INTO teams VALUES ('tm1','t1','o1',1);
    INSERT INTO team_memberships VALUES ('tm1','u1',1);
    INSERT INTO projects VALUES ('p1','t1','tm1',1);
    INSERT INTO agents VALUES ('a1','t1',1,0);
";

#[tokio::test]
async fn lite_model_personal_team_service_account_and_agent_keys_reach_upstream() {
    let keys = [
        {
            let mut k = LiteKey::new("kp", "aigateway-lite-personal");
            k.user_id = Some("u1");
            k.organization_id = Some("o1");
            k
        },
        {
            let mut k = LiteKey::new("ktm", "aigateway-lite-team-member");
            k.user_id = Some("u1");
            k.organization_id = Some("o1");
            k.team_id = Some("tm1");
            k
        },
        {
            let mut k = LiteKey::new("ktp", "aigateway-lite-team-project");
            k.user_id = Some("u1");
            k.organization_id = Some("o1");
            k.team_id = Some("tm1");
            k.project_id = Some("p1");
            k
        },
        {
            let mut k = LiteKey::new("kt", "aigateway-lite-team-key");
            k.organization_id = Some("o1");
            k.team_id = Some("tm1");
            k
        },
        {
            let mut k = LiteKey::new("ksa", "aigateway-lite-service-account");
            k.organization_id = Some("o1");
            k.team_id = Some("tm1");
            k.is_service_account = true;
            k
        },
        {
            let mut k = LiteKey::new("ka", "aigateway-lite-agent");
            k.organization_id = Some("o1");
            k.agent_id = Some("a1");
            k
        },
    ];
    let db = build_lite_db(LITE_SEED_OK, &keys).await;
    let (up, gw) = spawn_with_keys(&db).await;
    for key in &keys {
        assert_key_reaches_upstream(&gw, &up, key.plaintext).await;
    }
}

const LITE_SEED_FAILURES: &str = "
    INSERT INTO organizations VALUES ('o1','t1','internal',1);
    INSERT INTO organizations VALUES ('o2','t1','internal',1);
    INSERT INTO organizations VALUES ('o_dis','t1','internal',0);
    INSERT INTO users VALUES ('u1','t1',1,'active');
    INSERT INTO users VALUES ('u_dis','t1',0,'active');
    INSERT INTO users VALUES ('u_om','t1',1,'active');
    INSERT INTO users VALUES ('u_tm2','t1',1,'active');
    INSERT INTO users VALUES ('u_ts','t1',1,'active');
    INSERT INTO users VALUES ('u_od','t1',1,'active');
    INSERT INTO organization_memberships VALUES ('u1','o1',1);
    INSERT INTO organization_memberships VALUES ('u_dis','o1',1);
    INSERT INTO organization_memberships VALUES ('u_om','o1',0);
    INSERT INTO organization_memberships VALUES ('u_tm2','o1',1);
    INSERT INTO organization_memberships VALUES ('u_ts','o1',1);
    INSERT INTO organization_memberships VALUES ('u_od','o_dis',1);
    INSERT INTO teams VALUES ('tm1','t1','o1',1);
    INSERT INTO teams VALUES ('tm2','t1','o1',1);
    INSERT INTO teams VALUES ('tm_dis','t1','o1',0);
    INSERT INTO teams VALUES ('tm_other','t1','o1',1);
    INSERT INTO team_memberships VALUES ('tm1','u1',1);
    INSERT INTO team_memberships VALUES ('tm_dis','u_ts',1);
    INSERT INTO projects VALUES ('p_other','t1','tm_other',1);
    INSERT INTO agents VALUES ('a_dis','t1',0,0);
";

#[tokio::test]
async fn lite_model_broken_ownership_fails_closed_with_distinct_reasons() {
    let mut keys: Vec<LiteKey> = Vec::new();
    let mut k = LiteKey::new("k_user_disabled", "aigateway-lite-fail-user-disabled");
    k.user_id = Some("u_dis");
    k.organization_id = Some("o1");
    keys.push(k);
    let mut k = LiteKey::new(
        "k_org_member_disabled",
        "aigateway-lite-fail-org-member-disabled",
    );
    k.user_id = Some("u_om");
    k.organization_id = Some("o1");
    keys.push(k);
    let mut k = LiteKey::new(
        "k_team_member_missing",
        "aigateway-lite-fail-team-member-missing",
    );
    k.user_id = Some("u_tm2");
    k.organization_id = Some("o1");
    k.team_id = Some("tm2");
    keys.push(k);
    let mut k = LiteKey::new("k_team_disabled", "aigateway-lite-fail-team-disabled");
    k.user_id = Some("u_ts");
    k.organization_id = Some("o1");
    k.team_id = Some("tm_dis");
    keys.push(k);
    let mut k = LiteKey::new("k_project_mismatch", "aigateway-lite-fail-project-mismatch");
    k.user_id = Some("u1");
    k.organization_id = Some("o1");
    k.team_id = Some("tm1");
    k.project_id = Some("p_other");
    keys.push(k);
    let mut k = LiteKey::new("k_agent_disabled", "aigateway-lite-fail-agent-disabled");
    k.organization_id = Some("o1");
    k.agent_id = Some("a_dis");
    keys.push(k);
    let mut k = LiteKey::new("k_service_invalid", "aigateway-lite-fail-service-invalid");
    k.user_id = Some("u1");
    k.organization_id = Some("o1");
    k.team_id = Some("tm1");
    k.is_service_account = true;
    keys.push(k);
    keys.push(LiteKey::new(
        "k_owner_missing",
        "aigateway-lite-fail-owner-missing",
    ));
    let mut k = LiteKey::new(
        "k_org_team_mismatch",
        "aigateway-lite-fail-org-team-mismatch",
    );
    k.user_id = Some("u1");
    k.organization_id = Some("o2");
    k.team_id = Some("tm1");
    keys.push(k);
    let mut k = LiteKey::new("k_user_missing", "aigateway-lite-fail-user-missing");
    k.user_id = Some("u_missing");
    k.organization_id = Some("o1");
    keys.push(k);
    let mut k = LiteKey::new("k_team_missing", "aigateway-lite-fail-team-missing");
    k.user_id = Some("u1");
    k.organization_id = Some("o1");
    k.team_id = Some("tm_missing");
    keys.push(k);
    let mut k = LiteKey::new("k_project_missing", "aigateway-lite-fail-project-missing");
    k.user_id = Some("u1");
    k.organization_id = Some("o1");
    k.team_id = Some("tm1");
    k.project_id = Some("p_missing");
    keys.push(k);
    let mut k = LiteKey::new("k_agent_missing", "aigateway-lite-fail-agent-missing");
    k.organization_id = Some("o1");
    k.agent_id = Some("a_missing");
    keys.push(k);
    let mut k = LiteKey::new("k_org_missing", "aigateway-lite-fail-org-missing");
    k.user_id = Some("u1");
    k.organization_id = Some("o_missing");
    keys.push(k);
    let mut k = LiteKey::new("k_org_disabled", "aigateway-lite-fail-org-disabled");
    k.user_id = Some("u_od");
    k.organization_id = Some("o_dis");
    keys.push(k);
    let mut k = LiteKey::new("k_tenant_mismatch", "aigateway-lite-fail-tenant-mismatch");
    k.tenant = "t2";
    k.user_id = Some("u1");
    k.organization_id = Some("o1");
    keys.push(k);

    let db = build_lite_db(LITE_SEED_FAILURES, &keys).await;
    let (up, gw) = spawn_with_keys(&db).await;
    let expected = [
        ("aigateway-lite-fail-user-disabled", "user_disabled"),
        (
            "aigateway-lite-fail-org-member-disabled",
            "org_member_disabled",
        ),
        (
            "aigateway-lite-fail-team-member-missing",
            "team_member_missing",
        ),
        ("aigateway-lite-fail-team-disabled", "team_disabled"),
        (
            "aigateway-lite-fail-project-mismatch",
            "project_team_mismatch",
        ),
        ("aigateway-lite-fail-agent-disabled", "agent_disabled"),
        (
            "aigateway-lite-fail-service-invalid",
            "service_account_invalid",
        ),
        ("aigateway-lite-fail-owner-missing", "key_owner_missing"),
        (
            "aigateway-lite-fail-org-team-mismatch",
            "organization_team_mismatch",
        ),
        ("aigateway-lite-fail-user-missing", "user_missing"),
        ("aigateway-lite-fail-team-missing", "team_missing"),
        ("aigateway-lite-fail-project-missing", "project_missing"),
        ("aigateway-lite-fail-agent-missing", "agent_missing"),
        ("aigateway-lite-fail-org-missing", "organization_missing"),
        ("aigateway-lite-fail-org-disabled", "organization_disabled"),
        ("aigateway-lite-fail-tenant-mismatch", "tenant_mismatch"),
    ];
    for (key, _) in expected {
        assert_401_and_upstream_untouched(
            &gw,
            &up,
            Some(("authorization", format!("Bearer {key}"))),
            &[key],
        )
        .await;
    }
    let log = common::read_log(&gw).await;
    for (key, reason) in expected {
        assert!(
            log.contains(reason),
            "身份错误事件应标明原因 {reason}（{key}）: {log}"
        );
    }
}

#[tokio::test]
async fn key_states_and_missing_credentials_fail_closed_and_log_reasons() {
    let mut disabled = LiteKey::new("k-disabled", "aigateway-state-disabled");
    disabled.enabled = false;
    disabled.user_id = Some("u1");
    disabled.organization_id = Some("o1");
    let mut expired = LiteKey::new("k-expired", "aigateway-state-expired");
    expired.expires_at = Some("2000-01-01T00:00:00Z");
    expired.user_id = Some("u1");
    expired.organization_id = Some("o1");
    let mut bad_expiry = LiteKey::new("k-bad-expiry", "aigateway-state-bad-expiry");
    bad_expiry.expires_at = Some("2000-01-01T00:00:00");
    bad_expiry.user_id = Some("u1");
    bad_expiry.organization_id = Some("o1");
    let db = build_lite_db(LITE_SEED_OK, &[disabled, expired, bad_expiry]).await;
    let (up, gw) = spawn_with_keys(&db).await;
    assert_401_and_upstream_untouched(&gw, &up, None, &[]).await;
    for (key, reason) in [
        ("unknown-key-123", "unknown_key"),
        ("aigateway-state-disabled", "key_disabled"),
        ("aigateway-state-expired", "key_expired"),
        ("aigateway-state-bad-expiry", "key_expiry_invalid"),
    ] {
        assert_401_and_upstream_untouched(
            &gw,
            &up,
            Some(("authorization", format!("Bearer {key}"))),
            &[key],
        )
        .await;
        let log = common::read_log(&gw).await;
        assert!(log.contains(reason), "日志应记录原因 {reason}: {log}");
    }
    let log = common::read_log(&gw).await;
    for secret in [
        "aigateway-state-disabled",
        "aigateway-state-expired",
        "aigateway-state-bad-expiry",
    ] {
        assert!(!log.contains(secret), "日志不得含 key 明文");
    }
}

#[test]
fn missing_table_refuses_to_start() {
    let runtime = tokio::runtime::Runtime::new().expect("runtime");
    let db = runtime.block_on(async { build_lite_db(LITE_SEED_OK, &[]).await });
    runtime.block_on(async {
        let pool = open_db(&db.path).await;
        sqlx::query("DROP TABLE users")
            .execute(&pool)
            .await
            .unwrap();
        pool.close().await;
        let db_path = db.path.to_string_lossy().into_owned();
        let (ok, err) = run_gateway_expect_failure(&[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", db_path.as_str()),
        ]);
        assert!(!ok, "缺表必须拒绝启动");
        assert!(err.contains("GATEWAY_KEYS_SQLITE_PATH"), "stderr: {err}");
        assert!(err.contains("users"), "stderr 应指出缺的是哪张表: {err}");
        assert!(!err.contains(&db_path), "stderr 不得回显库路径: {err}");
    });
}

// ─── 议题 #146：Agent 隔离/停用即时失败关闭、恢复即时生效、不重载、不改密钥行 ───

const AGENT_CONTROL_SEED: &str = "
    INSERT INTO organizations VALUES ('o1','t1','internal',1);
    INSERT INTO users VALUES ('u1','t1',1,'active');
    INSERT INTO organization_memberships VALUES ('u1','o1',1);
    INSERT INTO teams VALUES ('tm1','t1','o1',1);
    INSERT INTO team_memberships VALUES ('tm1','u1',1);
    INSERT INTO projects VALUES ('p1','t1','tm1',1);
    INSERT INTO agents VALUES ('a1','t1',1,0);
    INSERT INTO agents VALUES ('a2','t1',1,0);
";

async fn set_agent_flags(db: &TempDb, agent_id: &str, enabled: bool, kill_switch: bool) {
    let pool = open_db(&db.path).await;
    sqlx::query("UPDATE agents SET enabled = ?1, kill_switch = ?2 WHERE id = ?3")
        .bind(i64::from(enabled))
        .bind(i64::from(kill_switch))
        .bind(agent_id)
        .execute(&pool)
        .await
        .expect("update agent flags");
    pool.close().await;
}

async fn agent_key_rows(db: &TempDb) -> Vec<(String, String, String, i64, Option<String>)> {
    let pool = open_db(&db.path).await;
    let rows = sqlx::query_as::<_, (String, String, String, i64, Option<String>)>(
        "SELECT id, tenant_id, key_hash, enabled, agent_id FROM virtual_keys ORDER BY id",
    )
    .fetch_all(&pool)
    .await
    .expect("snapshot key rows");
    pool.close().await;
    rows
}

async fn assert_agent_keys_fail_closed(gw: &TestGateway, upstream: &MockServer, keys: &[&str]) {
    let before = upstream.received_requests().await.expect("recorded").len();
    for &key in keys {
        let resp = probe()
            .post(format!("{}/v1/messages", gw.base))
            .header("authorization", format!("Bearer {key}"))
            .header("content-type", "application/json")
            .body(
                json!({"model":"claude-x","max_tokens":8,"messages":[{"role":"user","content":"hi"}]})
                    .to_string(),
            )
            .send()
            .await
            .expect("send");
        assert_eq!(resp.status(), reqwest::StatusCode::UNAUTHORIZED);
        let body = resp.text().await.expect("body");
        for leak in ["agent_disabled", "Agent 已停用", "隔离", "停用"] {
            assert!(
                !body.contains(leak),
                "401 响应不得泄露失败原因 {leak}: {body}"
            );
        }
        assert!(!body.contains(key), "401 响应不得回显密钥明文: {body}");
    }
    assert_eq!(
        upstream.received_requests().await.expect("recorded").len(),
        before,
        "失败关闭的请求上游零请求"
    );
}

#[tokio::test]
async fn agent_isolation_and_disable_fail_closed_and_recover_without_reload() {
    let keys = [
        {
            let mut k = LiteKey::new("ka1", "aigateway-146-agent-a1-1");
            k.organization_id = Some("o1");
            k.agent_id = Some("a1");
            k
        },
        {
            let mut k = LiteKey::new("ka2", "aigateway-146-agent-a1-2");
            k.organization_id = Some("o1");
            k.agent_id = Some("a1");
            k
        },
        {
            let mut k = LiteKey::new("ko", "aigateway-146-agent-other");
            k.organization_id = Some("o1");
            k.agent_id = Some("a2");
            k
        },
        {
            let mut k = LiteKey::new("kp", "aigateway-146-personal");
            k.user_id = Some("u1");
            k.organization_id = Some("o1");
            k
        },
    ];
    let db = build_lite_db(AGENT_CONTROL_SEED, &keys).await;
    let (up, gw) = spawn_with_keys(&db).await;
    let snapshot = agent_key_rows(&db).await;
    for key in &keys {
        assert_key_reaches_upstream(&gw, &up, key.plaintext).await;
    }

    // 隔离 a1：名下两把密钥的下一请求立即 401、上游零请求、响应不泄露原因；其他 Agent 与非 Agent 密钥不受影响
    set_agent_flags(&db, "a1", true, true).await;
    assert_agent_keys_fail_closed(
        &gw,
        &up,
        &["aigateway-146-agent-a1-1", "aigateway-146-agent-a1-2"],
    )
    .await;
    assert_key_reaches_upstream(&gw, &up, "aigateway-146-agent-other").await;
    assert_key_reaches_upstream(&gw, &up, "aigateway-146-personal").await;
    assert_eq!(
        agent_key_rows(&db).await,
        snapshot,
        "隔离不改写、不删除密钥行，归属与明文哈希不变"
    );
    let log = common::read_log(&gw).await;
    assert!(
        log.contains("agent_disabled"),
        "失败原因只写身份错误事件: {log}"
    );
    for key in &keys {
        assert!(!log.contains(key.plaintext), "日志不得含密钥明文");
    }

    // 恢复隔离：同一个网关进程（不重载）下一次请求立即 200
    set_agent_flags(&db, "a1", true, false).await;
    assert_key_reaches_upstream(&gw, &up, "aigateway-146-agent-a1-1").await;
    assert_key_reaches_upstream(&gw, &up, "aigateway-146-agent-a1-2").await;

    // 停用 a1：同样立即失败关闭、不误伤其他密钥；启用后立即恢复
    set_agent_flags(&db, "a1", false, false).await;
    assert_agent_keys_fail_closed(
        &gw,
        &up,
        &["aigateway-146-agent-a1-1", "aigateway-146-agent-a1-2"],
    )
    .await;
    assert_key_reaches_upstream(&gw, &up, "aigateway-146-agent-other").await;
    assert_key_reaches_upstream(&gw, &up, "aigateway-146-personal").await;
    set_agent_flags(&db, "a1", true, false).await;
    assert_key_reaches_upstream(&gw, &up, "aigateway-146-agent-a1-1").await;
    assert_key_reaches_upstream(&gw, &up, "aigateway-146-agent-a1-2").await;
    assert_eq!(
        agent_key_rows(&db).await,
        snapshot,
        "停用/启用不改写、不删除密钥行，归属与明文哈希不变"
    );
}
