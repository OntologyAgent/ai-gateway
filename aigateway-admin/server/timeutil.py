"""UTC 时间归一化与版本生效状态（管理面共享，不依赖具体目录模块）。"""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

_TIME_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[Tt](\d{2}):(\d{2}):(\d{2})([Zz]|[+-]\d{2}:\d{2})$"
)


def normalize_rfc3339_utc(raw: Any) -> str | None:
    """带时区秒级 RFC 3339 -> UTC 的 YYYY-MM-DDTHH:MM:SSZ；不合法或早于 1970 返回 None。"""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text.isascii():
        return None
    m = _TIME_RE.match(text)
    if not m:
        return None
    year, month, day, hour, minute, second = (int(m.group(i)) for i in range(1, 7))
    zone = m.group(7)
    if zone in ("Z", "z"):
        offset_minutes = 0
    else:
        sign = 1 if zone[0] == "+" else -1
        oh, om = int(zone[1:3]), int(zone[4:6])
        if oh > 23 or om > 59:
            return None
        offset_minutes = sign * (oh * 60 + om)
    if not (1 <= month <= 12) or not (1 <= day <= 31) or hour > 23 or minute > 59 or second > 59:
        return None
    try:
        tz = timezone(timedelta(minutes=offset_minutes))
        dt = datetime(year, month, day, hour, minute, second, tzinfo=tz)
    except (ValueError, OverflowError):
        return None
    secs = int(dt.timestamp())
    if secs < 0:
        return None
    return datetime.fromtimestamp(secs, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_now_iso(now: float | None = None) -> str:
    value = time.time() if now is None else now
    return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def unix_from_normalized_utc(normalized_utc: str) -> int | None:
    try:
        return int(datetime.strptime(normalized_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())
    except ValueError:
        return None


def version_state(now: float, effective_from: Any, effective_to: Any) -> str:
    """按采样时刻算版本状态：active / scheduled / expired；时间读不出来按 expired（失败关闭）。"""
    start_text = normalize_rfc3339_utc(effective_from)
    if start_text is None:
        return "expired"
    start = unix_from_normalized_utc(start_text)
    if start is None:
        return "expired"
    if now < start:
        return "scheduled"
    if not effective_to:
        return "active"
    end_text = normalize_rfc3339_utc(effective_to)
    if end_text is None:
        return "expired"
    end = unix_from_normalized_utc(end_text)
    if end is None:
        return "expired"
    return "active" if now < end else "expired"
