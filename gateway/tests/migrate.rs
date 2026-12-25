//! M13.1 库结构迁移：经真实二进制证明四件事——
//! 老库补齐、预览不写库、重复跑是空操作、迁移后结构报告有迁移时间且能签发带到期时间的密钥。
//!
//! 这里不测「字节级还原」：`VACUUM INTO` 会重写文件，备份与原文不会逐字节相同；
//! 等价性是逻辑上的（版本、表、列、行）。还原函数本身在 `src/migrate.rs` 的单测里直接验。
mod common;

use common::{chat_client, gateway_bin, mock_upstream, random_token, spawn_gateway, TestGateway};
use serde_json::{json, Value};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use std::path::{Path, PathBuf};
use std::process::Stdio;

fn temp_dir(tag: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "aigateway-migrate-{tag}-{}",
        uuid::Uuid::new_v4().simple()
    ));
    std::fs::create_dir_all(&dir).expect("建临时目录");
    dir
}

async fn exec(path: &Path, sql: &str) {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("打开库");
    for statement in sql.split(';') {
        let statement = statement.trim();
        if statement.is_empty() {
            continue;
        }
        sqlx::query(sqlx::AssertSqlSafe(statement))
            .execute(&pool)
            .await
            .expect("执行 SQL");
    }
    pool.close().await;
}

async fn columns(path: &Path, table: &str) -> Vec<String> {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path).read_only(true))
        .await
        .expect("只读打开");
    let rows = sqlx::query(sqlx::AssertSqlSafe(format!(
        "PRAGMA table_info(\"{table}\")"
    )))
    .fetch_all(&pool)
    .await
    .expect("读列");
    let names = rows
        .iter()
        .map(|row| sqlx::Row::get::<String, _>(row, "name"))
        .collect();
    pool.close().await;
    names
}

async fn migrate(args: &[String]) -> (i32, Value, String) {
    let out = tokio::process::Command::new(gateway_bin())
        .arg("admin")
        .arg("migrate")
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .output()
        .await
        .expect("跑 admin migrate");
    (
        out.status.code().unwrap_or(-1),
        serde_json::from_slice(&out.stdout).unwrap_or(Value::Null),
        String::from_utf8_lossy(&out.stderr).to_string(),
    )
}

/// 造三个「只有核心列」的老库：登记库、身份库各缺展示列与可选列，用量库是空文件。
async fn legacy_stores(dir: &Path) -> (PathBuf, PathBuf, PathBuf) {
    let registry = dir.join("reg.db");
    let keys = dir.join("keys.db");
    let usage = dir.join("usage.db");
    std::fs::File::create(&registry).expect("建登记库");
    std::fs::File::create(&keys).expect("建身份库");
    std::fs::File::create(&usage).expect("建用量库");
    exec(
        &registry,
        "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL);
         CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER);
         INSERT INTO providers VALUES ('deepseek', 'DeepSeek', 'DEEPSEEK_API_KEY', 1);
         INSERT INTO endpoints VALUES ('e1', 'deepseek', 'm', 'anthropic_messages', 'm', 'https://api.example.com', 'chat', 1, 1, NULL, NULL, NULL);",
    )
    .await;
    exec(
        &keys,
        "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL);
         CREATE TABLE subjects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, org_id TEXT NOT NULL, enabled INTEGER NOT NULL);
         CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL);
         INSERT INTO organizations VALUES ('o1', 't1', 'internal', 1);
         INSERT INTO subjects VALUES ('u1', 't1', 'person', 'o1', 1);",
    )
    .await;
    (registry, keys, usage)
}

fn args_for(registry: &Path, keys: &Path, usage: &Path, backups: &Path) -> Vec<String> {
    vec![
        "--registry".into(),
        registry.display().to_string(),
        "--keys".into(),
        keys.display().to_string(),
        "--usage".into(),
        usage.display().to_string(),
        "--backup-dir".into(),
        backups.display().to_string(),
    ]
}

