"""订阅生命周期检查（V1.6.6）：自动续期与失效停用。

每日检查订阅实例绑定的上游套餐状态：
- 上游仍返回有效套餐且 auto_renew=true、结束日期临近或已过：按原订阅周期顺延 ends_at；
- 上游明确表示没有有效套餐（no_active_plan / 401 / 403）：标记订阅 status=invalid，
  并停用绑定的接入方与线路；
- 网络超时、解析失败、模板不支持等不确定结果：只记录跳过，不自动停用或改日期。

边界：只通过既有变更通道写库（订阅价格表用 pricing apply，接入方/线路用网关 admin apply），
不直接改登记库；停用线路后调用网关重载。调度默认关闭，设置 SUBSCRIPTION_LIFECYCLE_ENABLED=1 启用。
"""

from __future__ import annotations

import asyncio
import calendar
import hashlib
import json
import logging
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping

from server.pricing import service as pricing_service
from server.subscriptions import service as subscription_service
from server.system import provider_balance
from server.tracking import scheduler as tracking_scheduler

logger = logging.getLogger("agw.subscription_lifecycle")

DEFAULT_DAILY_AT = "04:15"
DEFAULT_RENEW_BEFORE_HOURS = 24
TERM_MONTHS = (1, 3, 12)
# 401/403 可能是上游临时限流或权限抖动，连续多次确认后才停用；明确无套餐立即处理。
AUTH_INACTIVE_CONFIRMATIONS = 3
LIFECYCLE_REAUTH_SCOPE = "subscription_lifecycle"
LIFECYCLE_REAUTH_CONTEXT = "run"
_INACTIVE_STREAKS: dict[str, tuple[str, int]] = {}

_RUN_LOCK = threading.Lock()
_RUNNING = False
_SCHEDULER_TASK: asyncio.Task | None = None
_SCHEDULER_STOP: asyncio.Event | None = None


def _main():
    from server import main

    return main


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _format_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _add_months(value: datetime, months: int) -> datetime:
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def _term_price(price: Mapping[str, Any], months: int) -> int | None:
    if months == 1:
        value = price.get("price_micros")
    else:
        terms = price.get("term_prices") if isinstance(price.get("term_prices"), dict) else {}
        value = terms.get("quarter" if months == 3 else "year")
    return value if isinstance(value, int) and value > 0 else None


def _span_cycles(starts: datetime, ends: datetime, months: int) -> int | None:
    """起止日期是否恰好覆盖 N 个该周期的服务期；返回周期数，不匹配返回 None。"""
    if ends <= starts:
        return None
    days = (ends - starts).total_seconds() / 86400
    approximate = days / (months * 30.4375)
    candidates = {max(1, int(approximate)), max(1, int(approximate) + 1)}
    for cycles in sorted(candidates):
        if abs((_add_months(starts, months * cycles) - ends).total_seconds()) <= 2 * 86400:
            return cycles
    return None


def holding_term_months(holding: Mapping[str, Any]) -> int:
    """从持有实例起止时间推导订阅周期（月）；无法匹配时按支付金额匹配套餐周期，最后退回 1 个月。"""
    starts = _parse_utc(holding.get("starts_at"))
    ends = _parse_utc(holding.get("ends_at"))
    price = holding.get("price_json") if isinstance(holding.get("price_json"), dict) else {}
    paid = holding.get("paid_amount_micros")
    if starts is not None and ends is not None and ends > starts:
        spans = [(months, _span_cycles(starts, ends, months)) for months in TERM_MONTHS]
        spans = [(months, cycles) for months, cycles in spans if cycles is not None]
        if spans:
            if isinstance(paid, int) and paid > 0:
                exact = [months for months, _ in spans if _term_price(price, months) == paid]
                if len(exact) == 1:
                    return exact[0]
                accumulated = [
                    months for months, cycles in spans
                    if _term_price(price, months) is not None and paid == _term_price(price, months) * cycles
                ]
                if accumulated:
                    return max(accumulated)
            # 无法靠金额区分（例如旧持有没有 price_json）时，沿用最接近单一周期的判断
            best: tuple[float, int] | None = None
            for months in TERM_MONTHS:
                delta = abs((_add_months(starts, months) - ends).total_seconds())
                if best is None or delta < best[0]:
                    best = (delta, months)
            if best is not None and best[0] <= 2 * 86400:
                return best[1]
            return max(months for months, _ in spans)
    candidates: list[tuple[int, Any]] = [(1, price.get("price_micros"))]
    term_prices = price.get("term_prices") if isinstance(price.get("term_prices"), dict) else {}
    candidates.extend([(3, term_prices.get("quarter")), (12, term_prices.get("year"))])
    for months, amount in candidates:
        if isinstance(paid, int) and isinstance(amount, int) and paid == amount:
            return months
    return 1


