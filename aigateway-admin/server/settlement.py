"""V1.1 阶段 4：组织级结算单（M5.6）与用量 / 成本导出（M5.7）。

- 结算单是从已锁定账期的成本重算快照与订阅分摊锁定快照派生的不可变快照，版本按（账期, 组织）递增；
- 导出支持 usage_events / cost_lines / settlement_statement，格式 CSV / Parquet（结算单另支持 PDF），
  每次导出写入 export_runs（SHA-256 与 HMAC-SHA256 签名）并要求一次性再认证凭证；
- Parquet 由 server.parquet 纯 Python 生成，不引入额外运行依赖。
"""

from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import secrets
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from server.core.db import connect_admin as _connect_admin
from server.core.db import table_columns as _table_columns
from server.core.timeutil import utc_now_iso
from server.parquet import write_parquet
from server.pricing.common import PriceDocumentError, PricingNotReady, _note_error
from server.subscriptions import cost as subscription_cost

EXPORT_REAUTH_SCOPE = "export.run"
MAX_EXPORT_ROWS = 10000
MAX_NOTE_CHARS = 256
EXPORT_KINDS = ("usage_events", "cost_lines", "settlement_statement")
EXPORT_FORMATS = {
    "usage_events": ("csv", "parquet"),
    "cost_lines": ("csv", "parquet"),
    "settlement_statement": ("csv", "pdf"),
}
DEFAULT_LIMIT = 50
MAX_LIMIT = 200

STATEMENT_COLUMNS = (
    "id", "period", "org_id", "version", "change_id", "actor", "source_ip", "reason",
    "note", "created_at", "day_offset_minutes", "period_start", "period_end",
    "source_recompute_run_id", "source_recompute_version", "source_allocation_run_id",
    "totals_json", "snapshot_json", "sha256",
)
EXPORT_RUN_COLUMNS = (
    "id", "kind", "format", "period", "org_id", "statement_id", "actor", "source_ip",
    "reason", "rows", "max_rows", "truncated", "byte_size", "sha256", "signature",
    "reauth_used", "params_json", "created_at",
)


