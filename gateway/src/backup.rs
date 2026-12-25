//! `admin backup` / `admin restore`：数据库备份与恢复（M0.7）。
//!
//! 边界：只处理网关落盘的 SQLite 文件（登记库、身份库、用量库，可选管理库），
//! 不碰请求路径、不改业务数据。备份用 SQLite `VACUUM INTO` 产出一致性快照，
//! 每次备份是一个带 `manifest.json` 的目录（文件名、字节数、SHA-256），可同时写入多个备份位置。
//! 恢复前先核对清单与快照完整性，并自动备份当前文件；恢复会替换目标文件及其 WAL 旁路文件，
//! 需由运维在停机窗口执行（运行中的进程不要同时写这些库）。

use std::collections::HashSet;
use std::fs;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::time::Duration;

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::SqlitePool;

const FORMAT_VERSION: u32 = 1;
const MANIFEST_FILE: &str = "manifest.json";
const EXIT_OK: i32 = 0;
const EXIT_INVALID: i32 = 2;
const EXIT_FAILED: i32 = 4;

/// 固定存储清单：名字 ↔ 快照文件名。
const STORES: [(&str, &str); 4] = [
    ("registry", "registry.sqlite"),
    ("keys", "keys.sqlite"),
    ("usage", "usage.sqlite"),
    ("admin", "admin.sqlite"),
];

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
struct BackupEntry {
    name: String,
    file: String,
    bytes: u64,
    sha256: String,
    /// 快照方式：vacuum_into（一致性快照）或 raw_copy（恢复前对坏库的兜底拷贝）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    method: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct Manifest {
    format_version: u32,
    created_at: String,
    stores: Vec<BackupEntry>,
}

fn store_file_name(name: &str) -> Option<&'static str> {
    STORES
        .iter()
        .find(|(store, _)| *store == name)
        .map(|(_, file)| *file)
}

fn store_name_for_flag(flag: &str) -> Option<&'static str> {
    match flag {
        "--registry" => Some("registry"),
        "--keys" => Some("keys"),
        "--usage" => Some("usage"),
        "--admin" => Some("admin"),
        _ => None,
    }
}

fn usage_backup() -> &'static str {
    "usage: ai-gateway-passthrough admin backup --backup-dir <dir> [--backup-dir <dir> ...] [--registry <path>] [--keys <path>] [--usage <path>] [--admin <path>]"
}

fn usage_restore() -> &'static str {
    "usage: ai-gateway-passthrough admin restore --from <bundle-dir> (--registry <path> | --keys <path> | --usage <path> | --admin <path>)... [--backup-dir <dir> ...] [--plan]"
}

fn stamp_from_rfc3339(created_at: &str) -> String {
    created_at
        .replace(['-', ':'], "")
        .chars()
        .filter(|c| c.is_ascii_alphanumeric())
        .collect()
}

fn sha256_file(path: &Path) -> Result<String, String> {
    let mut file = fs::File::open(path).map_err(|e| format!("读不了 {}：{e}", path.display()))?;
    let mut hasher = Sha256::new();
    let mut buf = [0_u8; 64 * 1024];
    loop {
        let n = file
            .read(&mut buf)
            .map_err(|e| format!("读 {} 失败：{e}", path.display()))?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    Ok(hasher
        .finalize()
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect())
}

async fn open_sqlite(path: &Path, read_only: bool) -> Result<SqlitePool, String> {
    let mut options = SqliteConnectOptions::new()
        .filename(path)
        .busy_timeout(Duration::from_secs(10));
    if read_only {
        options = options.read_only(true);
    } else {
        options = options.create_if_missing(false);
    }
    SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(options)
        .await
        .map_err(|e| format!("打不开 {}：{e}", path.display()))
}

/// 用 SQLite `VACUUM INTO` 产出一致性快照；失败时按需退回原始文件拷贝（只用于恢复前兜底）。
async fn snapshot_db(
    source: &Path,
    dest: &Path,
    allow_raw_copy: bool,
) -> Result<&'static str, String> {
    let pool = open_sqlite(source, false).await;
    let vacuum = match pool {
        Ok(pool) => {
            let result = sqlx::query("VACUUM INTO ?1")
                .bind(dest.to_string_lossy().to_string())
                .execute(&pool)
                .await;
            pool.close().await;
            result.map(|_| ()).map_err(|e| e.to_string())
        }
        Err(err) => Err(err),
    };
    match vacuum {
        Ok(()) => Ok("vacuum_into"),
        Err(err) if allow_raw_copy => {
            let _ = fs::remove_file(dest);
            fs::copy(source, dest).map_err(|e| {
                format!(
                    "备份 {} 失败（{err}），原始拷贝也失败：{e}",
                    source.display()
                )
            })?;
            Ok("raw_copy")
        }
        Err(err) => Err(format!("备份 {} 失败：{err}", source.display())),
    }
}

