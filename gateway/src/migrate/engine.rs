//! `admin migrate` 命令入口、单库执行引擎与报告。
//!
//! 命令分三段：先只读预检全部库（不通过就整体失败、谁都不动）→ 对全部待迁移库探占用并生成备份
//! → 逐库执行迁移；每版本一个事务（结构变更与版本记录同一事务），执行失败按备份还原。
//! 本模块不碰启动路径与请求路径；命令入口经 `migrate::maybe_run` 转出。

use std::path::{Path, PathBuf};

use serde::Serialize;
use sqlx::SqlitePool;

use super::spec::{
    Migration, Step, EXIT_FAILED, EXIT_INVALID, EXIT_OK, KEYS, MIGRATIONS_DDL, REGISTRY, USAGE,
};
use super::store::{
    backup_db, column_names, has_dirty_sidecars, occupied_error, open, probe_writable,
    recover_dirty_store, restore_backup,
};
use super::usage_rebuild::{ensure_usage_daily_offset_in, run_rebuild_daily, stored_usage_offset};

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

    // 一、只读预检全部库：任何一库有问题都整体拒绝，不备份、不执行。
    let mut reports = Vec::with_capacity(stores.len());
    let mut pending_lists = Vec::with_capacity(stores.len());
    for store in &stores {
        let (report, pending) = preflight_store(store).await;
        reports.push(report);
        pending_lists.push(pending);
    }
    let preflight_ok = reports.iter().all(|report| report.error.is_none());
    if !preflight_ok || plan_only {
        if preflight_ok {
            // 预览只报目标版本与待执行步骤，不动任何库。
            for report in &mut reports {
                report.ok = true;
            }
        }
        return finish(reports, plan_only);
    }

    // 用量库的统计时区偏移从同一次命令里的登记库读取；没给登记库就沿用库里已有偏移或 UTC。
    let registry_offset = match stores.iter().find(|store| store.name == "registry") {
        Some(store) => match open(&store.path, true).await {
            Ok(pool) => {
                let offset = crate::usage_time::read_day_offset(&pool).await;
                pool.close().await;
                Some(offset)
            }
            Err(_) => None,
        },
        None => None,
    };
    let pending_indices: Vec<usize> = pending_lists
        .iter()
        .enumerate()
        .filter(|(_, pending)| !pending.is_empty())
        .map(|(index, _)| index)
        .collect();

    // 二、先对全部待执行库探占用，全部通过后才逐库生成备份。
    for &index in &pending_indices {
        if let Err(error) = probe_writable(&stores[index].path).await {
            reports[index].error = Some(error);
            return finish(reports, plan_only);
        }
    }
    let mut backups: Vec<PathBuf> = Vec::with_capacity(pending_indices.len());
    for &index in &pending_indices {
        match backup_store(&stores[index], backup_dir.as_deref()).await {
            Ok((backup, bytes)) => {
                reports[index].backup = Some(backup.display().to_string());
                reports[index].backup_bytes = bytes;
                backups.push(backup);
            }
            Err(error) => {
                reports[index].error = Some(error);
                return finish(reports, plan_only);
            }
        }
    }

    // 三、逐库执行待执行步骤；单库失败还原后继续处理其余库，按库分别报告。
    #[cfg(test)]
    {
        super::store::test_interrupt("after_backup");
    }
    for (position, &index) in pending_indices.iter().enumerate() {
        let offset = if stores[index].name == "usage" {
            registry_offset
        } else {
            None
        };
        execute_store(
            &stores[index],
            &pending_lists[index],
            &mut reports[index],
            offset,
            &backups[position],
        )
        .await;
    }
    finish(reports, plan_only)
}

fn finish(reports: Vec<StoreReport>, plan_only: bool) -> i32 {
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

// ─── 预检 ────────────────────────────────────────────────────────────────────

fn open_error(error: &sqlx::Error) -> String {
    match occupied_error(error) {
        Some(message) => message,
        None => format!("打不开库：{error}"),
    }
}

/// 这个库的最大已应用版本；表不存在算 0，读取失败必须报错而不是当成 0。
async fn max_applied_version(pool: &SqlitePool) -> Result<i32, sqlx::Error> {
    let has_table: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'",
    )
    .fetch_one(pool)
    .await?;
    if has_table == 0 {
        return Ok(0);
    }
    let max: Option<i64> = sqlx::query_scalar("SELECT MAX(version) FROM schema_migrations")
        .fetch_one(pool)
        .await?;
    Ok(max.unwrap_or(0) as i32)
}

