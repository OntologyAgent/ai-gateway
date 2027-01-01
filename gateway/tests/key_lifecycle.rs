//! 虚拟密钥的签发、到期与吊销（key-lifecycle M4.1–M4.3）：真实二进制 + 真实网关 + 临时库。
//!
//! 覆盖：
//! - 签发：`admin apply --keys` 退出码 0，明文只在标准输出里出现一次；签出的密钥不重载就能用（200）；
//! - 到期：签一把带到期时间的密钥 → 200（数据面读得懂二进制写的规范写法，读不懂会按格式坏处理成 401）；
//!   把库里的到期时间改成过去 → 401、上游零请求、原因 `key_expired`；
//! - 吊销：同一份明文立刻 401、上游零请求、不重载；再吊销一次照常；
//! - 重放与补完：不重复签发、不给明文；补完把审计如实记成「已应用」；
//! - 老库：只有核心列的密钥库拒绝签发并指名缺的新归属列；缺到期列时 key.set_expiry 指名缺列；
//! - 明文零留存：二进制的标准输出（`secret` 字段之外）、标准错误、网关日志、审计表、两个库文件里都检索不到。
//!
//! 「恰好到点」这类边界由 WP01 的单测用显式的「现在」钉死；这里不靠休眠卡点。
mod common;

use std::path::{Path, PathBuf};
use std::process::Stdio;

use common::{
    build_registry_db, chat_client, gateway_bin, mock_upstream, spawn_gateway, TempDb, TestGateway,
};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::{Column, Row, SqlitePool};
use tokio::io::AsyncWriteExt;
use wiremock::{matchers::method, Mock, MockServer, ResponseTemplate};

// ─── 夹具 ────────────────────────────────────────────────────────────────────

/// 建库脚本建全的密钥表：核心五列 + 三个默认归属列 + 四个新列。
const CREATE_VIRTUAL_KEYS_FULL: &str = "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0, blocked INTEGER NOT NULL DEFAULT 0)";
/// 只有核心五列的老库。
const CREATE_VIRTUAL_KEYS_CORE: &str = "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL)";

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

