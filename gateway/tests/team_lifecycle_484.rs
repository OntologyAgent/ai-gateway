//! #484 团队生命周期、模型上限与停用失败关闭（端到端）：真实二进制 + 真实网关 + 临时身份库 + 假上游。
//!
//! 对应 docs/test/484-团队生命周期模型上限与停用失败关闭.md 的 AC-2（模型上限设置/保留/清空与数据面交集、
//! 即时生效免重载）、AC-3（停用后成员密钥、团队密钥、服务账号密钥下一请求立即认证失败且上游零请求，
//! 个人/其他团队密钥不受影响，重新启用立即恢复）、AC-4（删除引用一次列全/清理后删除/审计快照、
//! 删除后数据面按 team_missing 失败关闭）。所有临时库经 `TempFile` 在 drop 时删除，密钥明文均为明显测试哨兵。

mod common;

use std::path::{Path, PathBuf};
use std::process::Stdio;

use common::{chat_client, gateway_bin, mock_upstream, spawn_gateway, TestGateway};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::{Row, SqlitePool};
use tokio::io::AsyncWriteExt;
use wiremock::matchers::method;
use wiremock::{Mock, MockServer, ResponseTemplate};

const KEY_U1_TM1: &str = "SENTINEL-484-U1-TM1-KEY";
const KEY_U1_PERSONAL: &str = "SENTINEL-484-U1-PERSONAL-KEY";
const KEY_U1_TM2: &str = "SENTINEL-484-U1-TM2-KEY";
const KEY_TEAM_TM1: &str = "SENTINEL-484-TEAM-TM1-KEY";
const KEY_SA_TM1: &str = "SENTINEL-484-SA-TM1-KEY";
const KEY_U2_TM1: &str = "SENTINEL-484-U2-TM1-KEY";
const KEY_ORPHAN: &str = "SENTINEL-484-ORPHAN-TEAM-KEY";
const PLAINTEXT_SENTINELS: [&str; 7] = [
    KEY_U1_TM1,
    KEY_U1_PERSONAL,
    KEY_U1_TM2,
    KEY_TEAM_TM1,
    KEY_SA_TM1,
    KEY_U2_TM1,
    KEY_ORPHAN,
];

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

async fn open(path: &Path) -> SqlitePool {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("open sqlite")
}

async fn create(path: &Path) -> SqlitePool {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(path)
                .create_if_missing(true),
        )
        .await
        .expect("create sqlite")
}

fn sha256_hex(text: &str) -> String {
    Sha256::digest(text.as_bytes())
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

async fn build_registry(base_url: &str) -> TempFile {
    let file = TempFile::new("aigateway-484-registry");
    let pool = create(&file.path).await;
    for ddl in [
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER)",
        "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        "CREATE TABLE model_groups (id TEXT PRIMARY KEY, display_name TEXT, description TEXT, published INTEGER NOT NULL DEFAULT 1, default_context_window INTEGER, default_max_output_tokens INTEGER, sort_strategy TEXT NOT NULL DEFAULT 'priority', sort_order INTEGER)",
        "CREATE TABLE model_group_visibility (model_group_id TEXT NOT NULL, org_id TEXT NOT NULL, PRIMARY KEY (model_group_id, org_id))",
        "CREATE TABLE quota_policies (scope_kind TEXT NOT NULL CHECK(scope_kind IN ('org','team','team_member','project','user','key','agent')), scope_id TEXT NOT NULL, period TEXT NOT NULL DEFAULT 'month' CHECK(period IN ('day','month','total')), max_amount_micros INTEGER, max_tokens INTEGER, max_requests INTEGER, rpm INTEGER, tpm INTEGER, concurrency INTEGER, limit_mode TEXT NOT NULL DEFAULT 'soft' CHECK(limit_mode IN ('soft','hard')), overage_action TEXT NOT NULL DEFAULT 'alert' CHECK(overage_action IN ('alert','reject','downgrade')), reason TEXT NOT NULL DEFAULT '', updated_by TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '', PRIMARY KEY (scope_kind, scope_id))",
    ] {
        sqlx::query(ddl).execute(&pool).await.expect("registry ddl");
    }
    sqlx::query("INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('p1', 'Provider One', 'DEEPSEEK_API_KEY', 1)")
        .execute(&pool)
        .await
        .expect("seed provider");
    for model in ["g2", "g4", "g6", "g8"] {
        let sql = format!(
            "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('ep-{model}', 'p1', '{model}', 'anthropic_messages', '{model}', '{base_url}', 'chat', 20, 1)"
        );
        sqlx::query(sqlx::AssertSqlSafe(sql))
            .execute(&pool)
            .await
            .expect("seed endpoint");
        sqlx::query("INSERT INTO model_groups (id, display_name, published, sort_strategy) VALUES (?1, ?1, 1, 'priority')")
            .bind(model)
            .execute(&pool)
            .await
            .expect("seed model group");
    }
    pool.close().await;
    file
}