def holding_term_amount(holding: Mapping[str, Any], term_months: int) -> int:
    """推导单个续费周期的固定金额：优先取套餐该周期价格，否则按已覆盖周期数均分已付金额。"""
    price = holding.get("price_json") if isinstance(holding.get("price_json"), dict) else {}
    paid = int(holding.get("paid_amount_micros") or 0)
    if paid <= 0:
        return 0
    base = _term_price(price, term_months)
    if base is not None and paid % base == 0:
        return base
    starts = _parse_utc(holding.get("starts_at"))
    ends = _parse_utc(holding.get("ends_at"))
    cycles = _span_cycles(starts, ends, term_months) if starts is not None and ends is not None else None
    if paid > 0 and cycles and paid % cycles == 0:
        return paid // cycles
    if base is not None:
        return base
    return paid


def renew_window(
    ends_at: str,
    term_months: int,
    now: datetime,
    renew_before_hours: int = DEFAULT_RENEW_BEFORE_HOURS,
) -> tuple[str, int] | None:
    """把结束日期按周期顺延，直到超过 now + 续期窗口；返回（新结束日期, 顺延周期数）。"""
    current = _parse_utc(ends_at)
    if current is None:
        return None
    threshold = now + timedelta(hours=max(0, int(renew_before_hours)))
    months = int(term_months) if int(term_months) in TERM_MONTHS else 1
    cycles = 0
    for _ in range(240):
        if current > threshold:
            return _format_utc(current), cycles
        current = _add_months(current, months)
        cycles += 1
    return None


def renew_ends_at(ends_at: str, term_months: int, now: datetime, renew_before_hours: int = DEFAULT_RENEW_BEFORE_HOURS) -> str | None:
    """把结束日期按周期顺延，直到超过 now + 续期窗口；解析失败返回 None。"""
    plan = renew_window(ends_at, term_months, now, renew_before_hours)
    return plan[0] if plan is not None else None


def classify_balance_result(item: Mapping[str, Any] | None) -> tuple[str, str]:
    """把单接入方余额查询结果归类为 active / inactive / unknown，附简短原因。"""
    if not isinstance(item, Mapping):
        return "unknown", "no_result"
    status = str(item.get("status") or "")
    if status == "unsupported":
        reason = str(item.get("reason") or "unsupported")
        if reason == "no_active_plan":
            return "inactive", reason
        return "unknown", reason
    if status == "ok":
        quota = item.get("quota") if isinstance(item.get("quota"), Mapping) else {}
        pools = quota.get("pools") if isinstance(quota.get("pools"), list) else []
        balance = item.get("balance") if isinstance(item.get("balance"), Mapping) else {}
        items = balance.get("items") if isinstance(balance.get("items"), list) else []
        if pools or items:
            return "active", "ok"
        return "unknown", "empty_quota"
    error = str(item.get("error") or "")
    upstream = item.get("upstream_status")
    if upstream is None:
        upstream = item.get("status") if isinstance(item.get("status"), int) else None
    if error == "key_rejected":
        return "inactive", "key_rejected"
    if error in ("balance_http_error", "http_error") and upstream in (401, 403):
        return "inactive", f"upstream_{upstream}"
    if error:
        return "unknown", error
    return "unknown", "unknown"


