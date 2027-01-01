//! 议题 #200 AC-2：真实网关 + 临时身份库 + 假上游验证组织停用失败关闭与恢复，全程不重载。
//!
//! 覆盖：
//! - 停用组织后同一密钥下一请求立即 401、上游零请求；团队继承归属该组织的密钥同样失败；
//! - 对照组织的密钥始终成功，不受影响；
//! - 恢复启用后同一密钥下一请求立即恢复 200；两次都不重载（同一网关子进程持续运行）；
//! - 停用与恢复只切换 organizations.enabled，成员关系、团队、项目、密钥记录零改写，
//!   恢复后整个身份库逐行回到停用前状态；
//! - 已过期 / 已吊销 / 已封禁 / 归属其他停用组织的密钥按各自条件失败关闭，不因恢复生效；
//! - 审计可查（category=permission、result=applied），401 响应固定不泄露组织状态，日志与审计不含密钥明文。
mod common;

use std::path::Path;
use std::process::Stdio;

use common::{
    build_registry_db, chat_client, gateway_bin, mock_upstream, spawn_gateway, TempDb, TestGateway,
};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::SqlitePool;
use wiremock::{matchers::method, Mock, MockServer, ResponseTemplate};

// 明显测试哨兵（非真实密钥），用于验证日志/响应/审计零泄露。
const TARGET_KEY: &str = "agw-test-200-target-sentinel";
const TEAM_TARGET_KEY: &str = "agw-test-200-team-sentinel";
const CONTROL_KEY: &str = "agw-test-200-control-sentinel";
const EXPIRED_KEY: &str = "agw-test-200-expired-sentinel";
const REVOKED_KEY: &str = "agw-test-200-revoked-sentinel";
const BLOCKED_KEY: &str = "agw-test-200-blocked-sentinel";
const OTHER_OFF_KEY: &str = "agw-test-200-other-off-sentinel";
const ALL_KEYS: [&str; 7] = [
    TARGET_KEY,
    TEAM_TARGET_KEY,
    CONTROL_KEY,
    EXPIRED_KEY,
    REVOKED_KEY,
    BLOCKED_KEY,
    OTHER_OFF_KEY,
];

