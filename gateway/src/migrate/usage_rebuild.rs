//! 用量库日汇总重建：读/写 `usage_meta` 的统计时区偏移、按偏移重建 `usage_daily`，
//! 以及 `admin rebuild-usage-daily` 命令入口。

use std::path::PathBuf;

use sqlx::{Row, SqlitePool};

use super::spec::{EXIT_FAILED, EXIT_INVALID, EXIT_OK};
use super::store::{backup_db, open, restore_backup};

fn rebuild_usage() -> &'static str {
    "usage: ai-gateway-passthrough admin rebuild-usage-daily --registry <path> --usage <path> [--backup-dir <dir>] [--plan]"
}

/// 读 usage_meta 里记录过的偏移；表或键不存在返回 None。
pub(crate) async fn stored_usage_offset(pool: &SqlitePool) -> Option<i32> {
    let row = sqlx::query("SELECT value FROM usage_meta WHERE key = 'day_offset_minutes'")
        .fetch_optional(pool)
        .await
        .ok()
        .flatten()?;
    let raw: String = row.try_get("value").ok()?;
    raw.trim().parse::<i32>().ok()
}

async fn write_usage_meta(pool: &SqlitePool, offset: i32) -> Result<(), String> {
    let mut tx = pool
        .begin()
        .await
        .map_err(|error| format!("写 usage_meta 开不了事务：{error}"))?;
    for (key, value) in [
        ("day_offset_minutes", offset.to_string()),
        ("rebuilt_at", crate::time::rfc3339_now()),
    ] {
        sqlx::query("INSERT OR REPLACE INTO usage_meta (key, value) VALUES (?1, ?2)")
            .bind(key)
            .bind(value)
            .execute(&mut *tx)
            .await
            .map_err(|error| format!("写 usage_meta 失败：{error}"))?;
    }
    tx.commit()
        .await
        .map_err(|error| format!("写 usage_meta 提交失败：{error}"))
}

/// 按指定偏移从 usage_events 全量重建 usage_daily，并在同一事务里写 usage_meta。
/// 返回重建后的日汇总 calls 合计；明细数对不上会回滚。
pub(crate) async fn rebuild_usage_daily(pool: &SqlitePool, offset: i32) -> Result<i64, String> {
    let mut tx = pool
        .begin()
        .await
        .map_err(|error| format!("重建日汇总开不了事务：{error}"))?;
    sqlx::query("DELETE FROM usage_daily")
        .execute(&mut *tx)
        .await
        .map_err(|error| format!("清空 usage_daily 失败：{error}"))?;
    sqlx::query(
        r#"INSERT INTO usage_daily (
        day, org_id, org_kind, project_id, application_id, virtual_key_id,
        user_id, team_id, agent_id, customer_id, model, provider, endpoint_id, status_code,
        calls, failed, rejected, tokens_in, tokens_out, cached_tokens, not_captured, last_ts
    )
    SELECT
        date(substr(ts, 1, 19), printf('%+d minutes', ?1)),
        COALESCE(org_id, ''),
        COALESCE(org_kind, ''),
        COALESCE(project_id, ''),
        COALESCE(application_id, ''),
        COALESCE(virtual_key_id, ''),
        COALESCE(user_id, ''),
        COALESCE(team_id, ''),
        COALESCE(agent_id, ''),
        COALESCE(customer_id, ''),
        COALESCE(model, ''),
        COALESCE(provider, ''),
        COALESCE(endpoint_id, ''),
        COALESCE(status_code, 0),
        COUNT(*),
        COALESCE(SUM(CASE WHEN status_code >= 500 THEN 1 ELSE 0 END), 0),
        COALESCE(SUM(CASE WHEN status_code IN (401, 429) THEN 1 ELSE 0 END), 0),
        COALESCE(SUM(tokens_in), 0),
        COALESCE(SUM(tokens_out), 0),
        COALESCE(SUM(cached_tokens), 0),
        COALESCE(SUM(CASE WHEN usage_state = 'not_captured' THEN 1 ELSE 0 END), 0),
        COALESCE(MAX(ts), '')
    FROM usage_events
    GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14"#,
    )
    .bind(offset)
    .execute(&mut *tx)
    .await
    .map_err(|error| format!("重建 usage_daily 失败：{error}"))?;
    let events: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM usage_events")
        .fetch_one(&mut *tx)
        .await
        .map_err(|error| format!("数明细失败：{error}"))?;
    let daily: i64 = sqlx::query_scalar("SELECT COALESCE(SUM(calls), 0) FROM usage_daily")
        .fetch_one(&mut *tx)
        .await
        .map_err(|error| format!("数日汇总失败：{error}"))?;
    if events != daily {
        return Err(format!(
            "重建后明细 {events} 条与日汇总 {daily} 条对不上，事务已回滚"
        ));
    }
    for (key, value) in [
        ("day_offset_minutes", offset.to_string()),
        ("rebuilt_at", crate::time::rfc3339_now()),
    ] {
        sqlx::query("INSERT OR REPLACE INTO usage_meta (key, value) VALUES (?1, ?2)")
            .bind(key)
            .bind(value)
            .execute(&mut *tx)
            .await
            .map_err(|error| format!("写 usage_meta 失败：{error}"))?;
    }
    tx.commit()
        .await
        .map_err(|error| format!("重建事务提交失败：{error}"))?;
    Ok(daily)
}

