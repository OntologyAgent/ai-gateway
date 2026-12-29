"""订阅成本分摊纯函数（M5.17）：不读库、不写库、不访问时钟/网络。

覆盖：账期与统计日归期、持有固定费按服务期摊销、积分/回退权重计算、最大余数法分摊、
参考单位 token 单价。所有金额为整数 micros（原币 1e-6），金额计算不使用浮点。
"""

from __future__ import annotations

import calendar
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from typing import Any

PERIOD_RE_LEN = 7


def round_half_up(numerator: int, denominator: int) -> int:
    """非负有理数四舍五入到整数。"""
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    if numerator <= 0:
        return 0
    return (numerator * 2 + denominator) // (2 * denominator)


def parse_iso_utc(value: Any) -> datetime | None:
    """解析 RFC 3339 带时区时间到 UTC datetime；不合法返回 None。"""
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


def format_utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def valid_period(period: Any) -> bool:
    if not isinstance(period, str) or len(period) != PERIOD_RE_LEN or period[4] != "-":
        return False
    try:
        year = int(period[:4])
        month = int(period[5:])
    except ValueError:
        return False
    return 1970 <= year <= 9999 and 1 <= month <= 12


def period_bounds_utc(period: str, offset_minutes: int = 0) -> tuple[str, str]:
    """统计时区自然月 [起, 止) 对应的 UTC RFC 3339 边界。"""
    if not valid_period(period):
        raise ValueError("invalid period")
    year = int(period[:4])
    month = int(period[5:])
    tz = timezone(timedelta(minutes=int(offset_minutes)))
    start_local = datetime(year, month, 1, tzinfo=tz)
    if month == 12:
        next_local = datetime(year + 1, 1, 1, tzinfo=tz)
    else:
        next_local = datetime(year, month + 1, 1, tzinfo=tz)
    return format_utc(start_local.astimezone(timezone.utc)), format_utc(next_local.astimezone(timezone.utc))


def period_of_ts(ts: str, offset_minutes: int = 0) -> str | None:
    moment = parse_iso_utc(ts)
    if moment is None:
        return None
    local = moment + timedelta(minutes=int(offset_minutes))
    return f"{local.year:04d}-{local.month:02d}"


def period_day_of_ts(ts: str, offset_minutes: int = 0) -> str | None:
    moment = parse_iso_utc(ts)
    if moment is None:
        return None
    local = moment + timedelta(minutes=int(offset_minutes))
    return local.strftime("%Y-%m-%d")


def holding_overlaps_period(
    holding: dict[str, Any], period: str, offset_minutes: int = 0
) -> bool:
    if str(holding.get("status") or "active") in ("cancelled", "invalid"):
        return False
    starts = parse_iso_utc(holding.get("starts_at"))
    if starts is None:
        return False
    period_start, period_end = period_bounds_utc(period, offset_minutes)
    p_start = parse_iso_utc(period_start)
    p_end = parse_iso_utc(period_end)
    assert p_start is not None and p_end is not None
    ends = parse_iso_utc(holding.get("ends_at")) if holding.get("ends_at") else None
    if starts >= p_end:
        return False
    if ends is not None and ends <= p_start:
        return False
    return True


def holding_active_at(holding: dict[str, Any], ts: str) -> bool:
    if str(holding.get("status") or "active") in ("cancelled", "invalid"):
        return False
    moment = parse_iso_utc(ts)
    starts = parse_iso_utc(holding.get("starts_at"))
    if moment is None or starts is None or moment < starts:
        return False
    ends = parse_iso_utc(holding.get("ends_at")) if holding.get("ends_at") else None
    if ends is not None and moment >= ends:
        return False
    return True


def holding_covers_model(
    plan_config: dict[str, Any],
    model: str,
    extra_allowed_models: list[str] | None = None,
) -> bool:
    rate = plan_config.get("rate_limits_json")
    if not isinstance(rate, dict):
        snapshot_covers = True
    else:
        allowed = rate.get("allowed_models")
        snapshot_covers = (
            not isinstance(allowed, list)
            or not allowed
            or "*" in allowed
            or model in allowed
        )
    if snapshot_covers:
        return True
    if extra_allowed_models:
        if "*" in extra_allowed_models:
            return True
        return model in extra_allowed_models
    return False


def _next_period(period: str) -> str:
    year = int(period[:4])
    month = int(period[5:])
    if month == 12:
        return f"{year + 1:04d}-01"
    return f"{year:04d}-{month + 1:02d}"


