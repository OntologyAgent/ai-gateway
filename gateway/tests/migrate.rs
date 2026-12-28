//! M13.1 库结构迁移：经真实二进制证明四件事——
//! 老库补齐、预览不写库、重复跑是空操作、迁移后结构报告有迁移时间且能签发带到期时间的密钥。
//!
//! 这里不测「字节级还原」：`VACUUM INTO` 会重写文件，备份与原文不会逐字节相同；
//! 等价性是逻辑上的（版本、表、列、行）。还原函数本身在 `src/migrate.rs` 的单测里直接验。
mod common;

use common::{chat_client, gateway_bin, mock_upstream, random_token, spawn_gateway, TestGateway};
use serde_json::{json, Value};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::{Connection, Row};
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

// ─── #266 库结构迁移与前置校验 ───────────────────────────────────────────────

const REGISTRY_LATEST: i32 = 11;
const KEYS_LATEST: i32 = 13;
const USAGE_LATEST: i32 = 7;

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
         ALTER TABLE rejected_requests DROP COLUMN organization_id;",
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
        "INSERT INTO schema_migrations (version, name, applied_at)
         VALUES (8, 'from the future', '2030-01-01T00:00:00Z');",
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
    assert_eq!(max_migration_version(&stores.usage).await, 8);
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
        Vec::<i64>::new(),
        "收尾与最后版本同事务，失败后版本记录不应保留已提交步骤：{store}"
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
    assert_eq!(registry["after_version"], json!(11), "{registry}");
    assert_eq!(
        applied_versions_of(registry),
        vec![8, 9, 10, 11],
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
    assert_eq!(max_migration_version(&stores.registry).await, 11);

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
    assert_eq!(registry["after_version"], json!(11), "{registry}");
    assert_eq!(applied_versions_of(registry), vec![8, 9, 10, 11]);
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
    assert_eq!(usage["after_version"], json!(7), "{usage}");
    assert_eq!(applied_versions_of(usage), vec![7], "{usage}");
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
    assert_eq!(max_migration_version(&stores.usage).await, 7);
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