/// 身份库：组织 o1 模型上限 [g2,g4,g6]；团队 tm1（成员 u1 user + u2 admin）、tm2、tm-free、tm-del；
/// 七把对照密钥（成员、个人、其他团队、团队密钥、服务账号、其他成员、孤儿 team_missing）。
async fn build_keys() -> TempFile {
    let file = TempFile::new("aigateway-484-keys");
    let pool = create(&file.path).await;
    for ddl in [
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, models TEXT)",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, login_name TEXT, display_name TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT, allowed_models TEXT, key_alias TEXT, blocked INTEGER NOT NULL DEFAULT 0, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0)",
    ] {
        sqlx::query(ddl).execute(&pool).await.expect("keys ddl");
    }
    for seed in [
        "INSERT INTO organizations (id, tenant_id, kind, enabled, models) VALUES ('o1','t1','internal',1,'[\"g2\",\"g4\",\"g6\"]')",
        "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('u1','t1','internal','u1','成员一',1,'active')",
        "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('u2','t1','internal','u2','管理员二',1,'active')",
        "INSERT INTO organization_memberships VALUES ('u1','o1','org_member',1)",
        "INSERT INTO organization_memberships VALUES ('u2','o1','org_member',1)",
        "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) VALUES ('tm1','t1','o1','团队一',NULL,NULL,1)",
        "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) VALUES ('tm2','t1','o1','团队二',NULL,NULL,1)",
        "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) VALUES ('tm-free','t1',NULL,'独立团队',NULL,NULL,1)",
        "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) VALUES ('tm-del','t1','o1','待删团队',NULL,NULL,1)",
        "INSERT INTO team_memberships VALUES ('tm1','u1','user',1)",
        "INSERT INTO team_memberships VALUES ('tm1','u2','admin',1)",
        "INSERT INTO team_memberships VALUES ('tm2','u1','user',1)",
        "INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled) VALUES ('p1','t1','tm1',NULL,'项目1',NULL,1)",
    ] {
        sqlx::query(seed).execute(&pool).await.expect("seed keys");
    }
    for (id, plaintext, user_id, team_id, service_account) in [
        ("k-u1-tm1", KEY_U1_TM1, Some("u1"), Some("tm1"), 0_i64),
        ("k-u1-personal", KEY_U1_PERSONAL, Some("u1"), None, 0_i64),
        ("k-u1-tm2", KEY_U1_TM2, Some("u1"), Some("tm2"), 0_i64),
        ("k-team-tm1", KEY_TEAM_TM1, None, Some("tm1"), 0_i64),
        ("k-sa-tm1", KEY_SA_TM1, None, Some("tm1"), 1_i64),
        ("k-u2-tm1", KEY_U2_TM1, Some("u2"), Some("tm1"), 0_i64),
        ("k-orphan", KEY_ORPHAN, None, Some("tm-missing"), 0_i64),
    ] {
        sqlx::query(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id, team_id, is_service_account) VALUES (?1,'t1',?2,1,?3,'o1',?4,?5)",
        )
        .bind(id)
        .bind(sha256_hex(plaintext))
        .bind(user_id)
        .bind(team_id)
        .bind(service_account)
        .execute(&pool)
        .await
        .expect("seed key");
    }
    pool.close().await;
    file
}

