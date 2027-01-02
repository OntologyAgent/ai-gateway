//! M13.1 库结构迁移：经真实二进制证明四件事——
//! 老库补齐、预览不写库、重复跑是空操作、迁移后结构报告有迁移时间且能签发带到期时间的密钥。
//!
//! 这里不测「字节级还原」：`VACUUM INTO` 会重写文件，备份与原文不会逐字节相同；
//! 等价性是逻辑上的（版本、表、列、行）。还原函数本身在 `src/migrate.rs` 的单测里直接验。
mod common;

use common::{chat_client, gateway_bin, mock_upstream, random_token, spawn_gateway, TestGateway};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::{Connection, Row};
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::process::Stdio;

/// 迁移测试临时目录：离开作用域自动删除，失败/早退也清理，避免在系统 TMPDIR 留下大量目录。
struct TempDirGuard(PathBuf);

impl std::ops::Deref for TempDirGuard {
    type Target = Path;
    fn deref(&self) -> &Path {
        &self.0
    }
}

impl Drop for TempDirGuard {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn temp_dir(tag: &str) -> TempDirGuard {
    let dir = std::env::temp_dir().join(format!(
        "aigateway-migrate-{tag}-{}",
        uuid::Uuid::new_v4().simple()
    ));
    std::fs::create_dir_all(&dir).expect("建临时目录");
    TempDirGuard(dir)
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
    assert_eq!(version_of("registry")["after_version"], json!(13));
    assert_eq!(version_of("keys")["after_version"], json!(14));
    assert_eq!(version_of("usage")["after_version"], json!(10));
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
        Some(14)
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

// ─── #266 库结构迁移与前置校验 ───────────────────────────────────────────────

const REGISTRY_LATEST: i32 = 13;
const KEYS_LATEST: i32 = 14;
const USAGE_LATEST: i32 = 10;

#[derive(Clone)]
struct ThreeStores {
    registry: PathBuf,
    keys: PathBuf,
    usage: PathBuf,
}

async fn read_pool(path: &Path) -> sqlx::SqlitePool {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path).read_only(true))
        .await
        .unwrap_or_else(|error| panic!("只读打开 {}：{error}", path.display()))
}

async fn table_names(path: &Path) -> Vec<String> {
    let pool = read_pool(path).await;
    let names = sqlx::query_scalar(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name",
    )
    .fetch_all(&pool)
    .await
    .expect("列出表");
    pool.close().await;
    names
}

async fn max_migration_version(path: &Path) -> i64 {
    let pool = read_pool(path).await;
    let exists: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'",
    )
    .fetch_one(&pool)
    .await
    .expect("查迁移记录表");
    let version = if exists == 0 {
        0
    } else {
        sqlx::query_scalar::<_, i64>("SELECT COALESCE(MAX(version), 0) FROM schema_migrations")
            .fetch_one(&pool)
            .await
            .expect("读最大版本")
    };
    pool.close().await;
    version
}

async fn migration_record(path: &Path) -> (i64, String, String) {
    let pool = read_pool(path).await;
    let row = sqlx::query(
        "SELECT version, name, applied_at FROM schema_migrations ORDER BY version DESC LIMIT 1",
    )
    .fetch_one(&pool)
    .await
    .expect("读迁移记录");
    let record = (
        row.get::<i64, _>("version"),
        row.get::<String, _>("name"),
        row.get::<String, _>("applied_at"),
    );
    pool.close().await;
    record
}

async fn dump_db(path: &Path) -> String {
    let pool = read_pool(path).await;
    let tables: Vec<String> = sqlx::query_scalar(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name",
    )
    .fetch_all(&pool)
    .await
    .expect("列出表");
    let mut out = String::new();
    for table in tables {
        let quoted = format!("\"{}\"", table.replace('"', "\"\""));
        let info = sqlx::query(sqlx::AssertSqlSafe(format!("PRAGMA table_info({quoted})")))
            .fetch_all(&pool)
            .await
            .expect("读列信息");
        let cols: Vec<String> = info.iter().map(|row| row.get("name")).collect();
        let selected = cols
            .iter()
            .map(|col| format!("quote(\"{}\")", col.replace('"', "\"\"")))
            .collect::<Vec<_>>()
            .join(", ");
        let rows = sqlx::query(sqlx::AssertSqlSafe(format!(
            "SELECT {selected} FROM {quoted}"
        )))
        .fetch_all(&pool)
        .await
        .expect("读表内容");
        let mut lines: Vec<String> = rows
            .iter()
            .map(|row| {
                (0..cols.len())
                    .map(|index| row.get::<String, _>(index))
                    .collect::<Vec<_>>()
                    .join("\u{1f}")
            })
            .collect();
        lines.sort();
        out.push_str(&format!("[{table}:{cols:?}]\n"));
        for line in lines {
            out.push_str(&line);
            out.push('\n');
        }
    }
    pool.close().await;
    out
}

async fn structure_signature(path: &Path) -> String {
    structure_signature_skipping(path, &[]).await
}

async fn structure_signature_skipping(path: &Path, skip_columns: &[&str]) -> String {
    let pool = read_pool(path).await;
    let tables: Vec<String> = sqlx::query_scalar(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name",
    )
    .fetch_all(&pool)
    .await
    .expect("列出表");
    let mut out = String::new();
    for table in tables {
        let quoted = format!("\"{}\"", table.replace('"', "\"\""));
        let info = sqlx::query(sqlx::AssertSqlSafe(format!("PRAGMA table_info({quoted})")))
            .fetch_all(&pool)
            .await
            .expect("读列信息");
        out.push_str(&format!("table {table}\n"));
        for row in info {
            let name: String = row.get("name");
            if skip_columns.contains(&name.as_str()) {
                continue;
            }
            let ty: String = row.get("type");
            let notnull: i64 = row.get("notnull");
            let pk: i64 = row.get("pk");
            out.push_str(&format!("  {name} {ty} nn={notnull} pk={pk}\n"));
        }
    }
    let indexes: Vec<String> = sqlx::query_scalar(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL ORDER BY name",
    )
    .fetch_all(&pool)
    .await
    .expect("列索引");
    for index in indexes {
        out.push_str(&format!("index {index}\n"));
    }
    pool.close().await;
    out
}

fn dir_is_absent_or_empty(dir: &Path) -> bool {
    match std::fs::read_dir(dir) {
        Ok(mut entries) => entries.next().is_none(),
        Err(_) => true,
    }
}

fn backup_names(dir: &Path) -> Vec<String> {
    let mut names: Vec<String> = std::fs::read_dir(dir)
        .map(|entries| {
            entries
                .filter_map(|entry| entry.ok())
                .map(|entry| entry.file_name().to_string_lossy().to_string())
                .collect()
        })
        .unwrap_or_default();
    names.sort();
    names
}

fn args_for_three(stores: &ThreeStores, backup_dir: Option<&Path>) -> Vec<String> {
    let mut args = vec![
        "--registry".into(),
        stores.registry.display().to_string(),
        "--keys".into(),
        stores.keys.display().to_string(),
        "--usage".into(),
        stores.usage.display().to_string(),
    ];
    if let Some(dir) = backup_dir {
        args.push("--backup-dir".into());
        args.push(dir.display().to_string());
    }
    args
}

async fn latest_reference(flag: &str, path: &Path, latest: i32) {
    std::fs::File::create(path).expect("建参考空库");
    let (code, report, stderr) = migrate(&[flag.into(), path.display().to_string()]).await;
    assert_eq!(code, 0, "造参考库失败 {flag}: {report} {stderr}");
    assert_eq!(
        report["stores"][0]["after_version"],
        json!(latest),
        "参考库应到最新版本：{report}"
    );
}

async fn fresh_references(dir: &Path) -> ThreeStores {
    let ref_dir = dir.join("_reference");
    std::fs::create_dir_all(&ref_dir).expect("建参考目录");
    let reference = ThreeStores {
        registry: ref_dir.join("registry.db"),
        keys: ref_dir.join("keys.db"),
        usage: ref_dir.join("usage.db"),
    };
    latest_reference("--registry", &reference.registry, REGISTRY_LATEST).await;
    latest_reference("--keys", &reference.keys, KEYS_LATEST).await;
    latest_reference("--usage", &reference.usage, USAGE_LATEST).await;
    reference
}

/// 三类“版本落后、只缺表或列、不含任何需要回填/换表/清退的旧数据”的样本。
async fn derive_structure_only_stores(dir: &Path) -> ThreeStores {
    let reference = fresh_references(dir).await;
    let stores = ThreeStores {
        registry: dir.join("registry.db"),
        keys: dir.join("keys.db"),
        usage: dir.join("usage.db"),
    };
    for (from, to) in [
        (&reference.registry, &stores.registry),
        (&reference.keys, &stores.keys),
        (&reference.usage, &stores.usage),
    ] {
        std::fs::copy(from, to).expect("复制待迁移样本");
    }
    exec(
        &stores.registry,
        "DELETE FROM schema_migrations WHERE version > 7;
         DROP TABLE model_groups;
         DROP TABLE model_group_visibility;
         DROP TABLE quota_policies;",
    )
    .await;
    exec(
        &stores.keys,
        "DELETE FROM schema_migrations WHERE version > 9;
         ALTER TABLE virtual_keys DROP COLUMN blocked;
         ALTER TABLE virtual_keys DROP COLUMN key_alias;
         ALTER TABLE organizations DROP COLUMN models;",
    )
    .await;
    exec(
        &stores.usage,
        "DELETE FROM schema_migrations WHERE version > 6;
         ALTER TABLE rejected_requests DROP COLUMN organization_id;
         ALTER TABLE usage_events DROP COLUMN mcp_tool_calls;
         ALTER TABLE usage_events DROP COLUMN mcp_rounds;
         ALTER TABLE usage_events DROP COLUMN upstream_attempts;
         ALTER TABLE usage_events DROP COLUMN circuit_probe;
         ALTER TABLE usage_events DROP COLUMN key_type;
         ALTER TABLE usage_events DROP COLUMN key_project_id;
         DROP TABLE mcp_tool_calls;",
    )
    .await;
    stores
}

async fn insert_sample_rows(stores: &ThreeStores) {
    exec(
        &stores.registry,
        "INSERT INTO providers (id, name, credential_ref, enabled)
         VALUES ('p1', 'Provider One', 'DEEPSEEK_API_KEY', 1);",
    )
    .await;
    exec(
        &stores.keys,
        "INSERT INTO organizations (id, tenant_id, kind, enabled)
         VALUES ('o1', 't1', 'internal', 1);
         INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled)
         VALUES ('k1', 't1', 'hash-1', 1);",
    )
    .await;
    exec(
        &stores.usage,
        "INSERT INTO usage_meta (key, value) VALUES ('theme', 'dark');
         INSERT INTO rejected_requests (ts, request_id, path, status_code, reason)
         VALUES ('2026-12-01T00:00:00Z', 'r1', '/v1/messages', 401, 'bad key');",
    )
    .await;
}

/// 三类“手工补过部分结构、其余仍缺”的样本，同样不含需要回填/换表/清退的旧数据。
async fn derive_manual_partial_stores(dir: &Path) -> ThreeStores {
    let reference = fresh_references(dir).await;
    let stores = ThreeStores {
        registry: dir.join("registry.db"),
        keys: dir.join("keys.db"),
        usage: dir.join("usage.db"),
    };
    for (from, to) in [
        (&reference.registry, &stores.registry),
        (&reference.keys, &stores.keys),
        (&reference.usage, &stores.usage),
    ] {
        std::fs::copy(from, to).expect("复制手工补过的样本");
    }
    exec(
        &stores.registry,
        "DELETE FROM schema_migrations WHERE version > 7;
         DROP TABLE model_groups;
         DROP TABLE model_group_visibility;
         DROP TABLE quota_policies;
         CREATE TABLE model_group_visibility (
           model_group_id TEXT NOT NULL,
           org_id TEXT NOT NULL,
           PRIMARY KEY (model_group_id, org_id)
         );
         INSERT INTO model_group_visibility VALUES ('g1', 'o1');
         INSERT INTO providers (id, name, credential_ref, enabled)
         VALUES ('p1', 'Provider One', 'DEEPSEEK_API_KEY', 1);",
    )
    .await;
    exec(
        &stores.keys,
        "DELETE FROM schema_migrations WHERE version > 9;
         ALTER TABLE virtual_keys DROP COLUMN blocked;
         ALTER TABLE virtual_keys DROP COLUMN key_alias;
         ALTER TABLE organizations DROP COLUMN models;
         ALTER TABLE virtual_keys ADD COLUMN blocked INTEGER NOT NULL DEFAULT 0;
         INSERT INTO organizations (id, tenant_id, kind, enabled)
         VALUES ('o1', 't1', 'internal', 1);
         INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled)
         VALUES ('k1', 't1', 'hash-1', 1);",
    )
    .await;
    exec(
        &stores.usage,
        "DELETE FROM schema_migrations WHERE version > 4;
         DROP TABLE usage_daily;
         ALTER TABLE usage_events DROP COLUMN user_id;
         ALTER TABLE usage_events DROP COLUMN team_id;
         ALTER TABLE usage_events DROP COLUMN agent_id;
         ALTER TABLE usage_events DROP COLUMN mcp_tool_calls;
         ALTER TABLE usage_events DROP COLUMN mcp_rounds;
         ALTER TABLE usage_events DROP COLUMN upstream_attempts;
         ALTER TABLE usage_events DROP COLUMN circuit_probe;
         ALTER TABLE usage_events DROP COLUMN key_type;
         ALTER TABLE usage_events DROP COLUMN key_project_id;
         DROP TABLE mcp_tool_calls;
         CREATE TABLE usage_daily (
           day TEXT NOT NULL,
           org_id TEXT NOT NULL,
           org_kind TEXT NOT NULL,
           project_id TEXT NOT NULL,
           application_id TEXT NOT NULL,
           virtual_key_id TEXT NOT NULL,
           model TEXT NOT NULL,
           provider TEXT NOT NULL,
           endpoint_id TEXT NOT NULL,
           status_code INTEGER NOT NULL,
           calls INTEGER NOT NULL,
           failed INTEGER NOT NULL,
           rejected INTEGER NOT NULL,
           tokens_in INTEGER NOT NULL,
           tokens_out INTEGER NOT NULL,
           cached_tokens INTEGER NOT NULL,
           not_captured INTEGER NOT NULL,
           last_ts TEXT NOT NULL,
           PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code)
         );
         ALTER TABLE usage_events ADD COLUMN user_id TEXT;
         ALTER TABLE usage_events ADD COLUMN team_id TEXT;
         INSERT INTO usage_meta (key, value) VALUES ('theme', 'dark');
         INSERT INTO rejected_requests (ts, request_id, path, status_code, reason)
         VALUES ('2026-12-01T00:00:00Z', 'r1', '/v1/messages', 401, 'bad key');",
    )
    .await;
    stores
}

async fn hold_lock(path: &Path, sql: &str) -> sqlx::SqliteConnection {
    let options = SqliteConnectOptions::new().filename(path);
    let mut conn = sqlx::SqliteConnection::connect_with(&options)
        .await
        .unwrap_or_else(|error| panic!("打开锁连接 {}：{error}", path.display()));
    sqlx::query(sqlx::AssertSqlSafe(sql))
        .execute(&mut conn)
        .await
        .unwrap_or_else(|error| panic!("持有锁 {sql}：{error}"));
    conn
}

fn report_store<'a>(report: &'a Value, name: &str) -> &'a Value {
    report["stores"]
        .as_array()
        .and_then(|stores| stores.iter().find(|store| store["store"] == json!(name)))
        .unwrap_or_else(|| panic!("报告缺 {name} 条目：{report}"))
}

/// AC-1：一条命令把三类落后且仅缺结构的库补齐到最新，报告前后版本、步骤名与时间、备份位置与大小。
#[tokio::test]
async fn one_command_completes_three_lagging_stores_and_reports() {
    let dir = temp_dir("266-ac1");
    let stores = derive_structure_only_stores(&dir).await;
    let backups = dir.join("backups");
    let (code, report, stderr) = migrate(&args_for_three(&stores, Some(&backups))).await;
    assert_eq!(code, 0, "{report} {stderr}");
    assert_eq!(report["ok"], json!(true), "{report}");
    assert_eq!(report["mode"], json!("apply"), "{report}");
    let entries = report["stores"].as_array().expect("stores 是数组");
    assert_eq!(entries.len(), 3);

    for (name, before, after) in [
        ("registry", 7, REGISTRY_LATEST),
        ("keys", 9, KEYS_LATEST),
        ("usage", 6, USAGE_LATEST),
    ] {
        let store = report_store(&report, name);
        assert_eq!(store["ok"], json!(true), "{store}");
        assert_eq!(store["before_version"], json!(before), "{store}");
        assert_eq!(store["after_version"], json!(after), "{store}");
        let pending = store["pending"].as_array().expect("pending");
        let applied = store["applied"].as_array().expect("applied");
        assert!(!applied.is_empty(), "{store}");
        let pending_versions: Vec<i64> = pending
            .iter()
            .map(|item| item["version"].as_i64().expect("pending 版本"))
            .collect();
        let applied_versions: Vec<i64> = applied
            .iter()
            .map(|item| item["version"].as_i64().expect("applied 版本"))
            .collect();
        assert_eq!(pending_versions, applied_versions, "{store}");
        for item in applied {
            assert!(
                item["name"].as_str().is_some_and(|value| !value.is_empty()),
                "步骤缺名称：{item}"
            );
            let at = item["applied_at"].as_str().expect("步骤缺时间");
            assert!(
                at.len() == 20 && at.ends_with('Z') && at.contains('T'),
                "步骤时间不是 RFC3339 UTC：{item}"
            );
        }
        let backup = store["backup"].as_str().expect("报告缺备份路径");
        let bytes = std::fs::metadata(backup)
            .unwrap_or_else(|error| panic!("备份不存在 {backup}: {error}"))
            .len();
        assert!(bytes > 0, "备份是空文件：{backup}");
        assert_eq!(store["backup_bytes"], json!(bytes), "{store}");
    }

    let references = ThreeStores {
        registry: dir.join("_reference/registry.db"),
        keys: dir.join("_reference/keys.db"),
        usage: dir.join("_reference/usage.db"),
    };
    for (name, path, reference) in [
        ("registry", &stores.registry, &references.registry),
        ("keys", &stores.keys, &references.keys),
        ("usage", &stores.usage, &references.usage),
    ] {
        assert_eq!(
            structure_signature(path).await,
            structure_signature(reference).await,
            "{name} 最终结构与同类全新迁移不一致"
        );
    }
    assert_eq!(
        max_migration_version(&stores.registry).await,
        REGISTRY_LATEST as i64
    );
    assert_eq!(
        max_migration_version(&stores.keys).await,
        KEYS_LATEST as i64
    );
    assert_eq!(
        max_migration_version(&stores.usage).await,
        USAGE_LATEST as i64
    );
}

/// AC-2：三类全新空库分别迁移后都得到完整最新结构、记录到最新版本并报告实际步骤。
#[tokio::test]
async fn empty_stores_of_all_three_kinds_reach_latest_versions() {
    let dir = temp_dir("266-ac2");
    let backups = dir.join("backups");
    let cases = [
        ("registry", "--registry", REGISTRY_LATEST),
        ("keys", "--keys", KEYS_LATEST),
        ("usage", "--usage", USAGE_LATEST),
    ];
    for (name, flag, latest) in cases {
        let path = dir.join(format!("{name}.db"));
        std::fs::File::create(&path).expect("建空库文件");
        let (code, report, stderr) = migrate(&[
            flag.into(),
            path.display().to_string(),
            "--backup-dir".into(),
            backups.display().to_string(),
        ])
        .await;
        assert_eq!(code, 0, "{name}: {report} {stderr}");
        let store = &report["stores"][0];
        assert_eq!(store["ok"], json!(true), "{name}: {store}");
        assert_eq!(store["before_version"], json!(0), "{name}: {store}");
        assert_eq!(store["after_version"], json!(latest), "{name}: {store}");
        let applied = store["applied"].as_array().expect("applied");
        assert_eq!(applied.len(), latest as usize, "{name}: {store}");
        let versions: Vec<i64> = applied
            .iter()
            .map(|item| item["version"].as_i64().expect("版本"))
            .collect();
        assert_eq!(
            versions,
            (1..=latest as i64).collect::<Vec<_>>(),
            "{name} 应逐版本执行：{store}"
        );
        for item in applied {
            assert!(
                item["name"].as_str().is_some_and(|value| !value.is_empty()),
                "{name} 步骤缺名称：{item}"
            );
            assert!(
                item["applied_at"].as_str().is_some(),
                "{name} 步骤缺时间：{item}"
            );
        }
        assert_eq!(
            max_migration_version(&path).await,
            latest as i64,
            "{name} 记录版本不对"
        );

        match name {
            "registry" => {
                let tables = table_names(&path).await;
                for table in [
                    "providers",
                    "endpoints",
                    "settings",
                    "admin_changes",
                    "model_groups",
                    "model_group_visibility",
                    "quota_policies",
                    "schema_migrations",
                ] {
                    assert!(
                        tables.contains(&table.to_string()),
                        "登记库缺表 {table}: {tables:?}"
                    );
                }
                assert!(!tables.contains(&"model_prices".to_string()), "{tables:?}");
                for column in [
                    "logo",
                    "logo_color",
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
                        columns(&path, "providers")
                            .await
                            .contains(&column.to_string()),
                        "登记库 providers 缺列 {column}"
                    );
                }
                for column in [
                    "input_modalities",
                    "effort_levels",
                    "effort_default",
                    "system_prompt_update",
                    "tool_update",
                ] {
                    assert!(
                        columns(&path, "endpoints")
                            .await
                            .contains(&column.to_string()),
                        "登记库 endpoints 缺列 {column}"
                    );
                }
            }
            "keys" => {
                let tables = table_names(&path).await;
                for table in [
                    "organizations",
                    "dictionary_entries",
                    "users",
                    "organization_memberships",
                    "teams",
                    "team_memberships",
                    "projects",
                    "agents",
                    "virtual_keys",
                    "schema_migrations",
                ] {
                    assert!(
                        tables.contains(&table.to_string()),
                        "身份库缺表 {table}: {tables:?}"
                    );
                }
                for removed in ["subjects", "customers"] {
                    assert!(
                        !tables.contains(&removed.to_string()),
                        "身份库不该有旧表 {removed}: {tables:?}"
                    );
                }
                assert_eq!(
                    columns(&path, "virtual_keys").await,
                    [
                        "id",
                        "tenant_id",
                        "key_hash",
                        "enabled",
                        "default_project_id",
                        "default_application_id",
                        "default_tool_id",
                        "expires_at",
                        "key_prefix",
                        "created_at",
                        "note",
                        "allowed_models",
                        "user_id",
                        "organization_id",
                        "team_id",
                        "project_id",
                        "agent_id",
                        "is_service_account",
                        "metadata",
                        "blocked",
                        "key_alias",
                    ]
                );
                assert_eq!(
                    columns(&path, "organizations").await,
                    [
                        "id",
                        "tenant_id",
                        "kind",
                        "enabled",
                        "name",
                        "cost_center",
                        "contact_name",
                        "contact_email",
                        "models",
                    ]
                );
            }
            "usage" => {
                let tables = table_names(&path).await;
                for table in [
                    "usage_events",
                    "usage_daily",
                    "usage_meta",
                    "rejected_requests",
                    "quota_usage",
                    "mcp_tool_calls",
                    "schema_migrations",
                ] {
                    assert!(
                        tables.contains(&table.to_string()),
                        "用量库缺表 {table}: {tables:?}"
                    );
                }
                assert_eq!(
                    columns(&path, "usage_events").await,
                    [
                        "request_id",
                        "ts",
                        "tenant_id",
                        "virtual_key_id",
                        "subject_kind",
                        "subject_id",
                        "org_id",
                        "org_kind",
                        "project_id",
                        "project_source",
                        "application_id",
                        "application_source",
                        "tool_id",
                        "tool_source",
                        "provider",
                        "model",
                        "endpoint_id",
                        "status_code",
                        "tokens_in",
                        "tokens_out",
                        "cached_tokens",
                        "usage_state",
                        "latency_ms",
                        "ttft_ms",
                        "user_id",
                        "team_id",
                        "agent_id",
                        "mcp_tool_calls",
                        "mcp_rounds",
                        "upstream_attempts",
                        "circuit_probe",
                        "key_type",
                        "key_project_id",
                    ]
                );
                assert_eq!(
                    columns(&path, "usage_daily").await,
                    [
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
                        "agent_id",
                    ]
                );
                assert_eq!(
                    columns(&path, "rejected_requests").await,
                    [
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
                        "organization_id",
                    ]
                );
            }
            _ => unreachable!(),
        }
    }
}

/// AC-3：手工补过部分表或列的三类旧库照常补齐，最终结构与全新迁移一致，原有数据行不被删除或改写。
#[tokio::test]
async fn partially_manual_old_stores_are_completed_without_changing_rows() {
    let dir = temp_dir("266-ac3");
    let stores = derive_manual_partial_stores(&dir).await;
    let backups = dir.join("backups");
    let (code, report, stderr) = migrate(&args_for_three(&stores, Some(&backups))).await;
    assert_eq!(code, 0, "{report} {stderr}");
    assert_eq!(report["ok"], json!(true), "{report}");
    for name in ["registry", "keys", "usage"] {
        assert_eq!(report_store(&report, name)["ok"], json!(true));
    }

    let references = ThreeStores {
        registry: dir.join("_reference/registry.db"),
        keys: dir.join("_reference/keys.db"),
        usage: dir.join("_reference/usage.db"),
    };
    for (name, path, reference) in [
        ("registry", &stores.registry, &references.registry),
        ("keys", &stores.keys, &references.keys),
        ("usage", &stores.usage, &references.usage),
    ] {
        assert_eq!(
            structure_signature(path).await,
            structure_signature(reference).await,
            "{name} 补齐后的结构与同类全新建立的不一致"
        );
    }

    let pool = read_pool(&stores.registry).await;
    let provider: (String, String, i64) =
        sqlx::query_as("SELECT name, credential_ref, enabled FROM providers WHERE id = 'p1'")
            .fetch_one(&pool)
            .await
            .expect("登记库老行保留");
    assert_eq!(
        provider,
        ("Provider One".into(), "DEEPSEEK_API_KEY".into(), 1)
    );
    let visible: (String, String) = sqlx::query_as(
        "SELECT model_group_id, org_id FROM model_group_visibility WHERE model_group_id = 'g1'",
    )
    .fetch_one(&pool)
    .await
    .expect("手工表里的行保留");
    assert_eq!(visible, ("g1".into(), "o1".into()));
    pool.close().await;

    let pool = read_pool(&stores.keys).await;
    let org: (String, String, i64) =
        sqlx::query_as("SELECT tenant_id, kind, enabled FROM organizations WHERE id = 'o1'")
            .fetch_one(&pool)
            .await
            .expect("身份库老组织行保留");
    assert_eq!(org, ("t1".into(), "internal".into(), 1));
    let key: (String, String) =
        sqlx::query_as("SELECT tenant_id, key_hash FROM virtual_keys WHERE id = 'k1'")
            .fetch_one(&pool)
            .await
            .expect("身份库老密钥行保留");
    assert_eq!(key, ("t1".into(), "hash-1".into()));
    pool.close().await;

    let pool = read_pool(&stores.usage).await;
    let theme: String = sqlx::query_scalar("SELECT value FROM usage_meta WHERE key = 'theme'")
        .fetch_one(&pool)
        .await
        .expect("用量库 meta 行保留");
    assert_eq!(theme, "dark");
    let rejected: (String, String, i64, String, Option<String>) = sqlx::query_as(
        "SELECT request_id, path, status_code, reason, organization_id FROM rejected_requests WHERE request_id = 'r1'",
    )
    .fetch_one(&pool)
    .await
    .expect("用量库被拒行保留");
    assert_eq!(
        rejected,
        (
            "r1".into(),
            "/v1/messages".into(),
            401,
            "bad key".into(),
            None
        )
    );
    pool.close().await;
}