def _streak_bucket(reason: str) -> str:
    """把失效原因归并为连续计数键：401 与 403 视为同一「上游认证拒绝」桶。"""
    parts = sorted({part.strip() for part in str(reason or "").split(";") if part.strip()})
    mapped = ["upstream_auth" if part in ("upstream_401", "upstream_403") else part for part in parts]
    return ";".join(sorted(set(mapped))) or "unknown"


def reset_inactive_streaks() -> None:
    """清空进程内连续失效计数（测试隔离与手动重置用）。"""
    _INACTIVE_STREAKS.clear()


def _registry_snapshot(
    registry_db: str | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]] | None:
    """只读登记库，返回 providers(id -> {enabled}) 与 endpoints(id -> {provider_id, enabled})；读取失败返回 None。"""
    if not registry_db:
        return None
    path = Path(registry_db)
    if not path.exists():
        return None
    try:
        uri = path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            provider_cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(providers)").fetchall()}
            endpoint_cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(endpoints)").fetchall()}
            providers: dict[str, dict[str, Any]] = {}
            if "id" in provider_cols:
                enabled_expr = "enabled" if "enabled" in provider_cols else "1"
                for row in conn.execute(f"SELECT id, {enabled_expr} AS enabled FROM providers").fetchall():
                    providers[str(row["id"])] = {"enabled": bool(row["enabled"])}
            endpoints: dict[str, dict[str, Any]] = {}
            if {"id", "provider_id"} <= endpoint_cols:
                enabled_expr = "enabled" if "enabled" in endpoint_cols else "1"
                for row in conn.execute(f"SELECT id, provider_id, {enabled_expr} AS enabled FROM endpoints").fetchall():
                    endpoints[str(row["id"])] = {
                        "provider_id": str(row["provider_id"]),
                        "enabled": bool(row["enabled"]),
                    }
            return providers, endpoints
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError):
        return None


