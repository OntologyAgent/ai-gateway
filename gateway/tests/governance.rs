//! V1.2 数据面治理集成测试：模型可见性（M3.3/M4.7）、配额限流 429（M4.5/M6）、
//! 被拒请求记录（M9.3）、选路预演（M7.4）与路由策略（M7.2）。
mod common;

use std::path::PathBuf;

use common::{mock_upstream, spawn_gateway, TestGateway};
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::SqlitePool;
use wiremock::matchers::method;
use wiremock::{Mock, ResponseTemplate};

struct TempFile {
    path: PathBuf,
}

impl TempFile {
    fn new(prefix: &str) -> Self {
        let path =
            std::env::temp_dir().join(format!("{prefix}-{}.db", uuid::Uuid::new_v4().simple()));
        Self { path }
    }
    fn as_env(&self) -> String {
        self.path.to_string_lossy().into_owned()
    }
}

impl Drop for TempFile {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.path);
        for suffix in ["-wal", "-shm"] {
            let _ = std::fs::remove_file(format!("{}{suffix}", self.path.display()));
        }
    }
}

async fn open(path: &PathBuf) -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(path)
                .create_if_missing(true),
        )
        .await
        .expect("open sqlite");
    pool
}

async fn build_registry(base_url: &str, with_quota: bool) -> TempFile {
    let file = TempFile::new("agw-gov-registry");
    let pool = open(&file.path).await;
    for ddl in [
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER)",
        "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        "CREATE TABLE model_groups (id TEXT PRIMARY KEY, display_name TEXT, description TEXT, published INTEGER NOT NULL DEFAULT 1, default_context_window INTEGER, default_max_output_tokens INTEGER, sort_strategy TEXT NOT NULL DEFAULT 'priority', sort_order INTEGER)",
        "CREATE TABLE model_group_visibility (model_group_id TEXT NOT NULL, org_id TEXT NOT NULL, PRIMARY KEY (model_group_id, org_id))",
        "CREATE TABLE quota_policies (scope_kind TEXT NOT NULL CHECK(scope_kind IN ('org','team','team_member','project','user','key','agent')), scope_id TEXT NOT NULL, period TEXT NOT NULL DEFAULT 'month' CHECK(period IN ('day','month','total')), max_amount_micros INTEGER, max_tokens INTEGER, max_requests INTEGER, rpm INTEGER, tpm INTEGER, concurrency INTEGER, limit_mode TEXT NOT NULL DEFAULT 'soft' CHECK(limit_mode IN ('soft','hard')), overage_action TEXT NOT NULL DEFAULT 'alert' CHECK(overage_action IN ('alert','reject','downgrade')), reason TEXT NOT NULL DEFAULT '', updated_by TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '', PRIMARY KEY (scope_kind, scope_id))",
    ] {
        sqlx::query(ddl).execute(&pool).await.expect("ddl");
    }
    sqlx::query("INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('p1', 'Provider One', 'DEEPSEEK_API_KEY', 1)")
        .execute(&pool)
        .await
        .expect("seed provider");
    for (id, group, priority) in [
        ("ep-g1", "g1", 20_i64),
        ("ep-g2", "g2", 20_i64),
        ("ep-g4", "g4", 20_i64),
    ] {
        let sql = format!(
            "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('{id}', 'p1', '{group}', 'anthropic_messages', '{group}', '{base_url}', 'chat', {priority}, 1)"
        );
        sqlx::query(sqlx::AssertSqlSafe(sql))
            .execute(&pool)
            .await
            .expect("seed endpoint");
    }
    // g1 未发布；g2 发布且不限制组织；g4 不建行（未登记组按兼容可见）。
    sqlx::query("INSERT INTO model_groups (id, display_name, published, sort_strategy) VALUES ('g1', 'Unpublished', 0, 'priority')")
        .execute(&pool)
        .await
        .expect("seed group g1");
    sqlx::query("INSERT INTO model_groups (id, display_name, published, sort_strategy) VALUES ('g2', 'Visible', 1, 'priority')")
        .execute(&pool)
        .await
        .expect("seed group g2");
    if with_quota {
        sqlx::query("INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests, limit_mode, overage_action, reason) VALUES ('key', 'k1', 'total', 1, 'hard', 'reject', 'test')")
            .execute(&pool)
            .await
            .expect("seed quota");
    }
    pool.close().await;
    file
}

/// 全新登记库：直接执行仓库建表脚本 `gateway/registry-schema.sql`（与 `dev-init-db.sh` 同形）。
async fn build_fresh_registry_from_schema(base_url: &str) -> TempFile {
    let file = TempFile::new("agw-gov-registry-fresh");
    let pool = open(&file.path).await;
    let schema = include_str!("../registry-schema.sql");
    for statement in schema.split(';') {
        let statement = statement.trim();
        if statement.is_empty() {
            continue;
        }
        sqlx::query(sqlx::AssertSqlSafe(statement))
            .execute(&pool)
            .await
            .expect("执行 registry-schema.sql");
    }
    sqlx::query("INSERT OR IGNORE INTO providers (id, name, credential_ref, enabled) VALUES ('p1', 'Provider One', 'DEEPSEEK_API_KEY', 1)")
        .execute(&pool)
        .await
        .expect("seed provider");
    sqlx::query("INSERT INTO model_groups (id, display_name, published, sort_strategy) VALUES ('g2', 'Visible', 1, 'priority')")
        .execute(&pool)
        .await
        .expect("seed group g2");
    sqlx::query("INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('ep-g2', 'p1', 'g2', 'anthropic_messages', 'g2', ?1, 'chat', 20, 1)")
        .bind(base_url)
        .execute(&pool)
        .await
        .expect("seed endpoint");
    pool.close().await;
    file
}

async fn build_keys(allowed_models: Option<&str>) -> TempFile {
    let file = TempFile::new("agw-gov-keys");
    let pool = open(&file.path).await;
    for ddl in [
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, models TEXT)",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, allowed_models TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0)",
    ] {
        sqlx::query(ddl).execute(&pool).await.expect("ddl");
    }
    sqlx::query(
        "INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o1','t1','internal',1)",
    )
    .execute(&pool)
    .await
    .expect("seed org");
    sqlx::query("INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u1','t1',1,'active')")
        .execute(&pool)
        .await
        .expect("seed user");
    sqlx::query("INSERT INTO organization_memberships VALUES ('u1','o1',1)")
        .execute(&pool)
        .await
        .expect("seed membership");
    let hash = Sha256::digest(b"test-key-plaintext")
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect::<String>();
    sqlx::query("INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, allowed_models, user_id, organization_id) VALUES ('k1','t1',?1,1,?2,'u1','o1')")
        .bind(hash)
        .bind(allowed_models)
        .execute(&pool)
        .await
        .expect("seed key");
    pool.close().await;
    file
}

const KEY: &str = "test-key-plaintext";

async fn spawn_governance(
    base: &str,
    registry: &TempFile,
    keys: &TempFile,
    usage: &TempFile,
    admin_token: &str,
) -> TestGateway {
    let registry_path = registry.as_env();
    let keys_path = keys.as_env();
    let usage_path = usage.as_env();
    let gw = spawn_gateway(
        base,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", &keys_path),
            ("GATEWAY_REGISTRY_SQLITE_PATH", &registry_path),
            ("GATEWAY_USAGE_SINK", "sqlite"),
            ("GATEWAY_USAGE_SQLITE_PATH", &usage_path),
            ("GATEWAY_ADMIN_TOKEN", admin_token),
        ],
    )
    .await;
    gw
}

fn client() -> reqwest::Client {
    reqwest::Client::builder().no_proxy().build().unwrap()
}