/// 迁移收尾对齐：meta 已一致就不动；缺 meta 且目标为 UTC 只补记录；其余按目标偏移重建。
pub(crate) async fn ensure_usage_daily_offset(
    pool: &SqlitePool,
    offset: i32,
) -> Result<bool, String> {
    let stored = stored_usage_offset(pool).await;
    if stored == Some(offset) {
        return Ok(false);
    }
    if stored.is_none() && offset == 0 {
        write_usage_meta(pool, 0).await?;
        return Ok(false);
    }
    rebuild_usage_daily(pool, offset).await?;
    Ok(true)
}

pub(crate) async fn run_rebuild_daily(args: &[String]) -> i32 {
    let mut registry: Option<PathBuf> = None;
    let mut usage_file: Option<PathBuf> = None;
    let mut backup_dir: Option<PathBuf> = None;
    let mut plan_only = false;
    let mut index = 0;
    while index < args.len() {
        match args[index].as_str() {
            "--registry" => {
                let Some(value) = args.get(index + 1) else {
                    eprintln!("{}", rebuild_usage());
                    return EXIT_INVALID;
                };
                registry = Some(PathBuf::from(value));
                index += 1;
            }
            "--usage" => {
                let Some(value) = args.get(index + 1) else {
                    eprintln!("{}", rebuild_usage());
                    return EXIT_INVALID;
                };
                usage_file = Some(PathBuf::from(value));
                index += 1;
            }
            "--backup-dir" => {
                let Some(value) = args.get(index + 1) else {
                    eprintln!("{}", rebuild_usage());
                    return EXIT_INVALID;
                };
                backup_dir = Some(PathBuf::from(value));
                index += 1;
            }
            "--plan" => plan_only = true,
            _ => {
                eprintln!("{}", rebuild_usage());
                return EXIT_INVALID;
            }
        }
        index += 1;
    }
    let (Some(registry_path), Some(usage_path)) = (registry, usage_file) else {
        eprintln!("{}", rebuild_usage());
        return EXIT_INVALID;
    };
    if !registry_path.exists() {
        println!(
            "{}",
            serde_json::json!({"mode": if plan_only { "plan" } else { "apply" }, "ok": false, "exit_code": EXIT_FAILED, "error": "登记库文件不存在"})
        );
        return EXIT_FAILED;
    }
    if !usage_path.exists() {
        println!(
            "{}",
            serde_json::json!({"mode": if plan_only { "plan" } else { "apply" }, "ok": false, "exit_code": EXIT_FAILED, "error": "用量库文件不存在"})
        );
        return EXIT_FAILED;
    }
    let registry_pool = match open(&registry_path, true).await {
        Ok(pool) => pool,
        Err(error) => {
            println!(
                "{}",
                serde_json::json!({"mode": if plan_only { "plan" } else { "apply" }, "ok": false, "exit_code": EXIT_FAILED, "error": format!("登记库打不开：{error}")})
            );
            return EXIT_FAILED;
        }
    };
    let offset = crate::usage_time::read_day_offset(&registry_pool).await;
    registry_pool.close().await;
    let label = crate::usage_time::offset_label(offset);
    let mode = if plan_only { "plan" } else { "apply" };
    let pool = match open(&usage_path, plan_only).await {
        Ok(pool) => pool,
        Err(error) => {
            println!(
                "{}",
                serde_json::json!({"mode": mode, "ok": false, "exit_code": EXIT_FAILED, "error": format!("用量库打不开：{error}")})
            );
            return EXIT_FAILED;
        }
    };

    if plan_only {
        let before = sqlx::query(
            "SELECT day, COALESCE(SUM(calls), 0) AS events FROM usage_daily GROUP BY day ORDER BY day",
        )
        .fetch_all(&pool)
        .await;
        let after = sqlx::query(
            "SELECT date(substr(ts, 1, 19), printf('%+d minutes', ?1)) AS day, COUNT(*) AS events              FROM usage_events GROUP BY 1 ORDER BY 1",
        )
        .bind(offset)
        .fetch_all(&pool)
        .await;
        let events: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM usage_events")
            .fetch_one(&pool)
            .await
            .unwrap_or(0);
        pool.close().await;
        match (before, after) {
            (Ok(before), Ok(after)) => {
                let shape = |rows: &[sqlx::sqlite::SqliteRow]| -> Vec<serde_json::Value> {
                    rows.iter()
                        .map(|row| {
                            serde_json::json!({
                                "day": row.get::<String, _>("day"),
                                "events": row.get::<i64, _>("events"),
                            })
                        })
                        .collect()
                };
                println!(
                    "{}",
                    serde_json::json!({
                        "mode": mode,
                        "ok": true,
                        "exit_code": EXIT_OK,
                        "usage": usage_path.display().to_string(),
                        "day_offset_minutes": offset,
                        "timezone_label": label,
                        "events": events,
                        "before_days": shape(&before),
                        "after_days": shape(&after),
                    })
                );
                EXIT_OK
            }
            (b, a) => {
                println!(
                    "{}",
                    serde_json::json!({"mode": mode, "ok": false, "exit_code": EXIT_FAILED, "error": format!("读取日汇总 / 明细失败：{:?} {:?}", b.err(), a.err())})
                );
                EXIT_FAILED
            }
        }
    } else {
        let backup = match backup_db(&pool, &usage_path, backup_dir.as_deref()).await {
            Ok(path) => path,
            Err(error) => {
                pool.close().await;
                println!(
                    "{}",
                    serde_json::json!({"mode": mode, "ok": false, "exit_code": EXIT_FAILED, "error": error})
                );
                return EXIT_FAILED;
            }
        };
        let backup_bytes = std::fs::metadata(&backup).ok().map(|meta| meta.len());
        match rebuild_usage_daily(&pool, offset).await {
            Ok(events) => {
                pool.close().await;
                println!(
                    "{}",
                    serde_json::json!({
                        "mode": mode,
                        "ok": true,
                        "exit_code": EXIT_OK,
                        "usage": usage_path.display().to_string(),
                        "day_offset_minutes": offset,
                        "timezone_label": label,
                        "events": events,
                        "backup": backup.display().to_string(),
                        "backup_bytes": backup_bytes,
                    })
                );
                EXIT_OK
            }
            Err(error) => {
                pool.close().await;
                let restored = restore_backup(&backup, &usage_path);
                let detail = match restored {
                    Ok(()) => format!("{error}；已按备份还原，备份在 {}", backup.display()),
                    Err(restore_error) => format!(
                        "{error}；还原失败：{restore_error}（备份在 {}，请手工恢复）",
                        backup.display()
                    ),
                };
                println!(
                    "{}",
                    serde_json::json!({"mode": mode, "ok": false, "exit_code": EXIT_FAILED, "error": detail})
                );
                EXIT_FAILED
            }
        }
    }
}