/// 老库一次补齐：三个库都到最新版本、缺的列到位、各有备份、老数据还在。
#[tokio::test]
async fn legacy_stores_are_completed_in_one_run() {
    let dir = temp_dir("complete");
    let (registry, keys, usage) = legacy_stores(&dir).await;
    let backups = dir.join("backups");
    let (code, report, stderr) = migrate(&args_for(&registry, &keys, &usage, &backups)).await;
    assert_eq!(code, 0, "{report} {stderr}");
    assert_eq!(report["ok"], json!(true), "{report}");
    assert_eq!(report["mode"], json!("apply"));
    let stores = report["stores"].as_array().expect("stores 是数组");
    assert_eq!(stores.len(), 3);
    let version_of = |name: &str| {
        stores
            .iter()
            .find(|store| store["store"] == json!(name))
            .unwrap_or_else(|| panic!("没有 {name} 这一份"))
            .clone()
    };
    assert_eq!(version_of("registry")["before_version"], json!(0));
    assert_eq!(version_of("registry")["after_version"], json!(11));
    assert_eq!(version_of("keys")["after_version"], json!(13));
    assert_eq!(version_of("usage")["after_version"], json!(7));
    for store in stores {
        assert_eq!(store["ok"], json!(true), "{store}");
        assert!(!store["applied"].as_array().expect("applied").is_empty());
        let backup = store["backup"].as_str().expect("每个库都要有备份");
        let bytes = std::fs::metadata(backup).expect("备份文件存在").len();
        assert!(bytes > 0, "备份是空文件：{backup}");
        assert_eq!(store["backup_bytes"], json!(bytes));
    }
    // 补出来的列真在库里。
    let provider_columns = columns(&registry, "providers").await;
    for column in [
        "type",
        "website",
        "api_key_url",
        "sort_order",
        "credential_mode",
        "credential_ciphertext",
        "credential_fingerprint",
        "credential_hint",
    ] {
        assert!(
            provider_columns.iter().any(|name| name == column),
            "缺列 {column}：{provider_columns:?}"
        );
    }
    let key_columns = columns(&keys, "virtual_keys").await;
    for column in [
        "expires_at",
        "key_prefix",
        "created_at",
        "note",
        "default_project_id",
        "user_id",
        "organization_id",
        "team_id",
        "project_id",
        "agent_id",
        "is_service_account",
        "metadata",
    ] {
        assert!(
            key_columns.iter().any(|name| name == column),
            "缺列 {column}：{key_columns:?}"
        );
    }
    // 用量库 v7：被拒请求带组织归属列。
    let rejected_columns = columns(&usage, "rejected_requests").await;
    assert!(
        rejected_columns
            .iter()
            .any(|name| name == "organization_id"),
        "用量库缺少 rejected_requests.organization_id：{rejected_columns:?}"
    );
    // 老数据一行没动。
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(&keys).read_only(true))
        .await
        .expect("只读打开");
    let subjects_exists = sqlx::query_scalar::<_, i64>(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'subjects'",
    )
    .fetch_one(&pool)
    .await
    .expect("查 subjects");
    let customers_exists: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'customers'",
    )
    .fetch_one(&pool)
    .await
    .expect("查 customers");
    pool.close().await;
    assert_eq!(subjects_exists, 0, "v9 应删掉 subjects 表");
    assert_eq!(customers_exists, 0, "v11 应删掉 customers 表");
}

/// 预览不写库；已经是最新的库再跑是空操作（不产生新备份）。
#[tokio::test]
async fn plan_writes_nothing_and_a_second_run_is_a_noop() {
    let dir = temp_dir("plan");
    let (registry, keys, usage) = legacy_stores(&dir).await;
    let backups = dir.join("backups");
    let before = std::fs::read(&keys).expect("读库");
    let mut plan_args = args_for(&registry, &keys, &usage, &backups);
    plan_args.push("--plan".into());
    let (code, report, stderr) = migrate(&plan_args).await;
    assert_eq!(code, 0, "{report} {stderr}");
    assert_eq!(report["mode"], json!("plan"));
    assert_eq!(
        report["stores"][1]["pending"].as_array().map(|a| a.len()),
        Some(13)
    );
    assert!(report["stores"][1]["applied"]
        .as_array()
        .expect("applied")
        .is_empty());
    assert!(report["stores"][1].get("backup").is_none(), "预览不该备份");
    assert_eq!(
        std::fs::read(&keys).expect("读库"),
        before,
        "预览改了库文件"
    );
    assert!(!backups.exists(), "预览不该建备份目录");

    // 真跑一次，再跑一次：第二次每个库都没有待执行步骤、也不产生新备份。
    let (code, report, stderr) = migrate(&args_for(&registry, &keys, &usage, &backups)).await;
    assert_eq!(code, 0, "{report} {stderr}");
    let backups_after_first = std::fs::read_dir(&backups).expect("备份目录").count();
    let (code, report, stderr) = migrate(&args_for(&registry, &keys, &usage, &backups)).await;
    assert_eq!(code, 0, "{report} {stderr}");
    for store in report["stores"].as_array().expect("stores") {
        assert!(
            store["pending"].as_array().expect("pending").is_empty(),
            "{store}"
        );
        assert!(
            store["applied"].as_array().expect("applied").is_empty(),
            "{store}"
        );
        assert!(store.get("backup").is_none(), "空操作不该再备份：{store}");
    }
    assert_eq!(
        std::fs::read_dir(&backups).expect("备份目录").count(),
        backups_after_first,
        "空操作多出了备份文件"
    );
}

