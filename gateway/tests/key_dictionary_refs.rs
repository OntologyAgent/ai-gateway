//! #91 签发密钥时默认应用 / 工具引用校验的黑盒集成测试：真实网关二进制 + 临时身份库 / 登记库 + wiremock 假上游。
//!
//! 覆盖：
//! - AC-1/AC-3：带默认应用 / 工具的密钥签发成功、明文只在首次应用出现一次、不重载即可认证；
//! - AC-2：预览通过后、应用前停用条目或改动条目租户，应用整单拒绝、零落库、无明文、审计记 rejected；
//! - AC-3：停用条目后已签发密钥不重载直接请求成功、用量事件归属仍取密钥默认值、上游正常，
//!   新签发引用停用条目被拒且零落库，重新启用后可再次签发；
//! - AC-4：身份模型已就绪、仅缺归属字典能力的旧库（没有 dictionary_entries 表）带默认应用 / 工具
//!   预览与应用均成功、审计可查、不因缺字典能力报错。
mod common;

use std::path::Path;
use std::process::Stdio;
use std::time::Duration;

use common::{
    build_registry_db, chat_client, gateway_bin, mock_upstream, read_log, spawn_gateway,
    usage_facts, TempDb, TestGateway,
};
use serde_json::{json, Value};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::Row;
use tokio::io::AsyncWriteExt;
use wiremock::{matchers::method, Mock, MockServer, ResponseTemplate};

const CREATE_VIRTUAL_KEYS_FULL: &str = "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT, allowed_models TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0, blocked INTEGER NOT NULL DEFAULT 0, key_alias TEXT)";

/// 身份库夹具：新身份模型就绪；`dictionary` 为真时带归属字典表和启用中的 app-ok / tool-ok 条目。
async fn build_keys_db(dictionary: bool) -> TempDb {
    let path = std::env::temp_dir().join(format!(
        "aigateway-keydict-{}.db",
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
    let mut ddl = vec![
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL)",
        "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'internal', login_name TEXT, display_name TEXT, enabled INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'active')",
        "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL DEFAULT 'org_member', enabled INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (user_id, organization_id))",
        "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1)",
        "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user', enabled INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (team_id, user_id))",
        "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1)",
        "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL DEFAULT 1, kill_switch INTEGER NOT NULL DEFAULT 0)",
        CREATE_VIRTUAL_KEYS_FULL,
    ];
    if dictionary {
        ddl.push("CREATE TABLE dictionary_entries (kind TEXT NOT NULL, id TEXT NOT NULL, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, PRIMARY KEY (kind, id))");
    }
    for sql in ddl {
        sqlx::query(sql).execute(&pool).await.expect("create table");
    }
    let mut seeds = vec![
        "INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('o1','t1','internal',1)",
        "INSERT INTO users (id, tenant_id, kind, enabled, status) VALUES ('u1','t1','internal',1,'active')",
        "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('u1','o1','org_member',1)",
        "INSERT INTO teams (id, tenant_id, organization_id, enabled) VALUES ('tm1','t1','o1',1)",
        "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm1','u1','admin',1)",
        "INSERT INTO projects (id, tenant_id, team_id, enabled) VALUES ('p1','t1','tm1',1)",
    ];
    if dictionary {
        seeds.push("INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled) VALUES ('application','app-ok','t1','应用一',1)");
        seeds.push("INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled) VALUES ('tool','tool-ok','t1','工具一',1)");
    }
    for seed in seeds {
        sqlx::query(seed).execute(&pool).await.expect("seed db");
    }
    pool.close().await;
    TempDb { path }
}

async fn open_db(path: &Path) -> sqlx::SqlitePool {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(
            SqliteConnectOptions::new()
                .filename(path)
                .busy_timeout(Duration::from_secs(5)),
        )
        .await
        .expect("open db")
}

async fn query_i64(path: &Path, sql: &str) -> i64 {
    let pool = open_db(path).await;
    let value = sqlx::query_scalar::<_, i64>(sqlx::AssertSqlSafe(sql))
        .fetch_one(&pool)
        .await
        .expect("query i64");
    pool.close().await;
    value
}

async fn key_count(path: &Path) -> i64 {
    query_i64(path, "SELECT count(*) FROM virtual_keys").await
}

async fn audit_result(path: &Path, change_id: &str) -> Option<String> {
    let pool = open_db(path).await;
    let row = sqlx::query("SELECT result FROM admin_changes WHERE change_id = ?1")
        .bind(change_id)
        .fetch_optional(&pool)
        .await
        .expect("read audit");
    pool.close().await;
    row.map(|row| row.get::<String, _>("result"))
}

async fn audit_changes_json(path: &Path, change_id: &str) -> String {
    let pool = open_db(path).await;
    let row = sqlx::query("SELECT changes_json FROM admin_changes WHERE change_id = ?1")
        .bind(change_id)
        .fetch_one(&pool)
        .await
        .expect("read audit changes");
    pool.close().await;
    row.get::<String, _>("changes_json")
}

async fn dictionary_enabled(path: &Path, kind: &str, id: &str) -> Option<bool> {
    let pool = open_db(path).await;
    let row = sqlx::query("SELECT enabled FROM dictionary_entries WHERE kind = ?1 AND id = ?2")
        .bind(kind)
        .bind(id)
        .fetch_optional(&pool)
        .await
        .expect("read dictionary");
    pool.close().await;
    row.map(|row| row.get::<i64, _>("enabled") != 0)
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
    (upstream, gw)
}

fn issue_doc(change_id: &str, extra: Value) -> Value {
    let mut op =
        json!({"op": "key.create", "user_id": "u1", "team_id": "tm1", "organization_id": "o1"});
    for (name, value) in extra.as_object().expect("object") {
        op[name] = value.clone();
    }
    json!({"change_id": change_id, "actor": "admin", "reason": "test", "ops": [op]})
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

async fn post_with(gw: &TestGateway, key: &str) -> (u16, String) {
    let resp = chat_client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {key}"))
        .header("content-type", "application/json")
        .body(r#"{"model":"m","messages":[]}"#)
        .send()
        .await
        .expect("send");
    let status = resp.status().as_u16();
    (status, resp.text().await.expect("body"))
}

async fn facts_of(gw: &TestGateway) -> Vec<Value> {
    // 用量事件经旁路队列写出，给消费者一个短暂的落盘窗口。
    tokio::time::sleep(Duration::from_millis(300)).await;
    usage_facts(&read_log(gw).await)
}

async fn mount_ok(up: &MockServer) {
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "model": "m",
            "usage": {"input_tokens": 3, "output_tokens": 2}
        })))
        .mount(up)
        .await;
}