/// AC-4：两组相同待迁移样本，默认目录与指定目录都生成可用备份，内容与动手前一致并写入报告。
#[tokio::test]
async fn backups_land_in_default_and_custom_directories_with_original_content() {
    let root = temp_dir("266-ac4");
    let template = derive_structure_only_stores(&root.join("template")).await;
    insert_sample_rows(&template).await;

    let group1 = root.join("group1");
    let group2 = root.join("group2");
    let custom_backups = root.join("custom-backups");
    std::fs::create_dir_all(&group1).expect("建第一组目录");
    std::fs::create_dir_all(&group2).expect("建第二组目录");
    let mut groups = Vec::new();
    for (dir, backup_dir) in [(&group1, None), (&group2, Some(custom_backups.as_path()))] {
        let stores = ThreeStores {
            registry: dir.join("registry.db"),
            keys: dir.join("keys.db"),
            usage: dir.join("usage.db"),
        };
        for (from, to) in [
            (&template.registry, &stores.registry),
            (&template.keys, &stores.keys),
            (&template.usage, &stores.usage),
        ] {
            std::fs::copy(from, to).expect("复制同款样本");
        }
        groups.push((stores, backup_dir));
    }

    for (stores, backup_dir) in groups {
        let mut pre_dumps = Vec::new();
        for (name, path) in [
            ("registry", &stores.registry),
            ("keys", &stores.keys),
            ("usage", &stores.usage),
        ] {
            pre_dumps.push((name, dump_db(path).await));
        }

        let (code, report, stderr) = migrate(&args_for_three(&stores, backup_dir)).await;
        assert_eq!(code, 0, "{report} {stderr}");
        assert_eq!(report["ok"], json!(true), "{report}");
        let expected_dir = backup_dir
            .map(Path::to_path_buf)
            .unwrap_or_else(|| group1.clone());
        for (name, path, pre_dump) in [
            ("registry", &stores.registry, &pre_dumps[0].1),
            ("keys", &stores.keys, &pre_dumps[1].1),
            ("usage", &stores.usage, &pre_dumps[2].1),
        ] {
            let store = report_store(&report, name);
            assert_eq!(store["ok"], json!(true), "{store}");
            let backup = store["backup"].as_str().expect("报告缺备份路径");
            let backup_path = Path::new(backup);
            let parent = backup_path.parent().expect("备份路径有父目录");
            let expected_parent = if backup_dir.is_some() {
                expected_dir.as_path()
            } else {
                path.parent().expect("库文件有父目录")
            };
            assert_eq!(parent, expected_parent, "{name} 备份位置不对：{backup}");
            let file_name = backup_path
                .file_name()
                .expect("备份文件名")
                .to_string_lossy();
            let db_name = path.file_name().expect("库文件名").to_string_lossy();
            assert!(
                file_name.starts_with(&format!("{db_name}.bak.")),
                "{name} 备份文件名应为 <库文件名>.bak.<UTC 时间戳>：{file_name}"
            );
            let bytes = std::fs::metadata(backup_path)
                .unwrap_or_else(|error| panic!("备份不存在 {backup}: {error}"))
                .len();
            assert!(bytes > 0, "备份是空文件：{backup}");
            assert_eq!(store["backup_bytes"], json!(bytes), "{store}");

            let pool = read_pool(backup_path).await;
            let integrity: String = sqlx::query_scalar("PRAGMA integrity_check")
                .fetch_one(&pool)
                .await
                .expect("备份可独立打开");
            pool.close().await;
            assert_eq!(integrity, "ok", "{name} 备份损坏：{backup}");
            assert_eq!(
                &dump_db(backup_path).await,
                pre_dump,
                "{name} 备份内容与动手前不一致"
            );
        }
    }
}

async fn assert_locked_store_blocks_everything(tag: &str, lock_sql: &str) {
    let dir = temp_dir(tag);
    let stores = derive_structure_only_stores(&dir).await;
    let backups = dir.join("backups");
    let pre_registry = dump_db(&stores.registry).await;
    let pre_keys = dump_db(&stores.keys).await;
    let pre_usage = dump_db(&stores.usage).await;
    let pre_registry_version = max_migration_version(&stores.registry).await;
    let pre_keys_version = max_migration_version(&stores.keys).await;
    let pre_usage_version = max_migration_version(&stores.usage).await;

    let mut locked = hold_lock(&stores.usage, lock_sql).await;
    let (code, report, stderr) = migrate(&args_for_three(&stores, Some(&backups))).await;
    let _ = sqlx::query("ROLLBACK").execute(&mut locked).await;
    let _ = locked.close().await;

    assert_ne!(code, 0, "库被占用时命令应失败：{report} {stderr}");
    assert_eq!(code, 4, "备份/预检失败退出码应为 4：{report} {stderr}");
    assert_eq!(report["ok"], json!(false), "{report}");
    let usage = report_store(&report, "usage");
    assert_eq!(usage["ok"], json!(false), "{usage}");
    let error = usage["error"].as_str().unwrap_or_default();
    assert!(
        error.contains("锁定") || error.contains("占用"),
        "报告应说明库被其他进程锁定或占用：{error}"
    );
    assert!(
        error.contains("一致备份"),
        "报告应说明无法取得一致备份：{error}"
    );
    assert!(
        stderr.contains("usage") && (stderr.contains("锁定") || stderr.contains("占用")),
        "标准错误也应说明占用原因：{stderr}"
    );

    assert_eq!(
        dump_db(&stores.registry).await,
        pre_registry,
        "其他库不应被修改（registry）"
    );
    assert_eq!(
        dump_db(&stores.keys).await,
        pre_keys,
        "其他库不应被修改（keys）"
    );
    assert_eq!(
        dump_db(&stores.usage).await,
        pre_usage,
        "被占用库应保持原样（usage）"
    );
    assert_eq!(
        max_migration_version(&stores.registry).await,
        pre_registry_version
    );
    assert_eq!(max_migration_version(&stores.keys).await, pre_keys_version);
    assert_eq!(
        max_migration_version(&stores.usage).await,
        pre_usage_version
    );
    assert!(
        dir_is_absent_or_empty(&backups),
        "失败时不得生成备份：{:?}",
        backup_names(&backups)
    );
}

/// AC-5：某个库被另一个进程持有写锁时整体失败、指名并说明原因，所有库与备份均不变。
#[tokio::test]
async fn write_locked_store_fails_before_any_store_changes() {
    assert_locked_store_blocks_everything("266-ac5-write", "BEGIN IMMEDIATE").await;
}

/// AC-5：某个库被另一个进程持有独占锁时同样整体失败、指名并说明原因，所有库与备份均不变。
#[tokio::test]
async fn exclusive_locked_store_fails_before_any_store_changes() {
    assert_locked_store_blocks_everything("266-ac5-exclusive", "BEGIN EXCLUSIVE").await;
}

/// AC-6：已到最新的三库重复执行是空操作：不改库、不新增备份、报告前后版本相同且步骤为空。
#[tokio::test]
async fn already_current_stores_are_a_noop_without_backups() {
    let dir = temp_dir("266-ac6");
    let stores = derive_structure_only_stores(&dir).await;
    let backups = dir.join("backups");
    let (code, report, stderr) = migrate(&args_for_three(&stores, Some(&backups))).await;
    assert_eq!(code, 0, "{report} {stderr}");
    assert_eq!(report["ok"], json!(true), "{report}");

    let before_bytes = [
        std::fs::read(&stores.registry).expect("读登记库"),
        std::fs::read(&stores.keys).expect("读身份库"),
        std::fs::read(&stores.usage).expect("读用量库"),
    ];
    let backups_before = backup_names(&backups);

    let (code, report, stderr) = migrate(&args_for_three(&stores, Some(&backups))).await;
    assert_eq!(code, 0, "{report} {stderr}");
    assert_eq!(report["ok"], json!(true), "{report}");
    for (name, path, before_bytes, latest) in [
        (
            "registry",
            &stores.registry,
            &before_bytes[0],
            REGISTRY_LATEST,
        ),
        ("keys", &stores.keys, &before_bytes[1], KEYS_LATEST),
        ("usage", &stores.usage, &before_bytes[2], USAGE_LATEST),
    ] {
        let store = report_store(&report, name);
        assert_eq!(store["ok"], json!(true), "{store}");
        assert_eq!(store["before_version"], json!(latest), "{store}");
        assert_eq!(store["after_version"], json!(latest), "{store}");
        assert!(
            store["pending"].as_array().expect("pending").is_empty(),
            "{store}"
        );
        assert!(
            store["applied"].as_array().expect("applied").is_empty(),
            "{store}"
        );
        assert!(
            store.get("backup").is_none() && store.get("backup_bytes").is_none(),
            "空操作不该报告备份：{store}"
        );
        assert_eq!(
            &std::fs::read(path).expect("读库"),
            before_bytes,
            "{name} 空操作改了库文件"
        );
    }
    assert_eq!(
        backup_names(&backups),
        backups_before,
        "空操作多出了备份文件"
    );
}

/// AC-7：预览报告前后版本与待执行步骤，不改库、不备份、不留下迁移记录。
#[tokio::test]
async fn preview_reports_target_versions_and_writes_nothing() {
    let dir = temp_dir("266-ac7");
    let stores = derive_structure_only_stores(&dir).await;
    let backups = dir.join("backups");
    let before_bytes = [
        std::fs::read(&stores.registry).expect("读登记库"),
        std::fs::read(&stores.keys).expect("读身份库"),
        std::fs::read(&stores.usage).expect("读用量库"),
    ];
    let before_versions = [
        max_migration_version(&stores.registry).await,
        max_migration_version(&stores.keys).await,
        max_migration_version(&stores.usage).await,
    ];
    let mut args = args_for_three(&stores, Some(&backups));
    args.push("--plan".into());
    let (code, report, stderr) = migrate(&args).await;
    assert_eq!(code, 0, "{report} {stderr}");
    assert_eq!(report["mode"], json!("plan"), "{report}");
    assert_eq!(report["ok"], json!(true), "{report}");

    for (name, path, bytes, before_version, target) in [
        (
            "registry",
            &stores.registry,
            &before_bytes[0],
            before_versions[0],
            REGISTRY_LATEST,
        ),
        (
            "keys",
            &stores.keys,
            &before_bytes[1],
            before_versions[1],
            KEYS_LATEST,
        ),
        (
            "usage",
            &stores.usage,
            &before_bytes[2],
            before_versions[2],
            USAGE_LATEST,
        ),
    ] {
        let store = report_store(&report, name);
        assert_eq!(store["ok"], json!(true), "{store}");
        assert_eq!(store["before_version"], json!(before_version), "{store}");
        assert_eq!(
            store["after_version"],
            json!(target),
            "预览应报告迁移后到达的目标版本：{store}"
        );
        let pending = store["pending"].as_array().expect("pending");
        assert!(!pending.is_empty(), "{store}");
        let versions: Vec<i64> = pending
            .iter()
            .map(|item| item["version"].as_i64().expect("版本"))
            .collect();
        assert_eq!(
            versions.last().copied(),
            Some(target as i64),
            "预览待执行步骤最后一项应是目标版本：{store}"
        );
        assert_eq!(
            &std::fs::read(path).expect("读库"),
            bytes,
            "{name} 预览改了库文件"
        );
        assert_eq!(
            max_migration_version(path).await,
            before_version,
            "{name} 预览留下了新迁移记录"
        );
    }
    assert!(!backups.exists(), "预览不该建备份目录");

    // 空库预览也不建迁移记录表、不改文件。
    let empty = dir.join("empty-plan.db");
    std::fs::File::create(&empty).expect("建空库");
    let empty_bytes = std::fs::read(&empty).expect("读空库");
    let empty_backups = dir.join("plan-backups");
    let (code, report, stderr) = migrate(&[
        "--keys".into(),
        empty.display().to_string(),
        "--plan".into(),
        "--backup-dir".into(),
        empty_backups.display().to_string(),
    ])
    .await;
    assert_eq!(code, 0, "{report} {stderr}");
    assert_eq!(report["stores"][0]["before_version"], json!(0));
    assert_eq!(
        report["stores"][0]["after_version"],
        json!(KEYS_LATEST),
        "{report}"
    );
    assert_eq!(
        &std::fs::read(&empty).expect("读空库"),
        &empty_bytes,
        "预览改了空库文件"
    );
    assert!(
        !table_names(&empty)
            .await
            .contains(&"schema_migrations".to_string()),
        "预览建了迁移记录表"
    );
    assert!(!empty_backups.exists(), "预览不该建备份目录");
}

/// AC-8：排在最后的库版本高于当前二进制时，在改动任何库之前整体失败，不备份、不执行。
#[tokio::test]
async fn newer_store_last_blocks_the_whole_command() {
    let dir = temp_dir("266-ac8");
    let stores = derive_structure_only_stores(&dir).await;
    exec(
        &stores.usage,
        &format!(
            "INSERT INTO schema_migrations (version, name, applied_at)
             VALUES ({}, 'from the future', '2030-01-01T00:00:00Z');",
            USAGE_LATEST + 1
        ),
    )
    .await;
    let backups = dir.join("backups");
    let before_bytes = [
        std::fs::read(&stores.registry).expect("读登记库"),
        std::fs::read(&stores.keys).expect("读身份库"),
        std::fs::read(&stores.usage).expect("读用量库"),
    ];
    let (code, report, stderr) = migrate(&args_for_three(&stores, Some(&backups))).await;
    assert_ne!(code, 0, "{report} {stderr}");
    assert_eq!(code, 4, "预检失败退出码应为 4：{report} {stderr}");
    assert_eq!(report["ok"], json!(false), "{report}");
    let usage = report_store(&report, "usage");
    assert_eq!(usage["ok"], json!(false), "{usage}");
    let error = usage["error"].as_str().unwrap_or_default();
    assert!(
        error.contains("比本二进制新") && error.contains("二进制"),
        "报告应说明该库比当前二进制新：{error}"
    );
    for (name, path, bytes) in [
        ("registry", &stores.registry, &before_bytes[0]),
        ("keys", &stores.keys, &before_bytes[1]),
        ("usage", &stores.usage, &before_bytes[2]),
    ] {
        assert_eq!(
            &std::fs::read(path).expect("读库"),
            bytes,
            "{name} 在整体拒绝前被改动"
        );
    }
    assert_eq!(max_migration_version(&stores.registry).await, 7);
    assert_eq!(max_migration_version(&stores.keys).await, 9);
    assert_eq!(
        max_migration_version(&stores.usage).await,
        (USAGE_LATEST + 1) as i64
    );
    assert!(
        dir_is_absent_or_empty(&backups),
        "整体拒绝前不得生成备份：{:?}",
        backup_names(&backups)
    );
}

/// AC-9：排在最后的库路径不存在时，在改动任何库之前整体失败，不创建文件、不备份。
#[tokio::test]
async fn missing_store_last_is_reported_and_not_created() {
    let dir = temp_dir("266-ac9");
    let stores = derive_structure_only_stores(&dir).await;
    std::fs::remove_file(&stores.usage).expect("删用量库造缺失");
    let backups = dir.join("backups");
    let before_registry = std::fs::read(&stores.registry).expect("读登记库");
    let before_keys = std::fs::read(&stores.keys).expect("读身份库");
    let (code, report, stderr) = migrate(&args_for_three(&stores, Some(&backups))).await;
    assert_ne!(code, 0, "{report} {stderr}");
    assert_eq!(code, 4, "预检失败退出码应为 4：{report} {stderr}");
    assert_eq!(report["ok"], json!(false), "{report}");
    let usage = report_store(&report, "usage");
    assert_eq!(usage["ok"], json!(false), "{usage}");
    let error = usage["error"].as_str().unwrap_or_default();
    assert!(
        error.contains("库文件不存在"),
        "报告应指出库文件不存在：{error}"
    );
    assert!(
        !stores.usage.exists(),
        "不该在指定路径创建空库文件：{}",
        stores.usage.display()
    );
    assert_eq!(
        &std::fs::read(&stores.registry).expect("读登记库"),
        &before_registry,
        "其他库不应被修改（registry）"
    );
    assert_eq!(
        &std::fs::read(&stores.keys).expect("读身份库"),
        &before_keys,
        "其他库不应被修改（keys）"
    );
    assert_eq!(max_migration_version(&stores.registry).await, 7);
    assert_eq!(max_migration_version(&stores.keys).await, 9);
    assert!(
        dir_is_absent_or_empty(&backups),
        "整体拒绝前不得生成备份：{:?}",
        backup_names(&backups)
    );
}

/// AC-10：同一个已存在文件用两种写法指定给两个库时，在打开任何库与备份之前拒绝。
#[tokio::test]
async fn duplicate_store_with_two_spellings_is_refused_before_touching_others() {
    let dir = temp_dir("266-ac10");
    let stores = derive_structure_only_stores(&dir).await;
    let backups = dir.join("backups");
    let before_registry = std::fs::read(&stores.registry).expect("读登记库");
    let before_dup = std::fs::read(&stores.keys).expect("读重复库");
    let same_file_other_spelling = dir.join(".").join("keys.db");
    let args = vec![
        "--registry".into(),
        stores.registry.display().to_string(),
        "--keys".into(),
        stores.keys.display().to_string(),
        "--usage".into(),
        same_file_other_spelling.display().to_string(),
        "--backup-dir".into(),
        backups.display().to_string(),
    ];
    let (code, report, stderr) = migrate(&args).await;
    assert_eq!(
        code, 2,
        "重复库属于参数错误，退出码应为 2：{report} {stderr}"
    );
    assert!(
        stderr.contains("同一个库"),
        "应指出同一个库被重复指定：{stderr}"
    );
    assert_eq!(
        &std::fs::read(&stores.registry).expect("读登记库"),
        &before_registry,
        "重复库拒绝前改了排在前面而且有效的库"
    );
    assert_eq!(
        &std::fs::read(&stores.keys).expect("读重复库"),
        &before_dup,
        "重复库拒绝前改了被重复指定的库"
    );
    assert_eq!(max_migration_version(&stores.registry).await, 7);
    assert_eq!(max_migration_version(&stores.keys).await, 9);
    assert!(
        dir_is_absent_or_empty(&backups),
        "重复库拒绝前不得生成备份：{:?}",
        backup_names(&backups)
    );
}

// ─── #267 迁移失败还原与中断恢复 ─────────────────────────────────────────────

async fn exec_one(path: &Path, sql: &str) {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("打开库");
    sqlx::query(sqlx::AssertSqlSafe(sql))
        .execute(&pool)
        .await
        .unwrap_or_else(|error| panic!("执行 SQL 失败：{error}\n{sql}"));
    pool.close().await;
}

/// 在版本记录插入时强制失败，用来在真实迁移步骤上稳定触发单库失败与还原路径。
async fn fail_version_on_record_insert(path: &Path, version: i32, label: &str) {
    exec_one(
        path,
        &format!(
            "CREATE TRIGGER fail_schema_migrations_{label}_{version} \
             BEFORE INSERT ON schema_migrations \
             WHEN NEW.version = {version} \
             BEGIN SELECT RAISE(ABORT, 'forced {label} migration failure'); END"
        ),
    )
    .await;
}

async fn assert_integrity(path: &Path) {
    let pool = read_pool(path).await;
    let result: String = sqlx::query_scalar("PRAGMA integrity_check")
        .fetch_one(&pool)
        .await
        .expect("完整性检查");
    pool.close().await;
    assert_eq!(result, "ok", "库损坏：{}", path.display());
}

fn applied_versions_of(store: &Value) -> Vec<i64> {
    store["applied"]
        .as_array()
        .expect("applied")
        .iter()
        .map(|item| item["version"].as_i64().expect("版本"))
        .collect()
}

fn assert_failed_report(
    store: &Value,
    before: i64,
    applied: &[i64],
    failed_version: i32,
    step_name: &str,
    restored_to: i64,
    must_mention_undo: bool,
) {
    assert_eq!(store["ok"], json!(false), "{store}");
    assert_eq!(store["before_version"], json!(before), "{store}");
    assert_eq!(store["after_version"], json!(restored_to), "{store}");
    assert_eq!(applied_versions_of(store), applied, "{store}");
    let backup = store["backup"].as_str().expect("失败库报告缺备份路径");
    let error = store["error"].as_str().unwrap_or_default();
    assert!(
        error.contains(&failed_version.to_string()),
        "失败报告应写明失败步骤版本号 {failed_version}：{error}"
    );
    assert!(
        error.contains(step_name),
        "失败报告应写明失败步骤名称「{step_name}」：{error}"
    );
    assert!(
        error.contains(&format!("第 {restored_to} 版")),
        "失败报告应写明已还原到第 {restored_to} 版：{error}"
    );
    assert!(
        error.contains(backup),
        "失败报告应写明所用的备份路径 {backup}：{error}"
    );
    assert!(error.contains("还原"), "失败报告应说明已还原：{error}");
    if must_mention_undo {
        assert!(
            error.contains("撤销"),
            "失败报告应写明已提交步骤随整库还原撤销：{error}"
        );
    }
}

async fn assert_backup_matches(path: &Path, expected_dump: &str) {
    assert_integrity(path).await;
    assert_eq!(
        &dump_db(path).await,
        expected_dump,
        "备份内容应保持动手前快照不变：{}",
        path.display()
    );
}

/// AC-1：登记库某版本步骤失败，整库还原到动手前，报告写清库、失败步骤、还原版本与备份路径。
#[tokio::test]
async fn registry_step_failure_restores_store_and_reports_step_and_backup() {
    let dir = temp_dir("267-ac1-registry");
    let stores = derive_structure_only_stores(&dir).await;
    insert_sample_rows(&stores).await;
    let backups = dir.join("backups");
    let pre_dump = dump_db(&stores.registry).await;
    let pre_schema = structure_signature(&stores.registry).await;
    let pre_version = max_migration_version(&stores.registry).await;
    fail_version_on_record_insert(&stores.registry, 11, "registry").await;

    let (code, report, stderr) = migrate(&[
        "--registry".into(),
        stores.registry.display().to_string(),
        "--backup-dir".into(),
        backups.display().to_string(),
    ])
    .await;
    assert_eq!(code, 4, "{report} {stderr}");
    assert_eq!(report["ok"], json!(false), "{report}");
    let store = report_store(&report, "registry");
    assert_failed_report(
        store,
        7,
        &[8, 9, 10],
        11,
        "remove customer quota scope",
        7,
        true,
    );
    assert!(
        stderr.lines().any(|line| line.starts_with("registry:")),
        "标准错误应逐行输出失败库与原因：{stderr}"
    );
    let backup = store["backup"].as_str().expect("备份路径");
    assert_backup_matches(Path::new(backup), &pre_dump).await;
    assert_eq!(max_migration_version(&stores.registry).await, pre_version);
    assert_eq!(
        dump_db(&stores.registry).await,
        pre_dump,
        "失败库内容、结构与版本记录应与动手前一致"
    );
    assert_eq!(structure_signature(&stores.registry).await, pre_schema);
    assert_integrity(&stores.registry).await;
}

/// AC-1：身份库某版本步骤失败，整库还原到动手前，报告写清库、失败步骤、还原版本与备份路径。
#[tokio::test]
async fn keys_step_failure_restores_store_and_reports_step_and_backup() {
    let dir = temp_dir("267-ac1-keys");
    let stores = derive_structure_only_stores(&dir).await;
    insert_sample_rows(&stores).await;
    let backups = dir.join("backups");
    let pre_dump = dump_db(&stores.keys).await;
    let pre_schema = structure_signature(&stores.keys).await;
    let pre_version = max_migration_version(&stores.keys).await;
    fail_version_on_record_insert(&stores.keys, 13, "keys").await;

    let (code, report, stderr) = migrate(&[
        "--keys".into(),
        stores.keys.display().to_string(),
        "--backup-dir".into(),
        backups.display().to_string(),
    ])
    .await;
    assert_eq!(code, 4, "{report} {stderr}");
    assert_eq!(report["ok"], json!(false), "{report}");
    let store = report_store(&report, "keys");
    assert_failed_report(store, 9, &[10, 11, 12], 13, "virtual key alias", 9, true);
    assert!(
        stderr.lines().any(|line| line.starts_with("keys:")),
        "标准错误应逐行输出失败库与原因：{stderr}"
    );
    let backup = store["backup"].as_str().expect("备份路径");
    assert_backup_matches(Path::new(backup), &pre_dump).await;
    assert_eq!(max_migration_version(&stores.keys).await, pre_version);
    assert_eq!(
        dump_db(&stores.keys).await,
        pre_dump,
        "失败库内容、结构与版本记录应与动手前一致"
    );
    assert_eq!(structure_signature(&stores.keys).await, pre_schema);
    assert_integrity(&stores.keys).await;
}

