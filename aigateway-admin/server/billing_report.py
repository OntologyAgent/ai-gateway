"""自然语言查账共享只读报表（V1.1 阶段 5：M12.3）。

- 指定账期且已有成本重算快照：直接读最新 `cost_recompute_runs` 的冻结行，与重算记录 /
  结算单 API 明细同口径；
- 未指定账期或账期尚无重算快照：读 `usage_daily` 并用统一 `PriceLookup` 当前价估算，
  调用数 / 令牌与用量汇总同表，估算函数与 `/api/usage/spend` 共用；
- 金额按币种分别累计，不跨币种相加；只读，不写库、不扫事件表。
"""

from __future__ import annotations

import calendar
import json
import sqlite3
import time
from typing import Any

from server.core.db import connect_admin as _connect_admin
from server.core.db import readonly_connect as _ro
from server.core.db import table_columns as _table_columns
from server.core.timeutil import utc_now_iso
from server.pricing.lookup import PriceLookup, load_registry_usage_context, resolve_usage_provider
from server.subscriptions import cost as subscription_cost
from server.usage import summary as usage_summary

MAX_LIMIT = 20
DEFAULT_LIMIT = 10
TOP_MODELS_LIMIT = 5

# 分组维度 → 重算行字段 / usage_daily 列名 / usage_daily 过滤键
GROUP_FIELDS: dict[str, dict[str, str]] = {
    "org": {"recompute": "org_id", "daily": "org_id", "filter": "org"},
    "project": {"recompute": "project_id", "daily": "project_id", "filter": "project"},
    "model": {"recompute": "model", "daily": "model", "filter": "model"},
    "provider": {"recompute": "provider_id", "daily": "provider", "filter": "provider"},
}

FILTER_KEYS: dict[str, tuple[str, str]] = {
    "org_id": ("org_id", "org"),
    "org": ("org_id", "org"),
    "project_id": ("project_id", "project"),
    "project": ("project_id", "project"),
    "model": ("model", "model"),
    "provider_id": ("provider_id", "provider"),
    "provider": ("provider_id", "provider"),
}

REASON_LABELS = {
    "missing_price": "缺少价格",
    "missing_tokens": "缺少令牌数",
    "invalid_time": "事件时间无效",
    "unknown": "未注明",
}


def _parse_json(raw: Any, default: Any) -> Any:
    try:
        return json.loads(raw) if isinstance(raw, str) and raw.strip() else default
    except ValueError:
        return default


def _normalize_value(raw: Any) -> list[str] | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, (list, tuple, set)):
        values = [str(item) for item in raw if str(item) != ""]
        return values or None
    return [str(raw)]


def _normalize_filters(
    org_id: Any = None,
    project_id: Any = None,
    model: Any = None,
    provider_id: Any = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, list[str]]:
    raw: dict[str, Any] = {}
    for key, value in (("org_id", org_id), ("project_id", project_id), ("model", model), ("provider_id", provider_id)):
        if value is not None and value != "":
            raw[key] = value
    for key, value in (extra or {}).items():
        if key in FILTER_KEYS and value is not None and value != "":
            canonical = FILTER_KEYS[key][0]
            raw[canonical] = value
    out: dict[str, list[str]] = {}
    for key, value in raw.items():
        values = _normalize_value(value)
        if values:
            out[FILTER_KEYS[key][0]] = values
    return out


def _filter_echo(applied: dict[str, list[str]]) -> dict[str, Any]:
    return {key: (values[0] if len(values) == 1 else values) for key, values in applied.items()}


def _matches(value: Any, allowed: list[str] | None) -> bool:
    if allowed is None:
        return True
    return str(value if value is not None else "") in allowed


def _empty_bucket() -> dict[str, Any]:
    return {
        "calls": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "cached_tokens": 0,
        "unpriced_calls": 0,
        "unpriced_tokens": 0,
        "by_currency": {},
    }


