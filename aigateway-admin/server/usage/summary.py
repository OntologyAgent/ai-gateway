"""管理面用量日汇总查询（M5.2 / M5.3）。

边界：只读用量库的 `usage_daily` 日汇总表，不读明细表、不写库、不参与请求路径。
所有汇总 / 聚合 / 筛选项 / 密钥近况 / 变更影响面查询都收敛在这里，测试据此守住「不扫明细」。
"""

from __future__ import annotations

import re
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, TypeVar

T = TypeVar("T")

# 对外维度名 → usage_daily 列名（多维交叉汇总的唯一映射）
# keys v7 / usage v5 新增 user/team/agent；旧库未升级时这三维查询会报错，需先迁移。
DIMENSIONS: dict[str, str] = {
    "day": "day",
    "org": "org_id",
    "project": "project_id",
    "application": "application_id",
    "key": "virtual_key_id",
    "user": "user_id",
    "team": "team_id",
    "agent": "agent_id",
    "model": "model",
    "provider": "provider",
}
DIMENSION_LABELS: dict[str, str] = {
    "day": "日期",
    "org": "组织",
    "project": "项目",
    "application": "应用",
    "key": "密钥",
    "user": "用户",
    "team": "团队",
    "agent": "Agent",
    "model": "模型",
    "provider": "服务商",
}
MAX_DAYS = 366
MAX_LIMIT = 200
DEFAULT_LIMIT = 50
UNASSIGNED_LABEL = "(未归属)"
DAY_OFFSET_KEY = "usage.day_offset"
MIN_OFFSET_MINUTES = -720
MAX_OFFSET_MINUTES = 840

_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_OFFSET_RE = re.compile(r"^([+-])(\d{2}):(\d{2})$")


class UsageSummaryError(Exception):
    """汇总查询失败；code 是接口层要返回的错误码。"""

    def __init__(self, code: str, detail: str | None = None):
        super().__init__(code if detail is None else f"{code}: {detail}")
        self.code = code
        self.detail = detail


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def parse_offset_minutes(raw: Any) -> int | None:
    """把配置值解析成 UTC 偏移分钟：UTC / Z / ±HH:MM / UTC±HH:MM，-12:00～+14:00。"""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.lower() in ("utc", "z"):
        return 0
    if text.lower().startswith("utc"):
        text = text[3:]
    matched = _OFFSET_RE.match(text)
    if not matched:
        return None
    sign, hours, minutes = matched.groups()
    h, m = int(hours), int(minutes)
    if m >= 60:
        return None
    total = h * 60 + m
    signed = -total if sign == "-" else total
    if signed < MIN_OFFSET_MINUTES or signed > MAX_OFFSET_MINUTES:
        return None
    return signed


