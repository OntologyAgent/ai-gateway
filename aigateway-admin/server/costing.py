"""账期切分与 API 用量成本重算（V1.1 阶段 3：M13.5 / M5.5）。

- 账期复用管理库 `billing_periods`（按部署统计时区偏移的自然月，UTC 边界左闭右开）；
- 成本重算按事件时间逐事件回放 `PriceLookup`（别名 / 接入点绑价 / 版本生效期），
  按接入点协议面区分 Anthropic 与 OpenAI 的 token 语义；
- 每次重算生成 `cost_recompute_runs` 不可变快照，保存合计、聚合行、与上一快照的差异；
- 所有读写只读用量库与登记库，不修改事件明细；已锁定账期拒绝重算。
"""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from server.core.db import connect_admin as _connect_admin
from server.core.db import table_columns as _table_columns
from server.core.timeutil import utc_now_iso
from server.pricing.common import PriceDocumentError, PricingNotReady, _note_error
from server.pricing.lookup import PriceLookup
from server.subscriptions import cost as subscription_cost

COST_RECOMPUTE_OPS = frozenset({"cost_recompute.run"})
MAX_RUN_LIMIT = 50
DEFAULT_RUN_LIMIT = 20

COST_RECOMPUTE_COLUMNS = (
    "id", "period", "version", "change_id", "actor", "source_ip", "reason", "note",
    "created_at", "day_offset_minutes", "period_start", "period_end", "event_count",
    "priced_events", "unpriced_events", "totals_json", "before_run_id", "before_json",
    "diff_json", "diff_lines_json", "lines_json",
)


def _admin_recompute_ready(conn: sqlite3.Connection) -> bool:
    if not set(COST_RECOMPUTE_COLUMNS).issubset(_table_columns(conn, "cost_recompute_runs")):
        return False
    return {"period", "day_offset_minutes", "status", "locked_at"}.issubset(
        _table_columns(conn, "billing_periods")
    )


def _require_recompute_ready(admin_db: str | None) -> sqlite3.Connection:
    conn = _connect_admin(admin_db, readonly=True)
    if conn is None:
        raise PricingNotReady("管理库没有配置或文件不存在，无法读取成本重算记录。")
    try:
        if not _admin_recompute_ready(conn):
            raise PricingNotReady(
                "管理库还没有成本重算记录表（cost_recompute_runs），请确认管理库已升级到 v9。"
            )
    except Exception:
        conn.close()
        raise
    return conn


def _reporting_offset(registry_db: str | None) -> int:
    from server.usage import summary as usage_summary

    return usage_summary.reporting_offset_minutes(registry_db)


def _offset_label(offset_minutes: int) -> str:
    from server.usage import summary as usage_summary

    return usage_summary.offset_label(offset_minutes)


def current_period(registry_db: str | None, now: datetime | None = None) -> str:
    """部署统计时区下的当前自然月 YYYY-MM。"""
    moment = now or datetime.now(timezone.utc)
    local = moment + timedelta(minutes=_reporting_offset(registry_db))
    return f"{local.year:04d}-{local.month:02d}"


def _rate(price: dict[str, Any], short: str, long: str) -> int:
    if short in price and price.get(short) is not None:
        return int(price.get(short) or 0)
    return int(price.get(long) or 0)


def cost_numerator(
    price: dict[str, Any],
    tokens_in: int,
    tokens_out: int,
    cached_tokens: int,
    native_format: str | None,
) -> int:
    """一次调用费用（整数分子：token × 单价，除以 1_000_000 得原币 micros）。

    协议语义：
    - anthropic_messages：`tokens_in` 不含缓存读，缓存读单独计价；
    - openai_chat / openai_responses 与协议未知：`tokens_in` 含缓存读，先扣缓存；
    - 输出 token 始终单独计价；缓存写入 token 未采集，不单独计价。
    """
    try:
        ti = max(int(tokens_in or 0), 0)
        to = max(int(tokens_out or 0), 0)
        cached = max(int(cached_tokens or 0), 0)
    except (TypeError, ValueError):
        return 0
    input_price = _rate(price, "input", "input_price_micros")
    output_price = _rate(price, "output", "output_price_micros")
    cache_read_price = _rate(price, "cache_read", "cache_read_price_micros")
    if str(native_format or "") == "anthropic_messages":
        uncached = ti
        cache_hit = cached
    else:
        cache_hit = min(cached, ti)
        uncached = ti - cache_hit
    return uncached * input_price + cache_hit * cache_read_price + to * output_price


