"""每日调度（M15.3 / WP5A）：TRACKING_ENABLED 默认关闭，TRACKING_DAILY_AT 默认 03:30。"""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping

from server.tracking.runner import TrackingRunner

DEFAULT_DAILY_AT = "03:30"
DAILY_AT_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class TrackingConfigError(ValueError):
    """跟踪调度配置不合法。"""


def parse_daily_at(value: str) -> tuple[int, int]:
    if not isinstance(value, str) or not DAILY_AT_RE.match(value.strip()):
        raise TrackingConfigError("TRACKING_DAILY_AT 必须是 HH:MM（00:00–23:59）")
    hour, minute = value.strip().split(":")
    return int(hour), int(minute)


def tracking_enabled_from_env(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    raw = str(source.get("TRACKING_ENABLED", "") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def daily_at_from_env(env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    raw = str(source.get("TRACKING_DAILY_AT", "") or "").strip()
    value = raw or DEFAULT_DAILY_AT
    parse_daily_at(value)
    return value


def _as_utc(now_utc: datetime | None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(timezone.utc)


def scheduled_slot_today(now_utc: datetime, daily_at: str, offset_minutes: int) -> datetime | None:
    """当天的计划运行时刻（UTC）；若当前本地时间还没到该时刻返回 None。"""
    hour, minute = parse_daily_at(daily_at)
    now = _as_utc(now_utc)
    local = now + timedelta(minutes=int(offset_minutes))
    target_local = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if local < target_local:
        return None
    return (target_local - timedelta(minutes=int(offset_minutes))).replace(tzinfo=timezone.utc)


def next_daily_run_at(now_utc: datetime, daily_at: str, offset_minutes: int) -> datetime:
    hour, minute = parse_daily_at(daily_at)
    now = _as_utc(now_utc)
    local = now + timedelta(minutes=int(offset_minutes))
    target_local = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if local >= target_local:
        target_local = target_local + timedelta(days=1)
    return (target_local - timedelta(minutes=int(offset_minutes))).replace(tzinfo=timezone.utc)


class TrackingScheduler:
    """可测试的每日调度器：tick 只负责判断当天计划时刻是否已到并触发一次运行。"""

    def __init__(
        self,
        runner: TrackingRunner,
        *,
        enabled: bool | None = None,
        daily_at: str | None = None,
        offset_minutes: int = 480,
        env: Mapping[str, str] | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.runner = runner
        self.enabled = tracking_enabled_from_env(env) if enabled is None else bool(enabled)
        raw_daily = daily_at if daily_at is not None else daily_at_from_env(env)
        parse_daily_at(raw_daily)
        self.daily_at = raw_daily.strip()
        self.offset_minutes = int(offset_minutes)
        self.now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._last_slot: datetime | None = None

    def tick(self, now_utc: datetime | None = None) -> dict[str, Any] | None:
        if not self.enabled:
            return None
        now = _as_utc(now_utc if now_utc is not None else self.now_fn())
        slot = scheduled_slot_today(now, self.daily_at, self.offset_minutes)
        if slot is None:
            return None
        if self._last_slot is not None and slot <= self._last_slot:
            return None
        result = self.runner.run_once(trigger="daily", triggered_by="scheduler")
        if result.get("status") != "busy":
            self._last_slot = slot
        return result

    def next_run_at(self, now_utc: datetime | None = None) -> datetime:
        now = _as_utc(now_utc if now_utc is not None else self.now_fn())
        return next_daily_run_at(now, self.daily_at, self.offset_minutes)