/// 只读预检一个库：算出当前版本、待执行步骤与目标版本，不改任何文件。
async fn preflight_store(store: &Store) -> (StoreReport, Vec<&'static Migration>) {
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
        return (report, Vec::new());
    }
    if has_dirty_sidecars(&store.path) {
        if let Err(error) = recover_dirty_store(&store.path).await {
            report.error = Some(open_error(&error));
            return (report, Vec::new());
        }
    }
    let pool = match open(&store.path, true).await {
        Ok(pool) => pool,
        Err(error) => {
            report.error = Some(open_error(&error));
            return (report, Vec::new());
        }
    };
    let before = match max_applied_version(&pool).await {
        Ok(version) => version,
        Err(error) => {
            report.error = Some(match occupied_error(&error) {
                Some(message) => message,
                None => format!("读不到迁移版本：{error}"),
            });
            pool.close().await;
            return (report, Vec::new());
        }
    };
    pool.close().await;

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
        return (report, Vec::new());
    }

    let pending: Vec<&'static Migration> = store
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
    // 预览与正式执行共用同一个目标版本：待执行步骤里的最大版本，空操作时等于当前版本。
    if let Some(target) = pending.last() {
        report.after_version = target.version;
    }
    if pending.is_empty() {
        report.ok = true;
    }
    (report, pending)
}

// ─── 备份与执行 ──────────────────────────────────────────────────────────────

async fn backup_store(
    store: &Store,
    backup_dir: Option<&Path>,
) -> Result<(PathBuf, Option<u64>), String> {
    let pool = open(&store.path, false)
        .await
        .map_err(|error| open_error(&error))?;
    let backup = backup_db(&pool, &store.path, backup_dir).await;
    pool.close().await;
    let backup = backup?;
    let bytes = std::fs::metadata(&backup).ok().map(|meta| meta.len());
    Ok((backup, bytes))
}