def _add_bucket(target: dict[str, Any], *, calls: int, ti: int, to: int, cached: int,
                unpriced_calls: int, unpriced_tokens: int, currency: str = "", amount: int = 0) -> None:
    target["calls"] += calls
    target["tokens_in"] += ti
    target["tokens_out"] += to
    target["cached_tokens"] += cached
    target["unpriced_calls"] += unpriced_calls
    target["unpriced_tokens"] += unpriced_tokens
    if currency:
        target["by_currency"][currency] = int(target["by_currency"].get(currency, 0)) + int(amount)


def _rank(bucket: dict[str, Any]) -> tuple[int, int, str]:
    # 仅用于展示排序：跨币种数值之和不能当作合计金额
    return (-sum(int(v) for v in bucket["by_currency"].values()), -int(bucket["calls"]), "")


def _ratio(unpriced_tokens: int, total_tokens: int) -> float | None:
    return round(unpriced_tokens / total_tokens, 6) if total_tokens > 0 else None


def _unpriced_note(unpriced_calls: int, unpriced_tokens: int, total_tokens: int, reasons: dict[str, int], *, estimated: bool = False) -> str:
    if unpriced_calls <= 0:
        return "范围内没有未计价调用（未计价占比 0%）。" if not estimated else "范围内没有未计价调用；花费按当前价格估算。"
    ratio = _ratio(unpriced_tokens, total_tokens)
    ratio_text = ("%.2f%%" % (ratio * 100.0)) if ratio is not None else "—"
    detail = "；".join(
        f"{REASON_LABELS.get(key, key)} {count} 次"
        for key, count in sorted(reasons.items()) if count > 0
    )
    prefix = "花费按当前价格估算（仅参考）。" if estimated else ""
    return (
        f"{prefix}未计价 {unpriced_calls} 次、{unpriced_tokens} tokens，占令牌 {ratio_text}；"
        f"原因：{detail or '未注明'}。未计价不记 0，金额仅含已计价调用。"
    )


def _finalize_buckets(buckets: dict[str, dict[str, Any]], limit: int) -> tuple[list[dict[str, Any]], bool, int]:
    ordered = sorted(buckets.items(), key=lambda item: (_rank(item[1])[0], _rank(item[1])[1], item[0]))
    rows = []
    for gid, bucket in ordered[:limit]:
        rows.append({
            "id": gid,
            "calls": bucket["calls"],
            "tokens_in": bucket["tokens_in"],
            "tokens_out": bucket["tokens_out"],
            "cached_tokens": bucket["cached_tokens"],
            "unpriced_calls": bucket["unpriced_calls"],
            "unpriced_tokens": bucket["unpriced_tokens"],
            "by_currency": dict(bucket["by_currency"]),
        })
    return rows, len(ordered) > limit, len(ordered)


def _totals_view(total: dict[str, Any]) -> dict[str, Any]:
    tokens_total = total["tokens_in"] + total["tokens_out"]
    return {
        **total,
        "unpriced_ratio": _ratio(total["unpriced_tokens"], tokens_total),
    }


