"""平台费与 BYOK 费（V1.2 WP2）：配置文件校验与费用求值（纯函数）。

- 配置存储：ADMIN_DB v5 的 provider_fees（condition_json / effect_json 文本）。
- 求值只做纯计算：条件判断、免额、百分比 / 固定费、最低额 / 上限、周期分组；
  不读库、不写库、不访问网络或时钟。
- 事件时间统一使用带时区 RFC 3339 归一后的 UTC 字符串（YYYY-MM-DDTHH:MM:SSZ）。
- 同一条目同一触发只收一次；同 stack_group 同时命中多条时按条件更具体者优先，不重复收费。
"""

from __future__ import annotations

import math
import re
from fractions import Fraction
from typing import Any

from server import pricing_engine as engine

FEE_TYPES = ("platform_fee", "byok_fee")
FEE_BASES = ("topup_amount", "list_cost", "byok_cost", "monthly_subtotal")
CHARGE_TO = ("on_top", "credit_balance")
PERIODS = ("one_time", "day", "month", "year")
PAYMENT_METHODS = ("card", "crypto", "bank_transfer", "invoice", "other")
ACCOUNT_TIERS = ("standard", "business", "enterprise")
MAX_AMOUNT_MICROS = 10 ** 12
MAX_FEE_JSON_BYTES = 16 * 1024
MAX_NAME_CHARS = 128
CONDITION_KEYS = frozenset({
    "payment_method", "account_tier", "byok",
    "min_monthly_cost_micros", "max_monthly_cost_micros",
})
EFFECT_KEYS = frozenset({
    "percentage", "fixed_micros", "minimum_micros", "maximum_micros",
    "waiver_micros", "period",
})
_CONDITION_ENUMS = {
    "payment_method": PAYMENT_METHODS,
    "account_tier": ACCOUNT_TIERS,
}
_PERCENT_RE = re.compile(r"^\d{1,3}(\.\d{1,9})?$")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _has_control(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _percent_fraction(value: Any) -> tuple[Fraction | None, str | None]:
    """百分比：0 到 100 的数字或小数字符串（最多 9 位小数），转成精确分数。"""
    if isinstance(value, bool) or value is None:
        return None, "百分比必须是数字（0 到 100）"
    if isinstance(value, int):
        frac = Fraction(value, 1)
    elif isinstance(value, float):
        if not math.isfinite(value):
            return None, "百分比必须是有限数字"
        frac = Fraction(str(value))
    elif isinstance(value, str):
        text = value.strip()
        if not _PERCENT_RE.match(text):
            return None, "百分比必须是非负数字字符串（0 到 100，最多 9 位小数）"
        frac = Fraction(text)
    else:
        return None, "百分比必须是数字（整数、数字字符串或有限浮点数）"
    if frac < 0 or frac > 100:
        return None, f"百分比必须在 0 到 100 之间：{value}"
    return frac, None


def percentage_text(value: Any) -> str:
    text = str(value).strip()
    return text


def validate_condition(condition: Any) -> list[str]:
    """校验 condition_json：未知键拒绝；取值类型与范围逐项检查。"""
    if not isinstance(condition, dict):
        return ["condition_json 必须是 JSON 对象"]
    errors: list[str] = []
    unknown = sorted(set(condition.keys()) - CONDITION_KEYS)
    if unknown:
        errors.append("condition_json 有未知字段：" + "、".join(str(key) for key in unknown))
    for key, allowed in _CONDITION_ENUMS.items():
        if key not in condition:
            continue
        value = condition[key]
        if isinstance(value, str):
            if value not in allowed:
                errors.append(f"condition_json.{key} 只能是 {' / '.join(allowed)}：{value}")
        elif isinstance(value, list):
            if not value:
                errors.append(f"condition_json.{key} 数组不能为空")
            elif len(value) > len(allowed):
                errors.append(f"condition_json.{key} 数组最多 {len(allowed)} 项")
            else:
                seen: set[str] = set()
                for item in value:
                    if not isinstance(item, str) or item not in allowed:
                        errors.append(f"condition_json.{key} 只能是 {' / '.join(allowed)}：{item!r}")
                    elif item in seen:
                        errors.append(f"condition_json.{key} 取值重复：{item}")
                    else:
                        seen.add(item)
        else:
            errors.append(f"condition_json.{key} 只能是字符串或其数组")
    if "byok" in condition and not isinstance(condition["byok"], bool):
        errors.append("condition_json.byok 必须是布尔值")
    for key in ("min_monthly_cost_micros", "max_monthly_cost_micros"):
        if key not in condition:
            continue
        value = condition[key]
        if not _is_int(value):
            errors.append(f"condition_json.{key} 必须是整数（1e-6 原币）")
        elif value < 0 or value > MAX_AMOUNT_MICROS:
            errors.append(f"condition_json.{key} 超出范围 0–{MAX_AMOUNT_MICROS}")
    low = condition.get("min_monthly_cost_micros")
    high = condition.get("max_monthly_cost_micros")
    if _is_int(low) and _is_int(high) and high <= low:
        errors.append("condition_json.max_monthly_cost_micros 必须大于 min_monthly_cost_micros")
    return errors


def validate_effect(effect: Any) -> list[str]:
    """校验 effect_json：百分比 / 固定费至少一个，最低额与上限关系，周期枚举。"""
    if not isinstance(effect, dict):
        return ["effect_json 必须是 JSON 对象"]
    errors: list[str] = []
    unknown = sorted(set(effect.keys()) - EFFECT_KEYS)
    if unknown:
        errors.append("effect_json 有未知字段：" + "、".join(str(key) for key in unknown))
    if "percentage" in effect:
        _, err = _percent_fraction(effect["percentage"])
        if err:
            errors.append("effect_json.percentage：" + err)
    if "percentage" not in effect and "fixed_micros" not in effect:
        errors.append("effect_json 至少需要 percentage 或 fixed_micros 之一")
    for key in ("fixed_micros", "minimum_micros", "maximum_micros", "waiver_micros"):
        if key not in effect:
            continue
        value = effect[key]
        if not _is_int(value):
            errors.append(f"effect_json.{key} 必须是整数（1e-6 原币）")
        elif value < 0 or value > MAX_AMOUNT_MICROS:
            errors.append(f"effect_json.{key} 超出范围 0–{MAX_AMOUNT_MICROS}")
    minimum = effect.get("minimum_micros")
    maximum = effect.get("maximum_micros")
    if _is_int(minimum) and _is_int(maximum) and maximum < minimum:
        errors.append("effect_json.maximum_micros 不能小于 minimum_micros")
    if "period" in effect:
        period = effect["period"]
        if not isinstance(period, str) or period not in PERIODS:
            errors.append("effect_json.period 只能是 " + " / ".join(PERIODS))
    return errors


def fee_period_key(event_time: str, period: str) -> str:
    """按 UTC 自然日 / 月 / 年给事件归组；one_time 归到 all。"""
    text = str(event_time or "")
    if period == "day":
        return text[:10]
    if period == "month":
        return text[:7]
    if period == "year":
        return text[:4]
    return "all"


def _evaluate_condition(condition: dict[str, Any], context: dict[str, Any]) -> tuple[bool, list[dict[str, Any]]]:
    results: list[dict[str, Any]] = []
    matched = True

    def record(field: str, op: str, expected: Any, actual: Any, ok: bool) -> None:
        nonlocal matched
        results.append({"field": field, "op": op, "expected": expected, "actual": actual, "met": ok})
        if not ok:
            matched = False

    for key in ("payment_method", "account_tier"):
        if key not in condition:
            continue
        expected = condition[key]
        allowed = {expected} if isinstance(expected, str) else set(expected)
        actual = context.get(key)
        record(key, "in", expected, actual, isinstance(actual, str) and actual in allowed)
    if "byok" in condition:
        expected = condition["byok"]
        actual = context.get("byok")
        record("byok", "eq", expected, actual, isinstance(actual, bool) and actual == expected)
    if "min_monthly_cost_micros" in condition:
        expected = condition["min_monthly_cost_micros"]
        actual = context.get("monthly_cost_micros")
        record(
            "monthly_cost_micros", "gte", expected, actual,
            _is_int(actual) and actual >= expected,
        )
    if "max_monthly_cost_micros" in condition:
        expected = condition["max_monthly_cost_micros"]
        actual = context.get("monthly_cost_micros")
        record(
            "monthly_cost_micros", "lt", expected, actual,
            _is_int(actual) and actual < expected,
        )
    return matched, results


def evaluate_provider_fee(
    fee: dict[str, Any],
    *,
    basis_micros: int,
    context: dict[str, Any] | None = None,
    event_time: str,
    prior_period_basis_micros: int = 0,
) -> dict[str, Any]:
    """对单个触发求值一条平台费 / BYOK 费（纯函数）。

    fee 需带解析后的 condition_json / effect_json（以及可选 charge_to）。
    计算顺序：条件 → 周期内免额 → 百分比 × 计费基数 + 固定费 → 最低额 / 上限 → 四舍五入。
    费用精确值为 0 时不套最低额（没有发生费用就不收最低额）。
    """
    if not _is_int(basis_micros) or basis_micros < 0:
        raise ValueError("basis_micros 必须是非负整数")
    if not isinstance(fee, dict):
        raise ValueError("fee 必须是对象")
    condition = fee.get("condition_json") or {}
    effect = fee.get("effect_json") or {}
    if not isinstance(condition, dict) or not isinstance(effect, dict):
        raise ValueError("平台费条件与效果必须是对象")
    cond_errors = validate_condition(condition)
    eff_errors = validate_effect(effect)
    if cond_errors or eff_errors:
        raise ValueError("；".join(cond_errors + eff_errors))
    ctx = dict(context or {})
    matched, condition_results = _evaluate_condition(condition, ctx)
    period = str(effect.get("period") or "one_time")
    period_key = fee_period_key(event_time, period)
    percent_raw = effect.get("percentage")
    percent_frac = Fraction(0) if percent_raw is None else _percent_fraction(percent_raw)[0]
    assert percent_frac is not None
    percent_out = None if percent_raw is None else percentage_text(percent_raw)
    fixed = int(effect.get("fixed_micros") or 0)
    minimum = int(effect.get("minimum_micros") or 0)
    maximum = effect.get("maximum_micros")
    max_out = None if maximum is None else int(maximum)
    waiver = int(effect.get("waiver_micros") or 0)
    charge_to = fee.get("charge_to")

    base_result = {
        "matched": matched,
        "condition_met": matched,
        "condition_results": condition_results,
        "basis_micros": basis_micros,
        "percentage": percent_out,
        "fixed_micros": fixed,
        "minimum_micros": minimum,
        "maximum_micros": max_out,
        "period": period,
        "period_key": period_key,
    }
    if not matched:
        base_result.update({
            "waiver_applied_micros": 0,
            "effective_basis_micros": 0,
            "fee_micros": 0,
            "charge_to": charge_to,
            "trace": [{"step": "condition", "met": False, "results": condition_results}],
        })
        return base_result

    prior = 0 if period == "one_time" else max(0, int(prior_period_basis_micros or 0))
    waiver_remaining = max(waiver - prior, 0)
    waiver_applied = min(basis_micros, waiver_remaining)
    effective_basis = basis_micros - waiver_applied
    percentage_amount = Fraction(effective_basis, 1) * percent_frac / 100
    fee_exact = percentage_amount + Fraction(fixed, 1)
    minimum_applied = False
    maximum_applied = False
    if fee_exact > 0:
        if minimum > 0 and fee_exact < Fraction(minimum, 1):
            fee_exact = Fraction(minimum, 1)
            minimum_applied = True
        if max_out is not None and fee_exact > Fraction(max_out, 1):
            fee_exact = Fraction(max_out, 1)
            maximum_applied = True
    fee_micros = engine._round_half_up(fee_exact) if fee_exact > 0 else 0

    trace: list[dict[str, Any]] = [
        {"step": "condition", "met": True, "results": condition_results},
        {
            "step": "waiver",
            "waiver_micros": waiver,
            "prior_period_basis_micros": prior,
            "waiver_applied_micros": waiver_applied,
            "effective_basis_micros": effective_basis,
            "period_key": period_key,
        },
    ]
    if percent_raw is not None:
        trace.append({
            "step": "percentage",
            "percent": percent_out,
            "basis_micros": effective_basis,
            "amount_micros": engine._round_half_up(percentage_amount),
        })
    if fixed:
        trace.append({"step": "fixed_fee", "amount_micros": fixed})
    if minimum:
        trace.append({"step": "minimum", "minimum_micros": minimum, "applied": minimum_applied})
    if max_out is not None:
        trace.append({"step": "maximum", "maximum_micros": max_out, "applied": maximum_applied})
    trace.append({"step": "charge_to", "charge_to": charge_to})

    base_result.update({
        "waiver_applied_micros": waiver_applied,
        "effective_basis_micros": effective_basis,
        "fee_micros": fee_micros,
        "charge_to": charge_to,
        "trace": trace,
    })
    return base_result


def evaluate_fee_batch(
    fee: dict[str, Any],
    events: list[dict[str, Any]],
    *,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """按周期连续求值：同一周期内的免额累减，跨周期重置（周期边界由 event_time 决定）。

    每个事件：{"ts": "YYYY-MM-DDTHH:MM:SSZ", "basis_micros": int, "context": {...}}。
    按 ts 升序处理（稳定排序）；one_time 不累计免额。
    """
    effect = fee.get("effect_json") or {}
    period = str(effect.get("period") or "one_time") if isinstance(effect, dict) else "one_time"
    ordered = sorted(
        enumerate(events),
        key=lambda pair: (str(pair[1].get("ts") or ""), pair[0]),
    )
    period_totals: dict[str, int] = {}
    results: list[dict[str, Any]] = []
    for _, event in ordered:
        ts = str(event.get("ts") or "")
        basis = event.get("basis_micros")
        if not _is_int(basis) or basis < 0:
            raise ValueError("事件 basis_micros 必须是非负整数")
        event_ctx = dict(context or {})
        event_ctx.update(event.get("context") or {})
        key = fee_period_key(ts, period)
        prior = period_totals.get(key, 0) if period != "one_time" else 0
        outcome = evaluate_provider_fee(
            fee,
            basis_micros=basis,
            context=event_ctx,
            event_time=ts,
            prior_period_basis_micros=prior,
        )
        outcome["ts"] = ts
        results.append(outcome)
        if period != "one_time":
            period_totals[key] = prior + basis
    return {
        "events": results,
        "total_fee_micros": sum(int(item["fee_micros"] or 0) for item in results),
        "total_basis_micros": sum(int(item["basis_micros"]) for item in results),
    }


def select_applicable_fees(fees: list[dict[str, Any]]) -> dict[str, Any]:
    """同一触发的候选费用去重与同组择一。

    - 同一 id 只保留最高版本，重复出现记 excluded（duplicate_fee_id）。
    - 同一非空 stack_group 命中多条时只保留条件最具体的一条（condition_json 键多者优先，
      其次 id 升序），其余记 excluded（stack_group_conflict），保证不重复收费。
    """
    by_id: dict[str, dict[str, Any]] = {}
    excluded: list[dict[str, Any]] = []
    for item in fees:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or "")
        if not item_id:
            continue
        current = by_id.get(item_id)
        if current is None:
            by_id[item_id] = item
            continue
        excluded.append({"id": item_id, "reason": "duplicate_fee_id"})
        if int(item.get("version") or 0) > int(current.get("version") or 0):
            by_id[item_id] = item
    groups: dict[str, list[dict[str, Any]]] = {}
    selected: list[dict[str, Any]] = []
    for item_id in sorted(by_id):
        item = by_id[item_id]
        group = str(item.get("stack_group") or "")
        if group:
            groups.setdefault(group, []).append(item)
        else:
            selected.append(item)
    for group in sorted(groups):
        candidates = groups[group]
        candidates.sort(
            key=lambda item: (
                -len((item.get("condition_json") or {}).keys())
                if isinstance(item.get("condition_json"), dict) else 0,
                str(item.get("id") or ""),
            )
        )
        selected.append(candidates[0])
        for item in candidates[1:]:
            excluded.append({"id": str(item.get("id") or ""), "reason": "stack_group_conflict", "stack_group": group})
    selected.sort(key=lambda item: str(item.get("id") or ""))
    return {"selected": selected, "excluded": excluded}
