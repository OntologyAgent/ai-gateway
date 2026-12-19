"""订阅管理与订阅成本分摊服务（M5.15–M5.18）。

职责：
- 订阅方案模板只读查询；
- 订阅实例（沿用 billing_plan_holdings）列表与接入绑定（subscription_bindings）；
- 订阅成本账单（模板持有摊销 + 手工实际账单覆写）、用量评级、账期分摊快照、
  参考单位 token 单价、账期锁定与调整单；
- 管理本地变更操作 plan/apply（不经过网关二进制、不需要重载）。

边界：只读用量库；写管理库；不读改登记库（除读取 provider 展示信息）；不做 API 按量计价。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from server.pricing import billing_plans as billing_plans
from server.pricing import service as pricing
from server.subscriptions import cost as subscription_cost
from server.subscriptions import templates as subscription_templates
from server.usage import summary as usage_summary

RULE_VERSION = "v1"
SCOPE_KINDS = ("provider_id", "endpoint_id", "virtual_key", "org", "subject")
BILL_SOURCES = ("manual", "holding_proration")
PERIOD_STATUSES = ("open", "draft", "locked")
SUBSCRIPTION_OP_PREFIXES = ("subscription_binding.", "subscription_cost.", "cost_adjustment.", "cost_period.")
SUBSCRIPTION_OPS = frozenset({
    "subscription_binding.upsert", "subscription_binding.remove",
    "subscription_cost.record", "cost_adjustment.create", "cost_period.lock",
})
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SCOPE_VALUE_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,128}$")


class SubscriptionError(Exception):
    def __init__(self, code: str, status: int = 422, detail: str = ""):
        super().__init__(detail or code)
        self.code = code
        self.status = status
        self.detail = detail or code


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _connect_admin(admin_db: str | None, *, readonly: bool = True) -> sqlite3.Connection:
    if not admin_db or not Path(admin_db).exists():
        raise SubscriptionError("admin_db_unavailable", 503, "管理库没有配置或文件不存在。")
    try:
        if readonly:
            conn = sqlite3.connect(f"file:{admin_db}?mode=ro", uri=True, timeout=5)
        else:
            conn = sqlite3.connect(admin_db, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn
    except sqlite3.Error as exc:
        raise SubscriptionError("admin_db_unavailable", 503, "管理库无法打开：" + type(exc).__name__) from exc


_REQUIRED_COST_COLUMNS: dict[str, tuple[str, ...]] = {
    "billing_plan_holdings": ("id", "provider_id", "plan_id", "plan_version", "provider_account_ref",
                              "starts_at", "ends_at", "paid_amount_micros", "currency", "status"),
    "billing_plans": ("id", "version", "provider_id", "product_line", "name", "tier", "currency",
                      "price_json", "quotas_json", "credit_charge_json", "rate_limits_json",
                      "overage_json", "eligibility_json"),
    "billing_periods": ("period", "day_offset_minutes", "status", "locked_at", "locked_by"),
    "subscription_bindings": ("holding_id", "scope_kind", "scope_value", "created_at"),
    "subscription_cost_bills": ("id", "period", "holding_id", "provider_id", "currency",
                                "amount_micros", "source", "invoice_ref", "note", "created_at", "updated_at"),
    "subscription_usage_daily": ("period_day", "holding_id", "plan_version", "rating_status", "unrated_reason"),
    "cost_allocation_runs": ("id", "period", "status", "summary_json", "created_at", "locked_at"),
    "cost_allocation_lines": ("id", "run_id", "period", "bill_id", "holding_id", "currency",
                              "amount_micros", "reference_unit_price_micros", "unallocated"),
    "cost_adjustments": ("id", "period", "target_json", "amount_micros", "currency", "reason", "created_at"),
}


def _check_tables(conn: sqlite3.Connection) -> None:
    for table, columns in _REQUIRED_COST_COLUMNS.items():
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        existing = {str(row[1]) for row in rows}
        if not existing:
            raise SubscriptionError(
                "subscription_tables_not_ready", 503,
                f"管理库还没有订阅成本表（{table}），请确认管理库已升级到 v6。",
            )
        missing = [col for col in columns if col not in existing]
        if missing:
            raise SubscriptionError(
                "subscription_tables_not_ready", 503,
                f"管理库表 {table} 缺少列：" + "、".join(missing),
            )


def _decode_plan(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    for key in ("price_json", "quotas_json", "credit_charge_json", "rate_limits_json", "overage_json", "eligibility_json"):
        raw = item.get(key)
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError as exc:
            raise SubscriptionError("billing_plans_not_ready", 503, f"套餐配置 JSON 不合法：{item.get('id')} v{item.get('version')}（{key}）") from exc
        item[key] = parsed if isinstance(parsed, dict) else {}
    return item


def _load_plans(conn: sqlite3.Connection) -> dict[tuple[str, int], dict[str, Any]]:
    plans: dict[tuple[str, int], dict[str, Any]] = {}
    for row in conn.execute("SELECT * FROM billing_plans").fetchall():
        item = _decode_plan(row)
        plans[(str(item["id"]), int(item["version"]))] = item
    return plans


def _load_holdings(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, provider_id, plan_id, plan_version, provider_account_ref, starts_at, ends_at,"
        " paid_amount_micros, currency, auto_renew, status, note, created_at, updated_at"
        " FROM billing_plan_holdings ORDER BY starts_at DESC, id ASC"
    ).fetchall()
    return [dict(row) for row in rows]


def _load_bindings(conn: sqlite3.Connection, holding_id: str | None = None) -> list[dict[str, Any]]:
    if holding_id is None:
        rows = conn.execute(
            "SELECT holding_id, scope_kind, scope_value, created_at FROM subscription_bindings ORDER BY holding_id, scope_kind, scope_value"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT holding_id, scope_kind, scope_value, created_at FROM subscription_bindings WHERE holding_id = ? ORDER BY scope_kind, scope_value",
            (holding_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def _registry_providers(registry_db: str | None) -> dict[str, dict[str, Any]]:
    if not registry_db or not Path(registry_db).exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{registry_db}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(providers)").fetchall()}
            if not columns:
                return {}
            has_type = "type" in columns
            rows = conn.execute(
                "SELECT id, name" + (", type" if has_type else "") + " FROM providers"
            ).fetchall()
            return {
                str(row["id"]): {
                    "name": row["name"],
                    "type": row["type"] if has_type else None,
                }
                for row in rows
            }
        finally:
            conn.close()
    except sqlite3.Error:
        return {}


def _registry_endpoint_providers(registry_db: str | None) -> dict[str, str]:
    """读登记库 endpoints.id -> provider_id；失败容忍空映射（测试或未接登记库）。"""
    if not registry_db or not Path(registry_db).exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{registry_db}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute("SELECT id, provider_id FROM endpoints").fetchall()
            return {str(row["id"]): str(row["provider_id"]) for row in rows}
        finally:
            conn.close()
    except sqlite3.Error:
        return {}


def list_templates(preset_id: str | None = None, model: str | None = None) -> dict[str, Any]:
    try:
        catalog = subscription_templates.load_template_catalog()
    except subscription_templates.SubscriptionTemplateError as exc:
        raise SubscriptionError("subscription_templates_not_ready", 503, str(exc)) from exc
    entries = subscription_templates.match_templates(catalog, preset_id=preset_id or None, model=model or None)
    return {
        "sampled_at": _utc_now(),
        "template_version": catalog["template_version"],
        "templates": entries,
    }


def list_subscriptions(
    admin_db: str | None,
    registry_db: str | None,
    *,
    preset_id: str | None = None,
    provider_id: str | None = None,
    product_line: str | None = None,
    model: str | None = None,
    state: str | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    conn = _connect_admin(admin_db, readonly=True)
    try:
        _check_tables(conn)
        holdings = _load_holdings(conn)
        plans = _load_plans(conn)
        bindings = _load_bindings(conn)
    finally:
        conn.close()
    providers = _registry_providers(registry_db)
    at = pricing.utc_now_iso(time.time() if now is None else now)
    by_holding: dict[str, list[dict[str, Any]]] = {}
    for binding in bindings:
        by_holding.setdefault(str(binding["holding_id"]), []).append({
            "scope_kind": binding["scope_kind"],
            "scope_value": binding["scope_value"],
            "created_at": binding["created_at"],
        })
    result: list[dict[str, Any]] = []
    for holding in holdings:
        hid = str(holding["id"])
        plan = plans.get((str(holding["plan_id"]), int(holding["plan_version"] or 0))) or {}
        provider = providers.get(str(holding["provider_id"]), {})
        provider_type = provider.get("type") or str(holding["provider_id"])
        rate = plan.get("rate_limits_json") if isinstance(plan.get("rate_limits_json"), dict) else {}
        allowed_models = rate.get("allowed_models") if isinstance(rate.get("allowed_models"), list) else []
        item = dict(holding)
        item.update({
            "plan_name": plan.get("name"),
            "plan_tier": plan.get("tier"),
            "product_line": plan.get("product_line"),
            "plan_currency": plan.get("currency"),
            "price_json": plan.get("price_json") or {},
            "quotas_json": plan.get("quotas_json") or {},
            "credit_charge_json": plan.get("credit_charge_json") or {},
            "allowed_models": allowed_models,
            "provider_name": provider.get("name") or holding["provider_id"],
            "provider_type": provider_type,
            "preset_id": provider_type,
            "bindings": by_holding.get(hid, []),
            "effective_state": billing_plans.holding_effective_state(holding, at),
        })
        if preset_id and item["preset_id"] != preset_id and str(holding["provider_id"]) != preset_id:
            continue
        if provider_id and str(holding["provider_id"]) != provider_id:
            continue
        if product_line and str(item.get("product_line") or "") != product_line:
            continue
        if model:
            if allowed_models and "*" not in allowed_models and model not in allowed_models:
                continue
        if state and item["effective_state"] != state:
            continue
        result.append(item)
    return result


def get_subscription(admin_db: str | None, registry_db: str | None, subscription_id: str, *, now: float | None = None) -> dict[str, Any] | None:
    rows = list_subscriptions(admin_db, registry_db, now=now)
    return next((row for row in rows if str(row["id"]) == subscription_id), None)


# ── 账期与账单推导 ────────────────────────────────────────────────────────────

def _offset_for_period(registry_db: str | None, period_row: dict[str, Any] | None = None) -> int:
    if period_row is not None and period_row.get("day_offset_minutes") is not None:
        try:
            return int(period_row["day_offset_minutes"])
        except (TypeError, ValueError):
            pass
    return usage_summary.reporting_offset_minutes(registry_db)


def _get_period_row(conn: sqlite3.Connection, period: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM billing_periods WHERE period = ?", (period,)).fetchone()
    return dict(row) if row is not None else None


def _ensure_period_row(conn: sqlite3.Connection, period: str, offset_minutes: int, now_iso: str) -> dict[str, Any]:
    row = _get_period_row(conn, period)
    if row is not None:
        return row
    conn.execute(
        "INSERT INTO billing_periods (period, day_offset_minutes, status, locked_at, locked_by, note, created_at, updated_at)"
        " VALUES (?, ?, 'open', NULL, NULL, '', ?, ?)",
        (period, int(offset_minutes), now_iso, now_iso),
    )
    row = _get_period_row(conn, period)
    assert row is not None
    return row


def _effective_bills(
    conn: sqlite3.Connection,
    period: str,
    offset_minutes: int,
    holdings: list[dict[str, Any]],
    plans: dict[tuple[str, int], dict[str, Any]],
) -> list[dict[str, Any]]:
    bills: list[dict[str, Any]] = []
    for holding in holdings:
        if not subscription_cost.holding_overlaps_period(holding, period, offset_minutes):
            continue
        hid = str(holding["id"])
        explicit = [
            dict(row)
            for row in conn.execute(
                "SELECT id, period, holding_id, provider_id, provider_account_ref, currency, amount_micros,"
                " source, invoice_ref, note, created_at, created_by, change_id, updated_at"
                " FROM subscription_cost_bills WHERE period = ? AND holding_id = ? ORDER BY id ASC",
                (period, hid),
            ).fetchall()
        ]
        if explicit:
            for bill in explicit:
                bill["confirmed"] = True
                bills.append(bill)
            continue
        derived = subscription_cost.prorate_holding_amount(holding, period, offset_minutes)
        if derived is None:
            continue
        derived.update({
            "id": f"derived-{period}-{hid}",
            "invoice_ref": "",
            "note": "由订阅模板金额与服务期自动推导",
            "created_at": None,
            "created_by": None,
            "change_id": None,
            "updated_at": None,
            "confirmed": False,
        })
        bills.append(derived)
    return bills


# ── 用量评级与分摊计算 ────────────────────────────────────────────────────────

def _read_usage_events(usage_db: str | None, start_iso: str, end_iso: str) -> list[dict[str, Any]]:
    if not usage_db or not Path(usage_db).exists():
        raise SubscriptionError("usage_db_unavailable", 503, "用量库没有配置或文件不存在，无法计算订阅分摊。")
    try:
        conn = sqlite3.connect(f"file:{usage_db}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT request_id, ts, provider, model, endpoint_id, org_id, project_id, application_id,"
                " tool_id, virtual_key_id, subject_id, status_code, tokens_in, tokens_out, cached_tokens, usage_state"
                " FROM usage_events WHERE ts >= ? AND ts < ? ORDER BY ts ASC",
                (start_iso, end_iso),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        if "no such table" in str(exc):
            raise SubscriptionError("usage_events_not_ready", 503, "用量库缺少 usage_events 表。") from exc
        raise SubscriptionError("usage_db_unavailable", 503, "用量库读取失败：" + type(exc).__name__) from exc
    return [dict(row) for row in rows]


def _rate_usage(
    events: list[dict[str, Any]],
    *,
    offset_minutes: int,
    holdings: list[dict[str, Any]],
    plans: dict[tuple[str, int], dict[str, Any]],
    bindings: list[dict[str, Any]],
    endpoint_providers: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    holding_by_id = {str(h["id"]): h for h in holdings}
    binding_map: dict[tuple[str, str], list[str]] = {}
    for binding in bindings:
        binding_map.setdefault((str(binding["scope_kind"]), str(binding["scope_value"])), []).append(str(binding["holding_id"]))
    active_by_provider: dict[str, list[str]] = {}
    for holding in holdings:
        active_by_provider.setdefault(str(holding["provider_id"]), []).append(str(holding["id"]))
    agg: dict[tuple, dict[str, Any]] = {}

    def add_bucket(
        *, day: str | None, holding_id: str, plan_id: str, plan_version: int, event: dict[str, Any],
        weight: dict[str, Any], unrated_reason: str | None,
    ) -> None:
        status_value = "unrated" if unrated_reason else "rated"
        key = (
            day or "", holding_id, plan_id, int(plan_version),
            str(event.get("org_id") or ""), str(event.get("project_id") or ""),
            str(event.get("application_id") or ""), str(event.get("tool_id") or ""),
            str(event.get("virtual_key_id") or ""), str(event.get("model") or ""),
            str(weight.get("basis") or "credits"), status_value, unrated_reason or "",
        )
        bucket = agg.get(key)
        if bucket is None:
            bucket = {
                "period_day": key[0], "holding_id": holding_id, "plan_id": plan_id, "plan_version": int(plan_version),
                "provider_id": str(event.get("provider_id") or event.get("provider") or ""),
                "org_id": key[4], "project_id": key[5], "application_id": key[6], "tool_id": key[7],
                "virtual_key_id": key[8], "model": key[9],
                "event_count": 0, "tokens_in": 0, "tokens_out": 0, "cached_tokens": 0,
                "credits_consumed": None, "weight_value": 0, "weight_basis": key[10],
                "rating_status": status_value, "unrated_reason": unrated_reason,
                "traces": [],
            }
            agg[key] = bucket
        bucket["event_count"] += 1
        bucket["tokens_in"] += int(event.get("tokens_in") or 0)
        bucket["tokens_out"] += int(event.get("tokens_out") or 0)
        bucket["cached_tokens"] += int(event.get("cached_tokens") or 0)
        if status_value == "rated":
            bucket["weight_value"] += int(weight.get("weight") or 0)
            if weight.get("basis") == "credits" and weight.get("credits") is not None:
                bucket["credits_consumed"] = int(bucket["credits_consumed"] or 0) + int(weight["credits"])
        if len(bucket["traces"]) < 5:
            bucket["traces"].append({"ts": event.get("ts"), "trace": weight.get("trace")})

    endpoint_providers = endpoint_providers or {}
    for raw_event in events:
        event = dict(raw_event)
        endpoint_id = str(event.get("endpoint_id") or "")
        if not event.get("provider_id"):
            event["provider_id"] = endpoint_providers.get(endpoint_id) or str(event.get("provider") or "")
        ts = str(event.get("ts") or "")
        day = subscription_cost.period_day_of_ts(ts, offset_minutes)
        model = str(event.get("model") or "")
        weights = {
            "status": "unrated", "weight": 0, "basis": "credits", "credits": None,
            "tokens_total": 0, "reason": None, "trace": [],
        }
        # 1) 绑定解析：endpoint -> provider -> virtual_key -> org -> subject
        candidate_ids: list[str] = []
        matched_level = None
        for kind, value in (
            ("endpoint_id", event.get("endpoint_id")),
            ("provider_id", event.get("provider_id")),
            ("virtual_key", event.get("virtual_key_id")),
            ("org", event.get("org_id")),
            ("subject", event.get("subject_id")),
        ):
            if value is None or value == "":
                continue
            found = binding_map.get((kind, str(value))) or []
            if found:
                candidate_ids = found
                matched_level = kind
                break
        if not candidate_ids:
            provider_holdings = active_by_provider.get(str(event.get("provider_id") or ""), [])
            if len(provider_holdings) == 1:
                candidate_ids = provider_holdings
                matched_level = "single_provider"
            elif len(provider_holdings) > 1:
                weights.update({"reason": "ambiguous_subscription"})
                add_bucket(day=day, holding_id="", plan_id="", plan_version=0, event=event, weight=weights, unrated_reason="ambiguous_subscription")
                continue
        if not candidate_ids:
            weights.update({"reason": "no_subscription_binding"})
            add_bucket(day=day, holding_id="", plan_id="", plan_version=0, event=event, weight=weights, unrated_reason="no_subscription_binding")
            continue
        active_ids = [
            hid for hid in candidate_ids
            if hid in holding_by_id and subscription_cost.holding_active_at(holding_by_id[hid], ts)
        ]
        if len(active_ids) == 0:
            weights.update({"reason": "no_active_subscription"})
            add_bucket(day=day, holding_id="", plan_id="", plan_version=0, event=event, weight=weights, unrated_reason="no_active_subscription")
            continue
        if len(active_ids) > 1:
            weights.update({"reason": "ambiguous_subscription"})
            add_bucket(day=day, holding_id="", plan_id="", plan_version=0, event=event, weight=weights, unrated_reason="ambiguous_subscription")
            continue
        holding = holding_by_id[active_ids[0]]
        hid = str(holding["id"])
        plan_id = str(holding["plan_id"])
        plan_version = int(holding["plan_version"] or 0)
        plan_config = plans.get((plan_id, plan_version))
        if plan_config is None:
            weights.update({"reason": "missing_plan_version"})
            add_bucket(day=day, holding_id=hid, plan_id=plan_id, plan_version=plan_version, event=event, weight=weights, unrated_reason="missing_plan_version")
            continue
        weight = subscription_cost.compute_weight(
            plan_config,
            tokens_in=event.get("tokens_in"),
            tokens_out=event.get("tokens_out"),
            cached_tokens=event.get("cached_tokens"),
            model=model,
            usage_state=event.get("usage_state"),
        )
        if weight["status"] == "unrated":
            add_bucket(day=day, holding_id=hid, plan_id=plan_id, plan_version=plan_version, event=event, weight=weight, unrated_reason=str(weight.get("reason") or "unrated"))
            continue
        weight["trace"].append({"step": "binding", "level": matched_level, "holding_id": hid})
        add_bucket(day=day, holding_id=hid, plan_id=plan_id, plan_version=plan_version, event=event, weight=weight, unrated_reason=None)
    return list(agg.values())


def _build_allocation(
    *,
    period: str,
    offset_minutes: int,
    bills: list[dict[str, Any]],
    rated_buckets: list[dict[str, Any]],
    unrated_buckets: list[dict[str, Any]],
    holdings: list[dict[str, Any]],
    plans: dict[tuple[str, int], dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    lines: list[dict[str, Any]] = []
    rated_by_holding: dict[str, list[dict[str, Any]]] = {}
    for bucket in rated_buckets:
        rated_by_holding.setdefault(bucket["holding_id"], []).append(bucket)
    unrated_holdings = {bucket["holding_id"] for bucket in unrated_buckets if bucket.get("holding_id")}
    currency_totals: dict[str, dict[str, Any]] = {}
    holding_tokens: dict[str, int] = {}
    currency_holdings: dict[str, set[str]] = {}
    for bucket in rated_buckets:
        if bucket.get("weight_value", 0) > 0:
            hid = str(bucket["holding_id"])
            holding_tokens[hid] = holding_tokens.get(hid, 0) + int(bucket.get("tokens_in", 0)) + int(bucket.get("tokens_out", 0))
    for bill in bills:
        hid = str(bill["holding_id"])
        currency = str(bill.get("currency") or "CNY")
        amount = int(bill.get("amount_micros") or 0)
        rating_buckets = [bucket for bucket in rated_by_holding.get(hid, []) if int(bucket.get("weight_value", 0)) > 0]
        totals = currency_totals.setdefault(currency, {
            "currency": currency, "bill_micros": 0, "allocated_micros": 0, "unallocated_micros": 0,
            "tokens_total": 0, "event_count": 0,
        })
        totals["bill_micros"] += amount
        currency_holdings.setdefault(currency, set()).add(hid)
        if not rating_buckets:
            reason = "all_unrated" if hid in unrated_holdings else "no_usage_weight"
            lines.append({
                "period": period, "bill_id": str(bill["id"]), "holding_id": hid,
                "provider_id": str(bill.get("provider_id") or ""), "currency": currency,
                "org_id": "", "project_id": "", "application_id": "", "tool_id": "", "virtual_key_id": "",
                "model": "", "weight_value": 0, "weight_basis": "credits", "credits_consumed": None,
                "tokens_in": 0, "tokens_out": 0, "tokens_total": 0, "event_count": 0,
                "amount_micros": amount, "reference_unit_price_micros": None,
                "unallocated": 1, "unallocated_reason": reason,
                "trace_json": json.dumps([{"step": "unallocated", "reason": reason, "bill_amount_micros": amount}], ensure_ascii=False),
            })
            totals["unallocated_micros"] += amount
            continue
        items = [(str(idx), int(bucket["weight_value"])) for idx, bucket in enumerate(rating_buckets)]
        shares = subscription_cost.allocate_amount(amount, items)
        for idx, bucket in enumerate(rating_buckets):
            share_key = str(idx)
            if share_key not in shares:
                continue
            line_amount = shares[share_key]
            tokens_total = int(bucket.get("tokens_in", 0)) + int(bucket.get("tokens_out", 0))
            lines.append({
                "period": period, "bill_id": str(bill["id"]), "holding_id": hid,
                "provider_id": str(bucket.get("provider_id") or bill.get("provider_id") or ""), "currency": currency,
                "org_id": bucket.get("org_id", ""), "project_id": bucket.get("project_id", ""),
                "application_id": bucket.get("application_id", ""), "tool_id": bucket.get("tool_id", ""),
                "virtual_key_id": bucket.get("virtual_key_id", ""), "model": bucket.get("model", ""),
                "weight_value": int(bucket.get("weight_value", 0)), "weight_basis": bucket.get("weight_basis", "credits"),
                "credits_consumed": bucket.get("credits_consumed"),
                "tokens_in": int(bucket.get("tokens_in", 0)), "tokens_out": int(bucket.get("tokens_out", 0)),
                "tokens_total": tokens_total, "event_count": int(bucket.get("event_count", 0)),
                "amount_micros": line_amount,
                "reference_unit_price_micros": subscription_cost.reference_unit_price(line_amount, tokens_total),
                "unallocated": 0, "unallocated_reason": None,
                "trace_json": json.dumps(bucket.get("traces") or [], ensure_ascii=False),
            })
            totals["allocated_micros"] += line_amount
        totals["event_count"] += sum(int(bucket.get("event_count", 0)) for bucket in rating_buckets)
    for currency, totals in currency_totals.items():
        tokens = sum(holding_tokens.get(hid, 0) for hid in currency_holdings.get(currency, set()))
        totals["tokens_total"] = tokens
        totals["reference_unit_price_micros"] = subscription_cost.reference_unit_price(totals["allocated_micros"], tokens)
    unrated_summary: dict[str, dict[str, Any]] = {}
    for bucket in unrated_buckets:
        reason = str(bucket.get("unrated_reason") or "unrated")
        entry = unrated_summary.setdefault(reason, {"reason": reason, "event_count": 0, "tokens_in": 0, "tokens_out": 0})
        entry["event_count"] += int(bucket.get("event_count", 0))
        entry["tokens_in"] += int(bucket.get("tokens_in", 0))
        entry["tokens_out"] += int(bucket.get("tokens_out", 0))
    summary = {
        "rule_version": RULE_VERSION,
        "currency_totals": list(currency_totals.values()),
        "unrated": list(unrated_summary.values()),
    }
    return lines, summary


def _compute_state(
    conn: sqlite3.Connection,
    *,
    usage_db: str | None,
    registry_db: str | None,
    period: str,
    offset_minutes: int,
    persist_usage: bool,
) -> dict[str, Any]:
    holdings = _load_holdings(conn)
    plans = _load_plans(conn)
    bindings = _load_bindings(conn)
    start_iso, end_iso = subscription_cost.period_bounds_utc(period, offset_minutes)
    events = _read_usage_events(usage_db, start_iso, end_iso)
    buckets = _rate_usage(
        events, offset_minutes=offset_minutes, holdings=holdings, plans=plans, bindings=bindings,
        endpoint_providers=_registry_endpoint_providers(registry_db),
    )
    rated = [b for b in buckets if b.get("rating_status") == "rated"]
    unrated = [b for b in buckets if b.get("rating_status") == "unrated"]
    bills = _effective_bills(conn, period, offset_minutes, holdings, plans)
    lines, summary = _build_allocation(
        period=period, offset_minutes=offset_minutes, bills=bills,
        rated_buckets=rated, unrated_buckets=unrated, holdings=holdings, plans=plans,
    )
    if persist_usage:
        conn.execute("DELETE FROM subscription_usage_daily WHERE period_day LIKE ?", (period + "-%",))
        for bucket in buckets:
            conn.execute(
                "INSERT OR REPLACE INTO subscription_usage_daily (period_day, holding_id, plan_id, plan_version,"
                " provider_id, org_id, project_id, application_id, tool_id, virtual_key_id, model, event_count,"
                " tokens_in, tokens_out, cached_tokens, credits_consumed, weight_value, weight_basis,"
                " rating_status, unrated_reason, trace_json)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    bucket["period_day"], bucket["holding_id"], bucket["plan_id"], bucket["plan_version"],
                    bucket["provider_id"], bucket["org_id"], bucket["project_id"], bucket["application_id"],
                    bucket["tool_id"], bucket["virtual_key_id"], bucket["model"], bucket["event_count"],
                    bucket["tokens_in"], bucket["tokens_out"], bucket["cached_tokens"], bucket["credits_consumed"],
                    bucket["weight_value"], bucket["weight_basis"], bucket["rating_status"],
                    bucket["unrated_reason"], json.dumps(bucket.get("traces") or [], ensure_ascii=False),
                ),
            )
    return {
        "period": period,
        "bills": bills,
        "buckets": buckets,
        "lines": lines,
        "summary": summary,
        "holdings": holdings,
        "plans": plans,
        "unrated_buckets": unrated,
    }


def _persist_run(conn: sqlite3.Connection, period: str, state: dict[str, Any], *, status: str, now_iso: str, actor: str | None) -> int:
    if status == "draft":
        draft_ids = [row[0] for row in conn.execute("SELECT id FROM cost_allocation_runs WHERE period = ? AND status = 'draft'", (period,)).fetchall()]
        for run_id in draft_ids:
            conn.execute("DELETE FROM cost_allocation_lines WHERE run_id = ?", (run_id,))
        conn.execute("DELETE FROM cost_allocation_runs WHERE period = ? AND status = 'draft'", (period,))
    summary_json = json.dumps(state["summary"], ensure_ascii=False)
    cur = conn.execute(
        "INSERT INTO cost_allocation_runs (period, status, rule_version, summary_json, created_at, created_by, locked_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (period, status, RULE_VERSION, summary_json, now_iso, actor, now_iso if status == "locked" else None),
    )
    run_id = int(cur.lastrowid)
    for line in state["lines"]:
        conn.execute(
            "INSERT INTO cost_allocation_lines (run_id, period, bill_id, holding_id, provider_id, currency,"
            " org_id, project_id, application_id, tool_id, virtual_key_id, model, weight_value, weight_basis,"
            " credits_consumed, tokens_in, tokens_out, tokens_total, event_count, amount_micros,"
            " reference_unit_price_micros, unallocated, unallocated_reason, trace_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                run_id, line["period"], line["bill_id"], line["holding_id"], line["provider_id"], line["currency"],
                line["org_id"], line["project_id"], line["application_id"], line["tool_id"], line["virtual_key_id"],
                line["model"], line["weight_value"], line["weight_basis"], line["credits_consumed"],
                line["tokens_in"], line["tokens_out"], line["tokens_total"], line["event_count"], line["amount_micros"],
                line["reference_unit_price_micros"], line["unallocated"], line["unallocated_reason"], line["trace_json"],
            ),
        )
    return run_id


def _stored_allocations(conn: sqlite3.Connection, period: str, status: str | None = None) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    if status:
        run = conn.execute(
            "SELECT * FROM cost_allocation_runs WHERE period = ? AND status = ? ORDER BY id DESC LIMIT 1",
            (period, status),
        ).fetchone()
    else:
        run = conn.execute(
            "SELECT * FROM cost_allocation_runs WHERE period = ? ORDER BY CASE status WHEN 'locked' THEN 0 ELSE 1 END, id DESC LIMIT 1",
            (period,),
        ).fetchone()
    if run is None:
        return None, []
    run_dict = dict(run)
    try:
        run_dict["summary"] = json.loads(run_dict.get("summary_json") or "{}")
    except ValueError:
        run_dict["summary"] = {}
    rows = [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM cost_allocation_lines WHERE run_id = ? ORDER BY id ASC", (run_dict["id"],)
        ).fetchall()
    ]
    return run_dict, rows


def _group_lines(lines: list[dict[str, Any]], group_by: str | None) -> list[dict[str, Any]]:
    if group_by not in ("org", "project", "model", "key"):
        return lines
    field = {"org": "org_id", "project": "project_id", "model": "model", "key": "virtual_key_id"}[group_by]
    grouped: dict[tuple, dict[str, Any]] = {}
    for line in lines:
        key_value = str(line.get(field) or "")
        is_unallocated = int(line.get("unallocated") or 0)
        key = (is_unallocated, key_value, line.get("currency", ""), str(line.get("unallocated_reason") or ""))
        item = grouped.get(key)
        if item is None:
            item = {
                group_by: key_value,
                "currency": line.get("currency", ""),
                "amount_micros": 0, "tokens_in": 0, "tokens_out": 0, "tokens_total": 0,
                "weight_value": 0, "event_count": 0,
                "unallocated": is_unallocated, "unallocated_reason": line.get("unallocated_reason"),
            }
            grouped[key] = item
        item["amount_micros"] += int(line.get("amount_micros") or 0)
        item["tokens_in"] += int(line.get("tokens_in") or 0)
        item["tokens_out"] += int(line.get("tokens_out") or 0)
        item["tokens_total"] += int(line.get("tokens_total") or 0)
        item["weight_value"] += int(line.get("weight_value") or 0)
        item["event_count"] += int(line.get("event_count") or 0)
    result = list(grouped.values())
    for item in result:
        item["reference_unit_price_micros"] = (
            None if item["unallocated"] else subscription_cost.reference_unit_price(item["amount_micros"], item["tokens_total"])
        )
    return result


def read_allocation(admin_db: str | None, usage_db: str | None, registry_db: str | None, period: str, group_by: str | None = None) -> dict[str, Any]:
    if not subscription_cost.valid_period(period):
        raise SubscriptionError("invalid_period", 422, "period 必须是 YYYY-MM")
    conn = _connect_admin(admin_db, readonly=True)
    try:
        _check_tables(conn)
        period_row = _get_period_row(conn, period)
        if period_row is not None and period_row["status"] == "locked":
            run, lines = _stored_allocations(conn, period, "locked")
            adjustments = _load_adjustments(conn, period)
            summary = run.get("summary") if run else {}
            return {
                "sampled_at": _utc_now(),
                "period": period,
                "status": "locked",
                "summary": summary,
                "lines": _group_lines(lines, group_by),
                "adjustments": adjustments,
            }
        offset = _offset_for_period(registry_db, period_row)
        state = _compute_state(conn, usage_db=usage_db, registry_db=registry_db, period=period, offset_minutes=offset, persist_usage=False)
        lines = state["lines"]
        adjustments = _load_adjustments(conn, period)
        return {
            "sampled_at": _utc_now(),
            "period": period,
            "status": period_row["status"] if period_row else "open",
            "summary": state["summary"],
            "lines": _group_lines(lines, group_by),
            "all_lines": lines if group_by else None,
            "adjustments": adjustments,
        }
    finally:
        conn.close()


def run_allocation_draft(admin_db: str | None, usage_db: str | None, registry_db: str | None, period: str, actor: str | None = None) -> dict[str, Any]:
    if not subscription_cost.valid_period(period):
        raise SubscriptionError("invalid_period", 422, "period 必须是 YYYY-MM")
    now_iso = _utc_now()
    conn = _connect_admin(admin_db, readonly=False)
    try:
        _check_tables(conn)
        offset = usage_summary.reporting_offset_minutes(registry_db)
        conn.execute("BEGIN IMMEDIATE")
        try:
            period_row = _ensure_period_row(conn, period, offset, now_iso)
            if period_row["status"] == "locked":
                raise SubscriptionError("period_locked", 409, "账期已锁定，只能开调整单。")
            state = _compute_state(conn, usage_db=usage_db, registry_db=registry_db, period=period, offset_minutes=_offset_for_period(registry_db, period_row), persist_usage=True)
            run_id = _persist_run(conn, period, state, status="draft", now_iso=now_iso, actor=actor)
            conn.execute("UPDATE billing_periods SET status = 'draft', updated_at = ? WHERE period = ?", (now_iso, period))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return {
        "sampled_at": now_iso,
        "period": period,
        "status": "draft",
        "run_id": run_id,
        "summary": state["summary"],
        "lines": state["lines"],
    }


def _load_adjustments(conn: sqlite3.Connection, period: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, period, target_json, amount_micros, currency, reason, created_at, created_by, change_id"
        " FROM cost_adjustments WHERE period = ? ORDER BY created_at ASC, id ASC",
        (period,),
    ).fetchall()
    items: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        try:
            item["target"] = json.loads(item.pop("target_json") or "{}")
        except ValueError:
            item["target"] = {}
        items.append(item)
    return items


def list_periods(admin_db: str | None, registry_db: str | None) -> list[dict[str, Any]]:
    conn = _connect_admin(admin_db, readonly=True)
    try:
        _check_tables(conn)
        rows = [dict(row) for row in conn.execute("SELECT * FROM billing_periods ORDER BY period DESC").fetchall()]
        result: list[dict[str, Any]] = []
        for row in rows:
            bill_count = int(conn.execute("SELECT COUNT(*) FROM subscription_cost_bills WHERE period = ?", (row["period"],)).fetchone()[0])
            run, _lines = _stored_allocations(conn, row["period"])
            adjustments = _load_adjustments(conn, row["period"])
            item = dict(row)
            item["explicit_bills"] = bill_count
            item["summary"] = run.get("summary") if run else {}
            item["adjustments"] = adjustments
            result.append(item)
        return result
    finally:
        conn.close()


def list_bills(admin_db: str | None, registry_db: str | None, period: str) -> dict[str, Any]:
    if not subscription_cost.valid_period(period):
        raise SubscriptionError("invalid_period", 422, "period 必须是 YYYY-MM")
    conn = _connect_admin(admin_db, readonly=True)
    try:
        _check_tables(conn)
        period_row = _get_period_row(conn, period)
        offset = _offset_for_period(registry_db, period_row)
        holdings = _load_holdings(conn)
        plans = _load_plans(conn)
        bills = _effective_bills(conn, period, offset, holdings, plans)
        for bill in bills:
            plan = plans.get((str(next((h["plan_id"] for h in holdings if h["id"] == bill["holding_id"]), "")), 0))
            holding = next((h for h in holdings if h["id"] == bill["holding_id"]), None)
            bill["plan_id"] = holding["plan_id"] if holding else None
            bill["plan_version"] = holding["plan_version"] if holding else None
            bill["starts_at"] = holding["starts_at"] if holding else None
            bill["ends_at"] = holding["ends_at"] if holding else None
            bill["paid_amount_micros"] = holding["paid_amount_micros"] if holding else None
        return {
            "sampled_at": _utc_now(),
            "period": period,
            "status": period_row["status"] if period_row else "open",
            "bills": bills,
        }
    finally:
        conn.close()


def list_adjustments(admin_db: str | None, period: str) -> list[dict[str, Any]]:
    if not subscription_cost.valid_period(period):
        raise SubscriptionError("invalid_period", 422, "period 必须是 YYYY-MM")
    conn = _connect_admin(admin_db, readonly=True)
    try:
        _check_tables(conn)
        return _load_adjustments(conn, period)
    finally:
        conn.close()


# ── 变更操作 plan/apply ───────────────────────────────────────────────────────

def has_subscription_ops(ops: list[Any]) -> bool:
    return any(
        isinstance(op, dict) and str(op.get("op") or "").startswith(SUBSCRIPTION_OP_PREFIXES)
        for op in ops
    )


def is_subscription_only_ops(ops: list[Any]) -> bool:
    return bool(ops) and all(
        isinstance(op, dict) and str(op.get("op") or "").startswith(SUBSCRIPTION_OP_PREFIXES)
        for op in ops
    )


def _shape_error(op: Any) -> str | None:
    if not isinstance(op, dict):
        return "变更操作必须是对象"
    name = str(op.get("op") or "")
    if name not in SUBSCRIPTION_OPS:
        return f"未知操作：{name}"
    return None


def _check_scope_binding_conflict(conn: sqlite3.Connection, holding_id: str, scope_kind: str, scope_value: str) -> None:
    others = conn.execute(
        "SELECT holding_id FROM subscription_bindings WHERE scope_kind = ? AND scope_value = ? AND holding_id <> ?",
        (scope_kind, scope_value, holding_id),
    ).fetchall()
    if others:
        raise SubscriptionError(
            "binding_conflict", 409,
            f"该 {scope_kind} 已绑定到其它订阅：{others[0]['holding_id']}（一个接入只能绑定一个订阅）",
        )


def _replace_scope_bindings(conn: sqlite3.Connection, holding_id: str, scope_kind: str, scope_value: str, now_iso: str) -> None:
    _check_scope_binding_conflict(conn, holding_id, scope_kind, scope_value)
    conn.execute(
        "INSERT OR IGNORE INTO subscription_bindings (holding_id, scope_kind, scope_value, created_at) VALUES (?,?,?,?)",
        (holding_id, scope_kind, scope_value, now_iso),
    )


def _validate_ops(
    conn: sqlite3.Connection,
    ops: list[Any],
    *,
    mode: str,
    change_id: str,
    now_iso: str,
) -> tuple[list[dict[str, Any]], list[tuple[str, dict[str, Any]]], list[str]]:
    errors: list[str] = []
    changes: list[dict[str, Any]] = []
    ready: list[tuple[str, dict[str, Any]]] = []
    holdings_by_id = {str(h["id"]): h for h in _load_holdings(conn)}
    seen: set[tuple[str, str]] = set()
    for raw in ops:
        shape_error = _shape_error(raw)
        if shape_error:
            errors.append(shape_error)
            continue
        op = dict(raw)
        name = str(op["op"])
        if name == "subscription_binding.upsert":
            allowed = {"op", "holding_id", "scope_kind", "scope_value"}
            unknown = sorted(set(op) - allowed)
            if unknown:
                errors.append("subscription_binding.upsert 有未知字段：" + "、".join(unknown))
                continue
            holding_id = op.get("holding_id")
            scope_kind = op.get("scope_kind")
            scope_value = op.get("scope_value")
            local: list[str] = []
            if not isinstance(holding_id, str) or holding_id not in holdings_by_id:
                local.append(f"订阅不存在：{holding_id}")
            if scope_kind not in SCOPE_KINDS:
                local.append("scope_kind 只能是 " + " / ".join(SCOPE_KINDS))
            if not isinstance(scope_value, str) or not _SCOPE_VALUE_RE.match(scope_value):
                local.append("scope_value 必须是非空文本（≤128 字）")
            if not local:
                try:
                    _check_scope_binding_conflict(conn, holding_id, scope_kind, scope_value)
                except SubscriptionError as exc:
                    local.append(exc.detail)
            if local:
                errors.extend(local)
                changes.append({"op": name, "id": f"{holding_id}:{scope_kind}:{scope_value}", "before": None, "after": None})
                continue
            changes.append({
                "op": name, "id": f"{holding_id}:{scope_kind}:{scope_value}", "before": None,
                "after": {"holding_id": holding_id, "scope_kind": scope_kind, "scope_value": scope_value},
            })
            ready.append((name, {"holding_id": holding_id, "scope_kind": scope_kind, "scope_value": scope_value}))
        elif name == "subscription_binding.remove":
            allowed = {"op", "holding_id", "scope_kind", "scope_value"}
            unknown = sorted(set(op) - allowed)
            if unknown:
                errors.append("subscription_binding.remove 有未知字段：" + "、".join(unknown))
                continue
            holding_id = op.get("holding_id")
            scope_kind = op.get("scope_kind")
            scope_value = op.get("scope_value")
            exists = conn.execute(
                "SELECT 1 FROM subscription_bindings WHERE holding_id = ? AND scope_kind = ? AND scope_value = ?",
                (holding_id, scope_kind, scope_value),
            ).fetchone()
            if not exists:
                errors.append(f"绑定不存在：{holding_id}:{scope_kind}:{scope_value}")
                changes.append({"op": name, "id": f"{holding_id}:{scope_kind}:{scope_value}", "before": None, "after": None})
                continue
            changes.append({
                "op": name, "id": f"{holding_id}:{scope_kind}:{scope_value}",
                "before": {"holding_id": holding_id, "scope_kind": scope_kind, "scope_value": scope_value}, "after": None,
            })
            ready.append((name, {"holding_id": holding_id, "scope_kind": scope_kind, "scope_value": scope_value}))
        elif name == "subscription_cost.record":
            allowed = {"op", "id", "period", "holding_id", "amount_micros", "source", "invoice_ref", "note"}
            unknown = sorted(set(op) - allowed)
            if unknown:
                errors.append("subscription_cost.record 有未知字段：" + "、".join(unknown))
                continue
            period = op.get("period")
            holding_id = op.get("holding_id")
            amount = op.get("amount_micros")
            source = op.get("source", "manual")
            invoice_ref = op.get("invoice_ref", "")
            note = op.get("note")
            local: list[str] = []
            if not subscription_cost.valid_period(period):
                local.append("period 必须是 YYYY-MM")
            holding = holdings_by_id.get(str(holding_id))
            if holding is None:
                local.append(f"订阅不存在：{holding_id}")
            if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0 or amount > 10 ** 12:
                local.append("amount_micros 必须是 0–1000000000000 的整数")
            if source not in BILL_SOURCES:
                local.append("source 只能是 manual / holding_proration")
            if not isinstance(invoice_ref, str) or len(invoice_ref) > 128:
                local.append("invoice_ref 必须是不超过 128 字的文本")
            if note is not None and (not isinstance(note, str) or len(note) > 256):
                local.append("note 必须是不超过 256 字的文本")
            bill_id = op.get("id")
            if bill_id is None or bill_id == "":
                bill_id = f"bill-{period}-{holding_id}"[:64]
            elif not isinstance(bill_id, str) or not _ID_RE.match(bill_id):
                local.append("id 只能含小写字母、数字、- 和 _（1–64）")
            if not local:
                period_row = _get_period_row(conn, period)
                if period_row is not None and period_row["status"] == "locked":
                    local.append("账期已锁定，只能开调整单")
            if local:
                errors.extend(local)
                changes.append({"op": name, "id": str(op.get("id") or bill_id), "before": None, "after": None})
                continue
            before = conn.execute("SELECT * FROM subscription_cost_bills WHERE id = ?", (bill_id,)).fetchone()
            after = {
                "id": bill_id, "period": period, "holding_id": holding_id,
                "provider_id": holding["provider_id"], "provider_account_ref": holding.get("provider_account_ref") or "",
                "currency": holding.get("currency") or "CNY", "amount_micros": amount, "source": source,
                "invoice_ref": invoice_ref, "note": note or "",
            }
            changes.append({"op": name, "id": bill_id, "before": dict(before) if before else None, "after": after})
            ready.append((name, {**op, "id": bill_id, "amount_micros": amount, "source": source, "invoice_ref": invoice_ref, "note": note or ""}))
        elif name == "cost_adjustment.create":
            allowed = {"op", "id", "period", "target_json", "amount_micros", "currency", "reason"}
            unknown = sorted(set(op) - allowed)
            if unknown:
                errors.append("cost_adjustment.create 有未知字段：" + "、".join(unknown))
                continue
            period = op.get("period")
            target = op.get("target_json", {})
            amount = op.get("amount_micros")
            currency = op.get("currency", "CNY")
            reason = op.get("reason")
            adj_id = op.get("id")
            local = []
            if not subscription_cost.valid_period(period):
                local.append("period 必须是 YYYY-MM")
            if not isinstance(target, dict):
                local.append("target_json 必须是 JSON 对象")
            if isinstance(amount, bool) or not isinstance(amount, int) or amount == 0 or abs(amount) > 10 ** 12:
                local.append("amount_micros 必须是非零整数（绝对值不超过 1e12）")
            if currency not in ("USD", "CNY"):
                local.append("currency 只能是 USD / CNY")
            if not isinstance(reason, str) or not reason.strip() or len(reason) > 256:
                local.append("reason 必填（≤256 字）")
            if adj_id is None or adj_id == "":
                adj_id = f"adj-{period}-{hashlib.sha1((json.dumps(op, sort_keys=True, ensure_ascii=False)).encode()).hexdigest()[:8]}"
            elif not isinstance(adj_id, str) or not _ID_RE.match(adj_id):
                local.append("id 只能含小写字母、数字、- 和 _（1–64）")
            if not local:
                period_row = _get_period_row(conn, period)
                if period_row is None or period_row["status"] != "locked":
                    local.append("只能对已锁定账期开调整单（先锁定账期）")
                if conn.execute("SELECT 1 FROM cost_adjustments WHERE id = ?", (adj_id,)).fetchone():
                    local.append(f"调整单已存在：{adj_id}")
            if local:
                errors.extend(local)
                changes.append({"op": name, "id": str(adj_id), "before": None, "after": None})
                continue
            after = {"id": adj_id, "period": period, "target": target, "amount_micros": amount, "currency": currency, "reason": reason.strip()}
            changes.append({"op": name, "id": adj_id, "before": None, "after": after})
            ready.append((name, {**op, "id": adj_id, "target": target, "amount_micros": amount, "currency": currency, "reason": reason.strip()}))
        elif name == "cost_period.lock":
            allowed = {"op", "period"}
            unknown = sorted(set(op) - allowed)
            if unknown:
                errors.append("cost_period.lock 有未知字段：" + "、".join(unknown))
                continue
            period = op.get("period")
            if not subscription_cost.valid_period(period):
                errors.append("period 必须是 YYYY-MM")
                changes.append({"op": name, "id": str(period), "before": None, "after": None})
                continue
            period_row = _get_period_row(conn, period)
            if period_row is not None and period_row["status"] == "locked":
                errors.append(f"账期已锁定：{period}")
                changes.append({"op": name, "id": period, "before": None, "after": None})
                continue
            changes.append({
                "op": name, "id": period,
                "before": {"period": period, "status": period_row["status"] if period_row else "open"}, "after": {"period": period, "status": "locked"},
            })
            ready.append((name, {"period": period}))
    return changes, ready, errors


def _report(mode: str, change_id: str, changes: list[dict[str, Any]], errors: list[str]) -> dict[str, Any]:
    ok = not errors
    return {
        "ok": ok, "mode": mode, "change_id": change_id, "replayed": False,
        "exit_code": 0 if ok else 2, "changes": changes, "errors": errors, "reload_required": False,
    }


def plan_change(ops: list[Any], change_id: str, admin_db: str | None, registry_db: str | None) -> tuple[int, dict[str, Any] | None, str | None]:
    try:
        conn = _connect_admin(admin_db, readonly=False)
    except SubscriptionError as exc:
        return 4, None, exc.detail
    try:
        try:
            _check_tables(conn)
        except SubscriptionError as exc:
            return 4, None, exc.detail
        try:
            changes, _ready, errors = _validate_ops(conn, ops, mode="plan", change_id=change_id, now_iso=_utc_now())
        except SubscriptionError as exc:
            return 4, None, exc.detail
        except sqlite3.Error:
            return 4, None, "admin_db_unavailable"
        report = _report("plan", change_id, changes, errors)
        return (0 if report["ok"] else 2), report, None
    finally:
        conn.close()


def apply_change(doc: dict[str, Any], admin_db: str | None, registry_db: str | None, usage_db: str | None = None) -> tuple[int, dict[str, Any] | None, str | None]:
    change_id = str(doc.get("change_id") or "")
    ops = doc.get("ops") if isinstance(doc.get("ops"), list) else []
    try:
        conn = _connect_admin(admin_db, readonly=False)
    except SubscriptionError as exc:
        return 4, None, exc.detail
    try:
        try:
            _check_tables(conn)
        except SubscriptionError as exc:
            return 4, None, exc.detail
        try:
            conn.execute("BEGIN IMMEDIATE")
            now_iso = _utc_now()
            changes, ready, errors = _validate_ops(conn, ops, mode="apply", change_id=change_id, now_iso=now_iso)
            if errors:
                conn.execute("ROLLBACK")
                return 2, _report("apply", change_id, changes, errors), None
            actor = str(doc.get("actor") or "admin")
            for op_name, draft in ready:
                if op_name == "subscription_binding.upsert":
                    _replace_scope_bindings(conn, draft["holding_id"], draft["scope_kind"], draft["scope_value"], now_iso)
                elif op_name == "subscription_binding.remove":
                    conn.execute(
                        "DELETE FROM subscription_bindings WHERE holding_id = ? AND scope_kind = ? AND scope_value = ?",
                        (draft["holding_id"], draft["scope_kind"], draft["scope_value"]),
                    )
                elif op_name == "subscription_cost.record":
                    holding = conn.execute(
                        "SELECT provider_id, provider_account_ref, currency FROM billing_plan_holdings WHERE id = ?",
                        (draft["holding_id"],),
                    ).fetchone()
                    if holding is None:
                        raise SubscriptionError("subscription_not_found", 422, "订阅不存在")
                    conn.execute(
                        "INSERT INTO subscription_cost_bills (id, period, holding_id, provider_id, provider_account_ref,"
                        " currency, amount_micros, source, invoice_ref, note, created_at, created_by, change_id, updated_at)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                        " ON CONFLICT(id) DO UPDATE SET amount_micros = excluded.amount_micros,"
                        " source = excluded.source, invoice_ref = excluded.invoice_ref, note = excluded.note,"
                        " updated_at = excluded.updated_at, change_id = excluded.change_id",
                        (
                            draft["id"], draft["period"], draft["holding_id"], holding["provider_id"],
                            holding["provider_account_ref"] or "", holding["currency"] or "CNY",
                            int(draft["amount_micros"]), draft["source"], draft.get("invoice_ref") or "",
                            draft.get("note") or "", now_iso, actor, change_id, now_iso,
                        ),
                    )
                elif op_name == "cost_adjustment.create":
                    conn.execute(
                        "INSERT INTO cost_adjustments (id, period, target_json, amount_micros, currency, reason, created_at, created_by, change_id)"
                        " VALUES (?,?,?,?,?,?,?,?,?)",
                        (
                            draft["id"], draft["period"], json.dumps(draft["target"], ensure_ascii=False),
                            int(draft["amount_micros"]), draft["currency"], draft["reason"], now_iso, actor, change_id,
                        ),
                    )
                elif op_name == "cost_period.lock":
                    period = str(draft["period"])
                    offset = usage_summary.reporting_offset_minutes(registry_db)
                    period_row = _ensure_period_row(conn, period, offset, now_iso)
                    state = _compute_state(
                        conn, usage_db=usage_db, registry_db=registry_db, period=period,
                        offset_minutes=_offset_for_period(registry_db, period_row), persist_usage=True,
                    )
                    _persist_run(conn, period, state, status="locked", now_iso=now_iso, actor=actor)
                    conn.execute(
                        "UPDATE billing_periods SET status = 'locked', locked_at = ?, locked_by = ?, updated_at = ? WHERE period = ?",
                        (now_iso, actor, now_iso, period),
                    )
            report = _report("apply", change_id, changes, [])
            payload = json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
            payload_hash = hashlib.sha256(payload).hexdigest()
            conn.execute(
                "INSERT OR REPLACE INTO pricing_changes (change_id, payload_sha256, ts, actor, source_ip,"
                " reason, ops_json, result, category, scope, detail, changes_json)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    change_id, payload_hash, now_iso, actor, str(doc.get("source_ip") or ""),
                    str(doc.get("reason") or ""), json.dumps(ops, ensure_ascii=False), "applied",
                    "price", None, "", json.dumps(changes, ensure_ascii=False),
                ),
            )
            conn.execute("COMMIT")
            return 0, report, None
        except SubscriptionError as exc:
            conn.execute("ROLLBACK")
            if exc.status == 409:
                return 3, _report("apply", change_id, changes, [exc.detail]), None
            return 2, _report("apply", change_id, changes, [exc.detail]), None
        except sqlite3.Error:
            conn.execute("ROLLBACK")
            return 4, None, "admin_db_unavailable"
    finally:
        conn.close()
