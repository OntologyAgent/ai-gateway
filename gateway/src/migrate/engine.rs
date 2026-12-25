//! `admin migrate` 命令入口、单库执行引擎与报告。
//!
//! 写入顺序固定：有待执行步骤才备份 → 每个版本一个事务（结构变更与版本记录同一事务）→ 按备份还原。
//! 本模块不碰启动路径与请求路径；命令入口经 `migrate::maybe_run` 转出。

use std::path::{Path, PathBuf};

use serde::Serialize;
use sqlx::{Row, SqlitePool};

use super::spec::{
    Migration, Step, EXIT_FAILED, EXIT_INVALID, EXIT_OK, KEYS, MIGRATIONS_DDL, REGISTRY, USAGE,
};
use super::store::{backup_db, column_names, open, restore_backup};
use super::usage_rebuild::{ensure_usage_daily_offset, run_rebuild_daily, stored_usage_offset};

// ─── 报告 ────────────────────────────────────────────────────────────────────

#[derive(Debug, Serialize)]
pub(crate) struct Applied {
    pub(crate) version: i32,
    pub(crate) name: &'static str,
    pub(crate) applied_at: String,
}

#[derive(Debug, Serialize)]
pub(crate) struct Pending {
    pub(crate) version: i32,
    pub(crate) name: &'static str,
}

#[derive(Debug, Serialize)]
pub(crate) struct StoreReport {
    pub(crate) store: &'static str,
    pub(crate) path: String,
    pub(crate) before_version: i32,
    pub(crate) after_version: i32,
    pub(crate) pending: Vec<Pending>,
    pub(crate) applied: Vec<Applied>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) backup: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) backup_bytes: Option<u64>,
    pub(crate) ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) error: Option<String>,
}

#[derive(Serialize)]
struct Report {
    mode: &'static str,
    ok: bool,
    exit_code: i32,
    stores: Vec<StoreReport>,
}

/// 一个要迁的库。
pub(crate) struct Store {
    pub(crate) name: &'static str,
    pub(crate) path: PathBuf,
    pub(crate) migrations: &'static [Migration],
}

fn usage() -> &'static str {
    "usage: ai-gateway-passthrough admin migrate [--registry <path>] [--keys <path>] [--usage <path>] [--backup-dir <dir>] [--plan]"
}

// ─── 入口 ────────────────────────────────────────────────────────────────────

/// 入口：不是 `admin migrate` 就返回 None，让进程继续走服务模式（或 `admin apply`）。
pub async fn maybe_run() -> Option<i32> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.first().map(String::as_str) != Some("admin") {
        return None;
    }
    match args.get(1).map(String::as_str) {
        Some("migrate") => Some(run(&args[2..]).await),
        Some("rebuild-usage-daily") => Some(run_rebuild_daily(&args[2..]).await),
        _ => None,
    }
}

async fn run(args: &[String]) -> i32 {
    let mut stores: Vec<Store> = Vec::new();
    let mut backup_dir: Option<PathBuf> = None;
    let mut plan_only = false;
    let mut index = 0;
    while index < args.len() {
        match args[index].as_str() {
            flag @ ("--registry" | "--keys" | "--usage") => {
                let Some(value) = args.get(index + 1) else {
                    eprintln!("{}", usage());
                    return EXIT_INVALID;
                };
                let (name, migrations) = match flag {
                    "--registry" => ("registry", REGISTRY),
                    "--keys" => ("keys", KEYS),
                    _ => ("usage", USAGE),
                };
                stores.push(Store {
                    name,
                    path: PathBuf::from(value),
                    migrations,
                });
                index += 1;
            }
            "--backup-dir" => {
                let Some(value) = args.get(index + 1) else {
                    eprintln!("{}", usage());
                    return EXIT_INVALID;
                };
                backup_dir = Some(PathBuf::from(value));
                index += 1;
            }
            "--plan" => plan_only = true,
            _ => {
                eprintln!("{}", usage());
                return EXIT_INVALID;
            }
        }
        index += 1;
    }
    if stores.is_empty() {
        eprintln!("{}", usage());
        return EXIT_INVALID;
    }
    if let Some((left, right)) = duplicate_target(&stores) {
        eprintln!("同一个库被指定了两次：{left} 与 {right}（三选二指到同一个文件，会跑两套步骤）");
        return EXIT_INVALID;
    }

    // 用量库的统计时区偏移从同一次命令里的登记库读取；没给登记库就沿用库里已有偏移或 UTC。
    let registry_offset = match stores.iter().find(|store| store.name == "registry") {
        Some(store) if store.path.exists() => match open(&store.path, true).await {
            Ok(pool) => {
                let offset = crate::usage_time::read_day_offset(&pool).await;
                pool.close().await;
                Some(offset)
            }
            Err(_) => None,
        },
        _ => None,
    };
    let mut reports = Vec::with_capacity(stores.len());
    for store in &stores {
        let offset = if store.name == "usage" {
            registry_offset
        } else {
            None
        };
        reports.push(run_store_with(store, plan_only, backup_dir.as_deref(), offset).await);
    }
    let ok = reports.iter().all(|report| report.ok);
    let report = Report {
        mode: if plan_only { "plan" } else { "apply" },
        ok,
        exit_code: if ok { EXIT_OK } else { EXIT_FAILED },
        stores: reports,
    };
    println!("{}", serde_json::to_string(&report).unwrap_or_default());
    for store in &report.stores {
        if let Some(error) = &store.error {
            eprintln!("{}: {error}", store.store);
        }
    }
    report.exit_code
}