/// 建身份库：组织 o1（租户 t1、内部、启用）、主体 u1（agent、挂在 o1 下、启用），没有密钥。
/// `full` 决定密钥表带不带可选列。
async fn build_keys_db(full: bool) -> TempDb {
    let path = std::env::temp_dir().join(format!(
        "aigateway-keylifecycle-{}.db",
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
        if full {
            CREATE_VIRTUAL_KEYS_FULL
        } else {
            CREATE_VIRTUAL_KEYS_CORE
        },
    ] {
        sqlx::query(sql).execute(&pool).await.expect("create table");
    }
    for seed in [
        "INSERT INTO organizations VALUES ('o1','t1','internal',1)",
        "INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u1','t1','internal',1,'active')",
        "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('u1','o1','org_member',1)",
        "INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm1','t1','o1',1)",
        "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm1','u1','admin',1)",
        "INSERT INTO projects (id, tenant_id, team_id, enabled) VALUES ('payment-gateway','t1','tm1',1)",
        "INSERT INTO projects (id, tenant_id, team_id, enabled) VALUES ('proj','t1','tm1',1)",
    ] {
        sqlx::query(seed).execute(&pool).await.expect("seed db");
    }
    pool.close().await;
    TempDb { path }
}

/// 带身份库起网关（单上游直通、没配管理令牌——想重载也调不了，「立即生效」只能是查库的结果）。
/// 假上游对任何 POST 都回 200。返回（假上游, 网关）。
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

/// 跑一遍 `admin apply`：登记库放审计，身份库放数据。
/// 返回（退出码, 标准输出里的报告, 标准输出原文, 标准错误）。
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

fn issue_doc(change_id: &str, extra: Value) -> Value {
    let mut op =
        json!({"op": "key.create", "user_id": "u1", "team_id": "tm1", "organization_id": "o1"});
    for (name, value) in extra.as_object().expect("object") {
        op[name] = value.clone();
    }
    json!({"change_id": change_id, "actor": "admin", "reason": "test", "ops": [op]})
}

/// 用这份明文打一次 `/v1/messages`。返回（状态码, 响应体）。
async fn post_with(gw: &TestGateway, key: &str) -> (u16, String) {
    let resp = chat_client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {key}"))
        .body("{}")
        .send()
        .await
        .expect("send");
    let status = resp.status().as_u16();
    (status, resp.text().await.expect("body"))
}

async fn exec_db(path: &Path, sql: &str) {
    let pool = open_db(path).await;
    sqlx::query(sqlx::AssertSqlSafe(sql))
        .execute(&pool)
        .await
        .expect("run sql");
    pool.close().await;
}

async fn exec_db_with(path: &Path, sql: &str, value: &str) {
    let pool = open_db(path).await;
    sqlx::query(sqlx::AssertSqlSafe(sql))
        .bind(value)
        .execute(&pool)
        .await
        .expect("run sql");
    pool.close().await;
}

async fn count(path: &Path, sql: &str) -> i64 {
    let pool = open_db(path).await;
    let n = sqlx::query_scalar::<_, i64>(sqlx::AssertSqlSafe(sql))
        .fetch_one(&pool)
        .await
        .expect("count");
    pool.close().await;
    n
}

/// 一把密钥在库里的样子（建全列的库）。
#[derive(Debug)]
struct KeyRecord {
    id: String,
    tenant_id: String,
    subject_id: String,
    key_hash: String,
    enabled: bool,
    expires_at: Option<String>,
    key_prefix: Option<String>,
    created_at: Option<String>,
    note: Option<String>,
    default_project_id: Option<String>,
}

async fn key_records(keys: &Path) -> Vec<KeyRecord> {
    let pool = open_db(keys).await;
    let rows = sqlx::query(
        "SELECT id, tenant_id, COALESCE(user_id, team_id, agent_id, '') AS subject_id, key_hash, enabled, expires_at, key_prefix, created_at, note, default_project_id FROM virtual_keys ORDER BY id",
    )
    .fetch_all(&pool)
    .await
    .expect("read keys");
    pool.close().await;
    rows.into_iter()
        .map(|row| KeyRecord {
            id: row.get("id"),
            tenant_id: row.get("tenant_id"),
            subject_id: row.get("subject_id"),
            key_hash: row.get("key_hash"),
            enabled: row.get::<i64, _>("enabled") != 0,
            expires_at: row.get("expires_at"),
            key_prefix: row.get("key_prefix"),
            created_at: row.get("created_at"),
            note: row.get("note"),
            default_project_id: row.get("default_project_id"),
        })
        .collect()
}

/// 审计表逐行逐列拼成一段文本（含空值的位置标记），用来做字符串检索。
async fn audit_dump(registry: &Path) -> String {
    let pool = open_db(registry).await;
    let rows = sqlx::query("SELECT * FROM admin_changes ORDER BY ts, change_id")
        .fetch_all(&pool)
        .await
        .expect("read audit");
    pool.close().await;
    let mut out = String::new();
    for row in rows {
        for (index, column) in row.columns().iter().enumerate() {
            out.push_str(&format!(
                "{}={}；",
                column.name(),
                row.try_get::<Option<String>, _>(index)
                    .ok()
                    .flatten()
                    .unwrap_or_else(|| "<null>".into())
            ));
        }
        out.push('\n');
    }
    out
}

async fn audit_results(registry: &Path) -> Vec<String> {
    let pool = open_db(registry).await;
    let rows = sqlx::query("SELECT result FROM admin_changes ORDER BY ts, change_id")
        .fetch_all(&pool)
        .await
        .expect("read audit");
    pool.close().await;
    rows.iter()
        .map(|row| row.get::<String, _>("result"))
        .collect()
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

// ─── 用例 ────────────────────────────────────────────────────────────────────

/// 签发：预览没有明文；应用退出码 0，明文只在标准输出里出现一次；库里只有哈希；
/// 不重载，用这份明文的下一个请求就是 200。
#[tokio::test]
async fn an_issued_key_authenticates_without_reload_and_shows_its_plaintext_once() {
    let keys = build_keys_db(true).await;
    let registry = build_registry_db(&[]).await;
    let (_upstream, gw) = spawn_with_keys(&keys).await;
    let doc = issue_doc(
        "c_issue_1",
        json!({"project_id": "payment-gateway", "note": "支付服务"}),
    );

    // 预览：通过、不要求重载、没有明文；签发时才有的字段留空
    let (code, report, stdout, _) = run_apply(&registry.path, &keys.path, &doc, true).await;
    assert_eq!(code, 0, "{report}");
    assert!(!stdout.contains("secret"), "预览的输出里没有 secret 字段");
    assert_eq!(report["reload_required"], false, "身份库的改动不用重载");
    assert!(report.get("notes").is_none());
    let planned = &report["changes"][0];
    assert_eq!(planned["op"], "key.create");
    assert!(planned["before"].is_null());
    assert!(planned.get("secret").is_none(), "预览不生成明文");
    assert!(planned["after"].get("key_hash").is_none(), "差异里没有哈希");
    assert!(
        planned["after"].get("key_prefix").is_none()
            && planned["after"].get("created_at").is_none(),
        "签发时才有的字段在预览里留空"
    );
    assert_eq!(
        count(&keys.path, "SELECT count(*) FROM virtual_keys").await,
        0
    );
    assert_eq!(
        count(
            &registry.path,
            "SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name = 'admin_changes'"
        )
        .await,
        0,
        "预览不记审计，连审计表都不建"
    );

    // 应用：退出码 0，明文到手
    let (code, report, stdout, stderr) = run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    assert_eq!(report["ok"], true);
    assert_eq!(report["mode"], "apply");
    assert_eq!(report["replayed"], false);
    assert_eq!(report["reload_required"], false);
    assert!(report.get("notes").is_none());
    let secret = report["changes"][0]["secret"]
        .as_str()
        .expect("签发成功的报告带 secret")
        .to_string();
    let secret_field = format!(
        "\"secret\":{}",
        serde_json::to_string(&secret).expect("serialize")
    );
    assert_eq!(
        stdout.matches(secret_field.as_str()).count(),
        1,
        "明文只在一条改动的 secret 字段里"
    );
    assert_eq!(
        stdout.matches(&secret).count(),
        1,
        "标准输出里明文只出现一次"
    );
    assert!(
        secret.starts_with("agw-t1-") && secret.len() == "agw-t1-".len() + 64,
        "明文形状"
    );
    let id = report["changes"][0]["id"].as_str().expect("id").to_string();
    assert!(
        id.starts_with("vk_") && id.len() == 15,
        "编号由变更号推出来"
    );

    // 落库：只有哈希，前缀、创建时间、默认项目、备注如数；差异与哈希对得上
    let records = key_records(&keys.path).await;
    assert_eq!(records.len(), 1);
    let row = &records[0];
    assert_eq!(row.id, id);
    assert_eq!(row.tenant_id, "t1", "租户取自主体");
    assert_eq!(row.subject_id, "u1");
    assert!(row.enabled);
    assert_eq!(row.key_hash, sha256_hex(&secret), "库里的哈希对得上明文");
    assert_eq!(
        row.key_prefix.as_deref(),
        Some(&secret[.."agw-t1-".len() + 8])
    );
    assert!(
        row.created_at
            .as_deref()
            .is_some_and(|text| text.len() == 20 && text.ends_with('Z')),
        "创建时间是规范写法（到秒、以 Z 结尾）"
    );
    assert_eq!(row.note.as_deref(), Some("支付服务"));
    assert_eq!(row.default_project_id.as_deref(), Some("payment-gateway"));
    let after = &report["changes"][0]["after"];
    assert!(after.get("key_hash").is_none(), "报告里没有哈希");
    assert_eq!(after["key_prefix"], row.key_prefix.as_deref().unwrap());
    assert_eq!(after["tenant_id"], "t1");
    assert_eq!(after["enabled"], true);

    // 审计：分类 key、已应用；没有明文也没有哈希
    let audit = audit_dump(&registry.path).await;
    assert!(
        audit.contains("category=key；") && audit.contains("result=applied；"),
        "{audit}"
    );
    assert!(audit.contains("key.create"), "审计里记着这次签发: {audit}");
    assert!(
        !audit.contains(&secret) && !audit.contains(&row.key_hash),
        "审计里不得有明文或哈希"
    );

    // 不重载，立刻可用
    let (status, _) = post_with(&gw, &secret).await;
    assert_eq!(status, 200, "签出的密钥不重载就能用");
}

/// 到期：签一把 `+08:00` 写法的到期时间 → 库里是同一时刻的协调世界时，数据面读得懂（200）；
/// 把库里的到期时间改成过去 → 401、上游零请求、原因 `key_expired`。不靠休眠卡边界。
#[tokio::test]
async fn an_issued_key_with_an_expiry_works_until_the_stored_time_has_passed() {
    let keys = build_keys_db(true).await;
    let registry = build_registry_db(&[]).await;
    let (upstream, gw) = spawn_with_keys(&keys).await;
    let doc = issue_doc(
        "c_issue_expiry",
        json!({"expires_at": "2999-12-31T23:59:59+08:00"}),
    );

    let (code, report, _, stderr) = run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    let secret = report["changes"][0]["secret"]
        .as_str()
        .expect("secret")
        .to_string();
    let id = report["changes"][0]["id"].as_str().expect("id").to_string();
    let records = key_records(&keys.path).await;
    assert_eq!(
        records[0].expires_at.as_deref(),
        Some("2999-12-31T15:59:59Z"),
        "存成协调世界时的规范写法"
    );
    assert_eq!(
        report["changes"][0]["after"]["expires_at"],
        "2999-12-31T15:59:59Z"
    );

    // 数据面读得懂二进制写的规范写法：没到点，照常到达上游
    let (status, _) = post_with(&gw, &secret).await;
    assert_eq!(status, 200, "读不懂到期值会按格式坏处理成 401");
    assert_eq!(
        upstream.received_requests().await.expect("recorded").len(),
        1
    );

    // 手工把到期时间改成过去：下一个请求就按新值判，不缓存、不用重启
    exec_db_with(
        &keys.path,
        "UPDATE virtual_keys SET expires_at = '2000-01-01T00:00:00Z' WHERE id = ?1",
        &id,
    )
    .await;
    upstream.reset().await;
    let (status, body) = post_with(&gw, &secret).await;
    assert_eq!(status, 401);
    assert!(!body.contains(&secret), "401 响应体不得回显明文");
    assert_eq!(
        upstream.received_requests().await.expect("recorded").len(),
        0,
        "上游零请求"
    );
    let log = common::read_log(&gw).await;
    assert!(log.contains("key_expired"), "日志原因应是 key_expired");
    assert!(!log.contains(&secret), "网关日志里不得出现明文");
}

/// 吊销：同一份明文立刻 401、上游零请求、不重载；再吊销一次退出码 0；差异里只有启用标志变了。
#[tokio::test]
async fn revoking_a_key_fails_closed_immediately_without_reload() {
    let keys = build_keys_db(true).await;
    let registry = build_registry_db(&[]).await;
    let (upstream, gw) = spawn_with_keys(&keys).await;
    let (code, report, _, _) = run_apply(
        &registry.path,
        &keys.path,
        &issue_doc("c_revoke_issue", json!({})),
        false,
    )
    .await;
    assert_eq!(code, 0, "{report}");
    let secret = report["changes"][0]["secret"]
        .as_str()
        .expect("secret")
        .to_string();
    let id = report["changes"][0]["id"].as_str().expect("id").to_string();
    assert_eq!(post_with(&gw, &secret).await.0, 200, "阳性对照：吊销前能用");

    let doc = json!({"change_id": "c_revoke_1", "actor": "admin", "reason": "test",
        "ops": [{"op": "key.revoke", "id": id}]});
    let (code, report, stdout, stderr) = run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    assert_eq!(report["reload_required"], false, "吊销不用重载");
    assert!(!stdout.contains(&secret), "吊销的报告里没有明文");
    let change = &report["changes"][0];
    assert_eq!(change["op"], "key.revoke");
    assert_eq!(change["before"]["enabled"], true);
    assert_eq!(change["after"]["enabled"], false);
    assert!(change["after"].get("key_hash").is_none());
    let records = key_records(&keys.path).await;
    assert!(!records[0].enabled, "吊销 = 启用标志置零，行还在");
    assert_eq!(records[0].key_hash, sha256_hex(&secret));

    // 立刻失败关闭
    upstream.reset().await;
    let (status, _) = post_with(&gw, &secret).await;
    assert_eq!(status, 401);
    assert_eq!(
        upstream.received_requests().await.expect("recorded").len(),
        0,
        "上游零请求"
    );

    // 已吊销再吊销：允许，不产生数据变化，照常记审计
    let again = json!({"change_id": "c_revoke_2", "actor": "admin", "reason": "test",
        "ops": [{"op": "key.revoke", "id": id}]});
    let (code, report, _, stderr) = run_apply(&registry.path, &keys.path, &again, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    assert_eq!(report["changes"][0]["before"]["enabled"], false);
    assert_eq!(report["changes"][0]["after"]["enabled"], false);
    assert_eq!(
        key_records(&keys.path).await.len(),
        1,
        "吊销不新增、不删除行"
    );
    let audit = audit_dump(&registry.path).await;
    assert!(audit.contains("key.revoke"), "{audit}");
    // 两条吊销各记一行；每行里操作名出现两次（操作清单一次、差异一次）
    assert_eq!(audit.matches("key.revoke").count(), 4, "{audit}");
    assert!(
        !audit.contains(&secret) && !audit.contains(&sha256_hex(&secret)),
        "审计里不得有明文或哈希"
    );
    assert_eq!(
        audit_results(&registry.path).await,
        vec!["applied", "applied", "applied"]
    );
}

/// 重放：同一份文档再提交一次 → replayed、退出码 0、没有明文、库里只有一把；
/// 同变更号换了内容 → 退出码 3，数据与审计都不动。
#[tokio::test]
async fn replaying_an_issuance_neither_reissues_nor_returns_the_plaintext() {
    let keys = build_keys_db(true).await;
    let registry = build_registry_db(&[]).await;
    let doc = issue_doc("c_replay", json!({"note": "只签一次"}));

    let (code, report, _, _) = run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 0, "{report}");
    let secret = report["changes"][0]["secret"]
        .as_str()
        .expect("secret")
        .to_string();

    let (code, report, stdout, stderr) = run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    assert_eq!(report["replayed"], true);
    assert_eq!(report["mode"], "replay");
    assert_eq!(report["ok"], true);
    assert!(!stdout.contains(&secret), "重放不给明文");
    assert!(!stdout.contains("secret"), "重放的报告里没有 secret 字段");
    let notes = report["notes"].as_array().expect("重放带一句提示");
    assert!(
        notes.iter().any(|note| note
            .as_str()
            .unwrap_or_default()
            .contains("明文只在第一次应用时给过")),
        "{notes:?}"
    );
    assert_eq!(
        count(&keys.path, "SELECT count(*) FROM virtual_keys").await,
        1,
        "重放不重复签发"
    );
    assert_eq!(
        audit_results(&registry.path).await,
        vec!["applied"],
        "重放不新增审计行"
    );

    // 同变更号、内容不同：冲突
    let other = issue_doc("c_replay", json!({"note": "换了个备注"}));
    let (code, report, stdout, _) = run_apply(&registry.path, &keys.path, &other, false).await;
    assert_eq!(code, 3, "{report}");
    assert!(!stdout.contains(&secret));
    assert_eq!(
        count(&keys.path, "SELECT count(*) FROM virtual_keys").await,
        1
    );
    assert_eq!(audit_results(&registry.path).await, vec!["applied"]);
}

/// 补完：审计行停在「未完成」而数据其实落了 → 重放把审计补成「已应用」，不给明文，库里只有一把，
/// 那把密钥照常能用。
#[tokio::test]
async fn completing_an_interrupted_issuance_marks_the_audit_applied() {
    let keys = build_keys_db(true).await;
    let registry = build_registry_db(&[]).await;
    let (_upstream, gw) = spawn_with_keys(&keys).await;
    let doc = issue_doc("c_complete", json!({}));

    let (code, report, _, _) = run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 0, "{report}");
    let secret = report["changes"][0]["secret"]
        .as_str()
        .expect("secret")
        .to_string();

    // 手工造出「数据落了、审计停在未完成」的现场
    exec_db(
        &registry.path,
        "UPDATE admin_changes SET result = 'pending' WHERE change_id = 'c_complete'",
    )
    .await;

    let (code, report, stdout, stderr) = run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    assert_eq!(report["ok"], true);
    assert_eq!(report["replayed"], false);
    assert_eq!(report["mode"], "apply");
    assert!(!stdout.contains(&secret), "补完不给明文");
    assert!(!stdout.contains("secret"), "补完的报告里没有 secret 字段");
    assert!(report["notes"].is_array(), "补完带一句提示");
    assert_eq!(
        audit_results(&registry.path).await,
        vec!["applied"],
        "审计如实记成已应用"
    );
    assert_eq!(
        count(&keys.path, "SELECT count(*) FROM virtual_keys").await,
        1,
        "补完不新增行"
    );
    assert_eq!(post_with(&gw, &secret).await.0, 200, "库里还是原来那一把");
}

/// 老库：只有核心列（缺新归属列）的密钥库不再允许签发；预览与应用都拒绝并指名缺列。
#[tokio::test]
async fn a_legacy_keys_store_rejects_issuance_and_names_the_missing_columns() {
    let keys = build_keys_db(false).await;
    let registry = build_registry_db(&[]).await;

    let doc = issue_doc("c_legacy_issue", json!({}));
    for plan_only in [true, false] {
        let (code, report, _, _) = run_apply(&registry.path, &keys.path, &doc, plan_only).await;
        assert_eq!(code, 4, "plan_only = {plan_only}: {report}");
        assert_eq!(report["write_blocked"], "schema_mismatch", "{report}");
        assert!(
            errors_of(&report).contains("virtual_keys.user_id"),
            "要指名缺的列：{}",
            errors_of(&report)
        );
    }
    assert_eq!(
        count(&keys.path, "SELECT count(*) FROM virtual_keys").await,
        0,
        "被拒绝的签发不落库"
    );
}

/// 明文零留存：走完签发 → 请求 → 吊销 → 重放，对二进制的标准输出（`secret` 字段之外）、标准错误、
/// 网关日志、审计表、两个库文件（含 WAL 伴随文件）逐项做字符串检索。
#[tokio::test]
async fn the_plaintext_leaves_no_trace_outside_the_secret_field() {
    let keys = build_keys_db(true).await;
    let registry = build_registry_db(&[]).await;
    let (_upstream, gw) = spawn_with_keys(&keys).await;
    let doc = issue_doc("c_zero_retention", json!({"note": "零留存"}));

    let (code, report, issue_stdout, issue_stderr) =
        run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 0, "{report}");
    let secret = report["changes"][0]["secret"]
        .as_str()
        .expect("secret")
        .to_string();
    let id = report["changes"][0]["id"].as_str().expect("id").to_string();
    let hash = sha256_hex(&secret);
    assert_eq!(post_with(&gw, &secret).await.0, 200);

    let revoke = json!({"change_id": "c_zero_revoke", "actor": "admin", "reason": "test",
        "ops": [{"op": "key.revoke", "id": id}]});
    let (code, _, revoke_stdout, revoke_stderr) =
        run_apply(&registry.path, &keys.path, &revoke, false).await;
    assert_eq!(code, 0);
    let (code, _, replay_stdout, replay_stderr) =
        run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 0);
    let (_, _, plan_stdout, plan_stderr) = run_apply(&registry.path, &keys.path, &doc, true).await;

    // 1. 标准输出：明文只在那一次应用的 secret 字段里，出现一次
    let secret_field = format!(
        "\"secret\":{}",
        serde_json::to_string(&secret).expect("serialize")
    );
    assert_eq!(
        issue_stdout.matches(secret_field.as_str()).count(),
        1,
        "明文只在一条改动的 secret 字段里"
    );
    assert!(
        !issue_stdout
            .replace(secret_field.as_str(), "")
            .contains(&secret),
        "标准输出里除 secret 字段外不得出现明文"
    );
    assert!(
        !revoke_stdout.contains(&secret)
            && !replay_stdout.contains(&secret)
            && !plan_stdout.contains(&secret)
    );
    // 2. 标准错误
    assert!(!issue_stderr.contains(&secret), "标准错误里不得出现明文");
    assert!(
        !revoke_stderr.contains(&secret)
            && !replay_stderr.contains(&secret)
            && !plan_stderr.contains(&secret)
    );
    // 3. 网关日志
    let log = common::read_log(&gw).await;
    assert!(!log.contains(&secret), "网关日志里不得出现明文");
    // 4. 审计表
    let audit = audit_dump(&registry.path).await;
    assert!(!audit.contains(&secret), "审计表里不得出现明文");
    assert!(!audit.contains(&hash), "审计表里不得出现哈希");
    // 5. 两个库文件的原始字节：身份库里只该有哈希
    for file in [&keys.path, &registry.path] {
        for suffix in ["", "-wal", "-shm"] {
            let path: PathBuf = format!("{}{suffix}", file.display()).into();
            if !path.exists() {
                continue;
            }
            let bytes = std::fs::read(&path).expect("read db file");
            let needle = secret.as_bytes();
            let found = bytes.windows(needle.len()).any(|window| window == needle);
            assert!(!found, "库文件里不得出现明文：{}", path.display());
        }
    }
    // 阳性对照：审计里确实记着这次签发——上面「检索不到」不是因为审计是空的
    assert!(audit.contains("key.create"), "{audit}");
}