async fn spawn_for(
    upstream_base: &str,
    keys: &TempFile,
    registry: &TempFile,
    usage: &TempFile,
) -> TestGateway {
    let keys_path = keys.as_env();
    let registry_path = registry.as_env();
    let usage_path = usage.as_env();
    spawn_gateway(
        upstream_base,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", &keys_path),
            ("GATEWAY_REGISTRY_SQLITE_PATH", &registry_path),
            ("GATEWAY_USAGE_SINK", "sqlite"),
            ("GATEWAY_USAGE_SQLITE_PATH", &usage_path),
            ("GATEWAY_ADMIN_TOKEN", "admin-token-484"),
        ],
    )
    .await
}

async fn run_apply(
    registry: &Path,
    keys: &Path,
    doc: &Value,
    plan_only: bool,
) -> (i32, Value, String, String) {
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
    let out = child.wait_with_output().await.expect("admin apply exits");
    let stdout = String::from_utf8_lossy(&out.stdout).to_string();
    let stderr = String::from_utf8_lossy(&out.stderr).to_string();
    let report = serde_json::from_str(&stdout).unwrap_or(Value::Null);
    (out.status.code().unwrap_or(-1), report, stdout, stderr)
}

fn errors_of(report: &Value) -> String {
    report["errors"]
        .as_array()
        .map(|items| {
            items
                .iter()
                .filter_map(|item| item.as_str())
                .collect::<Vec<_>>()
                .join("；")
        })
        .unwrap_or_default()
}