async fn messages(gw: &TestGateway, key: &str, model: &str) -> reqwest::Response {
    client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {key}"))
        .json(&serde_json::json!({"model": model, "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}))
        .send()
        .await
        .expect("send")
}

#[tokio::test]
async fn unpublished_model_is_404_and_key_allowed_models_limits_visibility() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok": true})))
        .mount(&up)
        .await;
    // 用独立登记库与密钥库，allowed_models 只含 g2。
    let registry = build_registry(&base, false).await;
    let keys = build_keys(Some(r#"["g2"]"#)).await;
    let usage = TempFile::new("agw-gov-usage");
    let gw = spawn_governance(&base, &registry, &keys, &usage, "admin-token-gov").await;
    let resp = messages(&gw, KEY, "g1").await;
    assert_eq!(resp.status(), 404, "未发布模型组应不可见");
    let resp = messages(&gw, KEY, "g2").await;
    assert_eq!(resp.status(), 200, "密钥可用模型里的 g2 应放行");
    let resp = messages(&gw, KEY, "g4").await;
    assert_eq!(resp.status(), 404, "密钥可用模型之外的 g4 应不可见");
    drop(up);
}

#[tokio::test]
async fn chat_responses_and_models_rejections_carry_organization_id() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok": true})))
        .mount(&up)
        .await;
    let registry = build_registry(&base, false).await;
    // 密钥 k1 硬限 0：已鉴权的请求会走到配额拒绝。
    insert_quota(&registry, "key", "k1", 0).await;
    let keys = build_keys(None).await;
    let usage = TempFile::new("agw-gov-usage-orgs");
    let gw = spawn_governance(&base, &registry, &keys, &usage, "admin-token-gov").await;

    // /v1/chat/completions：已解析身份的 429 带组织归属。
    let resp = client()
        .post(format!("{}/v1/chat/completions", gw.base))
        .header("authorization", format!("Bearer {KEY}"))
        .json(&serde_json::json!({"model": "g2", "messages": [{"role": "user", "content": "hi"}]}))
        .send()
        .await
        .expect("send");
    assert_eq!(resp.status(), 429);
    // /v1/chat/completions：未鉴权 401 无组织归属。
    let resp = client()
        .post(format!("{}/v1/chat/completions", gw.base))
        .body("{}")
        .send()
        .await
        .expect("send");
    assert_eq!(resp.status(), 401);
    // /v1/responses：已鉴权的 415 带组织归属（解码在鉴权之后）。
    let resp = client()
        .post(format!("{}/v1/responses", gw.base))
        .header("authorization", format!("Bearer {KEY}"))
        .header("content-encoding", "br")
        .body("{}")
        .send()
        .await
        .expect("send");
    assert_eq!(resp.status(), 415);
    // /v1/models：未鉴权 401 无组织归属。
    let resp = client()
        .get(format!("{}/v1/models", gw.base))
        .send()
        .await
        .expect("send");
    assert_eq!(resp.status(), 401);

    tokio::time::sleep(std::time::Duration::from_millis(150)).await;
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(&usage.path))
        .await
        .expect("open usage");
    let rows: Vec<(String, i64, Option<String>)> = sqlx::query_as(
        "SELECT path, status_code, organization_id FROM rejected_requests ORDER BY id",
    )
    .fetch_all(&pool)
    .await
    .expect("read rejected");
    pool.close().await;
    assert!(
        rows.contains(&("/v1/chat/completions".into(), 429, Some("o1".to_string()))),
        "chat 429 带组织：{rows:?}"
    );
    assert!(
        rows.contains(&("/v1/chat/completions".into(), 401, None)),
        "chat 401 无组织：{rows:?}"
    );
    assert!(
        rows.contains(&("/v1/responses".into(), 415, Some("o1".to_string()))),
        "responses 415 带组织：{rows:?}"
    );
    assert!(
        rows.contains(&("/v1/models".into(), 401, None)),
        "models 401 无组织：{rows:?}"
    );
    drop(up);
}

#[tokio::test]
async fn agent_quota_layer_rejects_second_request() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok": true})))
        .mount(&up)
        .await;
    // Agent 配额：用 agent 归属的密钥命中
    let registry = build_registry(&base, false).await;
    insert_quota(&registry, "agent", "a1", 1).await;
    let keys = build_lite_keys().await;
    let usage = TempFile::new("agw-gov-usage-agent");
    let gw = spawn_governance(&base, &registry, &keys, &usage, "admin-token-gov").await;
    let upstream_before = up.received_requests().await.expect("recorded").len();
    assert_eq!(messages(&gw, AGENT_QUOTA_KEY, "g2").await.status(), 200);
    assert_eq!(
        up.received_requests().await.expect("recorded").len(),
        upstream_before + 1,
        "首请求应到达上游"
    );
    let second = messages(&gw, AGENT_QUOTA_KEY, "g2").await;
    assert_eq!(second.status(), 429);
    assert_eq!(
        up.received_requests().await.expect("recorded").len(),
        upstream_before + 1,
        "Agent 配额硬限拒绝的下一请求不得到达上游"
    );
    assert!(second
        .text()
        .await
        .expect("body")
        .contains("quota exceeded"));

    drop(up);
}

/// #506 AC-1：全新建表脚本初始化的登记库能保存 Agent 配额；超限请求被拒且零上游请求，
/// 放宽或清空并重载后下一次请求立即恢复。
#[tokio::test]
async fn fresh_schema_agent_quota_rejects_over_limit_zero_upstream_and_recovers_after_relax_or_clear(
) {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok": true})))
        .mount(&up)
        .await;
    let registry = build_fresh_registry_from_schema(&base).await;
    // 修复前 registry-schema.sql 的 quota_policies.scope_kind CHECK 不含 agent，这里会被库层拒绝。
    insert_quota(&registry, "agent", "a1", 1).await;
    let keys = build_lite_keys().await;
    let usage = TempFile::new("agw-gov-usage-agent-fresh");
    let gw = spawn_governance(&base, &registry, &keys, &usage, "admin-token-gov").await;

    assert_eq!(messages(&gw, AGENT_QUOTA_KEY, "g2").await.status(), 200);
    let second = messages(&gw, AGENT_QUOTA_KEY, "g2").await;
    assert_eq!(second.status(), 429, "Agent 硬限第二请求应被拒");
    assert!(second
        .text()
        .await
        .expect("body")
        .contains("quota exceeded"));
    assert_eq!(
        up.received_requests().await.expect("recorded").len(),
        1,
        "超配额被拒的请求不得触达上游"
    );

    // 放宽上限并重载后，下一请求恢复放行。
    let pool = open(&registry.path).await;
    sqlx::query("UPDATE quota_policies SET max_requests = 10 WHERE scope_kind = 'agent' AND scope_id = 'a1'")
        .execute(&pool)
        .await
        .expect("relax agent quota");
    pool.close().await;
    post_admin_reload(&gw, "admin-token-gov").await;
    assert_eq!(
        messages(&gw, AGENT_QUOTA_KEY, "g2").await.status(),
        200,
        "放宽 Agent 配额并重载后下一请求应恢复"
    );

    // 清空配额并重载后，下一请求同样恢复放行。
    let pool = open(&registry.path).await;
    sqlx::query("DELETE FROM quota_policies WHERE scope_kind = 'agent' AND scope_id = 'a1'")
        .execute(&pool)
        .await
        .expect("clear agent quota");
    pool.close().await;
    post_admin_reload(&gw, "admin-token-gov").await;
    assert_eq!(
        messages(&gw, AGENT_QUOTA_KEY, "g2").await.status(),
        200,
        "清空 Agent 配额并重载后下一请求应恢复"
    );
    assert_eq!(
        up.received_requests().await.expect("recorded").len(),
        3,
        "两次恢复后的放行请求各触达上游一次"
    );
    drop(up);
}

#[tokio::test]
async fn hard_quota_rejects_second_request_429_and_records_rejection() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok": true})))
        .mount(&up)
        .await;
    let registry = build_registry(&base, true).await;
    let keys = build_keys(None).await;
    let usage = TempFile::new("agw-gov-usage");
    let gw = spawn_governance(&base, &registry, &keys, &usage, "admin-token-gov").await;
    let first = messages(&gw, KEY, "g2").await;
    assert_eq!(first.status(), 200);
    let second = messages(&gw, KEY, "g2").await;
    assert_eq!(second.status(), 429, "硬限配额第二请求应 429");
    let body = second.text().await.expect("body");
    assert!(body.contains("quota exceeded"), "{body}");
    // 被拒记录落库：usage.DB 的 rejected_requests
    tokio::time::sleep(std::time::Duration::from_millis(150)).await;
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(&usage.path))
        .await
        .expect("open usage");
    let rows: Vec<(i64, String, String, Option<String>)> = sqlx::query_as(
        "SELECT status_code, reason, path, organization_id FROM rejected_requests WHERE status_code = 429",
    )
    .fetch_all(&pool)
    .await
    .expect("read rejected");
    assert!(!rows.is_empty(), "429 应写入 rejected_requests");
    assert_eq!(rows[0].1, "quota_exceeded");
    assert_eq!(rows[0].2, "/v1/messages");
    assert_eq!(
        rows[0].3.as_deref(),
        Some("o1"),
        "已解析身份的配额拒绝要带组织归属"
    );
    pool.close().await;
    drop(up);
}

