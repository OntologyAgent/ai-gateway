//! SQLite 连接、一致快照备份与还原、列探测：迁移引擎与用量重建共用的底层原语。

use std::path::{Path, PathBuf};
use std::time::Duration;

use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::{Connection, Row, SqlitePool};

/// 其他进程持有写锁或独占锁时，报告与标准错误共用的原因说明。
pub(crate) const OCCUPIED_MESSAGE: &str = "库正被其他进程锁定或占用，无法取得一致备份";

fn open_options(path: &Path, read_only: bool) -> SqliteConnectOptions {
    let options = SqliteConnectOptions::new()
        .filename(path)
        .busy_timeout(Duration::from_secs(5));
    if read_only {
        options.read_only(true)
    } else {
        // 库文件不存在就报错，不替人建一个空库：路径写错要立刻暴露。
        options.create_if_missing(false)
    }
}

pub(crate) async fn open(path: &Path, read_only: bool) -> Result<SqlitePool, sqlx::Error> {
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(open_options(path, read_only))
        .await
}

/// 识别 SQLite 的 BUSY/LOCKED（含扩展错误码）：别的进程持有写锁或独占锁，或等待超时。
fn is_busy_lock(error: &sqlx::Error) -> bool {
    let sqlx::Error::Database(database) = error else {
        return false;
    };
    if let Some(code) = database.code().and_then(|code| code.parse::<i32>().ok()) {
        // 主错误码在低 8 位：5 = SQLITE_BUSY，6 = SQLITE_LOCKED。
        if matches!(code & 0xff, 5 | 6) {
            return true;
        }
    }
    let message = database.message().to_ascii_lowercase();
    message.contains("database is locked")
        || message.contains("database table is locked")
        || message.contains("database is busy")
}

/// 锁定/占用错误按统一原因返回；别的错误返回 None，由调用方给出各自上下文。
pub(crate) fn occupied_error(error: &sqlx::Error) -> Option<String> {
    is_busy_lock(error).then(|| format!("{OCCUPIED_MESSAGE}：{error}"))
}

/// 用即时写事务试锁再立即回滚，确认没有别的进程持有写锁或独占锁。
pub(crate) async fn probe_writable(path: &Path) -> Result<(), String> {
    let mut conn = sqlx::SqliteConnection::connect_with(&open_options(path, false))
        .await
        .map_err(|error| format!("{OCCUPIED_MESSAGE}：{error}"))?;
    let result = async {
        sqlx::query("BEGIN IMMEDIATE").execute(&mut conn).await?;
        sqlx::query("ROLLBACK").execute(&mut conn).await?;
        Ok::<(), sqlx::Error>(())
    }
    .await;
    let _ = conn.close().await;
    result.map_err(|error| format!("{OCCUPIED_MESSAGE}：{error}"))
}

fn sidecar_path(path: &Path, suffix: &str) -> PathBuf {
    PathBuf::from(format!("{}{suffix}", path.display()))
}

fn has_any_sidecar(path: &Path) -> bool {
    ["-wal", "-shm", "-journal"]
        .iter()
        .any(|suffix| sidecar_path(path, suffix).exists())
}

/// 库目录里留有未提交事务的旁路文件（热回滚日志或 WAL）时需要先做崩溃恢复。
pub(crate) fn has_dirty_sidecars(path: &Path) -> bool {
    ["-journal", "-wal"].iter().any(
        |suffix| match std::fs::metadata(sidecar_path(path, suffix)) {
            Ok(meta) => meta.len() > 0,
            Err(_) => false,
        },
    )
}

/// 用可写连接让 SQLite 完成崩溃恢复：只撤销未提交事务，不执行迁移步骤。
pub(crate) async fn recover_dirty_store(path: &Path) -> Result<(), sqlx::Error> {
    let pool = open(path, false).await?;
    let result = sqlx::query_scalar::<_, i64>("PRAGMA schema_version")
        .fetch_one(&pool)
        .await;
    pool.close().await;
    result.map(|_| ())
}