/// AC-1：用量库迁移版本步骤失败，整库还原到动手前，报告写清库、失败步骤、还原版本与备份路径。
#[tokio::test]
async fn usage_step_failure_restores_store_and_reports_step_and_backup() {
    let dir = temp_dir("267-ac1-usage");
    let stores = derive_structure_only_stores(&dir).await;
    insert_sample_rows(&stores).await;
    let backups = dir.join("backups");
    let pre_dump = dump_db(&stores.usage).await;
    let pre_schema = structure_signature(&stores.usage).await;
    let pre_version = max_migration_version(&stores.usage).await;
    fail_version_on_record_insert(&stores.usage, 7, "usage").await;

    let (code, report, stderr) = migrate(&[
        "--usage".into(),
        stores.usage.display().to_string(),
        "--backup-dir".into(),
        backups.display().to_string(),
    ])
    .await;
    assert_eq!(code, 4, "{report} {stderr}");
    assert_eq!(report["ok"], json!(false), "{report}");
    let store = report_store(&report, "usage");
    assert_failed_report(
        store,
        6,
        &[],
        7,
        "rejected requests organization attribution",
        6,
        false,
    );
    assert!(
        stderr.lines().any(|line| line.starts_with("usage:")),
        "标准错误应逐行输出失败库与原因：{stderr}"
    );
    let backup = store["backup"].as_str().expect("备份路径");
    assert_backup_matches(Path::new(backup), &pre_dump).await;
    assert_eq!(max_migration_version(&stores.usage).await, pre_version);
    assert_eq!(
        dump_db(&stores.usage).await,
        pre_dump,
        "失败库内容、结构与版本记录应与动手前一致"
    );
    assert_eq!(structure_signature(&stores.usage).await, pre_schema);
    assert_integrity(&stores.usage).await;
}

/// AC-1：用量库最后收尾步骤失败，整库还原到动手前，报告写明收尾步骤、还原版本与备份路径。
#[tokio::test]
async fn usage_finalize_failure_restores_store_and_reports_finalize_step() {
    let dir = temp_dir("267-ac1-usage-finalize");
    let stores = derive_structure_only_stores(&dir).await;
    insert_sample_rows(&stores).await;
    let backups = dir.join("backups");
    // 去掉已记录的偏移，让收尾必须写 usage_meta；再让每次写 usage_meta 都失败。
    exec(
        &stores.usage,
        "DELETE FROM usage_meta WHERE key = 'day_offset_minutes';",
    )
    .await;
    exec_one(
        &stores.usage,
        "CREATE TRIGGER fail_usage_meta BEFORE INSERT ON usage_meta \
         BEGIN SELECT RAISE(ABORT, 'forced finalize failure'); END",
    )
    .await;
    let pre_dump = dump_db(&stores.usage).await;
    let pre_schema = structure_signature(&stores.usage).await;
    let pre_version = max_migration_version(&stores.usage).await;

    let (code, report, stderr) = migrate(&[
        "--usage".into(),
        stores.usage.display().to_string(),
        "--backup-dir".into(),
        backups.display().to_string(),
    ])
    .await;
    assert_eq!(code, 4, "{report} {stderr}");
    assert_eq!(report["ok"], json!(false), "{report}");
    let store = report_store(&report, "usage");
    assert_eq!(store["ok"], json!(false), "{store}");
    assert_eq!(store["before_version"], json!(6), "{store}");
    assert_eq!(store["after_version"], json!(6), "{store}");
    assert_eq!(
        applied_versions_of(store),
        (7..=USAGE_LATEST as i64 - 1).collect::<Vec<_>>(),
        "收尾只在最后一版事务里：已提交的前序版本随整库还原到动手前：{store}"
    );
    let backup = store["backup"].as_str().expect("失败库报告缺备份路径");
    let error = store["error"].as_str().unwrap_or_default();
    assert!(
        error.contains("收尾"),
        "失败报告应写明失败在收尾步骤：{error}"
    );
    assert!(
        error.contains("第 6 版"),
        "失败报告应写明已还原到第 6 版：{error}"
    );
    assert!(
        error.contains(backup),
        "失败报告应写明备份路径 {backup}：{error}"
    );
    assert!(error.contains("还原"), "失败报告应说明已还原：{error}");
    assert!(
        stderr.lines().any(|line| line.starts_with("usage:")),
        "标准错误应逐行输出失败库与原因：{stderr}"
    );
    assert_backup_matches(Path::new(backup), &pre_dump).await;
    assert_eq!(max_migration_version(&stores.usage).await, pre_version);
    assert_eq!(
        dump_db(&stores.usage).await,
        pre_dump,
        "收尾失败后库内容、结构与版本记录应与动手前一致"
    );
    assert_eq!(structure_signature(&stores.usage).await, pre_schema);
    assert_integrity(&stores.usage).await;
}

/// AC-2：一条命令指定两个库，前一个成功、后一个步骤失败，报告逐库分开且成功库不回滚、备份不变。
#[tokio::test]
async fn two_store_migration_failure_reports_each_store_separately() {
    let dir = temp_dir("267-ac2");
    let stores = derive_structure_only_stores(&dir).await;
    insert_sample_rows(&stores).await;
    let backups = dir.join("backups");
    let pre_registry_dump = dump_db(&stores.registry).await;
    let pre_keys_dump = dump_db(&stores.keys).await;
    let pre_keys_schema = structure_signature(&stores.keys).await;
    fail_version_on_record_insert(&stores.keys, 13, "keys_ac2").await;

    let (code, report, stderr) = migrate(&[
        "--registry".into(),
        stores.registry.display().to_string(),
        "--keys".into(),
        stores.keys.display().to_string(),
        "--backup-dir".into(),
        backups.display().to_string(),
    ])
    .await;
    assert_eq!(code, 4, "{report} {stderr}");
    assert_eq!(report["ok"], json!(false), "{report}");
    assert_eq!(report["exit_code"], json!(4), "{report}");
    let entries = report["stores"].as_array().expect("stores 是数组");
    assert_eq!(entries.len(), 2, "{report}");
    assert_eq!(entries[0]["store"], json!("registry"), "{report}");
    assert_eq!(entries[1]["store"], json!("keys"), "{report}");

    let registry = report_store(&report, "registry");
    assert_eq!(registry["ok"], json!(true), "{registry}");
    assert_eq!(registry["before_version"], json!(7), "{registry}");
    assert_eq!(registry["after_version"], json!(13), "{registry}");
    assert_eq!(
        applied_versions_of(registry),
        vec![8, 9, 10, 11, 12, 13],
        "{registry}"
    );
    let registry_backup = registry["backup"].as_str().expect("成功库备份路径");
    let registry_backup_bytes = registry["backup_bytes"].as_u64().expect("备份大小");
    assert_eq!(
        std::fs::metadata(registry_backup)
            .expect("成功库备份存在")
            .len(),
        registry_backup_bytes
    );
    assert_backup_matches(Path::new(registry_backup), &pre_registry_dump).await;
    let reference_registry = dir.join("_reference/registry.db");
    assert_eq!(
        structure_signature(&stores.registry).await,
        structure_signature(&reference_registry).await,
        "成功库应保持迁移后的最新结构"
    );
    assert_eq!(max_migration_version(&stores.registry).await, 13);

    let keys = report_store(&report, "keys");
    assert_failed_report(keys, 9, &[10, 11, 12], 13, "virtual key alias", 9, true);
    let keys_backup = keys["backup"].as_str().expect("失败库备份路径");
    let keys_backup_bytes = keys["backup_bytes"].as_u64().expect("备份大小");
    assert_eq!(
        std::fs::metadata(keys_backup)
            .expect("失败库备份存在")
            .len(),
        keys_backup_bytes
    );
    assert_backup_matches(Path::new(keys_backup), &pre_keys_dump).await;
    assert!(
        stderr.lines().any(|line| line.starts_with("keys:")),
        "标准错误应输出失败库及其原因：{stderr}"
    );
    assert!(
        !stderr.lines().any(|line| line.starts_with("registry:")),
        "成功库不应出现在标准错误失败行中：{stderr}"
    );
    assert_eq!(max_migration_version(&stores.keys).await, 9);
    assert_eq!(
        dump_db(&stores.keys).await,
        pre_keys_dump,
        "失败库应整库还原到动手前"
    );
    assert_eq!(structure_signature(&stores.keys).await, pre_keys_schema);
    assert_integrity(&stores.keys).await;
}

/// AC-2：中间库失败并还原后继续处理后面的库，其余库各自成功且备份分开写明。
#[tokio::test]
async fn failed_store_does_not_stop_later_stores_in_same_command() {
    let dir = temp_dir("267-ac2-continue");
    let stores = derive_structure_only_stores(&dir).await;
    insert_sample_rows(&stores).await;
    let backups = dir.join("backups");
    let pre_registry_dump = dump_db(&stores.registry).await;
    let pre_keys_dump = dump_db(&stores.keys).await;
    let pre_usage_dump = dump_db(&stores.usage).await;
    fail_version_on_record_insert(&stores.keys, 13, "keys_continue").await;

    let (code, report, stderr) = migrate(&args_for_three(&stores, Some(&backups))).await;
    assert_eq!(code, 4, "{report} {stderr}");
    assert_eq!(report["ok"], json!(false), "{report}");
    let entries = report["stores"].as_array().expect("stores 是数组");
    assert_eq!(entries.len(), 3, "{report}");
    assert_eq!(
        entries
            .iter()
            .map(|entry| entry["store"].clone())
            .collect::<Vec<_>>(),
        vec![json!("registry"), json!("keys"), json!("usage")],
        "报告应保留每个库的独立条目：{report}"
    );

    let registry = report_store(&report, "registry");
    assert_eq!(registry["ok"], json!(true), "{registry}");
    assert_eq!(registry["before_version"], json!(7), "{registry}");
    assert_eq!(registry["after_version"], json!(13), "{registry}");
    assert_eq!(applied_versions_of(registry), vec![8, 9, 10, 11, 12, 13]);
    assert_backup_matches(
        Path::new(registry["backup"].as_str().expect("registry 备份")),
        &pre_registry_dump,
    )
    .await;

    let keys = report_store(&report, "keys");
    assert_failed_report(keys, 9, &[10, 11, 12], 13, "virtual key alias", 9, true);
    assert_backup_matches(
        Path::new(keys["backup"].as_str().expect("keys 备份")),
        &pre_keys_dump,
    )
    .await;
    assert_eq!(dump_db(&stores.keys).await, pre_keys_dump);

    let usage = report_store(&report, "usage");
    assert_eq!(usage["ok"], json!(true), "{usage}");
    assert_eq!(usage["before_version"], json!(6), "{usage}");
    assert_eq!(usage["after_version"], json!(10), "{usage}");
    assert_eq!(applied_versions_of(usage), vec![7, 8, 9, 10], "{usage}");
    assert_backup_matches(
        Path::new(usage["backup"].as_str().expect("usage 备份")),
        &pre_usage_dump,
    )
    .await;
    assert_eq!(
        structure_signature(&stores.usage).await,
        structure_signature(&dir.join("_reference/usage.db")).await,
        "失败库后面的库仍应完成迁移"
    );
    assert_eq!(max_migration_version(&stores.usage).await, 10);
    assert!(
        stderr.lines().any(|line| line.starts_with("keys:")),
        "标准错误应输出失败库及其原因：{stderr}"
    );
    assert!(
        !stderr
            .lines()
            .any(|line| line.starts_with("registry:") || line.starts_with("usage:")),
        "成功库不应出现在标准错误失败行中：{stderr}"
    );
}

/// #267 约束：正常构建的二进制不读测试中断开关、不带中断点，不受测试中断环境变量影响。
#[tokio::test]
async fn built_binary_has_no_test_interrupt_hook() {
    let dir = temp_dir("267-no-hook");
    let stores = derive_structure_only_stores(&dir).await;
    let backups = dir.join("backups");
    let ready = dir.join("hook-ready");
    let mut command = tokio::process::Command::new(gateway_bin());
    command
        .arg("admin")
        .arg("migrate")
        .args(args_for_three(&stores, Some(&backups)))
        .env("AIGATEWAY_MIGRATE_TEST_HOOK", "after_backup")
        .env("AIGATEWAY_MIGRATE_TEST_READY", &ready)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let out = tokio::time::timeout(std::time::Duration::from_secs(15), command.output())
        .await
        .expect("构建产物不应被测试中断钩子挡住：中断点只能编进测试构建")
        .expect("跑 admin migrate");
    let code = out.status.code().unwrap_or(-1);
    let report: Value = serde_json::from_slice(&out.stdout).unwrap_or(Value::Null);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(code, 0, "{report} {stderr}");
    assert_eq!(report["ok"], json!(true), "{report}");
    assert!(
        !ready.exists(),
        "构建产物读取了测试中断环境变量并停在中断点"
    );
}

// ─── #268 旧身份数据迁移与清退 ───────────────────────────────────────────────

type IdentityAttributionRow = (String, Option<String>, Option<String>, Option<String>);
type MissingSubjectKeyRow = (
    String,
    Option<String>,
    Option<String>,
    Option<String>,
    Option<String>,
);
type DailySummaryRow = (String, String, String, i64, i64, i64, i64, i64, i64, i64);

const LEGACY_KEYS_V6: &str = r#"
CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL);
INSERT INTO schema_migrations VALUES
  (1, 'core tables', '2026-01-01T00:00:00Z'),
  (2, 'display names', '2026-01-01T00:00:00Z'),
  (3, 'key attribution columns', '2026-01-01T00:00:00Z'),
  (4, 'key issuance columns', '2026-01-01T00:00:00Z'),
  (5, 'attribution dictionary and cost center', '2026-01-01T00:00:00Z'),
  (6, 'contacts and key model visibility', '2026-01-01T00:00:00Z');
CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, name TEXT, cost_center TEXT, contact_name TEXT, contact_email TEXT);
CREATE TABLE subjects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, org_id TEXT NOT NULL, enabled INTEGER NOT NULL, name TEXT);
CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT, allowed_models TEXT);
CREATE TABLE dictionary_entries (kind TEXT NOT NULL CHECK(kind IN ('project', 'application', 'tool')), id TEXT NOT NULL, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, PRIMARY KEY (kind, id));
"#;

const NEW_MODEL_TABLES_V7: &str = r#"
CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'internal', login_name TEXT, display_name TEXT, password_hash TEXT, enabled INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'active', must_change_password INTEGER NOT NULL DEFAULT 0, user_role TEXT, budget_id TEXT, spend_micros INTEGER NOT NULL DEFAULT 0, last_login_at TEXT, name TEXT, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT);
CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL DEFAULT 'org_member', enabled INTEGER NOT NULL DEFAULT 1, spend_micros INTEGER NOT NULL DEFAULT 0, budget_id TEXT, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT, PRIMARY KEY (user_id, organization_id));
CREATE INDEX idx_org_memberships_org ON organization_memberships(organization_id);
CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1, budget_id TEXT, spend_micros INTEGER NOT NULL DEFAULT 0, models TEXT, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT);
CREATE INDEX idx_teams_org ON teams(organization_id);
CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user', enabled INTEGER NOT NULL DEFAULT 1, spend_micros INTEGER NOT NULL DEFAULT 0, budget_id TEXT, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT, PRIMARY KEY (team_id, user_id));
CREATE INDEX idx_team_memberships_user ON team_memberships(user_id);
CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1, budget_id TEXT, spend_micros INTEGER NOT NULL DEFAULT 0, models TEXT, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT);
CREATE INDEX idx_projects_team ON projects(team_id);
CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL DEFAULT 1, kill_switch INTEGER NOT NULL DEFAULT 0, metadata TEXT, prompt TEXT, budget_id TEXT, spend_micros INTEGER NOT NULL DEFAULT 0, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT);
"#;

const ADD_V7_KEY_COLUMNS: &str = r#"
ALTER TABLE virtual_keys ADD COLUMN user_id TEXT;
ALTER TABLE virtual_keys ADD COLUMN organization_id TEXT;
ALTER TABLE virtual_keys ADD COLUMN team_id TEXT;
ALTER TABLE virtual_keys ADD COLUMN project_id TEXT;
ALTER TABLE virtual_keys ADD COLUMN agent_id TEXT;
ALTER TABLE virtual_keys ADD COLUMN is_service_account INTEGER NOT NULL DEFAULT 0;
ALTER TABLE virtual_keys ADD COLUMN metadata TEXT;
"#;

const USAGE_DAILY_V5: &str = r#"
CREATE TABLE usage_daily (
  day TEXT NOT NULL, org_id TEXT NOT NULL, org_kind TEXT NOT NULL, project_id TEXT NOT NULL,
  application_id TEXT NOT NULL, virtual_key_id TEXT NOT NULL, model TEXT NOT NULL, provider TEXT NOT NULL,
  endpoint_id TEXT NOT NULL, status_code INTEGER NOT NULL, calls INTEGER NOT NULL, failed INTEGER NOT NULL,
  rejected INTEGER NOT NULL, tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL,
  cached_tokens INTEGER NOT NULL, not_captured INTEGER NOT NULL, last_ts TEXT NOT NULL,
  user_id TEXT NOT NULL DEFAULT '', team_id TEXT NOT NULL DEFAULT '', agent_id TEXT NOT NULL DEFAULT '',
  customer_id TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id, user_id, team_id, agent_id, customer_id, model, provider, endpoint_id, status_code)
)"#;

fn sha256_hex(value: &str) -> String {
    Sha256::digest(value.as_bytes())
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

async fn create_legacy_keys_v6(path: &Path) {
    std::fs::File::create(path).expect("建旧身份库文件");
    exec(path, LEGACY_KEYS_V6).await;
}

async fn create_keys_v8_with_manual_columns(path: &Path) {
    create_legacy_keys_v6(path).await;
    exec(path, NEW_MODEL_TABLES_V7).await;
    exec(
        path,
        &format!(
            "INSERT INTO schema_migrations VALUES
               (7, 'identity model: users, memberships, teams, projects, agents, customers', '2026-01-01T00:00:00Z'),
               (8, 'backfill org memberships for migrated subjects', '2026-01-01T00:00:00Z');
             {ADD_V7_KEY_COLUMNS}
             ALTER TABLE virtual_keys ADD COLUMN blocked INTEGER NOT NULL DEFAULT 0;
             ALTER TABLE virtual_keys ADD COLUMN key_alias TEXT;
             ALTER TABLE virtual_keys ADD COLUMN manual_note TEXT;"
        ),
    )
    .await;
}

async fn create_usage_v4_with_customer_column(dir: &Path, tag: &str) -> PathBuf {
    let path = dir.join(format!("usage-{tag}.db"));
    std::fs::File::create(&path).expect("建用量样本文件");
    let (code, report, stderr) = migrate(&["--usage".into(), path.display().to_string()]).await;
    assert_eq!(code, 0, "造用量参考库失败：{report} {stderr}");
    exec(
        &path,
        &format!(
            "DELETE FROM schema_migrations WHERE version > 4;
             DROP TABLE usage_daily;
             {USAGE_DAILY_V5};
             ALTER TABLE usage_events DROP COLUMN user_id;
             ALTER TABLE usage_events DROP COLUMN team_id;
             ALTER TABLE usage_events DROP COLUMN agent_id;
             ALTER TABLE usage_events DROP COLUMN mcp_tool_calls;
             ALTER TABLE usage_events DROP COLUMN mcp_rounds;
             ALTER TABLE usage_events DROP COLUMN upstream_attempts;
             ALTER TABLE usage_events DROP COLUMN circuit_probe;
             ALTER TABLE usage_events DROP COLUMN key_type;
             ALTER TABLE usage_events DROP COLUMN key_project_id;
             DROP TABLE mcp_tool_calls;
             ALTER TABLE usage_events ADD COLUMN customer_id TEXT;
             ALTER TABLE rejected_requests DROP COLUMN organization_id;"
        ),
    )
    .await;
    path
}

async fn create_usage_v5(dir: &Path, tag: &str) -> PathBuf {
    let path = dir.join(format!("usage-{tag}.db"));
    std::fs::File::create(&path).expect("建用量样本文件");
    let (code, report, stderr) = migrate(&["--usage".into(), path.display().to_string()]).await;
    assert_eq!(code, 0, "造用量参考库失败：{report} {stderr}");
    exec(
        &path,
        &format!(
            "DELETE FROM schema_migrations WHERE version > 5;
             ALTER TABLE usage_events DROP COLUMN upstream_attempts;
             ALTER TABLE usage_events DROP COLUMN circuit_probe;
             ALTER TABLE usage_events DROP COLUMN key_type;
             ALTER TABLE usage_events DROP COLUMN key_project_id;
             ALTER TABLE usage_events ADD COLUMN customer_id TEXT;
             ALTER TABLE rejected_requests DROP COLUMN organization_id;
             DROP TABLE usage_daily;
             {USAGE_DAILY_V5};"
        ),
    )
    .await;
    path
}

async fn create_registry_v10(path: &Path, offset: &str, extra_sql: &str) {
    std::fs::File::create(path).expect("建登记库文件");
    exec(
        path,
        &format!(
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL);
             INSERT INTO schema_migrations VALUES
               (1, 'core tables', '2026-01-01T00:00:00Z'),
               (2, 'display columns', '2026-01-01T00:00:00Z'),
               (3, 'audit table', '2026-01-01T00:00:00Z'),
               (4, 'provider catalog & credentials', '2026-01-01T00:00:00Z'),
               (5, 'settings', '2026-01-01T00:00:00Z'),
               (6, 'model prices', '2026-01-01T00:00:00Z'),
               (7, 'remove model prices', '2026-01-01T00:00:00Z'),
               (8, 'model catalog, visibility and quotas', '2026-01-01T00:00:00Z'),
               (9, 'quota scopes for identity model', '2026-01-01T00:00:00Z'),
               (10, 'quota scopes for agent and customer budgets', '2026-01-01T00:00:00Z');
             CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
             INSERT INTO settings (key, value) VALUES ('usage.day_offset', '{offset}');
             CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER, input_modalities TEXT, effort_levels TEXT, effort_default TEXT, system_prompt_update TEXT, tool_update TEXT);
             CREATE TABLE quota_policies (
               scope_kind TEXT NOT NULL CHECK(scope_kind IN ('org','team','team_member','project','user','key','agent','customer')),
               scope_id TEXT NOT NULL,
               period TEXT NOT NULL DEFAULT 'month' CHECK(period IN ('day','month','total')),
               max_amount_micros INTEGER, max_tokens INTEGER, max_requests INTEGER,
               rpm INTEGER, tpm INTEGER, concurrency INTEGER,
               limit_mode TEXT NOT NULL DEFAULT 'soft' CHECK(limit_mode IN ('soft','hard')),
               overage_action TEXT NOT NULL DEFAULT 'alert' CHECK(overage_action IN ('alert','reject','downgrade')),
               reason TEXT NOT NULL DEFAULT '', updated_by TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '',
               PRIMARY KEY (scope_kind, scope_id)
             );
             {extra_sql}"
        ),
    )
    .await;
}

async fn latest_registry_with_offset(dir: &Path, tag: &str, offset: &str) -> PathBuf {
    let path = dir.join(format!("registry-{tag}.db"));
    std::fs::File::create(&path).expect("建登记库文件");
    let (code, report, stderr) = migrate(&["--registry".into(), path.display().to_string()]).await;
    assert_eq!(code, 0, "造登记参考库失败：{report} {stderr}");
    exec(
        &path,
        &format!(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('usage.day_offset', '{offset}');"
        ),
    )
    .await;
    path
}

async fn fresh_keys_reference(dir: &Path) -> PathBuf {
    let path = dir.join(format!("keys-ref-{}.db", uuid::Uuid::new_v4().simple()));
    std::fs::File::create(&path).expect("建身份参考库文件");
    let (code, report, stderr) = migrate(&["--keys".into(), path.display().to_string()]).await;
    assert_eq!(code, 0, "造身份参考库失败：{report} {stderr}");
    path
}

async fn snapshot_table(
    path: &Path,
    table: &str,
    key_cols: &[&str],
) -> BTreeMap<String, BTreeMap<String, String>> {
    let cols = columns(path, table).await;
    assert!(!cols.is_empty(), "表 {table} 不存在");
    let quoted_table = format!("\"{}\"", table.replace('"', "\"\""));
    let selected = cols
        .iter()
        .map(|col| format!("quote(\"{}\")", col.replace('"', "\"\"")))
        .collect::<Vec<_>>()
        .join(", ");
    let pool = read_pool(path).await;
    let rows = sqlx::query(sqlx::AssertSqlSafe(format!(
        "SELECT {selected} FROM {quoted_table}"
    )))
    .fetch_all(&pool)
    .await
    .unwrap_or_else(|error| panic!("读表 {table} 快照失败：{error}"));
    pool.close().await;
    let mut out = BTreeMap::new();
    for (index, row) in rows.iter().enumerate() {
        let mut values = BTreeMap::new();
        for (col_index, col) in cols.iter().enumerate() {
            let value: String = row
                .try_get(col_index)
                .unwrap_or_else(|error| panic!("读 {table}.{col} 快照失败：{error}"));
            values.insert(col.clone(), value);
        }
        let key = key_cols
            .iter()
            .map(|key| values.get(*key).cloned().unwrap_or_default())
            .collect::<Vec<_>>()
            .join("|");
        let key = if key.is_empty() {
            format!("#{index}")
        } else {
            key
        };
        out.insert(key, values);
    }
    out
}

fn assert_rows_keep_columns(
    before: &BTreeMap<String, BTreeMap<String, String>>,
    after: &BTreeMap<String, BTreeMap<String, String>>,
    skip_columns: &[&str],
    what: &str,
) {
    assert_eq!(
        before.keys().collect::<Vec<_>>(),
        after.keys().collect::<Vec<_>>(),
        "{what}：迁移前后行集合不一致"
    );
    for (key, old_row) in before {
        let new_row = after
            .get(key)
            .unwrap_or_else(|| panic!("{what}：迁移后缺少行 {key}"));
        for (column, old_value) in old_row {
            if skip_columns.contains(&column.as_str()) {
                continue;
            }
            let new_value = new_row
                .get(column)
                .unwrap_or_else(|| panic!("{what}：行 {key} 迁移后缺列 {column}"));
            assert_eq!(
                new_value, old_value,
                "{what}：行 {key} 的列 {column} 原值被改写（{old_value} → {new_value}）"
            );
        }
    }
}

/// 归属列“为空”统一按 None 比对：设计允许空主体明细留 NULL 或空串，断言不应写死其中一种。
fn normalize_empty_text(value: Option<String>) -> Option<String> {
    value.filter(|text| !text.is_empty())
}

async fn constraint_signature(path: &Path) -> String {
    constraint_signature_skipping(path, &[]).await
}