#[tokio::test]
async fn denied_requests_record_401_413_415_and_route_preview_works() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok": true})))
        .mount(&up)
        .await;
    let registry = build_registry(&base, false).await;
    let keys = build_keys(None).await;
    let usage = TempFile::new("agw-gov-usage");
    let gw = spawn_governance(&base, &registry, &keys, &usage, "admin-token-gov").await;
    // 401：未知 key
    let resp = client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", "Bearer nope")
        .body("{}")
        .send()
        .await
        .expect("send");
    assert_eq!(resp.status(), 401);
    // 413：实际请求体超过 64 MiB 上限（预检即拒，客户端可能先被断连）
    let big = vec![b'x'; (64 << 20) + 1];
    let resp = client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {KEY}"))
        .body(big)
        .send()
        .await;
    if let Ok(resp) = resp {
        assert_eq!(resp.status(), 413);
    }
    // 415：不支持的 Content-Encoding
    let resp = client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {KEY}"))
        .header("content-encoding", "br")
        .body("{}")
        .send()
        .await
        .expect("send");
    assert_eq!(resp.status(), 415);
    tokio::time::sleep(std::time::Duration::from_millis(150)).await;
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(&usage.path))
        .await
        .expect("open usage");
    let rows: Vec<(i64, String, Option<String>)> = sqlx::query_as(
        "SELECT status_code, reason, organization_id FROM rejected_requests ORDER BY id",
    )
    .fetch_all(&pool)
    .await
    .expect("read rejected");
    for (status, reason, _) in &rows {
        assert!(
            matches!(status, 401 | 413 | 415 | 429),
            "unexpected status {status}/{reason}"
        );
    }
    assert!(
        rows.iter().any(|(s, r, _)| *s == 401 && r == "unknown_key"),
        "{rows:?}"
    );
    assert!(
        rows.iter()
            .any(|(s, r, _)| *s == 413 && r == "body_too_large"),
        "{rows:?}"
    );
    assert!(
        rows.iter()
            .any(|(s, r, _)| *s == 415 && r == "unsupported_encoding"),
        "{rows:?}"
    );
    // 无身份的 401 没有组织归属；已鉴权的 413 / 415 带解析出的组织。
    assert!(
        rows.iter()
            .filter(|(s, _, _)| *s == 401)
            .all(|(_, _, org)| org.is_none()),
        "401 无身份不应有组织归属：{rows:?}"
    );
    assert!(
        rows.iter()
            .filter(|(s, _, _)| *s != 401)
            .all(|(_, _, org)| org.as_deref() == Some("o1")),
        "已解析身份的拒绝要写组织归属：{rows:?}"
    );
    pool.close().await;

    // 选路预演：需要管理员令牌
    let resp = client()
        .post(format!("{}/admin/route-preview", gw.base))
        .header("authorization", "Bearer admin-token-gov")
        .json(&serde_json::json!({"model": "g2", "org_id": "o1"}))
        .send()
        .await
        .expect("preview");
    assert_eq!(resp.status(), 200);
    let preview: serde_json::Value = resp.json().await.expect("json");
    assert_eq!(preview["selected_endpoint_id"], "ep-g2");
    assert_eq!(preview["reason"], "selected");
    let resp = client()
        .post(format!("{}/admin/route-preview", gw.base))
        .header("authorization", "Bearer admin-token-gov")
        .json(&serde_json::json!({"model": "g1", "org_id": "o1"}))
        .send()
        .await
        .expect("preview");
    let preview: serde_json::Value = resp.json().await.expect("json");
    assert_eq!(preview["reason"], "model_not_visible");
    let resp = client()
        .post(format!("{}/admin/route-preview", gw.base))
        .header("authorization", "Bearer admin-token-gov")
        .json(&serde_json::json!({"model": "g2"}))
        .send()
        .await
        .expect("preview");
    assert_eq!(resp.status(), 200);
    drop(up);
}

const QUOTA_KEY: &str = "test-key-lite-quota";
const SERVICE_ACCOUNT_QUOTA_KEY: &str = "test-key-lite-sa-quota";
const AGENT_QUOTA_KEY: &str = "test-key-lite-agent-quota";

/// keys v7 形状的身份库：用户 u1 + 组织 o1 + 团队 tm1 + 成员关系 + 项目 p1 + 一把全归属密钥。
async fn build_lite_keys() -> TempFile {
    let file = TempFile::new("agw-gov-lite-keys");
    let pool = open(&file.path).await;
    for ddl in [
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, models TEXT)",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, login_name TEXT, display_name TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT, allowed_models TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0, metadata TEXT)",
    ] {
        sqlx::query(ddl).execute(&pool).await.expect("ddl");
    }
    for sql in [
        "INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o1','t1','internal',1)",
        "INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u1','t1','internal',1,'active')",
        "INSERT INTO organization_memberships VALUES ('u1','o1','org_member',1)",
        "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) VALUES ('tm1','t1','o1','团队1',NULL,NULL,1)",
        "INSERT INTO team_memberships VALUES ('tm1','u1','admin',1)",
        "INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) VALUES ('p1','t1','tm1',NULL,'项目1',NULL,1)",
        "INSERT INTO agents VALUES ('a1','t1',1,0)",
    ] {
        sqlx::query(sql).execute(&pool).await.expect("seed");
    }
    let hash = Sha256::digest(QUOTA_KEY.as_bytes())
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect::<String>();
    sqlx::query(
        "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id, team_id, project_id, is_service_account) VALUES ('k1','t1',?1,1,'u1','o1','tm1','p1',0)",
    )
    .bind(hash)
    .execute(&pool)
    .await
    .expect("seed key");
    let agent_hash = Sha256::digest(AGENT_QUOTA_KEY.as_bytes())
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect::<String>();
    sqlx::query(
        "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, organization_id, agent_id, is_service_account) VALUES ('k-agent','t1',?1,1,'o1','a1',0)",
    )
    .bind(agent_hash)
    .execute(&pool)
    .await
    .expect("seed agent key");
    pool.close().await;
    file
}

async fn insert_quota(registry: &TempFile, scope_kind: &str, scope_id: &str, max_requests: i64) {
    let pool = open(&registry.path).await;
    sqlx::query(
        "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests, limit_mode, overage_action, reason) VALUES (?1, ?2, 'total', ?3, 'hard', 'reject', 'test')",
    )
    .bind(scope_kind)
    .bind(scope_id)
    .bind(max_requests)
    .execute(&pool)
    .await
    .expect("seed quota");
    pool.close().await;
}

#[tokio::test]
async fn organization_models_limit_visibility() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok": true})))
        .mount(&up)
        .await;
    let registry = build_registry(&base, false).await;
    let keys = build_lite_keys().await;
    let usage = TempFile::new("agw-gov-usage-org-models");
    let gw = spawn_governance(&base, &registry, &keys, &usage, "admin-token-gov").await;
    let pool = open(&keys.path).await;
    sqlx::query("UPDATE organizations SET models = '[\"g2\"]' WHERE id = 'o1'")
        .execute(&pool)
        .await
        .expect("org models");
    pool.close().await;
    assert_eq!(messages(&gw, QUOTA_KEY, "g2").await.status(), 200);
    assert_eq!(
        messages(&gw, QUOTA_KEY, "g4").await.status(),
        404,
        "组织模型上限外不可见"
    );
    drop(up);
}

#[tokio::test]
async fn team_and_project_models_limit_visibility() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok": true})))
        .mount(&up)
        .await;
    let registry = build_registry(&base, false).await;
    let keys = build_lite_keys().await;
    let usage = TempFile::new("agw-gov-usage-models");
    let gw = spawn_governance(&base, &registry, &keys, &usage, "admin-token-gov").await;
    assert_eq!(messages(&gw, QUOTA_KEY, "g2").await.status(), 200);
    let pool = open(&keys.path).await;
    sqlx::query("UPDATE teams SET models = '[\"g2\"]' WHERE id = 'tm1'")
        .execute(&pool)
        .await
        .expect("team models");
    pool.close().await;
    assert_eq!(messages(&gw, QUOTA_KEY, "g2").await.status(), 200);
    assert_eq!(
        messages(&gw, QUOTA_KEY, "g4").await.status(),
        404,
        "团队模型名单外不可见"
    );
    let pool = open(&keys.path).await;
    sqlx::query("UPDATE teams SET models = NULL WHERE id = 'tm1'")
        .execute(&pool)
        .await
        .expect("clear team models");
    sqlx::query("UPDATE projects SET models = '[\"g2\"]' WHERE id = 'p1'")
        .execute(&pool)
        .await
        .expect("project models");
    pool.close().await;
    assert_eq!(messages(&gw, QUOTA_KEY, "g2").await.status(), 200);
    assert_eq!(
        messages(&gw, QUOTA_KEY, "g4").await.status(),
        404,
        "项目模型名单外不可见"
    );
    drop(up);
}

/// 新身份模型的每一层配额（团队 / 用户 / 团队成员 / 项目）在请求时都独立检查。
#[tokio::test]
async fn new_model_quota_layers_each_reject_second_request() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok": true})))
        .mount(&up)
        .await;
    for (scope_kind, scope_id) in [
        ("team", "tm1"),
        ("user", "u1"),
        ("team_member", "tm1:u1"),
        ("project", "p1"),
    ] {
        let registry = build_registry(&base, false).await;
        insert_quota(&registry, scope_kind, scope_id, 1).await;
        let keys = build_lite_keys().await;
        let usage = TempFile::new("agw-gov-usage");
        let gw = spawn_governance(&base, &registry, &keys, &usage, "admin-token-gov").await;
        let first = messages(&gw, QUOTA_KEY, "g2").await;
        assert_eq!(
            first.status(),
            200,
            "{scope_kind}/{scope_id} 第一请求应通过"
        );
        let second = messages(&gw, QUOTA_KEY, "g2").await;
        assert_eq!(
            second.status(),
            429,
            "{scope_kind}/{scope_id} 第二请求应被硬限配额拒绝"
        );
        let body = second.text().await.expect("body");
        assert!(body.contains("quota exceeded"), "{scope_kind}: {body}");
    }
    drop(up);
}