async fn messages(gw: &TestGateway, key: &str, model: &str) -> reqwest::Response {
    chat_client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {key}"))
        .header("content-type", "application/json")
        .body(
            json!({"model": model, "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]})
                .to_string(),
        )
        .send()
        .await
        .expect("send")
}

async fn upstream_hits(up: &MockServer) -> usize {
    up.received_requests()
        .await
        .expect("recorded requests")
        .len()
}

async fn assert_200_reaches_upstream(gw: &TestGateway, up: &MockServer, key: &str, model: &str) {
    let before = upstream_hits(up).await;
    let resp = messages(gw, key, model).await;
    assert_eq!(
        resp.status().as_u16(),
        200,
        "密钥 {key} 请求模型 {model} 应可认证并到达上游"
    );
    assert_eq!(
        upstream_hits(up).await,
        before + 1,
        "放行请求应恰好新增一次上游调用"
    );
}

async fn assert_401_and_upstream_untouched(
    gw: &TestGateway,
    up: &MockServer,
    key: &str,
    model: &str,
) {
    let before = upstream_hits(up).await;
    let resp = messages(gw, key, model).await;
    assert_eq!(resp.status().as_u16(), 401, "密钥 {key} 应认证失败");
    let body = resp.text().await.expect("body");
    for secret in PLAINTEXT_SENTINELS {
        assert!(!body.contains(secret), "401 响应不得回显密钥明文");
    }
    assert_eq!(upstream_hits(up).await, before, "认证失败不得新增上游请求");
}

async fn audit_changes(registry: &Path, change_id: &str) -> String {
    let pool = open(registry).await;
    let value: String =
        sqlx::query_scalar("SELECT changes_json FROM admin_changes WHERE change_id = ?1")
            .bind(change_id)
            .fetch_one(&pool)
            .await
            .expect("read changes_json");
    pool.close().await;
    value
}

async fn audit_scope(registry: &Path, change_id: &str) -> Option<String> {
    let pool = open(registry).await;
    let value: Option<String> =
        sqlx::query_scalar("SELECT scope FROM admin_changes WHERE change_id = ?1")
            .bind(change_id)
            .fetch_one(&pool)
            .await
            .expect("read scope");
    pool.close().await;
    value
}

async fn audit_text(registry: &Path) -> String {
    let pool = open(registry).await;
    let rows = sqlx::query(
        "SELECT change_id, actor, reason, ops_json, result, category, scope, detail, changes_json FROM admin_changes ORDER BY rowid",
    )
    .fetch_all(&pool)
    .await
    .expect("read audit");
    pool.close().await;
    let mut out = String::new();
    for row in rows {
        out.push_str(&format!(
            "{}|{}|{}|{}|{}|{}|{:?}|{}|{}\n",
            row.get::<String, _>("change_id"),
            row.get::<String, _>("actor"),
            row.get::<String, _>("reason"),
            row.get::<String, _>("ops_json"),
            row.get::<String, _>("result"),
            row.get::<String, _>("category"),
            row.get::<Option<String>, _>("scope"),
            row.get::<String, _>("detail"),
            row.get::<String, _>("changes_json"),
        ));
    }
    out
}

#[tokio::test]
async fn team_model_limit_set_retain_and_clear_applies_immediately_without_reload() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({"ok": true})))
        .mount(&up)
        .await;
    let registry = build_registry(&base).await;
    let keys = build_keys().await;
    let usage = TempFile::new("aigateway-484-usage-ac2");
    let gw = spawn_for(&base, &keys, &registry, &usage).await;

    // 初始：组织允许 g2/g4/g6，g8 不被组织允许；团队未设上限。
    assert_200_reaches_upstream(&gw, &up, KEY_U1_TM1, "g2").await;
    assert_200_reaches_upstream(&gw, &up, KEY_U1_TM1, "g6").await;
    let before = upstream_hits(&up).await;
    assert_eq!(messages(&gw, KEY_U1_TM1, "g8").await.status().as_u16(), 404);
    assert_eq!(
        upstream_hits(&up).await,
        before,
        "组织不允许的模型上游零请求"
    );

    // 设置团队模型上限为 [g2, g4]：立即生效，无需重载。
    let set_doc = json!({
        "change_id": "c_484_models_set",
        "actor": "admin",
        "reason": "test-484",
        "ops": [{
            "op": "team.upsert", "id": "tm1", "tenant_id": "t1", "organization_id": "o1",
            "name": "团队一", "team_alias": null, "description": null,
            "models": ["g2", "g4"], "enabled": true
        }]
    });
    let (code, report, stdout, stderr) =
        run_apply(&registry.path, &keys.path, &set_doc, false).await;
    assert_eq!(code, 0, "{report} stdout={stdout} stderr={stderr}");
    assert_eq!(report["ok"], true);
    assert_eq!(report["reload_required"], false, "身份库改动不需要重载");
    assert_200_reaches_upstream(&gw, &up, KEY_U1_TM1, "g2").await;
    assert_200_reaches_upstream(&gw, &up, KEY_U1_TM1, "g4").await;
    let before = upstream_hits(&up).await;
    assert_eq!(
        messages(&gw, KEY_U1_TM1, "g6").await.status().as_u16(),
        404,
        "组织允许但不在团队上限内的模型按模型不存在拒绝"
    );
    assert_eq!(upstream_hits(&up).await, before, "团队上限外上游零请求");

    // 只改名称/简介、不传 models：保留原上限。
    let keep_doc = json!({
        "change_id": "c_484_models_keep",
        "actor": "admin",
        "reason": "test-484",
        "ops": [{
            "op": "team.upsert", "id": "tm1", "tenant_id": "t1", "organization_id": "o1",
            "name": "团队一改名", "team_alias": null, "description": "新简介", "enabled": true
        }]
    });
    let (code, report, stdout, stderr) =
        run_apply(&registry.path, &keys.path, &keep_doc, false).await;
    assert_eq!(code, 0, "{report} stdout={stdout} stderr={stderr}");
    assert_eq!(report["reload_required"], false);
    assert_200_reaches_upstream(&gw, &up, KEY_U1_TM1, "g2").await;
    assert_200_reaches_upstream(&gw, &up, KEY_U1_TM1, "g4").await;
    let before = upstream_hits(&up).await;
    assert_eq!(messages(&gw, KEY_U1_TM1, "g6").await.status().as_u16(), 404);
    assert_eq!(
        upstream_hits(&up).await,
        before,
        "保留原上限：g6 仍被拒且上游零请求"
    );
    let pool = open(&keys.path).await;
    let stored: Option<String> = sqlx::query_scalar("SELECT models FROM teams WHERE id = 'tm1'")
        .fetch_one(&pool)
        .await
        .unwrap();
    assert_eq!(
        stored.as_deref(),
        Some(r#"["g2","g4"]"#),
        "未传 models 保留原值"
    );
    pool.close().await;

    // 清空团队模型上限（空列表）：g6 恢复按其他层判定，g8 仍被组织层拒绝；立即生效。
    let clear_doc = json!({
        "change_id": "c_484_models_clear",
        "actor": "admin",
        "reason": "test-484",
        "ops": [{
            "op": "team.upsert", "id": "tm1", "tenant_id": "t1", "organization_id": "o1",
            "name": "团队一改名", "team_alias": null, "description": "新简介",
            "models": [], "enabled": true
        }]
    });
    let (code, report, stdout, stderr) =
        run_apply(&registry.path, &keys.path, &clear_doc, false).await;
    assert_eq!(code, 0, "{report} stdout={stdout} stderr={stderr}");
    assert_eq!(report["reload_required"], false);
    assert_200_reaches_upstream(&gw, &up, KEY_U1_TM1, "g2").await;
    assert_200_reaches_upstream(&gw, &up, KEY_U1_TM1, "g4").await;
    assert_200_reaches_upstream(&gw, &up, KEY_U1_TM1, "g6").await;
    let before = upstream_hits(&up).await;
    assert_eq!(messages(&gw, KEY_U1_TM1, "g8").await.status().as_u16(), 404);
    assert_eq!(
        upstream_hits(&up).await,
        before,
        "清空只解除团队层限制，组织层仍拒绝且上游零请求"
    );
    let pool = open(&keys.path).await;
    let stored: Option<String> = sqlx::query_scalar("SELECT models FROM teams WHERE id = 'tm1'")
        .fetch_one(&pool)
        .await
        .unwrap();
    assert_eq!(stored.as_deref(), Some("[]"), "空列表清空模型上限");
    pool.close().await;
    drop(up);
}

