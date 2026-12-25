//! SQLite 连接、一致快照备份与还原、列探测：迁移引擎与用量重建共用的底层原语。

use std::path::{Path, PathBuf};
use std::time::Duration;

use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::{Row, SqlitePool};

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
        .map_err(|error| format!("备份失败（{}）：{error}", target.display()))?;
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