/// 议题 #144 AC-4：团队成员预算只命中带 user_id 的团队成员密钥；服务账号密钥无持有人不继承成员预算。
#[tokio::test]
async fn service_account_key_does_not_hit_team_member_quota() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok": true})))
        .mount(&up)
        .await;
    let registry = build_registry(&base, false).await;
    insert_quota(&registry, "team_member", "tm1:u1", 1).await;
    let keys = build_lite_keys().await;
    let usage = TempFile::new("agw-gov-usage-sa-quota");
    let pool = open(&keys.path).await;
    let sa_hash = Sha256::digest(SERVICE_ACCOUNT_QUOTA_KEY.as_bytes())
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect::<String>();
    sqlx::query(
        "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, organization_id, team_id, is_service_account) VALUES ('k-sa','t1',?1,1,'o1','tm1',1)",
    )
    .bind(sa_hash)
    .execute(&pool)
    .await
    .expect("seed service account key");
    pool.close().await;
    let gw = spawn_governance(&base, &registry, &keys, &usage, "admin-token-gov").await;

    // 团队成员密钥命中 tm1:u1 的硬限：第一请求通过、第二请求 429
    assert_eq!(messages(&gw, QUOTA_KEY, "g2").await.status(), 200);
    assert_eq!(
        messages(&gw, QUOTA_KEY, "g2").await.status(),
        429,
        "团队成员预算应拒绝成员密钥的第二请求"
    );
    // 服务账号密钥（无 user_id）不命中团队成员预算：连续请求都放行
    assert_eq!(
        messages(&gw, SERVICE_ACCOUNT_QUOTA_KEY, "g2")
            .await
            .status(),
        200
    );
    assert_eq!(
        messages(&gw, SERVICE_ACCOUNT_QUOTA_KEY, "g2")
            .await
            .status(),
        200,
        "服务账号密钥不得命中 team_id:user_id 的团队成员预算"
    );
    drop(up);
}

const KEY_O2: &str = "test-key-o2-plaintext";

async fn list_models_for(gw: &TestGateway, key: &str) -> (u16, serde_json::Value) {
    let resp = client()
        .get(format!("{}/v1/models", gw.base))
        .header("authorization", format!("Bearer {key}"))
        .send()
        .await
        .expect("list models");
    let status = resp.status().as_u16();
    let body: serde_json::Value = resp.json().await.expect("models json");
    (status, body)
}

fn model_ids(body: &serde_json::Value) -> Vec<String> {
    body["data"]
        .as_array()
        .expect("models data")
        .iter()
        .map(|model| model["id"].as_str().expect("model id").to_string())
        .collect()
}

async fn chat_completion(gw: &TestGateway, key: &str, model: &str) -> reqwest::Response {
    client()
        .post(format!("{}/v1/chat/completions", gw.base))
        .header("authorization", format!("Bearer {key}"))
        .json(&serde_json::json!({"model": model, "messages": [{"role": "user", "content": "hi"}]}))
        .send()
        .await
        .expect("send chat completion")
}

async fn route_preview(gw: &TestGateway, admin: &str, model: &str, org: &str) -> serde_json::Value {
    let resp = client()
        .post(format!("{}/admin/route-preview", gw.base))
        .header("authorization", format!("Bearer {admin}"))
        .json(&serde_json::json!({"model": model, "org_id": org}))
        .send()
        .await
        .expect("route preview");
    assert_eq!(resp.status(), 200, "route-preview 应成功");
    resp.json().await.expect("preview json")
}

async fn post_admin_reload(gw: &TestGateway, admin: &str) {
    let resp = client()
        .post(format!("{}/admin/reload", gw.base))
        .header("authorization", format!("Bearer {admin}"))
        .send()
        .await
        .expect("admin reload");
    assert_eq!(resp.status(), 200);
}

/// #76 AC-2：发布/可见组织矩阵与排序口径在数据面生效，且改库后须重载才切换。
/// - 未发布对任何组织不可见/不可调用；
/// - 仅指定组织可见：名单内可见且可调用，名单外列表不出现、请求按模型不存在 404；
/// - 模型列表组顺序由 sort_order 决定，sort_strategy（优先级/按编号）只决定同组候选接入点选路顺序；
/// - 发布、可见组织与排序变化重载后才生效。
#[tokio::test]
async fn selected_org_visibility_sort_order_and_strategy_apply_after_reload() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "g3",
            "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 7}
        })))
        .mount(&up)
        .await;

    let registry = build_registry(&base, false).await;
    let pool = open(&registry.path).await;
    // g3 仅 o2 可见；同组两条候选接入点：ep-g3-b 优先级 50、ep-g3-a 优先级 10。
    for (ep_id, priority) in [("ep-g3-b", 50_i64), ("ep-g3-a", 10_i64)] {
        sqlx::query(
            "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES (?1, 'p1', 'g3', 'anthropic_messages', 'g3', ?2, 'chat', ?3, 1)",
        )
        .bind(ep_id)
        .bind(&base)
        .bind(priority)
        .execute(&pool)
        .await
        .expect("seed g3 endpoint");
    }
    sqlx::query(
        "INSERT INTO model_groups (id, display_name, published, sort_strategy) VALUES ('g3', 'Selected Only', 1, 'priority')",
    )
    .execute(&pool)
    .await
    .expect("seed g3 group");
    // g4 默认是未登记组（按兼容口径全部可见）；登记属性行以便后续验证 sort_order 排序变化。
    sqlx::query(
        "INSERT INTO model_groups (id, display_name, published, sort_strategy) VALUES ('g4', 'Visible Unregistered', 1, 'priority')",
    )
    .execute(&pool)
    .await
    .expect("seed g4 group");
    sqlx::query("INSERT INTO model_group_visibility (model_group_id, org_id) VALUES ('g3', 'o2')")
        .execute(&pool)
        .await
        .expect("seed g3 visibility");
    pool.close().await;

    let keys = build_keys(None).await;
    let pool = open(&keys.path).await;
    sqlx::query("INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o2', 't1', 'internal', 1)")
        .execute(&pool)
        .await
        .expect("seed o2");
    sqlx::query(
        "INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u2', 't1', 1, 'active')",
    )
    .execute(&pool)
    .await
    .expect("seed u2");
    sqlx::query("INSERT INTO organization_memberships VALUES ('u2', 'o2', 1)")
        .execute(&pool)
        .await
        .expect("seed o2 membership");
    let hash = Sha256::digest(KEY_O2.as_bytes())
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect::<String>();
    sqlx::query(
        "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, allowed_models, user_id, organization_id) VALUES ('k2', 't1', ?1, 1, NULL, 'u2', 'o2')",
    )
    .bind(hash)
    .execute(&pool)
    .await
    .expect("seed o2 key");
    pool.close().await;

    let usage = TempFile::new("agw-gov-usage-mg");
    let admin = "admin-token-gov-mg";
    let gw = spawn_governance(&base, &registry, &keys, &usage, admin).await;

    // o1：g1 未发布、g3 仅 o2 可见 → 列表只有 g2、g4；请求 g1/g3 都是 404。
    let (status, body) = list_models_for(&gw, KEY).await;
    assert_eq!(status, 200);
    assert_eq!(
        model_ids(&body),
        ["g2", "g4"],
        "名单外组织看不到仅指定组织可见的模型组"
    );
    assert_eq!(
        messages(&gw, KEY, "g3").await.status(),
        404,
        "名单外组织请求按模型不存在 404"
    );
    assert_eq!(
        messages(&gw, KEY, "g1").await.status(),
        404,
        "未发布模型对任何组织 404"
    );
    assert_eq!(chat_completion(&gw, KEY, "g3").await.status(), 404);
    assert_eq!(chat_completion(&gw, KEY, "g1").await.status(), 404);

    // o2：能看到并调用 g3，仍看不到未发布的 g1。
    let (status, body) = list_models_for(&gw, KEY_O2).await;
    assert_eq!(status, 200);
    assert_eq!(
        model_ids(&body),
        ["g2", "g3", "g4"],
        "名单内组织可见 g3，未发布 g1 不出现"
    );
    assert_eq!(
        messages(&gw, KEY_O2, "g3").await.status(),
        200,
        "名单内组织可调用 g3"
    );
    assert_eq!(chat_completion(&gw, KEY_O2, "g3").await.status(), 200);
    assert_eq!(
        messages(&gw, KEY_O2, "g1").await.status(),
        404,
        "未发布模型即使名单内也 404"
    );

    // 选路策略：priority 时选优先级高的 ep-g3-b；改库为 alphabetical 不重载不生效，重载后改选编号小的 ep-g3-a。
    let preview = route_preview(&gw, admin, "g3", "o2").await;
    assert_eq!(
        preview["selected_endpoint_id"], "ep-g3-b",
        "priority 策略按优先级选接入点"
    );
    let pool = open(&registry.path).await;
    sqlx::query("UPDATE model_groups SET sort_strategy = 'alphabetical' WHERE id = 'g3'")
        .execute(&pool)
        .await
        .expect("switch sort_strategy");
    pool.close().await;
    let preview = route_preview(&gw, admin, "g3", "o2").await;
    assert_eq!(
        preview["selected_endpoint_id"], "ep-g3-b",
        "改库未重载仍用旧快照的选路顺序"
    );
    post_admin_reload(&gw, admin).await;
    let preview = route_preview(&gw, admin, "g3", "o2").await;
    assert_eq!(
        preview["selected_endpoint_id"], "ep-g3-a",
        "alphabetical 策略按接入点编号升序选路"
    );
    // 改 sort_strategy 不得改变模型列表的模型组顺序（三组 sort_order 都为空，仍按组名升序）。
    let (status, body) = list_models_for(&gw, KEY_O2).await;
    assert_eq!(status, 200);
    assert_eq!(
        model_ids(&body),
        ["g2", "g3", "g4"],
        "sort_strategy 不改变模型列表组顺序"
    );

    // 发布状态与排序顺序：改库未重载仍用旧矩阵/旧顺序；重载后同时生效。
    let pool = open(&registry.path).await;
    sqlx::query("UPDATE model_groups SET published = 0 WHERE id = 'g3'")
        .execute(&pool)
        .await
        .expect("unpublish g3");
    sqlx::query("UPDATE model_groups SET sort_order = 2 WHERE id = 'g2'")
        .execute(&pool)
        .await
        .expect("g2 sort_order");
    sqlx::query("UPDATE model_groups SET sort_order = 1 WHERE id = 'g4'")
        .execute(&pool)
        .await
        .expect("g4 sort_order");
    pool.close().await;
    let (status, body) = list_models_for(&gw, KEY_O2).await;
    assert_eq!(status, 200);
    assert_eq!(model_ids(&body), ["g2", "g3", "g4"], "改库未重载列表不变");
    assert_eq!(
        messages(&gw, KEY_O2, "g3").await.status(),
        200,
        "改库未重载请求仍按旧快照放行"
    );

    post_admin_reload(&gw, admin).await;
    let (status, body) = list_models_for(&gw, KEY_O2).await;
    assert_eq!(status, 200);
    assert_eq!(
        model_ids(&body),
        ["g4", "g2"],
        "重载后未发布 g3 消失，组顺序按 sort_order 变为 g4、g2"
    );
    assert_eq!(
        messages(&gw, KEY_O2, "g3").await.status(),
        404,
        "重载后未发布模型 404"
    );

    // 可见组织切换：重新发布 g3 并改为仅 o1 可见；重载后 o1 可见可调，o2 列表不出现且 404。
    let pool = open(&registry.path).await;
    sqlx::query("UPDATE model_groups SET published = 1 WHERE id = 'g3'")
        .execute(&pool)
        .await
        .expect("republish g3");
    sqlx::query("DELETE FROM model_group_visibility WHERE model_group_id = 'g3'")
        .execute(&pool)
        .await
        .expect("clear g3 visibility");
    sqlx::query("INSERT INTO model_group_visibility (model_group_id, org_id) VALUES ('g3', 'o1')")
        .execute(&pool)
        .await
        .expect("g3 visible to o1");
    pool.close().await;
    post_admin_reload(&gw, admin).await;
    let (status, body) = list_models_for(&gw, KEY).await;
    assert_eq!(status, 200);
    assert_eq!(
        model_ids(&body),
        ["g4", "g2", "g3"],
        "重载后 g3 改为仅 o1 可见，空 sort_order 排后"
    );
    assert_eq!(messages(&gw, KEY, "g3").await.status(), 200);
    let (status, body) = list_models_for(&gw, KEY_O2).await;
    assert_eq!(status, 200);
    assert_eq!(
        model_ids(&body),
        ["g4", "g2"],
        "原名单内组织重载后不再看到 g3"
    );
    assert_eq!(messages(&gw, KEY_O2, "g3").await.status(), 404);
    assert_eq!(chat_completion(&gw, KEY_O2, "g3").await.status(), 404);
    drop(up);
}