/// 一个版本：结构变更、版本记录与（用量库最后一步的）收尾对齐在同一个事务里，任一条失败整步回滚。
async fn apply_migration(
    pool: &SqlitePool,
    migration: &Migration,
    usage_offset: Option<i32>,
) -> Result<String, String> {
    let context = format!("第 {} 版「{}」", migration.version, migration.name);
    let mut tx = pool
        .begin()
        .await
        .map_err(|error| format!("{context}：开不了事务：{error}"))?;
    sqlx::query(MIGRATIONS_DDL)
        .execute(&mut *tx)
        .await
        .map_err(|error| format!("{context}：建不了迁移记录表：{error}"))?;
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
                        "{context}：表 {table} 不存在（这个库不是这个库，或第一版没跑成功）"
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
            Step::SqlIfColumn { table, column, sql } => {
                let columns = column_names(&mut tx, table).await?;
                if columns.iter().any(|name| name == column) {
                    sqlx::query(*sql).execute(&mut *tx).await.map_err(|error| {
                        format!(
                            "第 {} 版「{}」第 {} 条语句失败：{error}",
                            migration.version,
                            migration.name,
                            index + 1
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
        .map_err(|error| format!("{context}：记不下版本记录：{error}"))?;
    if let Some(offset) = usage_offset {
        // 用量库收尾对齐并入最后一个版本事务：收尾成功随版本记录一起提交，失败一起回滚。
        ensure_usage_daily_offset_in(&mut tx, offset)
            .await
            .map_err(|error| format!("{context}收尾步骤失败：{error}"))?;
        #[cfg(test)]
        super::store::test_interrupt("before_finalize_commit");
    }
    #[cfg(test)]
    super::store::test_interrupt(&format!("before_version_commit:{}", migration.version));
    tx.commit()
        .await
        .map_err(|error| format!("{context}提交失败：{error}"))?;
    #[cfg(test)]
    {
        super::store::test_interrupt(&format!("after_version:{}", migration.version));
        if usage_offset.is_some() {
            super::store::test_interrupt("after_finalize_commit");
        }
    }
    Ok(applied_at)
}

async fn verify_restored_version(path: &Path) -> Result<i32, String> {
    let pool = open(path, true)
        .await
        .map_err(|error| format!("打不开库：{error}"))?;
    let version = max_applied_version(&pool).await;
    pool.close().await;
    version.map_err(|error| format!("读不到迁移版本：{error}"))
}

fn restored_error(
    error: &str,
    restored_version: i32,
    applied: &[Applied],
    backup: &Path,
) -> String {
    let mut message = format!("{error}；已还原到第 {restored_version} 版");
    if !applied.is_empty() {
        let versions = applied
            .iter()
            .map(|item| item.version.to_string())
            .collect::<Vec<_>>()
            .join("、");
        message.push_str(&format!("；失败前已提交的第 {versions} 版已随整库还原撤销"));
    }
    message.push_str(&format!("，备份在 {}", backup.display()));
    message
}

/// 某版本（含收尾）失败：连接已关掉，用本库动手前的备份整库还原并核对版本，再写失败报告。
async fn record_failure_restore(
    store: &Store,
    report: &mut StoreReport,
    backup: &Path,
    error: String,
) {
    match restore_backup(backup, &store.path) {
        Ok(()) => match verify_restored_version(&store.path).await {
            Ok(version) if version == report.before_version => {
                report.after_version = version;
                report.error = Some(restored_error(&error, version, &report.applied, backup));
            }
            Ok(version) => {
                report.after_version = version;
                report.error = Some(format!(
                    "{error}；已按备份还原但版本核对失败：期望第 {} 版，实际第 {version} 版（备份在 {}，请手工恢复）",
                    report.before_version,
                    backup.display()
                ));
            }
            Err(detail) => {
                report.error = Some(format!(
                    "{error}；已按备份还原但版本核对失败：{detail}（备份在 {}，请手工恢复）",
                    backup.display()
                ));
            }
        },
        Err(restore_error) => {
            if let Ok(version) = verify_restored_version(&store.path).await {
                report.after_version = version;
            }
            report.error = Some(format!(
                "{error}；还原失败：{restore_error}（备份在 {}，请手工恢复）",
                backup.display()
            ));
        }
    }
}

async fn execute_store(
    store: &Store,
    pending: &[&'static Migration],
    report: &mut StoreReport,
    usage_offset: Option<i32>,
    backup: &Path,
) {
    let pool = match open(&store.path, false).await {
        Ok(pool) => pool,
        Err(error) => {
            report.error = Some(open_error(&error));
            return;
        }
    };
    let finalize_offset = if store.name == "usage" {
        Some(match usage_offset {
            Some(offset) => offset,
            None => stored_usage_offset(&pool).await.unwrap_or(0),
        })
    } else {
        None
    };
    for (position, migration) in pending.iter().enumerate() {
        let finalize = if position + 1 == pending.len() {
            finalize_offset
        } else {
            None
        };
        match apply_migration(&pool, migration, finalize).await {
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
                record_failure_restore(store, report, backup, error).await;
                return;
            }
        }
    }
    report.ok = true;
    pool.close().await;
}

#[cfg(test)]
pub(crate) async fn run_store(
    store: &Store,
    plan_only: bool,
    backup_dir: Option<&Path>,
) -> StoreReport {
    run_store_with(store, plan_only, backup_dir, None).await
}

/// 单库跑完三段：预检 → 探占用并备份 → 执行（供单测直接验证单库行为）。
#[cfg(test)]
pub(crate) async fn run_store_with(
    store: &Store,
    plan_only: bool,
    backup_dir: Option<&Path>,
    usage_offset: Option<i32>,
) -> StoreReport {
    let (mut report, pending) = preflight_store(store).await;
    if report.error.is_some() {
        return report;
    }
    if pending.is_empty() || plan_only {
        report.ok = true;
        return report;
    }
    if let Err(error) = probe_writable(&store.path).await {
        report.error = Some(error);
        return report;
    }
    let (backup, backup_bytes) = match backup_store(store, backup_dir).await {
        Ok((backup, bytes)) => (backup, bytes),
        Err(error) => {
            report.error = Some(error);
            return report;
        }
    };
    report.backup_bytes = backup_bytes;
    report.backup = Some(backup.display().to_string());
    super::store::test_interrupt("after_backup");
    execute_store(store, &pending, &mut report, usage_offset, &backup).await;
    report
}