def normalize_offset(minutes: int) -> str | None:
    if minutes < MIN_OFFSET_MINUTES or minutes > MAX_OFFSET_MINUTES:
        return None
    if minutes == 0:
        return "UTC"
    sign = "-" if minutes < 0 else "+"
    value = abs(minutes)
    return "%s%02d:%02d" % (sign, value // 60, value % 60)


def offset_label(minutes: int) -> str:
    normalized = normalize_offset(minutes)
    if normalized is None or normalized == "UTC":
        return "UTC"
    return "UTC" + normalized


def timezone_fields(offset_minutes: int) -> dict[str, Any]:
    return {
        "timezone_offset_minutes": offset_minutes,
        "timezone_label": offset_label(offset_minutes),
    }


def registry_day_offset_raw(registry_db: str | Path | None) -> str | None:
    """登记库 settings 里 usage.day_offset 的原始值；没接、缺表、缺键都返回 None。"""
    if not registry_db or not Path(registry_db).exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{registry_db}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = ?", (DAY_OFFSET_KEY,)
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    if row is None or not isinstance(row[0], str):
        return None
    return row[0]


def reporting_offset_minutes(registry_db: str | Path | None) -> int:
    """读登记库 settings 的 usage.day_offset；没接、缺表、缺键或值非法一律按 UTC（0）。"""
    parsed = parse_offset_minutes(registry_day_offset_raw(registry_db))
    return parsed if parsed is not None else 0


def stored_day_offset(db_path: str | Path | None) -> int | None:
    """用量库 usage_meta 里日汇总当前按哪个偏移生成；没接、缺表、缺键返回 None。"""
    if not db_path or not Path(db_path).exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute(
                "SELECT value FROM usage_meta WHERE key = 'day_offset_minutes'"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return None


def _today(offset_minutes: int = 0, today: date | None = None) -> date:
    return today or (datetime.now(timezone.utc) + timedelta(minutes=offset_minutes)).date()


def _check_meta(conn: sqlite3.Connection, offset_minutes: int) -> None:
    """日汇总必须与统计时区配置一致；不一致就失败关闭，等重建，不把两种口径混着算。"""
    try:
        conn.execute("SELECT 1 FROM usage_daily LIMIT 0")
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            raise UsageSummaryError(
                "usage_summary_not_ready", "用量汇总表未建，请先运行 admin migrate --usage"
            ) from exc
        raise
    stored: int | None = None
    try:
        row = conn.execute(
            "SELECT value FROM usage_meta WHERE key = 'day_offset_minutes'"
        ).fetchone()
        if row is not None:
            try:
                stored = int(row[0])
            except (TypeError, ValueError):
                stored = None
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):
            raise
    if stored is None:
        stored = 0
    if stored != offset_minutes:
        raise UsageSummaryError(
            "usage_summary_rebuild_required",
            f"统计时区配置为 {offset_label(offset_minutes)}，但日汇总按 {offset_label(stored)} 生成；"
            "请重载网关让新事件按新时区写入，再运行 admin rebuild-usage-daily 重建日汇总",
        )


def _with_conn(path: str | Path | None, fn: Callable[[sqlite3.Connection], T]) -> T:
    if not path or not Path(path).exists():
        raise UsageSummaryError("usage_db_not_configured")
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            return fn(conn)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        text = str(exc)
        if "no such table" in text:
            raise UsageSummaryError("usage_summary_not_ready", "用量汇总表未建，请先运行 admin migrate --usage") from exc
        raise UsageSummaryError("usage_db_unreadable", text) from exc


def parse_day(value: Any, field: str = "day") -> date:
    if not isinstance(value, str) or not _DAY_RE.match(value.strip()):
        raise UsageSummaryError("invalid_parameters", f"{field} 必须是 YYYY-MM-DD")
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise UsageSummaryError("invalid_parameters", f"{field} 不是合法日期") from exc


def _parse_days(value: Any, field: str = "window_days") -> int:
    try:
        days = int(value)
    except (TypeError, ValueError) as exc:
        raise UsageSummaryError("invalid_parameters", f"{field} 必须是整数") from exc
    if days < 1 or days > MAX_DAYS:
        raise UsageSummaryError("invalid_parameters", f"{field} 必须在 1–{MAX_DAYS} 之间")
    return days


def _days_from_hours(value: Any) -> int:
    try:
        hours = int(value)
    except (TypeError, ValueError) as exc:
        raise UsageSummaryError("invalid_parameters", "window_hours 必须是正整数") from exc
    if hours < 1 or hours > MAX_DAYS * 24:
        raise UsageSummaryError("invalid_parameters", f"window_hours 必须在 1–{MAX_DAYS * 24} 之间")
    return (hours + 23) // 24


def resolve_range(
    *,
    window_days: Any = None,
    window_hours: Any = None,
    from_day: Any = None,
    to_day: Any = None,
    today: date | None = None,
    offset_minutes: int = 0,
) -> tuple[str, str, int]:
    """返回 (from_day, to_day, span_days)。显式日期优先于 window_days / window_hours。"""
    if from_day not in (None, "") or to_day not in (None, ""):
        if from_day in (None, "") or to_day in (None, ""):
            raise UsageSummaryError("invalid_parameters", "from_day 与 to_day 必须同时提供")
        start = parse_day(from_day, "from_day")
        end = parse_day(to_day, "to_day")
        if start > end:
            raise UsageSummaryError("invalid_parameters", "from_day 不能晚于 to_day")
        span = (end - start).days + 1
        if span > MAX_DAYS:
            raise UsageSummaryError("invalid_parameters", f"日期跨度不能超过 {MAX_DAYS} 天")
        return start.isoformat(), end.isoformat(), span
    if window_days not in (None, ""):
        days = _parse_days(window_days)
    elif window_hours not in (None, ""):
        days = _days_from_hours(window_hours)
    else:
        days = 1
    end = _today(offset_minutes, today)
    start = end - timedelta(days=days - 1)
    return start.isoformat(), end.isoformat(), days


def parse_group_by(group_by: Any = None) -> list[str]:
    if group_by in (None, ""):
        return ["org"]
    items = group_by if isinstance(group_by, (list, tuple)) else str(group_by).split(",")
    out: list[str] = []
    for item in items:
        name = str(item).strip()
        if not name:
            continue
        if name not in DIMENSIONS:
            raise UsageSummaryError(
                "invalid_parameters",
                "group_by 只能取 " + " / ".join(DIMENSIONS.keys()) + "，逗号分隔可多选",
            )
        if name not in out:
            out.append(name)
    if not out:
        raise UsageSummaryError("invalid_parameters", "group_by 不能为空")
    return out


def _parse_filters(filters: dict[str, Any] | None) -> dict[str, Any]:
    applied: dict[str, Any] = {}
    for key, raw in (filters or {}).items():
        if raw is None or raw == "":
            continue
        if key in DIMENSIONS:
            if isinstance(raw, (list, tuple, set)):
                values = [str(item) for item in raw if str(item) != ""]
                if values:
                    applied[key] = values
            else:
                applied[key] = str(raw)
        elif key == "status":
            try:
                code = int(raw)
            except (TypeError, ValueError) as exc:
                raise UsageSummaryError("invalid_parameters", "status 必须是 100–599 的整数") from exc
            if code < 100 or code > 599:
                raise UsageSummaryError("invalid_parameters", "status 必须是 100–599 的整数")
            applied["status"] = code
        else:
            raise UsageSummaryError("invalid_parameters", f"不支持的过滤条件 {key}")
    return applied


def _where(
    from_day: str, to_day: str, applied: dict[str, Any]
) -> tuple[str, list[Any]]:
    clauses = ["day >= ?", "day <= ?"]
    args: list[Any] = [from_day, to_day]
    for key, raw in applied.items():
        if key == "status":
            clauses.append("status_code = ?")
            args.append(raw)
        elif isinstance(raw, (list, tuple, set)):
            values = list(raw)
            if not values:
                clauses.append("1 = 0")
            else:
                clauses.append(DIMENSIONS[key] + " IN (" + ",".join("?" for _ in values) + ")")
                args.extend(values)
        else:
            clauses.append(DIMENSIONS[key] + " = ?")
            args.append(raw)
    return " AND ".join(clauses), args


def _sums(row: sqlite3.Row | None) -> dict[str, int]:
    if row is None:
        return {"calls": 0, "failed": 0, "rejected": 0, "tokens_in": 0, "tokens_out": 0, "cached_tokens": 0, "not_captured": 0}
    return {
        "calls": int(row["calls"] or 0),
        "failed": int(row["failed"] or 0),
        "rejected": int(row["rejected"] or 0),
        "tokens_in": int(row["tokens_in"] or 0),
        "tokens_out": int(row["tokens_out"] or 0),
        "cached_tokens": int(row["cached_tokens"] or 0),
        "not_captured": int(row["not_captured"] or 0),
    }


SUM_SQL = (
    "COALESCE(SUM(calls), 0) AS calls, COALESCE(SUM(failed), 0) AS failed, "
    "COALESCE(SUM(rejected), 0) AS rejected, COALESCE(SUM(tokens_in), 0) AS tokens_in, "
    "COALESCE(SUM(tokens_out), 0) AS tokens_out, COALESCE(SUM(cached_tokens), 0) AS cached_tokens, "
    "COALESCE(SUM(not_captured), 0) AS not_captured"
)


def summary(
    db_path: str | Path | None,
    *,
    window_days: Any = None,
    window_hours: Any = None,
    today: date | None = None,
    offset_minutes: int = 0,
    filters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from_day, to_day, days = resolve_range(
        window_days=window_days,
        window_hours=window_hours,
        today=today,
        offset_minutes=offset_minutes,
    )

    applied = _parse_filters(filters)

    def query(conn: sqlite3.Connection) -> dict[str, Any]:
        _check_meta(conn, offset_minutes)
        where, args = _where(from_day, to_day, applied)
        totals = _sums(
            conn.execute(
                f"SELECT {SUM_SQL}, MAX(last_ts) AS last_ts FROM usage_daily WHERE {where}",
                args,
            ).fetchone()
        )
        last = conn.execute(
            f"SELECT MAX(last_ts) AS last_ts FROM usage_daily WHERE {where}",
            args,
        ).fetchone()
        by_status = {
            str(row["status_code"]): int(row["n"] or 0)
            for row in conn.execute(
                f"SELECT status_code, SUM(calls) AS n FROM usage_daily WHERE {where} "
                "GROUP BY status_code ORDER BY n DESC, status_code",
                args,
            ).fetchall()
        }
        by_endpoint = []
        for row in conn.execute(
            f"SELECT endpoint_id, SUM(calls) AS total, SUM(failed) AS failed FROM usage_daily "
            f"WHERE {where} GROUP BY endpoint_id ORDER BY total DESC, endpoint_id",
            args,
        ).fetchall():
            by_endpoint.append(
                {
                    "endpoint_id": row["endpoint_id"] or None,
                    "total": int(row["total"] or 0),
                    "failed": int(row["failed"] or 0),
                }
            )
        stored_where, stored_args = _where("0000-01-01", "9999-12-31", applied)
        stored = conn.execute(
            f"SELECT COALESCE(SUM(calls), 0) AS n FROM usage_daily WHERE {stored_where}",
            stored_args,
        ).fetchone()
        total = totals["calls"]
        availability_rate = round((total - totals["failed"]) / total, 4) if total else None
        error_rate = round((totals["failed"] + totals["rejected"]) / total, 4) if total else None
        return {
            "window_hours": days * 24,
            "window_days": days,
            "from_day": from_day,
            "to_day": to_day,
            "sampled_at": _now_iso(),
            "last_event_at": last["last_ts"] if last is not None else None,
            "total": total,
            "failed": totals["failed"],
            "rejected": totals["rejected"],
            # 可用率 = 非 5xx / 总调用；错误率 = (5xx + 被拒 401/429) / 总调用；无调用时为 None。
            "availability_rate": availability_rate,
            "error_rate": error_rate,
            "tokens_in": totals["tokens_in"],
            "tokens_out": totals["tokens_out"],
            "cached_tokens": totals["cached_tokens"],
            "not_captured": totals["not_captured"],
            "by_status": by_status,
            "by_endpoint": by_endpoint,
            "stored_events": int(stored["n"] or 0),
            **timezone_fields(offset_minutes),
        }

    return _with_conn(db_path, query)


def aggregate(
    db_path: str | Path | None,
    *,
    window_days: Any = None,
    window_hours: Any = None,
    from_day: Any = None,
    to_day: Any = None,
    group_by: Any = "org",
    filters: dict[str, Any] | None = None,
    limit: Any = DEFAULT_LIMIT,
    today: date | None = None,
    offset_minutes: int = 0,
) -> dict[str, Any]:
    start, end, days = resolve_range(
        window_days=window_days,
        window_hours=window_hours,
        from_day=from_day,
        to_day=to_day,
        today=today,
        offset_minutes=offset_minutes,
    )
    groups = parse_group_by(group_by)
    applied = _parse_filters(filters)
    try:
        lim = int(limit)
    except (TypeError, ValueError) as exc:
        raise UsageSummaryError("invalid_parameters", f"limit 必须在 1–{MAX_LIMIT} 之间") from exc
    if lim < 1 or lim > MAX_LIMIT:
        raise UsageSummaryError("invalid_parameters", f"limit 必须在 1–{MAX_LIMIT} 之间")
    where_sql, where_args = _where(start, end, applied)
    group_cols = [DIMENSIONS[name] for name in groups]
    select_dims = ", ".join(group_cols)
    group_by_sql = ", ".join(group_cols)
    order_dims = ", ".join(group_cols)

    def query(conn: sqlite3.Connection) -> dict[str, Any]:
        _check_meta(conn, offset_minutes)
        totals = _sums(
            conn.execute(f"SELECT {SUM_SQL} FROM usage_daily WHERE {where_sql}", where_args).fetchone()
        )
        group_count = conn.execute(
            f"SELECT COUNT(*) AS n FROM (SELECT 1 FROM usage_daily WHERE {where_sql} GROUP BY {group_by_sql})",
            where_args,
        ).fetchone()
        rows = []
        for row in conn.execute(
            f"SELECT {select_dims}, {SUM_SQL}, MAX(last_ts) AS last_event_at FROM usage_daily "
            f"WHERE {where_sql} GROUP BY {group_by_sql} ORDER BY calls DESC, {order_dims} LIMIT ?",
            [*where_args, lim],
        ).fetchall():
            group = {}
            parts: list[str] = []
            for name in groups:
                raw = row[DIMENSIONS[name]]
                value = raw if raw not in (None, "") else None
                group[name] = value
                parts.append(str(value) if value is not None else UNASSIGNED_LABEL)
            label = " / ".join(parts)
            rows.append(
                {
                    "label": label,
                    "group": group,
                    "calls": int(row["calls"] or 0),
                    "failed": int(row["failed"] or 0),
                    "rejected": int(row["rejected"] or 0),
                    "tokens_in": int(row["tokens_in"] or 0),
                    "tokens_out": int(row["tokens_out"] or 0),
                    "cached_tokens": int(row["cached_tokens"] or 0),
                    "not_captured": int(row["not_captured"] or 0),
                    "last_event_at": row["last_event_at"],
                }
            )
        total_groups = int(group_count["n"] or 0)
        return {
            "sampled_at": _now_iso(),
            "from_day": start,
            "to_day": end,
            "window_days": days,
            "group_by": groups,
            "filters": applied,
            "rows": rows,
            "totals": totals,
            "total_groups": total_groups,
            "limit": lim,
            "truncated": total_groups > len(rows),
            **timezone_fields(offset_minutes),
        }

    return _with_conn(db_path, query)


def facets(
    db_path: str | Path | None,
    *,
    offset_minutes: int = 0,
    filters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    applied = _parse_filters(filters)

    def query(conn: sqlite3.Connection) -> dict[str, Any]:
        _check_meta(conn, offset_minutes)
        clauses, args = ["1 = 1"], []
        for key, raw in applied.items():
            if key == "status":
                clauses.append("status_code = ?")
                args.append(raw)
            elif isinstance(raw, (list, tuple, set)):
                values = list(raw)
                if values:
                    clauses.append(DIMENSIONS[key] + " IN (" + ",".join("?" for _ in values) + ")")
                    args.extend(values)
                else:
                    clauses.append("1 = 0")
            else:
                clauses.append(DIMENSIONS[key] + " = ?")
                args.append(raw)
        where = " AND ".join(clauses)

        def by_col(column: str) -> list[dict[str, Any]]:
            return [
                {"id": row["id"], "total": int(row["n"] or 0)}
                for row in conn.execute(
                    f"SELECT {column} AS id, SUM(calls) AS n FROM usage_daily WHERE {where} AND {column} != '' "
                    "GROUP BY " + column + " ORDER BY n DESC, id LIMIT 200",
                    args,
                ).fetchall()
            ]

        statuses = [
            {"code": int(row["code"]), "total": int(row["n"] or 0)}
            for row in conn.execute(
                f"SELECT status_code AS code, SUM(calls) AS n FROM usage_daily WHERE {where} "
                "GROUP BY status_code ORDER BY status_code",
                args,
            ).fetchall()
        ]
        return {
            "sampled_at": _now_iso(),
            "orgs": by_col("org_id"),
            "models": by_col("model"),
            "keys": by_col("virtual_key_id"),
            "statuses": statuses,
            **timezone_fields(offset_minutes),
        }

    return _with_conn(db_path, query)


def key_usage(
    db_path: str | Path | None,
    key_ids: list[str],
    *,
    window_days: int = 30,
    today: date | None = None,
    offset_minutes: int = 0,
) -> dict[str, Any]:
    end = _today(offset_minutes, today)
    start = (end - timedelta(days=max(1, window_days) - 1)).isoformat()
    to_day = end.isoformat()
    month_start = end.replace(day=1).isoformat()
    if not key_ids:
        return {"last_used": {}, "monthly": {}, **timezone_fields(offset_minutes)}
    placeholders = ",".join("?" for _ in key_ids)

    def query(conn: sqlite3.Connection) -> dict[str, Any]:
        _check_meta(conn, offset_minutes)
        last_used = {
            row["virtual_key_id"]: row["last_used_at"]
            for row in conn.execute(
                f"SELECT virtual_key_id, MAX(last_ts) AS last_used_at FROM usage_daily "
                f"WHERE day >= ? AND day <= ? AND virtual_key_id IN ({placeholders}) GROUP BY virtual_key_id",
                [start, to_day, *key_ids],
            ).fetchall()
        }
        monthly = {
            row["virtual_key_id"]: {
                "virtual_key_id": row["virtual_key_id"],
                "calls": int(row["calls"] or 0),
                "tokens_in": int(row["tokens_in"] or 0),
                "tokens_out": int(row["tokens_out"] or 0),
            }
            for row in conn.execute(
                f"SELECT virtual_key_id, SUM(calls) AS calls, SUM(tokens_in) AS tokens_in, SUM(tokens_out) AS tokens_out "
                f"FROM usage_daily WHERE day >= ? AND day <= ? AND virtual_key_id IN ({placeholders}) GROUP BY virtual_key_id",
                [month_start, to_day, *key_ids],
            ).fetchall()
        }
        return {"last_used": last_used, "monthly": monthly, **timezone_fields(offset_minutes)}

    return _with_conn(db_path, query)


def impact_models(
    db_path: str | Path | None,
    models: list[str],
    *,
    window_days: int = 30,
    today: date | None = None,
    offset_minutes: int = 0,
) -> dict[str, Any]:
    end = _today(offset_minutes, today)
    start = (end - timedelta(days=max(1, window_days) - 1)).isoformat()
    to_day = end.isoformat()
    if not models:
        return {"organizations": [], "keys": 0, "calls": 0}
    placeholders = ",".join("?" for _ in models)

    def query(conn: sqlite3.Connection) -> dict[str, Any]:
        _check_meta(conn, offset_minutes)
        rows = [
            {
                "org_id": row["org_id"],
                "org_kind": row["org_kind"],
                "keys": int(row["keys"] or 0),
                "calls": int(row["calls"] or 0),
            }
            for row in conn.execute(
                f"SELECT org_id, org_kind, COUNT(DISTINCT CASE WHEN virtual_key_id != '' THEN virtual_key_id END) AS keys, "
                f"SUM(calls) AS calls FROM usage_daily WHERE day >= ? AND day <= ? AND model IN ({placeholders}) "
                f"AND org_id != '' GROUP BY org_id, org_kind ORDER BY calls DESC, org_id",
                [start, to_day, *models],
            ).fetchall()
        ]
        keys = conn.execute(
            f"SELECT COUNT(DISTINCT CASE WHEN virtual_key_id != '' THEN virtual_key_id END) AS n FROM usage_daily "
            f"WHERE day >= ? AND day <= ? AND model IN ({placeholders})",
            [start, to_day, *models],
        ).fetchone()["n"]
        return {"organizations": rows, "keys": int(keys or 0), "calls": sum(r["calls"] for r in rows)}

    return _with_conn(db_path, query)


def impact_org_calls(
    db_path: str | Path | None,
    org_ids: list[str],
    *,
    window_days: int = 30,
    today: date | None = None,
    offset_minutes: int = 0,
) -> int:
    end = _today(offset_minutes, today)
    start = (end - timedelta(days=max(1, window_days) - 1)).isoformat()
    to_day = end.isoformat()
    if not org_ids:
        return 0
    placeholders = ",".join("?" for _ in org_ids)

    def query(conn: sqlite3.Connection) -> int:
        _check_meta(conn, offset_minutes)
        row = conn.execute(
            f"SELECT COALESCE(SUM(calls), 0) AS n FROM usage_daily WHERE day >= ? AND day <= ? AND org_id IN ({placeholders})",
            [start, to_day, *org_ids],
        ).fetchone()
        return int(row["n"] or 0)

    return _with_conn(db_path, query)


def impact_key_calls(
    db_path: str | Path | None,
    key_ids: list[str],
    *,
    window_days: int = 30,
    today: date | None = None,
    offset_minutes: int = 0,
) -> int:
    end = _today(offset_minutes, today)
    start = (end - timedelta(days=max(1, window_days) - 1)).isoformat()
    to_day = end.isoformat()
    if not key_ids:
        return 0
    placeholders = ",".join("?" for _ in key_ids)

    def query(conn: sqlite3.Connection) -> int:
        _check_meta(conn, offset_minutes)
        row = conn.execute(
            f"SELECT COALESCE(SUM(calls), 0) AS n FROM usage_daily WHERE day >= ? AND day <= ? AND virtual_key_id IN ({placeholders})",
            [start, to_day, *key_ids],
        ).fetchone()
        return int(row["n"] or 0)

    return _with_conn(db_path, query)