/// #99：密钥可用模型名单限制在数据面立即生效，修改/清空下一请求即变、不重载；
/// 名单外已发布模型与不存在模型返回一致的不存在结果且上游零请求；可见模型列表叠加密钥名单；
/// `*` 表示不限，仍受组织模型名单与发布矩阵叠加限制。
#[tokio::test]
async fn allowed_models_limit_requests_and_model_list_and_take_effect_without_reload() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok": true})))
        .mount(&up)
        .await;
    // wiremock 0.6.5 的 reset() 会同时卸载已挂载 mock 并清空请求记录；每次 reset 后需重新挂载 200 mock。
    async fn remount_ok(up: &wiremock::MockServer) {
        Mock::given(method("POST"))
            .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok": true})))
            .mount(up)
            .await;
    }
    let registry = build_registry(&base, false).await;
    let keys = build_keys(Some(r#"["g2"]"#)).await;
    let usage = TempFile::new("agw-gov-usage-allowed-models");
    let gw = spawn_governance(&base, &registry, &keys, &usage, "admin-token-gov").await;

    // 名单内 g2 放行，且上游确实收到请求
    up.reset().await;
    remount_ok(&up).await;
    let ok = messages(&gw, KEY, "g2").await;
    assert_eq!(ok.status(), 200);
    assert_eq!(up.received_requests().await.expect("recorded").len(), 1);

    // 名单外已发布 g4：与不存在模型返回一致的不存在结果，不泄露存在性，上游零请求
    up.reset().await;
    remount_ok(&up).await;
    let denied = messages(&gw, KEY, "g4").await;
    let denied_status = denied.status().as_u16();
    let denied_body: serde_json::Value = denied.json().await.expect("denied json");
    let missing = messages(&gw, KEY, "no-such-model-99").await;
    let missing_status = missing.status().as_u16();
    let missing_body: serde_json::Value = missing.json().await.expect("missing json");
    assert_eq!(denied_status, 404);
    assert_eq!(missing_status, denied_status, "名单外与不存在模型状态一致");
    assert_eq!(
        denied_body["error"]["type"], missing_body["error"]["type"],
        "错误类型一致，不泄露模型是否存在"
    );
    assert_eq!(
        denied_body["error"]["message"], missing_body["error"]["message"],
        "错误文案一致，不泄露模型是否存在"
    );
    assert!(!denied_body.to_string().contains("g4"));
    assert_eq!(
        up.received_requests().await.expect("recorded").len(),
        0,
        "名单外模型不得触达上游"
    );

    // 可见模型列表只返回该密钥可见模型（g2 允许；g4 不在名单；g1 未发布）
    let list = client()
        .get(format!("{}/v1/models", gw.base))
        .header("authorization", format!("Bearer {KEY}"))
        .send()
        .await
        .expect("models");
    assert_eq!(list.status(), 200);
    let body: serde_json::Value = list.json().await.expect("models json");
    let ids: Vec<&str> = body["data"]
        .as_array()
        .expect("data")
        .iter()
        .map(|item| item["id"].as_str().expect("id"))
        .collect();
    assert_eq!(ids, ["g2"]);

    // 修改名单为 g4：下一请求立即按新名单生效（无需重载）：g4 通、g2 拒
    let pool = open(&keys.path).await;
    sqlx::query("UPDATE virtual_keys SET allowed_models = '[\"g4\"]' WHERE id = 'k1'")
        .execute(&pool)
        .await
        .expect("set g4");
    pool.close().await;
    up.reset().await;
    remount_ok(&up).await;
    assert_eq!(messages(&gw, KEY, "g4").await.status(), 200);
    assert_eq!(messages(&gw, KEY, "g2").await.status(), 404);
    assert_eq!(up.received_requests().await.expect("recorded").len(), 1);

    // 清空名单：下一请求立即恢复不限（g2、g4 都通；g1 仍受发布矩阵限制）
    let pool = open(&keys.path).await;
    sqlx::query("UPDATE virtual_keys SET allowed_models = NULL WHERE id = 'k1'")
        .execute(&pool)
        .await
        .expect("clear");
    pool.close().await;
    assert_eq!(messages(&gw, KEY, "g2").await.status(), 200);
    assert_eq!(messages(&gw, KEY, "g4").await.status(), 200);
    assert_eq!(messages(&gw, KEY, "g1").await.status(), 404);

    // 通配 * 表示不限，但组织模型名单仍叠加：任一不允许即不可见
    let pool = open(&keys.path).await;
    sqlx::query("UPDATE virtual_keys SET allowed_models = '[\"*\"]' WHERE id = 'k1'")
        .execute(&pool)
        .await
        .expect("set wildcard");
    pool.close().await;
    assert_eq!(messages(&gw, KEY, "g2").await.status(), 200);
    assert_eq!(messages(&gw, KEY, "g4").await.status(), 200);
    let pool = open(&keys.path).await;
    sqlx::query("UPDATE organizations SET models = '[\"g2\"]' WHERE id = 'o1'")
        .execute(&pool)
        .await
        .expect("org models");
    pool.close().await;
    assert_eq!(
        messages(&gw, KEY, "g2").await.status(),
        200,
        "密钥 * 且组织允许 g2"
    );
    assert_eq!(
        messages(&gw, KEY, "g4").await.status(),
        404,
        "密钥 * 但组织名单不允许 g4"
    );
    drop(up);
}

// ─── #140 组织层与密钥层配额实时读取、免重载与失败放行 ─────────────────────

/// 写入或覆盖一条配额策略（实时测试用，含 limit_mode / overage_action / reason）。
async fn set_quota(
    registry: &TempFile,
    scope_kind: &str,
    scope_id: &str,
    max_requests: i64,
    limit_mode: &str,
    overage_action: &str,
    reason: &str,
) {
    let pool = open(&registry.path).await;
    sqlx::query(
        "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests, limit_mode, overage_action, reason) \
         VALUES (?1, ?2, 'total', ?3, ?4, ?5, ?6) \
         ON CONFLICT(scope_kind, scope_id) DO UPDATE SET period = excluded.period, max_requests = excluded.max_requests, \
         limit_mode = excluded.limit_mode, overage_action = excluded.overage_action, reason = excluded.reason",
    )
    .bind(scope_kind)
    .bind(scope_id)
    .bind(max_requests)
    .bind(limit_mode)
    .bind(overage_action)
    .bind(reason)
    .execute(&pool)
    .await
    .expect("seed quota policy");
    pool.close().await;
}

async fn clear_quota(registry: &TempFile, scope_kind: &str, scope_id: &str) {
    let pool = open(&registry.path).await;
    sqlx::query("DELETE FROM quota_policies WHERE scope_kind = ?1 AND scope_id = ?2")
        .bind(scope_kind)
        .bind(scope_id)
        .execute(&pool)
        .await
        .expect("clear quota policy");
    pool.close().await;
}

async fn upstream_hits(up: &wiremock::MockServer) -> usize {
    up.received_requests()
        .await
        .expect("recorded requests")
        .len()
}

/// 组织层配额实时生效：硬限拒绝且上游零请求、软限与 hard+alert 只计数不拦截、放宽/移除后下一请求恢复；
/// 读库失败（缺配额表）按既有配额失败放行跳过该层并留可观测日志（不含敏感信息）。
#[tokio::test]
async fn org_quota_applies_realtime_without_reload_and_fails_open_on_read_error() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok": true})))
        .mount(&up)
        .await;
    let registry = build_registry(&base, false).await;
    let keys = build_keys(None).await;
    let usage = TempFile::new("agw-gov-usage-org-realtime");
    let gw = spawn_governance(&base, &registry, &keys, &usage, "admin-token-gov").await;

    assert_eq!(messages(&gw, KEY, "g2").await.status(), 200);
    assert_eq!(upstream_hits(&up).await, 1);

    // 不重载：插入组织层硬限 0 → 下一请求立即 429 且不再打上游
    set_quota(
        &registry,
        "org",
        "o1",
        0,
        "hard",
        "reject",
        "AGW-ORG-QUOTA-REASON-140",
    )
    .await;
    let denied = messages(&gw, KEY, "g2").await;
    assert_eq!(denied.status(), 429, "组织层硬限应立即拒绝，不需要重载");
    let denied_body = denied.text().await.expect("body");
    assert!(denied_body.contains("quota exceeded"), "{denied_body}");
    assert_eq!(upstream_hits(&up).await, 1, "组织层硬限拒绝时上游零请求");

    // 放宽：下一请求恢复
    set_quota(&registry, "org", "o1", 100, "hard", "reject", "放宽").await;
    let widened = messages(&gw, KEY, "g2").await;
    assert_eq!(widened.status(), 200, "放宽后下一请求立即恢复");
    assert_eq!(upstream_hits(&up).await, 2);

    // 移除：下一请求恢复
    clear_quota(&registry, "org", "o1").await;
    let removed = messages(&gw, KEY, "g2").await;
    assert_eq!(removed.status(), 200, "移除组织配额后下一请求立即恢复");
    assert_eq!(upstream_hits(&up).await, 3);

    // 软限：只计数不拦截
    set_quota(&registry, "org", "o1", 1, "soft", "alert", "软限").await;
    for attempt in 0..2 {
        let resp = messages(&gw, KEY, "g2").await;
        assert_eq!(
            resp.status(),
            200,
            "软限只计数不拦截（第 {} 次）",
            attempt + 1
        );
    }
    assert_eq!(upstream_hits(&up).await, 5);

    // 硬限 + 只告警：不拦截
    set_quota(&registry, "org", "o1", 1, "hard", "alert", "硬限只告警").await;
    for attempt in 0..2 {
        let resp = messages(&gw, KEY, "g2").await;
        assert_eq!(
            resp.status(),
            200,
            "硬限 + 只告警不拦截（第 {} 次）",
            attempt + 1
        );
    }
    assert_eq!(upstream_hits(&up).await, 7);

    // 读库失败：缺配额表按既有配额失败放行口径跳过该层，不误判超额、不泄露内部原因
    let pool = open(&registry.path).await;
    sqlx::query("DROP TABLE quota_policies")
        .execute(&pool)
        .await
        .expect("drop quota table");
    pool.close().await;
    let open_ok = messages(&gw, KEY, "g2").await;
    assert_eq!(open_ok.status(), 200, "配额表缺失时按失败放行跳过该层");
    let open_body = open_ok.text().await.expect("body");
    for leak in [
        "quota_policies",
        "no such table",
        "sqlite",
        "AGW-ORG-QUOTA-REASON-140",
    ] {
        assert!(
            !open_body.contains(leak),
            "响应不得泄露内部原因 {leak}: {open_body}"
        );
    }
    assert_eq!(upstream_hits(&up).await, 8);

    // 可观测日志：记录错误类别，不含密钥、配额值或理由
    tokio::time::sleep(std::time::Duration::from_millis(150)).await;
    let log = std::fs::read_to_string(&gw.log_path).unwrap_or_default();
    let lower = log.to_lowercase();
    assert!(
        lower.contains("quota") || log.contains("配额"),
        "实时读配额失败要留可观测日志：{log}"
    );
    assert!(
        lower.contains("fail")
            || lower.contains("error")
            || lower.contains("unavailable")
            || lower.contains("read")
            || lower.contains("skip")
            || log.contains("跳过"),
        "日志要记录错误类别：{log}"
    );
    assert!(!log.contains(KEY), "日志不得泄露密钥明文");
    assert!(
        !log.contains("AGW-ORG-QUOTA-REASON-140"),
        "日志不得泄露配额理由或配额值"
    );
}

