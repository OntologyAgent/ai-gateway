"""V1.2 配置治理路由：模型组与发布矩阵（M3.2/M3.3）、配额限流（M4.5/M6）、
路由策略与选路预演（M7.2–M7.4）、被拒请求（M9.3）。

写入仍走既有变更计划（/api/change/plan → /apply → 网关二进制 admin apply）；
本模块只做只读查询、跨库校验与只读代理。
"""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from server.pricing.lookup import (
    PriceLookup,
    load_registry_usage_context,
    resolve_usage_provider,
)
from server.core.timeutil import normalize_rfc3339_utc, unix_from_normalized_utc

router = APIRouter()

DEFAULT_ROUTING_POLICY = {"failover_enabled": True, "allow_cross_provider": True, "candidate_order": []}
DEFAULT_TIMING = {"connect_timeout_ms": 5000, "headers_timeout_ms": 60000, "max_retries": 1}
DEFAULT_CIRCUIT = {
    "failure_threshold": 5,
    "open_cooldown_ms": 30000,
    "half_open_successes": 2,
    "half_open_permits": 1,
}


def _main():
    from server import main

    return main


def _ro(path: str | None) -> sqlite3.Connection | None:
    if not path or not Path(path).exists():
        return None
    conn = sqlite3.connect("file:" + path + "?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_json(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    try:
        value = json.loads(raw) if isinstance(raw, str) and raw.strip() else default
    except ValueError:
        return default
    return value


def read_registry_settings(registry_db: str | None) -> dict[str, Any]:
    """登记库 settings 里的 V1.2 运行设置（缺省用默认值），并带出设置表是否可用。"""
    result: dict[str, Any] = {
        "available": False,
        "routing": dict(DEFAULT_ROUTING_POLICY),
        "timing": dict(DEFAULT_TIMING),
        "circuit": dict(DEFAULT_CIRCUIT),
        "raw": {},
    }
    conn = _ro(registry_db)
    if conn is None:
        return result
    try:
        if not _table_exists(conn, "settings"):
            return result
        result["available"] = True
        rows = {
            str(row["key"]): str(row["value"])
            for row in conn.execute("SELECT key, value FROM settings").fetchall()
        }
        for key, target, default in (
            ("routing.policy", "routing", DEFAULT_ROUTING_POLICY),
            ("upstream.timing", "timing", DEFAULT_TIMING),
            ("circuit.policy", "circuit", DEFAULT_CIRCUIT),
        ):
            if key in rows:
                result["raw"][key] = rows[key]
                parsed = _parse_json(rows[key], None)
                if isinstance(parsed, dict):
                    result[target] = {**default, **parsed}
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return result


def read_model_groups(registry_db: str | None) -> list[dict[str, Any]]:
    """模型组属性与发布矩阵：从登记库读取；未建表返回空列表。"""
    conn = _ro(registry_db)
    if conn is None:
        return []
    try:
        groups: dict[str, dict[str, Any]] = {}
        if _table_exists(conn, "model_groups"):
            for row in conn.execute(
                "SELECT id, display_name, description, published, default_context_window, "
                "default_max_output_tokens, sort_strategy, sort_order FROM model_groups ORDER BY id"
            ).fetchall():
                groups[str(row["id"])] = {
                    "id": str(row["id"]),
                    "display_name": row["display_name"],
                    "description": row["description"],
                    "published": bool(row["published"]),
                    "default_context_window": row["default_context_window"],
                    "default_max_output_tokens": row["default_max_output_tokens"],
                    "sort_strategy": row["sort_strategy"] or "priority",
                    "sort_order": row["sort_order"],
                    "visibility_mode": "all",
                    "visible_orgs": [],
                    "configured": True,
                }
        if _table_exists(conn, "model_group_visibility"):
            for row in conn.execute(
                "SELECT model_group_id, org_id FROM model_group_visibility ORDER BY model_group_id, org_id"
            ).fetchall():
                group = groups.setdefault(
                    str(row["model_group_id"]),
                    {
                        "id": str(row["model_group_id"]),
                        "display_name": None,
                        "description": None,
                        "published": True,
                        "default_context_window": None,
                        "default_max_output_tokens": None,
                        "sort_strategy": "priority",
                        "sort_order": None,
                        "visibility_mode": "all",
                        "visible_orgs": [],
                        "configured": False,
                    },
                )
                group["visibility_mode"] = "selected"
                group["visible_orgs"].append(str(row["org_id"]))
        # 登记里实际存在的模型组也列出来（还没有属性行时标 configured=false）
        if _table_exists(conn, "endpoints"):
            for row in conn.execute(
                "SELECT model_name, COUNT(*) AS n FROM endpoints GROUP BY model_name ORDER BY model_name"
            ).fetchall():
                name = str(row["model_name"])
                group = groups.setdefault(
                    name,
                    {
                        "id": name,
                        "display_name": None,
                        "description": None,
                        "published": True,
                        "default_context_window": None,
                        "default_max_output_tokens": None,
                        "sort_strategy": "priority",
                        "sort_order": None,
                        "visibility_mode": "all",
                        "visible_orgs": [],
                        "configured": False,
                    },
                )
                group["endpoint_count"] = int(row["n"])
        groups_list = sorted(groups.values(), key=lambda g: g["id"])
        for group in groups_list:
            group.setdefault("endpoint_count", 0)
        return groups_list
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _period_bounds(period: str) -> tuple[str | None, str | None]:
    now = datetime.now(timezone.utc)
    if period == "day":
        day = now.strftime("%Y-%m-%d")
        return day, day
    if period == "month":
        prefix = now.strftime("%Y-%m")
        return prefix + "-01", prefix + "-31"
    return None, None


def _price_lookup(admin_db: str | None, ts_unix: int | None = None) -> PriceLookup:
    """按当前时刻加载统一判价器（别名 / 接入点绑定 / 生效版本）。"""
    return PriceLookup.load(admin_db, int(time.time()) if ts_unix is None else ts_unix)


def _scope_usage(
    usage_db: str | None,
    admin_db: str | None,
    scope_kind: str,
    scope_id: str,
    period: str,
    *,
    registry_db: str | None = None,
) -> dict[str, int]:
    """用量库 usage_daily 里某 scope 在 period 内的请求数 / 令牌数 / 估算花费（micros）。"""
    out = {"requests": 0, "tokens": 0, "spent_micros": 0, "unpriced_tokens": 0}
    conn = _ro(usage_db)
    if conn is None:
        return out
    column = {
        "org": "org_id",
        "team": "team_id",
        "project": "project_id",
        "user": "user_id",
        "key": "virtual_key_id",
        "agent": "agent_id",
    }.get(scope_kind)
    team_member: tuple[str, str] | None = None
    if scope_kind == "team_member":
        parts = scope_id.split(":", 1)
        if len(parts) != 2 or not parts[0] or not parts[1]:
            return out
        team_member = (parts[0], parts[1])
    elif not column:
        return out
    try:
        if not _table_exists(conn, "usage_daily"):
            return out
        start, end = _period_bounds(period)
        if team_member is not None:
            where = "team_id = ? AND user_id = ?"
            args: list[Any] = [team_member[0], team_member[1]]
        else:
            where = f"{column} = ?"
            args = [scope_id]
        if start and end:
            where += " AND day >= ? AND day <= ?"
            args.extend([start, end])
        present = {info[1] for info in conn.execute("PRAGMA table_info(usage_daily)").fetchall()}
        ep_expr = "endpoint_id" if "endpoint_id" in present else "''"
        provider_expr = "provider" if "provider" in present else "''"
        rows = conn.execute(
            f"SELECT model, {ep_expr} AS endpoint_id, {provider_expr} AS provider, "
            "COALESCE(SUM(calls),0) AS calls, COALESCE(SUM(tokens_in),0) AS ti, "
            "COALESCE(SUM(tokens_out),0) AS to_, COALESCE(SUM(cached_tokens),0) AS cached "
            f"FROM usage_daily WHERE {where} GROUP BY model, {ep_expr}, {provider_expr}",
            args,
        ).fetchall()
        lookup = _price_lookup(admin_db)
        endpoints, provider_ids = load_registry_usage_context(registry_db)
        for row in rows:
            calls = int(row["calls"] or 0)
            ti = int(row["ti"] or 0)
            to_ = int(row["to_"] or 0)
            cached = min(int(row["cached"] or 0), ti)
            out["requests"] += calls
            out["tokens"] += ti + to_
            endpoint_id = str(row["endpoint_id"] or "")
            provider_id, native_format = resolve_usage_provider(
                endpoints, provider_ids, endpoint_id, row["provider"]
            )
            price = lookup.resolve(
                str(row["model"] or ""),
                endpoint_id=endpoint_id,
                provider_id=provider_id,
                native_format=native_format,
            )
            if price is None:
                out["unpriced_tokens"] += ti + to_
                continue
            out["spent_micros"] += estimate_cost_micros(price, ti, to_, cached)
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return out


def read_quotas(registry_db: str | None, admin_db: str | None, usage_db: str | None) -> list[dict[str, Any]]:
    """配额策略 + 当前周期用量（配额用量表按用量日汇总回填）。"""
    conn = _ro(registry_db)
    if conn is None:
        return []
    rows: list[dict[str, Any]] = []
    try:
        if not _table_exists(conn, "quota_policies"):
            return []
        for row in conn.execute(
            "SELECT * FROM quota_policies ORDER BY scope_kind, scope_id"
        ).fetchall():
            policy = dict(row)
            usage = _scope_usage(
                usage_db, admin_db, str(policy["scope_kind"]), str(policy["scope_id"]),
                str(policy.get("period") or "month"),
                registry_db=registry_db,
            )
            policy["usage"] = usage
            ratios = []
            for limit_key, usage_key in (
                ("max_requests", "requests"),
                ("max_tokens", "tokens"),
                ("max_amount_micros", "spent_micros"),
            ):
                limit = policy.get(limit_key)
                if isinstance(limit, int) and limit > 0:
                    ratios.append(round(100.0 * usage[usage_key] / limit, 2))
            policy["used_percent"] = max(ratios) if ratios else None
            remaining: dict[str, Any] = {}
            over_by: dict[str, int] = {}
            for limit_key, usage_key, name in (
                ("max_requests", "requests", "requests"),
                ("max_tokens", "tokens", "tokens"),
                ("max_amount_micros", "spent_micros", "spent_micros"),
            ):
                limit = policy.get(limit_key)
                used = int(usage[usage_key])
                if isinstance(limit, int) and limit >= 0:
                    remaining[name] = limit - used
                    over_by[name] = max(used - limit, 0)
                else:
                    remaining[name] = None
                    over_by[name] = 0
            policy["remaining"] = remaining
            policy["over_by"] = over_by
            rows.append(policy)
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return rows


_SPEND_GROUP_COLUMNS = {
    "org": "org_id",
    "team": "team_id",
    "project": "project_id",
    "user": "user_id",
    "agent": "agent_id",
    "key": "virtual_key_id",
    "model": "model",
}


def estimate_cost_micros(price: dict[str, Any], tokens_in: int, tokens_out: int, cached: int) -> int:
    """按最新模型价格估算一次聚合行的花费（micros）；口径与配额用量估算一致。"""
    def rate(short: str, long: str) -> int:
        if short in price:
            return int(price[short])
        return int(price.get(long) or 0)

    input_price = rate("input", "input_price_micros")
    output_price = rate("output", "output_price_micros")
    cache_read_price = rate("cache_read", "cache_read_price_micros")
    cached = min(max(cached, 0), max(tokens_in, 0))
    return (
        (max(tokens_in, 0) - cached) * input_price
        + cached * cache_read_price
        + max(tokens_out, 0) * output_price
    ) // 1_000_000


def estimate_usage_cost(
    admin_db: str | None,
    model: str | None,
    tokens_in: Any,
    tokens_out: Any,
    cached_tokens: Any,
    *,
    endpoint_id: str | None = None,
    provider_id: str | None = None,
    native_format: str | None = None,
    ts: str | None = None,
) -> dict[str, Any] | None:
    """按统一判价入口估算单次调用的花费；没有价格返回 None（未计价）。"""
    name = str(model or "")
    if not name:
        return None
    ts_unix = int(time.time())
    if ts is not None:
        normalized = normalize_rfc3339_utc(ts)
        parsed = unix_from_normalized_utc(normalized) if normalized else None
        if parsed is None:
            return None
        ts_unix = parsed
    price = PriceLookup.load(admin_db, ts_unix).resolve(
        name,
        endpoint_id=str(endpoint_id or ""),
        provider_id=provider_id,
        native_format=native_format,
    )
    if price is None:
        return None
    try:
        ti = max(int(tokens_in or 0), 0)
        to = max(int(tokens_out or 0), 0)
        cached = min(max(int(cached_tokens or 0), 0), ti)
    except (TypeError, ValueError):
        return None
    return {
        "estimated_cost_micros": estimate_cost_micros(price, ti, to, cached),
        "currency": price.get("currency") or "USD",
    }


def spend_breakdown(
    usage_db: str | None,
    admin_db: str | None,
    *,
    window_days: Any = None,
    window_hours: Any = None,
    from_day: Any = None,
    to_day: Any = None,
    group_by: str = "agent",
    filters: dict[str, Any] | None = None,
    limit: Any = 10,
    offset_minutes: int = 0,
    registry_db: str | None = None,
) -> dict[str, Any]:
    """按单一维度汇总用量并估算花费（Top 榜），只读 usage_daily 与价格表。"""
    from server.usage import summary as usage_summary

    dim = str(group_by or "agent").strip()
    if dim not in _SPEND_GROUP_COLUMNS:
        raise usage_summary.UsageSummaryError(
            "invalid_parameters",
            "group_by 只能取 org / team / project / user / agent / key / model",
        )
    try:
        lim = int(limit)
    except (TypeError, ValueError) as exc:
        raise usage_summary.UsageSummaryError("invalid_parameters", "limit 必须是 1–100 的整数") from exc
    if lim < 1 or lim > 100:
        raise usage_summary.UsageSummaryError("invalid_parameters", "limit 必须是 1–100 的整数")
    start, end, days = usage_summary.resolve_range(
        window_days=window_days,
        window_hours=window_hours,
        from_day=from_day,
        to_day=to_day,
        offset_minutes=offset_minutes,
    )
    applied = usage_summary._parse_filters(filters or {})
    column = _SPEND_GROUP_COLUMNS[dim]
    out = {
        "from_day": start,
        "to_day": end,
        "window_days": days,
        "group_by": dim,
        "rows": [],
        "totals": {"calls": 0, "tokens": 0, "spent_micros": 0, "unpriced_tokens": 0},
        "total_groups": 0,
        "limit": lim,
        "truncated": False,
        "filters": applied,
        "timezone_offset_minutes": offset_minutes,
        "timezone_label": usage_summary.offset_label(offset_minutes),
    }
    conn = _ro(usage_db)
    if conn is None:
        return out
    try:
        usage_summary._check_meta(conn, offset_minutes)
        present = {row[1] for row in conn.execute("PRAGMA table_info(usage_daily)").fetchall()}
        if column not in present:
            return out
        where, args = usage_summary._where(start, end, applied)
        clauses = [where]
        if dim != "org":
            clauses.append(f"{column} IS NOT NULL AND {column} != ''")
        where_sql = " AND ".join(clauses)
        ep_expr = "endpoint_id" if "endpoint_id" in present else "''"
        provider_expr = "provider" if "provider" in present else "''"
        rows = conn.execute(
            f"SELECT {column} AS group_id, model, {ep_expr} AS endpoint_id,"
            f" {provider_expr} AS provider, COALESCE(SUM(calls),0) AS calls, "
            "COALESCE(SUM(tokens_in),0) AS ti, COALESCE(SUM(tokens_out),0) AS to_, "
            "COALESCE(SUM(cached_tokens),0) AS cached "
            f"FROM usage_daily WHERE {where_sql} GROUP BY {column}, model, {ep_expr}, {provider_expr}",
            args,
        ).fetchall()
    except sqlite3.Error as exc:
        if isinstance(exc, sqlite3.OperationalError):
            raise usage_summary.UsageSummaryError("usage_db_unreadable", str(exc)) from exc
        raise
    finally:
        conn.close()
    lookup = _price_lookup(admin_db)
    endpoints, provider_ids = load_registry_usage_context(registry_db)
    grouped: dict[str, dict[str, int]] = {}
    totals = {"calls": 0, "tokens": 0, "spent_micros": 0, "unpriced_tokens": 0}
    for row in rows:
        gid = str(row["group_id"] or "")
        calls = int(row["calls"] or 0)
        ti = int(row["ti"] or 0)
        to_ = int(row["to_"] or 0)
        cached = int(row["cached"] or 0)
        tokens = ti + to_
        bucket = grouped.setdefault(
            gid, {"calls": 0, "tokens": 0, "spent_micros": 0, "unpriced_tokens": 0}
        )
        bucket["calls"] += calls
        bucket["tokens"] += tokens
        totals["calls"] += calls
        totals["tokens"] += tokens
        endpoint_id = str(row["endpoint_id"] or "")
        provider_id, native_format = resolve_usage_provider(
            endpoints, provider_ids, endpoint_id, row["provider"]
        )
        price = lookup.resolve(
            str(row["model"] or ""),
            endpoint_id=endpoint_id,
            provider_id=provider_id,
            native_format=native_format,
        )
        if price is None:
            bucket["unpriced_tokens"] += tokens
            totals["unpriced_tokens"] += tokens
            continue
        cost = estimate_cost_micros(price, ti, to_, cached)
        bucket["spent_micros"] += cost
        totals["spent_micros"] += cost
    ordered = sorted(
        grouped.items(),
        key=lambda item: (-item[1]["spent_micros"], -item[1]["calls"], item[0]),
    )
    out["total_groups"] = len(ordered)
    out["truncated"] = len(ordered) > lim
    out["rows"] = [{"id": gid, **values} for gid, values in ordered[:lim]]
    out["totals"] = totals
    return out


_UNPRICED_REASONS = ("missing_price", "missing_tokens", "missing_endpoint")


def unpriced_breakdown(
    usage_db: str | None,
    admin_db: str | None,
    *,
    window_days: Any = None,
    window_hours: Any = None,
    from_day: Any = None,
    to_day: Any = None,
    group_by: str = "model",
    reason: str | None = None,
    filters: dict[str, Any] | None = None,
    limit: Any = 20,
    offset_minutes: int = 0,
    registry_db: str | None = None,
) -> dict[str, Any]:
    """未计价跟踪（M5.9）：按单一维度统计缺价格 / 缺令牌数 / 无接入点的调用与未计价占比，只读。"""
    from server.usage import summary as usage_summary

    dim = str(group_by or "model").strip()
    if dim not in _SPEND_GROUP_COLUMNS:
        raise usage_summary.UsageSummaryError(
            "invalid_parameters",
            "group_by 只能取 org / team / project / user / agent / key / model",
        )
    wanted_reason = str(reason or "").strip()
    if wanted_reason and wanted_reason not in _UNPRICED_REASONS:
        raise usage_summary.UsageSummaryError(
            "invalid_parameters",
            "reason 只能取 missing_price / missing_tokens / missing_endpoint",
        )
    try:
        lim = int(limit)
    except (TypeError, ValueError) as exc:
        raise usage_summary.UsageSummaryError("invalid_parameters", "limit 必须是 1–100 的整数") from exc
    if lim < 1 or lim > 100:
        raise usage_summary.UsageSummaryError("invalid_parameters", "limit 必须是 1–100 的整数")
    start, end, days = usage_summary.resolve_range(
        window_days=window_days,
        window_hours=window_hours,
        from_day=from_day,
        to_day=to_day,
        offset_minutes=offset_minutes,
    )
    applied = usage_summary._parse_filters(filters or {})
    column = _SPEND_GROUP_COLUMNS[dim]
    totals: dict[str, Any] = {
        "calls": 0,
        "tokens": 0,
        "unpriced_calls": 0,
        "unpriced_tokens": 0,
        "unpriced_ratio": None,
        "by_reason": {name: 0 for name in _UNPRICED_REASONS},
    }
    out = {
        "from_day": start,
        "to_day": end,
        "window_days": days,
        "group_by": dim,
        "reason": wanted_reason or None,
        "rows": [],
        "totals": totals,
        "total_groups": 0,
        "limit": lim,
        "truncated": False,
        "filters": applied,
        "timezone_offset_minutes": offset_minutes,
        "timezone_label": usage_summary.offset_label(offset_minutes),
    }
    conn = _ro(usage_db)
    if conn is None:
        return out
    try:
        usage_summary._check_meta(conn, offset_minutes)
        present = {row[1] for row in conn.execute("PRAGMA table_info(usage_daily)").fetchall()}
        if column not in present:
            return out
        has_nc = "not_captured" in present
        has_ep = "endpoint_id" in present
        has_st = "status_code" in present
        ep_expr = "endpoint_id" if has_ep else "''"
        st_expr = "status_code" if has_st else "0"
        provider_expr = "provider" if "provider" in present else "''"
        nc_expr = "COALESCE(SUM(not_captured),0)" if has_nc else "0"
        where, args = usage_summary._where(start, end, applied)
        clauses = [where]
        if dim != "org":
            clauses.append(f"{column} IS NOT NULL AND {column} != ''")
        where_sql = " AND ".join(clauses)
        rows = conn.execute(
            f"SELECT {column} AS group_id, model, {ep_expr} AS endpoint_id,"
            f" {provider_expr} AS provider, {st_expr} AS status_code, "
            f"COALESCE(SUM(calls),0) AS calls, COALESCE(SUM(tokens_in),0) AS ti, "
            f"COALESCE(SUM(tokens_out),0) AS to_, {nc_expr} AS nc "
            f"FROM usage_daily WHERE {where_sql} "
            f"GROUP BY {column}, model, {ep_expr}, {provider_expr}, {st_expr}",
            args,
        ).fetchall()
    except sqlite3.Error as exc:
        if isinstance(exc, sqlite3.OperationalError):
            raise usage_summary.UsageSummaryError("usage_db_unreadable", str(exc)) from exc
        raise
    finally:
        conn.close()
    lookup = _price_lookup(admin_db)
    endpoints, provider_ids = load_registry_usage_context(registry_db)
    grouped: dict[str, dict[str, Any]] = {}
    by_reason_totals = {name: 0 for name in _UNPRICED_REASONS}
    for row in rows:
        gid = str(row["group_id"] or "")
        calls = int(row["calls"] or 0)
        tokens = int(row["ti"] or 0) + int(row["to_"] or 0)
        not_captured = int(row["nc"] or 0)
        endpoint = str(row["endpoint_id"] or "")
        status = int(row["status_code"] or 0)
        provider_id, native_format = resolve_usage_provider(
            endpoints, provider_ids, endpoint, row["provider"]
        )
        price = lookup.resolve(
            str(row["model"] or ""),
            endpoint_id=endpoint,
            provider_id=provider_id,
            native_format=native_format,
        )
        price_missing = price is None
        missing_endpoint_calls = calls if (endpoint == "" and status >= 400) else 0
        reasons: list[str] = []
        row_unpriced_calls = 0
        row_unpriced_tokens = 0
        if price_missing:
            reasons.append("missing_price")
            row_unpriced_calls = max(row_unpriced_calls, calls)
            row_unpriced_tokens = tokens
        if not_captured > 0:
            reasons.append("missing_tokens")
            row_unpriced_calls = max(row_unpriced_calls, not_captured)
        if missing_endpoint_calls > 0:
            reasons.append("missing_endpoint")
            row_unpriced_calls = max(row_unpriced_calls, missing_endpoint_calls)
        bucket = grouped.setdefault(
            gid,
            {
                "calls": 0,
                "tokens": 0,
                "unpriced_calls": 0,
                "unpriced_tokens": 0,
                "reasons": set(),
                "by_reason": {name: 0 for name in _UNPRICED_REASONS},
            },
        )
        bucket["calls"] += calls
        bucket["tokens"] += tokens
        totals["calls"] += calls
        totals["tokens"] += tokens
        if reasons:
            bucket["unpriced_calls"] += row_unpriced_calls
            bucket["unpriced_tokens"] += row_unpriced_tokens
            totals["unpriced_calls"] += row_unpriced_calls
            totals["unpriced_tokens"] += row_unpriced_tokens
            for name in reasons:
                bucket["reasons"].add(name)
            if "missing_price" in reasons:
                bucket["by_reason"]["missing_price"] += calls
                by_reason_totals["missing_price"] += calls
            if "missing_tokens" in reasons:
                bucket["by_reason"]["missing_tokens"] += not_captured
                by_reason_totals["missing_tokens"] += not_captured
            if "missing_endpoint" in reasons:
                bucket["by_reason"]["missing_endpoint"] += missing_endpoint_calls
                by_reason_totals["missing_endpoint"] += missing_endpoint_calls
    def ratio(unpriced: int, tokens: int) -> float | None:
        if tokens <= 0:
            return None
        return round(unpriced / tokens, 6)

    totals["unpriced_ratio"] = ratio(totals["unpriced_tokens"], totals["tokens"])
    totals["by_reason"] = by_reason_totals
    filtered = [
        (gid, values)
        for gid, values in grouped.items()
        if values["reasons"] and (not wanted_reason or wanted_reason in values["reasons"])
    ]
    filtered.sort(key=lambda item: (-item[1]["unpriced_tokens"], -item[1]["unpriced_calls"], item[0]))
    out["total_groups"] = len(filtered)
    out["truncated"] = len(filtered) > lim
    out["rows"] = [
        {
            "id": gid,
            "calls": values["calls"],
            "tokens": values["tokens"],
            "unpriced_calls": values["unpriced_calls"],
            "unpriced_tokens": values["unpriced_tokens"],
            "unpriced_ratio": ratio(values["unpriced_tokens"], values["tokens"]),
            "reasons": [name for name in _UNPRICED_REASONS if name in values["reasons"]],
            "by_reason": values["by_reason"],
        }
        for gid, values in filtered[:lim]
    ]
    return out


_QUOTA_FIELDS = (
    "max_amount_micros",
    "max_tokens",
    "max_requests",
    "rpm",
    "tpm",
    "concurrency",
)


def _quota_violation(child_label: str, child: dict[str, Any], parent_label: str, parent: dict[str, Any]) -> str | None:
    """下层上限不得超过上层：None 继承跳过；-1 不限只允许上层也不限或更高。"""
    for field in _QUOTA_FIELDS:
        child_value = child.get(field)
        parent_value = parent.get(field)
        if child_value is None or parent_value is None:
            continue
        try:
            child_value = int(child_value)
            parent_value = int(parent_value)
        except (TypeError, ValueError):
            continue
        if parent_value == -1:
            continue
        if child_value == -1 or child_value > parent_value:
            return (
                f"{child_label} 的 {field}（{child_value}）超过了上级 {parent_label} 的上限（{parent_value}）"
            )
    return None


def _quota_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.Error:
        return set()


def _quota_policies(registry_conn: sqlite3.Connection | None) -> dict[tuple[str, str], dict[str, Any]]:
    if registry_conn is None or not _table_exists(registry_conn, "quota_policies"):
        return {}
    return {
        (str(row["scope_kind"]), str(row["scope_id"])): dict(row)
        for row in registry_conn.execute("SELECT * FROM quota_policies").fetchall()
    }


def _check_quota_hierarchy(
    keys_conn: sqlite3.Connection,
    registry_conn: sqlite3.Connection | None,
    kind: str,
    scope_id: str,
    op: dict[str, Any],
) -> str | None:
    """配额层级校验：team ≤ org；project ≤ team ≤ org；team_member ≤ team ≤ org；key ≤ 各自上层。"""
    existing = _quota_policies(registry_conn)
    candidate = {field: op.get(field) for field in _QUOTA_FIELDS}
    policies = dict(existing)
    policies[(kind, scope_id)] = candidate

    def policy_of(parent_kind: str, parent_id: str) -> dict[str, Any] | None:
        return policies.get((parent_kind, parent_id))

    def team_org(team_id: str) -> str | None:
        if "organization_id" not in _quota_columns(keys_conn, "teams"):
            return None
        row = keys_conn.execute("SELECT organization_id FROM teams WHERE id=?", (team_id,)).fetchone()
        return row[0] if row is not None else None

    def project_team(project_id: str) -> str | None:
        if "team_id" not in _quota_columns(keys_conn, "projects"):
            return None
        row = keys_conn.execute("SELECT team_id FROM projects WHERE id=?", (project_id,)).fetchone()
        return row[0] if row is not None else None

    def check_ancestors(child_kind: str, child_id: str, child_label: str, chain: list[tuple[str, str]]) -> str | None:
        child_policy = policies.get((child_kind, child_id))
        if child_policy is None:
            return None
        for parent_kind, parent_id in chain:
            parent_policy = policy_of(parent_kind, parent_id)
            if parent_policy is None:
                continue
            problem = _quota_violation(
                child_label, child_policy, f"{parent_kind} {parent_id}", parent_policy
            )
            if problem:
                return problem
        return None

    # 1) 本层对上级
    if kind == "team":
        org_id = team_org(scope_id)
        if org_id:
            problem = check_ancestors("team", scope_id, f"team {scope_id}", [("org", org_id)])
            if problem:
                return problem
    elif kind == "project":
        team_id = project_team(scope_id)
        if team_id:
            chain = [("team", team_id)]
            org_id = team_org(team_id)
            if org_id:
                chain.append(("org", org_id))
            problem = check_ancestors("project", scope_id, f"project {scope_id}", chain)
            if problem:
                return problem
    elif kind == "team_member":
        team_id = scope_id.split(":", 1)[0]
        chain = [("team", team_id)]
        org_id = team_org(team_id)
        if org_id:
            chain.append(("org", org_id))
        problem = check_ancestors("team_member", scope_id, f"team_member {scope_id}", chain)
        if problem:
            return problem
    elif kind == "key":
        columns = _quota_columns(keys_conn, "virtual_keys")
        row = keys_conn.execute(
            "SELECT * FROM virtual_keys WHERE id=?", (scope_id,)
        ).fetchone()
        if row is not None:
            row_map = dict(row)
            chain: list[tuple[str, str]] = []
            if "project_id" in columns and row_map.get("project_id"):
                chain.append(("project", str(row_map["project_id"])))
            if "team_id" in columns and row_map.get("team_id"):
                chain.append(("team", str(row_map["team_id"])))
                org_id = team_org(str(row_map["team_id"]))
                if org_id:
                    chain.append(("org", org_id))
            if "user_id" in columns and row_map.get("user_id"):
                chain.append(("user", str(row_map["user_id"])))
            if "organization_id" in columns and row_map.get("organization_id"):
                org_id = str(row_map["organization_id"])
                if ("org", org_id) not in chain:
                    chain.append(("org", org_id))
            if "agent_id" in columns and row_map.get("agent_id"):
                chain.append(("agent", str(row_map["agent_id"])))
            problem = check_ancestors("key", scope_id, f"key {scope_id}", chain)
            if problem:
                return problem

    # 2) 改上层时，检查已有直属下层策略
    if kind == "org" and "organization_id" in _quota_columns(keys_conn, "teams"):
        teams = keys_conn.execute(
            "SELECT id FROM teams WHERE organization_id=?", (scope_id,)
        ).fetchall()
        for (team_id,) in teams:
            child = policy_of("team", str(team_id))
            if child is None:
                continue
            problem = _quota_violation(
                f"team {team_id}", child, f"org {scope_id}", candidate
            )
            if problem:
                return problem
    elif kind == "team":
        if "team_id" in _quota_columns(keys_conn, "projects"):
            projects = keys_conn.execute(
                "SELECT id FROM projects WHERE team_id=?", (scope_id,)
            ).fetchall()
            for (project_id,) in projects:
                child = policy_of("project", str(project_id))
                if child is None:
                    continue
                problem = _quota_violation(
                    f"project {project_id}", child, f"team {scope_id}", candidate
                )
                if problem:
                    return problem
        prefix = scope_id + ":"
        for (child_kind, child_id), child in existing.items():
            if child_kind == "team_member" and child_id.startswith(prefix):
                problem = _quota_violation(
                    f"team_member {child_id}", child, f"team {scope_id}", candidate
                )
                if problem:
                    return problem
        if "team_id" in _quota_columns(keys_conn, "virtual_keys"):
            keys = keys_conn.execute(
                "SELECT id FROM virtual_keys WHERE team_id=?", (scope_id,)
            ).fetchall()
            for (key_id,) in keys:
                child = policy_of("key", str(key_id))
                if child is None:
                    continue
                problem = _quota_violation(
                    f"key {key_id}", child, f"team {scope_id}", candidate
                )
                if problem:
                    return problem
    elif kind == "project" and "project_id" in _quota_columns(keys_conn, "virtual_keys"):
        keys = keys_conn.execute(
            "SELECT id FROM virtual_keys WHERE project_id=?", (scope_id,)
        ).fetchall()
        for (key_id,) in keys:
            child = policy_of("key", str(key_id))
            if child is None:
                continue
            problem = _quota_violation(
                f"key {key_id}", child, f"project {scope_id}", candidate
            )
            if problem:
                return problem
    elif kind == "user" and "user_id" in _quota_columns(keys_conn, "virtual_keys"):
        keys = keys_conn.execute(
            "SELECT id FROM virtual_keys WHERE user_id=?", (scope_id,)
        ).fetchall()
        for (key_id,) in keys:
            child = policy_of("key", str(key_id))
            if child is None:
                continue
            problem = _quota_violation(
                f"key {key_id}", child, f"user {scope_id}", candidate
            )
            if problem:
                return problem
    elif kind == "agent" and "agent_id" in _quota_columns(keys_conn, "virtual_keys"):
        keys = keys_conn.execute(
            "SELECT id FROM virtual_keys WHERE agent_id=?", (scope_id,)
        ).fetchall()
        for (key_id,) in keys:
            child = policy_of("key", str(key_id))
            if child is None:
                continue
            problem = _quota_violation(
                f"key {key_id}", child, f"agent {scope_id}", candidate
            )
            if problem:
                return problem
    return None


# ─── 写入前跨库校验（供 change_routes 调用）────────────────────────────────────


def validate_v12_ops(ops: list[Any], *, registry_db: str | None, keys_db: str | None, admin_db: str | None, usage_db: str | None) -> str | None:
    """返回拒绝原因（None = 通过）。只校验跨库引用与文档纯度，形状校验在 Rust。"""
    quota_ops = []
    others = []
    for op in ops:
        if not isinstance(op, dict):
            return "变更文档的操作必须是对象"
        name = str(op.get("op") or "")
        if name.startswith("quota."):
            quota_ops.append(op)
        else:
            others.append(name)
    if quota_ops and others:
        return "配额类操作必须单独成文档，不能与配置/其它操作混在一起（审计分类为 quota）。"
    keys_conn = _ro(keys_db)
    registry_conn = _ro(registry_db)
    try:
        for op in ops:
            if not isinstance(op, dict):
                continue
            name = str(op.get("op") or "")
            if name == "model_group.upsert":
                org_ids = op.get("visible_orgs") or []
                if op.get("visibility_mode") == "selected":
                    if not isinstance(org_ids, list) or not org_ids:
                        return "visibility_mode=selected 时 visible_orgs 至少要有一个组织"
                    if keys_conn is None:
                        return "身份库不可读，无法校验可见组织"
                    for org_id in org_ids:
                        row = keys_conn.execute(
                            "SELECT enabled FROM organizations WHERE id=?", (str(org_id),)
                        ).fetchone()
                        if row is None:
                            return f"可见组织不存在：{org_id}"
                        if not bool(row["enabled"]):
                            return f"可见组织已停用：{org_id}"
                if registry_conn is not None and _table_exists(registry_conn, "endpoints"):
                    exists = registry_conn.execute(
                        "SELECT 1 FROM endpoints WHERE model_name=? LIMIT 1", (str(op.get("id") or ""),)
                    ).fetchone()
                    if exists is None:
                        return f"模型组在登记里不存在：{op.get('id')}（先登记接入点再维护模型组属性）"
            elif name in ("quota.upsert", "quota.remove"):
                kind = str(op.get("scope_kind") or "")
                scope_id = str(op.get("scope_id") or "")
                if keys_conn is None:
                    return "身份库不可读，无法校验配额对象"
                if kind == "org":
                    row = keys_conn.execute(
                        "SELECT enabled FROM organizations WHERE id=?", (scope_id,)
                    ).fetchone()
                    if row is None:
                        return f"配额对象组织不存在：{scope_id}"
                    if not bool(row["enabled"]):
                        return f"配额对象组织已停用：{scope_id}"
                elif kind == "key":
                    row = keys_conn.execute(
                        "SELECT enabled FROM virtual_keys WHERE id=?", (scope_id,)
                    ).fetchone()
                    if row is None:
                        return f"配额对象密钥不存在：{scope_id}"
                elif kind == "project":
                    if not _table_exists(keys_conn, "projects"):
                        return f"配额对象项目不存在：{scope_id}"
                    row = keys_conn.execute(
                        "SELECT enabled FROM projects WHERE id=?", (scope_id,)
                    ).fetchone()
                    if row is None:
                        return f"配额对象项目不存在：{scope_id}"
                    if not bool(row["enabled"]):
                        return f"配额对象项目已停用：{scope_id}"
                elif kind == "team":
                    if not _table_exists(keys_conn, "teams"):
                        return f"配额对象团队不存在：{scope_id}"
                    row = keys_conn.execute(
                        "SELECT enabled FROM teams WHERE id=?", (scope_id,)
                    ).fetchone()
                    if row is None:
                        return f"配额对象团队不存在：{scope_id}"
                    if not bool(row["enabled"]):
                        return f"配额对象团队已停用：{scope_id}"
                elif kind == "user":
                    if not _table_exists(keys_conn, "users"):
                        return f"配额对象用户不存在：{scope_id}"
                    row = keys_conn.execute(
                        "SELECT enabled FROM users WHERE id=?", (scope_id,)
                    ).fetchone()
                    if row is None:
                        return f"配额对象用户不存在：{scope_id}"
                    if not bool(row["enabled"]):
                        return f"配额对象用户已停用：{scope_id}"
                elif kind == "agent":
                    if not _table_exists(keys_conn, "agents"):
                        return f"配额对象 Agent 不存在：{scope_id}"
                    row = keys_conn.execute(
                        "SELECT enabled FROM agents WHERE id=?", (scope_id,)
                    ).fetchone()
                    if row is None:
                        return f"配额对象 Agent 不存在：{scope_id}"
                    if not bool(row["enabled"]):
                        return f"配额对象 Agent 已停用：{scope_id}"
                elif kind == "team_member":
                    parts = scope_id.split(":", 1)
                    if len(parts) != 2 or not parts[0] or not parts[1]:
                        return f"团队成 scope_id 必须是 team_id:user_id：{scope_id}"
                    team_id, user_id = parts
                    if not _table_exists(keys_conn, "teams") or not _table_exists(keys_conn, "team_memberships"):
                        return f"配额对象团队成员不存在：{scope_id}"
                    team_row = keys_conn.execute(
                        "SELECT enabled FROM teams WHERE id=?", (team_id,)
                    ).fetchone()
                    if team_row is None:
                        return f"配额对象团队不存在：{team_id}"
                    if not bool(team_row["enabled"]):
                        return f"配额对象团队已停用：{team_id}"
                    if _table_exists(keys_conn, "users"):
                        user_row = keys_conn.execute(
                            "SELECT enabled FROM users WHERE id=?", (user_id,)
                        ).fetchone()
                        if user_row is None:
                            return f"配额对象用户不存在：{user_id}"
                        if not bool(user_row["enabled"]):
                            return f"配额对象用户已停用：{user_id}"
                    member = keys_conn.execute(
                        "SELECT 1 FROM team_memberships WHERE team_id=? AND user_id=?",
                        (team_id, user_id),
                    ).fetchone()
                    if member is None:
                        return f"配额对象团队成员关系不存在：{scope_id}"
                else:
                    return f"配额对象类型非法：{kind}"
                if name == "quota.upsert":
                    hierarchy = _check_quota_hierarchy(keys_conn, registry_conn, kind, scope_id, op)
                    if hierarchy:
                        return hierarchy
            elif name in ("team.upsert", "project.upsert", "org.upsert"):
                models = op.get("models")
                if models:
                    if not isinstance(models, list):
                        return "models 必须是模型组名单"
                    if registry_conn is None:
                        return "登记库不可读，无法校验团队/项目可用模型"
                    for model in models:
                        exists = registry_conn.execute(
                            "SELECT 1 FROM endpoints WHERE model_name=? LIMIT 1", (str(model),)
                        ).fetchone()
                        if exists is None:
                            return f"可用模型不存在：{model}"
            elif name in ("key.create", "key.set_allowed_models"):
                models = op.get("allowed_models")
                if models:
                    if not isinstance(models, list):
                        return "allowed_models 必须是模型组名单"
                    if registry_conn is None:
                        return "登记库不可读，无法校验可用模型"
                    for model in models:
                        exists = registry_conn.execute(
                            "SELECT 1 FROM endpoints WHERE model_name=? LIMIT 1", (str(model),)
                        ).fetchone()
                        if exists is None:
                            return f"可用模型不存在：{model}"
            elif name == "setting.upsert" and str(op.get("key") or "") == "routing.policy":
                parsed = _parse_json(str(op.get("value") or ""), None)
                if isinstance(parsed, dict) and parsed.get("candidate_order"):
                    if registry_conn is None:
                        return "登记库不可读，无法校验候选顺序"
                    for endpoint_id in parsed["candidate_order"]:
                        exists = registry_conn.execute(
                            "SELECT 1 FROM endpoints WHERE id=?", (str(endpoint_id),)
                        ).fetchone()
                        if exists is None:
                            return f"候选顺序里的接入点不存在：{endpoint_id}"
    except sqlite3.Error:
        return "跨库校验读取失败（身份库/登记库不可读），拒绝写入。"
    finally:
        if keys_conn is not None:
            keys_conn.close()
        if registry_conn is not None:
            registry_conn.close()
    return None


# ─── 路由 ─────────────────────────────────────────────────────────────────────


@router.get("/api/model-groups")
async def list_model_groups(request: Request) -> JSONResponse:
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    groups = read_model_groups(main.REGISTRY_DB)
    orgs = []
    conn = _ro(main.KEYS_DB)
    if conn is not None:
        try:
            if _table_exists(conn, "organizations"):
                cols = {row[1] for row in conn.execute("PRAGMA table_info(organizations)").fetchall()}
                name_expr = "name" if "name" in cols else "NULL"
                orgs = [
                    {"id": str(row["id"]), "name": row["name"], "enabled": bool(row["enabled"])}
                    for row in conn.execute(
                        f"SELECT id, enabled, {name_expr} AS name FROM organizations ORDER BY id"
                    ).fetchall()
                ]
        except sqlite3.Error:
            orgs = []
        finally:
            conn.close()
    return JSONResponse({"sampled_at": _now_iso(), "model_groups": groups, "organizations": orgs})


@router.get("/api/quotas")
async def list_quotas(request: Request) -> JSONResponse:
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    policies = read_quotas(main.REGISTRY_DB, main.ADMIN_DB, main.USAGE_DB)
    return JSONResponse(
        {
            "sampled_at": _now_iso(),
            "policies": policies,
            "note": "配额计数为进程内近似值，结算以用量事件为准；金额消耗按管理库最新价格近似估算。",
        }
    )


@router.post("/api/quotas/sync-spend")
async def sync_quota_spend(request: Request) -> JSONResponse:
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    if not main.GATEWAY_ADMIN_TOKEN:
        return JSONResponse({"error": "admin_token_not_configured"}, status_code=503)
    policies = read_quotas(main.REGISTRY_DB, main.ADMIN_DB, main.USAGE_DB)
    entries = [
        {
            "scope_kind": item["scope_kind"],
            "scope_id": item["scope_id"],
            "period": item.get("period") or "month",
            "spent_micros": int(item["usage"]["spent_micros"]),
        }
        for item in policies
    ]
    try:
        async with main._gateway_client() as client:
            res = await client.post(
                f"{main.GATEWAY_BASE_URL}/admin/quota-spend",
                headers={"Authorization": f"Bearer {main.GATEWAY_ADMIN_TOKEN}"},
                json={"entries": entries},
            )
    except httpx.HTTPError as exc:
        return JSONResponse(
            {"error": "gateway_unreachable", "detail": type(exc).__name__}, status_code=502
        )
    if res.status_code >= 400:
        return JSONResponse({"error": "gateway_rejected", "status": res.status_code}, status_code=502)
    return JSONResponse({"synced": len(entries), "policies": policies})


@router.get("/api/routing-policy")
async def routing_policy(request: Request) -> JSONResponse:
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    settings = read_registry_settings(main.REGISTRY_DB)
    endpoints = []
    conn = _ro(main.REGISTRY_DB)
    if conn is not None:
        try:
            if _table_exists(conn, "endpoints"):
                endpoints = [
                    {
                        "id": str(row["id"]),
                        "provider_id": str(row["provider_id"]),
                        "model_name": str(row["model_name"]),
                        "native_format": str(row["native_format"]),
                        "priority": int(row["priority"]),
                        "enabled": bool(row["enabled"]),
                    }
                    for row in conn.execute(
                        "SELECT id, provider_id, model_name, native_format, priority, enabled "
                        "FROM endpoints ORDER BY model_name, priority DESC, id"
                    ).fetchall()
                ]
        except sqlite3.Error:
            endpoints = []
        finally:
            conn.close()
    return JSONResponse({"sampled_at": _now_iso(), **settings, "endpoints": endpoints})


@router.post("/api/routes/preview")
async def route_preview(request: Request) -> JSONResponse:
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    if not main.GATEWAY_ADMIN_TOKEN:
        return JSONResponse({"error": "admin_token_not_configured"}, status_code=503)
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "invalid_json"}, status_code=422)
    if not isinstance(body, dict) or not isinstance(body.get("model"), str) or not body["model"].strip():
        return JSONResponse({"error": "invalid_parameters", "detail": "model 必填"}, status_code=422)
    payload = {
        "model": body["model"],
        "entry_format": body.get("entry_format") or "anthropic_messages",
        "org_id": body.get("org_id"),
        "key_allowed_models": body.get("key_allowed_models"),
    }
    key_id = body.get("key_id")
    if isinstance(key_id, str) and key_id:
        conn = _ro(main.KEYS_DB)
        if conn is not None:
            try:
                columns = {row[1] for row in conn.execute("PRAGMA table_info(virtual_keys)").fetchall()}
                allowed_expr = "k.allowed_models" if "allowed_models" in columns else "NULL"
                row = conn.execute(
                    "SELECT k.id, {expr} AS allowed_models, "
                    "COALESCE(k.organization_id, t.organization_id) AS org_id FROM virtual_keys k "
                    "LEFT JOIN teams t ON t.id = k.team_id WHERE k.id = ?".format(expr=allowed_expr),
                    (key_id,),
                ).fetchone()
                if row is None:
                    return JSONResponse({"error": "key_not_found", "detail": key_id}, status_code=404)
                payload["org_id"] = payload.get("org_id") or (row["org_id"] if row else None)
                payload["key_allowed_models"] = payload.get("key_allowed_models") or (
                    row["allowed_models"] if row else None
                )
            except sqlite3.Error:
                pass
            finally:
                conn.close()
    if payload.get("org_id") is not None:
        payload["org_id"] = str(payload["org_id"])
    if payload.get("key_allowed_models") is not None:
        payload["key_allowed_models"] = str(payload["key_allowed_models"])
    if payload.get("org_id") is None:
        payload.pop("org_id", None)
    if payload.get("key_allowed_models") is None:
        payload.pop("key_allowed_models", None)
    if payload["entry_format"] not in ("anthropic_messages", "openai_chat", "openai_responses"):
        return JSONResponse({"error": "invalid_entry_format"}, status_code=422)
    try:
        async with main._gateway_client(timeout=5.0) as client:
            res = await client.post(
                f"{main.GATEWAY_BASE_URL}/admin/route-preview",
                headers={"Authorization": f"Bearer {main.GATEWAY_ADMIN_TOKEN}"},
                json=payload,
            )
    except httpx.HTTPError as exc:
        return JSONResponse(
            {"error": "gateway_unreachable", "detail": type(exc).__name__}, status_code=502
        )
    try:
        data = res.json()
    except ValueError:
        data = {}
    if res.status_code >= 400:
        return JSONResponse(
            {"error": "gateway_rejected", "detail": data.get("error") if isinstance(data, dict) else None},
            status_code=502 if res.status_code >= 500 else res.status_code,
        )
    return JSONResponse(data)