async fn constraint_signature_skipping(path: &Path, skip_columns: &[&str]) -> String {
    let pool = read_pool(path).await;
    let tables: Vec<String> = sqlx::query_scalar(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name",
    )
    .fetch_all(&pool)
    .await
    .expect("列约束表");
    let mut lines = Vec::new();
    for table in tables {
        let quoted = format!("\"{}\"", table.replace('"', "\"\""));
        let info = sqlx::query(sqlx::AssertSqlSafe(format!("PRAGMA table_info({quoted})")))
            .fetch_all(&pool)
            .await
            .expect("读列约束");
        let mut columns: Vec<String> = info
            .iter()
            .filter(|row| {
                let name: String = row.get("name");
                !skip_columns.contains(&name.as_str())
            })
            .map(|row| {
                format!(
                    "{} type={} nn={} pk={}",
                    row.get::<String, _>("name"),
                    row.get::<String, _>("type"),
                    row.get::<i64, _>("notnull"),
                    row.get::<i64, _>("pk")
                )
            })
            .collect();
        columns.sort();
        lines.push(format!("table {table} cols {columns:?}"));
        let indexes = sqlx::query(sqlx::AssertSqlSafe(format!("PRAGMA index_list({quoted})")))
            .fetch_all(&pool)
            .await
            .expect("读索引列表");
        for index in indexes {
            let name: String = index.get("name");
            let unique: i64 = index.get("unique");
            let origin: String = index.get("origin");
            let index_quoted = format!("\"{}\"", name.replace('"', "\"\""));
            let index_rows = sqlx::query(sqlx::AssertSqlSafe(format!(
                "PRAGMA index_info({index_quoted})"
            )))
            .fetch_all(&pool)
            .await
            .expect("读索引列");
            let mut index_cols: Vec<String> = index_rows
                .iter()
                .map(|row| row.get::<Option<String>, _>("name").unwrap_or_default())
                .collect();
            index_cols.sort();
            lines.push(format!(
                "index {table} unique={unique} origin={origin} cols={index_cols:?}"
            ));
        }
        let foreign_keys = sqlx::query(sqlx::AssertSqlSafe(format!(
            "PRAGMA foreign_key_list({quoted})"
        )))
        .fetch_all(&pool)
        .await
        .expect("读外键");
        lines.push(format!("fk {table} count={}", foreign_keys.len()));
    }
    pool.close().await;
    lines.sort();
    lines.join("\n")
}

async fn statement_fails(path: &Path, sql: &str, what: &str) -> bool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("打开库执行语句");
    let failed = sqlx::query(sqlx::AssertSqlSafe(sql))
        .execute(&pool)
        .await
        .is_err();
    pool.close().await;
    if failed {
        true
    } else {
        panic!("{what}：语句本应失败却成功：{sql}");
    }
}

fn assert_report_has_no_conflict_payload(report: &Value, forbidden: &[&str]) {
    let allowed: std::collections::BTreeSet<&str> = [
        "store",
        "path",
        "before_version",
        "after_version",
        "pending",
        "applied",
        "backup",
        "backup_bytes",
        "ok",
        "error",
    ]
    .into_iter()
    .collect();
    let serialized = report.to_string();
    for value in forbidden {
        assert!(
            !serialized.contains(value),
            "冲突信息 {value} 不应出现在迁移报告：{serialized}"
        );
    }
    assert!(
        !serialized.contains("冲突"),
        "冲突信息不应出现在迁移报告：{serialized}"
    );
    for store in report["stores"].as_array().expect("stores") {
        let object = store.as_object().expect("store 是对象");
        for key in object.keys() {
            assert!(
                allowed.contains(key.as_str()),
                "迁移报告出现非既有字段 {key}（冲突不应写报告）：{store}"
            );
        }
    }
}

async fn mount_ok_upstream(upstream: &wiremock::MockServer) {
    wiremock::Mock::given(wiremock::matchers::method("POST"))
        .respond_with(wiremock::ResponseTemplate::new(200).set_body_json(json!({"ok": true})))
        .mount(upstream)
        .await;
}

async fn spawn_gateway_with_keys(keys: &Path) -> (wiremock::MockServer, TestGateway) {
    let (upstream, base) = mock_upstream().await;
    let keys_path = keys.to_string_lossy().into_owned();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys_path.as_str()),
        ],
    )
    .await;
    mount_ok_upstream(&upstream).await;
    (upstream, gw)
}

async fn post_messages_status(gw: &TestGateway, key: &str) -> u16 {
    chat_client()
        .post(format!("{}/v1/messages", gw.base))
        .header("authorization", format!("Bearer {key}"))
        .header("content-type", "application/json")
        .body(
            json!({"model":"claude-x","max_tokens":8,"messages":[{"role":"user","content":"hi"}]})
                .to_string(),
        )
        .send()
        .await
        .expect("发送 /v1/messages")
        .status()
        .as_u16()
}

/// AC-1：#268 旧身份数据迁进新模型——用户展示名、原组织启用成员关系、Agent 无成员关系、
/// 项目不带团队、老密钥归属列补齐。
#[tokio::test]
async fn legacy_identities_are_migrated_with_display_names_and_org_memberships() {
    let dir = temp_dir("268-ac1");
    let keys = dir.join("keys.db");
    create_legacy_keys_v6(&keys).await;
    exec(
        &keys,
        r#"
        INSERT INTO organizations (id, tenant_id, kind, enabled, name, cost_center, contact_name, contact_email)
        VALUES ('o1', 't1', 'internal', 1, '组织一', 'CC1', '联系人', 'contact@example.com');
        INSERT INTO subjects (id, tenant_id, kind, org_id, enabled, name) VALUES
          ('u-on', 't1', 'person', 'o1', 1, '张三'),
          ('u-off', 't1', 'person', 'o1', 0, '李四'),
          ('a-on', 't1', 'agent', 'o1', 1, '助手一'),
          ('a-off', 't1', 'agent', 'o1', 0, '助手二');
        INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled) VALUES
          ('project', 'p-legacy', 't1', '老项目', 1),
          ('project', 'p-disabled', 't1', '停用老项目', 0),
          ('application', 'app-keep', 't1', '应用一', 1),
          ('tool', 'tool-keep', 't1', '工具一', 1);
        INSERT INTO virtual_keys (id, tenant_id, subject_id, key_hash, enabled, default_project_id, note) VALUES
          ('k-person', 't1', 'u-on', 'hash-k-person', 1, 'p-legacy', '人员密钥'),
          ('k-person-disabled', 't1', 'u-off', 'hash-k-person-disabled', 1, NULL, '停用人员密钥'),
          ('k-agent', 't1', 'a-on', 'hash-k-agent', 1, NULL, 'Agent 密钥');
        "#,
    )
    .await;

    let backups = dir.join("backups");
    let (code, report, stderr) = migrate(&[
        "--keys".into(),
        keys.display().to_string(),
        "--backup-dir".into(),
        backups.display().to_string(),
    ])
    .await;
    assert_eq!(code, 0, "{report} {stderr}");
    let store = report_store(&report, "keys");
    assert_eq!(store["ok"], json!(true), "{store}");
    assert_eq!(store["before_version"], json!(6), "{store}");
    assert_eq!(store["after_version"], json!(14), "{store}");

    let pool = read_pool(&keys).await;
    for (id, tenant, enabled, status, name) in [
        ("u-on", "t1", 1_i64, "active", "张三"),
        ("u-off", "t1", 0, "disabled", "李四"),
    ] {
        let row: (String, String, i64, String, Option<String>, Option<String>) = sqlx::query_as(
            "SELECT tenant_id, kind, enabled, status, name, display_name FROM users WHERE id = ?1",
        )
        .bind(id)
        .fetch_one(&pool)
        .await
        .unwrap_or_else(|error| panic!("用户 {id} 未迁入：{error}"));
        assert_eq!(row.0, tenant, "{id}");
        assert_eq!(row.1, "internal", "{id}");
        assert_eq!(row.2, enabled, "{id}");
        assert_eq!(row.3, status, "{id}");
        assert_eq!(row.4.as_deref(), Some(name), "{id} name");
        assert_eq!(
            row.5.as_deref(),
            Some(name),
            "{id} display_name 应由 v14 从 name 回填"
        );
    }
    let agent_in_users: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM users WHERE id IN ('a-on', 'a-off')")
            .fetch_one(&pool)
            .await
            .expect("数 users");
    assert_eq!(agent_in_users, 0, "agent 不应迁入 users");

    for (id, name, enabled) in [("a-on", "助手一", 1_i64), ("a-off", "助手二", 0)] {
        let row: (String, i64) = sqlx::query_as("SELECT name, enabled FROM agents WHERE id = ?1")
            .bind(id)
            .fetch_one(&pool)
            .await
            .unwrap_or_else(|error| panic!("Agent {id} 未迁入：{error}"));
        assert_eq!(row, (name.into(), enabled), "{id}");
    }
    let person_in_agents: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM agents WHERE id IN ('u-on', 'u-off')")
            .fetch_one(&pool)
            .await
            .expect("数 agents");
    assert_eq!(person_in_agents, 0, "person 不应迁入 agents");

    let memberships: Vec<(String, String, String, i64)> = sqlx::query_as(
        "SELECT user_id, organization_id, user_role, enabled FROM organization_memberships ORDER BY user_id",
    )
    .fetch_all(&pool)
    .await
    .expect("读成员关系");
    assert_eq!(
        memberships,
        vec![
            ("u-off".into(), "o1".into(), "org_member".into(), 0),
            ("u-on".into(), "o1".into(), "org_member".into(), 1),
        ],
        "启用状态随旧主体，agent 不补成员关系"
    );

    for (id, name, enabled) in [
        ("p-legacy", "老项目", 1_i64),
        ("p-disabled", "停用老项目", 0),
    ] {
        let row: (String, String, Option<String>, i64) =
            sqlx::query_as("SELECT tenant_id, name, team_id, enabled FROM projects WHERE id = ?1")
                .bind(id)
                .fetch_one(&pool)
                .await
                .unwrap_or_else(|error| panic!("项目 {id} 未迁入：{error}"));
        assert_eq!(row, ("t1".into(), name.into(), None, enabled), "{id}");
    }
    let non_project_in_projects: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM projects WHERE id IN ('app-keep', 'tool-keep')")
            .fetch_one(&pool)
            .await
            .expect("数 projects");
    assert_eq!(
        non_project_in_projects, 0,
        "非 project 字典行不应进 projects"
    );
    let team_count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM teams")
        .fetch_one(&pool)
        .await
        .expect("数 teams");
    let team_member_count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM team_memberships")
        .fetch_one(&pool)
        .await
        .expect("数 team_memberships");
    assert_eq!(team_count, 0, "迁移不应新建团队");
    assert_eq!(team_member_count, 0, "迁移不应补团队关系");

    let k_person: (Option<String>, Option<String>, Option<String>, Option<String>) = sqlx::query_as(
        "SELECT user_id, organization_id, agent_id, team_id FROM virtual_keys WHERE id = 'k-person'",
    )
    .fetch_one(&pool)
    .await
    .expect("读 k-person");
    assert_eq!(
        k_person,
        (Some("u-on".into()), Some("o1".into()), None, None),
        "人员密钥归原主体与原组织，无团队"
    );
    let k_disabled: (Option<String>, Option<String>) = sqlx::query_as(
        "SELECT user_id, organization_id FROM virtual_keys WHERE id = 'k-person-disabled'",
    )
    .fetch_one(&pool)
    .await
    .expect("读 k-person-disabled");
    assert_eq!(k_disabled, (Some("u-off".into()), Some("o1".into())));
    let k_agent: (Option<String>, Option<String>, Option<String>) = sqlx::query_as(
        "SELECT user_id, agent_id, organization_id FROM virtual_keys WHERE id = 'k-agent'",
    )
    .fetch_one(&pool)
    .await
    .expect("读 k-agent");
    assert_eq!(k_agent, (None, Some("a-on".into()), Some("o1".into())));
    pool.close().await;

    let tables = table_names(&keys).await;
    assert!(
        !tables.contains(&"subjects".to_string()),
        "v9 应删旧 subjects 表：{tables:?}"
    );
    let pool = read_pool(&keys).await;
    let project_dict: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM dictionary_entries WHERE kind = 'project'")
            .fetch_one(&pool)
            .await
            .expect("数字典 project 行");
    let kept_dict: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM dictionary_entries WHERE id IN ('app-keep', 'tool-keep')",
    )
    .fetch_one(&pool)
    .await
    .expect("数字典保留行");
    pool.close().await;
    assert_eq!(project_dict, 0, "字典 project 行应清退");
    assert_eq!(kept_dict, 2, "application / tool 字典行应保留");
}

/// AC-2：老密钥原有属性逐行不变、封禁与别名字段清退后仍在、旧列旧表字典项目清退，
/// 有效老密钥过身份链、停用密钥保持拒绝、混合归属按用户优先且校验全部被引用主体。
#[tokio::test]
async fn legacy_virtual_keys_keep_all_attributes_and_new_model_chain_checks() {
    let dir = temp_dir("268-ac2");
    let keys = dir.join("keys.db");
    create_legacy_keys_v6(&keys).await;
    let person_hash = sha256_hex("legacy-person-key");
    let disabled_hash = sha256_hex("legacy-disabled-key");
    let agent_hash = sha256_hex("legacy-agent-key");
    exec(
        &keys,
        &format!(
            r#"
            INSERT INTO organizations (id, tenant_id, kind, enabled, name)
            VALUES ('o1', 't1', 'internal', 1, '组织一');
            INSERT INTO subjects (id, tenant_id, kind, org_id, enabled, name) VALUES
              ('u1', 't1', 'person', 'o1', 1, '张三'),
              ('a1', 't1', 'agent', 'o1', 1, '助手一');
            INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled) VALUES
              ('project', 'p-legacy', 't1', '老项目', 1),
              ('application', 'app-1', 't1', '应用一', 1),
              ('tool', 'tool-1', 't1', '工具一', 1);
            INSERT INTO virtual_keys (
              id, tenant_id, subject_id, key_hash, enabled, default_project_id, default_application_id,
              default_tool_id, expires_at, key_prefix, created_at, note, allowed_models
            ) VALUES
              ('k-person', 't1', 'u1', '{person_hash}', 1, 'dp-1', 'da-1', 'dt-1',
               '2999-12-31T23:59:59Z', 'sk-leg-person', '2026-01-02T03:04:05Z', '人员密钥', 'claude-x'),
              ('k-disabled', 't1', 'u1', '{disabled_hash}', 0, NULL, NULL, NULL,
               '2999-12-31T23:59:59Z', 'sk-leg-disabled', '2026-01-03T00:00:00Z', '停用密钥', 'claude-x'),
              ('k-agent', 't1', 'a1', '{agent_hash}', 1, NULL, NULL, NULL,
               NULL, 'sk-leg-agent', '2026-01-04T00:00:00Z', 'Agent 密钥', NULL);
            "#
        ),
    )
    .await;

    let before_columns = columns(&keys, "virtual_keys").await;
    assert!(
        !before_columns
            .iter()
            .any(|name| name == "blocked" || name == "key_alias"),
        "正常旧库迁移前没有 blocked / key_alias 列：{before_columns:?}"
    );
    let before_rows = snapshot_table(&keys, "virtual_keys", &["id"]).await;
    let before_version = max_migration_version(&keys).await;
    assert_eq!(before_version, 6);

    let usage = dir.join("usage.db");
    std::fs::File::create(&usage).expect("建用量库");
    let registry = latest_registry_with_offset(&dir, "ac2", "+08:00").await;
    let backups = dir.join("backups");
    let (code, report, stderr) = migrate(&[
        "--registry".into(),
        registry.display().to_string(),
        "--keys".into(),
        keys.display().to_string(),
        "--usage".into(),
        usage.display().to_string(),
        "--backup-dir".into(),
        backups.display().to_string(),
    ])
    .await;
    assert_eq!(code, 0, "{report} {stderr}");
    let keys_store = report_store(&report, "keys");
    assert_eq!(keys_store["ok"], json!(true), "{keys_store}");
    assert_eq!(keys_store["after_version"], json!(14), "{keys_store}");
    assert_eq!(report_store(&report, "usage")["after_version"], json!(10));

    let after_rows = snapshot_table(&keys, "virtual_keys", &["id"]).await;
    assert_rows_keep_columns(&before_rows, &after_rows, &["subject_id"], "旧密钥原有属性");
    assert_eq!(
        after_rows.len(),
        3,
        "迁移后老密钥数量应不变：{:?}",
        after_rows.keys().collect::<Vec<_>>()
    );
    let after_columns = columns(&keys, "virtual_keys").await;
    for column in ["blocked", "key_alias"] {
        assert!(
            after_columns.iter().any(|name| name == column),
            "v10/v13 应补出 {column} 列：{after_columns:?}"
        );
    }
    assert!(
        !after_columns.iter().any(|name| name == "subject_id"),
        "v9 应删掉 virtual_keys.subject_id：{after_columns:?}"
    );

    let pool = read_pool(&keys).await;
    let blocked_count: i64 =
        sqlx::query_scalar("SELECT COALESCE(SUM(blocked = 1), 0) FROM virtual_keys")
            .fetch_one(&pool)
            .await
            .expect("数封禁密钥");
    let alias_count: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM virtual_keys WHERE key_alias IS NOT NULL")
            .fetch_one(&pool)
            .await
            .expect("数别名");
    assert_eq!(
        blocked_count, 0,
        "正常旧库迁移后封禁数应与迁移前（列不存在记为不存在）一致为 0"
    );
    assert_eq!(alias_count, 0, "正常旧库迁移后别名数应与迁移前一致为 0");
    let attribution: Vec<IdentityAttributionRow> = sqlx::query_as(
        "SELECT id, user_id, agent_id, organization_id FROM virtual_keys ORDER BY id",
    )
    .fetch_all(&pool)
    .await
    .expect("读归属");
    assert_eq!(
        attribution,
        vec![
            ("k-agent".into(), None, Some("a1".into()), Some("o1".into())),
            (
                "k-disabled".into(),
                Some("u1".into()),
                None,
                Some("o1".into())
            ),
            (
                "k-person".into(),
                Some("u1".into()),
                None,
                Some("o1".into())
            ),
        ]
    );
    let project_dict: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM dictionary_entries WHERE kind = 'project'")
            .fetch_one(&pool)
            .await
            .expect("数字典 project 行");
    pool.close().await;
    assert_eq!(project_dict, 0, "字典 project 旧行应清退");
    assert!(
        statement_fails(
            &keys,
            "INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled) VALUES ('project', 'p-new', 't1', '新项目', 1)",
            "字典约束应只允许 application / tool"
        )
        .await
    );
    exec(
        &keys,
        "INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled) VALUES ('application', 'app-2', 't1', '应用二', 1);",
    )
    .await;

    let tables = table_names(&keys).await;
    assert!(!tables.contains(&"subjects".to_string()), "{tables:?}");
    let reference = fresh_keys_reference(&dir).await;
    assert_eq!(
        structure_signature(&keys).await,
        structure_signature(&reference).await,
        "正常旧库迁移后的列与索引应与全新迁移一致"
    );
    assert_eq!(
        constraint_signature(&keys).await,
        constraint_signature(&reference).await,
        "正常旧库迁移后的约束应与全新迁移一致"
    );

    let pool = read_pool(&usage).await;
    let usage_columns = columns(&usage, "usage_events").await;
    pool.close().await;
    for column in ["subject_kind", "subject_id"] {
        assert!(
            usage_columns.iter().any(|name| name == column),
            "usage_events 应保留现行写入列 {column}：{usage_columns:?}"
        );
    }

    let (_upstream, gw) = spawn_gateway_with_keys(&keys).await;
    assert_eq!(
        post_messages_status(&gw, "legacy-person-key").await,
        200,
        "有效老人员密钥应通过新模型身份链"
    );
    assert_eq!(
        post_messages_status(&gw, "legacy-agent-key").await,
        200,
        "有效老 Agent 密钥应通过新模型身份链"
    );
    assert_eq!(
        post_messages_status(&gw, "legacy-disabled-key").await,
        401,
        "停用老密钥应保持拒绝"
    );
    drop(gw);

    // 混合归属形状：旧主体是 person，但密钥已有 agent_id；仍补空列 user_id / organization_id，
    // 已有 agent_id 不改；数据面用户优先但被引用的 Agent 也必须存在且启用。
    let mixed = dir.join("mixed.db");
    create_legacy_keys_v6(&mixed).await;
    exec(&mixed, NEW_MODEL_TABLES_V7).await;
    exec(&mixed, ADD_V7_KEY_COLUMNS).await;
    let mixed_ok_hash = sha256_hex("mixed-ok-key");
    let mixed_missing_hash = sha256_hex("mixed-missing-key");
    exec(
        &mixed,
        &format!(
            r#"
            INSERT INTO organizations (id, tenant_id, kind, enabled, name)
            VALUES ('o1', 't1', 'internal', 1, '组织一');
            INSERT INTO agents (id, tenant_id, name, enabled, kill_switch)
            VALUES ('a-mix', 't1', '已有助手', 1, 0);
            INSERT INTO subjects (id, tenant_id, kind, org_id, enabled, name)
            VALUES ('u1', 't1', 'person', 'o1', 1, '张三');
            INSERT INTO virtual_keys (id, tenant_id, subject_id, key_hash, enabled, agent_id)
            VALUES
              ('k-mixed-ok', 't1', 'u1', '{mixed_ok_hash}', 1, 'a-mix'),
              ('k-mixed-missing', 't1', 'u1', '{mixed_missing_hash}', 1, 'a-ghost');
            "#
        ),
    )
    .await;
    let (code, report, stderr) = migrate(&[
        "--keys".into(),
        mixed.display().to_string(),
        "--backup-dir".into(),
        dir.join("mixed-backups").display().to_string(),
    ])
    .await;
    assert_eq!(code, 0, "{report} {stderr}");
    let store = report_store(&report, "keys");
    assert_eq!(store["ok"], json!(true), "{store}");
    assert_eq!(store["after_version"], json!(14), "{store}");
    let pool = read_pool(&mixed).await;
    let mixed_rows: Vec<IdentityAttributionRow> = sqlx::query_as(
        "SELECT id, user_id, organization_id, agent_id FROM virtual_keys ORDER BY id",
    )
    .fetch_all(&pool)
    .await
    .expect("读混合归属");
    pool.close().await;
    assert_eq!(
        mixed_rows,
        vec![
            (
                "k-mixed-missing".into(),
                Some("u1".into()),
                Some("o1".into()),
                Some("a-ghost".into())
            ),
            (
                "k-mixed-ok".into(),
                Some("u1".into()),
                Some("o1".into()),
                Some("a-mix".into())
            ),
        ],
        "混合归属只补空列，已有 agent_id 不改"
    );
    let mixed_usage = dir.join("mixed-usage.db");
    std::fs::File::create(&mixed_usage).expect("建混合归属用量库");
    let (code, report, stderr) =
        migrate(&["--usage".into(), mixed_usage.display().to_string()]).await;
    assert_eq!(code, 0, "造用量参考库失败：{report} {stderr}");
    let (mixed_upstream, mixed_base) = mock_upstream().await;
    let mixed_keys_path = mixed.to_string_lossy().into_owned();
    let mixed_usage_path = mixed_usage.to_string_lossy().into_owned();
    let mixed_gw = spawn_gateway(
        &mixed_base,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", mixed_keys_path.as_str()),
            ("GATEWAY_USAGE_SINK", "sqlite"),
            ("GATEWAY_USAGE_SQLITE_PATH", mixed_usage_path.as_str()),
        ],
    )
    .await;
    mount_ok_upstream(&mixed_upstream).await;
    assert_eq!(
        post_messages_status(&mixed_gw, "mixed-ok-key").await,
        200,
        "用户与既有 Agent 均有效时混合归属密钥应放行"
    );
    let mixed_usage_deadline = tokio::time::Instant::now() + std::time::Duration::from_secs(5);
    let mixed_usage_rows: Vec<(String, String, Option<String>, Option<String>)> = loop {
        let pool = read_pool(&mixed_usage).await;
        let rows = sqlx::query_as(
            "SELECT subject_kind, subject_id, user_id, agent_id FROM usage_events WHERE virtual_key_id = 'k-mixed-ok'",
        )
        .fetch_all(&pool)
        .await
        .expect("读混合归属新用量");
        pool.close().await;
        if !rows.is_empty() || tokio::time::Instant::now() >= mixed_usage_deadline {
            break rows;
        }
        tokio::time::sleep(std::time::Duration::from_millis(100)).await;
    };
    assert_eq!(
        mixed_usage_rows,
        vec![(
            "person".into(),
            "u1".into(),
            Some("u1".into()),
            Some("a-mix".into())
        )],
        "混合归属按用户优先：主体与用量用户维度落在 user_id 上，已有关联 Agent 仍保留"
    );
    assert_eq!(
        post_messages_status(&mixed_gw, "mixed-missing-key").await,
        401,
        "被引用 Agent 缺失时即使用户优先也应拒绝"
    );

    // keys 13 样本：已被旧二进制迁到 13 的库，字典表仍是含 project 的旧约束并带一条残留
    // project 行，用户 name 有值而 display_name 为空；v14 应删除残留 project 行、保留
    // application / tool 行、把约束收窄到 application / tool 并回填 display_name。
    let keys13 = dir.join("keys13.db");
    std::fs::File::create(&keys13).expect("建 keys 13 样本文件");
    let (code, report, stderr) = migrate(&["--keys".into(), keys13.display().to_string()]).await;
    assert_eq!(code, 0, "造 keys 14 底库失败：{report} {stderr}");
    exec(
        &keys13,
        r#"
        DELETE FROM schema_migrations WHERE version = 14;
        DROP TABLE dictionary_entries;
        CREATE TABLE dictionary_entries (
          kind TEXT NOT NULL CHECK(kind IN ('project','application','tool')),
          id TEXT NOT NULL,
          tenant_id TEXT NOT NULL,
          name TEXT,
          enabled INTEGER NOT NULL,
          PRIMARY KEY (kind, id)
        );
        INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled) VALUES
          ('project', 'p-residual', 't1', '残留旧项目', 1),
          ('application', 'app-1', 't1', '应用一', 1),
          ('tool', 'tool-1', 't1', '工具一', 1);
        INSERT INTO organizations (id, tenant_id, kind, enabled, name)
        VALUES ('o1', 't1', 'internal', 1, '组织一');
        INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status, name)
        VALUES ('u13', 't1', 'internal', 'u13', NULL, 1, 'active', '旧展示名');
        "#,
    )
    .await;
    assert_eq!(max_migration_version(&keys13).await, 13);
    let pool = read_pool(&keys13).await;
    let pre_project_rows: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM dictionary_entries WHERE kind = 'project'")
            .fetch_one(&pool)
            .await
            .expect("数 keys 13 残留 project 行");
    let pre_display_name: Option<String> =
        sqlx::query_scalar("SELECT display_name FROM users WHERE id = 'u13'")
            .fetch_one(&pool)
            .await
            .expect("读 keys 13 用户展示名");
    pool.close().await;
    assert_eq!(pre_project_rows, 1, "keys 13 样本应带一条残留 project 行");
    assert_eq!(
        pre_display_name, None,
        "keys 13 样本用户 display_name 应为空"
    );

    let (code, report, stderr) = migrate(&[
        "--keys".into(),
        keys13.display().to_string(),
        "--backup-dir".into(),
        dir.join("keys13-backups").display().to_string(),
    ])
    .await;
    assert_eq!(code, 0, "{report} {stderr}");
    let store = report_store(&report, "keys");
    assert_eq!(store["ok"], json!(true), "{store}");
    assert_eq!(store["before_version"], json!(13), "{store}");
    assert_eq!(store["after_version"], json!(14), "{store}");
    assert_eq!(
        applied_versions_of(store),
        vec![14],
        "keys 13 库只应执行第 14 版：{store}"
    );
    let pool = read_pool(&keys13).await;
    let post_project_rows: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM dictionary_entries WHERE kind = 'project'")
            .fetch_one(&pool)
            .await
            .expect("数 keys 13 迁移后 project 行");
    let kept: Vec<(String, String, Option<String>, i64)> =
        sqlx::query_as("SELECT kind, id, name, enabled FROM dictionary_entries ORDER BY kind, id")
            .fetch_all(&pool)
            .await
            .expect("读 keys 13 迁移后字典行");
    let post_display_name: Option<String> =
        sqlx::query_scalar("SELECT display_name FROM users WHERE id = 'u13'")
            .fetch_one(&pool)
            .await
            .expect("读 keys 13 迁移后展示名");
    pool.close().await;
    assert_eq!(post_project_rows, 0, "v14 应删除残留 project 行");
    assert_eq!(
        kept,
        vec![
            (
                "application".into(),
                "app-1".into(),
                Some("应用一".into()),
                1
            ),
            ("tool".into(), "tool-1".into(), Some("工具一".into()), 1),
        ],
        "v14 应保留 application / tool 行"
    );
    assert_eq!(
        post_display_name.as_deref(),
        Some("旧展示名"),
        "v14 应把用户 name 回填到 display_name"
    );
    assert!(
        statement_fails(
            &keys13,
            "INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled) VALUES ('project', 'p-new', 't1', '新项目', 1)",
            "keys 13 升级后字典约束应只允许 application / tool"
        )
        .await
    );
    let reference = fresh_keys_reference(&dir).await;
    assert_eq!(
        structure_signature(&keys13).await,
        structure_signature(&reference).await,
        "keys 13 库升级到 14 后的列与索引应与全新迁移一致"
    );
    assert_eq!(
        constraint_signature(&keys13).await,
        constraint_signature(&reference).await,
        "keys 13 库升级到 14 后的约束应与全新迁移一致"
    );
}