/// 密钥层配额实时生效：不重载即可拒绝/放宽/移除，硬限拒绝时上游零请求。
#[tokio::test]
async fn key_quota_applies_realtime_without_reload() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok": true})))
        .mount(&up)
        .await;
    let registry = build_registry(&base, false).await;
    let keys = build_lite_keys().await;
    let usage = TempFile::new("agw-gov-usage-key-realtime");
    let gw = spawn_governance(&base, &registry, &keys, &usage, "admin-token-gov").await;

    assert_eq!(messages(&gw, QUOTA_KEY, "g2").await.status(), 200);
    assert_eq!(upstream_hits(&up).await, 1);

    set_quota(&registry, "key", "k1", 1, "hard", "reject", "密钥硬限").await;
    assert_eq!(
        messages(&gw, QUOTA_KEY, "g2").await.status(),
        200,
        "硬限 1：第一请求放行"
    );
    let second = messages(&gw, QUOTA_KEY, "g2").await;
    assert_eq!(second.status(), 429, "密钥层硬限实时拒绝，不需要重载");
    assert!(second
        .text()
        .await
        .expect("body")
        .contains("quota exceeded"));
    assert_eq!(upstream_hits(&up).await, 2, "密钥层硬限拒绝时上游零请求");

    set_quota(
        &registry,
        "key",
        "k1",
        100,
        "hard",
        "reject",
        "放宽密钥预算",
    )
    .await;
    assert_eq!(
        messages(&gw, QUOTA_KEY, "g2").await.status(),
        200,
        "放宽后下一请求立即恢复"
    );
    assert_eq!(upstream_hits(&up).await, 3);

    clear_quota(&registry, "key", "k1").await;
    assert_eq!(
        messages(&gw, QUOTA_KEY, "g2").await.status(),
        200,
        "移除密钥配额后下一请求立即恢复"
    );
    assert_eq!(upstream_hits(&up).await, 4);
}

