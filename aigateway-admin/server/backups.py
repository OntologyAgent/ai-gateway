"""数据库备份清单读取与命令参数拼装（M0.7）。

边界：管理面只读扫描备份目录里的 manifest.json，不读取快照内容、不写备份目录；
真正产出与恢复备份由网关二进制的 admin backup / admin restore 完成。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

FORMAT_VERSION = 1
MANIFEST_FILE = "manifest.json"
STORES = {
    "registry": "registry.sqlite",
    "keys": "keys.sqlite",
    "usage": "usage.sqlite",
    "admin": "admin.sqlite",
}
MAX_BUNDLES = 20


def backup_dirs_from_env(admin_db: str, raw: str | None) -> list[Path]:
    """解析 GATEWAY_BACKUP_DIRS（按系统路径分隔符）；没配时默认管理库同级的 backups/。"""
    parts = [part.strip() for part in (raw or "").split(os.pathsep) if part.strip()]
    if parts:
        return [Path(part) for part in parts]
    if admin_db:
        return [Path(admin_db).resolve().parent / "backups"]
    return [Path(".local/db/backups")]


def build_backup_args(
    gateway_bin: str,
    dirs: list[Path],
    *,
    registry: str = "",
    keys: str = "",
    usage: str = "",
    admin_db: str = "",
) -> list[str]:
    """拼出 admin backup 的命令行；只带配置了的库，不写空路径。"""
    args = [gateway_bin, "admin", "backup"]
    for flag, path in (
        ("--registry", registry),
        ("--keys", keys),
        ("--usage", usage),
        ("--admin", admin_db),
    ):
        if path:
            args.extend([flag, path])
    for directory in dirs:
        args.extend(["--backup-dir", str(directory)])
    return args


def _parse_manifest(text: str) -> tuple[dict[str, Any] | None, str | None]:
    try:
        data = json.loads(text)
    except ValueError:
        return None, "清单不是合法 JSON"
    if not isinstance(data, dict):
        return None, "清单不是对象"
    if data.get("format_version") != FORMAT_VERSION:
        return None, "备份清单版本不支持"
    created_at = data.get("created_at")
    if not isinstance(created_at, str) or not created_at.strip():
        return None, "清单缺少 created_at"
    stores = data.get("stores")
    if not isinstance(stores, list) or not stores:
        return None, "清单没有列出任何库"
    seen: set[str] = set()
    cleaned: list[dict[str, Any]] = []
    for item in stores:
        if not isinstance(item, dict):
            return None, "清单里的库条目不是对象"
        name = item.get("name")
        if not isinstance(name, str) or name not in STORES:
            return None, "清单里有不认识的库：" + str(name)
        if name in seen:
            return None, "清单里的库重复：" + name
        seen.add(name)
        file = item.get("file")
        if file != STORES[name]:
            return None, "清单里的文件名不对：" + str(file)
        bytes_value = item.get("bytes")
        sha = item.get("sha256")
        if not isinstance(bytes_value, int) or bytes_value < 0:
            return None, "清单里的字节数不合法"
        if not isinstance(sha, str) or len(sha) != 64:
            return None, "清单里的校验和不合法"
        entry: dict[str, Any] = {
            "name": name,
            "file": file,
            "bytes": bytes_value,
            "sha256": sha,
        }
        method = item.get("method")
        if isinstance(method, str) and method:
            entry["method"] = method
        cleaned.append(entry)
    return {"created_at": created_at.strip(), "stores": cleaned}, None


def _inspect_bundle(bundle_dir: Path) -> tuple[dict[str, Any] | None, str | None]:
    manifest_path = bundle_dir / MANIFEST_FILE
    try:
        text = manifest_path.read_text(encoding="utf-8")
    except OSError:
        return None, "没有可读的 manifest.json"
    manifest, error = _parse_manifest(text)
    if error or manifest is None:
        return None, error
    for entry in manifest["stores"]:
        snapshot = bundle_dir / entry["file"]
        try:
            size = snapshot.stat().st_size
        except OSError:
            return manifest, "快照文件缺失：" + entry["file"]
        if size != entry["bytes"]:
            return manifest, "快照大小与清单不一致：" + entry["file"]
    return manifest, None


def scan_backup_dirs(dirs: list[Path], limit: int = MAX_BUNDLES) -> dict[str, Any]:
    """扫描多个备份目录，按备份名合并多个位置的副本并返回最近若干条。"""
    dir_rows: list[dict[str, Any]] = []
    merged: dict[str, dict[str, Any]] = {}
    for directory in dirs:
        row: dict[str, Any] = {
            "path": str(directory),
            "exists": directory.is_dir(),
            "readable": False,
            "error": None,
        }
        try:
            entries = list(directory.iterdir()) if directory.is_dir() else []
            if directory.is_dir():
                row["readable"] = True
        except OSError as exc:
            row["error"] = type(exc).__name__
            dir_rows.append(row)
            continue
        dir_rows.append(row)
        for child in entries:
            if not child.is_dir():
                continue
            manifest, error = _inspect_bundle(child)
            if manifest is None and error == "没有可读的 manifest.json":
                continue
            name = child.name
            bundle = merged.get(name)
            if bundle is None:
                bundle = {
                    "name": name,
                    "created_at": manifest["created_at"] if manifest else "",
                    "total_bytes": 0,
                    "stores": manifest["stores"] if manifest else [],
                    "locations": [],
                    "valid": error is None,
                    "error": error,
                }
                if manifest:
                    bundle["total_bytes"] = sum(entry["bytes"] for entry in manifest["stores"])
                merged[name] = bundle
            bundle["locations"].append(str(child))
            if error and bundle.get("valid"):
                bundle["valid"] = False
                bundle["error"] = error
    bundles = sorted(
        merged.values(),
        key=lambda item: (str(item.get("created_at") or ""), str(item.get("name") or "")),
        reverse=True,
    )[:limit]
    for bundle in bundles:
        bundle["locations"].sort()
    return {"dirs": dir_rows, "bundles": bundles}