fn backup_stamp() -> String {
    // 2026-12-13T09:45:00Z → 20261213T094500Z：文件名里不放冒号
    crate::time::rfc3339_now().replace(&['-', ':'][..], "")
}

/// 取一份一致快照。目标已存在即失败（同一秒重跑不会发生：空操作不备份）。
pub(crate) async fn backup_db(
    pool: &SqlitePool,
    path: &Path,
    dir: Option<&Path>,
) -> Result<PathBuf, String> {
    let dir = match dir {
        Some(dir) => dir.to_path_buf(),
        None => path
            .parent()
            .map(Path::to_path_buf)
            .unwrap_or_else(|| PathBuf::from(".")),
    };
    std::fs::create_dir_all(&dir)
        .map_err(|error| format!("备份目录不可用（{}）：{error}", dir.display()))?;
    let name = path
        .file_name()
        .map(|name| name.to_string_lossy().to_string())
        .unwrap_or_else(|| "store.db".into());
    let target = dir.join(format!("{name}.bak.{}", backup_stamp()));
    if target.exists() {
        return Err(format!("同名备份已存在：{}", target.display()));
    }
    sqlx::query("VACUUM INTO ?1")
        .bind(target.to_string_lossy().to_string())
        .execute(pool)
        .await
        .map_err(|error| {
            if let Some(message) = occupied_error(&error) {
                format!("{message}（{}）", target.display())
            } else {
                format!("备份失败（{}）：{error}", target.display())
            }
        })?;
    Ok(target)
}

fn parent_dir(path: &Path) -> &Path {
    path.parent()
        .filter(|parent| !parent.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."))
}

/// 在独立线程的临时运行时里执行 SQLite 操作：`restore_backup` 保持同步签名，
/// 调用方可能已在 tokio 运行时内，避免在调用方线程上阻塞或重入运行时。
fn run_sqlite_task<F, Fut>(task: F) -> std::io::Result<()>
where
    F: FnOnce() -> Fut + Send + 'static,
    Fut: std::future::Future<Output = Result<(), String>>,
{
    let outcome = std::thread::spawn(move || {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .map_err(|error| format!("建异步运行时失败：{error}"))?;
        runtime.block_on(task())
    })
    .join()
    .map_err(|_| std::io::Error::other("SQLite 辅助线程异常退出"))?;
    outcome.map_err(std::io::Error::other)
}

fn check_staging(staging: &Path) -> std::io::Result<()> {
    let staging = staging.to_path_buf();
    run_sqlite_task(move || async move {
        let pool = open(&staging, true)
            .await
            .map_err(|error| format!("暂存文件打不开：{error}"))?;
        let check = sqlx::query_scalar::<_, i64>("PRAGMA schema_version")
            .fetch_one(&pool)
            .await;
        pool.close().await;
        check
            .map(|_| ())
            .map_err(|error| format!("暂存文件不可用：{error}"))
    })
}

fn settle_sidecars(path: &Path) -> std::io::Result<()> {
    let path = path.to_path_buf();
    run_sqlite_task(move || async move {
        let pool = open(&path, false)
            .await
            .map_err(|error| format!("整理旁路文件时打不开库：{error}"))?;
        if let Err(error) = sqlx::query_scalar::<_, i64>("PRAGMA schema_version")
            .fetch_one(&pool)
            .await
        {
            pool.close().await;
            return Err(format!("还原前恢复未完成事务失败：{error}"));
        }
        let checkpoint = match sqlx::query("PRAGMA wal_checkpoint(TRUNCATE)")
            .fetch_one(&pool)
            .await
        {
            Ok(row) => row
                .try_get::<i64, _>(0)
                .map_err(|error| format!("读 WAL 归并结果失败：{error}")),
            Err(error) => Err(format!("还原前归并 WAL 失败：{error}")),
        };
        pool.close().await;
        if checkpoint? != 0 {
            return Err("还原前库仍被其他连接占用，WAL 无法归并".into());
        }
        Ok(())
    })
}

fn remove_sidecars(path: &Path) -> std::io::Result<()> {
    for suffix in ["-shm", "-wal", "-journal"] {
        match std::fs::remove_file(sidecar_path(path, suffix)) {
            Ok(()) => {}
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
            Err(error) => {
                return Err(std::io::Error::new(
                    error.kind(),
                    format!("移除旁路文件 {suffix} 失败：{error}"),
                ))
            }
        }
    }
    Ok(())
}

fn sync_parent_dir(path: &Path) -> std::io::Result<()> {
    std::fs::File::open(parent_dir(path))?.sync_all()
}

fn stage_backup(backup: &Path, path: &Path) -> std::io::Result<PathBuf> {
    let file_name = path
        .file_name()
        .map(|name| name.to_string_lossy().to_string())
        .unwrap_or_else(|| "store.db".into());
    let staging = parent_dir(path).join(format!(
        ".{file_name}.restore-{}",
        uuid::Uuid::new_v4().simple()
    ));
    let result = (|| -> std::io::Result<()> {
        let mut source = std::fs::File::open(backup)?;
        let mut target = std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&staging)?;
        std::io::copy(&mut source, &mut target)?;
        target.sync_all()
    })();
    if let Err(error) = result {
        let _ = std::fs::remove_file(&staging);
        return Err(error);
    }
    Ok(staging)
}

