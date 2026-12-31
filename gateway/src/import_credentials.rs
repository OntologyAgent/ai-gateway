//! `admin import-credentials`（M2.1）：把老行 `credential_ref` 指着的环境变量读出来、加密写回。
//!
//! 为什么需要它：密钥改成「只存密文」之后，老部署的环境变量不再被读；没有这条命令，
//! 每台机器都只能在界面上逐条重录。跑完一次，环境变量可以撤掉。
//!
//! 报告里只有「导入了哪几行、指纹与掩码是什么」和「哪几行跳过了、为什么」——不打印明文，
//! 也不打印密文。

use serde_json::json;
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::{Row, SqlitePool};

use crate::secret_box::{fingerprint, hint, SecretBox};

const USAGE: &str =
    "用法：ai-gateway-passthrough admin import-credentials --registry <path> [--dry-run]";

const CREDENTIAL_COLUMNS: [&str; 4] = [
    "credential_mode",
    "credential_ciphertext",
    "credential_fingerprint",
    "credential_hint",
];

/// 命令行入口：不是这条子命令就返回 None，让 main 继续走。
pub async fn maybe_run() -> Option<i32> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.len() < 2 || args[0] != "admin" || args[1] != "import-credentials" {
        return None;
    }
    Some(run(&args[2..]).await)
}

async fn run(args: &[String]) -> i32 {
    let mut registry = String::new();
    let mut dry_run = false;
    let mut index = 0;
    while index < args.len() {
        match args[index].as_str() {
            "--registry" => {
                index += 1;
                match args.get(index) {
                    Some(value) => registry = value.clone(),
                    None => {
                        eprintln!("{USAGE}");
                        return 2;
                    }
                }
            }
            "--dry-run" => dry_run = true,
            other => {
                eprintln!("不认识的参数：{other}\n{USAGE}");
                return 2;
            }
        }
        index += 1;
    }
    if registry.is_empty() {
        eprintln!("{USAGE}");
        return 2;
    }
    match import(&registry, dry_run).await {
        Ok(report) => {
            println!("{report}");
            if report["ok"] == json!(true) {
                0
            } else {
                2
            }
        }
        Err(error) => {
            println!(
                "{}",
                json!({ "mode": "import-credentials", "ok": false, "error": error })
            );
            4
        }
    }
}

/// 真正干活：读环境变量、加密写回、再解一遍确认。返回给命令行打印的那份 JSON。
pub async fn import(path: &str, dry_run: bool) -> Result<serde_json::Value, String> {
    if !std::path::Path::new(path).exists() {
        return Err(format!("登记库不存在：{path}"));
    }
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .map_err(|error| format!("打不开登记库：{error}"))?;
    let result = import_with(&pool, dry_run).await;
    pool.close().await;
    result
}

async fn import_with(pool: &SqlitePool, dry_run: bool) -> Result<serde_json::Value, String> {
    import_with_source(pool, dry_run, &|name| std::env::var(name).ok(), &|| {
        SecretBox::from_env().map_err(|error| error.to_string())
    })
    .await
}