/// AC-3：三库样本含非 UTC 登记库偏移、客户/其他配额策略、身份库客户资料、带客户维度且跨统计日的
/// 旧明细与旧日汇总；一条命令同时传三库后核对策略移除与保留、客户表消失、明细与日汇总口径一致。
#[tokio::test]
async fn legacy_three_stores_migrate_with_registry_offset_and_preserved_totals() {
    let dir = temp_dir("268-ac3");
    let registry = dir.join("registry.db");
    create_registry_v10(
        &registry,
        "+08:00",
        r#"
        INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, rpm, tpm, concurrency, limit_mode, overage_action, reason, updated_by, updated_at) VALUES
          ('customer', 'customer-1', 'month', 5000000, NULL, NULL, NULL, NULL, NULL, 'hard', 'reject', '客户预算', 'admin', '2026-12-01T00:00:00Z'),
          ('org', 'org-1', 'month', 1000000, 200000, 500, 60, 10000, 5, 'hard', 'reject', '组织预算', 'admin', '2026-12-02T00:00:00Z'),
          ('agent', 'agent-1', 'day', NULL, 5000, 100, 10, 500, 2, 'soft', 'alert', 'Agent 预算', 'admin', '2026-12-03T00:00:00Z'),
          ('project', 'project-1', 'month', NULL, 1000, 20, NULL, NULL, NULL, 'soft', 'downgrade', '项目预算', 'admin', '2026-12-04T00:00:00Z'),
          ('user', 'user-1', 'total', 500, 500, 50, NULL, NULL, NULL, 'hard', 'reject', '用户预算', 'admin', '2026-12-05T00:00:00Z'),
          ('key', 'key-1', 'month', NULL, NULL, 10, NULL, NULL, NULL, 'soft', 'alert', '密钥预算', 'admin', '2026-12-06T00:00:00Z');
        "#,
    )
    .await;
    let policies_before =
        snapshot_table(&registry, "quota_policies", &["scope_kind", "scope_id"]).await;

    let keys = dir.join("keys.db");
    std::fs::File::create(&keys).expect("建身份库");
    let (code, report, stderr) = migrate(&["--keys".into(), keys.display().to_string()]).await;
    assert_eq!(code, 0, "造身份参考库失败：{report} {stderr}");
    exec(
        &keys,
        r#"
        DELETE FROM schema_migrations WHERE version > 10;
        ALTER TABLE virtual_keys DROP COLUMN key_alias;
        ALTER TABLE organizations DROP COLUMN models;
        CREATE TABLE customers (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, alias TEXT, metadata TEXT, budget_id TEXT, spend_micros INTEGER NOT NULL DEFAULT 0, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT);
        INSERT INTO customers VALUES ('cust-1', 't1', '老客户', 'alias', '{}', 'budget-cust', 987654, 'admin', '2026-01-01T00:00:00Z', 'admin', '2026-01-02T00:00:00Z');
        INSERT INTO organizations (id, tenant_id, kind, enabled, name)
        VALUES ('o1', 't1', 'internal', 1, '组织一');
        INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status, name, budget_id, spend_micros)
        VALUES ('u1', 't1', 'internal', 'u1', '张三', 1, 'active', '张三', NULL, 0);
        INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
        VALUES ('u1', 'o1', 'org_member', 1);
        INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id)
        VALUES ('vk-1', 't1', 'hash-vk1', 1, 'u1', 'o1');
        "#,
    )
    .await;
    let users_before = snapshot_table(&keys, "users", &["id"]).await;
    let orgs_before = snapshot_table(&keys, "organizations", &["id"]).await;

    let usage = create_usage_v4_with_customer_column(&dir, "ac3").await;
    exec(
        &usage,
        r#"
        INSERT INTO usage_events (
          request_id, ts, tenant_id, virtual_key_id, subject_kind, subject_id, org_id, org_kind,
          project_id, application_id, provider, model, endpoint_id, status_code, tokens_in, tokens_out,
          cached_tokens, usage_state, customer_id
        ) VALUES
          ('e1', '2026-12-14T16:30:00Z', 't1', 'vk-1', 'person', 'u1', 'o1', 'internal', 'proj-1', 'app-1', 'ds', 'm1', 'ep1', 200, 10, 5, 1, 'captured', 'c1'),
          ('e2', '2026-12-14T15:30:00Z', 't1', 'vk-1', 'agent', 'a1', 'o1', 'internal', 'proj-1', 'app-1', 'ds', 'm1', 'ep1', 200, 4, 2, 0, 'captured', 'c2'),
          ('e3', '2026-12-14T16:45:00Z', 't1', 'vk-1', 'person', 'u1', 'o1', 'internal', 'proj-1', 'app-1', 'ds', 'm1', 'ep1', 200, 6, 3, 0, 'captured', 'c2');
        INSERT INTO usage_daily (
          day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id,
          status_code, calls, failed, rejected, tokens_in, tokens_out, cached_tokens, not_captured, last_ts,
          user_id, team_id, agent_id, customer_id
        ) VALUES
          ('2026-12-15', 'o1', 'internal', 'proj-1', 'app-1', 'vk-1', 'm1', 'ds', 'ep1', 200, 100, 0, 0, 999, 999, 0, 0, '2026-12-14T16:45:00Z', 'u1', '', '', 'c1'),
          ('2026-12-15', 'o1', 'internal', 'proj-1', 'app-1', 'vk-1', 'm1', 'ds', 'ep1', 200, 200, 0, 0, 999, 999, 0, 0, '2026-12-14T16:45:00Z', 'u1', '', '', 'c2');
        "#,
    )
    .await;
    let events_before: (i64, i64, i64, i64) = sqlx::query_as(
        "SELECT COUNT(*), COALESCE(SUM(tokens_in), 0), COALESCE(SUM(tokens_out), 0), COALESCE(SUM(cached_tokens), 0) FROM usage_events",
    )
    .fetch_one(&read_pool(&usage).await)
    .await
    .expect("统计迁移前明细");
    assert_eq!(events_before, (3, 20, 10, 1));

    let stores = ThreeStores {
        registry: registry.clone(),
        keys: keys.clone(),
        usage: usage.clone(),
    };
    let backups = dir.join("backups");
    let (code, report, stderr) = migrate(&args_for_three(&stores, Some(&backups))).await;
    assert_eq!(code, 0, "{report} {stderr}");
    assert_eq!(report["ok"], json!(true), "{report}");
    assert_eq!(
        report_store(&report, "registry")["after_version"],
        json!(13)
    );
    assert_eq!(report_store(&report, "keys")["after_version"], json!(14));
    assert_eq!(report_store(&report, "usage")["after_version"], json!(10));

    let policies_after =
        snapshot_table(&registry, "quota_policies", &["scope_kind", "scope_id"]).await;
    let mut expected_policies = policies_before.clone();
    expected_policies
        .retain(|_, row| row.get("scope_kind").map(String::as_str) != Some("'customer'"));
    assert_eq!(
        policies_after, expected_policies,
        "客户作用域策略应删除，其余作用域策略字段原样保留"
    );
    let pool = read_pool(&registry).await;
    let customer_policy_left: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM quota_policies WHERE scope_id = 'customer-1'")
            .fetch_one(&pool)
            .await
            .expect("查客户策略残留");
    assert_eq!(customer_policy_left, 0, "客户策略不得转换到其他作用域");
    pool.close().await;
    assert!(
        statement_fails(
            &registry,
            "INSERT INTO quota_policies (scope_kind, scope_id) VALUES ('customer', 'customer-2')",
            "v11 后配额作用域约束应拒绝 customer"
        )
        .await
    );
    exec(
        &registry,
        "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests) VALUES ('agent', 'agent-new', 'month', 7);",
    )
    .await;
    let pool = read_pool(&registry).await;
    let agent_new: (String, i64) = sqlx::query_as(
        "SELECT period, max_requests FROM quota_policies WHERE scope_kind = 'agent' AND scope_id = 'agent-new'",
    )
    .fetch_one(&pool)
    .await
    .expect("agent 策略应可写入并读取");
    assert_eq!(agent_new, ("month".into(), 7));
    pool.close().await;

    let keys_tables = table_names(&keys).await;
    assert!(
        !keys_tables.contains(&"customers".to_string()),
        "v11 应删除 customers 表：{keys_tables:?}"
    );
    let users_after = snapshot_table(&keys, "users", &["id"]).await;
    let orgs_after = snapshot_table(&keys, "organizations", &["id"]).await;
    assert_rows_keep_columns(&users_before, &users_after, &[], "身份库用户行");
    assert_rows_keep_columns(&orgs_before, &orgs_after, &[], "身份库组织行");
    let pool = read_pool(&keys).await;
    let customer_rows_in_other_tables: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM users WHERE id = 'cust-1' OR budget_id = 'budget-cust' OR spend_micros = 987654",
    )
    .fetch_one(&pool)
    .await
    .expect("查客户资料误转移");
    let teams_count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM teams")
        .fetch_one(&pool)
        .await
        .expect("数团队");
    pool.close().await;
    assert_eq!(
        customer_rows_in_other_tables, 0,
        "客户资料不应转给用户或团队"
    );
    assert_eq!(teams_count, 0, "客户资料不应生成团队");

    let pool = read_pool(&usage).await;
    let event_columns = columns(&usage, "usage_events").await;
    let daily_columns = columns(&usage, "usage_daily").await;
    assert!(
        !event_columns.iter().any(|name| name == "customer_id"),
        "usage_events 应去掉 customer_id：{event_columns:?}"
    );
    assert!(
        !daily_columns.iter().any(|name| name == "customer_id"),
        "usage_daily 应去掉 customer_id：{daily_columns:?}"
    );
    let events_after: (i64, i64, i64, i64) = sqlx::query_as(
        "SELECT COUNT(*), COALESCE(SUM(tokens_in), 0), COALESCE(SUM(tokens_out), 0), COALESCE(SUM(cached_tokens), 0) FROM usage_events",
    )
    .fetch_one(&pool)
    .await
    .expect("统计迁移后明细");
    assert_eq!(
        events_after, events_before,
        "明细条数与 token 合计应保持不变"
    );
    let attributions: Vec<(String, Option<String>, Option<String>)> = sqlx::query_as(
        "SELECT request_id, user_id, agent_id FROM usage_events ORDER BY request_id",
    )
    .fetch_all(&pool)
    .await
    .expect("读明细归属");
    assert_eq!(
        attributions,
        vec![
            ("e1".into(), Some("u1".into()), None),
            ("e2".into(), None, Some("a1".into())),
            ("e3".into(), Some("u1".into()), None),
        ],
        "person / agent 旧明细应补齐归属"
    );
    let daily: Vec<(String, String, i64, i64, i64, i64)> = sqlx::query_as(
        "SELECT day, user_id || '|' || team_id || '|' || agent_id, calls, tokens_in, tokens_out, cached_tokens FROM usage_daily ORDER BY day, user_id, agent_id",
    )
    .fetch_all(&pool)
    .await
    .expect("读日汇总");
    assert_eq!(
        daily,
        vec![
            ("2026-12-14".into(), "|".to_string() + "|a1", 1, 4, 2, 0),
            ("2026-12-15".into(), "u1||".into(), 2, 16, 8, 1),
        ],
        "日汇总应按登记库 +08:00 归日、按剩余维度合并并由明细重建"
    );
    let days: Vec<(String, i64)> =
        sqlx::query_as("SELECT day, SUM(calls) FROM usage_daily GROUP BY day ORDER BY day")
            .fetch_all(&pool)
            .await
            .expect("按日汇总调用数");
    assert_eq!(
        days,
        vec![("2026-12-14".into(), 1), ("2026-12-15".into(), 2)],
        "跨统计日边界应按登记库偏移归日"
    );
    let meta: String =
        sqlx::query_scalar("SELECT value FROM usage_meta WHERE key = 'day_offset_minutes'")
            .fetch_one(&pool)
            .await
            .expect("读 usage_meta 偏移");
    assert_eq!(meta, "480", "收尾应写入登记库偏移分钟数");
    assert!(
        statement_fails(
            &usage,
            "INSERT INTO usage_daily (day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code, calls, failed, rejected, tokens_in, tokens_out, cached_tokens, not_captured, last_ts, user_id, team_id, agent_id, customer_id) VALUES ('2026-12-15','o1','internal','p','a','k','m','ds','e',200,1,0,0,0,0,0,0,'t','u','','','c1')",
            "usage_daily 不应再接受 customer_id 列"
        )
        .await
    );
    pool.close().await;
}

/// AC-3 补强：用量库停在 v5 且 usage_meta 偏移等于登记库偏移时，收尾对齐不会重建日汇总，
/// 只能靠 v6 从明细重建；旧日汇总故意写入与明细冲突的错数，搬运旧汇总会被逐行断言抓住。
#[tokio::test]
async fn usage_v6_rebuilds_daily_from_events_when_meta_matches_registry_offset() {
    let dir = temp_dir("268-ac3-v6-offset");
    let registry = dir.join("registry.db");
    create_registry_v10(&registry, "+08:00", "").await;
    let usage = create_usage_v5(&dir, "ac3-v6").await;
    assert_eq!(max_migration_version(&usage).await, 5);
    exec(
        &usage,
        r#"
        INSERT OR REPLACE INTO usage_meta (key, value) VALUES ('day_offset_minutes', '480');
        DELETE FROM usage_meta WHERE key = 'rebuilt_at';
        INSERT INTO usage_events (
          request_id, ts, tenant_id, virtual_key_id, subject_kind, subject_id, org_id, org_kind,
          project_id, application_id, provider, model, endpoint_id, status_code, tokens_in, tokens_out,
          cached_tokens, usage_state, user_id, team_id, agent_id, customer_id
        ) VALUES
          ('e1', '2026-12-14T16:30:00Z', 't1', 'vk-1', 'person', 'u1', 'o1', 'internal', 'p1', 'a1', 'ds', 'm1', 'ep1', 200, 10, 5, 1, 'captured', 'u1', NULL, NULL, 'c1'),
          ('e2', '2026-12-15T01:00:00Z', 't1', 'vk-1', 'person', 'u1', 'o1', 'internal', 'p1', 'a1', 'ds', 'm1', 'ep1', 500, 6, 3, 0, 'not_captured', 'u1', NULL, NULL, 'c2'),
          ('e3', '2026-12-15T16:30:00Z', 't1', 'vk-1', 'person', 'u1', 'o1', 'internal', 'p1', 'a1', 'ds', 'm1', 'ep1', 200, 4, 2, 1, 'captured', 'u1', NULL, NULL, 'c1'),
          ('e3b', '2026-12-15T16:45:00Z', 't1', 'vk-1', 'person', 'u1', 'o1', 'internal', 'p1', 'a1', 'ds', 'm1', 'ep1', 200, 1, 1, 0, 'captured', 'u1', NULL, NULL, 'c2'),
          ('e4', '2026-12-14T16:30:00Z', 't1', 'vk-1', 'agent', 'a1', 'o1', 'internal', 'p1', 'a1', 'ds', 'm1', 'ep1', 401, 0, 0, 0, 'captured', NULL, NULL, 'a1', 'c2'),
          ('e5', '2026-12-15T01:00:00Z', 't1', 'vk-1', 'agent', 'a1', 'o1', 'internal', 'p1', 'a1', 'ds', 'm1', 'ep1', 429, 2, 1, 0, 'captured', NULL, NULL, 'a1', 'c1');
        INSERT INTO usage_daily (
          day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id,
          status_code, calls, failed, rejected, tokens_in, tokens_out, cached_tokens, not_captured, last_ts,
          user_id, team_id, agent_id, customer_id
        ) VALUES
          ('2026-12-15', 'o1', 'internal', 'p1', 'a1', 'vk-1', 'm1', 'ds', 'ep1', 200, 77, 0, 0, 777, 777, 0, 0, '2026-12-15T01:00:00Z', 'u1', '', '', 'c1'),
          ('2026-12-14', 'o1', 'internal', 'p1', 'a1', 'vk-1', 'm-stale', 'ds', 'ep1', 201, 99, 0, 0, 999, 999, 0, 0, '2026-12-14T00:00:00Z', 'u1', '', '', 'c2'),
          ('2026-12-16', 'o1', 'internal', 'p1', 'a1', 'vk-1', 'm1', 'ds', 'ep1', 200, 88, 0, 0, 888, 888, 0, 0, '2026-12-16T00:00:00Z', 'u1', '', '', 'c1'),
          ('2026-12-15', 'o1', 'internal', 'p1', 'a1', 'vk-1', 'm1', 'ds', 'ep1', 200, 55, 0, 0, 555, 555, 0, 0, '2026-12-15T00:00:00Z', 'u-stale', '', 'a-stale', 'c1');
        "#,
    )
    .await;
    let pool = read_pool(&usage).await;
    let stored_before: String =
        sqlx::query_scalar("SELECT value FROM usage_meta WHERE key = 'day_offset_minutes'")
            .fetch_one(&pool)
            .await
            .expect("读迁移前 usage_meta 偏移");
    pool.close().await;
    assert_eq!(stored_before, "480", "样本偏移应与登记库一致");

    let backups = dir.join("backups");
    let (code, report, stderr) = migrate(&[
        "--registry".into(),
        registry.display().to_string(),
        "--usage".into(),
        usage.display().to_string(),
        "--backup-dir".into(),
        backups.display().to_string(),
    ])
    .await;
    assert_eq!(code, 0, "{report} {stderr}");
    assert_eq!(report["ok"], json!(true), "{report}");
    assert_eq!(
        report_store(&report, "registry")["after_version"],
        json!(13)
    );
    assert_eq!(report_store(&report, "usage")["after_version"], json!(10));

    let pool = read_pool(&usage).await;
    let meta: Vec<(String, String)> =
        sqlx::query_as("SELECT key, value FROM usage_meta ORDER BY key")
            .fetch_all(&pool)
            .await
            .expect("读迁移后 usage_meta");
    assert_eq!(
        meta,
        vec![("day_offset_minutes".into(), "480".into())],
        "偏移一致时收尾不应重建日汇总（不写 rebuilt_at）"
    );
    assert!(
        !columns(&usage, "usage_daily")
            .await
            .iter()
            .any(|name| name == "customer_id"),
        "usage_daily 应去掉客户列"
    );
    type RebuiltDailyRow = (
        String,
        String,
        String,
        i64,
        i64,
        i64,
        i64,
        i64,
        i64,
        i64,
        i64,
        String,
    );
    let daily: Vec<RebuiltDailyRow> = sqlx::query_as(
        "SELECT day, user_id, agent_id, status_code, calls, failed, rejected, tokens_in, tokens_out, cached_tokens, not_captured, last_ts FROM usage_daily ORDER BY day, user_id, agent_id, status_code",
    )
    .fetch_all(&pool)
    .await
    .expect("读日汇总");
    assert_eq!(
        daily,
        vec![
            (
                "2026-12-15".into(),
                "".into(),
                "a1".into(),
                401,
                1,
                0,
                1,
                0,
                0,
                0,
                0,
                "2026-12-14T16:30:00Z".into()
            ),
            (
                "2026-12-15".into(),
                "".into(),
                "a1".into(),
                429,
                1,
                0,
                1,
                2,
                1,
                0,
                0,
                "2026-12-15T01:00:00Z".into()
            ),
            (
                "2026-12-15".into(),
                "u1".into(),
                "".into(),
                200,
                1,
                0,
                0,
                10,
                5,
                1,
                0,
                "2026-12-14T16:30:00Z".into()
            ),
            (
                "2026-12-15".into(),
                "u1".into(),
                "".into(),
                500,
                1,
                1,
                0,
                6,
                3,
                0,
                1,
                "2026-12-15T01:00:00Z".into()
            ),
            (
                "2026-12-16".into(),
                "u1".into(),
                "".into(),
                200,
                2,
                0,
                0,
                5,
                3,
                1,
                0,
                "2026-12-15T16:45:00Z".into()
            ),
        ],
        "日汇总应完全由明细按 +08:00 归日重建，不含旧汇总错数、旧日期或旧主体"
    );
    let events_totals: (i64, i64, i64, i64, i64, i64, i64) = sqlx::query_as(
        "SELECT COUNT(*), COALESCE(SUM(tokens_in), 0), COALESCE(SUM(tokens_out), 0), COALESCE(SUM(cached_tokens), 0), COALESCE(SUM(status_code >= 500), 0), COALESCE(SUM(status_code IN (401, 429)), 0), COALESCE(SUM(usage_state = 'not_captured'), 0) FROM usage_events",
    )
    .fetch_one(&pool)
    .await
    .expect("统计明细");
    let daily_totals: (i64, i64, i64, i64, i64, i64, i64) = sqlx::query_as(
        "SELECT COALESCE(SUM(calls), 0), COALESCE(SUM(tokens_in), 0), COALESCE(SUM(tokens_out), 0), COALESCE(SUM(cached_tokens), 0), COALESCE(SUM(failed), 0), COALESCE(SUM(rejected), 0), COALESCE(SUM(not_captured), 0) FROM usage_daily",
    )
    .fetch_one(&pool)
    .await
    .expect("统计日汇总");
    assert_eq!(events_totals, (6, 23, 12, 2, 1, 2, 1));
    assert_eq!(daily_totals, events_totals, "日汇总合计应等于明细合计");
    let days: Vec<(String, i64, i64)> = sqlx::query_as(
        "SELECT day, SUM(calls), SUM(tokens_in) FROM usage_daily GROUP BY day ORDER BY day",
    )
    .fetch_all(&pool)
    .await
    .expect("按日汇总");
    assert_eq!(
        days,
        vec![("2026-12-15".into(), 4, 18), ("2026-12-16".into(), 2, 5),],
        "跨统计日事件应按 +08:00 归日且逐日合计正确"
    );
    let subjects: Vec<(String, i64, i64)> = sqlx::query_as(
        "SELECT user_id || '|' || agent_id, SUM(calls), SUM(tokens_in) FROM usage_daily GROUP BY user_id, agent_id ORDER BY user_id, agent_id",
    )
    .fetch_all(&pool)
    .await
    .expect("按主体汇总");
    assert_eq!(
        subjects,
        vec![("|a1".into(), 2, 2), ("u1|".into(), 4, 21)],
        "按用户与智能体分别合计应等于明细"
    );
    pool.close().await;
}