def bound_provider_ids(
    bindings: list[dict[str, Any]],
    endpoints: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    found: list[str] = []
    for binding in bindings:
        kind = binding.get("scope_kind")
        value = str(binding.get("scope_value") or "")
        if not value:
            continue
        provider_id = ""
        if kind == "provider_id":
            provider_id = value
        elif kind == "endpoint_id":
            provider_id = str((endpoints.get(value) or {}).get("provider_id") or "")
        if provider_id and provider_id not in found:
            found.append(provider_id)
    return found


def disable_ops_for_holding(
    bindings: list[dict[str, Any]],
    providers: Mapping[str, Mapping[str, Any]],
    endpoints: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """订阅失效时要停用的接入方与线路：绑定接入方则停用接入方及其全部线路，绑定线路则停用该线路。"""
    provider_ids: list[str] = []
    endpoint_ids: set[str] = set()
    for binding in bindings:
        kind = binding.get("scope_kind")
        value = str(binding.get("scope_value") or "")
        if not value:
            continue
        if kind == "provider_id" and value not in provider_ids:
            provider_ids.append(value)
        elif kind == "endpoint_id":
            endpoint_ids.add(value)
    target_endpoints = set(endpoint_ids)
    for endpoint_id, endpoint in endpoints.items():
        if endpoint.get("provider_id") in provider_ids:
            target_endpoints.add(endpoint_id)
    ops: list[dict[str, Any]] = []
    for provider_id in sorted(provider_ids):
        if provider_id in providers and providers[provider_id].get("enabled"):
            ops.append({"op": "provider.disable", "id": provider_id})
    for endpoint_id in sorted(target_endpoints):
        if endpoint_id in endpoints and endpoints[endpoint_id].get("enabled"):
            ops.append({"op": "endpoint.disable", "id": endpoint_id})
    return ops


def disable_targets_exist(
    bindings: list[dict[str, Any]],
    providers: Mapping[str, Mapping[str, Any]],
    endpoints: Mapping[str, Mapping[str, Any]],
) -> bool:
    """订阅绑定是否指向登记库里仍存在的接入方或线路（即使已经停用，也可能有待重载的变更）。"""
    provider_ids: set[str] = set()
    for binding in bindings:
        kind = binding.get("scope_kind")
        value = str(binding.get("scope_value") or "")
        if not value:
            continue
        if kind == "provider_id" and value in providers:
            return True
        if kind == "endpoint_id" and value in endpoints:
            return True
        if kind == "provider_id":
            provider_ids.add(value)
    if not provider_ids:
        return False
    return any(str(item.get("provider_id") or "") in provider_ids for item in endpoints.values())


async def _maybe_await(value: Any) -> Any:
    if isinstance(value, Awaitable):
        return await value
    return value


def _change_id(prefix: str, *parts: Any) -> str:
    digest = hashlib.sha256(":".join(str(part) for part in parts).encode("utf-8")).hexdigest()[:20]
    return f"{prefix}-{digest}"


def _holding_op(
    holding: Mapping[str, Any],
    *,
    ends_at: Any,
    status: str,
    paid_amount_micros: int | None = None,
) -> dict[str, Any]:
    amount = int(holding.get("paid_amount_micros") or 0) if paid_amount_micros is None else int(paid_amount_micros)
    return {
        "op": "billing_plan_holding.upsert",
        "id": str(holding["id"]),
        "provider_id": str(holding["provider_id"]),
        "plan_id": str(holding["plan_id"]),
        "plan_version": int(holding["plan_version"]),
        "provider_account_ref": str(holding.get("provider_account_ref") or ""),
        "starts_at": str(holding["starts_at"]),
        "ends_at": ends_at,
        "paid_amount_micros": amount,
        "auto_renew": bool(holding.get("auto_renew")),
        "status": status,
        "note": str(holding.get("note") or ""),
    }


async def _default_apply_holding(
    holding: Mapping[str, Any],
    *,
    ends_at: Any,
    status: str,
    admin_db: str | None,
    registry_db: str | None,
    reason: str,
    actor: str = "system:subscription-lifecycle",
    source_ip: str = "system",
    paid_amount_micros: int | None = None,
) -> dict[str, Any]:
    amount = int(holding.get("paid_amount_micros") or 0) if paid_amount_micros is None else int(paid_amount_micros)
    change_id = _change_id("sub-lifecycle", holding["id"], holding.get("ends_at"), ends_at, status, amount)
    doc = {
        "change_id": change_id,
        "actor": actor,
        "reason": reason,
        "source_ip": source_ip,
        "ops": [_holding_op(holding, ends_at=ends_at, status=status, paid_amount_micros=amount)],
    }
    code, report, detail = pricing_service.apply_price_change(doc, admin_db, registry_db)
    ok = code == 0 and isinstance(report, dict) and report.get("ok") is True
    return {"ok": ok, "change_id": change_id, "detail": detail if not ok else None}


async def _default_disable_lines(
    holding: Mapping[str, Any],
    *,
    admin_db: str | None,
    registry_db: str | None,
    actor: str = "system:subscription-lifecycle",
    source_ip: str = "system",
) -> dict[str, Any]:
    main = _main()
    bindings = holding.get("bindings") if isinstance(holding.get("bindings"), list) else []
    snapshot = _registry_snapshot(registry_db)
    if snapshot is None:
        return {"ok": False, "ops_count": 0, "reload_ok": False, "detail": "registry_unavailable"}
    providers, endpoints = snapshot
    ops = disable_ops_for_holding(bindings, providers, endpoints)
    if not ops:
        if not disable_targets_exist(bindings, providers, endpoints):
            return {"ok": True, "ops_count": 0, "reload_ok": True, "detail": None}
        # 上一轮可能已落库但重载失败：登记库已是停用态，再补一次重载，成功后本轮才能标记失效。
        reload_info = await main._gateway_reload()
        reload_ok = bool(reload_info.get("ok"))
        try:
            await main._record_reload(source_ip, reload_info, None, actor=actor)
        except Exception:  # noqa: BLE001
            pass
        return {
            "ok": reload_ok,
            "ops_count": 0,
            "reload_ok": reload_ok,
            "change_id": None,
            "detail": reload_info.get("detail"),
        }
    change_id = _change_id("sub-disable", holding["id"], json.dumps(ops, sort_keys=True))
    doc = {
        "change_id": change_id,
        "actor": actor,
        "reason": f"订阅失效自动停用接入方与线路：{holding['id']}",
        "source_ip": source_ip,
        "ops": ops,
    }
    try:
        code, report, detail, _secret = await main._run_admin(doc, plan_only=False)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "ops_count": len(ops), "reload_ok": False, "detail": f"apply_failed:{type(exc).__name__}"}
    if code != 0 or not isinstance(report, dict) or report.get("ok") is not True:
        errors = report.get("errors") if isinstance(report, dict) else None
        message = "；".join(str(item) for item in errors) if isinstance(errors, list) and errors else (detail or f"exit_code={code}")
        return {"ok": False, "ops_count": len(ops), "reload_ok": False, "detail": str(message)[:300]}
    reload_ok = True
    reload_detail = None
    if report.get("reload_required"):
        reload_info = await main._gateway_reload()
        reload_ok = bool(reload_info.get("ok"))
        reload_detail = reload_info.get("detail")
        try:
            await main._record_reload(source_ip, reload_info, change_id, actor=actor)
        except Exception:  # noqa: BLE001
            pass
    return {
        "ok": reload_ok,
        "ops_count": len(ops),
        "reload_ok": reload_ok,
        "change_id": change_id,
        "detail": reload_detail,
    }


async def _default_query_balances(
    provider_ids: list[str],
    *,
    registry_db: str | None,
    admin_db: str | None,
    gateway_base_url: str,
    admin_token: str,
) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    for start in range(0, len(provider_ids), provider_balance.BATCH_MAX_ITEMS):
        chunk = provider_ids[start : start + provider_balance.BATCH_MAX_ITEMS]
        code, payload = await asyncio.to_thread(
            provider_balance.query_balances,
            chunk,
            True,
            registry_db=registry_db,
            admin_db=admin_db,
            gateway_base_url=gateway_base_url,
            admin_token=admin_token,
        )
        if code != 200 or not isinstance(payload, dict):
            for provider_id in chunk:
                results[provider_id] = {"status": "error", "error": "balance_query_failed"}
            continue
        for item in payload.get("results") or []:
            if isinstance(item, dict) and isinstance(item.get("provider_id"), str):
                results[item["provider_id"]] = item
    return results


async def run_once(
    admin_db: str | None,
    registry_db: str | None,
    *,
    gateway_base_url: str = "",
    admin_token: str = "",
    now: datetime | None = None,
    renew_before_hours: int = DEFAULT_RENEW_BEFORE_HOURS,
    actor: str = "system:subscription-lifecycle",
    source_ip: str = "system",
    query_balances: Callable[..., Any] | None = None,
    apply_holding: Callable[..., Any] | None = None,
    disable_lines: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """执行一轮订阅生命周期检查；返回可序列化报告（供调度日志与手动触发接口使用）。"""
    global _RUNNING
    with _RUN_LOCK:
        if _RUNNING:
            return {"ok": True, "status": "busy", "checked": 0, "renewed": 0, "invalidated": 0}
        _RUNNING = True
    try:
        return await _run_once_unlocked(
            admin_db,
            registry_db,
            gateway_base_url=gateway_base_url,
            admin_token=admin_token,
            now=now,
            renew_before_hours=renew_before_hours,
            actor=actor,
            source_ip=source_ip,
            query_balances=query_balances,
            apply_holding=apply_holding,
            disable_lines=disable_lines,
        )
    finally:
        with _RUN_LOCK:
            _RUNNING = False


async def _run_once_unlocked(
    admin_db: str | None,
    registry_db: str | None,
    *,
    gateway_base_url: str,
    admin_token: str,
    now: datetime | None,
    renew_before_hours: int,
    actor: str,
    source_ip: str,
    query_balances: Callable[..., Any] | None,
    apply_holding: Callable[..., Any] | None,
    disable_lines: Callable[..., Any] | None,
) -> dict[str, Any]:
    at = (now or _utc_now()).astimezone(timezone.utc)
    now_iso = _format_utc(at)
    try:
        holdings = subscription_service.list_subscriptions(
            admin_db, registry_db, now=at.timestamp()
        )
    except subscription_service.SubscriptionError as exc:
        return {
            "ok": False, "status": "failed", "checked": 0, "renewed": 0, "invalidated": 0,
            "skipped": 0, "failed": 1, "actions": [], "detail": exc.detail, "sampled_at": now_iso,
        }
    snapshot = _registry_snapshot(registry_db)
    if snapshot is None:
        return {
            "ok": False, "status": "failed", "checked": 0, "renewed": 0, "invalidated": 0,
            "skipped": 0, "failed": 1, "actions": [], "detail": "registry_unavailable", "sampled_at": now_iso,
        }
    providers, endpoints = snapshot
    candidates: list[dict[str, Any]] = []
    provider_to_holdings: dict[str, list[str]] = {}
    for holding in holdings:
        if str(holding.get("status") or "active") != "active":
            continue
        if str(holding.get("effective_state") or "") not in ("active", "expired"):
            continue
        bindings = holding.get("bindings") if isinstance(holding.get("bindings"), list) else []
        provider_ids = bound_provider_ids(bindings, endpoints)
        if not provider_ids:
            # 绑定到组织 / 虚拟密钥或尚未绑定的订阅，仍按持有实例的服务商检查上游套餐状态
            fallback_provider = str(holding.get("provider_id") or "")
            if fallback_provider in providers:
                provider_ids = [fallback_provider]
        if not provider_ids:
            continue
        candidates.append(holding)
        for provider_id in provider_ids:
            provider_to_holdings.setdefault(provider_id, []).append(str(holding["id"]))
    all_providers = sorted(provider_to_holdings)
    if query_balances is None:
        balance_map = await _default_query_balances(
            all_providers,
            registry_db=registry_db,
            admin_db=admin_db,
            gateway_base_url=gateway_base_url,
            admin_token=admin_token,
        )
    else:
        raw_map = await _maybe_await(query_balances(all_providers))
        balance_map = raw_map if isinstance(raw_map, dict) else {}
    apply_fn = apply_holding or _default_apply_holding
    disable_fn = disable_lines or _default_disable_lines

    actions: list[dict[str, Any]] = []
    renewed = invalidated = skipped = failed = 0
    for holding in candidates:
        holding_id = str(holding["id"])
        bindings = holding.get("bindings") if isinstance(holding.get("bindings"), list) else []
        provider_ids = bound_provider_ids(bindings, endpoints)
        if not provider_ids:
            fallback_provider = str(holding.get("provider_id") or "")
            if fallback_provider in providers:
                provider_ids = [fallback_provider]
        verdicts = [classify_balance_result(balance_map.get(provider_id)) for provider_id in provider_ids]
        if any(verdict == "active" for verdict, _ in verdicts):
            verdict, reason = "active", "ok"
        elif verdicts and all(verdict == "inactive" for verdict, _ in verdicts):
            verdict, reason = "inactive", ";".join(sorted({why for _, why in verdicts}))
        else:
            verdict, reason = "unknown", ";".join(sorted({why for _, why in verdicts}))

        if verdict == "inactive":
            bucket = _streak_bucket(reason)
            required = 1 if "no_active_plan" in bucket else AUTH_INACTIVE_CONFIRMATIONS
            previous_reason, previous_count = _INACTIVE_STREAKS.get(holding_id, ("", 0))
            count = previous_count + 1 if previous_reason == bucket else 1
            _INACTIVE_STREAKS[holding_id] = (bucket, count)
            if count < required:
                skipped += 1
                actions.append({
                    "holding_id": holding_id, "action": "skipped",
                    "reason": f"{reason};confirm_{count}/{required}",
                })
                continue
            disable_result = await _maybe_await(disable_fn(
                holding, admin_db=admin_db, registry_db=registry_db, actor=actor, source_ip=source_ip,
            ))
            if not (isinstance(disable_result, dict) and disable_result.get("ok")):
                failed += 1
                actions.append({
                    "holding_id": holding_id, "action": "disable_failed", "reason": reason,
                    "detail": (disable_result or {}).get("detail") if isinstance(disable_result, dict) else None,
                })
                continue
            result = await _maybe_await(apply_fn(
                holding,
                ends_at=holding.get("ends_at"),
                status="invalid",
                admin_db=admin_db,
                registry_db=registry_db,
                reason=f"订阅失效：{reason}",
                actor=actor,
                source_ip=source_ip,
            ))
            if isinstance(result, dict) and result.get("ok"):
                invalidated += 1
                _INACTIVE_STREAKS.pop(holding_id, None)
                actions.append({
                    "holding_id": holding_id, "action": "invalidated", "reason": reason,
                    "disabled_ops": int(disable_result.get("ops_count") or 0),
                    "change_id": result.get("change_id"),
                })
            else:
                failed += 1
                actions.append({
                    "holding_id": holding_id, "action": "invalidate_failed", "reason": reason,
                    "detail": (result or {}).get("detail") if isinstance(result, dict) else None,
                })
            continue

        _INACTIVE_STREAKS.pop(holding_id, None)
        if verdict != "active":
            skipped += 1
            actions.append({"holding_id": holding_id, "action": "skipped", "reason": reason})
            continue

        ends_at = holding.get("ends_at")
        auto_renew = bool(holding.get("auto_renew"))
        if not auto_renew or not isinstance(ends_at, str) or not ends_at.strip():
            skipped += 1
            actions.append({
                "holding_id": holding_id, "action": "skipped",
                "reason": "auto_renew_disabled" if not auto_renew else "no_end_date",
            })
            continue
        ends_dt = _parse_utc(ends_at)
        threshold = at + timedelta(hours=max(0, int(renew_before_hours)))
        if ends_dt is None:
            skipped += 1
            actions.append({"holding_id": holding_id, "action": "skipped", "reason": "invalid_end_date"})
            continue
        if ends_dt > threshold:
            skipped += 1
            actions.append({"holding_id": holding_id, "action": "skipped", "reason": "not_due"})
            continue
        term_months = holding_term_months(holding)
        renewal = renew_window(ends_at, term_months, at, renew_before_hours)
        if renewal is None:
            failed += 1
            actions.append({"holding_id": holding_id, "action": "renew_failed", "reason": "date_overflow"})
            continue
        new_ends, added_cycles = renewal
        old_paid = int(holding.get("paid_amount_micros") or 0)
        term_amount = holding_term_amount(holding, term_months)
        new_paid = old_paid + term_amount * added_cycles
        result = await _maybe_await(apply_fn(
            holding,
            ends_at=new_ends,
            status=str(holding.get("status") or "active"),
            admin_db=admin_db,
            registry_db=registry_db,
            reason=f"自动续费：{ends_at} -> {new_ends}（{term_months} 个月）",
            actor=actor,
            source_ip=source_ip,
            paid_amount_micros=new_paid,
        ))
        if isinstance(result, dict) and result.get("ok"):
            renewed += 1
            actions.append({
                "holding_id": holding_id, "action": "renewed",
                "from": ends_at, "to": new_ends, "term_months": term_months,
                "cycles": added_cycles, "paid_amount_micros": new_paid,
                "change_id": result.get("change_id"),
            })
        else:
            failed += 1
            actions.append({
                "holding_id": holding_id, "action": "renew_failed", "reason": "apply_failed",
                "detail": (result or {}).get("detail") if isinstance(result, dict) else None,
            })

    return {
        "ok": True,
        "status": "done",
        "sampled_at": now_iso,
        "checked": len(candidates),
        "renewed": renewed,
        "invalidated": invalidated,
        "skipped": skipped,
        "failed": failed,
        "actions": actions,
    }


# ── 每日调度（默认关闭，SUBSCRIPTION_LIFECYCLE_ENABLED=1 启用）────────────────

def enabled_from_env(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return str(source.get("SUBSCRIPTION_LIFECYCLE_ENABLED", "") or "").strip().lower() in ("1", "true", "yes", "on")


def daily_at_from_env(env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    raw = str(source.get("SUBSCRIPTION_LIFECYCLE_DAILY_AT", "") or "").strip()
    value = raw or DEFAULT_DAILY_AT
    tracking_scheduler.parse_daily_at(value)
    return value


def renew_before_hours_from_env(env: Mapping[str, str] | None = None) -> int:
    source = os.environ if env is None else env
    raw = str(source.get("SUBSCRIPTION_RENEW_BEFORE_HOURS", "") or "").strip()
    if not raw:
        return DEFAULT_RENEW_BEFORE_HOURS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_RENEW_BEFORE_HOURS
    return value if 0 <= value <= 24 * 30 else DEFAULT_RENEW_BEFORE_HOURS


async def _scheduler_loop(
    stop_event: asyncio.Event,
    *,
    daily_at: str,
    offset_minutes: int,
    interval_seconds: float,
    renew_before_hours: int,
) -> None:
    main = _main()
    last_slot: datetime | None = None
    while not stop_event.is_set():
        try:
            now = _utc_now()
            slot = tracking_scheduler.scheduled_slot_today(now, daily_at, offset_minutes)
            if slot is not None and (last_slot is None or slot > last_slot):
                result = await run_once(
                    main.ADMIN_DB,
                    main.REGISTRY_DB,
                    gateway_base_url=main.GATEWAY_BASE_URL,
                    admin_token=main.GATEWAY_ADMIN_TOKEN,
                    renew_before_hours=renew_before_hours,
                )
                if result.get("status") != "busy":
                    last_slot = slot
                logger.info(
                    "subscription.lifecycle run status=%s checked=%s renewed=%s invalidated=%s failed=%s",
                    result.get("status"), result.get("checked"), result.get("renewed"),
                    result.get("invalidated"), result.get("failed"),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("subscription.lifecycle tick failed error=%s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        except asyncio.TimeoutError:
            continue


async def start_subscription_lifecycle_scheduler(
    *,
    interval_seconds: float = 30.0,
) -> bool:
    main = _main()
    global _SCHEDULER_TASK, _SCHEDULER_STOP
    if _SCHEDULER_TASK is not None and not _SCHEDULER_TASK.done():
        return False
    if not enabled_from_env():
        return False
    try:
        daily_at = daily_at_from_env()
    except tracking_scheduler.TrackingConfigError as exc:
        logger.warning("subscription.lifecycle disabled invalid_config=%s", exc)
        return False
    offset_minutes = main.tracking_timezone_offset_minutes()
    renew_before_hours = renew_before_hours_from_env()
    try:
        interval = float(interval_seconds)
    except (TypeError, ValueError):
        interval = 30.0
    if interval <= 0:
        interval = 30.0
    stop_event = asyncio.Event()
    _SCHEDULER_STOP = stop_event
    _SCHEDULER_TASK = asyncio.create_task(
        _scheduler_loop(
            stop_event,
            daily_at=daily_at,
            offset_minutes=offset_minutes,
            interval_seconds=interval,
            renew_before_hours=renew_before_hours,
        )
    )
    logger.info(
        "subscription.lifecycle started daily_at=%s renew_before_hours=%s interval_seconds=%s",
        daily_at, renew_before_hours, interval,
    )
    return True


async def stop_subscription_lifecycle_scheduler() -> None:
    main = _main()
    global _SCHEDULER_TASK, _SCHEDULER_STOP
    task = _SCHEDULER_TASK
    stop_event = _SCHEDULER_STOP
    _SCHEDULER_TASK = None
    _SCHEDULER_STOP = None
    if stop_event is not None:
        stop_event.set()
    if task is None or task.done():
        return
    try:
        await asyncio.wait_for(task, timeout=5.0)
    except asyncio.TimeoutError:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    except asyncio.CancelledError:
        pass
    except Exception as exc:  # noqa: BLE001
        main.logger.warning("subscription.lifecycle stop error=%s", type(exc).__name__)