/// 三选二指到同一个文件：比较规范化之后的路径（文件存在时能解开软链与 `..`）。
fn duplicate_target(stores: &[Store]) -> Option<(String, String)> {
    let resolved: Vec<(String, String)> = stores
        .iter()
        .map(|store| {
            let shown = store.path.display().to_string();
            let canonical = std::fs::canonicalize(&store.path)
                .map(|path| path.display().to_string())
                .unwrap_or_else(|_| shown.clone());
            (shown, canonical)
        })
        .collect();
    for (i, (shown_a, key_a)) in resolved.iter().enumerate() {
        for (shown_b, key_b) in resolved.iter().skip(i + 1) {
            if key_a == key_b {
                return Some((shown_a.clone(), shown_b.clone()));
            }
        }
    }
    None
}

/// 这个库已经应用过的版本（表不存在 = 空）。
async fn applied_versions(pool: &SqlitePool) -> Vec<i32> {
    match sqlx::query("SELECT version FROM schema_migrations ORDER BY version")
        .fetch_all(pool)
        .await
    {
        Ok(rows) => rows
            .iter()
            .filter_map(|row| row.try_get::<i64, _>("version").ok())
            .map(|version| version as i32)
            .collect(),
        Err(_) => Vec::new(),
    }
}

/// 一个版本：结构变更与版本记录在同一个事务里，任一条失败整步回滚。
async fn apply_migration(pool: &SqlitePool, migration: &Migration) -> Result<String, String> {
    let mut tx = pool
        .begin()
        .await
        .map_err(|error| format!("开不了事务：{error}"))?;
    sqlx::query(MIGRATIONS_DDL)
        .execute(&mut *tx)
        .await
        .map_err(|error| format!("建不了迁移记录表：{error}"))?;
    for (index, step) in migration.steps.iter().enumerate() {
        match step {
            Step::Sql(sql) => {
                sqlx::query(*sql).execute(&mut *tx).await.map_err(|error| {
                    format!(
                        "第 {} 版「{}」第 {} 条语句失败：{error}",
                        migration.version,
                        migration.name,
                        index + 1
                    )
                })?;
            }
            Step::AddColumn { table, column, ddl } => {
                let columns = column_names(&mut tx, table).await?;
                if columns.is_empty() {
                    return Err(format!(
                        "第 {} 版「{}」：表 {table} 不存在（这个库不是这个库，或第一版没跑成功）",
                        migration.version, migration.name
                    ));
                }
                if !columns.iter().any(|name| name == column) {
                    sqlx::query(*ddl).execute(&mut *tx).await.map_err(|error| {
                        format!(
                            "第 {} 版「{}」加列 {table}.{column} 失败：{error}",
                            migration.version, migration.name
                        )
                    })?;
                }
            }
        }
    }
    let applied_at = crate::time::rfc3339_now();
    sqlx::query("INSERT INTO schema_migrations (version, name, applied_at) VALUES (?1, ?2, ?3)")
        .bind(migration.version)
        .bind(migration.name)
        .bind(&applied_at)
        .execute(&mut *tx)
        .await
        .map_err(|error| format!("记不下版本 {}：{error}", migration.version))?;
    tx.commit()
        .await
        .map_err(|error| format!("第 {} 版提交失败：{error}", migration.version))?;
    Ok(applied_at)
}