def _load_latest_recompute(admin_db: str | None, period: str) -> dict[str, Any] | None:
    conn = _connect_admin(admin_db, readonly=True)
    if conn is None:
        return None
    try:
        cols = _table_columns(conn, "cost_recompute_runs")
        needed = {"id", "version", "day_offset_minutes", "period_start", "period_end", "lines_json"}
        if not needed.issubset(cols):
            return None
        row = conn.execute(
            "SELECT id, version, day_offset_minutes, period_start, period_end, lines_json"
            " FROM cost_recompute_runs WHERE period = ? ORDER BY version DESC LIMIT 1",
            (period,),
        ).fetchone()
        if row is None:
            return None
        lines = _parse_json(row["lines_json"], [])
        return {
            "id": str(row["id"]),
            "version": int(row["version"] or 0),
            "day_offset_minutes": int(row["day_offset_minutes"] or 0),
            "period_start": row["period_start"],
            "period_end": row["period_end"],
            "lines": lines if isinstance(lines, list) else [],
        }
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _recompute_report(
    period: str,
    run: dict[str, Any],
    group_by: str,
    applied: dict[str, list[str]],
    limit: int,
    offset_minutes: int,
) -> dict[str, Any]:
    group_field = GROUP_FIELDS[group_by]["recompute"]
    buckets: dict[str, dict[str, Any]] = {}
    model_buckets: dict[str, dict[str, Any]] = {}
    total = _empty_bucket()
    reasons: dict[str, int] = {}
    for raw in run["lines"]:
        if not isinstance(raw, dict):
            continue
        if not all(_matches(raw.get(field), applied.get(key)) for key, field in (
            ("org_id", "org_id"), ("project_id", "project_id"), ("model", "model"), ("provider_id", "provider_id"),
        )):
            continue
        calls = int(raw.get("calls") or 0)
        ti = int(raw.get("tokens_in") or 0)
        to = int(raw.get("tokens_out") or 0)
        cached = int(raw.get("cached_tokens") or 0)
        unpriced_calls = int(raw.get("unpriced_calls") or 0)
        unpriced_tokens = int(raw.get("unpriced_tokens") or 0)
        currency = ""
        amount = 0
        if raw.get("priced"):
            currency = str(raw.get("currency") or "")
            amount = int(raw.get("cost_micros") or 0)
        if unpriced_calls > 0:
            line_reasons = raw.get("reasons") if isinstance(raw.get("reasons"), list) else []
            for reason in (line_reasons or ["unknown"]):
                reason_key = str(reason)
                reasons[reason_key] = reasons.get(reason_key, 0) + unpriced_calls
        for target in (
            buckets.setdefault(str(raw.get(group_field) or ""), _empty_bucket()),
            model_buckets.setdefault(str(raw.get("model") or ""), _empty_bucket()),
            total,
        ):
            _add_bucket(
                target, calls=calls, ti=ti, to=to, cached=cached,
                unpriced_calls=unpriced_calls, unpriced_tokens=unpriced_tokens,
                currency=currency, amount=amount,
            )
    rows, truncated, total_groups = _finalize_buckets(buckets, limit)
    top_models, _, _ = _finalize_buckets(model_buckets, TOP_MODELS_LIMIT)
    totals = _totals_view(total)
    offset = int(run.get("day_offset_minutes") if run.get("day_offset_minutes") is not None else offset_minutes)
    return {
        "ok": True,
        "source": "recompute",
        "estimated": False,
        "basis": "使用该账期最新成本重算快照，与成本重算记录及结算单 API 明细同口径；金额按币种分别合计。",
        "period": period,
        "period_start": run.get("period_start"),
        "period_end": run.get("period_end"),
        "recompute_version": int(run.get("version") or 0),
        "recompute_run_id": run.get("id"),
        "from_day": None,
        "to_day": None,
        "window_days": None,
        "group_by": group_by,
        "filters": _filter_echo(applied),
        "limit": limit,
        "rows": rows,
        "top_models": top_models,
        "totals": totals,
        "total_groups": total_groups,
        "truncated": truncated,
        "unpriced_note": _unpriced_note(
            totals["unpriced_calls"], totals["unpriced_tokens"],
            totals["tokens_in"] + totals["tokens_out"], reasons,
        ),
        "currency_note": "各币种分别累计，不跨币种相加；行排序按各币种金额数值之和仅作展示排序。",
        **usage_summary.timezone_fields(offset),
        "sampled_at": utc_now_iso(),
    }