/// AC-4：迁移后的三库结构可被升级后的网关启动与身份探测使用，老密钥经新模型链识别并落入新用量维度。
#[tokio::test]
async fn migrated_stores_boot_gateway_and_old_keys_record_new_usage_dimensions() {
    let dir = temp_dir("268-ac4");
    let registry = latest_registry_with_offset(&dir, "ac4", "+08:00").await;

    let keys = dir.join("keys.db");
    create_legacy_keys_v6(&keys).await;
    let person_hash = sha256_hex("ac4-person-key");
    let agent_hash = sha256_hex("ac4-agent-key");
    exec(
        &keys,
        &format!(
            r#"
            INSERT INTO organizations (id, tenant_id, kind, enabled, name)
            VALUES ('o1', 't1', 'internal', 1, '组织一');
            INSERT INTO subjects (id, tenant_id, kind, org_id, enabled, name) VALUES
              ('u1', 't1', 'person', 'o1', 1, '张三'),
              ('a1', 't1', 'agent', 'o1', 1, '助手一');
            INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled) VALUES
              ('project', 'p-legacy', 't1', '老项目', 1),
              ('application', 'app-1', 't1', '应用一', 1),
              ('tool', 'tool-1', 't1', '工具一', 1);
            INSERT INTO virtual_keys (id, tenant_id, subject_id, key_hash, enabled) VALUES
              ('k-person', 't1', 'u1', '{person_hash}', 1),
              ('k-agent', 't1', 'a1', '{agent_hash}', 1);
            "#
        ),
    )
    .await;
    let usage = create_usage_v5(&dir, "ac4").await;

    let stores = ThreeStores {
        registry: registry.clone(),
        keys: keys.clone(),
        usage: usage.clone(),
    };
    let backups = dir.join("backups");
    let (code, report, stderr) = migrate(&args_for_three(&stores, Some(&backups))).await;
    assert_eq!(code, 0, "{report} {stderr}");
    assert_eq!(report["ok"], json!(true), "{report}");
    assert_eq!(
        report_store(&report, "registry")["after_version"],
        json!(13)
    );
    assert_eq!(report_store(&report, "keys")["after_version"], json!(14));
    assert_eq!(report_store(&report, "usage")["after_version"], json!(10));

    let keys_tables = table_names(&keys).await;
    for removed in ["subjects", "customers"] {
        assert!(
            !keys_tables.contains(&removed.to_string()),
            "迁移后身份库不应再有旧表 {removed}：{keys_tables:?}"
        );
    }
    let key_columns = columns(&keys, "virtual_keys").await;
    assert!(
        !key_columns.iter().any(|name| name == "subject_id"),
        "迁移后 virtual_keys 不应再有旧归属列：{key_columns:?}"
    );
    let pool = read_pool(&keys).await;
    let project_dict: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM dictionary_entries WHERE kind = 'project'")
            .fetch_one(&pool)
            .await
            .expect("数字典 project 行");
    pool.close().await;
    assert_eq!(project_dict, 0, "旧项目字典行应清退");
    assert!(
        statement_fails(
            &keys,
            "INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled) VALUES ('project', 'p-new', 't1', '新项目', 1)",
            "字典约束应只允许 application / tool"
        )
        .await
    );
    let usage_columns = columns(&usage, "usage_events").await;
    assert!(
        !usage_columns.iter().any(|name| name == "customer_id"),
        "迁移后 usage_events 不应再有客户维度：{usage_columns:?}"
    );
    for column in ["subject_kind", "subject_id"] {
        assert!(
            usage_columns.iter().any(|name| name == column),
            "usage_events 应保留现行写入列 {column}：{usage_columns:?}"
        );
    }

    let (upstream, base) = mock_upstream().await;
    exec(
        &registry,
        &format!(
            "INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('p1', 'Mock', 'DEEPSEEK_API_KEY', 1);
             INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled)
             VALUES ('ep1', 'p1', 'claude-x', 'anthropic_messages', 'claude-x', '{base}', 'chat', 10, 1);"
        ),
    )
    .await;
    mount_ok_upstream(&upstream).await;

    let admin = random_token();
    let registry_path = registry.to_string_lossy().into_owned();
    let keys_path = keys.to_string_lossy().into_owned();
    let usage_path = usage.to_string_lossy().into_owned();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys_path.as_str()),
            ("GATEWAY_USAGE_SINK", "sqlite"),
            ("GATEWAY_USAGE_SQLITE_PATH", usage_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;
    let schema_resp = chat_client()
        .get(format!("{}/admin/schema", gw.base))
        .header("authorization", format!("Bearer {admin}"))
        .send()
        .await
        .expect("请求 /admin/schema");
    assert_eq!(schema_resp.status().as_u16(), 200);
    let schema_body: Value = schema_resp.json().await.expect("schema 是 JSON");
    assert_eq!(
        schema_body["keys"]["migration_version"],
        json!(14),
        "网关对迁移后库启动探测应读到版本 14：{schema_body}"
    );
    assert_eq!(
        schema_body["keys"]["compatible"],
        json!(true),
        "升级后的网关应通过迁移后库的结构探测：{schema_body}"
    );

    assert_eq!(
        post_messages_status(&gw, "ac4-person-key").await,
        200,
        "迁移后的老人员密钥应通过新模型身份链"
    );
    assert_eq!(
        post_messages_status(&gw, "ac4-agent-key").await,
        200,
        "迁移后的老 Agent 密钥应通过新模型身份链"
    );

    let deadline = tokio::time::Instant::now() + std::time::Duration::from_secs(5);
    let events: Vec<IdentityAttributionRow> = loop {
        let pool = read_pool(&usage).await;
        let rows: Vec<IdentityAttributionRow> = sqlx::query_as(
            "SELECT virtual_key_id, user_id, agent_id, org_id FROM usage_events WHERE virtual_key_id IN ('k-person', 'k-agent') ORDER BY virtual_key_id",
        )
        .fetch_all(&pool)
        .await
        .expect("读新写入用量明细");
        pool.close().await;
        if rows.len() >= 2 || tokio::time::Instant::now() >= deadline {
            break rows;
        }
        tokio::time::sleep(std::time::Duration::from_millis(100)).await;
    };
    assert_eq!(
        events,
        vec![
            ("k-agent".into(), None, Some("a1".into()), Some("o1".into())),
            (
                "k-person".into(),
                Some("u1".into()),
                None,
                Some("o1".into())
            ),
        ],
        "网关应按新模型把老密钥用量落入 user_id / agent_id / organization_id 维度"
    );
    let daily_deadline = tokio::time::Instant::now() + std::time::Duration::from_secs(5);
    let daily: Vec<(String, String, String, String, i64)> = loop {
        let pool = read_pool(&usage).await;
        let rows: Vec<(String, String, String, String, i64)> = sqlx::query_as(
            "SELECT virtual_key_id, user_id, agent_id, org_id, SUM(calls) FROM usage_daily WHERE virtual_key_id IN ('k-person', 'k-agent') GROUP BY virtual_key_id, user_id, agent_id, org_id ORDER BY virtual_key_id",
        )
        .fetch_all(&pool)
        .await
        .expect("读新写入日汇总");
        pool.close().await;
        if rows.len() >= 2 || tokio::time::Instant::now() >= daily_deadline {
            break rows;
        }
        tokio::time::sleep(std::time::Duration::from_millis(100)).await;
    };
    assert_eq!(
        daily,
        vec![
            ("k-agent".into(), "".into(), "a1".into(), "o1".into(), 1),
            ("k-person".into(), "u1".into(), "".into(), "o1".into(), 1),
        ],
        "网关应把新用量写入去除客户维度后的日汇总新维度"
    );
}

/// 边界 1：同标识旧记录与新模型记录并存——已有新模型行优先不被覆盖，跨租户或已有其他组织
/// 成员关系的用户不补原组织成员也不回填老密钥归属，同租户正常情况补缺并归属，冲突不写报告；
/// 同标识冲突的历史用量仍归同标识用户。
#[tokio::test]
async fn same_id_conflicts_preserve_new_records_and_skip_conflicting_backfill() {
    let dir = temp_dir("268-boundary1");
    let keys = dir.join("keys.db");
    create_legacy_keys_v6(&keys).await;
    exec(&keys, NEW_MODEL_TABLES_V7).await;
    let hash = |name: &str| sha256_hex(name);
    exec(
        &keys,
        &format!(
            r#"
            INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES
              ('o1', 't1', 'internal', 1, '组织一'),
              ('o2', 't1', 'internal', 1, '组织二'),
              ('o3', 't2', 'internal', 1, '外部组织');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status, name) VALUES
              ('u-same-org', 't1', 'internal', 'u-same-org', '新展示A', 1, 'active', '新名字A'),
              ('u-disabled', 't1', 'internal', 'u-disabled', '停用展示', 0, 'disabled', '停用用户'),
              ('u-other-org', 't1', 'internal', 'u-other-org', '新展示B', 1, 'active', '新名字B'),
              ('u-other-tenant', 't2', 'internal', 'u-other-tenant', '新展示C', 1, 'active', '新名字C');
            INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES
              ('u-same-org', 'o1', 'org_admin', 1),
              ('u-other-org', 'o2', 'org_member', 1),
              ('u-other-tenant', 'o3', 'org_member', 1);
            INSERT INTO teams (id, tenant_id, organization_id, name, enabled)
            VALUES ('tm-existing', 't1', 'o1', '已有团队', 1);
            INSERT INTO projects (id, tenant_id, team_id, name, enabled)
            VALUES ('p-existing', 't1', 'tm-existing', '已有项目', 0);
            INSERT INTO agents (id, tenant_id, name, enabled, kill_switch) VALUES
              ('a-existing', 't1', '已有助手', 0, 1),
              ('a-other-tenant', 't2', '外部助手', 1, 0);
            INSERT INTO subjects (id, tenant_id, kind, org_id, enabled, name) VALUES
              ('u-same-org', 't1', 'person', 'o1', 1, '旧展示A'),
              ('u-disabled', 't1', 'person', 'o1', 1, '旧停用用户'),
              ('u-other-org', 't1', 'person', 'o1', 1, '旧展示B'),
              ('u-other-tenant', 't1', 'person', 'o1', 1, '旧展示C'),
              ('u-fresh', 't1', 'person', 'o1', 1, '全新用户'),
              ('a-existing', 't1', 'agent', 'o1', 1, '旧助手'),
              ('a-other-tenant', 't1', 'agent', 'o1', 1, '旧外部助手'),
              ('a-fresh', 't1', 'agent', 'o1', 1, '全新助手');
            INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled) VALUES
              ('project', 'p-existing', 't1', '旧项目', 1),
              ('project', 'p-fresh', 't1', '全新项目', 1),
              ('application', 'app-1', 't1', '应用一', 1);
            INSERT INTO virtual_keys (id, tenant_id, subject_id, key_hash, enabled) VALUES
              ('k-same-org', 't1', 'u-same-org', '{}', 1),
              ('k-disabled-user', 't1', 'u-disabled', '{}', 1),
              ('k-other-org', 't1', 'u-other-org', '{}', 1),
              ('k-other-tenant', 't1', 'u-other-tenant', '{}', 1),
              ('k-agent-same', 't1', 'a-existing', '{}', 1),
              ('k-agent-other', 't1', 'a-other-tenant', '{}', 1),
              ('k-fresh', 't1', 'u-fresh', '{}', 1);
            "#,
            hash("b1-same-org"),
            hash("b1-disabled-user"),
            hash("b1-other-org"),
            hash("b1-other-tenant"),
            hash("b1-agent-same"),
            hash("b1-agent-other"),
            hash("b1-fresh"),
        ),
    )
    .await;

    let usage = create_usage_v4_with_customer_column(&dir, "boundary1").await;
    exec(
        &usage,
        r#"
        INSERT INTO usage_events (
          request_id, ts, tenant_id, virtual_key_id, subject_kind, subject_id, org_id, org_kind,
          project_id, application_id, provider, model, endpoint_id, status_code, tokens_in, tokens_out,
          cached_tokens, usage_state, customer_id
        ) VALUES
          ('e-conflict', '2026-12-15T04:00:00Z', 't1', 'k-other-tenant', 'person', 'u-other-tenant', 'o1', 'internal', 'p-fresh', 'app-1', 'ds', 'm1', 'ep1', 200, 7, 3, 0, 'captured', 'c1');
        "#,
    )
    .await;
    let registry = latest_registry_with_offset(&dir, "boundary1", "+08:00").await;
    let stores = ThreeStores {
        registry: registry.clone(),
        keys: keys.clone(),
        usage: usage.clone(),
    };
    let backups = dir.join("backups");
    let (code, report, stderr) = migrate(&args_for_three(&stores, Some(&backups))).await;
    assert_eq!(code, 0, "{report} {stderr}");
    assert_eq!(report["ok"], json!(true), "{report}");
    assert_eq!(report_store(&report, "keys")["after_version"], json!(14));
    assert_eq!(report_store(&report, "usage")["after_version"], json!(10));
    assert!(
        stderr.is_empty(),
        "成功迁移不应输出冲突相关标准错误：{stderr}"
    );
    assert_report_has_no_conflict_payload(
        &report,
        &[
            "u-other-org",
            "u-other-tenant",
            "k-other-org",
            "k-other-tenant",
            "a-other-tenant",
        ],
    );

    let pool = read_pool(&keys).await;
    for (id, tenant, name, display, enabled, status) in [
        ("u-same-org", "t1", "新名字A", "新展示A", 1_i64, "active"),
        ("u-disabled", "t1", "停用用户", "停用展示", 0, "disabled"),
        ("u-other-org", "t1", "新名字B", "新展示B", 1, "active"),
        ("u-other-tenant", "t2", "新名字C", "新展示C", 1, "active"),
    ] {
        let row: (String, String, Option<String>, i64, String, String) = sqlx::query_as(
            "SELECT tenant_id, name, display_name, enabled, status, kind FROM users WHERE id = ?1",
        )
        .bind(id)
        .fetch_one(&pool)
        .await
        .unwrap_or_else(|error| panic!("已有用户 {id} 丢失：{error}"));
        assert_eq!(row.1, name, "{id} 已有 name 不应被旧展示名覆盖");
        assert_eq!(
            row.2.as_deref(),
            Some(display),
            "{id} display_name 不应被覆盖"
        );
        assert_eq!(row.0, tenant, "{id} tenant 不应被覆盖");
        assert_eq!(row.3, enabled, "{id}");
        assert_eq!(row.4, status);
        assert_eq!(row.5, "internal");
    }
    let fresh_user: (String, Option<String>, Option<String>) =
        sqlx::query_as("SELECT tenant_id, name, display_name FROM users WHERE id = 'u-fresh'")
            .fetch_one(&pool)
            .await
            .expect("全新旧用户应迁入");
    assert_eq!(
        fresh_user,
        (
            "t1".into(),
            Some("全新用户".into()),
            Some("全新用户".into())
        )
    );

    for (id, tenant, name, enabled, kill_switch) in [
        ("a-existing", "t1", "已有助手", 0_i64, 1_i64),
        ("a-other-tenant", "t2", "外部助手", 1, 0),
    ] {
        let row: (String, String, i64, i64) = sqlx::query_as(
            "SELECT tenant_id, name, enabled, kill_switch FROM agents WHERE id = ?1",
        )
        .bind(id)
        .fetch_one(&pool)
        .await
        .unwrap_or_else(|error| panic!("已有 Agent {id} 丢失：{error}"));
        assert_eq!(
            row,
            (tenant.into(), name.into(), enabled, kill_switch),
            "已有 Agent {id} 字段不应被旧主体覆盖"
        );
    }
    let fresh_agent: (String, i64) =
        sqlx::query_as("SELECT name, enabled FROM agents WHERE id = 'a-fresh'")
            .fetch_one(&pool)
            .await
            .expect("全新旧 Agent 应迁入");
    assert_eq!(fresh_agent, ("全新助手".into(), 1));

    let proj_existing: (String, Option<String>, String, i64) = sqlx::query_as(
        "SELECT tenant_id, team_id, name, enabled FROM projects WHERE id = 'p-existing'",
    )
    .fetch_one(&pool)
    .await
    .expect("已有项目应保留");
    assert_eq!(
        proj_existing,
        (
            "t1".into(),
            Some("tm-existing".into()),
            "已有项目".into(),
            0
        ),
        "已有项目字段与团队关系不应被旧字典覆盖"
    );
    let proj_fresh: (Option<String>, String, i64) =
        sqlx::query_as("SELECT team_id, name, enabled FROM projects WHERE id = 'p-fresh'")
            .fetch_one(&pool)
            .await
            .expect("全新旧项目应迁入");
    assert_eq!(proj_fresh, (None, "全新项目".into(), 1));

    let memberships: Vec<(String, String, String, i64)> = sqlx::query_as(
        "SELECT user_id, organization_id, user_role, enabled FROM organization_memberships ORDER BY user_id, organization_id",
    )
    .fetch_all(&pool)
    .await
    .expect("读成员关系");
    assert_eq!(
        memberships,
        vec![
            ("u-disabled".into(), "o1".into(), "org_member".into(), 1),
            ("u-fresh".into(), "o1".into(), "org_member".into(), 1),
            ("u-other-org".into(), "o2".into(), "org_member".into(), 1),
            ("u-other-tenant".into(), "o3".into(), "org_member".into(), 1),
            ("u-same-org".into(), "o1".into(), "org_admin".into(), 1),
        ],
        "冲突用户不补原组织成员，已有同组织成员行保留原角色"
    );
    let team_count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM teams")
        .fetch_one(&pool)
        .await
        .expect("数团队");
    let team_member_count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM team_memberships")
        .fetch_one(&pool)
        .await
        .expect("数团队成员");
    assert_eq!(team_count, 1, "迁移不应新建团队（仅保留已有 tm-existing）");
    assert_eq!(team_member_count, 0);

    let key_rows: Vec<IdentityAttributionRow> = sqlx::query_as(
        "SELECT id, user_id, agent_id, organization_id FROM virtual_keys ORDER BY id",
    )
    .fetch_all(&pool)
    .await
    .expect("读老密钥归属");
    assert_eq!(
        key_rows,
        vec![
            ("k-agent-other".into(), None, None, None),
            (
                "k-agent-same".into(),
                None,
                Some("a-existing".into()),
                Some("o1".into())
            ),
            (
                "k-disabled-user".into(),
                Some("u-disabled".into()),
                None,
                Some("o1".into())
            ),
            (
                "k-fresh".into(),
                Some("u-fresh".into()),
                None,
                Some("o1".into())
            ),
            ("k-other-org".into(), None, None, None),
            ("k-other-tenant".into(), None, None, None),
            (
                "k-same-org".into(),
                Some("u-same-org".into()),
                None,
                Some("o1".into())
            ),
        ],
        "冲突密钥不回填归属列，正常同租户密钥补缺"
    );
    let project_dict: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM dictionary_entries WHERE kind = 'project'")
            .fetch_one(&pool)
            .await
            .expect("数字典 project 行");
    pool.close().await;
    assert_eq!(project_dict, 0);

    let pool = read_pool(&usage).await;
    let event_attribution: (Option<String>, Option<String>, Option<String>) = sqlx::query_as(
        "SELECT user_id, agent_id, org_id FROM usage_events WHERE request_id = 'e-conflict'",
    )
    .fetch_one(&pool)
    .await
    .expect("读冲突标识历史用量");
    assert_eq!(
        event_attribution,
        (Some("u-other-tenant".into()), None, Some("o1".into())),
        "旧历史用量仍按同标识用户与旧组织维度归户"
    );
    let daily_user: String =
        sqlx::query_scalar("SELECT user_id FROM usage_daily WHERE user_id = 'u-other-tenant'")
            .fetch_one(&pool)
            .await
            .expect("日汇总应仍归同标识用户");
    assert_eq!(daily_user, "u-other-tenant");
    pool.close().await;

    let (_upstream, gw) = spawn_gateway_with_keys(&keys).await;
    for (key, expected, what) in [
        ("b1-same-org", 200, "同租户同组织且成员关系有效的老密钥"),
        ("b1-disabled-user", 401, "归属已停用已有用户的老密钥"),
        ("b1-fresh", 200, "无冲突的全新旧用户密钥"),
        ("b1-other-org", 401, "跨组织冲突老密钥"),
        ("b1-other-tenant", 401, "跨租户冲突老密钥"),
        ("b1-agent-same", 401, "归属已停用 Agent 的被引用主体"),
        ("b1-agent-other", 401, "跨租户冲突 Agent 老密钥"),
    ] {
        assert_eq!(post_messages_status(&gw, key).await, expected, "{what}");
    }
}

/// 边界 1 补强：旧密钥新归属列已有值优先，仅补空列，已有列不改；混合归属按旧主体类型独立补齐——
/// person 已有 organization_id 只补 user_id 不动 organization_id，agent 旧主体已有 agent_id 保留且 organization_id 照补。
#[tokio::test]
async fn prefilled_key_attribution_columns_are_kept_and_only_empty_columns_are_filled() {
    let dir = temp_dir("268-boundary1-prefilled-attribution");
    let keys = dir.join("keys.db");
    create_legacy_keys_v6(&keys).await;
    exec(&keys, NEW_MODEL_TABLES_V7).await;
    exec(&keys, ADD_V7_KEY_COLUMNS).await;
    let hash = |name: &str| sha256_hex(name);
    exec(
        &keys,
        &format!(
            r#"
            INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES
              ('o1', 't1', 'internal', 1, '组织一'),
              ('o2', 't1', 'internal', 1, '组织二');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status, name)
            VALUES ('u-owner', 't1', 'internal', 'u-owner', '已有归属用户', 1, 'active', '已有归属用户');
            INSERT INTO agents (id, tenant_id, name, enabled, kill_switch)
            VALUES ('a-owner', 't1', '已有归属助手', 1, 0);
            INSERT INTO subjects (id, tenant_id, kind, org_id, enabled, name) VALUES
              ('u-prefill-user', 't1', 'person', 'o1', 1, '旧用户一'),
              ('u-prefill-org', 't1', 'person', 'o1', 1, '旧用户二'),
              ('u-prefill-agent-person', 't1', 'person', 'o1', 1, '旧用户三'),
              ('a-prefill-agent', 't1', 'agent', 'o1', 1, '旧助手四');
            INSERT INTO virtual_keys (
              id, tenant_id, subject_id, key_hash, enabled, user_id, organization_id, agent_id
            ) VALUES
              ('k-prefilled-user', 't1', 'u-prefill-user', '{}', 1, 'u-owner', NULL, NULL),
              ('k-prefilled-org', 't1', 'u-prefill-org', '{}', 1, NULL, 'o2', NULL),
              ('k-prefilled-agent-person', 't1', 'u-prefill-agent-person', '{}', 1, NULL, NULL, 'a-owner'),
              ('k-prefilled-agent', 't1', 'a-prefill-agent', '{}', 1, NULL, NULL, 'a-owner');
            "#,
            hash("b1-prefilled-user"),
            hash("b1-prefilled-org"),
            hash("b1-prefilled-agent-person"),
            hash("b1-prefilled-agent"),
        ),
    )
    .await;

    let backups = dir.join("backups");
    let (code, report, stderr) = migrate(&[
        "--keys".into(),
        keys.display().to_string(),
        "--backup-dir".into(),
        backups.display().to_string(),
    ])
    .await;
    assert_eq!(code, 0, "{report} {stderr}");
    let store = report_store(&report, "keys");
    assert_eq!(store["ok"], json!(true), "{store}");
    assert_eq!(store["before_version"], json!(6), "{store}");
    assert_eq!(store["after_version"], json!(14), "{store}");

    let pool = read_pool(&keys).await;
    let attribution: Vec<IdentityAttributionRow> = sqlx::query_as(
        "SELECT id, user_id, agent_id, organization_id FROM virtual_keys ORDER BY id",
    )
    .fetch_all(&pool)
    .await
    .expect("读老密钥归属");
    pool.close().await;
    assert_eq!(
        attribution,
        vec![
            (
                "k-prefilled-agent".into(),
                None,
                Some("a-owner".into()),
                Some("o1".into())
            ),
            (
                "k-prefilled-agent-person".into(),
                Some("u-prefill-agent-person".into()),
                Some("a-owner".into()),
                Some("o1".into())
            ),
            (
                "k-prefilled-org".into(),
                Some("u-prefill-org".into()),
                None,
                Some("o2".into())
            ),
            (
                "k-prefilled-user".into(),
                Some("u-owner".into()),
                None,
                Some("o1".into())
            ),
        ],
        "已有归属列应原值保留，仅补空列：person 补 user_id 与空 organization_id、已有 organization_id 不动；agent 旧主体保留已有 agent_id 且补 organization_id；person 密钥已有 agent_id 不动"
    );
}

/// 边界 1 补强：同标识异租户用户没有任何组织成员关系时，v7 / v8 的「同租户才回填」条件单独兜住——
/// 不补原组织成员关系，也不把已有旧主体归属的老密钥错归给该用户；同租户无成员关系的已有用户正常补齐。
#[tokio::test]
async fn same_id_cross_tenant_user_without_memberships_is_not_backfilled_or_attributed() {
    let dir = temp_dir("268-boundary1-cross-tenant-no-membership");
    let keys = dir.join("keys.db");
    create_legacy_keys_v6(&keys).await;
    exec(&keys, NEW_MODEL_TABLES_V7).await;
    let cross_hash = sha256_hex("b1-cross-tenant-no-membership");
    let same_hash = sha256_hex("b1-same-tenant-no-membership");
    exec(
        &keys,
        &format!(
            r#"
            INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES
              ('o1', 't1', 'internal', 1, '组织一'),
              ('o3', 't2', 'internal', 1, '外部组织');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status, name) VALUES
              ('u-cross-tenant', 't2', 'internal', 'u-cross-tenant', '外部同名展示', 1, 'active', '外部同名用户'),
              ('u-same-tenant', 't1', 'internal', 'u-same-tenant', '同租户展示', 1, 'active', '同租户用户');
            INSERT INTO subjects (id, tenant_id, kind, org_id, enabled, name) VALUES
              ('u-cross-tenant', 't1', 'person', 'o1', 1, '旧跨租户主体'),
              ('u-same-tenant', 't1', 'person', 'o1', 1, '旧同租户主体');
            INSERT INTO virtual_keys (id, tenant_id, subject_id, key_hash, enabled) VALUES
              ('k-cross-tenant', 't1', 'u-cross-tenant', '{cross_hash}', 1),
              ('k-same-tenant', 't1', 'u-same-tenant', '{same_hash}', 1);
            "#
        ),
    )
    .await;
    let memberships_before = snapshot_table(
        &keys,
        "organization_memberships",
        &["user_id", "organization_id"],
    )
    .await;
    assert!(memberships_before.is_empty(), "样本应无任何组织成员关系");

    let backups = dir.join("backups");
    let (code, report, stderr) = migrate(&[
        "--keys".into(),
        keys.display().to_string(),
        "--backup-dir".into(),
        backups.display().to_string(),
    ])
    .await;
    assert_eq!(code, 0, "{report} {stderr}");
    let store = report_store(&report, "keys");
    assert_eq!(store["ok"], json!(true), "{store}");
    assert_eq!(store["before_version"], json!(6), "{store}");
    assert_eq!(store["after_version"], json!(14), "{store}");
    assert_report_has_no_conflict_payload(
        &report,
        &["u-cross-tenant", "u-same-tenant", "k-cross-tenant"],
    );

    let pool = read_pool(&keys).await;
    for (id, tenant, name, display) in [
        ("u-cross-tenant", "t2", "外部同名用户", "外部同名展示"),
        ("u-same-tenant", "t1", "同租户用户", "同租户展示"),
    ] {
        let row: (String, String, Option<String>, Option<String>, i64, String) = sqlx::query_as(
            "SELECT tenant_id, kind, name, display_name, enabled, status FROM users WHERE id = ?1",
        )
        .bind(id)
        .fetch_one(&pool)
        .await
        .unwrap_or_else(|error| panic!("已有用户 {id} 丢失：{error}"));
        assert_eq!(row.0, tenant, "{id} 租户不应被旧主体覆盖");
        assert_eq!(row.1, "internal", "{id}");
        assert_eq!(row.2.as_deref(), Some(name), "{id} 名称不应被旧主体覆盖");
        assert_eq!(
            row.3.as_deref(),
            Some(display),
            "{id} 展示名不应被旧主体覆盖"
        );
        assert_eq!(row.4, 1, "{id}");
        assert_eq!(row.5, "active", "{id}");
    }
    let memberships_after: Vec<(String, String, String, i64)> = sqlx::query_as(
        "SELECT user_id, organization_id, user_role, enabled FROM organization_memberships ORDER BY user_id, organization_id",
    )
    .fetch_all(&pool)
    .await
    .expect("读成员关系");
    assert_eq!(
        memberships_after,
        vec![("u-same-tenant".into(), "o1".into(), "org_member".into(), 1)],
        "异租户用户不补原组织成员关系，同租户无其他成员关系的用户应正常补齐"
    );
    let attribution: Vec<IdentityAttributionRow> = sqlx::query_as(
        "SELECT id, user_id, agent_id, organization_id FROM virtual_keys ORDER BY id",
    )
    .fetch_all(&pool)
    .await
    .expect("读老密钥归属");
    pool.close().await;
    assert_eq!(
        attribution,
        vec![
            ("k-cross-tenant".into(), None, None, None),
            (
                "k-same-tenant".into(),
                Some("u-same-tenant".into()),
                None,
                Some("o1".into())
            ),
        ],
        "异租户同标识用户的老密钥不回填归属，同租户老密钥正常归属已有用户与原组织"
    );

    let (_upstream, gw) = spawn_gateway_with_keys(&keys).await;
    assert_eq!(
        post_messages_status(&gw, "b1-cross-tenant-no-membership").await,
        401,
        "异租户同标识用户的老密钥应因缺少归属被拒绝"
    );
    assert_eq!(
        post_messages_status(&gw, "b1-same-tenant-no-membership").await,
        200,
        "同租户补齐成员关系与归属的老密钥应放行"
    );
}