/// 用备份原子还原库文件。连接必须先关掉；先在同目录写隐藏暂存文件并落盘、只读核对可用，
/// 再归并并清理旧旁路文件，最后同目录原子改名覆盖目标并同步目录。
/// 任一时刻被杀，目标要么是还原前的一致状态，要么是完整的动手前备份。
pub(crate) fn restore_backup(backup: &Path, path: &Path) -> std::io::Result<()> {
    let staging = stage_backup(backup, path)?;
    let outcome = (|| -> std::io::Result<()> {
        check_staging(&staging)?;
        #[cfg(test)]
        test_interrupt("restore_staged");

        if has_any_sidecar(path) {
            settle_sidecars(path)?;
            remove_sidecars(path)?;
        }
        #[cfg(test)]
        test_interrupt("restore_after_sidecar_cleanup");

        #[cfg(test)]
        test_interrupt("restore_before_rename");
        std::fs::rename(&staging, path)?;
        sync_parent_dir(path)?;
        #[cfg(test)]
        test_interrupt("restore_after_rename");
        Ok(())
    })();
    if outcome.is_err() {
        let _ = std::fs::remove_file(&staging);
    }
    outcome
}

/// 只测试构建带中断点：命中环境变量指定的点时写就绪文件并停住，等测试进程强杀。
/// 发布构建不编译这个函数，也不读取任何测试中断环境变量。
#[cfg(test)]
pub(crate) fn test_interrupt(name: &str) {
    let Ok(expected) = std::env::var("AIGATEWAY_MIGRATE_TEST_HOOK") else {
        return;
    };
    if expected != name {
        return;
    }
    if let Ok(ready) = std::env::var("AIGATEWAY_MIGRATE_TEST_READY") {
        if let Ok(mut file) = std::fs::File::create(ready) {
            let _ = std::io::Write::write_all(&mut file, name.as_bytes());
            let _ = file.sync_all();
        }
    }
    loop {
        std::thread::sleep(Duration::from_secs(60));
    }
}

pub(crate) async fn column_names(
    conn: &mut sqlx::SqliteConnection,
    table: &str,
) -> Result<Vec<String>, String> {
    let quoted = format!("\"{}\"", table.replace('"', "\"\""));
    let rows = sqlx::query(sqlx::AssertSqlSafe(format!("PRAGMA table_info({quoted})")))
        .fetch_all(&mut *conn)
        .await
        .map_err(|error| format!("读不到 {table} 的列：{error}"))?;
    Ok(rows
        .iter()
        .filter_map(|row| row.try_get::<String, _>("name").ok())
        .collect())
}
