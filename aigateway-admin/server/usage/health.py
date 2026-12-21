"""用量通道健康与容量聚合（M0.6 / M13.4）。

边界：只读聚合，不写库、不进入请求路径。网关侧指标来自 `/admin/usage-health`，
本地用量库信息从文件与 `usage_meta` 只读探测。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from server.usage.summary import offset_label, stored_day_offset

_QUEUE_FIELDS = (
    "capacity",
    "queued",
    "dropped",
    "dropped_closed",
    "missing_model",
    "attribution_discards",
)
_WRITE_FIELDS = ("count", "failed", "last_ms", "max_ms")


def _int_or_zero(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError):
        return 0


def stored_usage_rebuilt_at(db_path: str | Path | None) -> str | None:
    """用量库 usage_meta 里最近一次日汇总重建时间；没接、缺表、缺键返回 None。"""
    if not db_path or not Path(db_path).exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute(
                "SELECT value FROM usage_meta WHERE key = 'rebuilt_at'"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    if row is None or not isinstance(row[0], str) or not row[0].strip():
        return None
    return row[0].strip()


def usage_db_health(db_path: str | Path | None) -> dict[str, Any]:
    """本地用量库的大小、最近重建时间与已生成偏移；不返回库路径。"""
    path = Path(db_path) if db_path else None
    configured = bool(path and path.exists())
    size_bytes: int | None = None
    if configured and path is not None:
        try:
            size_bytes = path.stat().st_size
        except OSError:
            configured = False
    stored = stored_day_offset(db_path) if configured else None
    effective = stored if stored is not None else 0
    return {
        "configured": configured,
        "size_bytes": size_bytes,
        "last_rebuilt_at": stored_usage_rebuilt_at(db_path) if configured else None,
        "stored_offset_minutes": stored,
        "stored_label": offset_label(effective),
    }


def normalize_gateway_health(body: Any) -> dict[str, Any]:
    """把网关 `/admin/usage-health` 响应按字段白名单裁剪。

    形状不对返回 ok=False；`write` 在日志模式下为 None。
    """
    if not isinstance(body, dict):
        return {"ok": False, "kind": "error", "detail": "网关返回的不是 JSON 对象"}
    queue_value = body.get("queue")
    queue_raw: dict = queue_value if isinstance(queue_value, dict) else {}
    queue = {field: _int_or_zero(queue_raw.get(field)) for field in _QUEUE_FIELDS}
    write_raw = body.get("write")
    write = None
    if isinstance(write_raw, dict):
        write = {field: _int_or_zero(write_raw.get(field)) for field in _WRITE_FIELDS}
    sink = body.get("sink")
    return {
        "ok": True,
        "sink": sink if isinstance(sink, str) else None,
        "queue": queue,
        "write": write,
    }
