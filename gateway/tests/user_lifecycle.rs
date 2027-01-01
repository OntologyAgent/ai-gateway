//! #137 AC-2 端到端：用户停用级联非服务账号密钥，数据面下一请求立即失败且上游零请求，
//! 不重载；启用用户后已停用密钥仍保持停用；审计 changes_json 记录 cascade_key_ids 且无敏感信息。
//!
//! 真实网关二进制 + 真实 `admin apply` 子进程 + 临时身份库 + wiremock 假上游；
//! 网关不配置管理令牌（想重载也调不了），「立即生效」只能是每请求读库的结果。

mod common;

use std::path::Path;
use std::process::Stdio;

use common::{build_registry_db, gateway_bin, mock_upstream, spawn_gateway, TempDb, TestGateway};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::{Row, SqlitePool};
use tokio::io::AsyncWriteExt;
use wiremock::matchers::method;
use wiremock::{Mock, MockServer, ResponseTemplate};

const USER_PLAIN: &str = "aigateway-137-plain-user";
const TEAM_PLAIN: &str = "aigateway-137-plain-team";
const SERVICE_PLAIN: &str = "aigateway-137-plain-service";
const OTHER_PLAIN: &str = "aigateway-137-plain-other";

fn sha256_hex(text: &str) -> String {
    Sha256::digest(text.as_bytes())
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

async fn open_db(path: &Path) -> SqlitePool {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("open db")
}

async fn build_user_keys_db() -> TempDb {
    let path = std::env::temp_dir().join(format!(
        "aigateway-userlifecycle-{}.db",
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
        .expect("create fixture db");
    for sql in [
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, login_name TEXT, display_name TEXT, name TEXT, password_hash TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT, allowed_models TEXT, blocked INTEGER NOT NULL DEFAULT 0, key_alias TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0, metadata TEXT)",
    ] {
        sqlx::query(sql).execute(&pool).await.expect("create table");
    }
    for seed in [
        "INSERT INTO organizations VALUES ('o1','t1','internal',1)",
        "INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, password_hash, enabled, status) VALUES ('u1','t1','internal','alice','Alice','Alice','SENTINEL-137-PW-HASH',1,'active')",
        "INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, password_hash, enabled, status) VALUES ('u2','t1','internal','bob','Bob','Bob','SENTINEL-137-PW-HASH',1,'active')",
        "INSERT INTO organization_memberships VALUES ('u1','o1','org_member',1)",
        "INSERT INTO organization_memberships VALUES ('u2','o1','org_member',1)",
        "INSERT INTO teams (id, tenant_id, organization_id, name, enabled) VALUES ('tm1','t1','o1','团队一',1)",
        "INSERT INTO team_memberships VALUES ('tm1','u1','user',1)",
        "INSERT INTO projects (id, tenant_id, team_id, name, enabled) VALUES ('p1','t1','tm1','项目一',1)",
        "INSERT INTO agents (id, tenant_id, name, enabled, kill_switch) VALUES ('a1','t1','Agent 1',1,0)",
    ] {
        sqlx::query(seed).execute(&pool).await.expect("seed db");
    }
    for (id, plain, user_id, team_id, service_account) in [
        ("k-user", USER_PLAIN, Some("u1"), None, 0),
        ("k-team", TEAM_PLAIN, Some("u1"), Some("tm1"), 0),
        ("k-sa", SERVICE_PLAIN, None, Some("tm1"), 1),
        ("k-other", OTHER_PLAIN, Some("u2"), None, 0),
    ] {
        sqlx::query(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id, team_id, is_service_account) VALUES (?1,'t1',?2,1,?3,'o1',?4,?5)",
        )
        .bind(id)
        .bind(sha256_hex(plain))
        .bind(user_id)
        .bind(team_id)
        .bind(service_account)
        .execute(&pool)
        .await
        .expect("insert key");
    }
    pool.close().await;
    TempDb { path }
}

async fn spawn_with_keys(keys: &TempDb) -> (MockServer, TestGateway) {
    let (upstream, base) = mock_upstream().await;
    let keys_path = keys.path.to_string_lossy().into_owned();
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

async fn run_apply(registry: &Path, keys: &Path, doc: &Value) -> (i32, Value, String) {
    let args = vec![
        "admin".to_string(),
        "apply".to_string(),
        "--registry".to_string(),
        registry.to_string_lossy().into_owned(),
        "--keys".to_string(),
        keys.to_string_lossy().into_owned(),
    ];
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
    let out = child.wait_with_output().await.expect("admin apply exits");
    let stdout = String::from_utf8_lossy(&out.stdout).to_string();
    let stderr = String::from_utf8_lossy(&out.stderr).to_string();
    let report = serde_json::from_str(&stdout).unwrap_or(Value::Null);
    (out.status.code().unwrap_or(-1), report, stderr)
}

fn probe() -> reqwest::Client {
    reqwest::Client::builder().no_proxy().build().unwrap()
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
    let _ = resp.text().await.expect("body");
    assert_eq!(
        upstream.received_requests().await.expect("recorded").len(),
        before + 1,
        "启用中的密钥应到达上游"
    );
}

async fn assert_401_and_upstream_untouched(gw: &TestGateway, upstream: &MockServer, key: &str) {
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
    assert_eq!(resp.status(), reqwest::StatusCode::UNAUTHORIZED);
    let body = resp.text().await.expect("body");
    assert!(!body.contains(key), "401 响应不得回显密钥明文");
    assert_eq!(
        upstream.received_requests().await.expect("recorded").len(),
        before,
        "认证失败的下一个请求不得触达上游"
    );
}

async fn audit_dump(registry: &Path) -> String {
    let pool = open_db(registry).await;
    let rows = sqlx::query("SELECT changes_json, ops_json FROM admin_changes ORDER BY change_id")
        .fetch_all(&pool)
        .await
        .expect("read audit");
    pool.close().await;
    rows.into_iter()
        .map(|row| {
            format!(
                "{}；{}",
                row.get::<String, _>("changes_json"),
                row.get::<String, _>("ops_json")
            )
        })
        .collect::<Vec<_>>()
        .join("\n")
}

#[tokio::test]
async fn user_disable_cascades_keys_without_reload_and_enable_keeps_them_disabled() {
    let keys = build_user_keys_db().await;
    let registry = build_registry_db(&[]).await;
    let (upstream, gw) = spawn_with_keys(&keys).await;

    for plain in [USER_PLAIN, TEAM_PLAIN, SERVICE_PLAIN, OTHER_PLAIN] {
        assert_key_reaches_upstream(&gw, &upstream, plain).await;
    }

    let disable_doc = json!({
        "change_id": "c_137_disable",
        "actor": "admin",
        "reason": "离职停用",
        "ops": [{"op": "user.disable", "id": "u1"}],
    });
    let (code, report, stderr) = run_apply(&registry.path, &keys.path, &disable_doc).await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    assert_eq!(report["ok"], true, "{report}");
    assert_eq!(
        report["reload_required"], false,
        "用户停用不需要也不触发重载"
    );

    // 不重载：被级联停用的普通与团队成员密钥下一个请求立即 401、上游零请求
    assert_401_and_upstream_untouched(&gw, &upstream, USER_PLAIN).await;
    assert_401_and_upstream_untouched(&gw, &upstream, TEAM_PLAIN).await;
    // 服务账号密钥与其他用户密钥保留可用
    assert_key_reaches_upstream(&gw, &upstream, SERVICE_PLAIN).await;
    assert_key_reaches_upstream(&gw, &upstream, OTHER_PLAIN).await;

    // 启用用户：用户恢复启用，但已停用密钥仍保持停用（下一个请求继续 401、上游零请求）
    let enable_doc = json!({
        "change_id": "c_137_enable",
        "actor": "admin",
        "reason": "复职启用",
        "ops": [{"op": "user.enable", "id": "u1"}],
    });
    let (code, report, stderr) = run_apply(&registry.path, &keys.path, &enable_doc).await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    assert_eq!(report["ok"], true, "{report}");
    assert_401_and_upstream_untouched(&gw, &upstream, USER_PLAIN).await;
    assert_401_and_upstream_untouched(&gw, &upstream, TEAM_PLAIN).await;
    assert_key_reaches_upstream(&gw, &upstream, SERVICE_PLAIN).await;
    assert_key_reaches_upstream(&gw, &upstream, OTHER_PLAIN).await;
    // 审计 changes_json 记录实际被级联停用的密钥编号，且不含敏感信息
    let audit = audit_dump(&registry.path).await;
    assert!(
        audit.contains("cascade_key_ids"),
        "停用审计应含 cascade_key_ids：{audit}"
    );
    assert!(
        audit.contains("k-user") && audit.contains("k-team"),
        "{audit}"
    );
    for forbidden in [
        USER_PLAIN,
        TEAM_PLAIN,
        SERVICE_PLAIN,
        OTHER_PLAIN,
        &sha256_hex(USER_PLAIN),
        &sha256_hex(TEAM_PLAIN),
        "SENTINEL-137-PW-HASH",
    ] {
        assert!(
            !audit.contains(forbidden),
            "审计不得含敏感信息：{forbidden}"
        );
    }
}
