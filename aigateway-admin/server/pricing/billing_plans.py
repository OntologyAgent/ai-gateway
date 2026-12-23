"""订阅套餐与持有（V1.2 WP4）：套餐配置校验、报价与额度 / 超限求值（纯函数）。

- 目录存储：ADMIN_DB v5 的 billing_plans；持有实例存储：billing_plan_holdings（引用目录版本，不复制规则）。
- 纯计算：不读库、不写库、不访问网络或时钟；时间统一使用归一后的 UTC 字符串。
- 额度池：每个池有独立周期窗口与重置方式；同一请求对命中的全部池同时扣减（任一池不足即触发超限）。
- 模型分组：quotas_json.model_groups 决定某模型适用哪些池（缺省适用全部池）。
"""

from __future__ import annotations

import math
import re
from fractions import Fraction
from typing import Any

from server.pricing import cel as pricing_cel

PRICE_CYCLES = ("month", "quarter", "year", "one_time")
TERM_KEYS = ("month", "quarter", "year")
QUOTA_WINDOWS = ("5h", "week", "month", "billing_cycle")
QUOTA_RESETS = ("rolling", "calendar", "first_use", "billing_cycle")
CHARGE_MODES = ("api_price", "per_call", "coefficient")
OVERAGE_MODES = ("wait", "api_pricing", "credit_pack", "exempt")
KEY_ISOLATIONS = ("shared", "isolated")
HOLDING_STATUSES = ("active", "cancelled", "invalid")
MAX_AMOUNT_MICROS = 10 ** 12
MAX_CREDITS = 10 ** 15
MAX_JSON_BYTES = 64 * 1024
MAX_NAME_CHARS = 128
MAX_TEXT_CHARS = 128
MAX_POOLS = 8
MAX_MODEL_GROUPS = 16
MAX_LIST_ITEMS = 200
MAX_NOTE_CHARS = 256
_POOL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_NUM_RE = re.compile(r"^\d{1,9}(\.\d{1,6})?$")