#[tokio::test]
async fn team_disable_blocks_member_team_and_service_account_keys_immediately_and_enable_restores()
{
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({"ok": true})))
        .mount(&up)
        .await;
    let registry = build_registry(&base).await;
    let keys = build_keys().await;
    let usage = TempFile::new("aigateway-484-usage-ac3");
    let gw = spawn_for(&base, &keys, &registry, &usage).await;

    for key in [
        KEY_U1_TM1,
        KEY_U1_PERSONAL,
        KEY_U1_TM2,
        KEY_TEAM_TM1,
        KEY_SA_TM1,
        KEY_U2_TM1,
    ] {
        assert_200_reaches_upstream(&gw, &up, key, "g2").await;
    }
    assert_401_and_upstream_untouched(&gw, &up, KEY_ORPHAN, "g2").await;

    let disable_doc = json!({
        "change_id": "c_484_team_disable",
        "actor": "admin",
        "reason": "test-484",
        "affected_orgs": ["o1"],
        "ops": [{"op": "team.disable", "id": "tm1"}]
    });
    let (code, report, stdout, stderr) =
        run_apply(&registry.path, &keys.path, &disable_doc, false).await;
    assert_eq!(code, 0, "{report} stdout={stdout} stderr={stderr}");
    assert_eq!(report["ok"], true);
    assert_eq!(report["reload_required"], false, "停用团队不需要重载");

    // 不重载、下一请求立即：成员在团队内的密钥、团队密钥、服务账号密钥、其他成员在本团队的密钥均 401 且上游零请求。
    for key in [KEY_U1_TM1, KEY_TEAM_TM1, KEY_SA_TM1, KEY_U2_TM1] {
        assert_401_and_upstream_untouched(&gw, &up, key, "g2").await;
    }
    // 对照：同成员个人密钥、其他团队密钥不受影响。
    assert_200_reaches_upstream(&gw, &up, KEY_U1_PERSONAL, "g2").await;
    assert_200_reaches_upstream(&gw, &up, KEY_U1_TM2, "g2").await;
    assert_401_and_upstream_untouched(&gw, &up, KEY_ORPHAN, "g2").await;

    // 停用不删除成员、项目与密钥引用；密钥启用位不变。
    let pool = open(&keys.path).await;
    let team_enabled: i64 = sqlx::query_scalar("SELECT enabled FROM teams WHERE id = 'tm1'")
        .fetch_one(&pool)
        .await
        .unwrap();
    assert_eq!(team_enabled, 0, "团队显示停用");
    let members: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM team_memberships WHERE team_id = 'tm1'")
            .fetch_one(&pool)
            .await
            .unwrap();
    let projects: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM projects WHERE team_id = 'tm1'")
        .fetch_one(&pool)
        .await
        .unwrap();
    let keys_total: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM virtual_keys WHERE team_id = 'tm1'")
            .fetch_one(&pool)
            .await
            .unwrap();
    let keys_enabled: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM virtual_keys WHERE team_id = 'tm1' AND enabled = 1",
    )
    .fetch_one(&pool)
    .await
    .unwrap();
    assert_eq!(
        (members, projects, keys_total, keys_enabled),
        (2, 1, 4, 4),
        "停用团队不删成员/项目/密钥引用，也不改密钥启用位"
    );
    pool.close().await;
    assert_eq!(
        audit_scope(&registry.path, "c_484_team_disable")
            .await
            .as_deref(),
        Some("o1"),
        "停用审计 scope 记录团队所属组织"
    );

    let enable_doc = json!({
        "change_id": "c_484_team_enable",
        "actor": "admin",
        "reason": "test-484",
        "affected_orgs": ["o1"],
        "ops": [{"op": "team.enable", "id": "tm1"}]
    });
    let (code, report, stdout_enable, stderr) =
        run_apply(&registry.path, &keys.path, &enable_doc, false).await;
    assert_eq!(code, 0, "{report} stdout={stdout_enable} stderr={stderr}");
    assert_eq!(report["reload_required"], false);
    for key in [
        KEY_U1_TM1,
        KEY_TEAM_TM1,
        KEY_SA_TM1,
        KEY_U2_TM1,
        KEY_U1_PERSONAL,
        KEY_U1_TM2,
    ] {
        assert_200_reaches_upstream(&gw, &up, key, "g2").await;
    }
    assert_401_and_upstream_untouched(&gw, &up, KEY_ORPHAN, "g2").await;
    assert_eq!(
        audit_scope(&registry.path, "c_484_team_enable")
            .await
            .as_deref(),
        Some("o1")
    );

    let audit = audit_text(&registry.path).await;
    assert!(audit.contains("team.disable"), "{audit}");
    assert!(audit.contains("team.enable"), "{audit}");
    for plaintext in PLAINTEXT_SENTINELS {
        assert!(!audit.contains(plaintext), "审计不得含密钥明文");
        assert!(!stdout.contains(plaintext), "标准输出不得含密钥明文");
        assert!(!stdout_enable.contains(plaintext), "标准输出不得含密钥明文");
    }
    drop(up);
}