/// `key.set_expiry`：改一把已有密钥的到期时间；预览不写库、apply 后立即生效、不需重载，
/// 审计记 key 类；不存在/非法时间/过去时间被拒；缺到期列的老库指名缺列。
#[tokio::test]
async fn setting_expiry_on_an_existing_key_works_without_reload_and_is_validated() {
    let keys = build_keys_db(true).await;
    let registry = build_registry_db(&[]).await;
    let (upstream, gw) = spawn_with_keys(&keys).await;
    let (code, report, _, stderr) = run_apply(
        &registry.path,
        &keys.path,
        &issue_doc("c_set_expiry_issue", json!({})),
        false,
    )
    .await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    let secret = report["changes"][0]["secret"]
        .as_str()
        .expect("secret")
        .to_string();
    let id = report["changes"][0]["id"].as_str().expect("id").to_string();
    assert_eq!(
        post_with(&gw, &secret).await.0,
        200,
        "阳性对照：改到期前能用"
    );

    let doc = json!({
        "change_id": "c_set_expiry_1",
        "actor": "admin",
        "reason": "轮换宽限",
        "ops": [{"op": "key.set_expiry", "id": id, "expires_at": "2999-12-31T23:59:59+08:00"}],
    });
    // 预览：回差异，不写库
    let (code, plan_report, _, stderr) = run_apply(&registry.path, &keys.path, &doc, true).await;
    assert_eq!(code, 0, "stderr: {stderr}; {plan_report}");
    assert_eq!(plan_report["reload_required"], false, "改到期不用重载");
    let change = &plan_report["changes"][0];
    assert_eq!(change["op"], "key.set_expiry");
    assert_eq!(change["id"], id);
    assert_eq!(change["before"]["enabled"], true);
    assert!(
        change["before"].get("expires_at").is_none(),
        "改前没有到期时间"
    );
    assert_eq!(change["after"]["expires_at"], "2999-12-31T15:59:59Z");
    assert!(change["after"].get("key_hash").is_none());
    assert!(
        key_records(&keys.path).await[0].expires_at.is_none(),
        "预览不写库"
    );

    // 首次应用：写库、审计记 key 类
    let (code, report, stdout, stderr) = run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    assert_eq!(report["reload_required"], false);
    assert!(!stdout.contains(&secret), "改到期的报告里没有明文");
    let records = key_records(&keys.path).await;
    assert_eq!(records.len(), 1);
    assert_eq!(
        records[0].expires_at.as_deref(),
        Some("2999-12-31T15:59:59Z")
    );
    let audit = audit_dump(&registry.path).await;
    assert!(audit.contains("key.set_expiry"), "{audit}");
    // 生效：数据面每请求查库，没到点仍通
    assert_eq!(post_with(&gw, &secret).await.0, 200);
    // 把到期改到过去（同一个存储列），网关不需要重载就 401 —— 与既有到期测试同一口径
    exec_db_with(
        &keys.path,
        "UPDATE virtual_keys SET expires_at = '2000-01-01T00:00:00Z' WHERE id = ?1",
        &id,
    )
    .await;
    upstream.reset().await;
    let (status, body) = post_with(&gw, &secret).await;
    assert_eq!(status, 401);
    assert_eq!(
        upstream.received_requests().await.expect("recorded").len(),
        0
    );
    assert!(!body.contains(&secret));
    assert!(common::read_log(&gw).await.contains("key_expired"));

    // 幂等重放：不重复写、不报错
    let (code, replay, _, _) = run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 0, "{replay}");
    assert_eq!(replay["replayed"], true);

    // 被拒的三种：非法时间 / 过去时间 / 密钥不存在
    let bad_docs = [
        (
            "c_set_expiry_bad_format",
            json!({"expires_at": "2999-13-40T00:00:00Z"}),
            "到期时间不合法",
        ),
        (
            "c_set_expiry_past",
            json!({"expires_at": "2000-01-01T00:00:00Z"}),
            "到期时间已经过去",
        ),
        (
            "c_set_expiry_missing",
            json!({"id": "vk_missing", "expires_at": "2999-01-01T00:00:00Z"}),
            "密钥不存在",
        ),
    ];
    for (change_id, extra, expected) in bad_docs {
        let mut op = json!({"op": "key.set_expiry", "id": id});
        for (key, value) in extra.as_object().expect("object") {
            op[key] = value.clone();
        }
        let bad = json!({"change_id": change_id, "actor": "admin", "reason": "test", "ops": [op]});
        for plan_only in [true, false] {
            let (code, report, _, _) = run_apply(&registry.path, &keys.path, &bad, plan_only).await;
            assert_eq!(code, 2, "plan_only={plan_only} {expected}: {report}");
            assert!(
                errors_of(&report).contains(expected),
                "应报「{expected}」：{}",
                errors_of(&report)
            );
        }
    }
    assert_eq!(key_records(&keys.path).await.len(), 1, "被拒绝的改动不落库");

    // 清掉到期时间（expires_at: null）：永不过期，密钥恢复可用
    let clear = json!({
        "change_id": "c_set_expiry_clear",
        "actor": "admin",
        "reason": "解除到期",
        "ops": [{"op": "key.set_expiry", "id": id, "expires_at": null}],
    });
    let (code, report, stdout, stderr) = run_apply(&registry.path, &keys.path, &clear, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    assert!(!stdout.contains(&secret));
    assert!(
        report["changes"][0]["after"].get("expires_at").is_none(),
        "清掉后改后不再带到期时间"
    );
    assert!(key_records(&keys.path).await[0].expires_at.is_none());
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({"ok": true})))
        .mount(&upstream)
        .await;
    assert_eq!(post_with(&gw, &secret).await.0, 200, "清掉到期后恢复可用");
}