def prorate_holding_periods(holding: dict[str, Any], offset_minutes: int = 0) -> dict[str, int]:
    """有固定结束时间的订阅：把实付固定费按各账期重叠秒数用最大余数法分摊。

    返回 {period: amount_micros}，所有账期合计严格等于实付金额（设计 §6.2）。
    无结束时间或服务期非法的持有返回空字典（由单账期函数按当月天数摊销）。
    """
    starts = parse_iso_utc(holding.get("starts_at"))
    ends = parse_iso_utc(holding.get("ends_at")) if holding.get("ends_at") else None
    if starts is None or ends is None or ends <= starts:
        return {}
    paid = int(holding.get("paid_amount_micros") or 0)
    if paid <= 0:
        return {}
    local_start = starts + timedelta(minutes=int(offset_minutes))
    period = f"{local_start.year:04d}-{local_start.month:02d}"
    weights: list[tuple[str, int]] = []
    guard = 0
    while guard < 2400:
        guard += 1
        try:
            period_start, period_end = period_bounds_utc(period, offset_minutes)
        except ValueError:
            break
        p_start = parse_iso_utc(period_start)
        p_end = parse_iso_utc(period_end)
        assert p_start is not None and p_end is not None
        if p_start >= ends:
            break
        overlap_start = max(starts, p_start)
        overlap_end = min(ends, p_end)
        if overlap_end > overlap_start:
            seconds = int((overlap_end - overlap_start).total_seconds())
            if seconds > 0:
                weights.append((period, seconds))
        period = _next_period(period)
    if not weights:
        return {}
    return allocate_amount(paid, weights)


def prorate_holding_amount(
    holding: dict[str, Any], period: str, offset_minutes: int = 0
) -> dict[str, Any] | None:
    """把持有实付固定费按服务期摊到指定账期；不重叠返回 None。

    - 有明确结束时间：按服务期总秒数直线摊销，各账期用最大余数法分摊，合计严格等于实付金额。
    - 无结束时间（持续订阅）：按本期统计月天数摊销，本期取重叠天数。
    - 金额为整数 micros，四舍五入到 1 micro。
    """
    if not holding_overlaps_period(holding, period, offset_minutes):
        return None
    starts = parse_iso_utc(holding.get("starts_at"))
    period_start, period_end = period_bounds_utc(period, offset_minutes)
    p_start = parse_iso_utc(period_start)
    p_end = parse_iso_utc(period_end)
    assert starts is not None and p_start is not None and p_end is not None
    ends = parse_iso_utc(holding.get("ends_at")) if holding.get("ends_at") else None
    overlap_start = max(starts, p_start)
    overlap_end = min(ends, p_end) if ends is not None else p_end
    if overlap_end <= overlap_start:
        return None
    paid = int(holding.get("paid_amount_micros") or 0)
    if ends is not None:
        shares = prorate_holding_periods(holding, offset_minutes)
        if period not in shares:
            return None
        amount = shares[period]
    else:
        total_seconds = (p_end - p_start).total_seconds()
        overlap_seconds = (overlap_end - overlap_start).total_seconds()
        amount = round_half_up(int(paid * overlap_seconds * 1_000_000), int(total_seconds * 1_000_000)) if paid else 0
    return {
        "period": period,
        "holding_id": str(holding.get("id")),
        "provider_id": str(holding.get("provider_id") or ""),
        "provider_account_ref": str(holding.get("provider_account_ref") or ""),
        "currency": str(holding.get("currency") or "USD"),
        "amount_micros": int(amount),
        "source": "holding_proration",
    }


def _parse_coefficient(charge: dict[str, Any]) -> Fraction | None:
    raw = charge.get("coefficient")
    if raw is None:
        raw = charge.get("coefficient_cel")
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text or len(text) > 32:
        return None
    try:
        value = Fraction(text)
    except (ValueError, ZeroDivisionError):
        return None
    if value < 0:
        return None
    return value