#[tokio::test]
async fn team_delete_rejects_refs_then_deletes_with_snapshot_and_orphan_key_is_team_missing() {
    let (up, base) = mock_upstream().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({"ok": true})))
        .mount(&up)
        .await;
    let registry = build_registry(&base).await;
    let keys = build_keys().await;
    let usage = TempFile::new("aigateway-484-usage-ac4");
    let gw = spawn_for(&base, &keys, &registry, &usage).await;

    // tm1 同时有项目 p1 与四把密钥引用：预览与应用均列出两类完整清单、不截断、零落库。
    let refs_plan_doc = json!({
        "change_id": "c_484_del_refs_plan",
        "actor": "admin",
        "reason": "test-484",
        "ops": [{"op": "team.delete", "id": "tm1"}]
    });
    let (plan_code, plan_report, _, _) =
        run_apply(&registry.path, &keys.path, &refs_plan_doc, true).await;
    assert_eq!(plan_code, 2, "{plan_report}");
    let plan_errors = errors_of(&plan_report);
    assert!(plan_errors.contains("项目引用 1"), "{plan_errors}");
    assert!(plan_errors.contains("密钥引用 4"), "{plan_errors}");
    assert!(
        plan_errors.contains("p1") && plan_errors.contains("项目1"),
        "{plan_errors}"
    );
    for key_id in ["k-u1-tm1", "k-team-tm1", "k-sa-tm1", "k-u2-tm1"] {
        assert!(
            plan_errors.contains(key_id),
            "引用清单缺 {key_id}: {plan_errors}"
        );
    }
    assert!(
        !plan_errors.contains("…") && !plan_errors.contains("..."),
        "引用清单不截断"
    );

    let refs_apply_doc = json!({
        "change_id": "c_484_del_refs_apply",
        "actor": "admin",
        "reason": "test-484",
        "ops": [{"op": "team.delete", "id": "tm1"}]
    });
    let (code, report, _, _) = run_apply(&registry.path, &keys.path, &refs_apply_doc, false).await;
    assert_eq!(code, 2, "{report}");
    assert_eq!(report["ok"], false);
    assert_eq!(
        errors_of(&report),
        plan_errors,
        "预览与应用返回同一完整清单"
    );
    assert_eq!(
        audit_changes(&registry.path, "c_484_del_refs_apply").await,
        "[]"
    );
    let pool = open(&keys.path).await;
    let still_there: Option<i64> = sqlx::query_scalar("SELECT 1 FROM teams WHERE id = 'tm1'")
        .fetch_optional(&pool)
        .await
        .unwrap();
    assert!(still_there.is_some(), "有引用被拒后团队仍在");
    let project_count: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM projects WHERE team_id = 'tm1'")
            .fetch_one(&pool)
            .await
            .unwrap();
    let key_count: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM virtual_keys WHERE team_id = 'tm1'")
            .fetch_one(&pool)
            .await
            .unwrap();
    assert_eq!((project_count, key_count), (1, 4), "引用未被删除");
    pool.close().await;

    // 无引用的 tm-del 可删除：审计留完整快照并带 scope；目录/详情不可再访问。
    let delete_doc = json!({
        "change_id": "c_484_del_ok",
        "actor": "admin",
        "reason": "test-484",
        "affected_orgs": ["o1"],
        "ops": [{"op": "team.delete", "id": "tm-del"}]
    });
    let (code, report, stdout, stderr) =
        run_apply(&registry.path, &keys.path, &delete_doc, false).await;
    assert_eq!(code, 0, "{report} stdout={stdout} stderr={stderr}");
    assert_eq!(report["ok"], true);
    assert_eq!(report["reload_required"], false);
    let pool = open(&keys.path).await;
    let gone: Option<i64> = sqlx::query_scalar("SELECT 1 FROM teams WHERE id = 'tm-del'")
        .fetch_optional(&pool)
        .await
        .unwrap();
    assert!(gone.is_none(), "团队删除后不可再查到");
    pool.close().await;
    let raw = audit_changes(&registry.path, "c_484_del_ok").await;
    let parsed: Value = serde_json::from_str(&raw).expect("audit json");
    let entry = &parsed[0];
    assert_eq!(entry["op"], "team.delete");
    assert_eq!(entry["id"], "tm-del");
    assert_eq!(
        entry["diff"]["enabled"],
        json!([true, false]),
        "既有 diff 保留"
    );
    assert_eq!(entry["snapshot"]["id"], "tm-del");
    assert_eq!(entry["snapshot"]["organization_id"], "o1");
    assert_eq!(entry["snapshot"]["name"], "待删团队");
    assert_eq!(entry["snapshot"]["enabled"], true);
    for key in ["team_alias", "description", "models"] {
        assert!(
            entry["snapshot"].as_object().unwrap().contains_key(key),
            "快照缺键 {key}: {raw}"
        );
    }
    assert!(
        entry["snapshot"].get("tenant_id").is_none(),
        "快照不展示 tenant_id"
    );
    assert_eq!(
        audit_scope(&registry.path, "c_484_del_ok").await.as_deref(),
        Some("o1")
    );

    // 数据面：使用不存在/已删团队归属密钥的请求按 team_missing 认证失败、上游零请求；个人密钥不受影响。
    assert_401_and_upstream_untouched(&gw, &up, KEY_ORPHAN, "g2").await;
    assert_200_reaches_upstream(&gw, &up, KEY_U1_PERSONAL, "g2").await;

    let audit = audit_text(&registry.path).await;
    for plaintext in PLAINTEXT_SENTINELS {
        assert!(!audit.contains(plaintext), "审计不得含密钥明文");
        assert!(!stdout.contains(plaintext), "标准输出不得含密钥明文");
    }
    drop(up);
}
