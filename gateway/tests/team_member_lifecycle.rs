//! #141 团队成员与成员密钥级联（端到端）：真实二进制 + 真实网关 + 临时身份库 + 假上游。
//!
//! 对应 docs/test/141-维护团队成员与成员密钥级联.md 的 AC-1（旧身份库失败关闭退出码 2、不落 4）、
//! AC-3（移除或停用成员后不重载，其本团队非服务账号密钥下一请求立即 401 且上游零请求；个人、其他团队、
//! 服务账号与其他成员四类对照不受影响；重新添加或重新启用成员关系后旧的本团队密钥仍不可用；审计无明文）。
//!
//! 所有临时库都经 `TempDb` 在 drop 时删除，不残留临时文件；密钥明文与夹具全部是明显测试哨兵。

mod common;

use std::path::Path;
use std::process::Stdio;

use common::{
    build_registry_db, chat_client, gateway_bin, mock_upstream, spawn_gateway, TempDb, TestGateway,
};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::{Row, SqlitePool};
use tokio::io::AsyncWriteExt;
use wiremock::{matchers::method, Mock, MockServer, ResponseTemplate};

const KEY_U1_TM1: &str = "SENTINEL-141-U1-TM1-KEY";
const KEY_U1_PERSONAL: &str = "SENTINEL-141-U1-PERSONAL-KEY";
const KEY_U1_TM2: &str = "SENTINEL-141-U1-TM2-KEY";
const KEY_SA_TM1: &str = "SENTINEL-141-SA-TM1-KEY";
const KEY_U2_TM1: &str = "SENTINEL-141-U2-TM1-KEY";
const PLAINTEXT_SENTINELS: [&str; 5] = [
    KEY_U1_TM1,
    KEY_U1_PERSONAL,
    KEY_U1_TM2,
    KEY_SA_TM1,
    KEY_U2_TM1,
];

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

/// 建同时满足数据面与 admin apply 写前校验的身份库，并种入 u1/u2、tm1/tm2 与五把对照密钥。
async fn build_team_db() -> TempDb {
    let path = std::env::temp_dir().join(format!(
        "aigateway-team141-{}.db",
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
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, login_name TEXT, display_name TEXT, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, expires_at TEXT, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, allowed_models TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0)",
    ] {
        sqlx::query(sql).execute(&pool).await.expect("create table");
    }
    for seed in [
        "INSERT INTO organizations VALUES ('o1','t1','internal',1)",
        "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('u1','t1','internal','u1','成员一',1,'active')",
        "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('u2','t1','internal','u2','管理员二',1,'active')",
        "INSERT INTO organization_memberships VALUES ('u1','o1','org_member',1)",
        "INSERT INTO organization_memberships VALUES ('u2','o1','org_member',1)",
        "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) VALUES ('tm1','t1','o1','团队一',NULL,NULL,1)",
        "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) VALUES ('tm2','t1','o1','团队二',NULL,NULL,1)",
        "INSERT INTO team_memberships VALUES ('tm1','u1','user',1)",
        "INSERT INTO team_memberships VALUES ('tm1','u2','admin',1)",
        "INSERT INTO team_memberships VALUES ('tm2','u1','user',1)",
    ] {
        sqlx::query(seed).execute(&pool).await.expect("seed db");
    }
    for (id, plaintext, user_id, team_id, service_account) in [
        ("k-u1-tm1", KEY_U1_TM1, Some("u1"), Some("tm1"), false),
        ("k-u1-personal", KEY_U1_PERSONAL, Some("u1"), None, false),
        ("k-u1-tm2", KEY_U1_TM2, Some("u1"), Some("tm2"), false),
        ("k-u1-sa", KEY_SA_TM1, None, Some("tm1"), true),
        ("k-u2-tm1", KEY_U2_TM1, Some("u2"), Some("tm1"), false),
    ] {
        sqlx::query(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id, team_id, is_service_account) VALUES (?1,'t1',?2,1,?3,'o1',?4,?5)",
        )
        .bind(id)
        .bind(sha256_hex(plaintext))
        .bind(user_id)
        .bind(team_id)
        .bind(i64::from(service_account))
        .execute(&pool)
        .await
        .expect("seed key");
    }
    pool.close().await;
    TempDb { path }
}