/// 其他作用域配额仍按快照 + 重载语义：改库不重载不生效，重载后才切换。
#[tokio::test]
async fn other_scope_quota_remains_snapshot_based_until_reload() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok": true})))
        .mount(&up)
        .await;
    let registry = build_registry(&base, false).await;
    set_quota(&registry, "team", "tm1", 10, "hard", "reject", "团队上限").await;
    let keys = build_lite_keys().await;
    let usage = TempFile::new("agw-gov-usage-team-snapshot");
    let gw = spawn_governance(&base, &registry, &keys, &usage, "admin-token-gov").await;

    assert_eq!(messages(&gw, QUOTA_KEY, "g2").await.status(), 200);
    assert_eq!(messages(&gw, QUOTA_KEY, "g2").await.status(), 200);

    // 改库不重载：仍按旧快照（上限 10）放行
    set_quota(
        &registry,
        "team",
        "tm1",
        0,
        "hard",
        "reject",
        "团队上限收紧",
    )
    .await;
    assert_eq!(
        messages(&gw, QUOTA_KEY, "g2").await.status(),
        200,
        "其他作用域配额在重载前仍用旧快照"
    );
    assert_eq!(upstream_hits(&up).await, 3);

    // 重载后新快照生效：上限 0 立即拒绝
    post_admin_reload(&gw, "admin-token-gov").await;
    assert_eq!(
        messages(&gw, QUOTA_KEY, "g2").await.status(),
        429,
        "重载后团队配额收紧生效"
    );
    assert_eq!(upstream_hits(&up).await, 3, "拒绝时上游零请求");
}

/// #485 团队成员预算实时生效：本团队密钥按请求实时读 team_member 策略；硬限拒绝且上游零请求；
/// 放宽/收紧/清空下一次请求立即生效且进程内当期计数保留；个人/其他团队/其他成员/团队密钥不按此预算
/// 判定；读库失败缺配额表按失败放行跳过该层并记脱敏日志。
#[tokio::test]
async fn team_member_quota_applies_realtime_isolated_and_fails_open_485() {
    const OTHER_TEAM_KEY: &str = "test-key-485-other-team";
    const OTHER_USER_KEY: &str = "test-key-485-other-user";
    const PERSONAL_KEY: &str = "test-key-485-personal";
    const TEAM_KEY: &str = "test-key-485-team";
    const REASON: &str = "AGW-485-MEMBER-REASON";

    async fn request_and_count(
        up: &wiremock::MockServer,
        gw: &TestGateway,
        key: &str,
        expected: u16,
        hits: &mut i64,
        label: &str,
    ) -> reqwest::Response {
        let resp = messages(gw, key, "g2").await;
        assert_eq!(resp.status(), expected, "{label}");
        if expected == 200 {
            *hits += 1;
        }
        assert_eq!(
            upstream_hits(up).await as i64,
            *hits,
            "{label}：上游请求数（拒绝必须在转发前，放行才计 1 次）"
        );
        resp
    }

    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok": true})))
        .mount(&up)
        .await;
    let registry = build_registry(&base, false).await;
    let keys = build_lite_keys().await;
    {
        let pool = open(&keys.path).await;
        for sql in [
            "INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u2','t1','internal',1,'active')",
            "INSERT INTO organization_memberships VALUES ('u2','o1','org_member',1)",
            "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) VALUES ('tm2','t1','o1','团队2',NULL,NULL,1)",
            "INSERT INTO team_memberships VALUES ('tm1','u2','user',1)",
            "INSERT INTO team_memberships VALUES ('tm2','u1','user',1)",
        ] {
            sqlx::query(sql).execute(&pool).await.expect("seed member test");
        }
        let extra_keys = [
            (
                "k-485-other-team",
                OTHER_TEAM_KEY,
                Some("u1"),
                Some("tm2"),
                0,
            ),
            (
                "k-485-other-user",
                OTHER_USER_KEY,
                Some("u2"),
                Some("tm1"),
                0,
            ),
            ("k-485-personal", PERSONAL_KEY, Some("u1"), None, 0),
            ("k-485-team", TEAM_KEY, None, Some("tm1"), 1),
        ];
        for (id, plain, user_id, team_id, service_account) in extra_keys {
            let hash = Sha256::digest(plain.as_bytes())
                .iter()
                .map(|b| format!("{b:02x}"))
                .collect::<String>();
            sqlx::query(
                "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id, team_id, is_service_account) \
                 VALUES (?1, 't1', ?2, 1, ?3, 'o1', ?4, ?5)",
            )
            .bind(id)
            .bind(hash)
            .bind(user_id)
            .bind(team_id)
            .bind(service_account)
            .execute(&pool)
            .await
            .expect("seed member control key");
        }
        pool.close().await;
    }
    let usage = TempFile::new("agw-gov-usage-team-member-485");
    let gw = spawn_governance(&base, &registry, &keys, &usage, "admin-token-gov").await;
    let mut hits = 0_i64;

    // 硬限 2：本团队密钥（u1/tm1）计入 tm1:u1；第二请求后再请求被拒且上游零新增请求。
    set_quota(
        &registry,
        "team_member",
        "tm1:u1",
        2,
        "hard",
        "reject",
        REASON,
    )
    .await;
    request_and_count(
        &up,
        &gw,
        QUOTA_KEY,
        200,
        &mut hits,
        "硬限 2 第 1 次请求放行",
    )
    .await;
    request_and_count(
        &up,
        &gw,
        QUOTA_KEY,
        200,
        &mut hits,
        "硬限 2 第 2 次请求放行",
    )
    .await;
    let denied = request_and_count(
        &up,
        &gw,
        QUOTA_KEY,
        429,
        &mut hits,
        "硬限 2 第 3 次请求被拒",
    )
    .await;
    let denied_body = denied.text().await.expect("body");
    assert!(denied_body.contains("quota exceeded"), "{denied_body}");

    // 放宽到 100：下一请求立即恢复（当前计数 2，未重置）；进程内计数保留到 3。
    set_quota(
        &registry,
        "team_member",
        "tm1:u1",
        100,
        "hard",
        "reject",
        "放宽",
    )
    .await;
    request_and_count(
        &up,
        &gw,
        QUOTA_KEY,
        200,
        &mut hits,
        "放宽后下一请求立即恢复",
    )
    .await;
    // 收紧到 5：计数 3 再放行一次到 4；再收紧到 4 应立刻拒绝，证明计数没有因改策略被重置。
    set_quota(
        &registry,
        "team_member",
        "tm1:u1",
        5,
        "hard",
        "reject",
        "收紧",
    )
    .await;
    request_and_count(&up, &gw, QUOTA_KEY, 200, &mut hits, "收紧到 5 仍放行一次").await;
    set_quota(
        &registry,
        "team_member",
        "tm1:u1",
        4,
        "hard",
        "reject",
        "再收紧",
    )
    .await;
    request_and_count(
        &up,
        &gw,
        QUOTA_KEY,
        429,
        &mut hits,
        "收紧后下一请求立即被拒且计数保留",
    )
    .await;

    // 清空预算：下一请求立即恢复；软限与硬限只告警只计数不拦截。
    clear_quota(&registry, "team_member", "tm1:u1").await;
    request_and_count(
        &up,
        &gw,
        QUOTA_KEY,
        200,
        &mut hits,
        "清空成员预算后下一请求立即恢复",
    )
    .await;
    set_quota(
        &registry,
        "team_member",
        "tm1:u1",
        1,
        "soft",
        "alert",
        "软限",
    )
    .await;
    request_and_count(&up, &gw, QUOTA_KEY, 200, &mut hits, "软限第 1 次只计数放行").await;
    request_and_count(&up, &gw, QUOTA_KEY, 200, &mut hits, "软限第 2 次只计数放行").await;
    set_quota(
        &registry,
        "team_member",
        "tm1:u1",
        1,
        "hard",
        "alert",
        "硬限只告警",
    )
    .await;
    request_and_count(&up, &gw, QUOTA_KEY, 200, &mut hits, "硬限只告警第 1 次放行").await;
    request_and_count(&up, &gw, QUOTA_KEY, 200, &mut hits, "硬限只告警第 2 次放行").await;

    // 对照密钥不按 tm1:u1 成员预算判定：其他团队、其他成员、个人、团队服务账号密钥。
    set_quota(
        &registry,
        "team_member",
        "tm1:u1",
        0,
        "hard",
        "reject",
        "只限本团队成员",
    )
    .await;
    for (key, label) in [
        (OTHER_TEAM_KEY, "该成员其他团队密钥"),
        (OTHER_USER_KEY, "同团队其他成员密钥"),
        (PERSONAL_KEY, "该成员个人密钥"),
        (TEAM_KEY, "团队密钥（服务账号）"),
    ] {
        request_and_count(&up, &gw, key, 200, &mut hits, label).await;
        request_and_count(&up, &gw, key, 200, &mut hits, label).await;
    }

    // 读库失败：缺配额表按既有配额失败放行口径跳过该层，不泄露内部原因。
    let pool = open(&registry.path).await;
    sqlx::query("DROP TABLE quota_policies")
        .execute(&pool)
        .await
        .expect("drop quota table");
    pool.close().await;
    let open_ok =
        request_and_count(&up, &gw, QUOTA_KEY, 200, &mut hits, "缺配额表时失败放行").await;
    let open_body = open_ok.text().await.expect("body");
    for leak in ["quota_policies", "no such table", "sqlite", REASON] {
        assert!(
            !open_body.contains(leak),
            "响应不得泄露内部原因 {leak}: {open_body}"
        );
    }
    tokio::time::sleep(std::time::Duration::from_millis(150)).await;
    let log = std::fs::read_to_string(&gw.log_path).unwrap_or_default();
    let lower = log.to_lowercase();
    assert!(
        lower.contains("quota") || log.contains("配额"),
        "实时读配额失败要留可观测日志：{log}"
    );
    assert!(
        lower.contains("fail")
            || lower.contains("error")
            || lower.contains("unavailable")
            || lower.contains("read")
            || lower.contains("skip")
            || log.contains("跳过"),
        "日志要记录错误类别：{log}"
    );
    for secret in [
        QUOTA_KEY,
        OTHER_TEAM_KEY,
        OTHER_USER_KEY,
        PERSONAL_KEY,
        TEAM_KEY,
        REASON,
        "tm1:u1",
        "tm2:u1",
    ] {
        assert!(
            !log.contains(secret),
            "日志不得泄露密钥明文、配额理由/值或 scope_id"
        );
    }
    drop(up);
}