/// 边界 2：老密钥指向的旧主体缺失或类型不明——密钥保留全部原有属性，不存在时三列归属全空，
/// 类型不明时只保留旧主体组织，数据面按缺少归属拒绝。
#[tokio::test]
async fn missing_or_unknown_subject_keys_keep_attributes_and_fail_checks() {
    let dir = temp_dir("268-boundary2");
    let keys = dir.join("keys.db");
    create_legacy_keys_v6(&keys).await;
    let missing_hash = sha256_hex("b2-missing-key");
    let badkind_hash = sha256_hex("b2-badkind-key");
    let valid_hash = sha256_hex("b2-valid-key");
    exec(
        &keys,
        &format!(
            r#"
            INSERT INTO organizations (id, tenant_id, kind, enabled, name)
            VALUES ('o1', 't1', 'internal', 1, '组织一');
            INSERT INTO subjects (id, tenant_id, kind, org_id, enabled, name) VALUES
              ('bad-subject', 't1', 'team', 'o-bad', 1, '类型不明主体'),
              ('u-valid', 't1', 'person', 'o1', 1, '正常用户');
            INSERT INTO virtual_keys (
              id, tenant_id, subject_id, key_hash, enabled, default_project_id, default_application_id,
              default_tool_id, expires_at, key_prefix, created_at, note, allowed_models
            ) VALUES
              ('k-missing', 't1', 'ghost-subject', '{missing_hash}', 1, 'dp-m', 'da-m', 'dt-m',
               '2999-12-31T23:59:59Z', 'sk-missing', '2026-02-01T00:00:00Z', '缺主体', 'claude-x'),
              ('k-badkind', 't1', 'bad-subject', '{badkind_hash}', 1, 'dp-b', 'da-b', 'dt-b',
               '2999-12-31T23:59:59Z', 'sk-badkind', '2026-02-02T00:00:00Z', '类型不明', 'claude-x'),
              ('k-valid', 't1', 'u-valid', '{valid_hash}', 1, 'dp-v', 'da-v', 'dt-v',
               '2999-12-31T23:59:59Z', 'sk-valid', '2026-02-03T00:00:00Z', '正常密钥', 'claude-x');
            "#
        ),
    )
    .await;
    let before_rows = snapshot_table(&keys, "virtual_keys", &["id"]).await;

    let backups = dir.join("backups");
    let (code, report, stderr) = migrate(&[
        "--keys".into(),
        keys.display().to_string(),
        "--backup-dir".into(),
        backups.display().to_string(),
    ])
    .await;
    assert_eq!(code, 0, "{report} {stderr}");
    let store = report_store(&report, "keys");
    assert_eq!(store["ok"], json!(true), "{store}");
    assert_eq!(store["after_version"], json!(14), "{store}");

    let after_rows = snapshot_table(&keys, "virtual_keys", &["id"]).await;
    assert_rows_keep_columns(
        &before_rows,
        &after_rows,
        &["subject_id"],
        "缺主体老密钥属性",
    );
    let pool = read_pool(&keys).await;
    let rows: Vec<MissingSubjectKeyRow> = sqlx::query_as(
        "SELECT id, user_id, agent_id, organization_id, team_id FROM virtual_keys ORDER BY id",
    )
    .fetch_all(&pool)
    .await
    .expect("读缺主体密钥归属");
    pool.close().await;
    assert_eq!(
        rows,
        vec![
            ("k-badkind".into(), None, None, Some("o-bad".into()), None),
            ("k-missing".into(), None, None, None, None),
            (
                "k-valid".into(),
                Some("u-valid".into()),
                None,
                Some("o1".into()),
                None
            ),
        ],
        "主体不存在时三列全空；类型不明时只保留旧主体 org_id；正常主体照常归属"
    );
    let total: i64 = {
        let pool = read_pool(&keys).await;
        let count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM virtual_keys")
            .fetch_one(&pool)
            .await
            .expect("数密钥");
        pool.close().await;
        count
    };
    assert_eq!(total, 3, "缺主体密钥不得被删除");

    let (_upstream, gw) = spawn_gateway_with_keys(&keys).await;
    assert_eq!(
        post_messages_status(&gw, "b2-missing-key").await,
        401,
        "主体缺失的老密钥应按缺少归属拒绝"
    );
    assert_eq!(
        post_messages_status(&gw, "b2-badkind-key").await,
        401,
        "主体类型不明的老密钥应按缺少归属拒绝"
    );
    assert_eq!(
        post_messages_status(&gw, "b2-valid-key").await,
        200,
        "同一身份库里正常主体的老密钥应放行，作为 401 的对照"
    );
}

/// 边界 3：用量库停在 v4，明细按原形状（不含 user_id / team_id / agent_id）写入，确保真正执行 v5 回填；
/// 同一条命令同时传身份库且 vk-1 在身份库指向真实用户，验证只按明细自带的 subject_kind / subject_id
/// 归户、不按 virtual_key_id 回查身份库；已有 user_id 与 agent_id 不覆盖，缺少可识别主体的明细
/// 归属为空（NULL 或空串）、一条不删，仍计入日汇总空归属桶。
#[tokio::test]
async fn usage_events_without_recognizable_subject_stay_unattributed() {
    let dir = temp_dir("268-boundary3");
    let usage = create_usage_v4_with_customer_column(&dir, "boundary3").await;
    assert_eq!(max_migration_version(&usage).await, 4);
    let before_columns = columns(&usage, "usage_events").await;
    for column in ["user_id", "team_id", "agent_id"] {
        assert!(
            !before_columns.iter().any(|name| name == column),
            "v4 样本不应有 {column} 列，才能验证 v5 回填执行：{before_columns:?}"
        );
    }
    exec(
        &usage,
        r#"
        INSERT INTO usage_events (
          request_id, ts, tenant_id, virtual_key_id, subject_kind, subject_id, org_id, org_kind,
          project_id, application_id, provider, model, endpoint_id, status_code, tokens_in, tokens_out,
          cached_tokens, usage_state, customer_id
        ) VALUES
          ('e-null-kind', '2026-12-15T04:00:00Z', 't1', 'vk-1', NULL, 'u1', 'o1', 'internal', 'p1', 'a1', 'ds', 'm1', 'ep1', 200, 1, 1, 0, 'captured', 'c1'),
          ('e-empty-id', '2026-12-15T04:00:00Z', 't1', 'vk-1', 'person', '', 'o1', 'internal', 'p1', 'a1', 'ds', 'm1', 'ep1', 200, 1, 1, 0, 'captured', 'c2'),
          ('e-null-id', '2026-12-15T04:00:00Z', 't1', 'vk-1', 'person', NULL, 'o1', 'internal', 'p1', 'a1', 'ds', 'm1', 'ep1', 200, 1, 1, 0, 'captured', 'c1'),
          ('e-empty-agent-id', '2026-12-15T04:00:00Z', 't1', 'vk-1', 'agent', '', 'o1', 'internal', 'p1', 'a1', 'ds', 'm1', 'ep1', 200, 1, 1, 0, 'captured', 'c2'),
          ('e-unknown-kind', '2026-12-15T04:00:00Z', 't1', 'vk-1', 'service', 's1', 'o1', 'internal', 'p1', 'a1', 'ds', 'm1', 'ep1', 200, 1, 1, 0, 'captured', 'c1'),
          ('e-person', '2026-12-15T04:00:00Z', 't1', 'vk-1', 'person', 'u-person', 'o1', 'internal', 'p1', 'a1', 'ds', 'm1', 'ep1', 200, 2, 1, 0, 'captured', 'c1'),
          ('e-agent', '2026-12-15T04:00:00Z', 't1', 'vk-1', 'agent', 'a-agent', 'o1', 'internal', 'p1', 'a1', 'ds', 'm1', 'ep1', 200, 3, 2, 0, 'captured', 'c2');
        INSERT INTO usage_daily (
          day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id,
          status_code, calls, failed, rejected, tokens_in, tokens_out, cached_tokens, not_captured, last_ts,
          user_id, team_id, agent_id, customer_id
        ) VALUES
          ('2026-12-15', 'o1', 'internal', 'p1', 'a1', 'vk-1', 'm1', 'ds', 'ep1', 200, 99, 0, 0, 999, 999, 0, 0, '2026-12-15T04:00:00Z', '', '', '', 'c1'),
          ('2026-12-15', 'o1', 'internal', 'p1', 'a1', 'vk-1', 'm1', 'ds', 'ep1', 200, 199, 0, 0, 999, 999, 0, 0, '2026-12-15T04:00:00Z', '', '', '', 'c2');
        "#,
    )
    .await;
    // 遗留库手工先补出 user_id 列，用来覆盖「已有新维度值不覆盖」；其余明细仍按 v4 原形状插入。
    exec(&usage, "ALTER TABLE usage_events ADD COLUMN user_id TEXT;").await;
    exec(
        &usage,
        r#"
        INSERT INTO usage_events (
          request_id, ts, tenant_id, virtual_key_id, subject_kind, subject_id, org_id, org_kind,
          project_id, application_id, provider, model, endpoint_id, status_code, tokens_in, tokens_out,
          cached_tokens, usage_state, customer_id, user_id
        ) VALUES
          ('e-existing-user', '2026-12-15T04:00:00Z', 't1', 'vk-1', 'person', 'u-other', 'o1', 'internal', 'p1', 'a1', 'ds', 'm1', 'ep1', 200, 4, 3, 0, 'captured', 'c1', 'u-existing');
        "#,
    )
    .await;
    // 同法手工补出 agent_id 列并插入一条已有 agent_id 的 agent 明细，覆盖「已有 agent_id 不覆盖」。
    exec(&usage, "ALTER TABLE usage_events ADD COLUMN agent_id TEXT;").await;
    exec(
        &usage,
        r#"
        INSERT INTO usage_events (
          request_id, ts, tenant_id, virtual_key_id, subject_kind, subject_id, org_id, org_kind,
          project_id, application_id, provider, model, endpoint_id, status_code, tokens_in, tokens_out,
          cached_tokens, usage_state, customer_id, user_id, agent_id
        ) VALUES
          ('e-existing-agent', '2026-12-15T04:00:00Z', 't1', 'vk-1', 'agent', 'a-other', 'o1', 'internal', 'p1', 'a1', 'ds', 'm1', 'ep1', 200, 5, 4, 0, 'captured', 'c2', NULL, 'a-existing');
        "#,
    )
    .await;
    let pool = read_pool(&usage).await;
    let preexisting_user: Option<String> =
        sqlx::query_scalar("SELECT user_id FROM usage_events WHERE request_id = 'e-existing-user'")
            .fetch_one(&pool)
            .await
            .expect("读迁移前已有 user_id");
    let preexisting_agent: Option<String> = sqlx::query_scalar(
        "SELECT agent_id FROM usage_events WHERE request_id = 'e-existing-agent'",
    )
    .fetch_one(&pool)
    .await
    .expect("读迁移前已有 agent_id");
    let null_user_rows: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM usage_events WHERE request_id <> 'e-existing-user' AND user_id IS NULL",
    )
    .fetch_one(&pool)
    .await
    .expect("数迁移前空 user_id 明细");
    pool.close().await;
    assert_eq!(preexisting_user.as_deref(), Some("u-existing"));
    assert_eq!(preexisting_agent.as_deref(), Some("a-existing"));
    assert_eq!(null_user_rows, 8, "其余明细应还没有 user_id，留待 v5 回填");

    // 同一条命令带身份库：vk-1 在身份库里已有归属真实用户 u-key-owner，
    // 用来证伪「按 virtual_key_id 回查身份库给缺主体明细补归属」。
    let keys = dir.join("keys.db");
    std::fs::File::create(&keys).expect("建身份库");
    let (code, report, stderr) = migrate(&["--keys".into(), keys.display().to_string()]).await;
    assert_eq!(code, 0, "造身份参考库失败：{report} {stderr}");
    exec(
        &keys,
        r#"
        INSERT INTO organizations (id, tenant_id, kind, enabled, name)
        VALUES ('o1', 't1', 'internal', 1, '组织一');
        INSERT INTO users (id, tenant_id, kind, enabled) VALUES ('u-key-owner', 't1', 'internal', 1);
        INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id)
        VALUES ('vk-1', 't1', 'hash-vk1', 1, 'u-key-owner', 'o1');
        "#,
    )
    .await;
    let registry = latest_registry_with_offset(&dir, "boundary3", "+08:00").await;
    let backups = dir.join("backups");
    let (code, report, stderr) = migrate(&[
        "--registry".into(),
        registry.display().to_string(),
        "--keys".into(),
        keys.display().to_string(),
        "--usage".into(),
        usage.display().to_string(),
        "--backup-dir".into(),
        backups.display().to_string(),
    ])
    .await;
    assert_eq!(code, 0, "{report} {stderr}");
    let store = report_store(&report, "usage");
    assert_eq!(store["ok"], json!(true), "{store}");
    assert_eq!(store["before_version"], json!(4), "{store}");
    assert_eq!(store["after_version"], json!(10), "{store}");
    assert_eq!(
        applied_versions_of(store),
        vec![5, 6, 7, 8, 9, 10],
        "v5 回填、v6 重建、v8 计量结构与 v9 上游尝试与半开探测列应实际执行：{store}"
    );
    let keys_store = report_store(&report, "keys");
    assert_eq!(keys_store["ok"], json!(true), "{keys_store}");
    assert_eq!(keys_store["after_version"], json!(14), "{keys_store}");

    let pool = read_pool(&usage).await;
    let columns_now = columns(&usage, "usage_events").await;
    for column in [
        "subject_kind",
        "subject_id",
        "user_id",
        "team_id",
        "agent_id",
    ] {
        assert!(
            columns_now.iter().any(|name| name == column),
            "迁移后应有 {column} 列：{columns_now:?}"
        );
    }
    assert!(
        !columns_now.iter().any(|name| name == "customer_id"),
        "v6 应去掉明细 customer_id 列：{columns_now:?}"
    );
    let events_count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM usage_events")
        .fetch_one(&pool)
        .await
        .expect("数明细");
    let totals: (i64, i64) = sqlx::query_as(
        "SELECT COALESCE(SUM(tokens_in), 0), COALESCE(SUM(tokens_out), 0) FROM usage_events",
    )
    .fetch_one(&pool)
    .await
    .expect("统计明细 token");
    assert_eq!(
        events_count, 9,
        "明细一条不删（5 条缺主体 + person + agent + 已有 user_id + 已有 agent_id）"
    );
    assert_eq!(totals, (19, 15));
    let vk_rows: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM usage_events WHERE virtual_key_id = 'vk-1'")
            .fetch_one(&pool)
            .await
            .expect("数带 virtual_key_id 的明细");
    assert_eq!(vk_rows, 9, "样本明细都带 virtual_key_id='vk-1'");
    let attribution: Vec<IdentityAttributionRow> = sqlx::query_as(
        "SELECT request_id, user_id, agent_id, team_id FROM usage_events ORDER BY request_id",
    )
    .fetch_all(&pool)
    .await
    .expect("读归属列");
    let attribution: Vec<IdentityAttributionRow> = attribution
        .into_iter()
        .map(|(id, user_id, agent_id, team_id)| {
            (
                id,
                normalize_empty_text(user_id),
                normalize_empty_text(agent_id),
                normalize_empty_text(team_id),
            )
        })
        .collect();
    assert_eq!(
        attribution,
        vec![
            ("e-agent".into(), None, Some("a-agent".into()), None),
            ("e-empty-agent-id".into(), None, None, None),
            ("e-empty-id".into(), None, None, None),
            ("e-existing-agent".into(), None, Some("a-existing".into()), None),
            (
                "e-existing-user".into(),
                Some("u-existing".into()),
                None,
                None
            ),
            ("e-null-id".into(), None, None, None),
            ("e-null-kind".into(), None, None, None),
            ("e-person".into(), Some("u-person".into()), None, None),
            ("e-unknown-kind".into(), None, None, None),
        ],
        "v5 只按 subject_kind / subject_id 回填对应用户或智能体；已有 user_id 与 agent_id 不覆盖；空主体（NULL 或空串）不归户，不按 virtual_key_id 回查身份库"
    );
    let daily: Vec<(String, i64, i64, i64, String, String, String)> = sqlx::query_as(
        "SELECT day, calls, tokens_in, tokens_out, user_id, team_id, agent_id FROM usage_daily ORDER BY day, user_id, agent_id",
    )
    .fetch_all(&pool)
    .await
    .expect("读日汇总");
    let daily_totals: (i64, i64, i64) = sqlx::query_as(
        "SELECT COALESCE(SUM(calls), 0), COALESCE(SUM(tokens_in), 0), COALESCE(SUM(tokens_out), 0) FROM usage_daily",
    )
    .fetch_one(&pool)
    .await
    .expect("统计日汇总");
    pool.close().await;
    assert_eq!(
        daily,
        vec![
            (
                "2026-12-15".into(),
                5,
                5,
                5,
                "".into(),
                "".into(),
                "".into()
            ),
            (
                "2026-12-15".into(),
                1,
                3,
                2,
                "".into(),
                "".into(),
                "a-agent".into()
            ),
            (
                "2026-12-15".into(),
                1,
                5,
                4,
                "".into(),
                "".into(),
                "a-existing".into()
            ),
            (
                "2026-12-15".into(),
                1,
                4,
                3,
                "u-existing".into(),
                "".into(),
                "".into()
            ),
            (
                "2026-12-15".into(),
                1,
                2,
                1,
                "u-person".into(),
                "".into(),
                "".into()
            ),
        ],
        "空归属明细仍合并到空归属桶，已有 user_id 保留，日汇总按明细重建且不沿用旧日汇总的 99/199"
    );
    assert_eq!(daily_totals, (9, 19, 15), "日汇总合计应等于明细合计");
}

/// 边界 4：客户作用域配额策略、客户资料与客户维度明细/旧日汇总一起清退——策略删除且不转换，
/// 其他策略原样保留，客户表消失，明细与按剩余维度重建的日汇总总量一致。
#[tokio::test]
async fn customer_dimension_and_customer_policies_are_removed_without_data_loss() {
    let dir = temp_dir("268-boundary4");
    let registry = dir.join("registry.db");
    create_registry_v10(
        &registry,
        "+08:00",
        r#"
        INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, limit_mode, overage_action, reason, updated_by, updated_at) VALUES
          ('customer', 'customer-1', 'month', 5000000, 100000, 500, 'hard', 'reject', '客户预算', 'admin', '2026-12-01T00:00:00Z'),
          ('org', 'org-1', 'month', 1000000, 200000, 500, 'hard', 'reject', '组织预算', 'admin', '2026-12-02T00:00:00Z'),
          ('agent', 'agent-1', 'day', NULL, 5000, 100, 'soft', 'alert', 'Agent 预算', 'admin', '2026-12-03T00:00:00Z');
        "#,
    )
    .await;
    let policies_before =
        snapshot_table(&registry, "quota_policies", &["scope_kind", "scope_id"]).await;

    let keys = dir.join("keys.db");
    std::fs::File::create(&keys).expect("建身份库");
    let (code, report, stderr) = migrate(&["--keys".into(), keys.display().to_string()]).await;
    assert_eq!(code, 0, "造身份参考库失败：{report} {stderr}");
    exec(
        &keys,
        r#"
        DELETE FROM schema_migrations WHERE version > 10;
        ALTER TABLE virtual_keys DROP COLUMN key_alias;
        ALTER TABLE organizations DROP COLUMN models;
        CREATE TABLE customers (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, alias TEXT, metadata TEXT, budget_id TEXT, spend_micros INTEGER NOT NULL DEFAULT 0, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT);
        INSERT INTO customers VALUES ('cust-1', 't1', '老客户', 'alias', '{}', 'budget-cust', 777777, 'admin', '2026-01-01T00:00:00Z', 'admin', '2026-01-02T00:00:00Z');
        INSERT INTO organizations (id, tenant_id, kind, enabled, name)
        VALUES ('o1', 't1', 'internal', 1, '组织一');
        INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status, name, budget_id, spend_micros)
        VALUES ('u1', 't1', 'internal', 'u1', '张三', 1, 'active', '张三', NULL, 0);
        INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
        VALUES ('u1', 'o1', 'org_member', 1);
        INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id)
        VALUES ('vk-1', 't1', 'hash-vk1', 1, 'u1', 'o1');
        "#,
    )
    .await;
    let users_before = snapshot_table(&keys, "users", &["id"]).await;

    let usage = create_usage_v4_with_customer_column(&dir, "boundary4").await;
    exec(
        &usage,
        r#"
        INSERT INTO usage_events (
          request_id, ts, tenant_id, virtual_key_id, subject_kind, subject_id, org_id, org_kind,
          project_id, application_id, provider, model, endpoint_id, status_code, tokens_in, tokens_out,
          cached_tokens, usage_state, customer_id
        ) VALUES
          ('e1', '2026-12-15T04:00:00Z', 't1', 'vk-1', 'person', 'u1', 'o1', 'internal', 'p1', 'a1', 'ds', 'm1', 'ep1', 200, 8, 4, 1, 'captured', 'c1'),
          ('e2', '2026-12-15T04:00:00Z', 't1', 'vk-1', 'person', 'u1', 'o1', 'internal', 'p1', 'a1', 'ds', 'm1', 'ep1', 200, 2, 1, 0, 'captured', 'c2'),
          ('e3', '2026-12-15T04:00:00Z', 't1', 'vk-1', 'agent', 'a1', 'o1', 'internal', 'p1', 'a1', 'ds', 'm1', 'ep1', 200, 3, 1, 0, 'captured', 'c1'),
          ('e4', '2026-12-15T04:00:00Z', 't1', 'vk-1', 'person', 'u1', 'o1', 'internal', 'p1', 'a1', 'ds', 'm1', 'ep1', 500, 5, 2, 0, 'captured', 'c1'),
          ('e5', '2026-12-15T04:00:00Z', 't1', 'vk-1', 'person', 'u1', 'o1', 'internal', 'p1', 'a1', 'ds', 'm1', 'ep1', 401, 0, 0, 0, 'captured', 'c2');
        INSERT INTO usage_daily (
          day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id,
          status_code, calls, failed, rejected, tokens_in, tokens_out, cached_tokens, not_captured, last_ts,
          user_id, team_id, agent_id, customer_id
        ) VALUES
          ('2026-12-15', 'o1', 'internal', 'p1', 'a1', 'vk-1', 'm1', 'ds', 'ep1', 200, 50, 0, 0, 500, 500, 0, 0, '2026-12-15T04:00:00Z', 'u1', '', '', 'c1'),
          ('2026-12-15', 'o1', 'internal', 'p1', 'a1', 'vk-1', 'm1', 'ds', 'ep1', 200, 60, 0, 0, 600, 600, 0, 0, '2026-12-15T04:00:00Z', 'u1', '', '', 'c2');
        "#,
    )
    .await;

    let stores = ThreeStores {
        registry: registry.clone(),
        keys: keys.clone(),
        usage: usage.clone(),
    };
    let backups = dir.join("backups");
    let (code, report, stderr) = migrate(&args_for_three(&stores, Some(&backups))).await;
    assert_eq!(code, 0, "{report} {stderr}");
    assert_eq!(report["ok"], json!(true), "{report}");
    assert_eq!(
        report_store(&report, "registry")["after_version"],
        json!(13)
    );
    assert_eq!(report_store(&report, "keys")["after_version"], json!(14));
    assert_eq!(report_store(&report, "usage")["after_version"], json!(10));

    let policies_after =
        snapshot_table(&registry, "quota_policies", &["scope_kind", "scope_id"]).await;
    let mut expected_policies = policies_before.clone();
    expected_policies
        .retain(|_, row| row.get("scope_kind").map(String::as_str) != Some("'customer'"));
    assert_eq!(
        policies_after, expected_policies,
        "客户策略删除且不转换，组织与 Agent 策略原样保留"
    );
    let pool = read_pool(&registry).await;
    let customer_left: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM quota_policies WHERE scope_id = 'customer-1'")
            .fetch_one(&pool)
            .await
            .expect("查客户策略残留");
    pool.close().await;
    assert_eq!(customer_left, 0);
    assert!(
        statement_fails(
            &registry,
            "INSERT INTO quota_policies (scope_kind, scope_id) VALUES ('customer', 'customer-2')",
            "客户作用域应被约束拒绝"
        )
        .await
    );
    exec(
        &registry,
        "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests) VALUES ('agent', 'agent-new', 'month', 9);",
    )
    .await;
    let pool = read_pool(&registry).await;
    let agent_policy: i64 = sqlx::query_scalar(
        "SELECT max_requests FROM quota_policies WHERE scope_kind = 'agent' AND scope_id = 'agent-new'",
    )
    .fetch_one(&pool)
    .await
    .expect("agent 策略应可写入并读取");
    pool.close().await;
    assert_eq!(agent_policy, 9);

    let keys_tables = table_names(&keys).await;
    assert!(
        !keys_tables.contains(&"customers".to_string()),
        "客户资料表应删除：{keys_tables:?}"
    );
    let users_after = snapshot_table(&keys, "users", &["id"]).await;
    assert_eq!(users_before, users_after, "客户资料不得转给任何用户");
    let pool = read_pool(&keys).await;
    let leaked_customer: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM users WHERE id = 'cust-1' OR budget_id = 'budget-cust' OR spend_micros = 777777",
    )
    .fetch_one(&pool)
    .await
    .expect("查客户数据残留");
    let team_count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM teams")
        .fetch_one(&pool)
        .await
        .expect("数团队");
    pool.close().await;
    assert_eq!(leaked_customer, 0, "客户原额度、预算编号与累计消费不应转移");
    assert_eq!(team_count, 0);

    let pool = read_pool(&usage).await;
    assert!(
        !columns(&usage, "usage_events")
            .await
            .iter()
            .any(|name| name == "customer_id"),
        "usage_events 应去掉客户列"
    );
    assert!(
        !columns(&usage, "usage_daily")
            .await
            .iter()
            .any(|name| name == "customer_id"),
        "usage_daily 应去掉客户列"
    );
    let events_totals: (i64, i64, i64, i64, i64, i64) = sqlx::query_as(
        "SELECT COUNT(*), SUM(tokens_in), SUM(tokens_out), SUM(cached_tokens),          SUM(CASE WHEN status_code >= 500 THEN 1 ELSE 0 END),          SUM(CASE WHEN status_code IN (401, 429) THEN 1 ELSE 0 END) FROM usage_events",
    )
    .fetch_one(&pool)
    .await
    .expect("统计明细");
    assert_eq!(events_totals, (5, 18, 8, 1, 1, 1), "历史明细应全部保留");
    let daily_after: Vec<DailySummaryRow> =
        sqlx::query_as(
            "SELECT day, user_id, agent_id, status_code, calls, tokens_in, tokens_out, cached_tokens, failed, rejected              FROM usage_daily ORDER BY user_id, agent_id, status_code",
        )
        .fetch_all(&pool)
        .await
        .expect("读日汇总");
    let daily_totals: (i64, i64, i64, i64, i64, i64) = sqlx::query_as(
        "SELECT COALESCE(SUM(calls), 0), COALESCE(SUM(tokens_in), 0), COALESCE(SUM(tokens_out), 0),          COALESCE(SUM(cached_tokens), 0), COALESCE(SUM(failed), 0), COALESCE(SUM(rejected), 0) FROM usage_daily",
    )
    .fetch_one(&pool)
    .await
    .expect("统计日汇总");
    pool.close().await;
    assert_eq!(
        daily_after,
        vec![
            (
                "2026-12-15".into(),
                "".into(),
                "a1".into(),
                200,
                1,
                3,
                1,
                0,
                0,
                0
            ),
            (
                "2026-12-15".into(),
                "u1".into(),
                "".into(),
                200,
                2,
                10,
                5,
                1,
                0,
                0
            ),
            (
                "2026-12-15".into(),
                "u1".into(),
                "".into(),
                401,
                1,
                0,
                0,
                0,
                0,
                1
            ),
            (
                "2026-12-15".into(),
                "u1".into(),
                "".into(),
                500,
                1,
                5,
                2,
                0,
                1,
                0
            ),
        ],
        "日汇总应由明细按剩余维度合并重建（不沿用旧汇总 50/60）"
    );
    assert_eq!(
        daily_totals,
        (5, 18, 8, 1, 1, 1),
        "日汇总调用、失败、拒绝与 token 合计应与明细一致，总量不变"
    );
}