fn key_hash(plaintext: &str) -> String {
    Sha256::digest(plaintext.as_bytes())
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

/// 建身份库：目标组织 org-on（启用）、对照组 org-ctl（启用）、org-off（停用）；
/// 含已停用成员关系、团队继承密钥、已过期/已吊销/已封禁密钥。
async fn build_org_keys_db() -> TempDb {
    let path = std::env::temp_dir().join(format!(
        "aigateway-orgdisable-{}.db",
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
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'internal', login_name TEXT, display_name TEXT, enabled INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'active')",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL DEFAULT 'org_member', enabled INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user', enabled INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (team_id, user_id))",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL DEFAULT 1, kill_switch INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE dictionary_entries (kind TEXT NOT NULL, id TEXT NOT NULL, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, PRIMARY KEY (kind, id))",
        "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0, blocked INTEGER NOT NULL DEFAULT 0)",
    ] {
        sqlx::query(sql).execute(&pool).await.expect("create table");
    }
    for seed in [
        "INSERT INTO organizations VALUES ('org-on','t1','internal',1)",
        "INSERT INTO organizations VALUES ('org-ctl','t1','external',1)",
        "INSERT INTO organizations VALUES ('org-off','t1','internal',0)",
        "INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u-on','t1',1,'active')",
        "INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u-on2','t1',0,'disabled')",
        "INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u-ctl','t1',1,'active')",
        "INSERT INTO users (id, tenant_id, enabled, status) VALUES ('u-off','t1',1,'active')",
        "INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u-on','org-on',1)",
        "INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u-on2','org-on',0)",
        "INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u-ctl','org-ctl',1)",
        "INSERT INTO organization_memberships (user_id, organization_id, enabled) VALUES ('u-off','org-off',1)",
        "INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm-on','t1','org-on',1)",
        "INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm-ctl','t1','org-ctl',1)",
        "INSERT INTO team_memberships (team_id, user_id, enabled) VALUES ('tm-on','u-on',1)",
        "INSERT INTO team_memberships (team_id, user_id, enabled) VALUES ('tm-ctl','u-ctl',1)",
        "INSERT INTO projects (id, tenant_id, team_id, enabled) VALUES ('p-on','t1','tm-on',1)",
        "INSERT INTO agents (id, tenant_id, enabled, kill_switch) VALUES ('a1','t1',1,0)",
    ] {
        sqlx::query(seed).execute(&pool).await.expect("seed db");
    }
    // 过期时间用 SQLite 相对当前时间生成，不写死绝对日期（跨日/跨年不失效）。
    let past =
        sqlx::query_scalar::<_, String>("SELECT strftime('%Y-%m-%dT%H:%M:%SZ','now','-1 day')")
            .fetch_one(&pool)
            .await
            .expect("relative past timestamp");

    struct KeySeed<'a> {
        id: &'a str,
        plaintext: &'a str,
        enabled: i64,
        expires_at: Option<&'a str>,
        user_id: Option<&'a str>,
        organization_id: Option<&'a str>,
        team_id: Option<&'a str>,
        blocked: i64,
    }
    let seeds = [
        KeySeed {
            id: "k-target",
            plaintext: TARGET_KEY,
            enabled: 1,
            expires_at: None,
            user_id: Some("u-on"),
            organization_id: Some("org-on"),
            team_id: None,
            blocked: 0,
        },
        KeySeed {
            id: "k-team-target",
            plaintext: TEAM_TARGET_KEY,
            enabled: 1,
            expires_at: None,
            user_id: Some("u-on"),
            organization_id: None,
            team_id: Some("tm-on"),
            blocked: 0,
        },
        KeySeed {
            id: "k-control",
            plaintext: CONTROL_KEY,
            enabled: 1,
            expires_at: None,
            user_id: Some("u-ctl"),
            organization_id: Some("org-ctl"),
            team_id: None,
            blocked: 0,
        },
        KeySeed {
            id: "k-expired",
            plaintext: EXPIRED_KEY,
            enabled: 1,
            expires_at: Some(past.as_str()),
            user_id: Some("u-on"),
            organization_id: Some("org-on"),
            team_id: None,
            blocked: 0,
        },
        KeySeed {
            id: "k-revoked",
            plaintext: REVOKED_KEY,
            enabled: 0,
            expires_at: None,
            user_id: Some("u-on"),
            organization_id: Some("org-on"),
            team_id: None,
            blocked: 0,
        },
        KeySeed {
            id: "k-blocked",
            plaintext: BLOCKED_KEY,
            enabled: 1,
            expires_at: None,
            user_id: Some("u-on"),
            organization_id: Some("org-on"),
            team_id: None,
            blocked: 1,
        },
        KeySeed {
            id: "k-other-off",
            plaintext: OTHER_OFF_KEY,
            enabled: 1,
            expires_at: None,
            user_id: Some("u-off"),
            organization_id: Some("org-off"),
            team_id: None,
            blocked: 0,
        },
    ];
    for seed in seeds {
        sqlx::query(
            "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, expires_at, key_prefix, user_id, organization_id, team_id, blocked) VALUES (?1,'t1',?2,?3,?4,?5,?6,?7,?8,?9)",
        )
        .bind(seed.id)
        .bind(key_hash(seed.plaintext))
        .bind(seed.enabled)
        .bind(seed.expires_at)
        .bind(format!("agw-{}", seed.id))
        .bind(seed.user_id)
        .bind(seed.organization_id)
        .bind(seed.team_id)
        .bind(seed.blocked)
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
    use tokio::io::AsyncWriteExt;
    let mut child = tokio::process::Command::new(gateway_bin())
        .args([
            "admin",
            "apply",
            "--registry",
            &registry.to_string_lossy(),
            "--keys",
            &keys.to_string_lossy(),
        ])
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

async fn post_key(gw: &TestGateway, key: &str) -> (u16, String) {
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
    let status = resp.status().as_u16();
    (status, resp.text().await.unwrap_or_default())
}

async fn assert_rejected_without_upstream(gw: &TestGateway, upstream: &MockServer, key: &str) {
    let before = upstream.received_requests().await.expect("recorded").len();
    let (status, body) = post_key(gw, key).await;
    assert_eq!(status, 401, "停用/失效组织内密钥必须 401: {body}");
    assert!(
        body.contains("authentication_error") && body.contains("invalid gateway token"),
        "401 应保持固定认证失败文案: {body}"
    );
    for leaked in [
        key,
        "org-on",
        "org-off",
        "organization_disabled",
        "停用",
        "组织",
    ] {
        assert!(
            !body.contains(leaked),
            "401 响应不得向调用方泄露组织状态或密钥: {body}"
        );
    }
    let after = upstream.received_requests().await.expect("recorded").len();
    assert_eq!(after, before, "认证失败不得新增上游请求");
}

async fn assert_allowed_reaches_upstream(gw: &TestGateway, upstream: &MockServer, key: &str) {
    let before = upstream.received_requests().await.expect("recorded").len();
    let (status, body) = post_key(gw, key).await;
    assert_eq!(status, 200, "密钥应可认证并发到上游: {body}");
    let after = upstream.received_requests().await.expect("recorded").len();
    assert_eq!(after, before + 1, "成功请求应到达上游一次");
}

/// 身份库逐表快照（用于核对停用/恢复不级联删除或改写成员、团队、项目、密钥）。
async fn snapshot(path: &Path) -> Vec<(String, Vec<String>)> {
    let pool = open_db(path).await;
    let queries = [
        (
            "organizations",
            "SELECT id || '|' || tenant_id || '|' || kind || '|' || enabled FROM organizations ORDER BY id",
        ),
        (
            "users",
            "SELECT id || '|' || tenant_id || '|' || enabled || '|' || status FROM users ORDER BY id",
        ),
        (
            "organization_memberships",
            "SELECT user_id || '|' || organization_id || '|' || enabled FROM organization_memberships ORDER BY user_id, organization_id",
        ),
        (
            "teams",
            "SELECT id || '|' || tenant_id || '|' || COALESCE(organization_id,'') || '|' || enabled FROM teams ORDER BY id",
        ),
        (
            "team_memberships",
            "SELECT team_id || '|' || user_id || '|' || enabled FROM team_memberships ORDER BY team_id, user_id",
        ),
        (
            "projects",
            "SELECT id || '|' || tenant_id || '|' || COALESCE(team_id,'') || '|' || enabled FROM projects ORDER BY id",
        ),
        (
            "agents",
            "SELECT id || '|' || tenant_id || '|' || enabled || '|' || kill_switch FROM agents ORDER BY id",
        ),
        (
            "virtual_keys",
            "SELECT id || '|' || tenant_id || '|' || key_hash || '|' || enabled || '|' || COALESCE(expires_at,'') || '|' || COALESCE(key_prefix,'') || '|' || COALESCE(user_id,'') || '|' || COALESCE(organization_id,'') || '|' || COALESCE(team_id,'') || '|' || COALESCE(project_id,'') || '|' || COALESCE(agent_id,'') || '|' || is_service_account || '|' || blocked FROM virtual_keys ORDER BY id",
        ),
    ];
    let mut out = Vec::new();
    for (name, sql) in queries {
        let rows = sqlx::query_scalar::<_, String>(sqlx::AssertSqlSafe(sql))
            .fetch_all(&pool)
            .await
            .expect("snapshot table");
        out.push((name.to_string(), rows));
    }
    pool.close().await;
    out
}

async fn audit_rows(registry: &Path) -> Vec<String> {
    let pool = open_db(registry).await;
    let rows = sqlx::query_scalar::<_, String>(
        "SELECT change_id || '|' || result || '|' || category || '|' || COALESCE(ops_json,'') || '|' || COALESCE(scope,'') || '|' || COALESCE(detail,'') || '|' || COALESCE(changes_json,'') FROM admin_changes ORDER BY rowid",
    )
    .fetch_all(&pool)
    .await
    .expect("read audit");
    pool.close().await;
    rows
}

#[tokio::test]
async fn org_disable_fails_closed_immediately_and_restore_recovers_without_reload() {
    let keys = build_org_keys_db().await;
    let registry = build_registry_db(&[]).await;
    let (upstream, mut gw) = spawn_with_keys(&keys).await;
    let process_id = gw.child.id();
    let before = snapshot(&keys.path).await;

    // 阳性对照与既有失败条件（停用前）：目标组织的密钥与对照组织密钥都可用
    assert_allowed_reaches_upstream(&gw, &upstream, TARGET_KEY).await;
    assert_allowed_reaches_upstream(&gw, &upstream, TEAM_TARGET_KEY).await;
    assert_allowed_reaches_upstream(&gw, &upstream, CONTROL_KEY).await;
    for key in [EXPIRED_KEY, REVOKED_KEY, BLOCKED_KEY, OTHER_OFF_KEY] {
        assert_rejected_without_upstream(&gw, &upstream, key).await;
    }

    // 停用组织：只切换 organizations.enabled，不需要重载
    let disable_doc = json!({
        "change_id": "c_org_disable_200",
        "actor": "admin",
        "reason": "测试停用组织",
        "ops": [{"op": "org.disable", "id": "org-on"}],
    });
    let (code, report, stderr) = run_apply(&registry.path, &keys.path, &disable_doc).await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    assert_eq!(report["ok"], true, "{report}");
    assert_eq!(report["reload_required"], false, "停用组织不需要重载");
    assert_eq!(report["changes"][0]["op"], "org.disable");
    assert_eq!(report["changes"][0]["before"]["enabled"], true);
    assert!(
        report["changes"][0]["after"].is_null(),
        "停用报告：改前启用，改后为空"
    );

    // 不重载、立刻：同一密钥下一请求 401 且上游零请求；团队归属同组织的密钥同样失败；
    // 对照组织密钥仍成功
    assert_rejected_without_upstream(&gw, &upstream, TARGET_KEY).await;
    assert_rejected_without_upstream(&gw, &upstream, TEAM_TARGET_KEY).await;
    assert_allowed_reaches_upstream(&gw, &upstream, CONTROL_KEY).await;

    // 停用中快照：只改了 org-on 的启用位，成员关系、团队、项目、密钥均未被删除或改写
    let during = snapshot(&keys.path).await;
    for ((name, rows_before), (name_after, rows_during)) in before.iter().zip(during.iter()) {
        assert_eq!(name, name_after);
        if name == "organizations" {
            let expected: Vec<String> = rows_before
                .iter()
                .map(|row| {
                    if row == "org-on|t1|internal|1" {
                        "org-on|t1|internal|0".to_string()
                    } else {
                        row.clone()
                    }
                })
                .collect();
            assert_eq!(rows_during, &expected, "停用只能切换目标组织启用位");
            assert!(rows_during.iter().any(|row| row == "org-on|t1|internal|0"));
        } else {
            assert_eq!(rows_during, rows_before, "{name} 不得被停用改写");
        }
    }

    // 审计可查且不含明文
    let audit = audit_rows(&registry.path).await;
    assert_eq!(audit.len(), 1, "{audit:?}");
    assert!(audit[0].contains("c_org_disable_200"), "{audit:?}");
    assert!(
        audit[0].contains("permission"),
        "组织变更审计分类应为 permission: {audit:?}"
    );
    assert!(audit[0].contains("applied"), "{audit:?}");
    assert!(audit[0].contains("org.disable"), "{audit:?}");
    for key in ALL_KEYS {
        assert!(!audit[0].contains(key), "审计不得含密钥明文");
    }

    // 恢复启用：org.upsert enabled=true，同样不需要重载
    let restore_doc = json!({
        "change_id": "c_org_restore_200",
        "actor": "admin",
        "reason": "测试恢复组织",
        "ops": [{"op": "org.upsert", "id": "org-on", "tenant_id": "t1", "kind": "internal", "enabled": true}],
    });
    let (code, report, stderr) = run_apply(&registry.path, &keys.path, &restore_doc).await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    assert_eq!(report["ok"], true, "{report}");
    assert_eq!(report["reload_required"], false, "恢复组织不需要重载");
    assert_eq!(report["changes"][0]["op"], "org.upsert");
    assert_eq!(report["changes"][0]["before"]["enabled"], false);
    assert_eq!(report["changes"][0]["after"]["enabled"], true);

    // 不重载、立刻：同一密钥与团队继承密钥下一请求恢复 200；对照组织仍成功
    assert_allowed_reaches_upstream(&gw, &upstream, TARGET_KEY).await;
    assert_allowed_reaches_upstream(&gw, &upstream, TEAM_TARGET_KEY).await;
    assert_allowed_reaches_upstream(&gw, &upstream, CONTROL_KEY).await;

    // 已过期 / 已吊销 / 已封禁 / 归属其他停用组织的密钥仍按各自条件失败关闭
    for key in [EXPIRED_KEY, REVOKED_KEY, BLOCKED_KEY, OTHER_OFF_KEY] {
        assert_rejected_without_upstream(&gw, &upstream, key).await;
    }

    // 停用+恢复后整个身份库逐行回到停用前状态（成员/团队/项目/密钥零改写）
    assert_eq!(
        snapshot(&keys.path).await,
        before,
        "停用与恢复只切换组织启用位，不应删除或改写成员、团队、项目与密钥记录"
    );

    // 两次都不重载：同一网关子进程持续运行，未重启也未退出
    assert_eq!(gw.child.id(), process_id, "网关进程不得被重启");
    assert!(
        gw.child.try_wait().expect("try_wait").is_none(),
        "网关进程应仍在运行（两次操作都没有重载）"
    );

    // 两次变更各有审计行（分类 permission、结果 applied），且不含明文
    let audit = audit_rows(&registry.path).await;
    assert_eq!(audit.len(), 2, "{audit:?}");
    for change_id in ["c_org_disable_200", "c_org_restore_200"] {
        assert!(
            audit.iter().any(|row| row.contains(change_id)
                && row.contains("permission")
                && row.contains("applied")),
            "缺少 {change_id} 的 permission/applied 审计: {audit:?}"
        );
    }
    let audit_text = audit.join("\n");
    for key in ALL_KEYS {
        assert!(!audit_text.contains(key), "审计不得含密钥明文");
    }

    // 日志：失败原因按各自条件可见；不含任何密钥明文
    let log = common::read_log(&gw).await;
    for reason in [
        "organization_disabled",
        "key_expired",
        "key_disabled",
        "key_blocked",
    ] {
        assert!(log.contains(reason), "日志应记录失败原因 {reason}: {log}");
    }
    for key in ALL_KEYS {
        assert!(!log.contains(key), "网关日志不得含密钥明文");
    }
}
