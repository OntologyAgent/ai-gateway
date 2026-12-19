"""积分包与积分账本（V1.2 WP3）：目录配置校验、购买/退款规则与只追加账本重放（纯函数）。

- 目录存储：ADMIN_DB v5 的 provider_credit_packs；账本存储：provider_credit_ledger（只追加）。
- 纯计算：不读库、不写库、不访问网络或时钟；时间统一使用归一后的 UTC 字符串。
- 账本扣减顺序固定：适用范围更窄 → 优先级更高 → 到期更早 → 成本基础 → 创建时间（再按 id）。
- 有效期：never_expires 或按 days / months 从购买时刻起算（UTC 日历月，月末取当月最后一天）。
"""

from __future__ import annotations

import calendar
from datetime import datetime, timedelta, timezone
from typing import Any

PACK_KINDS = ("pack", "balance_topup", "extra_usage")
ENTRY_TYPES = ("topup", "grant", "deduct", "expire", "refund", "adjust")
CREDIT_MODES = ("fixed", "api_price")
SCOPE_KEYS = ("provider_id", "model", "application_id", "product_line")
MAX_AMOUNT_MICROS = 10 ** 12
MAX_CREDITS = 10 ** 15
MAX_JSON_BYTES = 64 * 1024
MAX_NAME_CHARS = 128
MAX_NOTE_CHARS = 256
MAX_LABEL_CHARS = 64
MAX_COST_BASIS_CHARS = 32
MAX_PRIORITY_ABS = 100_000
_PRICE_KEYS = frozenset({"price_micros"})
_CREDITS_KEYS = frozenset({"mode", "credits"})
_VALIDITY_KEYS = frozenset({"never_expires", "days", "months"})
_LIMITS_KEYS = frozenset({
    "min_amount_micros", "max_amount_micros", "daily_amount_limit_micros",
    "balance_cap_micros", "max_purchases_per_day", "max_purchases_per_month",
})
_ELIGIBILITY_KEYS = frozenset({"requires_active_plan", "usable_only_with_active_plan"})
_APPLICATION_KEYS = frozenset({"priority", "exempt_overage", "auto_deduct"})
_REFUND_KEYS = frozenset({"refundable", "unused_only", "before_expiry_only"})


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _has_control(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _unknown_keys(obj: dict[str, Any], allowed: frozenset[str]) -> list[str]:
    unknown = sorted(set(obj.keys()) - allowed)
    if unknown:
        return ["有未知字段：" + "、".join(str(key) for key in unknown)]
    return []


def validate_price(price: Any) -> list[str]:
    if not isinstance(price, dict):
        return ["price_json 必须是 JSON 对象"]
    errors = _unknown_keys(price, _PRICE_KEYS)
    if "price_micros" in price:
        value = price["price_micros"]
        if not _is_int(value):
            errors.append("price_json.price_micros 必须是整数（1e-6 原币）")
        elif value < 0 or value > MAX_AMOUNT_MICROS:
            errors.append(f"price_json.price_micros 超出范围 0–{MAX_AMOUNT_MICROS}")
    return errors


def validate_credits(credits: Any, kind: str | None = None) -> list[str]:
    if not isinstance(credits, dict):
        return ["credits_json 必须是 JSON 对象"]
    errors = _unknown_keys(credits, _CREDITS_KEYS)
    mode = credits.get("mode", "fixed")
    if not isinstance(mode, str) or mode not in CREDIT_MODES:
        errors.append("credits_json.mode 只能是 fixed / api_price")
    elif kind and kind != "pack" and mode != "api_price":
        errors.append("非 pack 类型只能用 api_price 折算")
    if mode == "fixed":
        value = credits.get("credits")
        if not _is_int(value) or value <= 0:
            errors.append("credits_json.credits 必须是正整数（fixed 模式必填）")
        elif value > MAX_CREDITS:
            errors.append(f"credits_json.credits 超出上限 {MAX_CREDITS}")
    elif mode == "api_price":
        if "credits" in credits:
            errors.append("credits_json：api_price 模式不能同时填写 credits")
    return errors


def validate_validity(validity: Any) -> list[str]:
    if not isinstance(validity, dict):
        return ["validity_json 必须是 JSON 对象"]
    errors = _unknown_keys(validity, _VALIDITY_KEYS)
    never = validity.get("never_expires")
    if "never_expires" in validity and not isinstance(never, bool):
        errors.append("validity_json.never_expires 必须是布尔值")
    has_days = "days" in validity
    has_months = "months" in validity
    if never is True:
        if has_days or has_months:
            errors.append("validity_json：never_expires 为 true 时不能再填 days / months")
    elif never is False:
        if not has_days and not has_months:
            errors.append("validity_json 需要 never_expires: true 或 days / months 之一")
        if has_days and has_months:
            errors.append("validity_json：days 与 months 只能填一个")
    else:
        if not has_days and not has_months:
            errors.append("validity_json 需要 never_expires: true 或 days / months 之一")
        if has_days and has_months:
            errors.append("validity_json：days 与 months 只能填一个")
    if has_days:
        value = validity["days"]
        if not _is_int(value) or value < 1 or value > 36_500:
            errors.append("validity_json.days 必须是 1–36500 的整数")
    if has_months:
        value = validity["months"]
        if not _is_int(value) or value < 1 or value > 1_200:
            errors.append("validity_json.months 必须是 1–1200 的整数")
    return errors


def validate_limits(limits: Any) -> list[str]:
    if not isinstance(limits, dict):
        return ["limits_json 必须是 JSON 对象"]
    errors = _unknown_keys(limits, _LIMITS_KEYS)
    for key in ("min_amount_micros", "max_amount_micros", "daily_amount_limit_micros", "balance_cap_micros"):
        if key not in limits:
            continue
        value = limits[key]
        if not _is_int(value):
            errors.append(f"limits_json.{key} 必须是整数（1e-6 原币）")
        elif value < 0 or value > MAX_AMOUNT_MICROS:
            errors.append(f"limits_json.{key} 超出范围 0–{MAX_AMOUNT_MICROS}")
    low = limits.get("min_amount_micros")
    high = limits.get("max_amount_micros")
    if _is_int(low) and _is_int(high) and high < low:
        errors.append("limits_json.max_amount_micros 不能小于 min_amount_micros")
    for key in ("max_purchases_per_day", "max_purchases_per_month"):
        if key not in limits:
            continue
        value = limits[key]
        if not _is_int(value) or value < 0 or value > 10_000:
            errors.append(f"limits_json.{key} 必须是 0–10000 的整数")
    return errors


def validate_eligibility(eligibility: Any) -> list[str]:
    if not isinstance(eligibility, dict):
        return ["eligibility_json 必须是 JSON 对象"]
    errors = _unknown_keys(eligibility, _ELIGIBILITY_KEYS)
    for key in _ELIGIBILITY_KEYS:
        if key in eligibility and not isinstance(eligibility[key], bool):
            errors.append(f"eligibility_json.{key} 必须是布尔值")
    return errors


def validate_application(application: Any) -> list[str]:
    if not isinstance(application, dict):
        return ["application_json 必须是 JSON 对象"]
    errors = _unknown_keys(application, _APPLICATION_KEYS)
    if "priority" in application:
        value = application["priority"]
        if not _is_int(value) or abs(value) > MAX_PRIORITY_ABS:
            errors.append(f"application_json.priority 必须是 -{MAX_PRIORITY_ABS} 到 {MAX_PRIORITY_ABS} 的整数")
    for key in ("exempt_overage", "auto_deduct"):
        if key in application and not isinstance(application[key], bool):
            errors.append(f"application_json.{key} 必须是布尔值")
    return errors


def validate_refund(refund: Any) -> list[str]:
    if not isinstance(refund, dict):
        return ["refund_json 必须是 JSON 对象"]
    errors = _unknown_keys(refund, _REFUND_KEYS)
    for key in _REFUND_KEYS:
        if key in refund and not isinstance(refund[key], bool):
            errors.append(f"refund_json.{key} 必须是布尔值")
    return errors


def validate_scope(scope: Any) -> list[str]:
    if not isinstance(scope, dict):
        return ["scope_json 必须是 JSON 对象"]
    errors: list[str] = []
    unknown = sorted(set(scope.keys()) - set(SCOPE_KEYS))
    if unknown:
        errors.append("scope_json 有未知字段：" + "、".join(str(key) for key in unknown))
    for key, value in scope.items():
        if key not in SCOPE_KEYS:
            continue
        if not isinstance(value, str) or len(value) > MAX_LABEL_CHARS or _has_control(value):
            errors.append(f"scope_json.{key} 必须是不含控制字符的文本（最长 {MAX_LABEL_CHARS} 字）")
    return errors


def _parse_utc(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_expires_at(validity: dict[str, Any], purchased_at: str) -> str | None:
    """按目录有效期计算到期时间；never_expires 返回 None。"""
    if validity.get("never_expires") is True:
        return None
    start = _parse_utc(purchased_at)
    if "days" in validity:
        return _format_utc(start + timedelta(days=int(validity["days"])))
    if "months" in validity:
        months = int(validity["months"])
        total = start.month - 1 + months
        year = start.year + total // 12
        month = total % 12 + 1
        day = min(start.day, calendar.monthrange(year, month)[1])
        return _format_utc(start.replace(year=year, month=month, day=day))
    raise ValueError("validity 缺少 never_expires / days / months")


def pack_credits(credits: dict[str, Any], amount_micros: int | None) -> tuple[int | None, str | None]:
    """一次购买得到的积分：fixed 取目录面额；api_price 按支付金额 1:1（1e-6 原币 = 1 积分）。"""
    mode = credits.get("mode", "fixed")
    if mode == "fixed":
        return int(credits.get("credits") or 0), None
    if amount_micros is None:
        return None, "api_price 模式需要提供购买金额"
    return int(amount_micros), None


def validate_purchase(
    pack: dict[str, Any],
    *,
    amount_micros: int | None,
    purchased_at: str,
    purchases_today: int = 0,
    amount_today_micros: int = 0,
    purchases_this_month: int = 0,
    current_balance_credits: int = 0,
    has_active_plan: bool = False,
) -> tuple[dict[str, Any] | None, list[str]]:
    """校验一次积分包 / 充值 / 额外用量购买，返回购买结果摘要与错误列表。"""
    errors: list[str] = []
    price = pack.get("price_json") or {}
    credits_cfg = pack.get("credits_json") or {}
    validity = pack.get("validity_json") or {}
    limits = pack.get("limits_json") or {}
    eligibility = pack.get("eligibility_json") or {}
    mode = credits_cfg.get("mode", "fixed")
    if amount_micros is None:
        amount = int(price.get("price_micros") or 0)
    else:
        if not _is_int(amount_micros) or amount_micros < 0 or amount_micros > MAX_AMOUNT_MICROS:
            errors.append("购买金额必须是非负整数（1e-6 原币）")
            amount = None
        else:
            amount = int(amount_micros)
    if mode == "api_price" and (amount is None or amount <= 0):
        if amount is not None:
            errors.append("api_price 模式的购买金额必须大于 0")
    if eligibility.get("requires_active_plan") is True and not has_active_plan:
        errors.append("该积分包需要有效套餐（订阅过期后需重新开通才能充值）")
    if amount is not None:
        low = limits.get("min_amount_micros")
        if _is_int(low) and amount < low:
            errors.append(f"单次购买金额低于最低额 {low}（1e-6 原币）")
        high = limits.get("max_amount_micros")
        if _is_int(high) and amount > high:
            errors.append(f"单次购买金额超过上限 {high}（1e-6 原币）")
        daily_cap = limits.get("daily_amount_limit_micros")
        if _is_int(daily_cap) and int(amount_today_micros) + amount > daily_cap:
            errors.append(f"超过每日累计购买上限 {daily_cap}（1e-6 原币）")
    max_day = limits.get("max_purchases_per_day")
    if _is_int(max_day) and int(purchases_today) >= max_day:
        errors.append(f"今日购买次数已达上限 {max_day} 次")
    max_month = limits.get("max_purchases_per_month")
    if _is_int(max_month) and int(purchases_this_month) >= max_month:
        errors.append(f"本自然月购买次数已达上限 {max_month} 个")
    credits_added = None
    if amount is not None:
        credits_added, credit_err = pack_credits(credits_cfg, amount)
        if credit_err:
            errors.append(credit_err)
        elif credits_added is not None:
            cap = limits.get("balance_cap_micros")
            if _is_int(cap) and int(current_balance_credits) + credits_added > cap:
                errors.append(f"超过余额上限 {cap}（当前余额 {current_balance_credits}）")
    expires_at = None
    try:
        expires_at = compute_expires_at(validity, purchased_at)
    except (ValueError, KeyError):
        errors.append("validity_json 无法计算到期时间")
    if errors or amount is None or credits_added is None:
        return None, errors
    return {
        "amount_micros": amount,
        "credits": credits_added,
        "currency": pack.get("currency") or "USD",
        "expires_at": expires_at,
        "requires_active_plan": bool(eligibility.get("requires_active_plan")),
        "exempt_overage": bool((pack.get("application_json") or {}).get("exempt_overage")),
    }, []


def validate_refund_pack(
    pack: dict[str, Any],
    *,
    remaining_credits: int,
    total_credits: int,
    at: str,
    expires_at: str | None,
) -> list[str]:
    """退款规则：可退性、是否完全未使用、是否在有效期内。"""
    refund = pack.get("refund_json") or {}
    if refund.get("refundable") is not True:
        return ["该积分包不可退款"]
    errors: list[str] = []
    if refund.get("unused_only") is True and remaining_credits < total_credits:
        errors.append("仅完全未使用的积分包可退款")
    if refund.get("before_expiry_only") is True and expires_at is not None and expires_at <= at:
        errors.append("已过期的积分包不能退款")
    if remaining_credits <= 0:
        errors.append("没有可退积分")
    return errors


def scope_specificity(scope: dict[str, Any] | None) -> int:
    if not isinstance(scope, dict):
        return 0
    return sum(1 for key in SCOPE_KEYS if scope.get(key))


def scope_matches(scope: dict[str, Any] | None, context: dict[str, Any] | None) -> bool:
    if not isinstance(scope, dict):
        return True
    ctx = context or {}
    for key in SCOPE_KEYS:
        expected = scope.get(key)
        if expected:
            if str(ctx.get(key) or "") != str(expected):
                return False
    return True


def _lot_sort_key(lot: dict[str, Any]) -> tuple:
    expires = lot.get("expires_at")
    return (
        -scope_specificity(lot.get("scope_json")),
        -int(lot.get("priority") or 0),
        (1, "") if not expires else (0, str(expires)),
        str(lot.get("cost_basis") or ""),
        str(lot.get("created_at") or ""),
        int(lot.get("entry_id") or 0),
    )


def _entry_time(entry: dict[str, Any], fallback: str) -> str:
    return str(entry.get("effective_from") or entry.get("created_at") or fallback)


def _build_lots(entries: list[dict[str, Any]], at: str) -> tuple[list[dict[str, Any]], int]:
    """按事件顺序重放：正条目建批次，负条目消耗批次；返回（批次, 未消化负数）。"""
    lots: list[dict[str, Any]] = []
    unapplied = 0
    ordered = sorted(
        (item for item in entries if isinstance(item, dict)),
        key=lambda item: int(item.get("id") or 0),
    )
    for entry in ordered:
        entry_time = _entry_time(entry, at)
        if entry_time > at:
            continue
        credits = int(entry.get("credits") or 0)
        entry_type = str(entry.get("entry_type") or "")
        provider = str(entry.get("provider_id") or "")
        wallet = str(entry.get("wallet_id") or "")
        if credits == 0:
            continue
        if credits > 0 and entry_type in ("topup", "grant", "adjust"):
            lots.append({
                "entry_id": int(entry.get("id") or 0),
                "provider_id": provider,
                "wallet_id": wallet,
                "source_kind": entry.get("source_kind"),
                "source_id": entry.get("source_id"),
                "source_version": entry.get("source_version"),
                "total_credits": credits,
                "credits_remaining": credits,
                "expires_at": entry.get("expires_at") or None,
                "priority": int(entry.get("priority") or 0),
                "scope_json": entry.get("scope_json") or {},
                "cost_basis": entry.get("cost_basis"),
                "created_at": entry.get("created_at") or entry_time,
            })
            continue
        need = -credits
        if entry_type == "expire":
            candidates = [
                lot for lot in lots
                if lot["provider_id"] == provider and lot["wallet_id"] == wallet
                and lot["credits_remaining"] > 0
                and lot["expires_at"] is not None and str(lot["expires_at"]) <= entry_time
            ]
        else:
            candidates = [
                lot for lot in lots
                if lot["provider_id"] == provider and lot["wallet_id"] == wallet
                and lot["credits_remaining"] > 0
                and (lot["expires_at"] is None or str(lot["expires_at"]) > entry_time)
            ]
        candidates.sort(key=_lot_sort_key)
        for lot in candidates:
            if need <= 0:
                break
            take = min(lot["credits_remaining"], need)
            lot["credits_remaining"] -= take
            need -= take
        unapplied += need
    return lots, unapplied


def replay_ledger(entries: list[dict[str, Any]], at: str) -> dict[str, Any]:
    """重算余额快照：返回各（服务商, 钱包）可用 / 已过期积分与批次明细。"""
    lots, unapplied = _build_lots(entries, at)
    balances: dict[tuple[str, str], dict[str, Any]] = {}
    lot_rows: list[dict[str, Any]] = []
    for lot in lots:
        key = (lot["provider_id"], lot["wallet_id"])
        bucket = balances.setdefault(
            key,
            {"provider_id": key[0], "wallet_id": key[1], "available_credits": 0, "expired_credits": 0},
        )
        expired = lot["expires_at"] is not None and str(lot["expires_at"]) <= at
        if expired:
            bucket["expired_credits"] += lot["credits_remaining"]
        else:
            bucket["available_credits"] += lot["credits_remaining"]
        lot_rows.append({
            **lot,
            "expired": expired,
        })
    return {
        "balances": [balances[key] for key in sorted(balances)],
        "lots": lot_rows,
        "unapplied_credits": unapplied,
    }


def plan_credit_deduction(
    entries: list[dict[str, Any]],
    *,
    provider_id: str,
    wallet_id: str,
    credits_needed: int,
    context: dict[str, Any] | None,
    at: str,
) -> dict[str, Any]:
    """按固定顺序规划一次积分扣减（不写库）：返回分配路径、覆盖与缺口、前后余额。"""
    if not _is_int(credits_needed) or credits_needed < 0:
        raise ValueError("credits_needed 必须是非负整数")
    replay = replay_ledger(entries, at)
    wallet_before = next(
        (
            item for item in replay["balances"]
            if item["provider_id"] == provider_id and item["wallet_id"] == wallet_id
        ),
        {"provider_id": provider_id, "wallet_id": wallet_id, "available_credits": 0, "expired_credits": 0},
    )
    lots = [
        lot for lot in replay["lots"]
        if lot["provider_id"] == provider_id and lot["wallet_id"] == wallet_id
        and not lot["expired"] and lot["credits_remaining"] > 0
        and scope_matches(lot["scope_json"], context)
    ]
    lots.sort(key=_lot_sort_key)
    need = credits_needed
    allocations: list[dict[str, Any]] = []
    for lot in lots:
        if need <= 0:
            break
        take = min(lot["credits_remaining"], need)
        need -= take
        allocations.append({
            "entry_id": lot["entry_id"],
            "source_kind": lot["source_kind"],
            "source_id": lot["source_id"],
            "source_version": lot["source_version"],
            "credits": take,
            "expires_at": lot["expires_at"],
            "priority": lot["priority"],
            "scope_json": lot["scope_json"],
            "cost_basis": lot["cost_basis"],
        })
    covered = credits_needed - need
    wallet_after = {
        **wallet_before,
        "available_credits": wallet_before["available_credits"] - covered,
    }
    trace: list[dict[str, Any]] = [
        {"step": "wallet", "provider_id": provider_id, "wallet_id": wallet_id,
         "available_credits": wallet_before["available_credits"], "expired_credits": wallet_before["expired_credits"]},
    ]
    for item in allocations:
        trace.append({
            "step": "allocate", "entry_id": item["entry_id"], "credits": item["credits"],
            "source_kind": item["source_kind"], "source_id": item["source_id"],
            "expires_at": item["expires_at"], "priority": item["priority"],
        })
    trace.append({"step": "result", "needed": credits_needed, "covered": covered, "shortfall": need,
                  "available_after": wallet_after["available_credits"]})
    return {
        "needed": credits_needed,
        "allocated": allocations,
        "covered": covered,
        "shortfall": need,
        "balances_before": {
            "provider_id": provider_id,
            "wallet_id": wallet_id,
            "available_credits": wallet_before["available_credits"],
            "expired_credits": wallet_before["expired_credits"],
        },
        "balances_after": wallet_after,
        "trace": trace,
    }
