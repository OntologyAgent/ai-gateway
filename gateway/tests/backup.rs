//! M0.7 备份与恢复：经真实二进制验证 admin backup / admin restore 的多目录备份、预览与恢复流程。
mod common;

use common::gateway_bin;
use serde_json::Value;
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use std::path::{Path, PathBuf};
use std::process::Stdio;

fn temp_dir(tag: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "aigateway-backup-{tag}-{}",
        uuid::Uuid::new_v4().simple()
    ));
    std::fs::create_dir_all(&dir).expect("建临时目录");
    dir
}

async fn seed(path: &Path, table: &str, value: &str) {
    let options = SqliteConnectOptions::new()
        .filename(path)
        .create_if_missing(true);
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(options)
        .await
        .expect("建库");
    sqlx::query(sqlx::AssertSqlSafe(format!(
        "CREATE TABLE {table} (id TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )))
    .execute(&pool)
    .await
    .expect("建表");
    sqlx::query(sqlx::AssertSqlSafe(format!(
        "INSERT INTO {table} VALUES ('row-1', ?1)"
    )))
    .bind(value)
    .execute(&pool)
    .await
    .expect("插行");
    pool.close().await;
}

async fn read_value(path: &Path, table: &str) -> String {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path).read_only(true))
        .await
        .expect("打开读");
    let value = sqlx::query_scalar::<_, String>(sqlx::AssertSqlSafe(format!(
        "SELECT value FROM {table} WHERE id = 'row-1'"
    )))
    .fetch_one(&pool)
    .await
    .expect("读值");
    pool.close().await;
    value
}

async fn run_admin(args: &[&str]) -> (i32, Value, String) {
    let out = tokio::process::Command::new(gateway_bin())
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .output()
        .await
        .expect("跑网关子命令");
    (
        out.status.code().unwrap_or(-1),
        serde_json::from_slice(&out.stdout).unwrap_or(Value::Null),
        String::from_utf8_lossy(&out.stderr).to_string(),
    )
}

#[tokio::test]
async fn admin_backup_and_restore_roundtrip_through_the_binary() {
    let dir = temp_dir("cli");
    let sources = dir.join("sources");
    std::fs::create_dir_all(&sources).unwrap();
    let registry = sources.join("reg.db");
    let keys = sources.join("keys.db");
    let usage = sources.join("usage.db");
    seed(&registry, "providers", "deepseek").await;
    seed(&keys, "virtual_keys", "vk-1").await;
    seed(&usage, "usage_daily", "usage-1").await;
    let dir_a = dir.join("a");
    let dir_b = dir.join("b");

    let (code, report, stderr) = run_admin(&[
        "admin",
        "backup",
        "--registry",
        registry.to_str().unwrap(),
        "--keys",
        keys.to_str().unwrap(),
        "--usage",
        usage.to_str().unwrap(),
        "--backup-dir",
        dir_a.to_str().unwrap(),
        "--backup-dir",
        dir_b.to_str().unwrap(),
    ])
    .await;
    assert_eq!(code, 0, "{report} {stderr}");
    assert_eq!(report["ok"], Value::Bool(true), "{report}");
    let bundle = report["bundle"].as_str().expect("bundle 名");
    assert!(dir_a.join(bundle).join("manifest.json").is_file());
    assert!(dir_b.join(bundle).join("manifest.json").is_file());
    assert_eq!(report["stores"].as_array().unwrap().len(), 3);

    // 恢复演练到一个新目录：目标先放一份改过的库，恢复后应回到备份内容，并留下 pre-restore 备份
    let target_dir = dir.join("restore");
    std::fs::create_dir_all(&target_dir).unwrap();
    let target_registry = target_dir.join("reg.db");
    seed(&target_registry, "providers", "changed").await;
    let pre_dir = dir.join("pre");
    let (code, plan, _) = run_admin(&[
        "admin",
        "restore",
        "--from",
        dir_a.join(bundle).to_str().unwrap(),
        "--registry",
        target_registry.to_str().unwrap(),
        "--plan",
    ])
    .await;
    assert_eq!(code, 0, "{plan}");
    assert_eq!(plan["mode"], Value::String("plan".into()));
    assert_eq!(read_value(&target_registry, "providers").await, "changed");

    let (code, restored, stderr) = run_admin(&[
        "admin",
        "restore",
        "--from",
        dir_a.join(bundle).to_str().unwrap(),
        "--registry",
        target_registry.to_str().unwrap(),
        "--backup-dir",
        pre_dir.to_str().unwrap(),
    ])
    .await;
    assert_eq!(code, 0, "{restored} {stderr}");
    assert_eq!(read_value(&target_registry, "providers").await, "deepseek");
    assert_eq!(
        restored["pre_backup"]["stores"].as_array().map(Vec::len),
        Some(1)
    );
    let pre_bundle = restored["pre_backup"]["bundle"].as_str().unwrap();
    assert_eq!(
        read_value(
            &pre_dir.join(pre_bundle).join("registry.sqlite"),
            "providers"
        )
        .await,
        "changed"
    );
    let _ = std::fs::remove_dir_all(dir);
}

#[tokio::test]
async fn admin_restore_rejects_bad_arguments_and_missing_bundle() {
    let (code, _, stderr) = run_admin(&["admin", "restore"]).await;
    assert_eq!(code, 2, "{stderr}");
    let dir = temp_dir("missing");
    let (code, report, _) = run_admin(&[
        "admin",
        "restore",
        "--from",
        dir.join("nope").to_str().unwrap(),
        "--usage",
        dir.join("usage.db").to_str().unwrap(),
    ])
    .await;
    assert_eq!(code, 4, "{report}");
    assert_eq!(report["ok"], Value::Bool(false));
    let _ = std::fs::remove_dir_all(dir);
}