/// 老库（没有 `expires_at` 列）用 `key.set_expiry`：被拒并指名缺的列。
#[tokio::test]
async fn setting_expiry_on_a_legacy_store_names_the_missing_column() {
    let keys = build_keys_db(true).await;
    let registry = build_registry_db(&[]).await;
    let pool = open_db(&keys.path).await;
    sqlx::query("ALTER TABLE virtual_keys DROP COLUMN expires_at")
        .execute(&pool)
        .await
        .expect("drop expires_at");
    sqlx::query(
        "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id) VALUES ('vk_legacy','t1','hash',1,'u1','o1')",
    )
    .execute(&pool)
    .await
    .expect("seed legacy key");
    pool.close().await;
    let doc = json!({
        "change_id": "c_legacy_set_expiry",
        "actor": "admin",
        "reason": "test",
        "ops": [{"op": "key.set_expiry", "id": "vk_legacy", "expires_at": "2999-01-01T00:00:00Z"}],
    });
    for plan_only in [true, false] {
        let (code, report, _, _) = run_apply(&registry.path, &keys.path, &doc, plan_only).await;
        assert_eq!(code, 2, "plan_only={plan_only}: {report}");
        assert!(
            errors_of(&report).contains("virtual_keys.expires_at"),
            "要指名缺的列：{}",
            errors_of(&report)
        );
    }
}