/// 凭据来源与总钥匙都由调用方传入，便于测试注入；生产路径 `import_with` 只读环境。
async fn import_with_source<F, K>(
    pool: &SqlitePool,
    dry_run: bool,
    lookup_env: &F,
    secret_box: &K,
) -> Result<serde_json::Value, String>
where
    F: Fn(&str) -> Option<String>,
    K: Fn() -> Result<SecretBox, String>,
{
    let columns = columns_of(pool, "providers").await?;
    let missing: Vec<&str> = CREDENTIAL_COLUMNS
        .iter()
        .copied()
        .filter(|column| !columns.iter().any(|name| name == column))
        .collect();
    if !missing.is_empty() {
        return Err(format!(
            "登记库的 providers 还缺凭证列（{}），先跑 admin migrate",
            missing.join("、")
        ));
    }

    let rows = sqlx::query(
        "SELECT id, credential_ref FROM providers WHERE credential_ciphertext IS NULL OR credential_ciphertext = '' ORDER BY id",
    )
    .fetch_all(pool)
    .await
    .map_err(|error| format!("读 providers 失败：{error}"))?;

    let mut imported = Vec::new();
    let mut skipped = Vec::new();
    let mut pending = Vec::new();
    for row in rows {
        let id: String = row.get("id");
        let credential_ref: String = row.get("credential_ref");
        let name = credential_ref.trim();
        if name.is_empty() {
            skipped.push(json!({ "id": id, "reason": "credential_ref 为空，没有可导入的来源" }));
            continue;
        }
        match lookup_env(name) {
            Some(value) if !value.trim().is_empty() => {
                pending.push((id, value.trim().to_string()));
            }
            _ => skipped.push(json!({ "id": id, "reason": format!("环境变量 {name} 没设或为空") })),
        }
    }

    if pending.is_empty() {
        return Ok(json!({
            "mode": "import-credentials",
            "ok": true,
            "dry_run": dry_run,
            "imported": [],
            "skipped": skipped,
            "note": "没有需要导入的行",
        }));
    }

    let keys = secret_box()?;

    if dry_run {
        for (id, secret) in &pending {
            imported.push(json!({
                "id": id,
                "fingerprint": fingerprint(secret),
                "hint": hint(secret),
            }));
        }
        return Ok(json!({
            "mode": "import-credentials",
            "ok": true,
            "dry_run": true,
            "imported": imported,
            "skipped": skipped,
        }));
    }

    let mut tx = pool.begin().await.map_err(|error| error.to_string())?;
    for (id, secret) in &pending {
        let ciphertext = keys.seal(secret).map_err(|error| error.to_string())?;
        sqlx::query(
            "UPDATE providers SET credential_mode = 'stored', credential_ciphertext = ?2, credential_fingerprint = ?3, credential_hint = ?4 WHERE id = ?1",
        )
        .bind(id)
        .bind(&ciphertext)
        .bind(fingerprint(secret))
        .bind(hint(secret))
        .execute(&mut *tx)
        .await
        .map_err(|error| format!("写 {id} 失败：{error}"))?;
        // 写完就地解一遍：确认密文真能用这把钥匙解开，再往下走。
        let stored: Option<String> =
            sqlx::query_scalar("SELECT credential_ciphertext FROM providers WHERE id = ?1")
                .bind(id)
                .fetch_one(&mut *tx)
                .await
                .map_err(|error| format!("回读 {id} 失败：{error}"))?;
        let stored = stored.unwrap_or_default();
        if keys.open(&stored).map_err(|error| error.to_string())? != *secret {
            return Err(format!("{id} 写入后解不回原文，已中止"));
        }
        imported.push(json!({
            "id": id,
            "fingerprint": fingerprint(secret),
            "hint": hint(secret),
        }));
    }
    tx.commit().await.map_err(|error| error.to_string())?;

    Ok(json!({
        "mode": "import-credentials",
        "ok": true,
        "dry_run": false,
        "imported": imported,
        "skipped": skipped,
    }))
}

async fn columns_of(pool: &SqlitePool, table: &str) -> Result<Vec<String>, String> {
    let rows = sqlx::query("SELECT name FROM pragma_table_info(?1)")
        .bind(table)
        .fetch_all(pool)
        .await
        .map_err(|error| format!("读 {table} 结构失败：{error}"))?;
    Ok(rows
        .iter()
        .map(|row| row.get::<String, _>("name"))
        .collect())
}

#[cfg(test)]
mod tests {
    use super::*;

    async fn pool() -> SqlitePool {
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .expect("memory sqlite");
        sqlx::query(concat!(
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL,",
            " enabled INTEGER NOT NULL, credential_mode TEXT, credential_ciphertext TEXT,",
            " credential_fingerprint TEXT, credential_hint TEXT)"
        ))
        .execute(&pool)
        .await
        .unwrap();
        sqlx::query("INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('deepseek', 'DeepSeek', 'IMPORT_TEST_KEY', 1)")
            .execute(&pool)
            .await
            .unwrap();
        pool
    }

    fn injected_key() -> Result<SecretBox, String> {
        SecretBox::from_key_text(&"cd".repeat(32)).map_err(|error| error.to_string())
    }

    fn injected_env(name: &str) -> Option<String> {
        match name {
            "IMPORT_TEST_KEY" => Some("sk-import-abcdefghijklmnop".to_string()),
            _ => None,
        }
    }

    #[tokio::test]
    async fn imports_from_env_and_verifies_the_ciphertext() {
        let pool = pool().await;
        let report = import_with_source(&pool, false, &injected_env, &injected_key)
            .await
            .expect("导入");
        assert_eq!(report["ok"], json!(true));
        assert_eq!(report["imported"].as_array().unwrap().len(), 1);
        assert!(report["skipped"].as_array().unwrap().is_empty());
        let text = report.to_string();
        assert!(!text.contains("sk-import"), "报告里不能出现明文：{text}");

        let ciphertext: String =
            sqlx::query_scalar("SELECT credential_ciphertext FROM providers WHERE id = 'deepseek'")
                .fetch_one(&pool)
                .await
                .unwrap();
        let keys = injected_key().expect("钥匙");
        assert_eq!(
            keys.open(&ciphertext).expect("解开"),
            "sk-import-abcdefghijklmnop"
        );
    }

    #[tokio::test]
    async fn missing_env_is_skipped_not_an_error() {
        let pool = pool().await;
        // 换成一个肯定不存在的变量名：测试注入的环境里没有它。
        sqlx::query("UPDATE providers SET credential_ref = 'IMPORT_TEST_MISSING_KEY'")
            .execute(&pool)
            .await
            .unwrap();
        let report = import_with_source(&pool, true, &injected_env, &injected_key)
            .await
            .expect("预览");
        assert_eq!(report["ok"], json!(true));
        assert_eq!(report["imported"].as_array().unwrap().len(), 0);
        assert_eq!(report["skipped"].as_array().unwrap().len(), 1);
    }
}
