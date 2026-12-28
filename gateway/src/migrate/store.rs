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

/// 用备份覆盖库文件。连接必须先关掉；WAL 的两个旁路文件一并清掉（快照已经是完整的）。
pub(crate) fn restore_backup(backup: &Path, path: &Path) -> std::io::Result<()> {
    std::fs::copy(backup, path)?;
    for suffix in ["-wal", "-shm"] {
        let side = PathBuf::from(format!("{}{suffix}", path.display()));
        let _ = std::fs::remove_file(side);
    }
    Ok(())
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