#[tokio::test]
async fn preview_then_dictionary_disable_or_tenant_change_rejects_whole_document_without_secret_or_key(
) {
    let keys = build_keys_db(true).await;
    let registry = build_registry_db(&[]).await;

    // 预览通过：ok、无明文、不落库
    let disable_doc = issue_doc(
        "c_91_preview_disable",
        json!({"application_id": "app-ok", "tool_id": "tool-ok"}),
    );
    let (code, report, stdout, stderr) =
        run_apply(&registry.path, &keys.path, &disable_doc, true).await;
    assert_eq!(code, 0, "stderr: {stderr}; errors: {}", errors_of(&report));
    assert_eq!(report["ok"], true);
    assert!(!stdout.contains("secret"), "预览输出里不应有 secret 字段");
    assert_eq!(key_count(&keys.path).await, 0, "预览不写密钥");

    // 预览后停用应用：应用整单拒绝、零落库、无明文、审计记 rejected
    let disable = json!({
        "change_id": "c_91_disable_app",
        "actor": "admin",
        "reason": "test",
        "ops": [{"op": "dictionary.disable", "kind": "application", "id": "app-ok"}]
    });
    let (code, report, _, stderr) = run_apply(&registry.path, &keys.path, &disable, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; errors: {}", errors_of(&report));
    assert_eq!(
        dictionary_enabled(&keys.path, "application", "app-ok").await,
        Some(false),
        "停用只改启用标志，不删行"
    );
    let (code, report, stdout, _) =
        run_apply(&registry.path, &keys.path, &disable_doc, false).await;
    assert_eq!(code, 2, "errors: {}", errors_of(&report));
    assert_eq!(report["ok"], false);
    assert!(
        errors_of(&report).contains("应用已停用"),
        "应明确指明应用已停用：{}",
        errors_of(&report)
    );
    assert!(
        !stdout.contains("secret"),
        "拒绝路径的输出里没有 secret 字段"
    );
    assert_eq!(key_count(&keys.path).await, 0, "被拒绝的签发不得落库");
    assert_eq!(
        audit_result(&registry.path, "c_91_preview_disable")
            .await
            .as_deref(),
        Some("rejected"),
        "被拒绝的变更审计口径为 rejected"
    );

    // 预览后改动条目租户（工具）：应用同样整单拒绝、零落库、无明文
    let tenant_doc = issue_doc("c_91_preview_tenant", json!({"tool_id": "tool-ok"}));
    let (code, report, _, stderr) = run_apply(&registry.path, &keys.path, &tenant_doc, true).await;
    assert_eq!(code, 0, "stderr: {stderr}; errors: {}", errors_of(&report));
    assert_eq!(report["ok"], true);
    let pool = open_db(&keys.path).await;
    sqlx::query(
        "UPDATE dictionary_entries SET tenant_id = 't2' WHERE kind = 'tool' AND id = 'tool-ok'",
    )
    .execute(&pool)
    .await
    .expect("update dictionary tenant");
    pool.close().await;
    let (code, report, stdout, _) = run_apply(&registry.path, &keys.path, &tenant_doc, false).await;
    assert_eq!(code, 2, "errors: {}", errors_of(&report));
    assert_eq!(report["ok"], false);
    let text = errors_of(&report);
    assert!(
        text.contains("工具 tool-ok 属于租户 t2，与主体租户 t1 不一致"),
        "应明确指出工具与原因：{text}"
    );
    assert!(
        !stdout.contains("secret"),
        "拒绝路径的输出里没有 secret 字段"
    );
    assert_eq!(key_count(&keys.path).await, 0, "被拒绝的签发不得落库");
    assert_eq!(
        audit_result(&registry.path, "c_91_preview_tenant")
            .await
            .as_deref(),
        Some("rejected")
    );
}

#[tokio::test]
async fn disabled_dictionary_entry_keeps_existing_key_working_and_attribution_but_blocks_new_issue_until_reenabled(
) {
    let keys = build_keys_db(true).await;
    let registry = build_registry_db(&[]).await;
    let (upstream, gw) = spawn_with_keys(&keys).await;
    mount_ok(&upstream).await;

    let doc = issue_doc(
        "c_91_runtime_issue",
        json!({"application_id": "app-ok", "tool_id": "tool-ok"}),
    );
    let (code, report, stdout, stderr) = run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; errors: {}", errors_of(&report));
    assert_eq!(report["ok"], true);
    let secret = report["changes"][0]["secret"]
        .as_str()
        .expect("签发成功应返回一次明文")
        .to_string();
    let key_id = report["changes"][0]["id"]
        .as_str()
        .expect("changes[0].id")
        .to_string();
    assert_eq!(
        report["changes"][0]["after"]["default_application_id"],
        "app-ok"
    );
    assert_eq!(report["changes"][0]["after"]["default_tool_id"], "tool-ok");
    assert_eq!(
        stdout.matches(&secret).count(),
        1,
        "明文只在首次应用出现一次"
    );
    assert_eq!(key_count(&keys.path).await, 1);
    assert_eq!(
        audit_result(&registry.path, "c_91_runtime_issue")
            .await
            .as_deref(),
        Some("applied")
    );
    let diff = audit_changes_json(&registry.path, "c_91_runtime_issue").await;
    assert!(
        diff.contains("app-ok") && diff.contains("tool-ok"),
        "审计应有默认归属：{diff}"
    );

    // 签发后不重载直接认证：200，上游收到请求，用量事件归属取密钥默认值
    let (status, body) = post_with(&gw, &secret).await;
    assert_eq!(status, 200, "签发后无需重载即可认证：{body}");
    let requests = upstream.received_requests().await.expect("recorded");
    assert_eq!(requests.len(), 1, "上游应收到第一次请求");
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 1, "一次请求一条用量事件");
    let first = &facts[0];
    assert_eq!(first["virtual_key_id"], key_id.as_str());
    assert_eq!(first["application_id"], "app-ok");
    assert_eq!(first["application_source"], "key");
    assert_eq!(first["tool_id"], "tool-ok");
    assert_eq!(first["tool_source"], "key");

    // 在归属字典停用应用与工具：不追溯已签发密钥，不重载直接请求仍 200，用量归属仍取密钥默认值
    for (change_id, kind, id) in [
        ("c_91_disable_runtime_app", "application", "app-ok"),
        ("c_91_disable_runtime_tool", "tool", "tool-ok"),
    ] {
        let doc = json!({
            "change_id": change_id,
            "actor": "admin",
            "reason": "test",
            "ops": [{"op": "dictionary.disable", "kind": kind, "id": id}]
        });
        let (code, report, _, stderr) = run_apply(&registry.path, &keys.path, &doc, false).await;
        assert_eq!(code, 0, "stderr: {stderr}; errors: {}", errors_of(&report));
        assert_eq!(dictionary_enabled(&keys.path, kind, id).await, Some(false));
    }
    let (status, body) = post_with(&gw, &secret).await;
    assert_eq!(status, 200, "停用条目后已签发密钥仍可用：{body}");
    let requests = upstream.received_requests().await.expect("recorded");
    assert_eq!(requests.len(), 2, "上游应收到停用后的请求");
    let facts = facts_of(&gw).await;
    assert_eq!(facts.len(), 2, "停用后再请求仍产生用量事件");
    let second = &facts[1];
    assert_eq!(second["virtual_key_id"], key_id.as_str());
    assert_eq!(second["application_id"], "app-ok");
    assert_eq!(second["application_source"], "key");
    assert_eq!(second["tool_id"], "tool-ok");
    assert_eq!(second["tool_source"], "key");

    // 新签发引用停用应用：拒绝、零落库、无明文；引用停用工具同样拒绝
    let refused_app = issue_doc(
        "c_91_runtime_refused_app",
        json!({"application_id": "app-ok", "tool_id": "tool-ok"}),
    );
    let (code, report, stdout, _) =
        run_apply(&registry.path, &keys.path, &refused_app, false).await;
    assert_eq!(code, 2, "errors: {}", errors_of(&report));
    assert_eq!(report["ok"], false);
    assert!(
        errors_of(&report).contains("应用已停用"),
        "应指出应用已停用：{}",
        errors_of(&report)
    );
    assert!(!stdout.contains("secret"), "拒绝路径没有 secret 字段");
    assert_eq!(key_count(&keys.path).await, 1, "新签发被拒不得落库");

    let refused_tool = issue_doc("c_91_runtime_refused_tool", json!({"tool_id": "tool-ok"}));
    let (code, report, stdout, _) =
        run_apply(&registry.path, &keys.path, &refused_tool, false).await;
    assert_eq!(code, 2, "errors: {}", errors_of(&report));
    assert_eq!(report["ok"], false);
    assert!(
        errors_of(&report).contains("工具已停用"),
        "应指出工具已停用：{}",
        errors_of(&report)
    );
    assert!(!stdout.contains("secret"));
    assert_eq!(key_count(&keys.path).await, 1, "新签发被拒不得落库");

    // 重新启用后新签发可正常引用成功，默认归属落库且明文只出现一次
    let enable = json!({
        "change_id": "c_91_reenable_entries",
        "actor": "admin",
        "reason": "test",
        "ops": [
            {"op": "dictionary.upsert", "kind": "application", "id": "app-ok", "tenant_id": "t1", "name": "应用一", "enabled": true},
            {"op": "dictionary.upsert", "kind": "tool", "id": "tool-ok", "tenant_id": "t1", "name": "工具一", "enabled": true}
        ]
    });
    let (code, report, _, stderr) = run_apply(&registry.path, &keys.path, &enable, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; errors: {}", errors_of(&report));
    assert_eq!(
        dictionary_enabled(&keys.path, "application", "app-ok").await,
        Some(true)
    );
    assert_eq!(
        dictionary_enabled(&keys.path, "tool", "tool-ok").await,
        Some(true)
    );

    let second_doc = issue_doc(
        "c_91_runtime_issue_2",
        json!({"application_id": "app-ok", "tool_id": "tool-ok"}),
    );
    let (code, report, stdout, stderr) =
        run_apply(&registry.path, &keys.path, &second_doc, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; errors: {}", errors_of(&report));
    assert_eq!(report["ok"], true);
    let second_secret = report["changes"][0]["secret"]
        .as_str()
        .expect("重新启用后签发成功应返回明文")
        .to_string();
    assert_eq!(
        report["changes"][0]["after"]["default_application_id"],
        "app-ok"
    );
    assert_eq!(report["changes"][0]["after"]["default_tool_id"], "tool-ok");
    assert_eq!(stdout.matches(&second_secret).count(), 1);
    assert_eq!(key_count(&keys.path).await, 2);
    assert_eq!(
        query_i64(
            &keys.path,
            "SELECT count(*) FROM virtual_keys WHERE default_application_id = 'app-ok' AND default_tool_id = 'tool-ok'"
        )
        .await,
        2,
        "两把已签发密钥的默认归属引用均保留"
    );
    let (status, _) = post_with(&gw, &second_secret).await;
    assert_eq!(status, 200, "重新启用后签发的新密钥可认证");
}

#[tokio::test]
async fn legacy_identity_store_without_dictionary_issues_key_with_default_references() {
    let keys = build_keys_db(false).await;
    let registry = build_registry_db(&[]).await;
    let doc = issue_doc(
        "c_91_legacy_issue",
        json!({"application_id": "legacy-app", "tool_id": "legacy-tool"}),
    );

    // 预览：跳过字典校验仍成功，默认归属在报告差异里，无明文
    let (code, report, stdout, stderr) = run_apply(&registry.path, &keys.path, &doc, true).await;
    assert_eq!(code, 0, "stderr: {stderr}; errors: {}", errors_of(&report));
    assert_eq!(report["ok"], true);
    assert_eq!(
        report["changes"][0]["after"]["default_application_id"],
        "legacy-app"
    );
    assert_eq!(
        report["changes"][0]["after"]["default_tool_id"],
        "legacy-tool"
    );
    assert!(!stdout.contains("secret"), "预览输出里没有 secret 字段");
    assert_eq!(key_count(&keys.path).await, 0);

    // 应用：成功、默认列落库、审计可查、不因缺字典能力报错
    let (code, report, stdout, stderr) = run_apply(&registry.path, &keys.path, &doc, false).await;
    assert_eq!(code, 0, "stderr: {stderr}; errors: {}", errors_of(&report));
    assert_eq!(report["ok"], true);
    assert_eq!(
        report["changes"][0]["after"]["default_application_id"],
        "legacy-app"
    );
    assert_eq!(
        report["changes"][0]["after"]["default_tool_id"],
        "legacy-tool"
    );
    let secret = report["changes"][0]["secret"]
        .as_str()
        .expect("旧库签发成功也应返回一次明文")
        .to_string();
    assert_eq!(stdout.matches(&secret).count(), 1);
    assert_eq!(key_count(&keys.path).await, 1);
    assert!(
        !errors_of(&report).contains("归属字典") && !errors_of(&report).contains("dictionary"),
        "旧库不应因缺少字典能力报错：{}",
        errors_of(&report)
    );
    let id = report["changes"][0]["id"].as_str().expect("id");
    let pool = open_db(&keys.path).await;
    let row = sqlx::query(
        "SELECT default_application_id, default_tool_id FROM virtual_keys WHERE id = ?1",
    )
    .bind(id)
    .fetch_one(&pool)
    .await
    .expect("read key row by id");
    pool.close().await;
    assert_eq!(
        row.get::<Option<String>, _>("default_application_id")
            .as_deref(),
        Some("legacy-app")
    );
    assert_eq!(
        row.get::<Option<String>, _>("default_tool_id").as_deref(),
        Some("legacy-tool")
    );
    assert_eq!(
        audit_result(&registry.path, "c_91_legacy_issue")
            .await
            .as_deref(),
        Some("applied")
    );
    let diff = audit_changes_json(&registry.path, "c_91_legacy_issue").await;
    assert!(diff.contains("legacy-app"), "审计差异应有默认应用：{diff}");
    assert!(diff.contains("legacy-tool"), "审计差异应有默认工具：{diff}");
}