def _registry_endpoints(registry_db: str | None) -> dict[str, dict[str, str]]:
    if not registry_db or not Path(registry_db).exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{registry_db}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return {}
    try:
        cols = _table_columns(conn, "endpoints")
        if not {"id"}.issubset(cols):
            return {}
        provider_expr = "provider_id" if "provider_id" in cols else "''"
        format_expr = "native_format" if "native_format" in cols else "''"
        rows = conn.execute(
            f"SELECT id, {provider_expr} AS provider_id, {format_expr} AS native_format FROM endpoints"
        ).fetchall()
        return {
            str(row["id"]): {
                "provider_id": str(row["provider_id"] or ""),
                "native_format": str(row["native_format"] or ""),
            }
            for row in rows
        }
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def _usage_ready(usage_db: str | None) -> str | None:
    if not usage_db or not Path(usage_db).exists():
        return "用量库没有配置或文件不存在，无法重算账期成本。"
    try:
        conn = sqlite3.connect(f"file:{usage_db}?mode=ro", uri=True, timeout=5)
        try:
            cols = _table_columns(conn, "usage_events")
        finally:
            conn.close()
    except sqlite3.Error:
        return "用量库读不了，无法重算账期成本。"
    if "ts" not in cols or "request_id" not in cols:
        return "用量库没有 usage_events 明细表，无法重算账期成本。"
    return None


def _line_key(line: dict[str, Any]) -> tuple[str, ...]:
    return (
        str(line.get("org_id") or ""),
        str(line.get("project_id") or ""),
        str(line.get("model") or ""),
        str(line.get("endpoint_id") or ""),
        str(line.get("provider_id") or ""),
        str(line.get("currency") or ""),
        "1" if line.get("priced") else "0",
    )


def _public_line(line: dict[str, Any]) -> dict[str, Any]:
    return {
        "org_id": str(line.get("org_id") or ""),
        "project_id": str(line.get("project_id") or ""),
        "model": str(line.get("model") or ""),
        "endpoint_id": str(line.get("endpoint_id") or ""),
        "provider_id": str(line.get("provider_id") or ""),
        "currency": str(line.get("currency") or ""),
        "priced": bool(line.get("priced")),
        "calls": int(line.get("calls") or 0),
        "tokens_in": int(line.get("tokens_in") or 0),
        "tokens_out": int(line.get("tokens_out") or 0),
        "cached_tokens": int(line.get("cached_tokens") or 0),
        "cost_micros": int(line.get("cost_micros") or 0),
        "unpriced_calls": int(line.get("unpriced_calls") or 0),
        "unpriced_tokens": int(line.get("unpriced_tokens") or 0),
        "reasons": sorted(str(item) for item in line.get("reasons") or []),
    }


def _diff_metrics(before: dict[str, Any] | None, after: dict[str, Any] | None) -> dict[str, int]:
    b = before or {}
    a = after or {}
    keys = ("calls", "tokens_in", "tokens_out", "cached_tokens", "cost_micros", "unpriced_calls", "unpriced_tokens")
    delta = {key: int(a.get(key) or 0) - int(b.get(key) or 0) for key in keys}
    delta["tokens"] = delta["tokens_in"] + delta["tokens_out"]
    return delta