@router.get("/api/denied-requests")
async def denied_requests(request: Request, status_code: int | None = None, reason: str | None = None, limit: int = 100):
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    role = main._role_of(ctx.get("account_id"))
    if role not in ("platform_admin", "ops", "internal_readonly", "cost_admin"):
        return main._forbidden("audit.read", message="当前账号无权查看被拒请求。")
    if not isinstance(limit, int) or limit <= 0 or limit > 500:
        return JSONResponse({"error": "invalid_parameters", "detail": "limit 必须在 1–500"}, status_code=422)
    conn = _ro(main.USAGE_DB)
    if conn is None:
        return JSONResponse({"error": "usage_store_not_configured"}, status_code=503)
    try:
        if not _table_exists(conn, "rejected_requests"):
            return JSONResponse(
                {
                    "error": "denied_requests_not_ready",
                    "detail": "用量库还没有 rejected_requests 表，先运行 admin migrate --usage <path> 补齐",
                },
                status_code=503,
            )
        clauses = []
        args: list[Any] = []
        if status_code is not None:
            if status_code not in (401, 413, 415, 429):
                return JSONResponse({"error": "invalid_parameters", "detail": "status_code 只能是 401/413/415/429"}, status_code=422)
            clauses.append("status_code = ?")
            args.append(int(status_code))
        if reason:
            clauses.append("reason = ?")
            args.append(str(reason)[:64])
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = [
            dict(row)
            for row in conn.execute(
                f"SELECT id, ts, request_id, path, status_code, reason, key_prefix, source_ip, client_id, detail "
                f"FROM rejected_requests{where} ORDER BY id DESC LIMIT ?",
                (*args, int(limit)),
            ).fetchall()
        ]
    except sqlite3.Error:
        return JSONResponse({"error": "denied_requests_unreadable"}, status_code=503)
    finally:
        conn.close()
    if role == "cost_admin":
        rows = [row for row in rows if row.get("reason") in ("quota_exceeded", "rate_limited")]
    return JSONResponse({"sampled_at": _now_iso(), "rejected": rows})