#[cfg(test)]
pub(crate) async fn run_store(
    store: &Store,
    plan_only: bool,
    backup_dir: Option<&Path>,
) -> StoreReport {
    run_store_with(store, plan_only, backup_dir, None).await
}

pub(crate) async fn run_store_with(
    store: &Store,
    plan_only: bool,
    backup_dir: Option<&Path>,
    usage_offset: Option<i32>,
) -> StoreReport {
    let mut report = StoreReport {
        store: store.name,
        path: store.path.display().to_string(),
        before_version: 0,
        after_version: 0,
        pending: Vec::new(),
        applied: Vec::new(),
        backup: None,
        backup_bytes: None,
        ok: false,
        error: None,
    };
    if !store.path.exists() {
        report.error = Some("库文件不存在（迁移不替人建库：先建空文件或跑建库脚本，再迁）".into());
        return report;
    }
    let pool = match open(&store.path, plan_only).await {
        Ok(pool) => pool,
        Err(error) => {
            report.error = Some(format!("打不开库：{error}"));
            return report;
        }
    };

    let versions = applied_versions(&pool).await;
    let before = versions.last().copied().unwrap_or(0);
    let newest_known = store
        .migrations
        .last()
        .map(|item| item.version)
        .unwrap_or(0);
    report.before_version = before;
    report.after_version = before;
    if before > newest_known {
        report.error = Some(format!(
            "这个库比本二进制新（库第 {before} 版，本二进制最高第 {newest_known} 版）：换新版本二进制，不降级"
        ));
        pool.close().await;
        return report;
    }

    let pending: Vec<&Migration> = store
        .migrations
        .iter()
        .filter(|item| item.version > before)
        .collect();
    report.pending = pending
        .iter()
        .map(|item| Pending {
            version: item.version,
            name: item.name,
        })
        .collect();
    if pending.is_empty() {
        report.ok = true;
        pool.close().await;
        return report;
    }
    if plan_only {
        report.ok = true;
        pool.close().await;
        return report;
    }

    // 有待执行步骤才备份；取不到快照就不动手。
    let backup = match backup_db(&pool, &store.path, backup_dir).await {
        Ok(path) => path,
        Err(error) => {
            report.error = Some(error);
            pool.close().await;
            return report;
        }
    };
    report.backup_bytes = std::fs::metadata(&backup).ok().map(|meta| meta.len());
    report.backup = Some(backup.display().to_string());

    for migration in pending {
        match apply_migration(&pool, migration).await {
            Ok(applied_at) => {
                report.applied.push(Applied {
                    version: migration.version,
                    name: migration.name,
                    applied_at,
                });
                report.after_version = migration.version;
            }
            Err(error) => {
                pool.close().await;
                let restored = restore_backup(&backup, &store.path);
                let after = match open(&store.path, true).await {
                    Ok(pool) => {
                        let version = applied_versions(&pool).await.last().copied().unwrap_or(0);
                        pool.close().await;
                        version
                    }
                    Err(_) => -1,
                };
                report.after_version = after.max(0);
                report.error = Some(match restored {
                    Ok(()) => format!(
                        "{error}；已按备份还原（回到第 {} 版），备份在 {}",
                        report.after_version,
                        backup.display()
                    ),
                    Err(restore_error) => format!(
                        "{error}；还原失败：{restore_error}（备份在 {}，请手工恢复）",
                        backup.display()
                    ),
                });
                return report;
            }
        }
    }
    // 用量库迁移完成后对齐 usage_meta 与统计时区配置：缺表/偏移不一致时按目标偏移重建日汇总。
    if store.name == "usage" {
        let desired = match usage_offset {
            Some(offset) => offset,
            None => stored_usage_offset(&pool).await.unwrap_or(0),
        };
        if let Err(error) = ensure_usage_daily_offset(&pool, desired).await {
            pool.close().await;
            let restored = restore_backup(&backup, &store.path);
            report.after_version = before;
            report.error = Some(match restored {
                Ok(()) => format!("{error}；已按备份还原，备份在 {}", backup.display()),
                Err(restore_error) => format!(
                    "{error}；还原失败：{restore_error}（备份在 {}，请手工恢复）",
                    backup.display()
                ),
            });
            return report;
        }
    }
    report.ok = true;
    pool.close().await;
    report
}