/// 旧身份库：通过 CLI 结构门槛（8 张表与核心列齐全），但 users 只有 4 个核心列、缺展示列，
/// `display.users=false`。用于验证成员操作在进入 SQL 前按退出码 2 可读迁移提示拒绝，而不是落 4。
async fn build_old_users_db() -> TempDb {
    let path = std::env::temp_dir().join(format!(
        "aigateway-team141-old-{}.db",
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
        .expect("create old fixture db");
    for sql in [
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, enabled INTEGER NOT NULL, status TEXT NOT NULL)",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id))",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0)",
    ] {
        sqlx::query(sql).execute(&pool).await.expect("create old table");
    }
    for seed in [
        "INSERT INTO organizations VALUES ('o1','t1','internal',1)",
        "INSERT INTO users VALUES ('u1','t1',1,'active')",
        "INSERT INTO organization_memberships VALUES ('u1','o1','org_member',1)",
        "INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled) VALUES ('tm1','t1','o1','团队一',NULL,NULL,1)",
        "INSERT INTO team_memberships VALUES ('tm1','u1','admin',1)",
    ] {
        sqlx::query(seed).execute(&pool).await.expect("seed old db");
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

fn member_change(change_id: &str, ops: Value) -> Value {
    json!({"change_id": change_id, "actor": "admin", "reason": "test-141", "ops": ops})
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

/// 打一次 `/v1/messages`；返回状态码。
async fn probe_status(gw: &TestGateway, key: &str) -> u16 {
    let resp = chat_client()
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
    resp.status().as_u16()
}

async fn assert_key_reaches_upstream(gw: &TestGateway, upstream: &MockServer, key: &str) {
    let before = upstream.received_requests().await.expect("recorded").len();
    let status = probe_status(gw, key).await;
    assert_eq!(status, 200, "密钥应可认证并到达上游");
    assert_eq!(
        upstream.received_requests().await.expect("recorded").len(),
        before + 1,
        "放行请求应恰好新增一次上游调用"
    );
}

async fn assert_401_and_upstream_untouched(
    gw: &TestGateway,
    upstream: &MockServer,
    key: &str,
    must_not_leak: &[&str],
) {
    let before = upstream.received_requests().await.expect("recorded").len();
    // 用 probe_status 会丢掉响应体，这里单独拿体做零泄露断言。
    let resp = chat_client()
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
    assert_eq!(
        resp.status().as_u16(),
        401,
        "停用后的本团队密钥应立即认证失败"
    );
    let body = resp.text().await.expect("body");
    for secret in must_not_leak {
        assert!(!body.contains(secret), "401 响应不得回显明文");
    }
    assert_eq!(
        upstream.received_requests().await.expect("recorded").len(),
        before,
        "认证失败不得新增上游请求"
    );
}

async fn key_enabled(keys: &Path, id: &str) -> bool {
    let pool = open_db(keys).await;
    let enabled: i64 = sqlx::query_scalar("SELECT enabled FROM virtual_keys WHERE id = ?1")
        .bind(id)
        .fetch_one(&pool)
        .await
        .expect("read key");
    pool.close().await;
    enabled != 0
}

async fn team_member_exists(keys: &Path, team_id: &str, user_id: &str) -> bool {
    let pool = open_db(keys).await;
    let row = sqlx::query("SELECT 1 FROM team_memberships WHERE team_id = ?1 AND user_id = ?2")
        .bind(team_id)
        .bind(user_id)
        .fetch_optional(&pool)
        .await
        .expect("read membership");
    pool.close().await;
    row.is_some()
}

async fn audit_text(registry: &Path) -> String {
    let pool = open_db(registry).await;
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
async fn removing_team_member_blocks_its_team_key_immediately_without_reload_and_readd_does_not_restore(
) {
    let keys = build_team_db().await;
    let registry = build_registry_db(&[]).await;
    let (upstream, gw) = spawn_with_keys(&keys).await;

    for plaintext in PLAINTEXT_SENTINELS {
        assert_key_reaches_upstream(&gw, &upstream, plaintext).await;
    }

    let remove_doc = member_change(
        "c_141_remove",
        json!([{"op": "team.member.remove", "team_id": "tm1", "user_id": "u1"}]),
    );
    let (code, report, stdout, stderr) =
        run_apply(&registry.path, &keys.path, &remove_doc, false).await;
    assert_eq!(code, 0, "{report} stdout={stdout} stderr={stderr}");
    assert_eq!(report["ok"], true);
    assert_eq!(report["reload_required"], false, "身份库改动不需要重载");
    assert!(!team_member_exists(&keys.path, "tm1", "u1").await);

    // 不重载、立即：本团队非服务账号密钥 401 且上游零请求；四类对照不受影响。
    assert_401_and_upstream_untouched(&gw, &upstream, KEY_U1_TM1, &PLAINTEXT_SENTINELS).await;
    for unaffected in [KEY_U1_PERSONAL, KEY_U1_TM2, KEY_SA_TM1, KEY_U2_TM1] {
        assert_key_reaches_upstream(&gw, &upstream, unaffected).await;
    }
    assert!(!key_enabled(&keys.path, "k-u1-tm1").await);
    for kept in ["k-u1-personal", "k-u1-tm2", "k-u1-sa", "k-u2-tm1"] {
        assert!(key_enabled(&keys.path, kept).await, "{kept} 不受影响");
    }

    // 重新添加成员关系：不恢复旧的本团队密钥。
    let readd_doc = member_change(
        "c_141_readd",
        json!([{"op": "team.member.upsert", "team_id": "tm1", "user_id": "u1", "role": "user", "enabled": true}]),
    );
    let (code, report, _, _) = run_apply(&registry.path, &keys.path, &readd_doc, false).await;
    assert_eq!(code, 0, "{report}");
    assert!(team_member_exists(&keys.path, "tm1", "u1").await);
    assert!(
        !key_enabled(&keys.path, "k-u1-tm1").await,
        "重新加入不恢复旧密钥"
    );
    assert_401_and_upstream_untouched(&gw, &upstream, KEY_U1_TM1, &PLAINTEXT_SENTINELS).await;
    for unaffected in [KEY_U1_PERSONAL, KEY_U1_TM2, KEY_SA_TM1, KEY_U2_TM1] {
        assert_key_reaches_upstream(&gw, &upstream, unaffected).await;
    }

    // 审计无明文：标准输出与登记库审计都搜不到哨兵明文。
    let audit = audit_text(&registry.path).await;
    assert!(audit.contains("team.member.remove"), "{audit}");
    assert!(audit.contains("team.member.upsert"), "{audit}");
    for plaintext in PLAINTEXT_SENTINELS {
        assert!(!audit.contains(plaintext), "审计不得含密钥明文");
        assert!(!stdout.contains(plaintext), "标准输出不得含密钥明文");
    }
}

#[tokio::test]
async fn disabling_team_membership_blocks_its_team_key_and_reenabling_does_not_restore() {
    let keys = build_team_db().await;
    let registry = build_registry_db(&[]).await;
    let (upstream, gw) = spawn_with_keys(&keys).await;

    let disable_doc = member_change(
        "c_141_disable",
        json!([{"op": "team.member.upsert", "team_id": "tm1", "user_id": "u1", "role": "user", "enabled": false}]),
    );
    let (code, report, _, _) = run_apply(&registry.path, &keys.path, &disable_doc, false).await;
    assert_eq!(code, 0, "{report}");
    assert_eq!(report["reload_required"], false);

    assert_401_and_upstream_untouched(&gw, &upstream, KEY_U1_TM1, &PLAINTEXT_SENTINELS).await;
    for unaffected in [KEY_U1_PERSONAL, KEY_U1_TM2, KEY_SA_TM1, KEY_U2_TM1] {
        assert_key_reaches_upstream(&gw, &upstream, unaffected).await;
    }
    assert!(!key_enabled(&keys.path, "k-u1-tm1").await);

    let enable_doc = member_change(
        "c_141_enable",
        json!([{"op": "team.member.upsert", "team_id": "tm1", "user_id": "u1", "role": "user", "enabled": true}]),
    );
    let (code, report, _, _) = run_apply(&registry.path, &keys.path, &enable_doc, false).await;
    assert_eq!(code, 0, "{report}");
    assert!(
        !key_enabled(&keys.path, "k-u1-tm1").await,
        "重新启用成员关系不恢复旧密钥"
    );
    assert_401_and_upstream_untouched(&gw, &upstream, KEY_U1_TM1, &PLAINTEXT_SENTINELS).await;
    for unaffected in [KEY_U1_PERSONAL, KEY_U1_TM2, KEY_SA_TM1, KEY_U2_TM1] {
        assert_key_reaches_upstream(&gw, &upstream, unaffected).await;
    }
}

#[tokio::test]
async fn team_member_ops_on_old_users_store_fail_closed_with_exit_code_2_migration_hint() {
    let keys = build_old_users_db().await;
    let registry = build_registry_db(&[]).await;

    for (change_id, op, expected_member_change) in [
        (
            "c_141_old_upsert",
            json!({"op": "team.member.upsert", "team_id": "tm1", "user_id": "u2", "role": "user", "enabled": true}),
            // 被拒的 upsert 不得改动存量成员关系：种子里的 u1 仍存在（u2 不新增由下方断言覆盖）。
            true,
        ),
        (
            "c_141_old_remove",
            json!({"op": "team.member.remove", "team_id": "tm1", "user_id": "u1"}),
            true,
        ),
    ] {
        let doc = member_change(change_id, json!([op]));
        for plan_only in [true, false] {
            let (code, report, stdout, stderr) =
                run_apply(&registry.path, &keys.path, &doc, plan_only).await;
            assert_eq!(
                code, 2,
                "{change_id} plan_only={plan_only} 应为可读迁移拒绝退出码 2（不是 4）：stdout={stdout} stderr={stderr}"
            );
            assert_eq!(report["ok"], false, "{change_id}: {report}");
            assert!(
                report
                    .get("write_blocked")
                    .map(|v| v.is_null())
                    .unwrap_or(true),
                "{change_id} 不应落到 schema_mismatch：{report}"
            );
            let text = errors_of(&report);
            assert!(
                text.contains("用户表") && text.contains("admin migrate --keys"),
                "{change_id} plan_only={plan_only} 提示：{text}"
            );
        }
        assert_eq!(
            team_member_exists(&keys.path, "tm1", "u1").await,
            expected_member_change,
            "{change_id} 拒绝后零落库"
        );
        assert!(
            !team_member_exists(&keys.path, "tm1", "u2").await,
            "{change_id} 零新增成员"
        );
    }

    // 其他操作照常：同一旧库上团队停用成功。
    let disable_doc = member_change(
        "c_141_old_team_disable",
        json!([{"op": "team.disable", "id": "tm1"}]),
    );
    let (code, report, stdout, stderr) =
        run_apply(&registry.path, &keys.path, &disable_doc, false).await;
    assert_eq!(
        code, 0,
        "团队停用应照常成功：stdout={stdout} stderr={stderr} report={report}"
    );
    assert_eq!(report["ok"], true);
}