// ─── #145 密钥层配额实时读取、即时生效与失败放行 ──────────────────────────────

async fn set_key_quota_145(
    registry: &TempFile,
    scope_id: &str,
    max_requests: i64,
    limit_mode: &str,
    overage_action: &str,
    reason: &str,
) {
    let pool = open(&registry.path).await;
    sqlx::query(
        "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests, limit_mode, overage_action, reason) \
         VALUES ('key', ?1, 'total', ?2, ?3, ?4, ?5) \
         ON CONFLICT(scope_kind, scope_id) DO UPDATE SET period = excluded.period, \
         max_requests = excluded.max_requests, limit_mode = excluded.limit_mode, \
         overage_action = excluded.overage_action, reason = excluded.reason",
    )
    .bind(scope_id)
    .bind(max_requests)
    .bind(limit_mode)
    .bind(overage_action)
    .bind(reason)
    .execute(&pool)
    .await
    .expect("set key quota");
    pool.close().await;
}

async fn clear_key_quota_145(registry: &TempFile, scope_id: &str) {
    let pool = open(&registry.path).await;
    sqlx::query("DELETE FROM quota_policies WHERE scope_kind = 'key' AND scope_id = ?1")
        .bind(scope_id)
        .execute(&pool)
        .await
        .expect("clear key quota");
    pool.close().await;
}

async fn hits_145(up: &wiremock::MockServer) -> usize {
    up.received_requests()
        .await
        .expect("recorded requests")
        .len()
}

/// #145 AC-1：密钥层配额改完下一请求立即生效（不重载）：硬限 429 且上游零请求、软限只计数放行、
/// 放宽/清空后恢复。
#[tokio::test]
async fn key_quota_hard_limit_soft_limit_and_clear_recovery_145() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok": true})))
        .mount(&up)
        .await;
    let registry = build_registry(&base, false).await;
    let keys = build_lite_keys().await;
    let usage = TempFile::new("agw-gov-usage-key-145");
    let gw = spawn_governance(&base, &registry, &keys, &usage, "admin-token-145").await;

    assert_eq!(messages(&gw, QUOTA_KEY, "g2").await.status(), 200);
    assert_eq!(hits_145(&up).await, 1);

    // 不重载写入密钥层硬限 1：首个请求放行，第二个立即 429 且上游零新增请求
    set_key_quota_145(
        &registry,
        "k1",
        1,
        "hard",
        "reject",
        "AGW-KEY-QUOTA-REASON-145",
    )
    .await;
    assert_eq!(
        messages(&gw, QUOTA_KEY, "g2").await.status(),
        200,
        "密钥层硬限 1：首个请求放行"
    );
    let denied = messages(&gw, QUOTA_KEY, "g2").await;
    assert_eq!(denied.status(), 429, "密钥层硬限实时拒绝，不需要重载");
    let denied_body = denied.text().await.expect("body");
    assert!(denied_body.contains("quota exceeded"), "{denied_body}");
    assert_eq!(hits_145(&up).await, 2, "密钥层硬限拒绝时上游零请求");

    // 放宽：下一请求立即恢复
    set_key_quota_145(&registry, "k1", 100, "hard", "reject", "放宽密钥预算").await;
    assert_eq!(
        messages(&gw, QUOTA_KEY, "g2").await.status(),
        200,
        "放宽后下一请求立即恢复"
    );
    assert_eq!(hits_145(&up).await, 3);

    // 清空（移除策略）：下一请求立即恢复
    clear_key_quota_145(&registry, "k1").await;
    assert_eq!(
        messages(&gw, QUOTA_KEY, "g2").await.status(),
        200,
        "清空密钥配额后下一请求立即恢复"
    );
    assert_eq!(hits_145(&up).await, 4);

    // 软限：只计数告警、不拦截
    set_key_quota_145(&registry, "k1", 0, "soft", "alert", "软限只告警").await;
    for attempt in 0..2 {
        assert_eq!(
            messages(&gw, QUOTA_KEY, "g2").await.status(),
            200,
            "密钥层软限只计数不拦截（第 {} 次）",
            attempt + 1
        );
    }
    assert_eq!(hits_145(&up).await, 6);

    // 硬限但超额行为不是拒绝：只计数放行
    set_key_quota_145(&registry, "k1", 0, "hard", "alert", "硬限只告警").await;
    for attempt in 0..2 {
        assert_eq!(
            messages(&gw, QUOTA_KEY, "g2").await.status(),
            200,
            "密钥层硬限+只告警不拦截（第 {} 次）",
            attempt + 1
        );
    }
    assert_eq!(hits_145(&up).await, 8);

    // 收紧回拒绝并确认不需要重载：直接改库即可拦住下一请求
    set_key_quota_145(&registry, "k1", 0, "hard", "reject", "重新收紧").await;
    assert_eq!(
        messages(&gw, QUOTA_KEY, "g2").await.status(),
        429,
        "重新收紧后不重载立即生效"
    );
    assert_eq!(hits_145(&up).await, 8, "拒绝时上游零请求");
    drop(up);
}

/// #145 AC-3：数据面实时读密钥层配额失败/缺表时按既有失败放行口径跳过该层，
/// 留可观测日志且日志与响应不含策略值、密钥编号或明文。
#[tokio::test]
async fn key_quota_read_failure_skips_layer_and_logs_without_sensitive_values_145() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"ok": true})))
        .mount(&up)
        .await;
    let registry = build_registry(&base, false).await;
    let key_id = "AGW-KEY-ID-145";
    let reason = "AGW-KEY-QUOTA-REASON-145";
    // 先写入一条会把该密钥拦死的硬限策略；随后模拟读取失败（缺配额表）。
    let pool = open(&registry.path).await;
    sqlx::query(
        "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests, limit_mode, overage_action, reason) \
         VALUES ('key', ?1, 'total', 0, 'hard', 'reject', ?2)",
    )
    .bind(key_id)
    .bind(reason)
    .execute(&pool)
    .await
    .expect("seed key quota");
    pool.close().await;

    let keys = build_lite_keys().await;
    let pool = open(&keys.path).await;
    sqlx::query("UPDATE virtual_keys SET id = ?1 WHERE id = 'k1'")
        .bind(key_id)
        .execute(&pool)
        .await
        .expect("rename key id");
    pool.close().await;

    let usage = TempFile::new("agw-gov-usage-key-failopen-145");
    let gw = spawn_governance(&base, &registry, &keys, &usage, "admin-token-145").await;

    // 读库失败（缺配额表）：跳过密钥层并放行，不误判超额
    let pool = open(&registry.path).await;
    sqlx::query("DROP TABLE quota_policies")
        .execute(&pool)
        .await
        .expect("drop quota table");
    pool.close().await;
    let resp = messages(&gw, QUOTA_KEY, "g2").await;
    assert_eq!(
        resp.status(),
        200,
        "缺配额表时按既有配额失败放行口径跳过密钥层"
    );
    let body = resp.text().await.expect("body");
    for leak in [
        "quota_policies",
        "no such table",
        "sqlite",
        QUOTA_KEY,
        key_id,
        reason,
    ] {
        assert!(
            !body.contains(leak),
            "响应不得泄露内部原因或敏感信息 {leak}: {body}"
        );
    }
    assert_eq!(hits_145(&up).await, 1, "失败放行后请求继续到上游");

    tokio::time::sleep(std::time::Duration::from_millis(150)).await;
    let log = std::fs::read_to_string(&gw.log_path).unwrap_or_default();
    let lower = log.to_lowercase();
    assert!(
        lower.contains("quota") || log.contains("配额"),
        "实时读密钥配额失败要留可观测日志：{log}"
    );
    assert!(
        lower.contains("fail")
            || lower.contains("error")
            || lower.contains("unavailable")
            || lower.contains("read")
            || lower.contains("skip")
            || log.contains("跳过"),
        "日志要记录失败类别：{log}"
    );
    assert!(!log.contains(QUOTA_KEY), "日志不得泄露密钥明文");
    assert!(!log.contains(key_id), "日志不得记录密钥编号：{log}");
    assert!(!log.contains(reason), "日志不得泄露配额策略值或理由：{log}");
    drop(up);
}
