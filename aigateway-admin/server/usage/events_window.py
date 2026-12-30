"""滚动窗口用量事件汇总（#206 与 #208 共用的只读聚合口径）。

只读 usage_events，按 UTC 滚动窗口 `ts >= now - hours` 统计状态码分布。
total / failed（5xx）/ rejected（仅 401 与 429，与日汇总同定义）由同一份
GROUP BY status_code 结果推导，与 by_status 恒等。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone


def _window_cutoff(hours: float) -> str:
    return (
        (datetime.now(timezone.utc) - timedelta(hours=hours))
        .isoformat()
        .replace("+00:00", "Z")
    )


def summarize_events_window(
    db_path: str,
    *,
    hours: float,
    where: list[str],
    args: list,
) -> dict:
    """按滚动 hours 小时聚合 usage_events；sqlite3.Error 交给调用方映射 503。"""
    clause = " AND ".join([*where, "ts >= ?"])
    query_args = [*args, _window_cutoff(hours)]
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            f"SELECT status_code, COUNT(*) AS n FROM usage_events WHERE {clause} GROUP BY status_code",
            query_args,
        ).fetchall()
    finally:
        conn.close()

    by_status = {str(row["status_code"]): int(row["n"] or 0) for row in rows if row["n"]}
    failed = sum(
        count
        for code, count in by_status.items()
        if code.lstrip("-").isdigit() and int(code) >= 500
    )
    rejected = by_status.get("401", 0) + by_status.get("429", 0)
    return {
        "hours": int(hours) if float(hours).is_integer() else hours,
        "total": sum(by_status.values()),
        "failed": failed,
        "rejected": rejected,
        "by_status": by_status,
    }