/// 参数层面的拒绝：同一个库指两次、一个库都不给。
#[tokio::test]
async fn bad_arguments_are_refused() {
    let dir = temp_dir("args");
    let (registry, keys, usage) = legacy_stores(&dir).await;
    let (code, _, stderr) = migrate(&[
        "--registry".into(),
        registry.display().to_string(),
        "--keys".into(),
        registry.display().to_string(),
    ])
    .await;
    assert_eq!(code, 2, "{stderr}");
    assert!(stderr.contains("同一个库被指定了两次"), "{stderr}");
    let (code, _, stderr) = migrate(&[]).await;
    assert_eq!(code, 2, "{stderr}");
    assert!(stderr.contains("usage:"), "{stderr}");
    // 参数错误时两个库都没被迁。
    assert!(!columns(&keys, "virtual_keys")
        .await
        .iter()
        .any(|name| name == "expires_at"));
    assert!(!columns(&usage, "usage_events")
        .await
        .iter()
        .any(|name| name == "ts"));
}

/// 迁移之后：结构报告有迁移时间；`admin apply` 能签发带到期时间的密钥（补出来的列真被用上）。
#[tokio::test]
async fn a_migrated_store_reports_its_migration_and_can_issue_keys() {
    let dir = temp_dir("serve");
    let (registry, keys, usage) = legacy_stores(&dir).await;
    let backups = dir.join("backups");
    let (code, report, stderr) = migrate(&args_for(&registry, &keys, &usage, &backups)).await;
    assert_eq!(code, 0, "{report} {stderr}");

    // keys v7 后新签发的密钥走新归属模型：给旧主体补一条启用中的组织成员关系
    exec(
        &keys,
        "INSERT OR IGNORE INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('u1', 'o1', 'org_member', 1)",
    )
    .await;

    let (_upstream, base) = mock_upstream().await;
    let admin = random_token();
    let gw: TestGateway = spawn_gateway(
        &base,
        &[
            (
                "GATEWAY_REGISTRY_SQLITE_PATH",
                registry.to_str().expect("路径"),
            ),
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys.to_str().expect("路径")),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;
    let resp = chat_client()
        .get(format!("{}/admin/schema", gw.base))
        .header("authorization", format!("Bearer {admin}"))
        .send()
        .await
        .expect("请求 schema");
    assert_eq!(resp.status().as_u16(), 200);
    let body: Value = resp.json().await.expect("schema 是 JSON");
    let last = body["keys"]["last_migration_at"].as_str();
    assert!(last.is_some(), "迁移后应当有迁移时间：{body}");
    assert!(
        body["keys"]["migration_version"].as_u64().is_some(),
        "迁移后应当报出实际迁移版本：{body}"
    );
    assert!(body["keys"]["compatible"] == json!(true), "{body}");

    // 签发一把带到期时间的密钥：缺列的话这里会以退出码 2 被拒。
    let doc = json!({
        "change_id": "c_migrate_issue_1",
        "actor": "test",
        "reason": "迁移后签发",
        "source_ip": "127.0.0.1",
        "ops": [{
            "op": "key.create",
            "user_id": "u1",
            "organization_id": "o1",
            "expires_at": "2999-12-31T00:00:00Z"
        }],
    });
    let mut child = tokio::process::Command::new(gateway_bin())
        .arg("admin")
        .arg("apply")
        .arg("--registry")
        .arg(&registry)
        .arg("--keys")
        .arg(&keys)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn admin apply");
    use tokio::io::AsyncWriteExt;
    child
        .stdin
        .as_mut()
        .expect("stdin")
        .write_all(doc.to_string().as_bytes())
        .await
        .expect("写变更文档");
    let out = child.wait_with_output().await.expect("admin apply 结束");
    let stdout = String::from_utf8_lossy(&out.stdout).to_string();
    let report: Value = serde_json::from_str(&stdout).unwrap_or(Value::Null);
    assert_eq!(
        out.status.code(),
        Some(0),
        "{stdout} {}",
        String::from_utf8_lossy(&out.stderr)
    );
    assert_eq!(report["ok"], json!(true), "{report}");
    assert!(
        report["changes"][0]["secret"].as_str().is_some(),
        "签发成功应当带一次明文：{report}"
    );
}