/// 团队规则：迁移不新建团队、不把组织成员复制成团队关系、不给密钥/项目/旧模型用量补 team_id；
/// 明细原有 team_id 保留。
#[tokio::test]
async fn migration_does_not_backfill_teams_and_keeps_existing_usage_team() {
    let dir = temp_dir("268-team");
    let keys = dir.join("keys.db");
    create_legacy_keys_v6(&keys).await;
    exec(
        &keys,
        r#"
        INSERT INTO organizations (id, tenant_id, kind, enabled, name)
        VALUES ('o1', 't1', 'internal', 1, '组织一');
        INSERT INTO subjects (id, tenant_id, kind, org_id, enabled, name) VALUES
          ('u1', 't1', 'person', 'o1', 1, '张三'),
          ('a1', 't1', 'agent', 'o1', 1, '助手一');
        INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled)
        VALUES ('project', 'p1', 't1', '老项目', 1);
        INSERT INTO virtual_keys (id, tenant_id, subject_id, key_hash, enabled) VALUES
          ('k-person', 't1', 'u1', 'hash-team-person', 1),
          ('k-agent', 't1', 'a1', 'hash-team-agent', 1);
        "#,
    )
    .await;

    let usage = create_usage_v5(&dir, "team").await;
    exec(
        &usage,
        r#"
        INSERT INTO usage_events (
          request_id, ts, tenant_id, virtual_key_id, subject_kind, subject_id, org_id, org_kind,
          project_id, application_id, provider, model, endpoint_id, status_code, tokens_in, tokens_out,
          cached_tokens, usage_state, user_id, team_id, agent_id, customer_id
        ) VALUES
          ('e-old-person', '2026-12-15T04:00:00Z', 't1', 'k-person', 'person', 'u1', 'o1', 'internal', 'p1', 'a1', 'ds', 'm1', 'ep1', 200, 2, 1, 0, 'captured', 'u1', NULL, NULL, NULL),
          ('e-team-keep', '2026-12-15T04:00:00Z', 't1', 'k-person', 'person', 'u1', 'o1', 'internal', 'p1', 'a1', 'ds', 'm1', 'ep1', 200, 3, 1, 0, 'captured', 'u1', 'team-keep', NULL, NULL);
        "#,
    )
    .await;
    let registry = latest_registry_with_offset(&dir, "team", "+08:00").await;
    let stores = ThreeStores {
        registry: registry.clone(),
        keys: keys.clone(),
        usage: usage.clone(),
    };
    let backups = dir.join("backups");
    let (code, report, stderr) = migrate(&args_for_three(&stores, Some(&backups))).await;
    assert_eq!(code, 0, "{report} {stderr}");
    assert_eq!(report_store(&report, "keys")["after_version"], json!(14));
    assert_eq!(report_store(&report, "usage")["after_version"], json!(10));

    let pool = read_pool(&keys).await;
    let team_count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM teams")
        .fetch_one(&pool)
        .await
        .expect("数团队");
    let team_member_count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM team_memberships")
        .fetch_one(&pool)
        .await
        .expect("数团队成员");
    let memberships: Vec<(String, String, String, i64)> = sqlx::query_as(
        "SELECT user_id, organization_id, user_role, enabled FROM organization_memberships ORDER BY user_id",
    )
    .fetch_all(&pool)
    .await
    .expect("读组织成员");
    let project_team: Option<String> =
        sqlx::query_scalar("SELECT team_id FROM projects WHERE id = 'p1'")
            .fetch_one(&pool)
            .await
            .expect("读项目团队");
    let key_team: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM virtual_keys WHERE team_id IS NOT NULL")
            .fetch_one(&pool)
            .await
            .expect("数密钥团队归属");
    pool.close().await;
    assert_eq!(team_count, 0, "迁移不应新建团队");
    assert_eq!(team_member_count, 0, "迁移不应把组织成员复制成团队关系");
    assert_eq!(
        memberships,
        vec![("u1".into(), "o1".into(), "org_member".into(), 1)],
        "迁移用户只在原组织有成员关系"
    );
    assert_eq!(project_team, None, "迁移项目 team_id 应为空");
    assert_eq!(key_team, 0, "密钥不应补团队归属");
    let pool = read_pool(&keys).await;
    let agent_key_team: Option<String> =
        sqlx::query_scalar("SELECT team_id FROM virtual_keys WHERE id = 'k-agent'")
            .fetch_one(&pool)
            .await
            .expect("读 Agent 密钥团队");
    pool.close().await;
    assert_eq!(agent_key_team, None);

    let pool = read_pool(&usage).await;
    let events: Vec<(String, Option<String>)> =
        sqlx::query_as("SELECT request_id, team_id FROM usage_events ORDER BY request_id")
            .fetch_all(&pool)
            .await
            .expect("读用量团队维度");
    assert_eq!(
        events,
        vec![
            ("e-old-person".into(), None),
            ("e-team-keep".into(), Some("team-keep".into())),
        ],
        "旧模型明细 team_id 为空，明细原有 team_id 保留"
    );
    let daily: Vec<(String, i64, i64)> =
        sqlx::query_as("SELECT team_id, calls, tokens_in FROM usage_daily ORDER BY team_id")
            .fetch_all(&pool)
            .await
            .expect("读日汇总团队维度");
    pool.close().await;
    assert_eq!(
        daily,
        vec![("".into(), 1, 2), ("team-keep".into(), 1, 3)],
        "日汇总不应给旧明细补 team_id，已有值保留"
    );
}

/// 手工补列旧库（v9）：版本低于 9 且旧表带 subject_id、手工补了 blocked=1、key_alias 非空值与
/// 非标准手工列 manual_note，迁移只删 subject_id，封禁、别名、manual_note 与其余列和值全部保留，
/// 密钥仍封禁；与全新迁移比对结构与约束时排除 manual_note 这一列。
#[tokio::test]
async fn manual_blocked_and_alias_columns_survive_v9_column_drop() {
    let dir = temp_dir("268-manual-v9");
    let keys = dir.join("keys.db");
    create_keys_v8_with_manual_columns(&keys).await;
    let blocked_hash = sha256_hex("v9-blocked-key");
    let plain_hash = sha256_hex("v9-plain-key");
    exec(
        &keys,
        &format!(
            r#"
            INSERT INTO organizations (id, tenant_id, kind, enabled, name)
            VALUES ('o1', 't1', 'internal', 1, '组织一');
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status, name)
            VALUES ('u1', 't1', 'internal', 'u1', '张三', 1, 'active', '张三');
            INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
            VALUES ('u1', 'o1', 'org_member', 1);
            INSERT INTO subjects (id, tenant_id, kind, org_id, enabled, name)
            VALUES ('u1', 't1', 'person', 'o1', 1, '张三');
            INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled)
            VALUES ('project', 'p-legacy', 't1', '老项目', 1), ('application', 'app-1', 't1', '应用一', 1);
            INSERT INTO virtual_keys (
              id, tenant_id, subject_id, key_hash, enabled, default_project_id, default_application_id,
              default_tool_id, expires_at, key_prefix, created_at, note, allowed_models, user_id,
              organization_id, team_id, project_id, agent_id, is_service_account, metadata, blocked, key_alias,
              manual_note
            ) VALUES
              ('k-blocked', 't1', 'u1', '{blocked_hash}', 1, 'dp-b', 'da-b', 'dt-b',
               '2999-12-31T23:59:59Z', 'sk-blocked', '2026-03-01T00:00:00Z', '封禁密钥', 'claude-x', 'u1',
               'o1', NULL, NULL, NULL, 0, NULL, 1, 'legacy-alias', '运维手工备注-封禁'),
              ('k-plain', 't1', 'u1', '{plain_hash}', 1, 'dp-p', NULL, NULL,
               '2999-12-31T23:59:59Z', 'sk-plain', '2026-03-02T00:00:00Z', '普通密钥', 'claude-x', 'u1',
               'o1', NULL, NULL, NULL, 0, NULL, 0, 'plain-alias', '运维手工备注-普通');
            "#
        ),
    )
    .await;
    let before_rows = snapshot_table(&keys, "virtual_keys", &["id"]).await;
    let before_version = max_migration_version(&keys).await;
    assert!(before_version < 9, "样本版本应低于 9：{before_version}");

    let backups = dir.join("backups");
    let (code, report, stderr) = migrate(&[
        "--keys".into(),
        keys.display().to_string(),
        "--backup-dir".into(),
        backups.display().to_string(),
    ])
    .await;
    assert_eq!(code, 0, "{report} {stderr}");
    let store = report_store(&report, "keys");
    assert_eq!(store["ok"], json!(true), "{store}");
    assert_eq!(store["before_version"], json!(8), "{store}");
    assert_eq!(store["after_version"], json!(14), "{store}");

    let after_columns = columns(&keys, "virtual_keys").await;
    assert!(
        !after_columns.iter().any(|name| name == "subject_id"),
        "v9 应删掉 subject_id 列：{after_columns:?}"
    );
    assert!(
        after_columns.iter().any(|name| name == "manual_note"),
        "非标准手工列 manual_note 应保留：{after_columns:?}"
    );
    let after_rows = snapshot_table(&keys, "virtual_keys", &["id"]).await;
    assert_rows_keep_columns(
        &before_rows,
        &after_rows,
        &["subject_id"],
        "手工补列旧库密钥属性（含 blocked / key_alias / manual_note）",
    );
    let pool = read_pool(&keys).await;
    let preserved: Vec<(String, i64, Option<String>, Option<String>)> =
        sqlx::query_as("SELECT id, blocked, key_alias, manual_note FROM virtual_keys ORDER BY id")
            .fetch_all(&pool)
            .await
            .expect("读封禁、别名与手工列");
    pool.close().await;
    assert_eq!(
        preserved,
        vec![
            (
                "k-blocked".into(),
                1,
                Some("legacy-alias".into()),
                Some("运维手工备注-封禁".into())
            ),
            (
                "k-plain".into(),
                0,
                Some("plain-alias".into()),
                Some("运维手工备注-普通".into())
            ),
        ],
        "blocked=1、key_alias 与 manual_note 原值应保留，封禁密钥仍封禁"
    );
    let reference = fresh_keys_reference(&dir).await;
    assert_eq!(
        structure_signature_skipping(&keys, &["manual_note"]).await,
        structure_signature(&reference).await,
        "手工补列旧库迁移后的列与索引应与全新迁移一致（排除非标准手工列 manual_note）"
    );
    assert_eq!(
        constraint_signature_skipping(&keys, &["manual_note"]).await,
        constraint_signature(&reference).await,
        "手工补列旧库迁移后的约束应与全新迁移一致（排除非标准手工列 manual_note）"
    );
    let tables = table_names(&keys).await;
    assert!(!tables.contains(&"subjects".to_string()), "{tables:?}");

    let (_upstream, gw) = spawn_gateway_with_keys(&keys).await;
    assert_eq!(
        post_messages_status(&gw, "v9-blocked-key").await,
        401,
        "封禁密钥迁移后应保持封禁（拒绝）"
    );
    assert_eq!(
        post_messages_status(&gw, "v9-plain-key").await,
        200,
        "未封禁密钥迁移后应可用"
    );
}

const IDENTITY_SCHEMA: &str = include_str!("../../aigateway-admin/scripts/identity-schema.sql");
const INITIAL_SCHEMA_MARKER: &str = "__schema_init__";

async fn keys_schema(gw: &TestGateway, admin: &str) -> Value {
    let resp = chat_client()
        .get(format!("{}/admin/schema", gw.base))
        .header("authorization", format!("Bearer {admin}"))
        .send()
        .await
        .expect("请求 schema");
    assert_eq!(resp.status().as_u16(), 200);
    resp.json().await.expect("schema 是 JSON")
}

async fn execute_identity_script(path: &Path, script: &str, skip_schema_migrations: bool) {
    let cleaned: String = script
        .lines()
        .filter(|line| !line.trim_start().starts_with("--"))
        .collect::<Vec<_>>()
        .join("\n");
    for statement in cleaned.split(';') {
        let statement = statement.trim();
        if statement.is_empty() {
            continue;
        }
        if skip_schema_migrations && statement.to_ascii_lowercase().contains("schema_migrations") {
            continue;
        }
        exec_one(path, statement).await;
    }
}

/// 初始化版本 0 库：用去掉 schema_migrations 的建表脚本形态（无 subject_id、含 blocked / key_alias
/// 列与值）构造版本 0 库跑完整条链，所有列与行值保留、已有新模型密钥归属不被改动；初始化脚本
/// 新建的库带 schema_migrations 最高版本 14，重复迁移是空操作。
#[tokio::test]
async fn version_zero_store_completes_chain_and_schema_script_starts_at_latest() {
    let dir = temp_dir("268-v0");
    let keys = dir.join("keys-v0.db");
    std::fs::File::create(&keys).expect("建版本 0 库文件");
    execute_identity_script(&keys, IDENTITY_SCHEMA, true).await;
    let tables_before = table_names(&keys).await;
    assert!(
        !tables_before.contains(&"schema_migrations".to_string()),
        "版本 0 样本不应带 schema_migrations：{tables_before:?}"
    );
    let v0_columns = columns(&keys, "virtual_keys").await;
    assert!(
        !v0_columns.iter().any(|name| name == "subject_id"),
        "版本 0 样本无 subject_id：{v0_columns:?}"
    );
    for column in ["blocked", "key_alias"] {
        assert!(
            v0_columns.iter().any(|name| name == column),
            "版本 0 样本应有 {column} 列：{v0_columns:?}"
        );
    }

    let blocked_hash = sha256_hex("v0-blocked-key");
    let plain_hash = sha256_hex("v0-plain-key");
    exec(
        &keys,
        &format!(
            r#"
            INSERT INTO organizations (id, tenant_id, kind, enabled, name, models)
            VALUES ('o1', 't1', 'internal', 1, '组织一', NULL);
            INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status, name)
            VALUES ('u1', 't1', 'internal', 'u1', '展示名', 1, 'active', '姓名');
            INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
            VALUES ('u1', 'o1', 'org_member', 1);
            INSERT INTO teams (id, tenant_id, organization_id, name, enabled)
            VALUES ('tm-keep', 't1', 'o1', '已有团队', 1);
            INSERT INTO projects (id, tenant_id, team_id, name, enabled)
            VALUES ('prj-keep', 't1', 'tm-keep', '已有项目', 1);
            INSERT INTO agents (id, tenant_id, name, enabled, kill_switch)
            VALUES ('agent-keep', 't1', '已有助手', 1, 0);
            INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled) VALUES
              ('application', 'app-keep', 't1', '应用', 1),
              ('tool', 'tool-keep', 't1', '工具', 1);
            INSERT INTO virtual_keys (
              id, tenant_id, key_hash, enabled, default_project_id, default_application_id, default_tool_id,
              expires_at, key_prefix, created_at, note, allowed_models, user_id, organization_id, team_id,
              project_id, agent_id, is_service_account, metadata, blocked, key_alias
            ) VALUES
              ('vk-blocked', 't1', '{blocked_hash}', 1, NULL, NULL, NULL, '2999-12-31T23:59:59Z',
               'sk-v0b', '2026-04-01T00:00:00Z', '封禁', 'claude-x', 'u1', 'o1', NULL, NULL, NULL, 0, NULL, 1, 'alias-v0'),
              ('vk-plain', 't1', '{plain_hash}', 1, 'dp', 'da', 'dt', NULL, 'sk-v0p',
               '2026-04-02T00:00:00Z', '普通', 'claude-x', 'u1', 'o1', NULL, NULL, NULL, 0, NULL, 0, NULL);
            "#
        ),
    )
    .await;
    let snapshots_before = (
        snapshot_table(&keys, "virtual_keys", &["id"]).await,
        snapshot_table(&keys, "users", &["id"]).await,
        snapshot_table(&keys, "organizations", &["id"]).await,
        snapshot_table(&keys, "teams", &["id"]).await,
        snapshot_table(&keys, "projects", &["id"]).await,
        snapshot_table(&keys, "agents", &["id"]).await,
        snapshot_table(&keys, "dictionary_entries", &["kind", "id"]).await,
        snapshot_table(
            &keys,
            "organization_memberships",
            &["user_id", "organization_id"],
        )
        .await,
    );

    let backups = dir.join("backups");
    let (code, report, stderr) = migrate(&[
        "--keys".into(),
        keys.display().to_string(),
        "--backup-dir".into(),
        backups.display().to_string(),
    ])
    .await;
    assert_eq!(code, 0, "{report} {stderr}");
    let store = report_store(&report, "keys");
    assert_eq!(store["ok"], json!(true), "{store}");
    assert_eq!(store["before_version"], json!(0), "{store}");
    assert_eq!(store["after_version"], json!(14), "{store}");
    assert_eq!(max_migration_version(&keys).await, 14);
    let migrated_record = migration_record(&keys).await;
    assert_eq!(migrated_record.0, 14);
    assert_ne!(
        migrated_record.1, INITIAL_SCHEMA_MARKER,
        "真实迁移链应写入真实迁移记录：{migrated_record:?}"
    );
    assert!(
        !migrated_record.2.is_empty(),
        "真实迁移记录应有迁移时间：{migrated_record:?}"
    );

    let snapshots_after = (
        snapshot_table(&keys, "virtual_keys", &["id"]).await,
        snapshot_table(&keys, "users", &["id"]).await,
        snapshot_table(&keys, "organizations", &["id"]).await,
        snapshot_table(&keys, "teams", &["id"]).await,
        snapshot_table(&keys, "projects", &["id"]).await,
        snapshot_table(&keys, "agents", &["id"]).await,
        snapshot_table(&keys, "dictionary_entries", &["kind", "id"]).await,
        snapshot_table(
            &keys,
            "organization_memberships",
            &["user_id", "organization_id"],
        )
        .await,
    );
    assert_eq!(
        snapshots_before.0, snapshots_after.0,
        "版本 0 库迁移后密钥全部列与值（含 blocked / key_alias / 新模型归属）应原样保留"
    );
    assert_eq!(snapshots_before.1, snapshots_after.1, "users 行值应保留");
    assert_eq!(
        snapshots_before.2, snapshots_after.2,
        "organizations 行值应保留"
    );
    assert_eq!(snapshots_before.3, snapshots_after.3, "teams 行值应保留");
    assert_eq!(snapshots_before.4, snapshots_after.4, "projects 行值应保留");
    assert_eq!(snapshots_before.5, snapshots_after.5, "agents 行值应保留");
    assert_eq!(
        snapshots_before.6, snapshots_after.6,
        "dictionary_entries application / tool 行值应保留"
    );
    assert_eq!(
        snapshots_before.7, snapshots_after.7,
        "organization_memberships 行值应保留"
    );
    let tables = table_names(&keys).await;
    assert!(!tables.contains(&"subjects".to_string()), "{tables:?}");
    // 说明：SQLite 的 ADD COLUMN 本身会拒绝重复列名，这里的“无重复列”断言在当前实现下不可达，
    // 属于恒真断言；保留作为防御性检查，无害，不作为覆盖证据。
    for table in [
        "virtual_keys",
        "users",
        "organizations",
        "teams",
        "projects",
        "agents",
        "dictionary_entries",
        "organization_memberships",
    ] {
        let names = columns(&keys, table).await;
        let mut unique = names.clone();
        unique.sort();
        unique.dedup();
        assert_eq!(
            names.len(),
            unique.len(),
            "表 {table} 存在重复列：{names:?}"
        );
    }
    assert!(
        statement_fails(
            &keys,
            "INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled) VALUES ('project', 'p-new', 't1', '新项目', 1)",
            "v14 字典约束应只允许 application / tool"
        )
        .await
    );
    exec(
        &keys,
        "INSERT INTO dictionary_entries (kind, id, tenant_id, name, enabled) VALUES ('application', 'app-new', 't1', '新应用', 1);",
    )
    .await;
    let reference = fresh_keys_reference(&dir).await;
    assert_eq!(
        structure_signature(&keys).await,
        structure_signature(&reference).await,
        "版本 0 库跑完整条链后列与索引应与全新迁移一致"
    );
    assert_eq!(
        constraint_signature(&keys).await,
        constraint_signature(&reference).await,
        "版本 0 库跑完整条链后约束应与全新迁移一致"
    );

    let fresh = dir.join("script-fresh.db");
    std::fs::File::create(&fresh).expect("建脚本新库文件");
    execute_identity_script(&fresh, IDENTITY_SCHEMA, false).await;
    let fresh_tables = table_names(&fresh).await;
    assert!(
        fresh_tables.contains(&"schema_migrations".to_string()),
        "初始化脚本新建的库应带 schema_migrations：{fresh_tables:?}"
    );
    assert_eq!(
        max_migration_version(&fresh).await,
        14,
        "初始化脚本应写入 schema_migrations 最高版本 14"
    );
    let fresh_record = migration_record(&fresh).await;
    assert_eq!(fresh_record.0, 14);
    assert_eq!(
        fresh_record.1, INITIAL_SCHEMA_MARKER,
        "初始化脚本应写入可区分的初始化标记：{fresh_record:?}"
    );
    assert!(
        fresh_record.2.is_empty(),
        "初始化记录不应写假迁移时间：{fresh_record:?}"
    );

    let (_upstream, base) = mock_upstream().await;
    let admin = random_token();
    let fresh_path = fresh.to_string_lossy().into_owned();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", fresh_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;
    let body = keys_schema(&gw, &admin).await;
    assert_eq!(
        body["keys"]["migration_version"],
        json!(14),
        "初始化脚本新建库仍报最高版本 14：{body}"
    );
    assert!(
        body["keys"]["last_migration_at"].is_null(),
        "初始化脚本新建库应显示无迁移记录：{body}"
    );
    assert_eq!(body["keys"]["compatible"], json!(true), "{body}");

    let before_bytes = std::fs::read(&fresh).expect("读初始化脚本新库");
    let (code, report, stderr) = migrate(&[
        "--keys".into(),
        fresh.display().to_string(),
        "--backup-dir".into(),
        dir.join("fresh-backups").display().to_string(),
    ])
    .await;
    assert_eq!(code, 0, "{report} {stderr}");
    let store = report_store(&report, "keys");
    assert_eq!(store["ok"], json!(true), "{store}");
    assert_eq!(store["before_version"], json!(14), "{store}");
    assert_eq!(store["after_version"], json!(14), "{store}");
    assert!(
        store["pending"].as_array().expect("pending").is_empty(),
        "{store}"
    );
    assert!(
        store["applied"].as_array().expect("applied").is_empty(),
        "{store}"
    );
    assert!(store.get("backup").is_none(), "空操作不应备份：{store}");
    assert_eq!(
        std::fs::read(&fresh).expect("读重复迁移后的库"),
        before_bytes,
        "初始化脚本新建的库重复迁移应是空操作"
    );
    assert_eq!(
        migration_record(&fresh).await,
        fresh_record,
        "重复迁移不得把初始化记录改成真实迁移"
    );
    let body = keys_schema(&gw, &admin).await;
    assert_eq!(body["keys"]["migration_version"], json!(14), "{body}");
    assert!(
        body["keys"]["last_migration_at"].is_null(),
        "重复迁移后仍应显示无迁移记录：{body}"
    );
}
