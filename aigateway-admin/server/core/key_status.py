"""密钥展示状态与近况只读计算：到期判定、按主体/组织启用状态排序与按密钥用量近况。

从 main.py 迁出；配置与用量助手经 server.main 动态解析，保持 main.REGISTRY_DB / USAGE_DB 等 patch 点。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from server.core.read_helpers import (
    _optional_columns,
    _rfc3339_unix,
)

# 近况查询里 IN 列表的上限：SQLite 默认一行最多 999 个绑定参数，留出余量
_KEY_USAGE_LOOKUP_MAX = 500


def _main():
    from server import main

    return main


def _not_expired(conn: sqlite3.Connection, alias: str, now: datetime) -> tuple[str, list[str]]:
    """「没过期」的 SQL 片段，给数「启用中密钥」的查询用（有了到期时间之后，启用中还得没过期）。

    到期列不在（老库）就是恒真；在的话到期时刻必须是规范写法（YYYY-MM-DDTHH:MM:SSZ）且晚于现在——
    规范写法下按字符串比和按时刻比等价。写法不规范的到期时间网关按失败关闭处理，这里同样不算启用中。
    返回 (片段, 参数)。片段里有一个占位符，调用方按它在 SQL 里出现的先后把参数拼进去。
    """
    if "expires_at" not in _optional_columns(conn, "virtual_keys", ("expires_at",)):
        return "1=1", []
    return (
        f"({alias}.expires_at IS NULL OR ({alias}.expires_at GLOB "
        "'[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z' "
        f"AND {alias}.expires_at > ?))",
        [now.strftime("%Y-%m-%dT%H:%M:%SZ")],
    )


def _key_status(row: dict, now_unix: int) -> str:
    """一把密钥现在的状态。顺序和网关的判定一致：已吊销 → 到期 → 主体 → 组织，先看密钥自己的两个状态。"""
    if not row["enabled"]:
        return "revoked"
    if row.get("expires_at") is not None:
        expires_unix = _rfc3339_unix(row["expires_at"])
        if expires_unix is None:
            return "expiry_invalid"
        if now_unix >= expires_unix:
            return "expired"
    if row.get("subject_enabled") is None:
        return "subject_missing"
    if not row["subject_enabled"]:
        return "subject_disabled"
    if row.get("org_enabled") is None:
        return "org_missing"
    if not row["org_enabled"]:
        return "org_disabled"
    return "active"


def _usage_offset_minutes() -> int:
    """当前统计时区偏移（分钟）：每次读登记库 settings，改配置后无需重启管理面。"""
    main = _main()
    return main.reporting_offset_minutes(main.REGISTRY_DB)


def _key_usage(key_ids: list[str], now: datetime) -> dict:
    """每把密钥的近况：近 N 天的最后一次调用、本统计时区自然月的调用数与令牌数。

    两次带时间范围的聚合，都走时间索引，不随密钥数量增加查询次数；「本月」按统计时区的自然月算。
    用量库没接、读不了，或密钥多到查不了：available=False 并写明原因，密钥列表本身照常。
    """
    main = _main()
    offset = _usage_offset_minutes()
    reporting_now = now + timedelta(minutes=offset)
    info: dict = {
        "available": False,
        "reason": None,
        "window_days": main.IMPACT_WINDOW_DAYS,
        "month": reporting_now.strftime("%Y-%m"),
        **main.timezone_fields(offset),
    }
    if not main.USAGE_DB or not Path(main.USAGE_DB).exists():
        info["reason"] = "usage_db_not_configured"
        return info
    if not key_ids:
        info.update({"available": True, "last_used": {}, "monthly": {}})
        return info
    if len(key_ids) > _KEY_USAGE_LOOKUP_MAX:
        info["reason"] = "too_many_keys_for_usage_lookup"
        return info
    try:
        found = main.key_usage_daily(
            main.USAGE_DB,
            key_ids,
            window_days=main.IMPACT_WINDOW_DAYS,
            offset_minutes=offset,
        )
    except main.UsageSummaryError as exc:
        info["reason"] = exc.code
        return info
    info.update({"available": True, **found})
    return info