async fn check_sqlite_integrity(path: &Path) -> Result<(), String> {
    let pool = open_sqlite(path, true).await?;
    let result = sqlx::query_scalar::<_, String>("PRAGMA integrity_check")
        .fetch_one(&pool)
        .await;
    pool.close().await;
    match result {
        Ok(value) if value.eq_ignore_ascii_case("ok") => Ok(()),
        Ok(value) => Err(format!("{} 完整性检查未通过：{value}", path.display())),
        Err(err) => Err(format!("{} 完整性检查失败：{err}", path.display())),
    }
}

fn cleanup_paths(paths: &[PathBuf]) {
    for path in paths {
        let _ = fs::remove_dir_all(path);
    }
}

fn unique_bundle_name(dirs: &[PathBuf], base: &str) -> String {
    if !dirs.iter().any(|dir| dir.join(base).exists()) {
        return base.to_string();
    }
    for n in 2..=9999 {
        let candidate = format!("{base}-{n}");
        if !dirs.iter().any(|dir| dir.join(&candidate).exists()) {
            return candidate;
        }
    }
    format!("{base}-{}", uuid::Uuid::new_v4().simple())
}

struct BundleInfo {
    created_at: String,
    name: String,
    dirs: Vec<String>,
    stores: Vec<BackupEntry>,
}