def _daily_report(
    admin_db: str | None,
    usage_db: str | None,
    registry_db: str | None = None,
    *,
    period: str | None,
    period_start: str | None,
    period_end: str | None,
    from_day: str,
    to_day: str,
    window_days: int,
    group_by: str,
    applied: dict[str, list[str]],
    limit: int,
    offset_minutes: int,
) -> dict[str, Any]:
    daily_filters: dict[str, Any] = {}
    for key, values in applied.items():
        daily_key = FILTER_KEYS[key][1]
        daily_filters[daily_key] = values[0] if len(values) == 1 else values
    parsed = usage_summary._parse_filters(daily_filters)
    group_col = GROUP_FIELDS[group_by]["daily"]
    conn = _ro(usage_db or "")
    if conn is None:
        raise usage_summary.UsageSummaryError("usage_db_not_configured", "管理面没有接用量库")
    try:
        usage_summary._check_meta(conn, offset_minutes)
        present = {row[1] for row in conn.execute("PRAGMA table_info(usage_daily)").fetchall()}
        if group_col not in present:
            raise usage_summary.UsageSummaryError("usage_db_unreadable", "用量日汇总缺少分组列 " + group_col)
        where_sql, where_args = usage_summary._where(from_day, to_day, parsed)
        model_expr = "model" if "model" in present else "''"
        ep_expr = "endpoint_id" if "endpoint_id" in present else "''"
        provider_expr = "provider" if "provider" in present else "''"
        rows = conn.execute(
            f"SELECT {group_col} AS group_id, {model_expr} AS model, {ep_expr} AS endpoint_id,"
            f" {provider_expr} AS provider, COALESCE(SUM(calls),0) AS calls,"
            " COALESCE(SUM(tokens_in),0) AS ti, COALESCE(SUM(tokens_out),0) AS to_,"
            " COALESCE(SUM(cached_tokens),0) AS cached"
            f" FROM usage_daily WHERE {where_sql}"
            f" GROUP BY {group_col}, {model_expr}, {ep_expr}, {provider_expr}",
            where_args,
        ).fetchall()
    except sqlite3.Error as exc:
        if isinstance(exc, sqlite3.OperationalError):
            raise usage_summary.UsageSummaryError("usage_db_unreadable", str(exc)) from exc
        raise
    finally:
        conn.close()

    from server.system.catalog_governance import estimate_cost_micros

    lookup = PriceLookup.load(admin_db, int(time.time()))
    endpoints, provider_ids = load_registry_usage_context(registry_db)
    buckets: dict[str, dict[str, Any]] = {}
    model_buckets: dict[str, dict[str, Any]] = {}
    total = _empty_bucket()
    for row in rows:
        gid = str(row["group_id"] or "")
        calls = int(row["calls"] or 0)
        ti = int(row["ti"] or 0)
        to_ = int(row["to_"] or 0)
        cached = int(row["cached"] or 0)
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
            currency, amount, unpriced_calls, unpriced_tokens = "", 0, calls, ti + to_
        else:
            currency = str(price.get("currency") or "USD")
            amount = estimate_cost_micros(price, ti, to_, cached)
            unpriced_calls, unpriced_tokens = 0, 0
        for target in (
            buckets.setdefault(gid, _empty_bucket()),
            model_buckets.setdefault(str(row["model"] or ""), _empty_bucket()),
            total,
        ):
            _add_bucket(
                target, calls=calls, ti=ti, to=to_, cached=cached,
                unpriced_calls=unpriced_calls, unpriced_tokens=unpriced_tokens,
                currency=currency, amount=amount,
            )
    report_rows, truncated, total_groups = _finalize_buckets(buckets, limit)
    top_models, _, _ = _finalize_buckets(model_buckets, TOP_MODELS_LIMIT)
    totals = _totals_view(total)
    reasons = {"missing_price": totals["unpriced_calls"]} if totals["unpriced_calls"] > 0 else {}
    if period:
        basis = (
            "该账期尚无成本重算快照，花费按当前用量日汇总与当前价格估算（仅参考，不跨币种相加）；"
            "已结算金额以重算快照与结算单为准。"
        )
    else:
        basis = (
            "按用量日汇总与当前价格估算（与用量汇总 / 花费榜同口径，不跨币种相加）；"
            "已结算账期请指定 period 以使用冻结重算快照。"
        )
    return {
        "ok": True,
        "source": "usage_daily_estimate",
        "estimated": True,
        "basis": basis,
        "period": period,
        "period_start": period_start,
        "period_end": period_end,
        "recompute_version": 0,
        "recompute_run_id": None,
        "from_day": from_day,
        "to_day": to_day,
        "window_days": window_days,
        "group_by": group_by,
        "filters": _filter_echo(applied),
        "limit": limit,
        "rows": report_rows,
        "top_models": top_models,
        "totals": totals,
        "total_groups": total_groups,
        "truncated": truncated,
        "unpriced_note": _unpriced_note(
            totals["unpriced_calls"], totals["unpriced_tokens"],
            totals["tokens_in"] + totals["tokens_out"], reasons, estimated=True,
        ),
        "currency_note": "各币种分别累计，不跨币种相加；行排序按各币种金额数值之和仅作展示排序。",
        **usage_summary.timezone_fields(offset_minutes),
        "sampled_at": utc_now_iso(),
    }