_PRICE_KEYS = frozenset({"cycle", "price_micros", "term_prices", "buy_get"})
_QUOTAS_KEYS = frozenset({"pools", "model_groups"})
_POOL_KEYS = frozenset({"id", "credits", "window", "reset", "carry_over", "shared"})
_GROUP_KEYS = frozenset({"id", "models", "pools"})
_CHARGE_KEYS = frozenset({
    "mode", "coefficient", "coefficient_cel", "off_peak_percent",
    "per_call_credits", "unconfirmed",
})
_RATE_KEYS = frozenset({
    "allowed_models", "allowed_tools", "seats", "max_members",
    "requests_per_minute", "requests_per_5h",
})
_OVERAGE_KEYS = frozenset({"mode", "discount_percent", "wait_for", "credit_packs_allowed"})
_ELIGIBILITY_KEYS = frozenset({"key_isolation", "requires_existing_plan"})


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _has_control(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _unknown(obj: dict[str, Any], allowed: frozenset[str]) -> list[str]:
    unknown = sorted(set(obj.keys()) - allowed)
    if unknown:
        return ["有未知字段：" + "、".join(str(key) for key in unknown)]
    return []


def _fraction(value: Any, *, min_value: Fraction, max_value: Fraction) -> tuple[Fraction | None, str | None]:
    if isinstance(value, bool) or value is None:
        return None, "必须是数字（整数、数字字符串或有限浮点数）"
    if isinstance(value, int):
        frac = Fraction(value, 1)
    elif isinstance(value, float):
        if not math.isfinite(value):
            return None, "必须是有限数字"
        frac = Fraction(str(value))
    elif isinstance(value, str):
        text = value.strip()
        if not _NUM_RE.match(text):
            return None, "数字字符串不合法（最多 9 位整数、6 位小数）"
        frac = Fraction(text)
    else:
        return None, "必须是数字（整数、数字字符串或有限浮点数）"
    if frac < min_value or frac > max_value:
        return None, f"必须在 {float(min_value):g} 到 {float(max_value):g} 之间：{value}"
    return frac, None


def _string_list(value: Any, label: str, *, allow_empty: bool = False, max_len: int = 128) -> list[str]:
    if not isinstance(value, list):
        return [f"{label} 必须是字符串数组"]
    errors: list[str] = []
    if not allow_empty and not value:
        errors.append(f"{label} 不能为空数组")
    if len(value) > MAX_LIST_ITEMS:
        errors.append(f"{label} 最多 {MAX_LIST_ITEMS} 项")
    seen: set[str] = set()
    for index, item in enumerate(value[:MAX_LIST_ITEMS]):
        if not isinstance(item, str) or not item.strip() or len(item) > max_len or _has_control(item):
            errors.append(f"{label}[{index}] 必须是不含控制字符的非空文本（最长 {max_len} 字）")
        elif item in seen:
            errors.append(f"{label}[{index}] 重复：{item}")
        else:
            seen.add(item)
    return errors


def validate_price(price: Any) -> list[str]:
    if not isinstance(price, dict):
        return ["price_json 必须是 JSON 对象"]
    errors = _unknown(price, _PRICE_KEYS)
    cycle = price.get("cycle", "month")
    if not isinstance(cycle, str) or cycle not in PRICE_CYCLES:
        errors.append("price_json.cycle 只能是 " + " / ".join(PRICE_CYCLES))
    value = price.get("price_micros")
    if not _is_int(value):
        errors.append("price_json.price_micros 必须是整数（1e-6 原币）")
    elif value < 0 or value > MAX_AMOUNT_MICROS:
        errors.append(f"price_json.price_micros 超出范围 0–{MAX_AMOUNT_MICROS}")
    if "term_prices" in price:
        terms = price["term_prices"]
        if not isinstance(terms, dict):
            errors.append("price_json.term_prices 必须是对象")
        else:
            unknown_terms = sorted(set(terms.keys()) - set(TERM_KEYS))
            if unknown_terms:
                errors.append("price_json.term_prices 有未知期限：" + "、".join(str(key) for key in unknown_terms))
            for key in TERM_KEYS:
                if key not in terms:
                    continue
                item = terms[key]
                if not _is_int(item):
                    errors.append(f"price_json.term_prices.{key} 必须是整数（1e-6 原币）")
                elif item < 0 or item > MAX_AMOUNT_MICROS:
                    errors.append(f"price_json.term_prices.{key} 超出范围 0–{MAX_AMOUNT_MICROS}")
    if "buy_get" in price:
        bg = price["buy_get"]
        if not isinstance(bg, dict) or set(bg.keys()) != {"buy_months", "get_months"}:
            errors.append("price_json.buy_get 必须是 {buy_months, get_months} 对象")
        else:
            buy = bg.get("buy_months")
            get = bg.get("get_months")
            if not _is_int(buy) or buy < 1 or buy > 120:
                errors.append("price_json.buy_get.buy_months 必须是 1–120 的整数")
            if not _is_int(get) or get < 1 or get > 240:
                errors.append("price_json.buy_get.get_months 必须是 1–240 的整数")
            if _is_int(buy) and _is_int(get) and get < buy:
                errors.append("price_json.buy_get.get_months 不能小于 buy_months")
    return errors


def validate_quotas(quotas: Any) -> list[str]:
    if not isinstance(quotas, dict):
        return ["quotas_json 必须是 JSON 对象"]
    errors = _unknown(quotas, _QUOTAS_KEYS)
    pools = quotas.get("pools")
    if not isinstance(pools, list) or not pools:
        errors.append("quotas_json.pools 必须是非空数组")
        return errors
    if len(pools) > MAX_POOLS:
        errors.append(f"quotas_json.pools 最多 {MAX_POOLS} 个")
    pool_ids: list[str] = []
    for index, pool in enumerate(pools[:MAX_POOLS]):
        path = f"quotas_json.pools[{index}]"
        if not isinstance(pool, dict):
            errors.append(f"{path} 必须是 JSON 对象")
            continue
        errors.extend(f"{path}：" + item for item in _unknown(pool, _POOL_KEYS))
        pool_id = pool.get("id")
        if not isinstance(pool_id, str) or not _POOL_ID_RE.match(pool_id):
            errors.append(f"{path}.id 非法（小写字母或数字开头，只含小写字母、数字、- _，最长 64）")
        elif pool_id in pool_ids:
            errors.append(f"{path}.id 重复：{pool_id}")
        else:
            pool_ids.append(pool_id)
        credits = pool.get("credits")
        if not _is_int(credits):
            errors.append(f"{path}.credits 必须是整数")
        elif credits < 0 or credits > MAX_CREDITS:
            errors.append(f"{path}.credits 超出范围 0–{MAX_CREDITS}")
        window = pool.get("window")
        if not isinstance(window, str) or window not in QUOTA_WINDOWS:
            errors.append(f"{path}.window 只能是 " + " / ".join(QUOTA_WINDOWS))
        if "reset" in pool:
            reset = pool["reset"]
            if not isinstance(reset, str) or reset not in QUOTA_RESETS:
                errors.append(f"{path}.reset 只能是 " + " / ".join(QUOTA_RESETS))
        for key in ("carry_over", "shared"):
            if key in pool and not isinstance(pool[key], bool):
                errors.append(f"{path}.{key} 必须是布尔值")
    if "model_groups" in quotas:
        groups = quotas["model_groups"]
        if not isinstance(groups, list) or not groups:
            errors.append("quotas_json.model_groups 必须是非空数组")
        elif len(groups) > MAX_MODEL_GROUPS:
            errors.append(f"quotas_json.model_groups 最多 {MAX_MODEL_GROUPS} 个")
        else:
            group_ids: set[str] = set()
            for index, group in enumerate(groups[:MAX_MODEL_GROUPS]):
                path = f"quotas_json.model_groups[{index}]"
                if not isinstance(group, dict) or set(group.keys()) != _GROUP_KEYS:
                    errors.append(f"{path} 必须是 {{id, models, pools}} 对象")
                    continue
                group_id = group.get("id")
                if not isinstance(group_id, str) or not _POOL_ID_RE.match(group_id):
                    errors.append(f"{path}.id 非法")
                elif group_id in group_ids:
                    errors.append(f"{path}.id 重复：{group_id}")
                else:
                    group_ids.add(group_id)
                errors.extend(f"{path}.models：" + item for item in _string_list(group.get("models"), f"{path}.models"))
                group_pools = group.get("pools")
                if not isinstance(group_pools, list) or not group_pools:
                    errors.append(f"{path}.pools 必须是非空数组")
                elif len(group_pools) > MAX_POOLS:
                    errors.append(f"{path}.pools 最多 {MAX_POOLS} 个")
                else:
                    for pool_id in group_pools:
                        if not isinstance(pool_id, str) or pool_id not in pool_ids:
                            errors.append(f"{path}.pools 引用了不存在的池：{pool_id!r}")
    return errors


def validate_credit_charge(charge: Any) -> list[str]:
    if not isinstance(charge, dict):
        return ["credit_charge_json 必须是 JSON 对象"]
    errors = _unknown(charge, _CHARGE_KEYS)
    mode = charge.get("mode", "api_price")
    if not isinstance(mode, str) or mode not in CHARGE_MODES:
        errors.append("credit_charge_json.mode 只能是 " + " / ".join(CHARGE_MODES))
    if "coefficient" in charge:
        _, err = _fraction(charge["coefficient"], min_value=Fraction(0), max_value=Fraction(100000))
        if err:
            errors.append("credit_charge_json.coefficient：" + err)
    if "off_peak_percent" in charge:
        _, err = _fraction(charge["off_peak_percent"], min_value=Fraction(0), max_value=Fraction(100))
        if err:
            errors.append("credit_charge_json.off_peak_percent：" + err)
    if "coefficient_cel" in charge:
        expression = charge["coefficient_cel"]
        if not isinstance(expression, str) or not expression.strip() or len(expression) > 512:
            errors.append("credit_charge_json.coefficient_cel 必须是非空文本（最长 512 字）")
        else:
            try:
                pricing_cel.validate_expression_text(expression)
                pricing_cel.compile_expression(expression)
            except pricing_cel.CelCompileError as exc:
                errors.append("credit_charge_json.coefficient_cel 编译失败：" + str(exc))
    if "per_call_credits" in charge:
        value = charge["per_call_credits"]
        if not _is_int(value) or value < 0 or value > MAX_CREDITS:
            errors.append(f"credit_charge_json.per_call_credits 必须是 0–{MAX_CREDITS} 的整数")
    if mode == "per_call" and "per_call_credits" not in charge:
        errors.append("credit_charge_json.per_call_credits 在 per_call 模式下必填")
    if "unconfirmed" in charge and not isinstance(charge["unconfirmed"], bool):
        errors.append("credit_charge_json.unconfirmed 必须是布尔值")
    return errors


def validate_rate_limits(limits: Any) -> list[str]:
    if not isinstance(limits, dict):
        return ["rate_limits_json 必须是 JSON 对象"]
    errors = _unknown(limits, _RATE_KEYS)
    for key in ("allowed_models", "allowed_tools"):
        if key in limits:
            errors.extend(f"rate_limits_json.{key}：" + item for item in _string_list(limits[key], key, allow_empty=True))
    for key, low, high in (
        ("seats", 1, 100000),
        ("max_members", 1, 100000),
        ("requests_per_minute", 0, 10 ** 9),
        ("requests_per_5h", 0, 10 ** 9),
    ):
        if key not in limits:
            continue
        value = limits[key]
        if not _is_int(value) or value < low or value > high:
            errors.append(f"rate_limits_json.{key} 必须是 {low}–{high} 的整数")
    return errors


def validate_overage(overage: Any) -> list[str]:
    if not isinstance(overage, dict):
        return ["overage_json 必须是 JSON 对象"]
    errors = _unknown(overage, _OVERAGE_KEYS)
    mode = overage.get("mode", "wait")
    if not isinstance(mode, str) or mode not in OVERAGE_MODES:
        errors.append("overage_json.mode 只能是 " + " / ".join(OVERAGE_MODES))
    if "discount_percent" in overage:
        _, err = _fraction(overage["discount_percent"], min_value=Fraction(0), max_value=Fraction(100))
        if err:
            errors.append("overage_json.discount_percent：" + err)
    if "wait_for" in overage:
        value = overage["wait_for"]
        if value not in ("5h", "week", "month"):
            errors.append("overage_json.wait_for 只能是 5h / week / month")
    if "credit_packs_allowed" in overage and not isinstance(overage["credit_packs_allowed"], bool):
        errors.append("overage_json.credit_packs_allowed 必须是布尔值")
    return errors


def validate_eligibility(eligibility: Any) -> list[str]:
    if not isinstance(eligibility, dict):
        return ["eligibility_json 必须是 JSON 对象"]
    errors = _unknown(eligibility, _ELIGIBILITY_KEYS)
    if "key_isolation" in eligibility:
        value = eligibility["key_isolation"]
        if not isinstance(value, str) or value not in KEY_ISOLATIONS:
            errors.append("eligibility_json.key_isolation 只能是 " + " / ".join(KEY_ISOLATIONS))
    if "requires_existing_plan" in eligibility and not isinstance(eligibility["requires_existing_plan"], bool):
        errors.append("eligibility_json.requires_existing_plan 必须是布尔值")
    return errors


def quote_plan(price: dict[str, Any], *, term: str = "month") -> dict[str, Any]:
    """按期限报价：优先取 term_prices，其次 cycle 对应的 price_micros；buy_get 只影响年付赠期。"""
    if term not in TERM_KEYS + ("one_time",):
        raise ValueError("term 只能是 month / quarter / year / one_time")
    cycle = str(price.get("cycle") or "month")
    term_prices = price.get("term_prices") if isinstance(price.get("term_prices"), dict) else {}
    if term in term_prices:
        payable = int(term_prices[term])
    elif term == cycle:
        payable = int(price.get("price_micros") or 0)
    else:
        raise ValueError(f"该期限没有配置价格：{term}")
    months = {"month": 1, "quarter": 3, "year": 12, "one_time": None}[term]
    charged = months
    granted = months
    buy_get = price.get("buy_get") if isinstance(price.get("buy_get"), dict) else None
    if buy_get and term == "year":
        charged = int(buy_get.get("buy_months") or 12)
        granted = int(buy_get.get("get_months") or 12)
    return {
        "term": term,
        "months": months,
        "charged_months": charged,
        "granted_months": granted,
        "payable_micros": payable,
        "has_buy_get": bool(buy_get),
    }


def holding_effective_state(holding: dict[str, Any], at: str) -> str:
    """持有实例在该时点的状态：已取消 / 未开始 / 已过期 / 生效中。"""
    status = str(holding.get("status") or "active")
    if status == "cancelled":
        return "cancelled"
    if status == "invalid":
        return "invalid"
    starts_at = str(holding.get("starts_at") or "")
    if starts_at and starts_at > at:
        return "scheduled"
    ends_at = holding.get("ends_at")
    if ends_at and str(ends_at) <= at:
        return "expired"
    return "active"


def select_quota_pools(quotas: dict[str, Any], model: str) -> list[dict[str, Any]]:
    """按模型分组选择适用的额度池：无 model_groups 用全部池；有则取首个命中的组，未命中返回空。"""
    pools = quotas.get("pools") if isinstance(quotas.get("pools"), list) else []
    by_id = {str(pool.get("id")): pool for pool in pools if isinstance(pool, dict)}
    groups = quotas.get("model_groups")
    if not isinstance(groups, list) or not groups:
        return [pool for pool in pools if isinstance(pool, dict)]
    for group in groups:
        if not isinstance(group, dict):
            continue
        models = group.get("models") if isinstance(group.get("models"), list) else []
        if model in models or "*" in models:
            return [by_id[pool_id] for pool_id in group.get("pools") or [] if pool_id in by_id]
    return []


def evaluate_plan_quota(
    plan: dict[str, Any],
    *,
    model: str,
    credits_needed: int,
    window_used: dict[str, int] | None,
    event_time: str,
) -> dict[str, Any]:
    """计算一次请求对套餐额度池的扣减与窗口剩余（纯函数，不写状态）。"""
    if not _is_int(credits_needed) or credits_needed < 0:
        raise ValueError("credits_needed 必须是非负整数")
    quotas = plan.get("quotas_json") if isinstance(plan.get("quotas_json"), dict) else {}
    pools = select_quota_pools(quotas, model)
    used_map = window_used or {}
    trace: list[dict[str, Any]] = [
        {"step": "select_pools", "model": model, "pools": [str(pool.get("id")) for pool in pools]},
    ]
    remaining_before_list: list[int] = []
    for pool in pools:
        pool_id = str(pool.get("id"))
        credits = int(pool.get("credits") or 0)
        used_before = int(used_map.get(pool_id, 0))
        remaining_before = max(credits - used_before, 0)
        remaining_before_list.append(remaining_before)
        trace.append({
            "step": "pool", "pool_id": pool_id, "window": pool.get("window"),
            "credits": credits, "used_before": used_before, "remaining_before": remaining_before,
        })
    allowed = min(credits_needed, min(remaining_before_list)) if (pools and remaining_before_list) else 0
    shortfall = credits_needed - allowed
    deductions: list[dict[str, Any]] = []
    for pool, remaining_before in zip(pools, remaining_before_list):
        pool_id = str(pool.get("id"))
        credits = int(pool.get("credits") or 0)
        used_before = int(used_map.get(pool_id, 0))
        remaining_after = remaining_before - allowed
        deductions.append({
            "pool_id": pool_id,
            "window": pool.get("window"),
            "reset": pool.get("reset") or ("rolling" if pool.get("window") == "5h" else "billing_cycle" if pool.get("window") == "billing_cycle" else "calendar"),
            "carry_over": bool(pool.get("carry_over")),
            "shared": bool(pool.get("shared", True)),
            "credits_limit": credits,
            "used_before": used_before,
            "used_after": used_before + allowed,
            "credits_consumed": allowed,
            "remaining_before": remaining_before,
            "remaining_after": remaining_after,
        })
    trace.append({
        "step": "result", "credits_needed": credits_needed, "credits_consumed": allowed,
        "shortfall": shortfall, "quota_exhausted": shortfall > 0,
    })
    return {
        "credits_needed": credits_needed,
        "credits_consumed": allowed,
        "shortfall": shortfall,
        "quota_exhausted": shortfall > 0,
        "applicable_pools": [str(pool.get("id")) for pool in pools],
        "deductions": deductions,
        "trace": trace,
    }


def overage_charge(
    overage: dict[str, Any],
    *,
    shortfall: int,
    credits_needed: int,
    list_amount_micros: int | None,
    priced: bool,
) -> dict[str, Any]:
    """超限路径：返回是否触发、超限金额与解释。"""
    mode = str(overage.get("mode") or "wait")
    triggered = shortfall > 0
    discount_raw = overage.get("discount_percent", 100)
    discount_frac, _ = _fraction(discount_raw, min_value=Fraction(0), max_value=Fraction(100))
    discount = discount_frac if discount_frac is not None else Fraction(100, 1)
    discount_out = str(discount_raw) if discount_raw is not None else "100"
    base: dict[str, Any] = {
        "triggered": triggered,
        "mode": mode,
        "shortfall": shortfall,
        "discount_percent": discount_out,
        "amount_micros": 0,
        "blocked": False,
        "wait_for": None,
        "use_credit_packs": False,
        "explanation": [],
    }
    if not triggered:
        base["explanation"] = [{"step": "overage", "triggered": False, "reason": "额度未耗尽，不触发超限路径"}]
        return base
    explanations: list[dict[str, Any]] = [{"step": "overage", "triggered": True, "mode": mode, "shortfall": shortfall}]
    if mode == "wait":
        wait_for = str(overage.get("wait_for") or "5h")
        base["blocked"] = True
        base["wait_for"] = wait_for
        explanations.append({"step": "wait", "wait_for": wait_for, "reason": "额度耗尽：等待下一个窗口刷新"})
    elif mode == "api_pricing":
        if not priced or list_amount_micros is None:
            base["amount_micros"] = None
            explanations.append({"step": "api_pricing", "amount_micros": None, "reason": "计价结果未计价，无法折算超限金额"})
        else:
            ratio = Fraction(shortfall, credits_needed) if credits_needed > 0 else Fraction(0, 1)
            amount = Fraction(int(list_amount_micros), 1) * ratio * discount / 100
            base["amount_micros"] = int(math.floor(amount + Fraction(1, 2)))
            explanations.append({
                "step": "api_pricing",
                "list_amount_micros": int(list_amount_micros),
                "shortfall_ratio": f"{ratio.numerator}/{ratio.denominator}",
                "discount_percent": discount_out,
                "amount_micros": base["amount_micros"],
            })
    elif mode == "credit_pack":
        allowed = bool(overage.get("credit_packs_allowed", True))
        base["use_credit_packs"] = allowed
        explanations.append({
            "step": "credit_pack",
            "credit_packs_allowed": allowed,
            "reason": "额度耗尽：关联积分包 / 额外用量" if allowed else "额度耗尽：未允许使用积分包",
        })
    else:  # exempt
        explanations.append({"step": "exempt", "reason": "额度耗尽：按套餐配置豁免超限部分"})
    base["explanation"] = explanations
    return base