async fn create_bundle(
    sources: &[(&'static str, PathBuf)],
    backup_dirs: &[PathBuf],
    prefix: &str,
    allow_raw_copy: bool,
) -> Result<BundleInfo, String> {
    if sources.is_empty() {
        return Err("至少给一个要备份的库（--registry / --keys / --usage / --admin）".into());
    }
    if backup_dirs.is_empty() {
        return Err("至少给一个备份目录（--backup-dir）".into());
    }
    for (name, path) in sources {
        if !path.is_file() {
            return Err(format!("{name} 库文件不存在：{}", path.display()));
        }
    }
    let mut seen_dirs = HashSet::new();
    let mut dirs: Vec<PathBuf> = Vec::new();
    for dir in backup_dirs {
        let key = fs::canonicalize(dir).unwrap_or_else(|_| dir.clone());
        if seen_dirs.insert(key) {
            dirs.push(dir.clone());
        }
    }
    let created_at = crate::time::rfc3339_now();
    let stamp = stamp_from_rfc3339(&created_at);
    let base = format!("{prefix}-{stamp}");
    let mut temp_dirs: Vec<PathBuf> = Vec::new();
    for dir in &dirs {
        if let Err(err) = fs::create_dir_all(dir) {
            cleanup_paths(&temp_dirs);
            return Err(format!("备份目录不可用（{}）：{err}", dir.display()));
        }
        let temp = dir.join(format!(".tmp-{base}-{}", uuid::Uuid::new_v4().simple()));
        if let Err(err) = fs::create_dir(&temp) {
            cleanup_paths(&temp_dirs);
            return Err(format!("备份暂存目录建不了（{}）：{err}", temp.display()));
        }
        temp_dirs.push(temp);
    }

    let first = &temp_dirs[0];
    let mut entries: Vec<BackupEntry> = Vec::with_capacity(sources.len());
    for (name, source) in sources {
        let file = store_file_name(name).expect("固定存储名");
        let dest = first.join(file);
        let method = match snapshot_db(source, &dest, allow_raw_copy).await {
            Ok(method) => method,
            Err(err) => {
                cleanup_paths(&temp_dirs);
                return Err(err);
            }
        };
        let bytes = match fs::metadata(&dest) {
            Ok(meta) => meta.len(),
            Err(err) => {
                cleanup_paths(&temp_dirs);
                return Err(format!("读取快照大小失败（{}）：{err}", dest.display()));
            }
        };
        let sha256 = match sha256_file(&dest) {
            Ok(value) => value,
            Err(err) => {
                cleanup_paths(&temp_dirs);
                return Err(err);
            }
        };
        entries.push(BackupEntry {
            name: name.to_string(),
            file: file.to_string(),
            bytes,
            sha256,
            method: Some(method.to_string()),
        });
    }
    let manifest = Manifest {
        format_version: FORMAT_VERSION,
        created_at: created_at.clone(),
        stores: entries.clone(),
    };
    let manifest_text = match serde_json::to_string_pretty(&manifest) {
        Ok(text) => text,
        Err(err) => {
            cleanup_paths(&temp_dirs);
            return Err(format!("清单序列化失败：{err}"));
        }
    };
    if let Err(err) = fs::write(first.join(MANIFEST_FILE), &manifest_text) {
        cleanup_paths(&temp_dirs);
        return Err(format!("写清单失败：{err}"));
    }
    for temp in temp_dirs.iter().skip(1) {
        for entry in &entries {
            if let Err(err) = fs::copy(first.join(&entry.file), temp.join(&entry.file)) {
                cleanup_paths(&temp_dirs);
                return Err(format!("复制快照到 {} 失败：{err}", temp.display()));
            }
        }
        if let Err(err) = fs::write(temp.join(MANIFEST_FILE), &manifest_text) {
            cleanup_paths(&temp_dirs);
            return Err(format!("写清单到 {} 失败：{err}", temp.display()));
        }
    }

    let bundle_name = unique_bundle_name(&dirs, &base);
    let mut renamed: Vec<PathBuf> = Vec::new();
    for (index, (dir, temp)) in dirs.iter().zip(temp_dirs.iter()).enumerate() {
        let final_dir = dir.join(&bundle_name);
        if let Err(err) = fs::rename(temp, &final_dir) {
            for created in &renamed {
                let _ = fs::remove_dir_all(created);
            }
            cleanup_paths(&temp_dirs[index..]);
            return Err(format!("落备份目录失败（{}）：{err}", final_dir.display()));
        }
        renamed.push(final_dir);
    }

    Ok(BundleInfo {
        created_at,
        name: bundle_name,
        dirs: renamed
            .iter()
            .map(|path| path.display().to_string())
            .collect(),
        stores: entries,
    })
}

fn load_manifest(bundle_dir: &Path) -> Result<Manifest, String> {
    let path = bundle_dir.join(MANIFEST_FILE);
    let text = fs::read_to_string(&path)
        .map_err(|e| format!("读不了备份清单（{}）：{e}", path.display()))?;
    let manifest: Manifest = serde_json::from_str(&text)
        .map_err(|e| format!("备份清单不是合法 JSON（{}）：{e}", path.display()))?;
    if manifest.format_version != FORMAT_VERSION {
        return Err(format!(
            "备份清单版本不支持：{}（本版本只认 {FORMAT_VERSION}）",
            manifest.format_version
        ));
    }
    if manifest.created_at.trim().is_empty() {
        return Err("备份清单缺少 created_at".into());
    }
    if manifest.stores.is_empty() {
        return Err("备份清单没有列出任何库".into());
    }
    let mut seen = HashSet::new();
    for entry in &manifest.stores {
        let Some(expected) = store_file_name(&entry.name) else {
            return Err(format!("备份清单里有不认识的库：{}", entry.name));
        };
        if entry.file != expected {
            return Err(format!(
                "备份清单里 {} 的文件名不对：{}（应为 {expected}）",
                entry.name, entry.file
            ));
        }
        if entry.name != entry.name.trim() || entry.sha256.len() != 64 {
            return Err(format!("备份清单里 {} 的字段不合法", entry.name));
        }
        if !seen.insert(entry.name.clone()) {
            return Err(format!("备份清单里 {} 重复出现", entry.name));
        }
    }
    Ok(manifest)
}

async fn verify_bundle(bundle_dir: &Path, manifest: &Manifest) -> Result<(), String> {
    for entry in &manifest.stores {
        let path = bundle_dir.join(&entry.file);
        let meta = fs::metadata(&path)
            .map_err(|e| format!("备份快照不存在（{}）：{e}", path.display()))?;
        if meta.len() != entry.bytes {
            return Err(format!(
                "备份快照大小不对（{}）：清单 {} 字节，实际 {} 字节",
                path.display(),
                entry.bytes,
                meta.len()
            ));
        }
        let sha = sha256_file(&path)?;
        if sha != entry.sha256 {
            return Err(format!("备份快照校验和不对：{}", path.display()));
        }
        check_sqlite_integrity(&path).await?;
    }
    Ok(())
}

fn remove_sqlite_sidecars(path: &Path) {
    for suffix in ["-wal", "-shm"] {
        let side = PathBuf::from(format!("{}{suffix}", path.display()));
        let _ = fs::remove_file(side);
    }
}

async fn run_backup(args: &[String]) -> i32 {
    let mut sources: Vec<(&'static str, PathBuf)> = Vec::new();
    let mut dirs: Vec<PathBuf> = Vec::new();
    let mut index = 0;
    while index < args.len() {
        let flag = args[index].as_str();
        if let Some(name) = store_name_for_flag(flag) {
            let Some(value) = args.get(index + 1) else {
                eprintln!("{}", usage_backup());
                return EXIT_INVALID;
            };
            if sources.iter().any(|(existing, _)| *existing == name) {
                eprintln!("{name} 指定了两次");
                return EXIT_INVALID;
            }
            sources.push((name, PathBuf::from(value)));
            index += 2;
            continue;
        }
        match flag {
            "--backup-dir" => {
                let Some(value) = args.get(index + 1) else {
                    eprintln!("{}", usage_backup());
                    return EXIT_INVALID;
                };
                dirs.push(PathBuf::from(value));
                index += 2;
            }
            _ => {
                eprintln!("{}", usage_backup());
                return EXIT_INVALID;
            }
        }
    }
    if sources.is_empty() || dirs.is_empty() {
        eprintln!("{}", usage_backup());
        return EXIT_INVALID;
    }
    match create_bundle(&sources, &dirs, "backup", false).await {
        Ok(info) => {
            println!(
                "{}",
                serde_json::json!({
                    "mode": "backup",
                    "ok": true,
                    "exit_code": EXIT_OK,
                    "created_at": info.created_at,
                    "bundle": info.name,
                    "dirs": info.dirs,
                    "stores": info.stores,
                })
            );
            EXIT_OK
        }
        Err(error) => {
            println!(
                "{}",
                serde_json::json!({
                    "mode": "backup",
                    "ok": false,
                    "exit_code": EXIT_FAILED,
                    "error": error,
                })
            );
            EXIT_FAILED
        }
    }
}

struct RestoreArgs {
    bundle_dir: PathBuf,
    targets: Vec<(&'static str, PathBuf)>,
    backup_dirs: Vec<PathBuf>,
    plan_only: bool,
}

fn parse_restore_args(args: &[String]) -> Result<RestoreArgs, String> {
    let mut bundle_dir: Option<PathBuf> = None;
    let mut targets: Vec<(&'static str, PathBuf)> = Vec::new();
    let mut backup_dirs: Vec<PathBuf> = Vec::new();
    let mut plan_only = false;
    let mut index = 0;
    while index < args.len() {
        let flag = args[index].as_str();
        if let Some(name) = store_name_for_flag(flag) {
            let Some(value) = args.get(index + 1) else {
                return Err(format!("{flag} 后面缺路径"));
            };
            if targets.iter().any(|(existing, _)| *existing == name) {
                return Err(format!("{name} 指定了两次"));
            }
            targets.push((name, PathBuf::from(value)));
            index += 2;
            continue;
        }
        match flag {
            "--from" => {
                let Some(value) = args.get(index + 1) else {
                    return Err("--from 后面缺备份目录".into());
                };
                if bundle_dir.is_some() {
                    return Err("--from 只能给一次".into());
                }
                bundle_dir = Some(PathBuf::from(value));
                index += 2;
            }
            "--backup-dir" => {
                let Some(value) = args.get(index + 1) else {
                    return Err("--backup-dir 后面缺目录".into());
                };
                backup_dirs.push(PathBuf::from(value));
                index += 2;
            }
            "--plan" => {
                plan_only = true;
                index += 1;
            }
            _ => return Err(format!("不认识的参数：{flag}")),
        }
    }
    let Some(bundle_dir) = bundle_dir else {
        return Err("缺少 --from <bundle-dir>".into());
    };
    if targets.is_empty() {
        return Err("至少给一个要恢复的目标库（--registry / --keys / --usage / --admin）".into());
    }
    Ok(RestoreArgs {
        bundle_dir,
        targets,
        backup_dirs,
        plan_only,
    })
}

async fn run_restore(args: &[String]) -> i32 {
    let parsed = match parse_restore_args(args) {
        Ok(parsed) => parsed,
        Err(error) => {
            eprintln!("{error}");
            eprintln!("{}", usage_restore());
            return EXIT_INVALID;
        }
    };
    let mode = if parsed.plan_only { "plan" } else { "restore" };
    let fail = |error: String| -> i32 {
        println!(
            "{}",
            serde_json::json!({
                "mode": mode,
                "action": "restore",
                "ok": false,
                "exit_code": EXIT_FAILED,
                "error": error,
            })
        );
        EXIT_FAILED
    };
    let manifest = match load_manifest(&parsed.bundle_dir) {
        Ok(manifest) => manifest,
        Err(error) => return fail(error),
    };
    if let Err(error) = verify_bundle(&parsed.bundle_dir, &manifest).await {
        return fail(error);
    }
    let mut selected: Vec<(String, PathBuf, BackupEntry)> = Vec::new();
    for (name, target) in &parsed.targets {
        let Some(entry) = manifest.stores.iter().find(|entry| entry.name == *name) else {
            return fail(format!("备份里没有 {name} 库"));
        };
        if target.exists() && !target.is_file() {
            return fail(format!("恢复目标不是普通文件：{}", target.display()));
        }
        let Some(parent) = target.parent() else {
            return fail(format!("恢复目标没有父目录：{}", target.display()));
        };
        let parent = if parent.as_os_str().is_empty() {
            Path::new(".")
        } else {
            parent
        };
        if !parent.is_dir() {
            return fail(format!("恢复目标所在目录不存在：{}", parent.display()));
        }
        selected.push((name.to_string(), target.clone(), entry.clone()));
    }

    if parsed.plan_only {
        let existing: usize = selected
            .iter()
            .filter(|(_, target, _)| target.is_file())
            .count();
        println!(
            "{}",
            serde_json::json!({
                "mode": "plan",
                "action": "restore",
                "ok": true,
                "exit_code": EXIT_OK,
                "bundle": parsed.bundle_dir.display().to_string(),
                "created_at": manifest.created_at,
                "stores": selected.iter().map(|(name, target, entry)| serde_json::json!({
                    "name": name,
                    "target": target.display().to_string(),
                    "source_file": entry.file,
                    "bytes": entry.bytes,
                    "sha256": entry.sha256,
                    "exists": target.is_file(),
                })).collect::<Vec<_>>(),
                "existing_targets": existing,
            })
        );
        return EXIT_OK;
    }

    // 先把快照复制到目标旁的暂存文件并核对校验和；任何一步失败都不碰目标文件。
    let mut staged: Vec<PathBuf> = Vec::new();
    for (name, target, entry) in &selected {
        let parent = target
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or_else(|| Path::new("."));
        let temp = parent.join(format!(
            ".restore-{}-{}.tmp",
            name,
            uuid::Uuid::new_v4().simple()
        ));
        let source = parsed.bundle_dir.join(&entry.file);
        if let Err(error) = fs::copy(&source, &temp) {
            cleanup_paths(&staged);
            let _ = fs::remove_file(&temp);
            return fail(format!("暂存恢复文件失败（{}）：{error}", target.display()));
        }
        match sha256_file(&temp) {
            Ok(sha) if sha == entry.sha256 => staged.push(temp),
            Ok(_) => {
                cleanup_paths(&staged);
                let _ = fs::remove_file(&temp);
                return fail(format!("暂存文件校验和不对：{}", target.display()));
            }
            Err(error) => {
                cleanup_paths(&staged);
                let _ = fs::remove_file(&temp);
                return fail(error);
            }
        }
    }

    // 恢复前自动备份当前文件：给存在的目标库建一个 pre-restore 备份包。
    let existing_sources: Vec<(&'static str, PathBuf)> = selected
        .iter()
        .filter(|(_, target, _)| target.is_file())
        .filter_map(|(name, target, _)| {
            store_name_for_flag(&format!("--{name}")).map(|n| (n, target.clone()))
        })
        .collect();
    let mut pre_dirs: Vec<PathBuf> = parsed.backup_dirs.clone();
    if pre_dirs.is_empty() {
        let mut seen: HashSet<PathBuf> = HashSet::new();
        for (_, target, _) in &selected {
            if !target.is_file() {
                continue;
            }
            let parent = target
                .parent()
                .filter(|p| !p.as_os_str().is_empty())
                .unwrap_or_else(|| Path::new("."))
                .to_path_buf();
            if seen.insert(parent.clone()) {
                pre_dirs.push(parent);
            }
        }
    }
    let pre_backup = if existing_sources.is_empty() {
        None
    } else {
        match create_bundle(&existing_sources, &pre_dirs, "pre-restore", true).await {
            Ok(info) => Some(info),
            Err(error) => {
                cleanup_paths(&staged);
                return fail(format!("恢复前备份当前文件失败，已中止恢复：{error}"));
            }
        }
    };

    // 逐个替换目标；中途失败时用 pre-restore 备份把已替换的库换回去。
    let mut done: Vec<(usize, Option<PathBuf>)> = Vec::new();
    for (position, (_, target, _)) in selected.iter().enumerate() {
        let temp = &staged[position];
        let previous = if target.is_file() {
            pre_backup.as_ref().and_then(|info| {
                let name = selected[position].0.as_str();
                info.dirs
                    .first()
                    .map(|dir| PathBuf::from(dir).join(store_file_name(name).expect("固定存储名")))
            })
        } else {
            None
        };
        if let Err(error) = fs::rename(temp, target) {
            cleanup_paths(&staged[position..]);
            // 回滚已完成的目标
            for (done_pos, done_prev) in done.iter().rev() {
                let done_target = &selected[*done_pos].1;
                if let Some(prev) = done_prev {
                    let _ = fs::copy(prev, done_target);
                } else {
                    let _ = fs::remove_file(done_target);
                }
                remove_sqlite_sidecars(done_target);
            }
            let message = format!(
                "替换 {} 失败：{error}；已尽力按恢复前备份回滚已替换的库",
                target.display()
            );
            return fail(message);
        }
        remove_sqlite_sidecars(target);
        done.push((position, previous));
    }

    println!(
        "{}",
        serde_json::json!({
            "mode": "restore",
            "action": "restore",
            "ok": true,
            "exit_code": EXIT_OK,
            "bundle": parsed.bundle_dir.display().to_string(),
            "created_at": manifest.created_at,
            "stores": selected.iter().map(|(name, target, entry)| serde_json::json!({
                "name": name,
                "target": target.display().to_string(),
                "source_file": entry.file,
                "bytes": entry.bytes,
                "sha256": entry.sha256,
                "restored": true,
            })).collect::<Vec<_>>(),
            "pre_backup": pre_backup.as_ref().map(|info| serde_json::json!({
                "created_at": info.created_at,
                "bundle": info.name,
                "dirs": info.dirs,
                "stores": info.stores,
            })),
        })
    );
    EXIT_OK
}

/// 入口：不是 `admin backup` / `admin restore` 就返回 None，让进程继续走服务模式或别的子命令。
pub async fn maybe_run() -> Option<i32> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.first().map(String::as_str) != Some("admin") {
        return None;
    }
    match args.get(1).map(String::as_str) {
        Some("backup") => Some(run_backup(&args[2..]).await),
        Some("restore") => Some(run_restore(&args[2..]).await),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_dir(tag: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "agw-backup-{tag}-{}",
            uuid::Uuid::new_v4().simple()
        ));
        fs::create_dir_all(&dir).expect("建临时目录");
        dir
    }

    async fn seed_db(path: &Path, table: &str, value: &str) {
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
        let pool = open_sqlite(path, true).await.expect("打开读");
        let value = sqlx::query_scalar::<_, String>(sqlx::AssertSqlSafe(format!(
            "SELECT value FROM {table} WHERE id = 'row-1'"
        )))
        .fetch_one(&pool)
        .await
        .expect("读值");
        pool.close().await;
        value
    }

    #[tokio::test]
    async fn backup_writes_same_bundle_to_multiple_dirs_and_restore_roundtrips() {
        let dir = temp_dir("roundtrip");
        let sources_dir = dir.join("sources");
        fs::create_dir_all(&sources_dir).unwrap();
        let registry = sources_dir.join("registry.db");
        let keys = sources_dir.join("keys.db");
        let usage = sources_dir.join("usage.db");
        seed_db(&registry, "providers", "deepseek-1").await;
        seed_db(&keys, "virtual_keys", "vk-1").await;
        seed_db(&usage, "usage_daily", "usage-1").await;

        let backup_a = dir.join("backup-a");
        let backup_b = dir.join("backup-b");
        let sources = vec![
            ("registry", registry.clone()),
            ("keys", keys.clone()),
            ("usage", usage.clone()),
        ];
        let info = create_bundle(
            &sources,
            &[backup_a.clone(), backup_b.clone()],
            "backup",
            false,
        )
        .await
        .expect("备份成功");
        assert_eq!(info.dirs.len(), 2);
        assert_eq!(info.stores.len(), 3);
        let first_dir = backup_a.join(&info.name);
        let second_dir = backup_b.join(&info.name);
        assert!(first_dir.join(MANIFEST_FILE).is_file());
        assert!(second_dir.join(MANIFEST_FILE).is_file());
        let manifest_a: Manifest =
            serde_json::from_str(&fs::read_to_string(first_dir.join(MANIFEST_FILE)).unwrap())
                .unwrap();
        let manifest_b: Manifest =
            serde_json::from_str(&fs::read_to_string(second_dir.join(MANIFEST_FILE)).unwrap())
                .unwrap();
        assert_eq!(manifest_a.stores, manifest_b.stores);

        // 改坏目标库后从备份恢复，并确认恢复前自动生成了 pre-restore 备份
        {
            let pool = open_sqlite(&registry, false).await.expect("打开改值");
            sqlx::query("UPDATE providers SET value = 'changed' WHERE id = 'row-1'")
                .execute(&pool)
                .await
                .expect("改值");
            pool.close().await;
        }
        let restored_dir = dir.join("restored");
        fs::create_dir_all(&restored_dir).unwrap();
        let restore_registry = restored_dir.join("registry.db");
        fs::copy(&registry, &restore_registry).unwrap();
        let result = run_restore(&[
            "--from".into(),
            first_dir.display().to_string(),
            "--registry".into(),
            restore_registry.display().to_string(),
            "--backup-dir".into(),
            dir.join("pre").display().to_string(),
        ])
        .await;
        assert_eq!(result, EXIT_OK);
        assert_eq!(
            read_value(&restore_registry, "providers").await,
            "deepseek-1"
        );
        // pre-restore 备份目录应出现 pre-restore-* 且包含恢复前的值
        let pre_dirs: Vec<_> = fs::read_dir(dir.join("pre"))
            .unwrap()
            .filter_map(|e| e.ok())
            .map(|e| e.path())
            .filter(|p| {
                p.is_dir()
                    && p.file_name()
                        .unwrap()
                        .to_string_lossy()
                        .starts_with("pre-restore-")
            })
            .collect();
        assert_eq!(pre_dirs.len(), 1);
        assert_eq!(
            read_value(&pre_dirs[0].join("registry.sqlite"), "providers").await,
            "changed"
        );
        let _ = fs::remove_dir_all(dir);
    }

    #[tokio::test]
    async fn restore_refuses_tampered_bundle_and_plan_writes_nothing() {
        let dir = temp_dir("tamper");
        let source = dir.join("usage.db");
        seed_db(&source, "usage_daily", "v1").await;
        let backup_root = dir.join("backup");
        let info = create_bundle(
            &[("usage", source.clone())],
            std::slice::from_ref(&backup_root),
            "backup",
            false,
        )
        .await
        .expect("备份");
        let bundle = backup_root.join(&info.name);
        let target = dir.join("target.db");
        fs::copy(&source, &target).unwrap();
        let before = fs::read(&target).unwrap();

        let plan = run_restore(&[
            "--from".into(),
            bundle.display().to_string(),
            "--usage".into(),
            target.display().to_string(),
            "--plan".into(),
        ])
        .await;
        assert_eq!(plan, EXIT_OK);
        assert_eq!(fs::read(&target).unwrap(), before, "plan 不能改目标");

        // 篡改快照：恢复必须失败且目标不变
        let snapshot = bundle.join("usage.sqlite");
        let mut bytes = fs::read(&snapshot).unwrap();
        bytes[0] ^= 0xff;
        fs::write(&snapshot, bytes).unwrap();
        let failed = run_restore(&[
            "--from".into(),
            bundle.display().to_string(),
            "--usage".into(),
            target.display().to_string(),
        ])
        .await;
        assert_eq!(failed, EXIT_FAILED);
        assert_eq!(fs::read(&target).unwrap(), before, "坏备份不能覆盖目标");
        let _ = fs::remove_dir_all(dir);
    }
}