/// 轮换组合：一份变更文档里 `key.create` 新签一把 + `key.set_expiry` 给旧 key 设宽限截止；
/// 新 key 明文只在首次成功出现一次、立刻可用；旧 key 宽限期内仍可用；同文档重放不给明文也不重复改到期。
#[tokio::test]
async fn rotating_composes_key_create_and_set_expiry_and_replay_hides_plaintext() {
    let keys = build_keys_db(true).await;
    let registry = build_registry_db(&[]).await;
    let (_upstream, gw) = spawn_with_keys(&keys).await;
    let (code, issued, _, stderr) = run_apply(
        &registry.path,
        &keys.path,
        &issue_doc("c_rotate_old", json!({"project_id": "proj", "note": "old"})),
        false,
    )
    .await;
    assert_eq!(code, 0, "stderr: {stderr}; {issued}");
    let old_secret = issued["changes"][0]["secret"]
        .as_str()
        .expect("old secret")
        .to_string();
    let old_id = issued["changes"][0]["id"]
        .as_str()
        .expect("old id")
        .to_string();
    assert_eq!(
        post_with(&gw, &old_secret).await.0,
        200,
        "阳性对照：旧 key 可用"
    );

    let doc = json!({
        "change_id": "c_rotate_1",
        "actor": "admin",
        "reason": "轮换",
        "ops": [
            {"op": "key.create", "user_id": "u1", "team_id": "tm1", "organization_id": "o1", "project_id": "proj", "note": "轮换自 ".to_string() + &old_id},
            {"op": "key.set_expiry", "id": old_id, "expires_at": "2999-12-31T23:59:59+08:00"},
        ],
    });
    // 预览：两条改动、无明文、不写库
    let (code, plan_report, _, stderr) = run_apply(&registry.path, &keys.path, &doc, true).await;
    assert_eq!(code, 0, "stderr: {stderr}; {plan_report}");
    assert_eq!(plan_report["changes"].as_array().expect("changes").len(), 2);
    assert_eq!(plan_report["reload_required"], false, "身份库改动不用重载");
    assert!(
        plan_report["changes"][0].get("secret").is_none(),
        "预览不给明文"
    );
    assert_eq!(plan_report["changes"][1]["op"], "key.set_expiry");
    assert_eq!(key_records(&keys.path).await.len(), 1, "预览不写库");

    // 首次应用：新 key 明文出现一次，两条改动落库
    let (code, report, stdout, stderr) = run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    let changes = report["changes"].as_array().expect("changes");
    assert_eq!(changes.len(), 2);
    assert_eq!(changes[0]["op"], "key.create");
    assert_eq!(changes[1]["op"], "key.set_expiry");
    let new_secret = changes[0]["secret"]
        .as_str()
        .expect("new secret")
        .to_string();
    let new_id = changes[0]["id"].as_str().expect("new id").to_string();
    assert_ne!(new_id, old_id);
    assert!(!stdout.contains(&old_secret), "旧明文不得出现");
    assert_eq!(
        stdout.matches(&new_secret).count(),
        1,
        "新明文只在报告里出现一次"
    );
    let records = key_records(&keys.path).await;
    assert_eq!(records.len(), 2);
    let old_row = records
        .iter()
        .find(|row| row.id == old_id)
        .expect("old row");
    assert_eq!(
        old_row.expires_at.as_deref(),
        Some("2999-12-31T15:59:59Z"),
        "旧 key 设到宽限截止"
    );
    let new_row = records
        .iter()
        .find(|row| row.id == new_id)
        .expect("new row");
    assert_eq!(new_row.subject_id, "u1");
    assert_eq!(new_row.default_project_id.as_deref(), Some("proj"));
    assert_eq!(
        new_row.note.as_deref(),
        Some(format!("轮换自 {old_id}").as_str())
    );
    // 新 key 立刻可用；旧 key 宽限期内仍可用
    assert_eq!(post_with(&gw, &new_secret).await.0, 200, "新 key 立刻可用");
    assert_eq!(
        post_with(&gw, &old_secret).await.0,
        200,
        "旧 key 宽限期内仍可用"
    );

    // 重放：不给明文、不重复签发、不重复改到期
    let (code, replay, replay_stdout, stderr) =
        run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; {replay}");
    assert_eq!(replay["replayed"], true);
    assert!(!replay_stdout.contains(&new_secret), "重放不得再给明文");
    assert!(!replay_stdout.contains(&old_secret), "重放不得给任一明文");
    let notes = replay["notes"].as_array().expect("notes");
    assert!(
        notes
            .iter()
            .any(|note| note.as_str().is_some_and(|text| text.contains("明文"))),
        "重放要说明不再返回明文：{replay}"
    );
    assert_eq!(key_records(&keys.path).await.len(), 2, "重放不重复签发");
    let after_replay = key_records(&keys.path).await;
    let old_row = after_replay
        .iter()
        .find(|row| row.id == old_id)
        .expect("old row");
    assert_eq!(old_row.expires_at.as_deref(), Some("2999-12-31T15:59:59Z"));
}