def _diff_lines(previous: list[dict[str, Any]], current: list[dict[str, Any]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    before_map = {_line_key(line): _public_line(line) for line in previous}
    after_map = {_line_key(line): _public_line(line) for line in current}
    keys = sorted(set(before_map) | set(after_map))
    changed: list[dict[str, Any]] = []
    added = removed = changed_count = 0
    currency_deltas: dict[str, dict[str, int]] = {}
    for key in keys:
        before = before_map.get(key)
        after = after_map.get(key)
        delta = _diff_metrics(before, after)
        if before is None:
            added += 1
        elif after is None:
            removed += 1
        elif any(value != 0 for value in delta.values()):
            changed_count += 1
        else:
            continue
        line_key = (before or after) or {}
        currency = str(line_key.get("currency") or "")
        if currency:
            bucket = currency_deltas.setdefault(
                currency,
                {
                    "amount_delta_micros": 0,
                    "calls_delta": 0,
                    "tokens_in_delta": 0,
                    "tokens_out_delta": 0,
                    "tokens_delta": 0,
                },
            )
            bucket["amount_delta_micros"] += delta["cost_micros"]
            bucket["calls_delta"] += delta["calls"]
            bucket["tokens_in_delta"] += delta["tokens_in"]
            bucket["tokens_out_delta"] += delta["tokens_out"]
            bucket["tokens_delta"] += delta["tokens"]
        changed.append({
            "key": {
                "org_id": key[0], "project_id": key[1], "model": key[2],
                "endpoint_id": key[3], "provider_id": key[4], "currency": key[5],
                "priced": key[6] == "1",
            },
            "before": before,
            "after": after,
            "delta": delta,
        })
    summary = {
        "baseline": "previous",
        "by_currency": currency_deltas,
        "added_lines": added,
        "removed_lines": removed,
        "changed_lines": changed_count,
    }
    return summary, changed


def compute_period_cost(
    admin_conn: sqlite3.Connection,
    usage_db: str | None,
    registry_db: str | None,
    period: str,
    offset_minutes: int,
) -> dict[str, Any]:
    """按事件时间回放账期内的 API 用量，返回合计与聚合行（不写库）。"""
    if not subscription_cost.valid_period(period):
        raise ValueError("invalid_period")
    start, end = subscription_cost.period_bounds_utc(period, offset_minutes)
    error = _usage_ready(usage_db)
    if error:
        raise RuntimeError(error)
    endpoints = _registry_endpoints(registry_db)
    lookup = PriceLookup(admin_conn)
    lines: dict[tuple[str, ...], dict[str, Any]] = {}
    totals: dict[str, Any] = {
        "event_count": 0,
        "priced_events": 0,
        "unpriced_events": 0,
        "calls": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "cached_tokens": 0,
        "unpriced_calls": 0,
        "unpriced_tokens": 0,
        "unpriced_ratio": None,
        "by_reason": {},
        "by_currency": {},
    }
    reason_counts: dict[str, int] = {}
    usage_conn = sqlite3.connect(f"file:{usage_db}?mode=ro", uri=True, timeout=10)
    usage_conn.row_factory = sqlite3.Row
    try:
        cols = _table_columns(usage_conn, "usage_events")
        def col(name: str, default: str = "''") -> str:
            return name if name in cols else default
        sql = (
            "SELECT ts, "
            f"{col('org_id')} AS org_id, {col('project_id')} AS project_id, "
            f"{col('provider')} AS provider, {col('model')} AS model, "
            f"{col('endpoint_id')} AS endpoint_id, {col('status_code', 'NULL')} AS status_code, "
            f"{col('tokens_in', 'NULL')} AS tokens_in, {col('tokens_out', 'NULL')} AS tokens_out, "
            f"{col('cached_tokens', 'NULL')} AS cached_tokens, {col('usage_state', 'NULL')} AS usage_state "
            "FROM usage_events WHERE ts >= ? AND ts < ? ORDER BY ts ASC"
        )
        cursor = usage_conn.execute(sql, (start, end))
        while True:
            batch = cursor.fetchmany(1000)
            if not batch:
                break
            for row in batch:
                totals["event_count"] += 1
                totals["calls"] += 1
                org = str(row["org_id"] or "")
                project = str(row["project_id"] or "")
                provider_raw = str(row["provider"] or "")
                model = str(row["model"] or "")
                endpoint_id = str(row["endpoint_id"] or "")
                endpoint_meta = endpoints.get(endpoint_id, {})
                provider = provider_raw or str(endpoint_meta.get("provider_id") or "")
                native_format = str(endpoint_meta.get("native_format") or "")
                state_text = row["usage_state"]
                ti_raw = row["tokens_in"]
                to_raw = row["tokens_out"]
                cached_raw = row["cached_tokens"]
                missing_tokens = state_text not in (None, "captured") or ti_raw is None or to_raw is None
                try:
                    ti = max(int(ti_raw or 0), 0)
                    to = max(int(to_raw or 0), 0)
                    cached = max(int(cached_raw or 0), 0)
                except (TypeError, ValueError):
                    ti, to, cached = 0, 0, 0
                    missing_tokens = True
                totals["tokens_in"] += ti
                totals["tokens_out"] += to
                totals["cached_tokens"] += cached
                moment = subscription_cost.parse_iso_utc(row["ts"])
                if missing_tokens or moment is None:
                    reason = "missing_tokens" if missing_tokens else "invalid_time"
                    reason_counts[reason] = reason_counts.get(reason, 0) + 1
                    totals["unpriced_events"] += 1
                    totals["unpriced_calls"] += 1
                    totals["unpriced_tokens"] += ti + to
                    key = (org, project, model, endpoint_id, provider, "", "0")
                    line = lines.setdefault(key, {
                        "org_id": org, "project_id": project, "model": model,
                        "endpoint_id": endpoint_id, "provider_id": provider, "currency": "",
                        "priced": False, "calls": 0, "tokens_in": 0, "tokens_out": 0,
                        "cached_tokens": 0, "_numerator": 0, "cost_micros": 0,
                        "unpriced_calls": 0, "unpriced_tokens": 0, "reasons": set(),
                    })
                    line["calls"] += 1
                    line["tokens_in"] += ti
                    line["tokens_out"] += to
                    line["cached_tokens"] += cached
                    line["unpriced_calls"] += 1
                    line["unpriced_tokens"] += ti + to
                    line["reasons"].add(reason)
                    continue
                lookup.ts_unix = int(moment.timestamp())
                price = lookup.resolve(
                    model,
                    endpoint_id=endpoint_id,
                    provider_id=provider or None,
                    native_format=native_format or None,
                )
                if price is None:
                    reason = "missing_price"
                    reason_counts[reason] = reason_counts.get(reason, 0) + 1
                    totals["unpriced_events"] += 1
                    totals["unpriced_calls"] += 1
                    totals["unpriced_tokens"] += ti + to
                    key = (org, project, model, endpoint_id, provider, "", "0")
                    line = lines.setdefault(key, {
                        "org_id": org, "project_id": project, "model": model,
                        "endpoint_id": endpoint_id, "provider_id": provider, "currency": "",
                        "priced": False, "calls": 0, "tokens_in": 0, "tokens_out": 0,
                        "cached_tokens": 0, "_numerator": 0, "cost_micros": 0,
                        "unpriced_calls": 0, "unpriced_tokens": 0, "reasons": set(),
                    })
                    line["calls"] += 1
                    line["tokens_in"] += ti
                    line["tokens_out"] += to
                    line["cached_tokens"] += cached
                    line["unpriced_calls"] += 1
                    line["unpriced_tokens"] += ti + to
                    line["reasons"].add(reason)
                    continue
                currency = str(price.get("currency") or "USD")
                numerator = cost_numerator(price, ti, to, cached, native_format or None)
                key = (org, project, model, endpoint_id, provider, currency, "1")
                line = lines.setdefault(key, {
                    "org_id": org, "project_id": project, "model": model,
                    "endpoint_id": endpoint_id, "provider_id": provider, "currency": currency,
                    "priced": True, "calls": 0, "tokens_in": 0, "tokens_out": 0,
                    "cached_tokens": 0, "_numerator": 0, "cost_micros": 0,
                    "unpriced_calls": 0, "unpriced_tokens": 0, "reasons": set(),
                })
                line["calls"] += 1
                line["tokens_in"] += ti
                line["tokens_out"] += to
                line["cached_tokens"] += cached
                line["_numerator"] += numerator
                totals["priced_events"] += 1
    finally:
        usage_conn.close()

    public_lines: list[dict[str, Any]] = []
    for key in sorted(lines):
        line = lines[key]
        if line["priced"]:
            line["cost_micros"] = int(line["_numerator"]) // 1_000_000
        public_lines.append(_public_line(line))
    by_currency: dict[str, dict[str, int]] = {}
    for line in public_lines:
        if not line["priced"]:
            continue
        bucket = by_currency.setdefault(
            line["currency"],
            {"amount_micros": 0, "calls": 0, "tokens_in": 0, "tokens_out": 0, "cached_tokens": 0},
        )
        bucket["amount_micros"] += line["cost_micros"]
        bucket["calls"] += line["calls"]
        bucket["tokens_in"] += line["tokens_in"]
        bucket["tokens_out"] += line["tokens_out"]
        bucket["cached_tokens"] += line["cached_tokens"]
    total_tokens = totals["tokens_in"] + totals["tokens_out"]
    totals["unpriced_ratio"] = (
        round(totals["unpriced_tokens"] / total_tokens, 6) if total_tokens > 0 else None
    )
    totals["by_reason"] = {key: reason_counts[key] for key in sorted(reason_counts) if reason_counts[key] > 0}
    totals["by_currency"] = by_currency
    return {
        "day_offset_minutes": int(offset_minutes),
        "period_start": start,
        "period_end": end,
        "event_count": totals["event_count"],
        "priced_events": totals["priced_events"],
        "unpriced_events": totals["unpriced_events"],
        "totals": totals,
        "lines": public_lines,
    }


def _shape_recompute_op(op: Any) -> dict[str, Any]:
    if not isinstance(op, dict):
        raise PriceDocumentError("变更操作必须是对象")
    name = op.get("op")
    if name not in COST_RECOMPUTE_OPS:
        raise PriceDocumentError(f"未知操作：{name}")
    allowed = {"op", "period", "note"}
    unknown = sorted(set(op.keys()) - allowed)
    if unknown:
        raise PriceDocumentError(
            "操作 cost_recompute.run 有未知字段：" + "、".join(str(key) for key in unknown)
        )
    if not isinstance(op.get("period"), str):
        raise PriceDocumentError("操作 cost_recompute.run 缺少字符串字段：period")
    note = op.get("note")
    if note is not None and not isinstance(note, str):
        raise PriceDocumentError("操作 cost_recompute.run 的字段 note 必须是字符串或空")
    return {
        "period": op["period"].strip(),
        "note": note.strip() if isinstance(note, str) and note.strip() else "",
        "raw_note": note,
    }


def _load_latest_run(conn: sqlite3.Connection, period: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, period, version, change_id, actor, source_ip, reason, note, created_at,"
        " day_offset_minutes, period_start, period_end, event_count, priced_events, unpriced_events,"
        " totals_json, before_run_id, before_json, diff_json, diff_lines_json, lines_json"
        " FROM cost_recompute_runs WHERE period = ? ORDER BY version DESC LIMIT 1",
        (period,),
    ).fetchone()
    return dict(row) if row is not None else None


def _parse_json(raw: Any, default: Any) -> Any:
    try:
        return json.loads(raw) if isinstance(raw, str) and raw.strip() else default
    except ValueError:
        return default


def eval_cost_recompute_run(raw: Any, state: Any) -> None:
    draft = _shape_recompute_op(raw)
    period = draft["period"]
    target_key = ("cost_recompute.run", period)
    if target_key in state.seen_targets:
        state.errors.append(f"同一份文档里同一个账期只能重算一次：{period}")
        state.changes.append({"op": "cost_recompute.run", "id": period, "before": None, "after": None})
        return
    state.seen_targets.add(target_key)
    errors: list[str] = []
    if not subscription_cost.valid_period(period):
        errors.append("账期（period）必须是 YYYY-MM")
    note_error = _note_error(draft.get("raw_note"))
    if note_error:
        errors.append(note_error)
    period_row: dict[str, Any] | None = None
    before_summary = None
    if not errors:
        try:
            row = state.conn.execute(
                "SELECT period, day_offset_minutes, status, locked_at, locked_by, note, created_at, updated_at"
                " FROM billing_periods WHERE period = ?",
                (period,),
            ).fetchone()
            period_row = dict(row) if row is not None else None
        except sqlite3.Error:
            errors.append("管理库缺少账期表（billing_periods），请确认管理库已升级。")
    if not errors and period_row is not None and str(period_row.get("status") or "") == "locked":
        errors.append(f"账期 {period} 已锁定，只能开调整单，不能重算。")
    offset = _reporting_offset(state.registry_db)
    if period_row is not None and period_row.get("day_offset_minutes") is not None:
        try:
            offset = int(period_row["day_offset_minutes"])
        except (TypeError, ValueError):
            pass
    result: dict[str, Any] | None = None
    previous: dict[str, Any] | None = None
    if not errors:
        try:
            try:
                previous_row = _load_latest_run(state.conn, period)
            except sqlite3.Error:
                errors.append("管理库缺少成本重算记录表（cost_recompute_runs），请确认管理库已升级到 v9。")
                previous_row = None
            if not errors:
                if previous_row is not None:
                    previous = previous_row
                result = compute_period_cost(
                    state.conn, state.usage_db, state.registry_db, period, offset
                )
        except RuntimeError as exc:
            errors.append(str(exc))
        except sqlite3.Error:
            errors.append("用量库或管理库读不了，无法重算账期成本。")
    before = None
    diff: dict[str, Any] = {
        "baseline": "none", "by_currency": {}, "added_lines": 0, "removed_lines": 0, "changed_lines": 0,
    }
    diff_lines: list[dict[str, Any]] = []
    if result is not None:
        if previous is not None:
            before = {
                "run_id": previous["id"],
                "version": int(previous.get("version") or 0),
                "created_at": previous.get("created_at"),
                "actor": previous.get("actor"),
                "reason": previous.get("reason"),
                "totals": _parse_json(previous.get("totals_json"), {}),
            }
            previous_lines = _parse_json(previous.get("lines_json"), [])
            if not isinstance(previous_lines, list):
                previous_lines = []
            diff, diff_lines = _diff_lines(previous_lines, result["lines"])
    after = None
    if result is not None and not errors:
        after = {
            "day_offset_minutes": result["day_offset_minutes"],
            "period_start": result["period_start"],
            "period_end": result["period_end"],
            "event_count": result["event_count"],
            "priced_events": result["priced_events"],
            "unpriced_events": result["unpriced_events"],
            "totals": result["totals"],
            "diff": {**diff, "diff_lines": diff_lines},
        }
    state.errors.extend(errors)
    state.changes.append({
        "op": "cost_recompute.run",
        "id": period,
        "before": before,
        "after": after,
    })
    if not errors and result is not None and after is not None:
        state.ready.append((
            "cost_recompute.run",
            draft,
            {
                "result": result,
                "before": before,
                "diff": diff,
                "diff_lines": diff_lines,
                "offset_minutes": offset,
            },
        ))


def apply_cost_recompute_run(
    conn: sqlite3.Connection,
    draft: dict[str, Any],
    decision: dict[str, Any],
    inserted_at: str,
    change_id: str,
    doc: dict[str, Any],
) -> None:
    period = str(draft["period"])
    offset = int(decision.get("offset_minutes") or 0)
    now_iso = inserted_at or utc_now_iso()
    row = conn.execute(
        "SELECT period, status FROM billing_periods WHERE period = ?", (period,)
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO billing_periods (period, day_offset_minutes, status, locked_at, locked_by, note, created_at, updated_at)"
            " VALUES (?, ?, 'open', NULL, NULL, '', ?, ?)",
            (period, offset, now_iso, now_iso),
        )
    elif str(row["status"] or "") == "locked":
        raise sqlite3.IntegrityError("period_locked")
    version_row = conn.execute(
        "SELECT COALESCE(MAX(version), 0) FROM cost_recompute_runs WHERE period = ?", (period,)
    ).fetchone()
    version = int(version_row[0] or 0) + 1
    result = decision["result"]
    before = decision.get("before")
    diff = decision.get("diff") or {}
    diff_lines = decision.get("diff_lines") or []
    run_id = "cr_" + str(change_id)
    conn.execute(
        "INSERT INTO cost_recompute_runs (id, period, version, change_id, actor, source_ip, reason, note,"
        " created_at, day_offset_minutes, period_start, period_end, event_count, priced_events,"
        " unpriced_events, totals_json, before_run_id, before_json, diff_json, diff_lines_json, lines_json)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            run_id, period, version, change_id,
            str(doc.get("actor") or "admin"), str(doc.get("source_ip") or ""),
            str(doc.get("reason") or ""), draft.get("note") or "",
            now_iso, offset, result["period_start"], result["period_end"],
            result["event_count"], result["priced_events"], result["unpriced_events"],
            json.dumps(result["totals"], ensure_ascii=False, sort_keys=True),
            before.get("run_id") if isinstance(before, dict) else None,
            json.dumps(before, ensure_ascii=False, sort_keys=True) if before is not None else None,
            json.dumps(diff, ensure_ascii=False, sort_keys=True),
            json.dumps(diff_lines, ensure_ascii=False, sort_keys=True),
            json.dumps(result["lines"], ensure_ascii=False, sort_keys=True),
        ),
    )


def _run_view(row: dict[str, Any], *, include_details: bool = False) -> dict[str, Any]:
    totals = _parse_json(row.get("totals_json"), {})
    diff = _parse_json(row.get("diff_json"), {})
    view: dict[str, Any] = {
        "id": row["id"],
        "period": row["period"],
        "version": int(row.get("version") or 0),
        "change_id": row.get("change_id"),
        "actor": row.get("actor"),
        "source_ip": row.get("source_ip"),
        "reason": row.get("reason"),
        "note": row.get("note"),
        "created_at": row.get("created_at"),
        "day_offset_minutes": int(row.get("day_offset_minutes") or 0),
        "period_start": row.get("period_start"),
        "period_end": row.get("period_end"),
        "event_count": int(row.get("event_count") or 0),
        "priced_events": int(row.get("priced_events") or 0),
        "unpriced_events": int(row.get("unpriced_events") or 0),
        "totals": totals,
        "before_run_id": row.get("before_run_id"),
        "before": _parse_json(row.get("before_json"), None),
        "diff": diff,
    }
    if row.get("version") is None:
        view["version"] = 0
    if include_details:
        diff_lines = _parse_json(row.get("diff_lines_json"), [])
        lines = _parse_json(row.get("lines_json"), [])
        view["diff"] = {**diff, "diff_lines": diff_lines if isinstance(diff_lines, list) else []}
        view["lines"] = lines if isinstance(lines, list) else []
    return view


def _period_row(conn: sqlite3.Connection, period: str) -> dict[str, Any] | None:
    try:
        row = conn.execute(
            "SELECT period, day_offset_minutes, status, locked_at, locked_by, note, created_at, updated_at"
            " FROM billing_periods WHERE period = ?",
            (period,),
        ).fetchone()
        return dict(row) if row is not None else None
    except sqlite3.Error:
        return None


def list_cost_recompute_runs(
    admin_db: str | None,
    registry_db: str | None,
    period: str,
    *,
    limit: int = DEFAULT_RUN_LIMIT,
) -> dict[str, Any]:
    if not subscription_cost.valid_period(period):
        raise ValueError("invalid_period")
    conn = _require_recompute_ready(admin_db)
    try:
        period_row = _period_row(conn, period)
        offset = _reporting_offset(registry_db)
        status = "open"
        if period_row is not None:
            if period_row.get("day_offset_minutes") is not None:
                try:
                    offset = int(period_row["day_offset_minutes"])
                except (TypeError, ValueError):
                    pass
            status = str(period_row.get("status") or "open")
        start, end = subscription_cost.period_bounds_utc(period, offset)
        rows = [
            dict(row)
            for row in conn.execute(
                "SELECT id, period, version, change_id, actor, source_ip, reason, note, created_at,"
                " day_offset_minutes, period_start, period_end, event_count, priced_events,"
                " unpriced_events, totals_json, before_run_id, before_json, diff_json,"
                " diff_lines_json, lines_json FROM cost_recompute_runs WHERE period = ?"
                " ORDER BY version DESC LIMIT ?",
                (period, max(1, min(int(limit), MAX_RUN_LIMIT))),
            ).fetchall()
        ]
    finally:
        conn.close()
    runs = [_run_view(row, include_details=False) for row in rows]
    latest = _run_view(rows[0], include_details=True) if rows else None
    return {
        "sampled_at": utc_now_iso(),
        "period": period,
        "status": status,
        "locked_at": period_row.get("locked_at") if period_row else None,
        "locked_by": period_row.get("locked_by") if period_row else None,
        "day_offset_minutes": offset,
        "timezone_offset_minutes": offset,
        "timezone_label": _offset_label(offset),
        "period_start": start,
        "period_end": end,
        "latest": latest,
        "runs": runs,
    }


def attach_period_summaries(
    admin_db: str | None,
    registry_db: str | None,
    periods: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """给 /api/costs/periods 的账期行补 UTC 边界、时区与最新 API 成本摘要（只读，容错）。"""
    conn: sqlite3.Connection | None = None
    ready = False
    try:
        conn = _connect_admin(admin_db, readonly=True)
        if conn is not None:
            ready = _admin_recompute_ready(conn)
    except sqlite3.Error:
        conn = None
    current_offset = _reporting_offset(registry_db)
    result: list[dict[str, Any]] = []
    try:
        for raw in periods:
            item = dict(raw)
            period = str(item.get("period") or "")
            offset = current_offset
            if item.get("day_offset_minutes") is not None:
                try:
                    offset = int(item["day_offset_minutes"])
                except (TypeError, ValueError):
                    pass
            if subscription_cost.valid_period(period):
                start, end = subscription_cost.period_bounds_utc(period, offset)
                item["period_start"] = start
                item["period_end"] = end
            else:
                item["period_start"] = None
                item["period_end"] = None
            item["timezone_offset_minutes"] = offset
            item["timezone_label"] = _offset_label(offset)
            api_cost = None
            if conn is not None and ready and subscription_cost.valid_period(period):
                row = conn.execute(
                    "SELECT id, period, version, change_id, actor, reason, note, created_at,"
                    " day_offset_minutes, period_start, period_end, event_count, priced_events,"
                    " unpriced_events, totals_json, before_run_id, before_json, diff_json"
                    " FROM cost_recompute_runs WHERE period = ? ORDER BY version DESC LIMIT 1",
                    (period,),
                ).fetchone()
                if row is not None:
                    view = _run_view(dict(row))
                    api_cost = {
                        "run_id": view["id"],
                        "latest_version": view["version"],
                        "version": view["version"],
                        "created_at": view["created_at"],
                        "actor": view["actor"],
                        "reason": view["reason"],
                        "event_count": view["event_count"],
                        "priced_events": view["priced_events"],
                        "unpriced_events": view["unpriced_events"],
                        "totals": view["totals"],
                        "diff": view["diff"],
                    }
            item["api_cost"] = api_cost
            result.append(item)
    finally:
        if conn is not None:
            conn.close()
    return result