class SettlementError(Exception):
    def __init__(self, code: str, status: int = 422, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.status = status
        self.detail = detail or code


def _parse_json(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _admin_settlement_ready(conn: sqlite3.Connection) -> bool:
    for table, columns in (
        ("settlement_statements", ("id", "period", "org_id", "version", "snapshot_json")),
        ("export_runs", ("id", "kind", "format", "sha256", "signature")),
        ("export_signing_keys", ("id", "key")),
    ):
        if not set(columns).issubset(_table_columns(conn, table)):
            return False
    return True


def _require_settlement_ready(conn: sqlite3.Connection | None) -> None:
    if conn is None:
        raise PricingNotReady("管理库没有配置或文件不存在，无法读取结算与导出记录。")
    if not _admin_settlement_ready(conn):
        raise PricingNotReady("管理库还没有结算单或导出留痕表，请确认管理库已升级到 v10。")


def ensure_signing_key(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT key FROM export_signing_keys WHERE id = 1").fetchone()
    if row is not None and row[0]:
        return str(row[0])
    key = secrets.token_hex(32)
    conn.execute(
        "INSERT OR IGNORE INTO export_signing_keys (id, key, created_at) VALUES (1, ?, ?)",
        (key, utc_now_iso()),
    )
    row = conn.execute("SELECT key FROM export_signing_keys WHERE id = 1").fetchone()
    if row is None or not row[0]:
        raise sqlite3.Error("export_signing_key_unavailable")
    return str(row[0])


def sign_bytes(content: bytes, key: str) -> str:
    return hmac.new(key.encode("utf-8"), content, hashlib.sha256).hexdigest()


def _statement_row_view(row: Any, *, include_snapshot: bool = False) -> dict[str, Any]:
    item = dict(row)
    item["version"] = int(item.get("version") or 0)
    item["day_offset_minutes"] = int(item.get("day_offset_minutes") or 0)
    item["source_recompute_version"] = int(item.get("source_recompute_version") or 0)
    item["totals"] = _parse_json(item.pop("totals_json", None), {})
    snapshot_raw = item.pop("snapshot_json", None)
    if include_snapshot:
        item["snapshot"] = _parse_json(snapshot_raw, {})
    return item


def _statement_latest_summary(conn: sqlite3.Connection, period: str, org_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, version, totals_json, created_at, actor, sha256 FROM settlement_statements"
        " WHERE period = ? AND org_id = ? ORDER BY version DESC LIMIT 1",
        (period, org_id),
    ).fetchone()
    if row is None:
        return None
    return {
        "id": row["id"],
        "version": int(row["version"] or 0),
        "totals": _parse_json(row["totals_json"], {}),
        "created_at": row["created_at"],
        "actor": row["actor"],
        "sha256": row["sha256"],
    }


def _public_allocation_line(row: Any) -> dict[str, Any]:
    item = dict(row)
    return {
        "holding_id": item.get("holding_id") or "",
        "provider_id": item.get("provider_id") or "",
        "org_id": item.get("org_id") or "",
        "project_id": item.get("project_id") or "",
        "application_id": item.get("application_id") or "",
        "tool_id": item.get("tool_id") or "",
        "virtual_key_id": item.get("virtual_key_id") or "",
        "model": item.get("model") or "",
        "currency": item.get("currency") or "",
        "weight_value": int(item.get("weight_value") or 0),
        "weight_basis": item.get("weight_basis") or "credits",
        "credits_consumed": item.get("credits_consumed"),
        "tokens_in": int(item.get("tokens_in") or 0),
        "tokens_out": int(item.get("tokens_out") or 0),
        "tokens_total": int(item.get("tokens_total") or 0),
        "event_count": int(item.get("event_count") or 0),
        "amount_micros": int(item.get("amount_micros") or 0),
        "reference_unit_price_micros": item.get("reference_unit_price_micros"),
        "unallocated": bool(item.get("unallocated")),
        "unallocated_reason": item.get("unallocated_reason"),
        "bill_id": item.get("bill_id") or "",
    }


def _unpriced_note(events: int, tokens: int, total_tokens: int, by_reason: dict[str, int]) -> str:
    if events <= 0:
        return "本组织账期内没有未计价调用（未计价占比 0%）。"
    ratio = (tokens / total_tokens) if total_tokens > 0 else None
    ratio_text = ("%.2f%%" % (ratio * 100.0)) if ratio is not None else "—"
    labels = {
        "missing_price": "缺少价格",
        "missing_tokens": "缺少令牌数",
        "invalid_time": "事件时间无效",
    }
    reasons = "；".join(f"{labels.get(key, key)} {count} 次" for key, count in sorted(by_reason.items()) if count > 0)
    return f"未计价 {events} 次、{tokens} tokens，占本组织账期令牌 {ratio_text}；原因：{reasons or '未注明'}。未计价不记 0，合计金额仅含已计价调用。"


def _adjustment_matches(target: Any, org_id: str, projects: set[str], models: set[str]) -> tuple[bool, bool]:
    """返回（是否纳入该组织结算单, 是否属于无法归属组织的调整单）。"""
    if not isinstance(target, dict) or not target:
        return True, False
    if target.get("virtual_key_id"):
        return False, True
    checked = False
    if target.get("org_id"):
        checked = True
        if str(target.get("org_id")) != org_id:
            return False, False
    if target.get("project_id"):
        checked = True
        if str(target.get("project_id")) not in projects:
            return False, False
    if target.get("model"):
        checked = True
        if str(target.get("model")) not in models:
            return False, False
    return (True if checked else True), False


def compute_statement(conn: sqlite3.Connection, period: str, org_id: str) -> dict[str, Any]:
    """从冻结快照计算组织结算单（不写库），返回 snapshot 与合计。"""
    if not subscription_cost.valid_period(period):
        raise SettlementError("invalid_period", 422, "period 必须是 YYYY-MM")
    org = str(org_id or "").strip()
    if not org or len(org) > 128 or any(ord(ch) < 32 for ch in org):
        raise SettlementError("invalid_org_id", 422, "org_id 必填且不能包含控制字符")
    period_row = conn.execute(
        "SELECT period, day_offset_minutes, status, locked_at FROM billing_periods WHERE period = ?",
        (period,),
    ).fetchone()
    if period_row is None or str(period_row["status"] or "") != "locked":
        raise SettlementError("period_not_locked", 422, f"账期 {period} 未锁定，锁定后才能生成结算单。")
    recompute_row = conn.execute(
        "SELECT id, version, day_offset_minutes, period_start, period_end, totals_json, lines_json"
        " FROM cost_recompute_runs WHERE period = ? ORDER BY version DESC LIMIT 1",
        (period,),
    ).fetchone()
    if recompute_row is None:
        raise SettlementError("recompute_run_missing", 422, f"账期 {period} 还没有成本重算快照，请先重算成本。")
    allocation_row = conn.execute(
        "SELECT id, summary_json FROM cost_allocation_runs WHERE period = ? AND status = 'locked'"
        " ORDER BY id DESC LIMIT 1",
        (period,),
    ).fetchone()
    if allocation_row is None:
        raise SettlementError("allocation_run_missing", 422, f"账期 {period} 缺少锁定的订阅分摊快照，请先锁定账期。")
    offset = int(recompute_row["day_offset_minutes"] or (period_row["day_offset_minutes"] if period_row else 0) or 0)
    start = recompute_row["period_start"]
    end = recompute_row["period_end"]
    if not start or not end:
        start, end = subscription_cost.period_bounds_utc(period, offset)

    raw_lines = _parse_json(recompute_row["lines_json"], [])
    if not isinstance(raw_lines, list):
        raw_lines = []
    api_lines: list[dict[str, Any]] = []
    api_by_currency: dict[str, dict[str, int]] = {}
    unpriced_events = unpriced_tokens = total_events = total_tokens = 0
    reason_counts: dict[str, int] = {}
    for raw in raw_lines:
        if not isinstance(raw, dict) or str(raw.get("org_id") or "") != org:
            continue
        line = dict(raw)
        line["org_id"] = org
        priced = bool(line.get("priced"))
        tokens_in = int(line.get("tokens_in") or 0)
        tokens_out = int(line.get("tokens_out") or 0)
        cached = int(line.get("cached_tokens") or 0)
        calls = int(line.get("calls") or 0)
        cost_micros = int(line.get("cost_micros") or 0) if priced else 0
        unpriced_calls = int(line.get("unpriced_calls") or 0)
        unpriced_line_tokens = int(line.get("unpriced_tokens") or 0)
        reasons = line.get("reasons") if isinstance(line.get("reasons"), list) else []
        line.update({
            "priced": priced,
            "calls": calls,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "cached_tokens": cached,
            "cost_micros": cost_micros,
            "unpriced_calls": unpriced_calls,
            "unpriced_tokens": unpriced_line_tokens,
            "reasons": sorted(str(item) for item in reasons),
        })
        total_tokens_line = tokens_in + tokens_out
        line["implied_unit_price_micros"] = (
            int(round(cost_micros * 1_000_000 / total_tokens_line))
            if priced and total_tokens_line > 0 else None
        )
        api_lines.append(line)
        total_events += calls
        total_tokens += total_tokens_line
        if unpriced_calls > 0:
            unpriced_events += unpriced_calls
            unpriced_tokens += unpriced_line_tokens
            primary = line["reasons"][0] if line["reasons"] else "unknown"
            reason_counts[primary] = reason_counts.get(primary, 0) + unpriced_calls
        if priced:
            currency = str(line.get("currency") or "USD")
            bucket = api_by_currency.setdefault(
                currency,
                {"amount_micros": 0, "calls": 0, "tokens_in": 0, "tokens_out": 0, "cached_tokens": 0},
            )
            bucket["amount_micros"] += cost_micros
            bucket["calls"] += calls
            bucket["tokens_in"] += tokens_in
            bucket["tokens_out"] += tokens_out
            bucket["cached_tokens"] += cached
    unpriced_ratio = round(unpriced_tokens / total_tokens, 6) if total_tokens > 0 else None
    unpriced = {
        "events": unpriced_events,
        "tokens": unpriced_tokens,
        "total_events": total_events,
        "total_tokens": total_tokens,
        "ratio": unpriced_ratio,
        "by_reason": {key: reason_counts[key] for key in sorted(reason_counts) if reason_counts[key] > 0},
    }
    unpriced["note"] = _unpriced_note(unpriced_events, unpriced_tokens, total_tokens, unpriced["by_reason"])

    alloc_id = str(allocation_row["id"])
    alloc_rows = conn.execute(
        "SELECT bill_id, holding_id, provider_id, currency, org_id, project_id, application_id, tool_id,"
        " virtual_key_id, model, weight_value, weight_basis, credits_consumed, tokens_in, tokens_out,"
        " tokens_total, event_count, amount_micros, reference_unit_price_micros, unallocated,"
        " unallocated_reason FROM cost_allocation_lines WHERE run_id = ? ORDER BY id ASC",
        (allocation_row["id"],),
    ).fetchall()
    all_alloc_lines = [_public_allocation_line(row) for row in alloc_rows]
    sub_lines = [line for line in all_alloc_lines if not line["unallocated"] and line["org_id"] == org]
    unallocated_lines = [line for line in all_alloc_lines if line["unallocated"]]
    sub_by_currency: dict[str, int] = {}
    for line in sub_lines:
        currency = line["currency"] or "CNY"
        sub_by_currency[currency] = sub_by_currency.get(currency, 0) + int(line["amount_micros"])

    holding_ids = {line["holding_id"] for line in sub_lines if line["holding_id"]}
    bill_rows = conn.execute(
        "SELECT id, holding_id, provider_id, currency, amount_micros, source, invoice_ref, note,"
        " created_at FROM subscription_cost_bills WHERE period = ? ORDER BY id ASC",
        (period,),
    ).fetchall() if _table_columns(conn, "subscription_cost_bills") else []
    bills: list[dict[str, Any]] = []
    explicit_ids: set[str] = set()
    for row in bill_rows:
        item = dict(row)
        if holding_ids and item.get("holding_id") not in holding_ids:
            continue
        if not holding_ids:
            continue
        explicit_ids.add(str(item["id"]))
        bills.append({
            "id": item.get("id"),
            "holding_id": item.get("holding_id"),
            "provider_id": item.get("provider_id"),
            "currency": item.get("currency") or "CNY",
            "amount_micros": int(item.get("amount_micros") or 0),
            "source": item.get("source") or "manual",
            "invoice_ref": item.get("invoice_ref") or "",
            "note": item.get("note") or "",
            "confirmed": True,
            "created_at": item.get("created_at"),
        })
    # 自动摊销账单（未手工录入）从锁定分摊行的 bill_id 反推，不按 0 冒充
    derived_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    for line in all_alloc_lines:
        bill_id = str(line.get("bill_id") or "")
        if not bill_id or bill_id in explicit_ids:
            continue
        if holding_ids and line["holding_id"] not in holding_ids:
            continue
        if not holding_ids:
            continue
        key = (bill_id, line["holding_id"], line["currency"] or "CNY")
        bucket = derived_map.setdefault(
            key,
            {
                "id": bill_id, "holding_id": line["holding_id"], "provider_id": line["provider_id"],
                "currency": line["currency"] or "CNY", "amount_micros": 0, "source": "derived",
                "invoice_ref": "", "note": "由订阅模板金额与服务期自动推导", "confirmed": False, "created_at": None,
            },
        )
        bucket["amount_micros"] += int(line["amount_micros"])
    bills.extend(derived_map.values())
    bills.sort(key=lambda item: (str(item.get("id") or ""), str(item.get("holding_id") or "")))

    unrated = {"events": 0, "tokens": 0, "total_events": 0, "total_tokens": 0, "ratio": None, "by_reason": {}}
    if _table_columns(conn, "subscription_usage_daily"):
        usage_rows = conn.execute(
            "SELECT event_count, tokens_in, tokens_out, rating_status, unrated_reason"
            " FROM subscription_usage_daily WHERE period_day LIKE ? AND org_id = ?",
            (period + "-%", org),
        ).fetchall()
        rated_events = rated_tokens = un_events = un_tokens = 0
        un_reasons: dict[str, int] = {}
        for row in usage_rows:
            events = int(row["event_count"] or 0)
            tokens = int(row["tokens_in"] or 0) + int(row["tokens_out"] or 0)
            if str(row["rating_status"] or "") == "rated":
                rated_events += events
                rated_tokens += tokens
            else:
                un_events += events
                un_tokens += tokens
                reason = str(row["unrated_reason"] or "unrated")
                un_reasons[reason] = un_reasons.get(reason, 0) + events
        total_u_events = rated_events + un_events
        unrated = {
            "events": un_events,
            "tokens": un_tokens,
            "total_events": total_u_events,
            "total_tokens": rated_tokens + un_tokens,
            "ratio": round(un_events / total_u_events, 6) if total_u_events > 0 else None,
            "by_reason": {key: un_reasons[key] for key in sorted(un_reasons) if un_reasons[key] > 0},
        }

    org_projects = {
        str(line.get("project_id") or "")
        for line in list(api_lines) + list(sub_lines)
        if line.get("project_id")
    }
    org_models = {
        str(line.get("model") or "")
        for line in list(api_lines) + list(sub_lines)
        if line.get("model")
    }
    adjustments: list[dict[str, Any]] = []
    unmatched_adjustments = 0
    for row in conn.execute(
        "SELECT id, period, target_json, amount_micros, currency, reason, created_at, created_by"
        " FROM cost_adjustments WHERE period = ? ORDER BY created_at ASC, id ASC",
        (period,),
    ).fetchall():
        target = _parse_json(row["target_json"], {})
        matched, unmatched = _adjustment_matches(target, org, org_projects, org_models)
        if unmatched:
            unmatched_adjustments += 1
        if not matched:
            continue
        item = dict(row)
        item["target"] = target if isinstance(target, dict) else {}
        item["amount_micros"] = int(item.get("amount_micros") or 0)
        item["currency"] = item.get("currency") or "CNY"
        adjustments.append(item)

    adj_by_currency: dict[str, int] = {}
    for adj in adjustments:
        currency = adj["currency"]
        adj_by_currency[currency] = adj_by_currency.get(currency, 0) + int(adj["amount_micros"])

    currencies = sorted(set(api_by_currency) | set(sub_by_currency) | set(adj_by_currency))
    totals_by_currency: dict[str, dict[str, int]] = {}
    for currency in currencies:
        api_amount = int(api_by_currency.get(currency, {}).get("amount_micros", 0))
        sub_amount = int(sub_by_currency.get(currency, 0))
        adj_amount = int(adj_by_currency.get(currency, 0))
        totals_by_currency[currency] = {
            "api_amount_micros": api_amount,
            "subscription_amount_micros": sub_amount,
            "adjustment_amount_micros": adj_amount,
            "total_micros": api_amount + sub_amount + adj_amount,
        }

    snapshot: dict[str, Any] = {
        "period": period,
        "org_id": org,
        "day_offset_minutes": offset,
        "period_start": start,
        "period_end": end,
        "source_recompute_run_id": recompute_row["id"],
        "source_recompute_version": int(recompute_row["version"] or 0),
        "source_allocation_run_id": alloc_id,
        "api": {
            "lines": api_lines,
            "currency_totals": api_by_currency,
            "unpriced": unpriced,
            "unpriced_note": unpriced["note"],
        },
        "subscription": {
            "lines": sub_lines,
            "unallocated_lines": unallocated_lines,
            "bills": bills,
            "no_bills": len(bills) == 0,
            "currency_totals": sub_by_currency,
            "unrated": unrated,
        },
        "adjustments": adjustments,
        "unmatched_adjustments": unmatched_adjustments,
        "totals": {"by_currency": totals_by_currency},
    }
    return {"snapshot": snapshot, "totals": snapshot["totals"]}


def _shape_settlement_op(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise PriceDocumentError("变更操作必须是对象")
    if raw.get("op") != "settlement.generate":
        raise PriceDocumentError(f"未知操作：{raw.get('op')}")
    allowed = {"op", "period", "org_id", "note"}
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise PriceDocumentError("settlement.generate 有未知字段：" + "、".join(unknown))
    period = str(raw.get("period") or "").strip()
    org_id = str(raw.get("org_id") or "").strip()
    note_raw = raw.get("note")
    if note_raw is not None and not isinstance(note_raw, str):
        raise PriceDocumentError("备注必须是文本")
    return {"op": "settlement.generate", "period": period, "org_id": org_id, "note": (note_raw or "").strip(), "raw_note": note_raw}


def eval_settlement_generate(raw: Any, state: Any) -> None:
    draft = _shape_settlement_op(raw)
    period = draft["period"]
    org_id = draft["org_id"]
    target_key = ("settlement.generate", period + ":" + org_id)
    if target_key in state.seen_targets:
        state.errors.append(f"同一份文档里同一账期同一组织只能生成一次结算单：{period} / {org_id}")
        state.changes.append({"op": "settlement.generate", "id": org_id, "before": None, "after": None})
        return
    state.seen_targets.add(target_key)
    errors: list[str] = []
    if not subscription_cost.valid_period(period):
        errors.append("账期（period）必须是 YYYY-MM")
    if not org_id:
        errors.append("组织（org_id）必填")
    note_error = _note_error(draft.get("raw_note"))
    if note_error:
        errors.append(note_error)
    result: dict[str, Any] | None = None
    before = None
    if not errors:
        try:
            if not _admin_settlement_ready(state.conn):
                errors.append("管理库缺少结算单表（settlement_statements），请确认管理库已升级到 v10。")
            else:
                before = _statement_latest_summary(state.conn, period, org_id)
                result = compute_statement(state.conn, period, org_id)
        except SettlementError as exc:
            errors.append(exc.detail)
        except sqlite3.Error:
            errors.append("管理库读不了，无法生成结算单。")
    after = None
    next_version = 0
    if result is not None and not errors:
        max_row = state.conn.execute(
            "SELECT COALESCE(MAX(version), 0) FROM settlement_statements WHERE period = ? AND org_id = ?",
            (period, org_id),
        ).fetchone()
        next_version = int(max_row[0] or 0) + 1
        snapshot = result["snapshot"]
        after = {
            "period": period,
            "org_id": org_id,
            "version": next_version,
            "totals": snapshot["totals"],
            "api_lines": len(snapshot["api"]["lines"]),
            "unpriced_ratio": snapshot["api"]["unpriced"]["ratio"],
            "subscription_lines": len(snapshot["subscription"]["lines"]),
            "adjustments": len(snapshot["adjustments"]),
            "note": draft.get("note") or "",
        }
    state.errors.extend(errors)
    state.changes.append({"op": "settlement.generate", "id": org_id, "before": before, "after": after})
    if not errors and result is not None and after is not None:
        state.ready.append((
            "settlement.generate",
            draft,
            {"snapshot": result["snapshot"], "version": next_version, "totals": result["totals"]},
        ))


def apply_settlement_generate(
    conn: sqlite3.Connection,
    draft: dict[str, Any],
    decision: dict[str, Any],
    inserted_at: str,
    change_id: str,
    doc: dict[str, Any],
) -> None:
    snapshot = dict(decision["snapshot"])
    snapshot["created_at"] = inserted_at
    snapshot["version"] = int(decision["version"])
    snapshot["id"] = "st_" + str(change_id)
    snapshot_json = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    sha = hashlib.sha256(snapshot_json.encode("utf-8")).hexdigest()
    totals_json = json.dumps(decision["totals"], ensure_ascii=False, sort_keys=True)
    conn.execute(
        "INSERT INTO settlement_statements (id, period, org_id, version, change_id, actor, source_ip,"
        " reason, note, created_at, day_offset_minutes, period_start, period_end,"
        " source_recompute_run_id, source_recompute_version, source_allocation_run_id,"
        " totals_json, snapshot_json, sha256) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            snapshot["id"], snapshot["period"], snapshot["org_id"], snapshot["version"],
            change_id, str(doc.get("actor") or "admin"), str(doc.get("source_ip") or ""),
            str(doc.get("reason") or ""), str(draft.get("note") or ""), inserted_at,
            snapshot["day_offset_minutes"], snapshot["period_start"], snapshot["period_end"],
            snapshot["source_recompute_run_id"], snapshot["source_recompute_version"],
            snapshot["source_allocation_run_id"], totals_json, snapshot_json, sha,
        ),
    )


def _scope_allowed_orgs(scope: dict[str, Any] | None) -> list[str] | None:
    """None 表示不受限；[] 表示无任何组织权限。"""
    if scope is None or scope.get("unrestricted"):
        return None
    org_ids = list(scope.get("org_ids") or [])
    if not org_ids and scope.get("org_id"):
        org_ids = [str(scope["org_id"])]
    if scope.get("invalid") or not org_ids:
        return []
    return org_ids


def _scope_is_project_limited(scope: dict[str, Any] | None) -> bool:
    return bool(scope and not scope.get("unrestricted") and scope.get("projects") is not None)


def list_statements(
    admin_db: str | None,
    registry_db: str | None,
    period: str | None = None,
    org_id: str | None = None,
    *,
    limit: int = DEFAULT_LIMIT,
    allowed_orgs: list[str] | None = None,
) -> dict[str, Any]:
    if period and not subscription_cost.valid_period(period):
        raise ValueError("invalid_period")
    conn = _connect_admin(admin_db, readonly=True)
    try:
        _require_settlement_ready(conn)
        where: list[str] = ["1=1"]
        args: list[Any] = []
        if period:
            where.append("period = ?")
            args.append(period)
        if org_id:
            where.append("org_id = ?")
            args.append(org_id)
        if allowed_orgs is not None:
            if not allowed_orgs:
                where.append("1 = 0")
            else:
                where.append("org_id IN (" + ",".join("?" for _ in allowed_orgs) + ")")
                args.extend(allowed_orgs)
        rows = conn.execute(
            "SELECT id, period, org_id, version, change_id, actor, source_ip, reason, note, created_at,"
            " day_offset_minutes, period_start, period_end, source_recompute_run_id,"
            " source_recompute_version, source_allocation_run_id, totals_json, snapshot_json, sha256"
            " FROM settlement_statements WHERE " + " AND ".join(where) +
            " ORDER BY period DESC, org_id ASC, version DESC LIMIT ?",
            (*args, max(1, min(int(limit), MAX_LIMIT))),
        ).fetchall()
    finally:
        if conn is not None:
            conn.close()
    return {
        "sampled_at": utc_now_iso(),
        "period": period,
        "org_id": org_id,
        "statements": [_statement_row_view(row) for row in rows],
    }


def get_statement(admin_db: str | None, statement_id: str) -> dict[str, Any] | None:
    conn = _connect_admin(admin_db, readonly=True)
    try:
        _require_settlement_ready(conn)
        row = conn.execute(
            "SELECT id, period, org_id, version, change_id, actor, source_ip, reason, note, created_at,"
            " day_offset_minutes, period_start, period_end, source_recompute_run_id,"
            " source_recompute_version, source_allocation_run_id, totals_json, snapshot_json, sha256"
            " FROM settlement_statements WHERE id = ?",
            (statement_id,),
        ).fetchone()
    finally:
        if conn is not None:
            conn.close()
    return _statement_row_view(row, include_snapshot=True) if row is not None else None


def normalize_export_request(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise ValueError("导出请求必须是对象")
    kind = str(body.get("kind") or "").strip()
    fmt = str(body.get("format") or "").strip().lower()
    if kind not in EXPORT_KINDS:
        raise ValueError("kind 只能是 usage_events / cost_lines / settlement_statement")
    if fmt not in EXPORT_FORMATS[kind]:
        raise ValueError(f"{kind} 的 format 只能是 " + " / ".join(EXPORT_FORMATS[kind]))
    reason = body.get("reason")
    if reason is None:
        reason = ""
    if not isinstance(reason, str):
        raise ValueError("reason 必须是文本")
    reason = reason.strip()
    if len(reason) > MAX_NOTE_CHARS:
        raise ValueError(f"reason 最长 {MAX_NOTE_CHARS} 字")
    period = str(body.get("period") or "").strip()
    org_id = str(body.get("org_id") or "").strip()
    statement_id = str(body.get("statement_id") or "").strip()
    if kind == "settlement_statement":
        if not statement_id:
            raise ValueError("下载结算单需要 statement_id")
        if len(statement_id) > 128:
            raise ValueError("statement_id 过长")
        period = ""
        org_id = ""
    else:
        if not subscription_cost.valid_period(period):
            raise ValueError("period 必须是 YYYY-MM")
        if org_id and (len(org_id) > 128 or any(ord(ch) < 32 for ch in org_id)):
            raise ValueError("org_id 非法")
        statement_id = ""
    return {
        "kind": kind,
        "format": fmt,
        "period": period,
        "org_id": org_id,
        "statement_id": statement_id,
        "reason": reason,
    }


def export_context(body: Any) -> str:
    normalized = normalize_export_request(body)
    canonical = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _table_column_defaults(cols: set[str], wanted: list[tuple[str, str]], alias: str = "") -> str:
    parts = []
    prefix = (alias + ".") if alias else ""
    for name, default in wanted:
        if name in cols:
            parts.append(f"{prefix}{name} AS {name}")
        else:
            parts.append(f"{default} AS {name}")
    return ", ".join(parts)


def _usage_events_rows(
    usage_db: str | None,
    period: str,
    offset: int,
    *,
    org_filter: str | None,
    scope: dict[str, Any] | None,
    max_rows: int,
) -> tuple[list[dict[str, Any]], bool]:
    if not usage_db or not Path(usage_db).exists():
        raise SettlementError("usage_db_unavailable", 503, "用量库没有配置或文件不存在，无法导出用量事件。")
    start, end = subscription_cost.period_bounds_utc(period, offset)
    where = ["ts >= ?", "ts < ?"]
    args: list[Any] = [start, end]
    allowed_orgs = _scope_allowed_orgs(scope)
    if allowed_orgs is not None:
        if not allowed_orgs:
            where.append("1 = 0")
        else:
            where.append("org_id IN (" + ",".join("?" for _ in allowed_orgs) + ")")
            args.extend(allowed_orgs)
    if org_filter:
        where.append("org_id = ?")
        args.append(org_filter)
    if _scope_is_project_limited(scope):
        projects = list((scope or {}).get("projects") or [])
        if projects:
            where.append("project_id IN (" + ",".join("?" for _ in projects) + ")")
            args.extend(projects)
        else:
            where.append("1 = 0")
    conn = sqlite3.connect(f"file:{usage_db}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        cols = _table_columns(conn, "usage_events")
        if not cols or "ts" not in cols or "request_id" not in cols:
            raise SettlementError("usage_events_not_ready", 503, "用量库没有 usage_events 明细表，无法导出。")
        selected = _table_column_defaults(
            cols,
            [
                ("request_id", "''"), ("ts", "''"), ("org_id", "''"), ("project_id", "''"),
                ("provider", "''"), ("model", "''"), ("endpoint_id", "''"), ("status_code", "NULL"),
                ("tokens_in", "NULL"), ("tokens_out", "NULL"), ("cached_tokens", "NULL"),
                ("usage_state", "NULL"),
            ],
        )
        rows = conn.execute(
            "SELECT " + selected + " FROM usage_events WHERE " + " AND ".join(where) +
            " ORDER BY ts ASC, request_id ASC LIMIT ?",
            (*args, max_rows + 1),
        ).fetchall()
    finally:
        conn.close()
    truncated = len(rows) > max_rows
    return [dict(row) for row in rows[:max_rows]], truncated


def _export_rows_usage(rows: list[dict[str, Any]]) -> tuple[list[tuple[str, str, list[Any]]], list[str]]:
    headers = [
        "request_id", "ts", "org_id", "project_id", "provider", "model", "endpoint_id",
        "status_code", "tokens_in", "tokens_out", "cached_tokens", "usage_state",
    ]
    columns: list[tuple[str, str, list[Any]]] = []
    for name in headers:
        if name in ("status_code", "tokens_in", "tokens_out", "cached_tokens"):
            columns.append((name, "int64", [int(row.get(name) or 0) for row in rows]))
        else:
            columns.append((name, "string", ["" if row.get(name) is None else str(row.get(name)) for row in rows]))
    return columns, headers


def _latest_recompute_lines(conn: sqlite3.Connection, period: str) -> list[dict[str, Any]]:
    row = conn.execute(
        "SELECT lines_json FROM cost_recompute_runs WHERE period = ? ORDER BY version DESC LIMIT 1",
        (period,),
    ).fetchone()
    if row is None:
        raise SettlementError("recompute_run_missing", 409, f"账期 {period} 还没有成本重算快照，请先重算成本。")
    lines = _parse_json(row["lines_json"], [])
    return [dict(item) for item in lines if isinstance(item, dict)] if isinstance(lines, list) else []


def _export_rows_cost(lines: list[dict[str, Any]]) -> tuple[list[tuple[str, str, list[Any]]], list[str]]:
    headers = [
        "org_id", "project_id", "model", "endpoint_id", "provider_id", "currency", "priced",
        "calls", "tokens_in", "tokens_out", "cached_tokens", "cost_micros",
        "unpriced_calls", "unpriced_tokens", "reasons",
    ]
    columns: list[tuple[str, str, list[Any]]] = []
    for name in headers:
        if name == "priced":
            columns.append((name, "bool", [bool(line.get("priced")) for line in lines]))
        elif name in ("calls", "tokens_in", "tokens_out", "cached_tokens", "cost_micros", "unpriced_calls", "unpriced_tokens"):
            columns.append((name, "int64", [int(line.get(name) or 0) for line in lines]))
        elif name == "reasons":
            columns.append((name, "string", [
                "|".join(str(item) for item in (line.get("reasons") or [])) for line in lines
            ]))
        else:
            columns.append((name, "string", ["" if line.get(name) is None else str(line.get(name)) for line in lines]))
    return columns, headers


def _columns_to_csv(columns: list[tuple[str, str, list[Any]]], headers: list[str]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(headers)
    count = len(columns[0][2]) if columns else 0
    for index in range(count):
        row = []
        for _name, kind, values in columns:
            value = values[index]
            if kind == "bool":
                row.append("true" if value else "false")
            elif value is None:
                row.append("")
            else:
                row.append(str(value))
        writer.writerow(row)
    return buffer.getvalue().encode("utf-8")


def _statement_csv(st: dict[str, Any]) -> bytes:
    snapshot = st.get("snapshot") or {}
    api = snapshot.get("api") or {}
    sub = snapshot.get("subscription") or {}
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(["section", "key", "value"])
    writer.writerow(["summary", "statement_id", st.get("id") or ""])
    writer.writerow(["summary", "organization", st.get("org_id") or ""])
    writer.writerow(["summary", "period", st.get("period") or ""])
    writer.writerow(["summary", "version", st.get("version") or 0])
    writer.writerow(["summary", "generated_at", st.get("created_at") or ""])
    writer.writerow(["summary", "period_start", st.get("period_start") or ""])
    writer.writerow(["summary", "period_end", st.get("period_end") or ""])
    writer.writerow(["summary", "unpriced_note", api.get("unpriced_note") or ""])
    writer.writerow([])
    writer.writerow(["api_lines"])
    writer.writerow([
        "org_id", "project_id", "model", "endpoint_id", "provider_id", "currency", "priced",
        "calls", "tokens_in", "tokens_out", "cached_tokens", "cost_micros",
        "implied_unit_price_micros", "unpriced_calls", "unpriced_tokens", "reasons",
    ])
    for line in api.get("lines") or []:
        writer.writerow([
            line.get("org_id") or "", line.get("project_id") or "", line.get("model") or "",
            line.get("endpoint_id") or "", line.get("provider_id") or "", line.get("currency") or "",
            "true" if line.get("priced") else "false", line.get("calls") or 0,
            line.get("tokens_in") or 0, line.get("tokens_out") or 0, line.get("cached_tokens") or 0,
            line.get("cost_micros") or 0,
            "" if line.get("implied_unit_price_micros") is None else line.get("implied_unit_price_micros"),
            line.get("unpriced_calls") or 0, line.get("unpriced_tokens") or 0,
            "|".join(line.get("reasons") or []),
        ])
    writer.writerow([])
    writer.writerow(["subscription_lines"])
    writer.writerow([
        "holding_id", "provider_id", "org_id", "project_id", "model", "currency", "event_count",
        "tokens_total", "weight_value", "weight_basis", "amount_micros",
        "reference_unit_price_micros", "unallocated", "unallocated_reason",
    ])
    for line in list(sub.get("lines") or []) + list(sub.get("unallocated_lines") or []):
        writer.writerow([
            line.get("holding_id") or "", line.get("provider_id") or "", line.get("org_id") or "",
            line.get("project_id") or "", line.get("model") or "", line.get("currency") or "",
            line.get("event_count") or 0, line.get("tokens_total") or 0, line.get("weight_value") or 0,
            line.get("weight_basis") or "", line.get("amount_micros") or 0,
            "" if line.get("reference_unit_price_micros") is None else line.get("reference_unit_price_micros"),
            "true" if line.get("unallocated") else "false", line.get("unallocated_reason") or "",
        ])
    writer.writerow([])
    writer.writerow(["subscription_bills"])
    writer.writerow(["id", "holding_id", "provider_id", "currency", "amount_micros", "source", "invoice_ref", "note"])
    for bill in sub.get("bills") or []:
        writer.writerow([
            bill.get("id") or "", bill.get("holding_id") or "", bill.get("provider_id") or "",
            bill.get("currency") or "", bill.get("amount_micros") or 0, bill.get("source") or "",
            bill.get("invoice_ref") or "", bill.get("note") or "",
        ])
    writer.writerow([])
    writer.writerow(["adjustments"])
    writer.writerow(["id", "target", "amount_micros", "currency", "reason", "created_at"])
    for adj in snapshot.get("adjustments") or []:
        writer.writerow([
            adj.get("id") or "", json.dumps(adj.get("target") or {}, ensure_ascii=False, sort_keys=True),
            adj.get("amount_micros") or 0, adj.get("currency") or "", adj.get("reason") or "",
            adj.get("created_at") or "",
        ])
    writer.writerow([])
    writer.writerow(["totals"])
    writer.writerow(["currency", "api_amount_micros", "subscription_amount_micros", "adjustment_amount_micros", "total_micros"])
    for currency, totals in sorted(((snapshot.get("totals") or {}).get("by_currency") or {}).items()):
        writer.writerow([
            currency, totals.get("api_amount_micros") or 0, totals.get("subscription_amount_micros") or 0,
            totals.get("adjustment_amount_micros") or 0, totals.get("total_micros") or 0,
        ])
    return buffer.getvalue().encode("utf-8")


def _pdf_escape(text: str) -> str:
    safe = "".join(ch if 32 <= ord(ch) < 127 else "?" for ch in text)
    return safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _statement_pdf(st: dict[str, Any]) -> bytes:
    snapshot = st.get("snapshot") or {}
    api = snapshot.get("api") or {}
    sub = snapshot.get("subscription") or {}
    lines: list[str] = [
        "AiGateway Settlement Statement",
        "Statement: " + str(st.get("id") or ""),
        "Organization: " + str(st.get("org_id") or ""),
        "Period: " + str(st.get("period") or "") + "  Version: v" + str(st.get("version") or 0),
        "Generated: " + str(st.get("created_at") or ""),
        "Period UTC: " + str(st.get("period_start") or "") + " -> " + str(st.get("period_end") or ""),
        "Unpriced: " + str(api.get("unpriced_note") or ""),
        "",
        "API usage lines:",
    ]
    for line in (api.get("lines") or [])[:60]:
        lines.append(
            "  %s/%s/%s %s %s calls=%s tokens=%s cost_micros=%s unpriced=%s" % (
                line.get("org_id") or "", line.get("project_id") or "", line.get("model") or "",
                line.get("endpoint_id") or "", line.get("currency") or "",
                line.get("calls") or 0, (int(line.get("tokens_in") or 0) + int(line.get("tokens_out") or 0)),
                line.get("cost_micros") or 0, line.get("unpriced_calls") or 0,
            )
        )
    lines.append("")
    lines.append("Subscription lines:")
    for line in (sub.get("lines") or [])[:60]:
        lines.append(
            "  holding=%s model=%s currency=%s tokens=%s amount_micros=%s ref_unit_price_micros=%s" % (
                line.get("holding_id") or "", line.get("model") or "", line.get("currency") or "",
                line.get("tokens_total") or 0, line.get("amount_micros") or 0,
                line.get("reference_unit_price_micros"),
            )
        )
    lines.append("")
    lines.append("Adjustments:")
    for adj in snapshot.get("adjustments") or []:
        lines.append(
            "  %s currency=%s amount_micros=%s reason=%s" % (
                adj.get("id") or "", adj.get("currency") or "", adj.get("amount_micros") or 0,
                adj.get("reason") or "",
            )
        )
    lines.append("")
    lines.append("Totals by currency:")
    for currency, totals in sorted(((snapshot.get("totals") or {}).get("by_currency") or {}).items()):
        lines.append(
            "  %s api=%s subscription=%s adjustment=%s total=%s" % (
                currency, totals.get("api_amount_micros") or 0,
                totals.get("subscription_amount_micros") or 0,
                totals.get("adjustment_amount_micros") or 0, totals.get("total_micros") or 0,
            )
        )
    content_lines = ["BT", "/F1 9 Tf"]
    y = 800
    for line in lines[:55]:
        content_lines.append(f"1 0 0 1 36 {y} Tm ({_pdf_escape(line[:110])}) Tj")
        y -= 14
        if y < 40:
            break
    content_lines.append("ET")
    content = "\n".join(content_lines).encode("latin-1", "replace")
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out.extend(f"{index} 0 obj\n".encode())
        out.extend(obj)
        out.extend(b"\nendobj\n")
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode())
    out.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        out.extend(f"{offset:010d} 00000 n \n".encode())
    out.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode())
    return bytes(out)


def _export_run_view(row: Any) -> dict[str, Any]:
    item = dict(row)
    item["rows"] = int(item.get("rows") or 0)
    item["max_rows"] = int(item.get("max_rows") or 0)
    item["truncated"] = bool(item.get("truncated"))
    item["reauth_used"] = bool(item.get("reauth_used"))
    item["byte_size"] = int(item.get("byte_size") or 0)
    item["params"] = _parse_json(item.pop("params_json", None), {})
    return item


def list_export_runs(
    admin_db: str | None,
    *,
    limit: int = DEFAULT_LIMIT,
    allowed_orgs: list[str] | None = None,
) -> dict[str, Any]:
    conn = _connect_admin(admin_db, readonly=True)
    try:
        _require_settlement_ready(conn)
        where = ["1=1"]
        args: list[Any] = []
        if allowed_orgs is not None:
            if not allowed_orgs:
                where.append("1 = 0")
            else:
                where.append("org_id IN (" + ",".join("?" for _ in allowed_orgs) + ")")
                args.extend(allowed_orgs)
        rows = conn.execute(
            "SELECT id, kind, format, period, org_id, statement_id, actor, source_ip, reason, rows,"
            " max_rows, truncated, byte_size, sha256, signature, reauth_used, params_json, created_at"
            " FROM export_runs WHERE " + " AND ".join(where) +
            " ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (*args, max(1, min(int(limit), MAX_LIMIT))),
        ).fetchall()
    finally:
        if conn is not None:
            conn.close()
    return {"sampled_at": utc_now_iso(), "runs": [_export_run_view(row) for row in rows]}


def _period_offset(registry_db: str | None, conn: sqlite3.Connection, period: str) -> int:
    from server.usage import summary as usage_summary

    offset = usage_summary.reporting_offset_minutes(registry_db)
    try:
        row = conn.execute(
            "SELECT day_offset_minutes FROM billing_periods WHERE period = ?", (period,)
        ).fetchone()
        if row is not None and row[0] is not None:
            offset = int(row[0])
    except sqlite3.Error:
        pass
    return offset


def export_file(
    admin_db: str | None,
    usage_db: str | None,
    registry_db: str | None,
    request: dict[str, Any],
    *,
    actor: str,
    source_ip: str,
    scope: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """生成导出文件并写入 export_runs（需在权限与再认证通过后调用）。"""
    normalized = normalize_export_request(request)
    kind = normalized["kind"]
    fmt = normalized["format"]
    period = normalized["period"]
    org_filter = normalized["org_id"] or None
    statement_id = normalized["statement_id"] or None
    conn = _connect_admin(admin_db, readonly=False)
    if conn is None:
        raise SettlementError("admin_db_unavailable", 503, "管理库没有配置或文件不存在。")
    conn.row_factory = sqlite3.Row
    try:
        if not _admin_settlement_ready(conn):
            raise SettlementError("settlement_tables_not_ready", 503, "管理库还没有结算单或导出留痕表，请确认管理库已升级到 v10。")
        allowed_orgs = _scope_allowed_orgs(scope)
        if allowed_orgs is not None and org_filter and org_filter not in allowed_orgs:
            raise SettlementError("scope_forbidden", 403, "导出范围超出当前账号的数据范围。")
        if kind == "usage_events":
            offset = _period_offset(registry_db, conn, period)
            rows, truncated = _usage_events_rows(
                usage_db, period, offset, org_filter=org_filter, scope=scope, max_rows=MAX_EXPORT_ROWS
            )
            columns, headers = _export_rows_usage(rows)
            content = write_parquet(columns) if fmt == "parquet" else _columns_to_csv(columns, headers)
            content_type = "application/vnd.apache.parquet" if fmt == "parquet" else "text/csv; charset=utf-8"
            filename = f"usage-events-{period}.{fmt}"
            out_org = org_filter or (allowed_orgs[0] if allowed_orgs and len(allowed_orgs) == 1 else None)
            row_count = len(rows)
            max_rows = MAX_EXPORT_ROWS
        elif kind == "cost_lines":
            if _scope_is_project_limited(scope):
                raise SettlementError("scope_forbidden", 403, "成本聚合导出需要组织级数据范围。")
            lines = _latest_recompute_lines(conn, period)
            if allowed_orgs is not None:
                lines = [line for line in lines if str(line.get("org_id") or "") in allowed_orgs]
            if org_filter:
                lines = [line for line in lines if str(line.get("org_id") or "") == org_filter]
            truncated = len(lines) > MAX_EXPORT_ROWS
            lines = lines[:MAX_EXPORT_ROWS]
            columns, headers = _export_rows_cost(lines)
            content = write_parquet(columns) if fmt == "parquet" else _columns_to_csv(columns, headers)
            content_type = "application/vnd.apache.parquet" if fmt == "parquet" else "text/csv; charset=utf-8"
            filename = f"cost-lines-{period}.{fmt}"
            out_org = org_filter or (allowed_orgs[0] if allowed_orgs and len(allowed_orgs) == 1 else None)
            row_count = len(lines)
            max_rows = MAX_EXPORT_ROWS
        else:
            row = conn.execute("SELECT * FROM settlement_statements WHERE id = ?", (statement_id,)).fetchone()
            if row is None:
                raise SettlementError("statement_not_found", 404, "找不到指定的结算单。")
            st = _statement_row_view(row, include_snapshot=True)
            st_org = str(st.get("org_id") or "")
            if allowed_orgs is not None and st_org not in allowed_orgs:
                raise SettlementError("scope_forbidden", 403, "结算单超出当前账号的数据范围。")
            if _scope_is_project_limited(scope):
                raise SettlementError("scope_forbidden", 403, "下载结算单需要组织级数据范围。")
            content = _statement_pdf(st) if fmt == "pdf" else _statement_csv(st)
            content_type = "application/pdf" if fmt == "pdf" else "text/csv; charset=utf-8"
            filename = f"settlement-{statement_id}.{fmt}"
            out_org = st_org
            row_count = 1
            max_rows = MAX_EXPORT_ROWS
            truncated = False
            period = str(st.get("period") or "")
            org_filter = st_org
        key = ensure_signing_key(conn)
        sha = hashlib.sha256(content).hexdigest()
        signature = sign_bytes(content, key)
        export_id = "ex_" + uuid.uuid4().hex[:20]
        created_at = utc_now_iso()
        params = {
            "kind": kind, "format": fmt, "period": period, "org_id": org_filter,
            "statement_id": statement_id,
        }
        conn.execute(
            "INSERT INTO export_runs (id, kind, format, period, org_id, statement_id, actor, source_ip,"
            " reason, rows, max_rows, truncated, byte_size, sha256, signature, reauth_used, params_json, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                export_id, kind, fmt, period or None, out_org, statement_id, actor, source_ip,
                normalized["reason"], row_count, max_rows, 1 if truncated else 0, len(content),
                sha, signature, 1, json.dumps(params, ensure_ascii=False, sort_keys=True), created_at,
            ),
        )
        conn.commit()
        return {
            "id": export_id,
            "content": content,
            "content_type": content_type,
            "filename": filename,
            "rows": row_count,
            "max_rows": max_rows,
            "truncated": truncated,
            "sha256": sha,
            "signature": signature,
            "byte_size": len(content),
            "created_at": created_at,
        }
    except Exception:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()