/// 封禁 / 解封 / 删除：block 后立即 401（key_blocked）、unblock 恢复、delete 物理删行但审计保留改前快照。
#[tokio::test]
async fn block_unblock_and_delete_key_lifecycle() {
    let keys = build_keys_db(true).await;
    let registry = build_registry_db(&[]).await;
    let (upstream, gw) = spawn_with_keys(&keys).await;
    let (code, report, _, stderr) = run_apply(
        &registry.path,
        &keys.path,
        &issue_doc("c_block_issue", json!({})),
        false,
    )
    .await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    let secret = report["changes"][0]["secret"].as_str().unwrap().to_string();
    let id = report["changes"][0]["id"].as_str().unwrap().to_string();
    assert_eq!(post_with(&gw, &secret).await.0, 200);

    let block = json!({
        "change_id": "c_block_1", "actor": "admin", "reason": "test",
        "ops": [{"op": "key.block", "id": id}],
    });
    let (code, report, _, stderr) = run_apply(&registry.path, &keys.path, &block, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    assert_eq!(report["changes"][0]["after"]["blocked"], true);
    upstream.reset().await;
    let (status, body) = post_with(&gw, &secret).await;
    assert_eq!(status, 401);
    assert!(!body.contains(&secret));
    assert!(common::read_log(&gw).await.contains("key_blocked"));

    let unblock = json!({
        "change_id": "c_unblock_1", "actor": "admin", "reason": "test",
        "ops": [{"op": "key.unblock", "id": id}],
    });
    let (code, report, _, stderr) = run_apply(&registry.path, &keys.path, &unblock, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    assert_eq!(report["changes"][0]["after"]["blocked"], false);
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({"ok": true})))
        .mount(&upstream)
        .await;
    assert_eq!(post_with(&gw, &secret).await.0, 200);

    let delete = json!({
        "change_id": "c_delete_1", "actor": "admin", "reason": "test",
        "ops": [{"op": "key.delete", "id": id}],
    });
    let (code, report, _, stderr) = run_apply(&registry.path, &keys.path, &delete, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    assert!(report["changes"][0].get("after").is_none() || report["changes"][0]["after"].is_null());
    assert!(report["changes"][0]["before"]["id"] == id.as_str());
    assert!(key_records(&keys.path).await.is_empty());
    assert_eq!(post_with(&gw, &secret).await.0, 401);
    let audit = audit_dump(&registry.path).await;
    assert!(
        audit.contains("key.delete") && audit.contains(&id),
        "{audit}"
    );
}

/// 议题 #249 AC-2：有未完成的签发记录但密钥尚未生成 → 重试按首次签发写入一次、只给一次明文；
/// 完成后再重试按重放处理，不给明文、不新增密钥与审计行。
#[tokio::test]
async fn pending_without_a_key_retry_issues_once_then_replays_without_plaintext() {
    let keys = build_keys_db(true).await;
    let registry = build_registry_db(&[]).await;
    let doc = issue_doc("c_pending_nokey_249", json!({"id": "vk_pending_nokey_249"}));

    // 造一个「有未完成的签发记录、密钥尚未生成」的中断现场：
    // 先让签发因主体停用被拒（同一份文档、同一内容哈希），把那条审计改成未完成，再恢复主体重试。
    exec_db(
        &keys.path,
        "UPDATE users SET enabled = 0, status = 'disabled' WHERE id = 'u1'",
    )
    .await;
    let (code, report, _, _) = run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 2, "{report}");
    assert_eq!(audit_results(&registry.path).await, vec!["rejected"]);
    assert_eq!(
        count(&keys.path, "SELECT count(*) FROM virtual_keys").await,
        0
    );
    exec_db(
        &registry.path,
        "UPDATE admin_changes SET result = 'pending' WHERE change_id = 'c_pending_nokey_249'",
    )
    .await;
    exec_db(
        &keys.path,
        "UPDATE users SET enabled = 1, status = 'active' WHERE id = 'u1'",
    )
    .await;

    // 首次重试（未生成密钥）：按首次签发写入一次、只给一次明文
    let (code, report, stdout, stderr) = run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    assert_eq!(report["ok"], true);
    assert_eq!(report["replayed"], false);
    assert_eq!(report["mode"], "apply");
    let secret = report["changes"][0]["secret"]
        .as_str()
        .expect("首次签发要给一次明文")
        .to_string();
    assert!(!secret.is_empty());
    assert_eq!(
        stdout.matches("\"secret\"").count(),
        1,
        "明文只在一条改动的 secret 字段里出现一次"
    );
    assert_eq!(
        stdout.matches(&secret).count(),
        1,
        "整份输出里明文恰好出现一次"
    );
    assert_eq!(
        count(&keys.path, "SELECT count(*) FROM virtual_keys").await,
        1,
        "只签发一把"
    );
    assert_eq!(
        audit_results(&registry.path).await,
        vec!["applied"],
        "审计补成已应用且不新增行"
    );
    assert_eq!(
        count(&registry.path, "SELECT count(*) FROM admin_changes").await,
        1
    );
    let records = key_records(&keys.path).await;
    assert_eq!(records.len(), 1);
    assert_eq!(records[0].id, "vk_pending_nokey_249");
    assert_eq!(records[0].key_hash, sha256_hex(&secret), "库里只存哈希");

    // 完成后再重试：按重放处理，不给明文、不新增密钥与审计
    let (code, report, stdout, stderr) = run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; {report}");
    assert_eq!(report["ok"], true);
    assert_eq!(report["replayed"], true);
    assert_eq!(report["mode"], "replay");
    assert!(!report["notes"].is_null(), "重放带可识别提示");
    assert!(!stdout.contains(&secret), "重放不给明文");
    assert!(
        !report.to_string().contains("secret"),
        "重放报告里没有 secret 字段"
    );
    assert_eq!(
        count(&keys.path, "SELECT count(*) FROM virtual_keys").await,
        1,
        "重放不再签发"
    );
    assert_eq!(audit_results(&registry.path).await, vec!["applied"]);
    assert_eq!(
        count(&registry.path, "SELECT count(*) FROM admin_changes").await,
        1,
        "重放不新增审计行"
    );
}