def compute_weight(
    plan_config: dict[str, Any],
    *,
    tokens_in: int | None,
    tokens_out: int | None,
    cached_tokens: int | None,
    model: str,
    usage_state: str | None,
    extra_allowed_models: list[str] | None = None,
) -> dict[str, Any]:
    """计算单个用量事件的权重。

    返回 {status:'rated'|'unrated', weight, basis, credits, tokens_total, reason, trace}。
    积分口径：credit_charge_json.mode=per_call 取每次积分；mode=coefficient 有系数时
    按 round_half_up((tokens_in+tokens_out)*系数) 计算；无积分口径时回退 token 当量。
    """
    if not holding_covers_model(plan_config, model, extra_allowed_models):
        return {
            "status": "unrated", "weight": 0, "basis": "credits", "credits": None,
            "tokens_total": 0, "reason": "model_not_covered", "trace": [{"step": "model_check", "model": model, "allowed": False}],
        }
    if usage_state not in (None, "captured") or tokens_in is None or tokens_out is None:
        return {
            "status": "unrated", "weight": 0, "basis": "credits", "credits": None,
            "tokens_total": 0, "reason": "missing_tokens", "trace": [{"step": "tokens", "usage_state": usage_state}],
        }
    try:
        t_in = int(tokens_in)
        t_out = int(tokens_out)
        t_cached = int(cached_tokens or 0)
    except (TypeError, ValueError):
        return {
            "status": "unrated", "weight": 0, "basis": "credits", "credits": None,
            "tokens_total": 0, "reason": "missing_tokens", "trace": [{"step": "tokens", "usage_state": usage_state}],
        }
    if t_in < 0 or t_out < 0 or t_cached < 0:
        return {
            "status": "unrated", "weight": 0, "basis": "credits", "credits": None,
            "tokens_total": 0, "reason": "missing_tokens", "trace": [{"step": "tokens", "invalid": True}],
        }
    tokens_total = t_in + t_out
    charge = plan_config.get("credit_charge_json") if isinstance(plan_config.get("credit_charge_json"), dict) else {}
    mode = str(charge.get("mode") or "")
    trace: list[dict[str, Any]] = [{"step": "tokens", "tokens_in": t_in, "tokens_out": t_out, "tokens_total": tokens_total, "mode": mode}]
    if mode == "per_call" and isinstance(charge.get("per_call_credits"), int) and not isinstance(charge.get("per_call_credits"), bool):
        credits = int(charge["per_call_credits"])
        return {
            "status": "rated", "weight": credits, "basis": "credits", "credits": credits,
            "tokens_total": tokens_total, "reason": None,
            "trace": trace + [{"step": "per_call", "credits": credits}],
        }
    if mode == "coefficient":
        coefficient = _parse_coefficient(charge)
        if coefficient is not None:
            credits = round_half_up(tokens_total * coefficient.numerator, coefficient.denominator)
            return {
                "status": "rated", "weight": credits, "basis": "credits", "credits": credits,
                "tokens_total": tokens_total, "reason": None,
                "trace": trace + [{"step": "coefficient", "coefficient": str(coefficient), "credits": credits}],
            }
    # 无积分口径（或 api_price 需要参考价但尚未配置）：回退 token 当量并标注
    return {
        "status": "rated", "weight": tokens_total, "basis": "tokens", "credits": None,
        "tokens_total": tokens_total, "reason": None,
        "trace": trace + [{"step": "fallback_tokens", "weight": tokens_total}],
    }


def allocate_amount(bill_amount_micros: int, items: list[tuple[str, int]]) -> dict[str, int]:
    """最大余数法：把非负整数金额按正整数权重分摊，保证分配合计精确等于金额。

    items: [(bucket_key, weight)]，weight 必须 > 0；相同 key 不可重复。
    """
    if bill_amount_micros < 0:
        raise ValueError("amount must be non-negative")
    positive = [(key, int(weight)) for key, weight in items if int(weight) > 0]
    if not positive:
        return {}
    if len({key for key, _ in positive}) != len(positive):
        raise ValueError("duplicate allocation key")
    if bill_amount_micros == 0:
        return {key: 0 for key, _ in positive}
    total_weight = sum(weight for _, weight in positive)
    shares: dict[str, int] = {}
    remainders: list[tuple[int, str]] = []
    allocated = 0
    for key, weight in positive:
        product = bill_amount_micros * weight
        floor = product // total_weight
        shares[key] = floor
        allocated += floor
        remainders.append((product % total_weight, key))
    remainder = bill_amount_micros - allocated
    remainders.sort(key=lambda item: (-item[0], item[1]))
    for index in range(remainder):
        shares[remainders[index][1]] += 1
    return shares


def reference_unit_price(amount_micros: int, tokens_total: int) -> int | None:
    """参考单位 token 单价（原币 micros/百万 token）；tokens_total<=0 返回 None。"""
    if tokens_total <= 0:
        return None
    return round_half_up(int(amount_micros) * 1_000_000, int(tokens_total))


def month_days(period: str) -> int:
    return calendar.monthrange(int(period[:4]), int(period[5:]))[1]