def cost_report(
    admin_db: str | None,
    usage_db: str | None,
    registry_db: str | None,
    *,
    period: str | None = None,
    from_day: Any = None,
    to_day: Any = None,
    window_days: Any = None,
    window_hours: Any = None,
    group_by: str = "org",
    org_id: Any = None,
    project_id: Any = None,
    model: Any = None,
    provider_id: Any = None,
    filters: dict[str, Any] | None = None,
    limit: Any = DEFAULT_LIMIT,
    offset_minutes: int | None = None,
) -> dict[str, Any]:
    dim = str(group_by or "org").strip()
    if dim not in GROUP_FIELDS:
        raise ValueError("group_by 只能取 org / project / model / provider")
    try:
        lim = int(limit)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"limit 必须是 1–{MAX_LIMIT} 的整数") from exc
    if lim < 1 or lim > MAX_LIMIT:
        raise ValueError(f"limit 必须是 1–{MAX_LIMIT} 的整数")
    has_range = any(v not in (None, "") for v in (from_day, to_day, window_days, window_hours))
    if period not in (None, ""):
        if has_range:
            raise ValueError("period 与时间范围参数不能同时使用")
        period_s = str(period)
        if not subscription_cost.valid_period(period_s):
            raise ValueError("period 必须是 YYYY-MM")
    else:
        period_s = None
    applied = _normalize_filters(org_id, project_id, model, provider_id, filters)
    offset = int(offset_minutes) if offset_minutes is not None else usage_summary.reporting_offset_minutes(registry_db)

    if period_s is not None:
        run = _load_latest_recompute(admin_db, period_s)
        if run is not None:
            return _recompute_report(period_s, run, dim, applied, lim, offset)
        year, month = int(period_s[:4]), int(period_s[5:])
        last_day = calendar.monthrange(year, month)[1]
        start_day, end_day = period_s + "-01", f"{period_s}-{last_day:02d}"
        period_start, period_end = subscription_cost.period_bounds_utc(period_s, offset)
        return _daily_report(
            admin_db, usage_db, registry_db,
            period=period_s, period_start=period_start, period_end=period_end,
            from_day=start_day, to_day=end_day, window_days=last_day,
            group_by=dim, applied=applied, limit=lim, offset_minutes=offset,
        )

    start, end, days = usage_summary.resolve_range(
        window_days=window_days, window_hours=window_hours,
        from_day=from_day, to_day=to_day, offset_minutes=offset,
    )
    return _daily_report(
        admin_db, usage_db, registry_db,
        period=None, period_start=None, period_end=None,
        from_day=start, to_day=end, window_days=days,
        group_by=dim, applied=applied, limit=lim, offset_minutes=offset,
    )