/// 议题 #249 AC-3：两个执行者并发提交同一份签发变更（真实两个进程），
/// 后到者按幂等重放/补完返回成功、不给明文、不被记成失败/被拒；最终一把密钥、一行审计、明文总计一次。
#[tokio::test]
async fn two_processes_racing_the_same_issuance_keep_one_key_one_audit_and_one_plaintext() {
    let keys = build_keys_db(true).await;
    let registry = build_registry_db(&[]).await;
    for round in 1..=8 {
        let change_id = format!("c_race_249_{round}");
        let doc = issue_doc(&change_id, json!({}));
        let (left, right) = tokio::join!(
            run_apply(&registry.path, &keys.path, &doc, false),
            run_apply(&registry.path, &keys.path, &doc, false),
        );
        let mut secrets: Vec<String> = Vec::new();
        for (label, (code, report, stdout, stderr)) in [("left", &left), ("right", &right)] {
            assert_eq!(
                *code, 0,
                "round {round} {label} 并发提交应成功退出（后到者按重放/补完）：stderr: {stderr}; {report}"
            );
            assert_eq!(report["ok"], true, "round {round} {label}: {report}");
            assert_eq!(report["exit_code"], 0, "round {round} {label}: {report}");
            if let Some(secret) = report["changes"][0]["secret"].as_str() {
                assert!(!secret.is_empty());
                assert_eq!(
                    stdout.matches(secret).count(),
                    1,
                    "round {round} {label} 明文在该进程输出里只出现一次"
                );
                secrets.push(secret.to_string());
            } else {
                assert!(
                    !stdout.contains("\"secret\""),
                    "round {round} {label} 无明文的一方可不能带 secret 字段"
                );
            }
        }
        assert_eq!(secrets.len(), 1, "round {round} 两个进程合计只给一次明文");
        let secret = &secrets[0];
        assert_eq!(
            count(&keys.path, "SELECT count(*) FROM virtual_keys").await,
            round as i64,
            "round {round} 只新增一把密钥"
        );
        let results = audit_results(&registry.path).await;
        assert_eq!(
            results,
            vec!["applied"; round as usize],
            "round {round} 审计只有已应用、没有被拒/失败"
        );
        let audit = audit_dump(&registry.path).await;
        assert!(!audit.contains(secret), "round {round} 审计里不得出现明文");
        let records = key_records(&keys.path).await;
        assert!(
            records
                .iter()
                .any(|record| record.key_hash == sha256_hex(secret)),
            "round {round} 明文与库里新密钥的哈希对得上"
        );
    }
}
