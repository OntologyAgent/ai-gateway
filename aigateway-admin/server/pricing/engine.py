"""类型化定价引擎（V1.2 WP0）。

设计依据：design/ai-gateway-管理面计价规则与产品计费设计.md（4.3 定价原语、4.4 CEL、
4.8 统一求值流程）。本模块只做纯计算：不读库、不写库、不访问网络或时钟；版本选择由调用方
（试算接口 / 后续评级管线）按事件时间(ts)完成。

接口冻结：
- 输入：`evaluate_rule_document(pricing_model_type, rule_json, meters=..., context=...,
  event_time="YYYY-MM-DDTHH:MM:SSZ", base_price=..., currency=...)`。
  `event_time` 是全部时段与版本判断使用的事件时间(ts)。
- 输出：统一结构，含 status（priced/unpriced）、lines（逐项费用）、credits（积分明细）、
  price_tags（命中标签）、trace（解释记录）、total_micros 与 total_credits。
  缺失价格或缺少覆盖组件时标记 unpriced，总额为 None，不按 0 处理。
- 金额：内部用有理数（Fraction）计算，最后一步按四舍五入（half-up）取整到最小货币单位
  1e-6；积分同理取整到整数积分。
- 插件：`register_pricing_model_type(PricingModelTypeDefinition(...))` 可注册新的
  pricing_model_type 求值器；定义包含校验函数、纯函数求值器与说明，存储与试算管线不变。

规则集(pricing_model_type = "rule_set") 的 rule_json：
{
  "include_base_price": false,
  "components": [
    {"id": "...", "meter": "input_tokens", "primitive": "unit",
     "params": {"unit_size": 1000000, "price_micros": 300000},
     "when": <条件>, "price_tag": "..."}
  ],
  "modifiers": [
    {"id": "...", "effect": "multiply", "params": {"numerator": 1, "denominator": 2},
     "target_meter": null, "when": <条件>, "priority": 10,
     "stack_group": "time", "stack_policy": "multiply|max|replace"}
  ],
  "credits": [
    {"id": "...", "primitive": "cel_expression",
     "params": {"expression": "subtotal_micros * 3 / 10"},
     "when": <条件>, "priority": 0, "price_tag": "..."}
  ]
}

pricing_model_type 直接使用原语名（unit / tiered_graduated / tiered_volume / bulk / package /
percentage / dimensional_matrix / allowance / free / fixed_fee / cel_expression）时，
rule_json 为 {"meter": "...", "params": {...}, 可选 "include_base_price"/"modifiers"/"credits"/"id"/"when"/"price_tag"}。

原语（primitive）参数：
- unit: {"unit_size": int>0, "price_micros": int>=0}
- tiered_graduated: {"tiers": [{"up_to": int>0|null, "unit_size": int>0, "price_micros": int>=0}]}
- tiered_volume / bulk: 同上，整单按命中档定价；最后一档 up_to 必须为 null
- package: {"package_size": int>0, "price_micros": int>=0}
- percentage: {"percent": 0..100, "basis": {"kind": "subtotal"|"meter"|"field", ...}}
- dimensional_matrix: {"dimensions": [field_path...], "rows": [{"match": {dim: value}, "unit_size": int>0, "price_micros": int>=0}]}
- allowance: {"free_quantity": int>=0, "unit_size": int>0, "price_micros": int>=0}
- free: {}
- fixed_fee: {"amount_micros": int>=0, "count_meter": meter (可选；缺省按 1 次)}
- cel_expression: {"expression": "..."}（结果为金额 micros，非负）

结构化效果（modifier.effect）：
- multiply: {"numerator": int>=0, "denominator": int>0} 或 {"factor": 数字或小数字符串}
- override_component: {"primitive": 非 percentage 原语, "params": {...}}（必须有 target_meter）
- add_fixed: {"amount_micros": int>=0, "meter": meter (可选，默认 fixed_fee)}
- percent_of: {"percent": 0..100, "basis": 可选, "free_threshold_micros": int>=0, "min_micros": int>=0, "meter": 可选}
- exempt: {}（清空目标行金额）
- cap: {"max_micros": int>=0}（按比例压缩目标行合计金额）

条件（when）：
- {"all": [cond...]} / {"any": [cond...]} / {"not": cond}
- {"field": "meters.x"|"context.x[.y]"|"base_price.x", "op": "eq|ne|in|not_in|gt|gte|lt|lte", "value": ... | "values": [...]}
- {"time_window": {"timezone": "Asia/Shanghai", "days": ["mon",...], "start": "HH:MM",
   "end": "HH:MM", "holidays": ["YYYY-MM-DD"], "dates": ["YYYY-MM-DD"]}}
  start > end 表示跨午夜；星期/日期/节假日按窗口起始本地日期判断；holidays 中的日期不匹配。
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from server.pricing import cel as pricing_cel

TOKEN_METERS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
BASE_PRICE_FIELDS = {
    "input_tokens": "input_price_micros",
    "output_tokens": "output_price_micros",
    "cache_read_tokens": "cache_read_price_micros",
    "cache_write_tokens": "cache_write_price_micros",
}
MAX_USAGE_VALUE = 10**15
MAX_AMOUNT_MICROS = 10**12
MAX_RULE_JSON_BYTES = 64 * 1024
MAX_NESTING = 16

_METER_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_RULE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_FIELD_PATH_RE = re.compile(r"^(meters|context|base_price)(\.[a-z0-9_]{1,64}){1,4}$")
_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_TS_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})Z$")
_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


class PricingConfigError(Exception):
    """规则配置不合法（未知原语、结构错误、非法 CEL、参数越界等）。"""


class PricingInputError(Exception):
    """求值输入不合法（计量值、上下文、事件时间等）。"""


def _err(path: str, message: str) -> PricingConfigError:
    return PricingConfigError(f"{path}：{message}" if path else message)


def _require_dict(value: Any, path: str, allowed: set[str] | None = None) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _err(path, "必须是 JSON 对象")
    if allowed is not None:
        unknown = sorted(set(value.keys()) - allowed)
        if unknown:
            raise _err(path, "包含不认识的字段：" + "、".join(str(k) for k in unknown))
    return value


def _require_list(value: Any, path: str, max_len: int, min_len: int = 0) -> list[Any]:
    if not isinstance(value, list):
        raise _err(path, "必须是数组")
    if len(value) < min_len:
        raise _err(path, f"至少需要 {min_len} 项")
    if len(value) > max_len:
        raise _err(path, f"最多 {max_len} 项")
    return value


def _as_int(value: Any, path: str, *, min_value: int | None = None, max_value: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _err(path, "必须是整数")
    if min_value is not None and value < min_value:
        raise _err(path, f"不能小于 {min_value}：{value}")
    if max_value is not None and value > max_value:
        raise _err(path, f"不能大于 {max_value}：{value}")
    return value


def _as_fraction_value(value: Any, path: str, *, min_value: Fraction | None = None, max_value: Fraction | None = None) -> Fraction:
    if isinstance(value, bool) or value is None:
        raise _err(path, "必须是数字（整数、数字字符串或有限浮点数）")
    if isinstance(value, int):
        result = Fraction(value, 1)
    elif isinstance(value, str):
        text = value.strip()
        if not text or len(text) > 64:
            raise _err(path, "数字字符串不合法")
        try:
            from decimal import Decimal, InvalidOperation

            number = Decimal(text)
            if not number.is_finite():
                raise InvalidOperation
            result = Fraction(number)
        except Exception as exc:  # noqa: BLE001
            raise _err(path, f"数字字符串不合法：{value}") from exc
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise _err(path, "必须是有限数字")
        from decimal import Decimal

        result = Fraction(Decimal(str(value)))
    else:
        raise _err(path, "必须是数字")
    if min_value is not None and result < min_value:
        raise _err(path, f"不能小于 {min_value}：{value}")
    if max_value is not None and result > max_value:
        raise _err(path, f"不能大于 {max_value}：{value}")
    return result


def _valid_meter_name(value: Any, path: str) -> str:
    if not isinstance(value, str) or not _METER_RE.match(value):
        raise _err(path, f"计量器名不合法（只能是小写字母、数字与下划线，字母开头）：{value!r}")
    return value


def _valid_rule_id(value: Any, path: str) -> str:
    if not isinstance(value, str) or not _RULE_ID_RE.match(value):
        raise _err(path, f"编号不合法（只能是小写字母、数字、下划线、连字符）：{value!r}")
    return value


def _valid_field_path(value: Any, path: str) -> str:
    if not isinstance(value, str) or not _FIELD_PATH_RE.match(value):
        raise _err(path, f"字段路径不合法：{value!r}")
    return value


def _fraction_text(value: Fraction) -> str:
    if value.denominator == 1:
        return str(value.numerator)
    return f"{value.numerator}/{value.denominator}"


def _round_half_up(value: Fraction) -> int:
    if value < 0:
        raise PricingConfigError("计算结果不能为负数")
    return int(math.floor(value + Fraction(1, 2)))


def _parse_event_time(raw: Any) -> tuple[datetime, int]:
    if not isinstance(raw, str):
        raise PricingInputError("事件时间(ts)必须是带时区的 RFC 3339 字符串")
    text = raw.strip()
    m = _TS_RE.match(text)
    if not m:
        raise PricingInputError(f"事件时间(ts)不合法：{raw}（需要 UTC 秒级写法，如 2026-12-01T00:00:00Z）")
    try:
        dt = datetime(
            int(m.group(1)), int(m.group(2)), int(m.group(3)),
            int(m.group(4)), int(m.group(5)), int(m.group(6)),
            tzinfo=timezone.utc,
        )
    except ValueError as exc:
        raise PricingInputError(f"事件时间(ts)不合法：{raw}") from exc
    return dt, int(dt.timestamp())


def _validate_context_value(value: Any, path: str, depth: int = 0) -> None:
    if depth > 4:
        raise PricingInputError(f"{path} 嵌套过深")
    if value is None or isinstance(value, (str, bool)):
        if isinstance(value, str) and len(value) > 256:
            raise PricingInputError(f"{path} 文本过长（最多 256 个字符）")
        return
    if isinstance(value, int):
        if abs(value) > MAX_USAGE_VALUE:
            raise PricingInputError(f"{path} 数值超出范围")
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise PricingInputError(f"{path} 必须是有限数字")
        return
    if isinstance(value, list):
        if len(value) > 64:
            raise PricingInputError(f"{path} 数组过长")
        for i, item in enumerate(value):
            _validate_context_value(item, f"{path}[{i}]", depth + 1)
        return
    if isinstance(value, dict):
        if len(value) > 64:
            raise PricingInputError(f"{path} 字段过多")
        for key, item in value.items():
            if not isinstance(key, str) or not re.match(r"^[a-zA-Z0-9_]{1,64}$", key):
                raise PricingInputError(f"{path} 键名不合法：{key!r}")
            _validate_context_value(item, f"{path}.{key}", depth + 1)
        return
    raise PricingInputError(f"{path} 类型不支持")


def _resolve_field(path: str, ctx: "EvaluationContext") -> tuple[bool, Any]:
    parts = path.split(".")
    root = parts[0]
    if root == "meters":
        node: Any = ctx.meters
    elif root == "context":
        node = ctx.context
    elif root == "base_price":
        node = ctx.base_price if isinstance(ctx.base_price, dict) else {}
    else:
        return False, None
    for key in parts[1:]:
        if isinstance(node, dict) and key in node:
            node = node[key]
        else:
            return False, None
    return True, node


def _scalar_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if isinstance(left, str) and isinstance(right, str):
        return left == right
    return left is None and right is None


def _scalar_json(value: Any, path: str) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    raise _err(path, "必须是标量（文本、数字、布尔或 null）")


# ── 条件（when） ─────────────────────────────────────────────────

def validate_condition(cond: Any, path: str, depth: int = 0) -> None:
    if depth > MAX_NESTING:
        raise _err(path, "条件嵌套过深")
    obj = _require_dict(cond, path)
    keys = set(obj.keys())
    if "all" in keys or "any" in keys:
        if keys - {"all", "any"} or ("all" in keys and "any" in keys):
            raise _err(path, "all / any 不能与其他条件键混用")
        key = "all" if "all" in keys else "any"
        items = _require_list(obj[key], f"{path}.{key}", 64, 1)
        for i, item in enumerate(items):
            validate_condition(item, f"{path}.{key}[{i}]", depth + 1)
        return
    if "not" in keys:
        if keys != {"not"}:
            raise _err(path, "not 不能与其他条件键混用")
        validate_condition(obj["not"], f"{path}.not", depth + 1)
        return
    if "time_window" in keys:
        if keys != {"time_window"}:
            raise _err(path, "time_window 不能与其他条件键混用")
        _validate_time_window(obj["time_window"], f"{path}.time_window")
        return
    if "field" in keys:
        _require_dict(cond, path, {"field", "op", "value", "values"})
        _valid_field_path(obj.get("field"), f"{path}.field")
        op = obj.get("op")
        if op not in ("eq", "ne", "in", "not_in", "gt", "gte", "lt", "lte"):
            raise _err(f"{path}.op", f"比较符不支持：{op!r}（只能是 eq / ne / in / not_in / gt / gte / lt / lte）")
        if op in ("in", "not_in"):
            if "value" in obj:
                raise _err(path, "in / not_in 用 values，不能用 value")
            values = _require_list(obj.get("values"), f"{path}.values", 100, 1)
            for i, value in enumerate(values):
                _scalar_json(value, f"{path}.values[{i}]")
        else:
            if "values" in obj or "value" not in obj:
                raise _err(path, f"{op} 必须提供 value 且不能同时给 values")
            value = obj.get("value")
            if op in ("gt", "gte", "lt", "lte"):
                if isinstance(value, bool) or not isinstance(value, (int, float)) or (isinstance(value, float) and not math.isfinite(value)):
                    raise _err(f"{path}.value", "数值比较的 value 必须是数字")
            else:
                _scalar_json(value, f"{path}.value")
        return
    raise _err(path, "条件格式不认识（需要 all / any / not / field+op / time_window）")


def _parse_hhmm(raw: Any, path: str) -> int:
    if not isinstance(raw, str) or not _HHMM_RE.match(raw):
        raise _err(path, f"时间必须是 HH:MM（24 小时制）：{raw!r}")
    hh, mm = _HHMM_RE.match(raw).groups()
    return int(hh) * 60 + int(mm)


def _parse_date(raw: Any, path: str) -> date:
    if not isinstance(raw, str) or not _DATE_RE.match(raw):
        raise _err(path, f"日期必须是 YYYY-MM-DD：{raw!r}")
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise _err(path, f"日期不合法：{raw}") from exc


def _validate_time_window(window: Any, path: str) -> None:
    obj = _require_dict(window, path, {"timezone", "days", "start", "end", "holidays", "dates"})
    tz = obj.get("timezone")
    if not isinstance(tz, str) or not tz:
        raise _err(f"{path}.timezone", "必须提供时区名（如 Asia/Shanghai）")
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise _err(f"{path}.timezone", f"时区不存在：{tz}") from exc
    if "days" in obj:
        days = _require_list(obj["days"], f"{path}.days", 7, 1)
        if len(set(days)) != len(days) or any(day not in _DAYS for day in days):
            raise _err(f"{path}.days", "只能是 mon / tue / wed / thu / fri / sat / sun 且不重复")
    if ("start" in obj) != ("end" in obj):
        raise _err(path, "start 与 end 必须同时填写")
    if "start" in obj:
        start = _parse_hhmm(obj["start"], f"{path}.start")
        end = _parse_hhmm(obj["end"], f"{path}.end")
        if start == end:
            raise _err(path, "start 与 end 不能相同")
    for key in ("holidays", "dates"):
        if key in obj:
            items = _require_list(obj[key], f"{path}.{key}", 366, 1)
            for i, item in enumerate(items):
                _parse_date(item, f"{path}.{key}[{i}]")


def evaluate_condition(cond: dict[str, Any], ctx: "EvaluationContext") -> bool:
    if "all" in cond:
        return all(evaluate_condition(item, ctx) for item in cond["all"])
    if "any" in cond:
        return any(evaluate_condition(item, ctx) for item in cond["any"])
    if "not" in cond:
        return not evaluate_condition(cond["not"], ctx)
    if "time_window" in cond:
        return _evaluate_time_window(cond["time_window"], ctx)
    found, value = _resolve_field(cond["field"], ctx)
    if not found:
        return False
    op = cond["op"]
    if op == "in":
        return any(_scalar_equal(value, item) for item in cond["values"])
    if op == "not_in":
        return not any(_scalar_equal(value, item) for item in cond["values"])
    target = cond.get("value")
    if op == "eq":
        return _scalar_equal(value, target)
    if op == "ne":
        return not _scalar_equal(value, target)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(target, bool) or not isinstance(target, (int, float)):
        return False
    if op == "gt":
        return value > target
    if op == "gte":
        return value >= target
    if op == "lt":
        return value < target
    if op == "lte":
        return value <= target
    return False


def _evaluate_time_window(window: dict[str, Any], ctx: "EvaluationContext") -> bool:
    zone = ZoneInfo(window["timezone"])
    local = ctx.event_dt_utc.astimezone(zone)
    local_minutes = local.hour * 60 + local.minute
    anchor = local.date()
    if "start" in window:
        start = _parse_hhmm(window["start"], "start")
        end = _parse_hhmm(window["end"], "end")
        if start < end:
            if not (start <= local_minutes < end):
                return False
        else:
            if local_minutes >= start:
                anchor = local.date()
            elif local_minutes < end:
                anchor = local.date() - timedelta(days=1)
            else:
                return False
    if "dates" in window:
        dates = {_parse_date(item, "dates") for item in window["dates"]}
        if anchor not in dates:
            return False
    if "holidays" in window:
        holidays = {_parse_date(item, "holidays") for item in window["holidays"]}
        if anchor in holidays:
            return False
    if "days" in window:
        if _DAYS[anchor.weekday()] not in set(window["days"]):
            return False
    return True


# ── 定价原语 ──────────────────────────────────────────────────────

@dataclass
class EvaluationContext:
    meters: dict[str, int]
    context: dict[str, Any]
    event_time: str
    event_dt_utc: datetime
    event_unix: int
    base_price: dict[str, Any] | None
    currency: str | None = None


@dataclass
class LineDraft:
    meter: str
    primitive: str
    quantity: int
    amount: Fraction
    price_tag: str
    unit_price_micros: int | None = None
    unit_size: int | None = None
    basis_micros: Fraction | None = None
    unpriced: bool = False
    unpriced_reason: str | None = None
    trace: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class CreditDraft:
    id: str
    primitive: str
    credits: Fraction
    price_tag: str
    trace: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class RuleOutcome:
    lines: list[LineDraft]
    credits: list[CreditDraft]
    trace: list[dict[str, Any]]
    price_tags: list[str]
    unpriced_reasons: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class PrimitiveDefinition:
    name: str
    description: str
    validate: Callable[[dict[str, Any], str], None]
    evaluate: Callable[[dict[str, Any], int, EvaluationContext, list[LineDraft] | None], dict[str, Any]]


PRIMITIVE_DEFINITIONS: dict[str, PrimitiveDefinition] = {}


def register_primitive(definition: PrimitiveDefinition) -> None:
    if not _METER_RE.match(definition.name):
        raise ValueError("原语名称不合法")
    if definition.name in PRIMITIVE_DEFINITIONS:
        raise ValueError(f"原语已注册：{definition.name}")
    PRIMITIVE_DEFINITIONS[definition.name] = definition


def _validate_unit(params: dict[str, Any], path: str) -> None:
    _require_dict(params, path, {"unit_size", "price_micros"})
    _as_int(params.get("unit_size"), f"{path}.unit_size", min_value=1, max_value=10**15)
    _as_int(params.get("price_micros"), f"{path}.price_micros", min_value=0, max_value=MAX_AMOUNT_MICROS)


def _eval_unit(params: dict[str, Any], quantity: int, ctx: EvaluationContext, lines: list[LineDraft] | None) -> dict[str, Any]:
    unit_size = params["unit_size"]
    price = params["price_micros"]
    return {
        "amount": Fraction(quantity * price, unit_size),
        "quantity": quantity,
        "unit_size": unit_size,
        "unit_price_micros": price,
        "trace": {"primitive": "unit", "unit_size": unit_size, "price_micros": price},
    }


def _validate_tiers(params: dict[str, Any], path: str) -> None:
    _require_dict(params, path, {"tiers"})
    tiers = _require_list(params.get("tiers"), f"{path}.tiers", 64, 1)
    previous: int | None = 0
    for i, tier in enumerate(tiers):
        tier_path = f"{path}.tiers[{i}]"
        item = _require_dict(tier, tier_path, {"up_to", "unit_size", "price_micros"})
        up_to = item.get("up_to")
        if i == len(tiers) - 1:
            if up_to is not None:
                raise _err(f"{tier_path}.up_to", "最后一档必须不设上限（null），否则超出部分无法定价")
        else:
            value = _as_int(up_to, f"{tier_path}.up_to", min_value=1)
            if previous is not None and value <= previous:
                raise _err(f"{tier_path}.up_to", "分档上限必须严格递增")
            previous = value
        _as_int(item.get("unit_size"), f"{tier_path}.unit_size", min_value=1, max_value=10**15)
        _as_int(item.get("price_micros"), f"{tier_path}.price_micros", min_value=0, max_value=MAX_AMOUNT_MICROS)


def _eval_tiered_graduated(params: dict[str, Any], quantity: int, ctx: EvaluationContext, lines: list[LineDraft] | None) -> dict[str, Any]:
    remaining = quantity
    previous = 0
    total = Fraction(0)
    bands: list[dict[str, Any]] = []
    for tier in params["tiers"]:
        if remaining <= 0:
            break
        up_to = tier["up_to"]
        capacity = None if up_to is None else up_to - previous
        take = remaining if capacity is None else min(remaining, capacity)
        if take > 0:
            part = Fraction(take * tier["price_micros"], tier["unit_size"])
            total += part
            bands.append({
                "up_to": up_to, "quantity": take,
                "unit_size": tier["unit_size"], "price_micros": tier["price_micros"],
            })
            remaining -= take
            if up_to is not None:
                previous = up_to
    if remaining > 0:
        return {"amount": Fraction(0), "unpriced": True, "reason": "分档未覆盖全部数量"}
    return {
        "amount": total,
        "quantity": quantity,
        "trace": {"primitive": "tiered_graduated", "bands": bands},
    }


def _eval_tiered_volume(params: dict[str, Any], quantity: int, ctx: EvaluationContext, lines: list[LineDraft] | None) -> dict[str, Any]:
    chosen = None
    chosen_index = -1
    for i, tier in enumerate(params["tiers"]):
        if tier["up_to"] is None or quantity <= tier["up_to"]:
            chosen = tier
            chosen_index = i
            break
    if chosen is None:
        return {"amount": Fraction(0), "unpriced": True, "reason": "整单分档未找到命中档"}
    amount = Fraction(quantity * chosen["price_micros"], chosen["unit_size"])
    return {
        "amount": amount,
        "quantity": quantity,
        "unit_size": chosen["unit_size"],
        "unit_price_micros": chosen["price_micros"],
        "trace": {"primitive": "tiered_volume", "tier_index": chosen_index, "up_to": chosen["up_to"]},
    }


def _validate_package(params: dict[str, Any], path: str) -> None:
    _require_dict(params, path, {"package_size", "price_micros"})
    _as_int(params.get("package_size"), f"{path}.package_size", min_value=1, max_value=10**15)
    _as_int(params.get("price_micros"), f"{path}.price_micros", min_value=0, max_value=MAX_AMOUNT_MICROS)


def _eval_package(params: dict[str, Any], quantity: int, ctx: EvaluationContext, lines: list[LineDraft] | None) -> dict[str, Any]:
    size = params["package_size"]
    packages = (quantity + size - 1) // size if quantity > 0 else 0
    return {
        "amount": Fraction(packages * params["price_micros"], 1),
        "quantity": quantity,
        "unit_price_micros": params["price_micros"],
        "trace": {"primitive": "package", "package_size": size, "packages": packages},
    }


def _validate_basis(basis: Any, path: str) -> None:
    obj = _require_dict(basis, path, {"kind", "meter", "path"})
    kind = obj.get("kind")
    if kind == "subtotal":
        if set(obj.keys()) != {"kind"}:
            raise _err(path, "subtotal 基数不接受其他字段")
        return
    if kind == "meter":
        if set(obj.keys()) != {"kind", "meter"}:
            raise _err(path, "meter 基数需要且只需要 meter 字段")
        _valid_meter_name(obj.get("meter"), f"{path}.meter")
        return
    if kind == "field":
        if set(obj.keys()) != {"kind", "path"}:
            raise _err(path, "field 基数需要且只需要 path 字段")
        _valid_field_path(obj.get("path"), f"{path}.path")
        return
    raise _err(f"{path}.kind", "基数类型只能是 subtotal / meter / field")


def _validate_percentage(params: dict[str, Any], path: str) -> None:
    _require_dict(params, path, {"percent", "basis"})
    _as_fraction_value(params.get("percent"), f"{path}.percent", min_value=Fraction(0), max_value=Fraction(100))
    if "basis" in params:
        _validate_basis(params["basis"], f"{path}.basis")


def _resolve_basis(basis: dict[str, Any] | None, snapshot: list[LineDraft] | None, ctx: EvaluationContext) -> tuple[Fraction | None, str | None]:
    if basis is None:
        basis = {"kind": "subtotal"}
    kind = basis["kind"]
    if kind == "subtotal":
        return sum((line.amount for line in (snapshot or []) if not line.unpriced), Fraction(0)), None
    if kind == "meter":
        meter = basis["meter"]
        return sum((line.amount for line in (snapshot or []) if not line.unpriced and line.meter == meter), Fraction(0)), None
    field = basis["path"]
    found, value = _resolve_field(field, ctx)
    if not found or isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None, f"百分比基数字段缺失或不是非负整数：{field}"
    return Fraction(value, 1), None


def _eval_percentage(params: dict[str, Any], quantity: int, ctx: EvaluationContext, lines: list[LineDraft] | None) -> dict[str, Any]:
    basis, reason = _resolve_basis(params.get("basis"), lines, ctx)
    if basis is None:
        return {"amount": Fraction(0), "unpriced": True, "reason": reason or "百分比基数缺失"}
    percent = _as_fraction_value(params["percent"], "percent")
    return {
        "amount": basis * percent / 100,
        "quantity": 1,
        "basis_micros": basis,
        "trace": {"primitive": "percentage", "percent": _fraction_text(percent), "basis_micros": _fraction_text(basis)},
    }


def _validate_dimensional_matrix(params: dict[str, Any], path: str) -> None:
    _require_dict(params, path, {"dimensions", "rows"})
    dimensions = _require_list(params.get("dimensions"), f"{path}.dimensions", 8, 1)
    seen_dims: set[str] = set()
    for i, dim in enumerate(dimensions):
        dim_path = _valid_field_path(dim, f"{path}.dimensions[{i}]")
        if dim_path in seen_dims:
            raise _err(f"{path}.dimensions[{i}]", "维度重复")
        seen_dims.add(dim_path)
    rows = _require_list(params.get("rows"), f"{path}.rows", 256, 1)
    seen_rows: set[tuple[Any, ...]] = set()
    for i, row in enumerate(rows):
        row_path = f"{path}.rows[{i}]"
        item = _require_dict(row, row_path, {"match", "unit_size", "price_micros"})
        match = _require_dict(item.get("match"), f"{row_path}.match", seen_dims)
        if set(match.keys()) != seen_dims:
            raise _err(f"{row_path}.match", "每一行必须为全部维度提供取值")
        key_items: list[tuple[str, Any]] = []
        for dim in sorted(seen_dims):
            value = _scalar_json(match[dim], f"{row_path}.match.{dim}")
            if value is None:
                raise _err(f"{row_path}.match.{dim}", "维度取值不能为 null")
            key_items.append((dim, value))
        key = tuple((dim, type(value).__name__, value) for dim, value in key_items)
        if key in seen_rows:
            raise _err(f"{row_path}.match", "维度取值组合重复")
        seen_rows.add(key)
        _as_int(item.get("unit_size"), f"{row_path}.unit_size", min_value=1, max_value=10**15)
        _as_int(item.get("price_micros"), f"{row_path}.price_micros", min_value=0, max_value=MAX_AMOUNT_MICROS)


def _eval_dimensional_matrix(params: dict[str, Any], quantity: int, ctx: EvaluationContext, lines: list[LineDraft] | None) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for dim in params["dimensions"]:
        found, value = _resolve_field(dim, ctx)
        values[dim] = value if found else None
    for i, row in enumerate(params["rows"]):
        if all(_scalar_equal(values.get(dim), row["match"][dim]) for dim in params["dimensions"]):
            amount = Fraction(quantity * row["price_micros"], row["unit_size"])
            return {
                "amount": amount,
                "quantity": quantity,
                "unit_size": row["unit_size"],
                "unit_price_micros": row["price_micros"],
                "trace": {"primitive": "dimensional_matrix", "row_index": i},
            }
    return {"amount": Fraction(0), "unpriced": True, "reason": "维度矩阵没有匹配行"}


def _validate_allowance(params: dict[str, Any], path: str) -> None:
    _require_dict(params, path, {"free_quantity", "unit_size", "price_micros"})
    _as_int(params.get("free_quantity"), f"{path}.free_quantity", min_value=0, max_value=10**15)
    _as_int(params.get("unit_size"), f"{path}.unit_size", min_value=1, max_value=10**15)
    _as_int(params.get("price_micros"), f"{path}.price_micros", min_value=0, max_value=MAX_AMOUNT_MICROS)


def _eval_allowance(params: dict[str, Any], quantity: int, ctx: EvaluationContext, lines: list[LineDraft] | None) -> dict[str, Any]:
    free = params["free_quantity"]
    chargeable = max(0, quantity - free)
    amount = Fraction(chargeable * params["price_micros"], params["unit_size"])
    return {
        "amount": amount,
        "quantity": quantity,
        "unit_size": params["unit_size"],
        "unit_price_micros": params["price_micros"],
        "trace": {"primitive": "allowance", "free_quantity": free, "chargeable": chargeable},
    }


def _validate_free(params: dict[str, Any], path: str) -> None:
    _require_dict(params, path, set())


def _eval_free(params: dict[str, Any], quantity: int, ctx: EvaluationContext, lines: list[LineDraft] | None) -> dict[str, Any]:
    return {"amount": Fraction(0), "quantity": quantity, "trace": {"primitive": "free"}}


def _validate_fixed_fee(params: dict[str, Any], path: str) -> None:
    _require_dict(params, path, {"amount_micros", "count_meter"})
    _as_int(params.get("amount_micros"), f"{path}.amount_micros", min_value=0, max_value=MAX_AMOUNT_MICROS)
    if "count_meter" in params:
        _valid_meter_name(params["count_meter"], f"{path}.count_meter")


def _eval_fixed_fee(params: dict[str, Any], quantity: int, ctx: EvaluationContext, lines: list[LineDraft] | None) -> dict[str, Any]:
    count_meter = params.get("count_meter")
    count = quantity if count_meter is None else ctx.meters.get(count_meter, 0)
    amount = Fraction(params["amount_micros"] * count, 1)
    return {
        "amount": amount,
        "quantity": count,
        "unit_price_micros": params["amount_micros"],
        "trace": {"primitive": "fixed_fee", "amount_micros": params["amount_micros"], "count": count, "count_meter": count_meter},
    }


def _validate_cel_expression(params: dict[str, Any], path: str) -> None:
    _require_dict(params, path, {"expression"})
    expression = params.get("expression")
    try:
        pricing_cel.validate_expression_text(expression)
        pricing_cel.compile_expression(expression)
    except pricing_cel.CelCompileError as exc:
        raise _err(f"{path}.expression", str(exc)) from exc


def _cel_variables(ctx: EvaluationContext, subtotal_micros: int | None) -> dict[str, Any]:
    base = {}
    if isinstance(ctx.base_price, dict):
        for key in (
            "id", "version", "provider_id", "model", "native_format", "currency",
            "input_price_micros", "output_price_micros", "cache_read_price_micros",
            "cache_write_price_micros",
        ):
            value = ctx.base_price.get(key)
            if value is not None:
                base[key] = value
    variables: dict[str, Any] = {
        "meters": dict(ctx.meters),
        "context": dict(ctx.context),
        "base_price": base,
    }
    if subtotal_micros is not None:
        variables["subtotal_micros"] = subtotal_micros
        variables["total_micros"] = subtotal_micros
    return variables


def _eval_cel_expression(params: dict[str, Any], quantity: int, ctx: EvaluationContext, lines: list[LineDraft] | None) -> dict[str, Any]:
    try:
        result = pricing_cel.evaluate_expression(params["expression"], _cel_variables(ctx, None))
    except (pricing_cel.CelCompileError, pricing_cel.CelEvalError) as exc:
        raise PricingConfigError(f"CEL 表达式求值失败：{exc}") from exc
    if result < 0:
        raise PricingConfigError("CEL 表达式结果不能为负数")
    return {
        "amount": result,
        "quantity": quantity,
        "trace": {"primitive": "cel_expression", "expression": params["expression"][:200]},
    }


def _register_builtin_primitives() -> None:
    builtins = [
        PrimitiveDefinition("unit", "数量乘以单价", _validate_unit, _eval_unit),
        PrimitiveDefinition("tiered_graduated", "累进分档，每段按各自单价", _validate_tiers, _eval_tiered_graduated),
        PrimitiveDefinition("tiered_volume", "整单按命中档定价", _validate_tiers, _eval_tiered_volume),
        PrimitiveDefinition("bulk", "整单按命中档定价（tiered_volume 别名）", _validate_tiers, _eval_tiered_volume),
        PrimitiveDefinition("package", "按包取整", _validate_package, _eval_package),
        PrimitiveDefinition("percentage", "按基数的百分比", _validate_percentage, _eval_percentage),
        PrimitiveDefinition("dimensional_matrix", "按多个维度查表", _validate_dimensional_matrix, _eval_dimensional_matrix),
        PrimitiveDefinition("allowance", "免费额度或首 N 免费", _validate_allowance, _eval_allowance),
        PrimitiveDefinition("free", "免费", _validate_free, _eval_free),
        PrimitiveDefinition("fixed_fee", "固定费用", _validate_fixed_fee, _eval_fixed_fee),
        PrimitiveDefinition("cel_expression", "受控 CEL 表达式", _validate_cel_expression, _eval_cel_expression),
    ]
    for definition in builtins:
        register_primitive(definition)


_register_builtin_primitives()

# ── 规则集校验 ────────────────────────────────────────────────────

EFFECTS = ("multiply", "override_component", "add_fixed", "percent_of", "exempt", "cap")
CREDIT_PRIMITIVES = ("cel_expression", "price_equivalent", "per_call", "fixed")


def _validate_rule_json_size(rule_json: Any, path: str) -> None:
    try:
        encoded = json.dumps(rule_json, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise _err(path, "必须是可序列化的 JSON") from exc
    if len(encoded.encode("utf-8")) > MAX_RULE_JSON_BYTES:
        raise _err(path, f"规则 JSON 超过上限 {MAX_RULE_JSON_BYTES} 字节")


def _validate_modifier_params(effect: str, params: dict[str, Any], path: str) -> None:
    if effect == "multiply":
        _require_dict(params, path, {"factor", "numerator", "denominator"})
        if "factor" in params:
            if "numerator" in params or "denominator" in params:
                raise _err(path, "factor 与 numerator / denominator 只能二选一")
            _as_fraction_value(params["factor"], f"{path}.factor", min_value=Fraction(0))
        else:
            if "numerator" not in params or "denominator" not in params:
                raise _err(path, "multiply 需要 factor 或 numerator + denominator")
            _as_int(params["numerator"], f"{path}.numerator", min_value=0)
            _as_int(params["denominator"], f"{path}.denominator", min_value=1)
        return
    if effect == "override_component":
        _require_dict(params, path, {"primitive", "params"})
        primitive = params.get("primitive")
        if not isinstance(primitive, str) or primitive not in PRIMITIVE_DEFINITIONS:
            raise _err(f"{path}.primitive", f"未知原语：{primitive!r}")
        if primitive == "percentage":
            raise _err(f"{path}.primitive", "override_component 不能用 percentage，请用 percent_of")
        PRIMITIVE_DEFINITIONS[primitive].validate(params.get("params"), f"{path}.params")
        return
    if effect == "add_fixed":
        _require_dict(params, path, {"amount_micros", "meter"})
        _as_int(params.get("amount_micros"), f"{path}.amount_micros", min_value=0, max_value=MAX_AMOUNT_MICROS)
        if "meter" in params:
            _valid_meter_name(params["meter"], f"{path}.meter")
        return
    if effect == "percent_of":
        _require_dict(params, path, {"percent", "basis", "free_threshold_micros", "min_micros", "meter"})
        _as_fraction_value(params.get("percent"), f"{path}.percent", min_value=Fraction(0), max_value=Fraction(100))
        if "basis" in params:
            _validate_basis(params["basis"], f"{path}.basis")
        if "free_threshold_micros" in params:
            _as_int(params["free_threshold_micros"], f"{path}.free_threshold_micros", min_value=0, max_value=MAX_AMOUNT_MICROS)
        if "min_micros" in params:
            _as_int(params["min_micros"], f"{path}.min_micros", min_value=0, max_value=MAX_AMOUNT_MICROS)
        if "meter" in params:
            _valid_meter_name(params["meter"], f"{path}.meter")
        return
    if effect == "exempt":
        _require_dict(params, path, set())
        return
    if effect == "cap":
        _require_dict(params, path, {"max_micros"})
        _as_int(params.get("max_micros"), f"{path}.max_micros", min_value=0, max_value=MAX_AMOUNT_MICROS)
        return
    raise _err(path, f"不认识的修饰效果：{effect}")


def _validate_credit_params(primitive: str, params: dict[str, Any], path: str) -> None:
    if primitive == "cel_expression":
        _require_dict(params, path, {"expression"})
        expression = params.get("expression")
        try:
            pricing_cel.validate_expression_text(expression)
            pricing_cel.compile_expression(expression)
        except pricing_cel.CelCompileError as exc:
            raise _err(f"{path}.expression", str(exc)) from exc
        return
    if primitive == "price_equivalent":
        _require_dict(params, path, {"micros_per_credit"})
        _as_int(params.get("micros_per_credit"), f"{path}.micros_per_credit", min_value=1, max_value=MAX_AMOUNT_MICROS)
        return
    if primitive == "per_call":
        _require_dict(params, path, {"credits_per_call", "count_meter"})
        _as_int(params.get("credits_per_call"), f"{path}.credits_per_call", min_value=0, max_value=MAX_AMOUNT_MICROS)
        if "count_meter" in params:
            _valid_meter_name(params["count_meter"], f"{path}.count_meter")
        return
    if primitive == "fixed":
        _require_dict(params, path, {"credits"})
        _as_int(params.get("credits"), f"{path}.credits", min_value=0, max_value=MAX_AMOUNT_MICROS)
        return
    raise _err(path, f"不认识的积分原语：{primitive}")


def _validate_rule_set(rule_json: Any, path: str) -> None:
    obj = _require_dict(rule_json, path, {"include_base_price", "components", "modifiers", "credits"})
    _validate_rule_json_size(obj, path)
    if "include_base_price" in obj and not isinstance(obj["include_base_price"], bool):
        raise _err(f"{path}.include_base_price", "必须是布尔值")
    seen_ids: set[str] = set()

    components = _require_list(obj.get("components", []), f"{path}.components", 64)
    for i, component in enumerate(components):
        cpath = f"{path}.components[{i}]"
        item = _require_dict(component, cpath, {"id", "meter", "primitive", "params", "when", "price_tag"})
        if "id" in item:
            cid = _valid_rule_id(item["id"], f"{cpath}.id")
            if cid in seen_ids:
                raise _err(f"{cpath}.id", f"编号重复：{cid}")
            seen_ids.add(cid)
        _valid_meter_name(item.get("meter"), f"{cpath}.meter")
        primitive = item.get("primitive")
        if not isinstance(primitive, str) or primitive not in PRIMITIVE_DEFINITIONS:
            raise _err(f"{cpath}.primitive", f"未知原语：{primitive!r}")
        PRIMITIVE_DEFINITIONS[primitive].validate(item.get("params"), f"{cpath}.params")
        if "when" in item:
            validate_condition(item["when"], f"{cpath}.when")
        if "price_tag" in item:
            tag = item["price_tag"]
            if not isinstance(tag, str) or not tag.strip() or len(tag) > 128 or any(ord(ch) < 32 for ch in tag):
                raise _err(f"{cpath}.price_tag", "price_tag 必须是 1 到 128 个字符且不含控制字符的文本")

    modifiers = _require_list(obj.get("modifiers", []), f"{path}.modifiers", 64)
    for i, modifier in enumerate(modifiers):
        mpath = f"{path}.modifiers[{i}]"
        item = _require_dict(
            modifier, mpath,
            {"id", "effect", "params", "when", "target_meter", "priority", "stack_group", "stack_policy"},
        )
        mid = _valid_rule_id(item.get("id"), f"{mpath}.id")
        if mid in seen_ids:
            raise _err(f"{mpath}.id", f"编号重复：{mid}")
        seen_ids.add(mid)
        effect = item.get("effect")
        if not isinstance(effect, str) or effect not in EFFECTS:
            raise _err(f"{mpath}.effect", f"不认识的修饰效果：{effect!r}")
        if "target_meter" in item:
            _valid_meter_name(item["target_meter"], f"{mpath}.target_meter")
        if effect == "override_component" and "target_meter" not in item:
            raise _err(f"{mpath}.target_meter", "override_component 必须指定 target_meter")
        if effect != "multiply" and ("stack_group" in item or "stack_policy" in item):
            raise _err(mpath, "stack_group / stack_policy 只适用于 multiply")
        if "stack_group" in item:
            _valid_rule_id(item["stack_group"], f"{mpath}.stack_group")
        if "stack_policy" in item and item["stack_policy"] not in ("multiply", "max", "replace"):
            raise _err(f"{mpath}.stack_policy", "只能是 multiply / max / replace")
        if "priority" in item:
            _as_int(item["priority"], f"{mpath}.priority", min_value=0, max_value=10000)
        if "when" in item:
            validate_condition(item["when"], f"{mpath}.when")
        _validate_modifier_params(effect, item.get("params"), f"{mpath}.params")

    groups: dict[str, list[dict[str, Any]]] = {}
    for item in modifiers:
        if item.get("effect") == "multiply" and "stack_group" in item:
            groups.setdefault(item["stack_group"], []).append(item)
    for name, members in groups.items():
        targets = {member.get("target_meter") for member in members}
        if len(targets) != 1:
            raise _err(f"{path}.modifiers", f"同一 stack_group（{name}）的 target_meter 必须一致")
        policies = {member.get("stack_policy", "multiply") for member in members}
        if len(policies) != 1:
            raise _err(f"{path}.modifiers", f"同一 stack_group（{name}）的 stack_policy 必须一致")
        if "replace" in policies:
            priorities = [member.get("priority", 0) for member in members]
            if len(set(priorities)) != len(priorities):
                raise _err(f"{path}.modifiers", f"stack_group（{name}）使用 replace 时 priority 不能重复")

    credits = _require_list(obj.get("credits", []), f"{path}.credits", 32)
    for i, credit in enumerate(credits):
        crpath = f"{path}.credits[{i}]"
        item = _require_dict(credit, crpath, {"id", "primitive", "params", "when", "priority", "price_tag"})
        cid = _valid_rule_id(item.get("id"), f"{crpath}.id")
        if cid in seen_ids:
            raise _err(f"{crpath}.id", f"编号重复：{cid}")
        seen_ids.add(cid)
        primitive = item.get("primitive")
        if not isinstance(primitive, str) or primitive not in CREDIT_PRIMITIVES:
            raise _err(f"{crpath}.primitive", f"不认识的积分原语：{primitive!r}")
        _validate_credit_params(primitive, item.get("params"), f"{crpath}.params")
        if "when" in item:
            validate_condition(item["when"], f"{crpath}.when")
        if "priority" in item:
            _as_int(item["priority"], f"{crpath}.priority", min_value=0, max_value=10000)
        if "price_tag" in item:
            tag = item["price_tag"]
            if not isinstance(tag, str) or not tag.strip() or len(tag) > 128 or any(ord(ch) < 32 for ch in tag):
                raise _err(f"{crpath}.price_tag", "price_tag 必须是 1 到 128 个字符且不含控制字符的文本")


def _wrap_primitive_rule(rule_json: Any, primitive: str, path: str) -> dict[str, Any]:
    obj = _require_dict(
        rule_json, path,
        {"id", "meter", "params", "include_base_price", "modifiers", "credits", "when", "price_tag"},
    )
    component: dict[str, Any] = {
        "meter": obj.get("meter"),
        "primitive": primitive,
        "params": obj.get("params"),
    }
    for key in ("id", "when", "price_tag"):
        if key in obj:
            component[key] = obj[key]
    wrapped: dict[str, Any] = {
        "include_base_price": obj.get("include_base_price", False),
        "components": [component],
    }
    for key in ("modifiers", "credits"):
        if key in obj:
            wrapped[key] = obj[key]
    return wrapped


# ── 定价模型类型（插件注册表） ────────────────────────────────────

@dataclass(frozen=True)
class PricingModelTypeDefinition:
    name: str
    description: str
    validate: Callable[[Any, str], None]
    evaluate: Callable[[Any, EvaluationContext], RuleOutcome]
    includes_base_price: Callable[[Any], bool] = lambda _rule_json: False


PRICING_MODEL_TYPES: dict[str, PricingModelTypeDefinition] = {}


def register_pricing_model_type(definition: PricingModelTypeDefinition) -> None:
    if not isinstance(definition.name, str) or not _RULE_ID_RE.match(definition.name):
        raise ValueError("pricing_model_type 名称不合法")
    if definition.name in PRICING_MODEL_TYPES:
        raise ValueError(f"pricing_model_type 已注册：{definition.name}")
    PRICING_MODEL_TYPES[definition.name] = definition


def validate_rule_document(pricing_model_type: Any, rule_json: Any) -> None:
    if not isinstance(pricing_model_type, str) or not pricing_model_type:
        raise PricingConfigError("缺少 pricing_model_type")
    definition = PRICING_MODEL_TYPES.get(pricing_model_type)
    if definition is None:
        raise PricingConfigError(f"未知定价模型类型(pricing_model_type)：{pricing_model_type}")
    definition.validate(rule_json, "rule")


def rule_includes_base_price(pricing_model_type: Any, rule_json: Any) -> bool:
    definition = PRICING_MODEL_TYPES.get(str(pricing_model_type or ""))
    if definition is None:
        return False
    try:
        return bool(definition.includes_base_price(rule_json))
    except Exception:  # noqa: BLE001 - 非法规则在 validate 阶段已拒绝
        return False

# ── 求值实现 ──────────────────────────────────────────────────────

def _add_tag(tags: list[str], tag: str) -> None:
    if tag and tag not in tags:
        tags.append(tag)


def _base_price_lines(ctx: EvaluationContext) -> tuple[list[LineDraft], list[dict[str, Any]], list[str], list[str], set[str]]:
    lines: list[LineDraft] = []
    trace: list[dict[str, Any]] = []
    tags: list[str] = []
    reasons: list[str] = []
    covered: set[str] = set()
    base = ctx.base_price
    if not isinstance(base, dict):
        reason = "缺少匹配的基础价格条目"
        trace.append({"step": "base_price", "status": "unpriced", "reason": reason})
        return lines, trace, tags, [reason], covered
    base_id = base.get("id")
    base_version = base.get("version")
    label = f"base_price:{base_id or 'unknown'}@v{base_version if base_version is not None else '?'}"
    present = [meter for meter in TOKEN_METERS if meter in ctx.meters]
    for meter in present:
        covered.add(meter)
        quantity = ctx.meters[meter]
        field_name = BASE_PRICE_FIELDS[meter]
        if field_name not in base or base.get(field_name) is None:
            if quantity > 0:
                reason = f"基础价格缺少 {field_name}（计量器 {meter}）"
                lines.append(LineDraft(
                    meter=meter, primitive="unit", quantity=quantity, amount=Fraction(0),
                    price_tag="unpriced", unpriced=True, unpriced_reason=reason,
                    trace=[{"step": "base_price", "id": base_id, "version": base_version, "meter": meter, "missing_field": field_name}],
                ))
                reasons.append(reason)
            continue
        price = base.get(field_name)
        if isinstance(price, bool) or not isinstance(price, int) or price < 0:
            raise PricingConfigError(f"基础价格字段不合法：{field_name}")
        amount = Fraction(quantity * price, 1_000_000)
        tag = f"{label}:{meter}"
        lines.append(LineDraft(
            meter=meter, primitive="unit", quantity=quantity, amount=amount,
            price_tag=tag, unit_size=1_000_000, unit_price_micros=price,
            trace=[{
                "step": "base_price", "id": base_id, "version": base_version,
                "meter": meter, "price_field": field_name, "price_micros": price,
            }],
        ))
        _add_tag(tags, tag)
    trace.append({
        "step": "base_price",
        "status": "priced" if not reasons else "unpriced",
        "id": base_id,
        "version": base_version,
        "currency": base.get("currency"),
    })
    return lines, trace, tags, reasons, covered


def _multiply_factor(params: dict[str, Any]) -> Fraction:
    if "factor" in params:
        return _as_fraction_value(params["factor"], "factor", min_value=Fraction(0))
    return Fraction(params["numerator"], params["denominator"])


def _sort_key_priority_id(item: dict[str, Any]) -> tuple[int, str]:
    return (int(item.get("priority", 0)), str(item.get("id") or ""))


def _component_id(component: dict[str, Any]) -> str:
    return str(component.get("id") or f"{component['meter']}:{component['primitive']}")


def _resolve_target_lines(lines: list[LineDraft], target_meter: str | None) -> list[LineDraft]:
    if target_meter is None:
        return lines
    return [line for line in lines if line.meter == target_meter]


def _eval_rule_set(rule_json: dict[str, Any], ctx: EvaluationContext) -> RuleOutcome:
    lines: list[LineDraft] = []
    credits_drafts: list[CreditDraft] = []
    trace: list[dict[str, Any]] = []
    tags: list[str] = []
    unpriced_reasons: list[str] = []
    covered: set[str] = set()

    if rule_json.get("include_base_price", False):
        base_lines, base_trace, base_tags, base_reasons, base_covered = _base_price_lines(ctx)
        lines.extend(base_lines)
        trace.extend(base_trace)
        for tag in base_tags:
            _add_tag(tags, tag)
        unpriced_reasons.extend(base_reasons)
        covered.update(base_covered)

    components = rule_json.get("components", [])
    deferred_percentages: list[tuple[str, dict[str, Any]]] = []
    for component in sorted(components, key=lambda c: (_component_id(c), c["meter"], c["primitive"])):
        cid = _component_id(component)
        if "when" in component and not evaluate_condition(component["when"], ctx):
            trace.append({"step": "component", "id": cid, "skipped": "condition_false"})
            continue
        primitive = component["primitive"]
        meter = component["meter"]
        tag = component.get("price_tag") or f"rule:{cid}"
        if primitive == "percentage":
            deferred_percentages.append((cid, component))
            continue
        quantity = ctx.meters.get(meter, 0)
        covered.add(meter)
        try:
            outcome = PRIMITIVE_DEFINITIONS[primitive].evaluate(component["params"], quantity, ctx, lines)
        except PricingConfigError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise PricingConfigError(f"原语 {primitive} 求值失败：{type(exc).__name__}") from exc
        line_quantity = int(outcome.get("quantity", quantity))
        amount = outcome.get("amount", Fraction(0))
        if not isinstance(amount, Fraction):
            amount = Fraction(amount)
        unpriced = bool(outcome.get("unpriced"))
        reason = outcome.get("reason")
        if unpriced:
            reason = str(reason or f"原语 {primitive} 未能定价")
            unpriced_reasons.append(f"计量器 {meter}：{reason}")
        lines.append(LineDraft(
            meter=meter, primitive=primitive, quantity=line_quantity, amount=amount,
            price_tag=tag if not unpriced else "unpriced",
            unit_price_micros=outcome.get("unit_price_micros"),
            unit_size=outcome.get("unit_size"),
            basis_micros=outcome.get("basis_micros"),
            unpriced=unpriced, unpriced_reason=reason if unpriced else None,
            trace=[{"step": "component", "id": cid, **dict(outcome.get("trace") or {})}],
        ))
        if not unpriced:
            _add_tag(tags, tag)
        trace.append({
            "step": "component", "id": cid, "meter": meter, "primitive": primitive,
            "quantity": line_quantity, "price_tag": tag,
            "status": "unpriced" if unpriced else "priced",
        })

    for meter, quantity in sorted(ctx.meters.items()):
        if quantity > 0 and meter not in covered:
            reason = f"缺少覆盖计量器 {meter} 的价格或规则组件"
            lines.append(LineDraft(
                meter=meter, primitive="uncovered", quantity=quantity, amount=Fraction(0),
                price_tag="unpriced", unpriced=True, unpriced_reason=reason,
                trace=[{"step": "coverage", "meter": meter, "status": "unpriced"}],
            ))
            unpriced_reasons.append(reason)
            trace.append({"step": "coverage", "meter": meter, "status": "unpriced"})

    active_modifiers: list[dict[str, Any]] = []
    for modifier in sorted(rule_json.get("modifiers", []), key=_sort_key_priority_id):
        if "when" in modifier and not evaluate_condition(modifier["when"], ctx):
            trace.append({"step": "modifier", "id": modifier["id"], "effect": modifier["effect"], "skipped": "condition_false"})
            continue
        active_modifiers.append(modifier)

    for modifier in sorted(
        [m for m in active_modifiers if m["effect"] == "override_component"],
        key=_sort_key_priority_id,
    ):
        mid = modifier["id"]
        target = modifier["target_meter"]
        params = modifier["params"]
        matched = [line for line in lines if line.meter == target and not line.unpriced]
        for line in matched:
            try:
                outcome = PRIMITIVE_DEFINITIONS[params["primitive"]].evaluate(params["params"], line.quantity, ctx, lines)
            except PricingConfigError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise PricingConfigError(f"修饰 {mid} 覆盖求值失败：{type(exc).__name__}") from exc
            line.trace.append({"step": "modifier", "id": mid, "effect": "override_component", "primitive": params["primitive"]})
            if outcome.get("unpriced"):
                reason = str(outcome.get("reason") or f"修饰 {mid} 覆盖后无法定价")
                line.unpriced = True
                line.unpriced_reason = reason
                line.amount = Fraction(0)
                line.price_tag = "unpriced"
                unpriced_reasons.append(f"计量器 {line.meter}：{reason}")
                continue
            line.primitive = params["primitive"]
            line.amount = outcome.get("amount", Fraction(0))
            line.unit_price_micros = outcome.get("unit_price_micros")
            line.unit_size = outcome.get("unit_size")
            line.basis_micros = outcome.get("basis_micros")
        _add_tag(tags, f"modifier:{mid}")
        trace.append({"step": "modifier", "id": mid, "effect": "override_component", "target_meter": target, "matched_lines": len(matched)})

    multiply_mods = [m for m in active_modifiers if m["effect"] == "multiply"]
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for modifier in multiply_mods:
        key = (modifier.get("stack_group") or f"__single__:{modifier['id']}", modifier.get("target_meter") or "*")
        groups.setdefault(key, []).append(modifier)
    ordered_groups = sorted(groups.items(), key=lambda item: (min(int(m.get("priority", 0)) for m in item[1]), item[0][0], item[0][1]))
    for (group_name, target_key), members in ordered_groups:
        factor_items = [(m["id"], _multiply_factor(m["params"]), int(m.get("priority", 0))) for m in members]
        policy = members[0].get("stack_policy", "multiply")
        if policy == "multiply":
            combined = Fraction(1, 1)
            for _mid, factor, _prio in factor_items:
                combined *= factor
        elif policy == "max":
            combined = max(factor for _mid, factor, _prio in factor_items)
        else:
            chosen = max(factor_items, key=lambda item: (item[2], item[0]))
            combined = chosen[1]
        target_meter = None if target_key == "*" else target_key
        matched = [line for line in _resolve_target_lines(lines, target_meter) if not line.unpriced]
        for line in matched:
            line.amount = line.amount * combined
            line.trace.append({
                "step": "modifier", "effect": "multiply",
                "ids": [m["id"] for m in members], "factor": _fraction_text(combined),
            })
        for modifier in members:
            _add_tag(tags, f"modifier:{modifier['id']}")
        trace.append({
            "step": "modifier", "effect": "multiply", "group": group_name,
            "ids": [m["id"] for m in members], "target_meter": target_meter,
            "stack_policy": policy, "factor": _fraction_text(combined),
            "matched_lines": len(matched),
        })

    for modifier in sorted(
        [m for m in active_modifiers if m["effect"] == "add_fixed"],
        key=_sort_key_priority_id,
    ):
        params = modifier["params"]
        mid = modifier["id"]
        meter = params.get("meter") or "fixed_fee"
        amount = Fraction(params["amount_micros"], 1)
        tag = f"modifier:{mid}"
        lines.append(LineDraft(
            meter=meter, primitive="fixed_fee", quantity=1, amount=amount,
            price_tag=tag, unit_price_micros=params["amount_micros"],
            trace=[{"step": "modifier", "id": mid, "effect": "add_fixed", "amount_micros": params["amount_micros"]}],
        ))
        _add_tag(tags, tag)
        trace.append({"step": "modifier", "id": mid, "effect": "add_fixed", "meter": meter, "amount_micros": params["amount_micros"]})

    snapshot_lines = list(lines)
    for cid, component in sorted(deferred_percentages, key=lambda item: item[0]):
        meter = component["meter"]
        tag = component.get("price_tag") or f"rule:{cid}"
        try:
            outcome = PRIMITIVE_DEFINITIONS["percentage"].evaluate(component["params"], ctx.meters.get(meter, 0), ctx, snapshot_lines)
        except PricingConfigError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise PricingConfigError(f"百分比组件 {cid} 求值失败：{type(exc).__name__}") from exc
        basis_field = outcome.get("basis_micros")
        unpriced = bool(outcome.get("unpriced"))
        reason = outcome.get("reason")
        if unpriced:
            reason = str(reason or "百分比基数缺失")
            unpriced_reasons.append(f"计量器 {meter}：{reason}")
        lines.append(LineDraft(
            meter=meter, primitive="percentage", quantity=1,
            amount=outcome.get("amount", Fraction(0)),
            price_tag=tag if not unpriced else "unpriced",
            basis_micros=basis_field,
            unpriced=unpriced, unpriced_reason=reason if unpriced else None,
            trace=[{"step": "component", "id": cid, **dict(outcome.get("trace") or {})}],
        ))
        if not unpriced:
            _add_tag(tags, tag)
        trace.append({"step": "component", "id": cid, "meter": meter, "primitive": "percentage", "status": "unpriced" if unpriced else "priced"})

    for modifier in sorted(
        [m for m in active_modifiers if m["effect"] == "percent_of"],
        key=_sort_key_priority_id,
    ):
        mid = modifier["id"]
        params = modifier["params"]
        basis_spec = params.get("basis")
        if basis_spec is None:
            basis_spec = (
                {"kind": "meter", "meter": modifier["target_meter"]}
                if modifier.get("target_meter")
                else {"kind": "subtotal"}
            )
        basis_value, basis_reason = _resolve_basis(basis_spec, snapshot_lines, ctx)
        meter = params.get("meter") or "percentage_fee"
        tag = f"modifier:{mid}"
        if basis_value is None:
            reason = basis_reason or "百分比基数缺失"
            unpriced_reasons.append(f"计量器 {meter}：{reason}")
            lines.append(LineDraft(
                meter=meter, primitive="percentage", quantity=1, amount=Fraction(0),
                price_tag="unpriced", unpriced=True, unpriced_reason=reason,
                trace=[{"step": "modifier", "id": mid, "effect": "percent_of", "status": "unpriced"}],
            ))
            trace.append({"step": "modifier", "id": mid, "effect": "percent_of", "status": "unpriced", "reason": reason})
            continue
        free_threshold = int(params.get("free_threshold_micros", 0))
        chargeable = max(Fraction(0), basis_value - Fraction(free_threshold, 1))
        percent = _as_fraction_value(params["percent"], "percent")
        amount = chargeable * percent / 100
        minimum = int(params.get("min_micros", 0))
        if amount < Fraction(minimum, 1):
            amount = Fraction(minimum, 1)
        lines.append(LineDraft(
            meter=meter, primitive="percentage", quantity=1, amount=amount,
            price_tag=tag, basis_micros=basis_value,
            trace=[{
                "step": "modifier", "id": mid, "effect": "percent_of",
                "percent": _fraction_text(percent), "basis_micros": _fraction_text(basis_value),
                "free_threshold_micros": free_threshold, "min_micros": minimum,
            }],
        ))
        _add_tag(tags, tag)
        trace.append({
            "step": "modifier", "id": mid, "effect": "percent_of", "meter": meter,
            "percent": _fraction_text(percent), "basis_micros": _fraction_text(basis_value),
            "amount": _fraction_text(amount),
        })

    for modifier in sorted(
        [m for m in active_modifiers if m["effect"] == "exempt"],
        key=_sort_key_priority_id,
    ):
        mid = modifier["id"]
        target = modifier.get("target_meter")
        matched = [line for line in _resolve_target_lines(lines, target) if not line.unpriced]
        for line in matched:
            previous = line.amount
            line.amount = Fraction(0)
            line.trace.append({"step": "modifier", "id": mid, "effect": "exempt", "before": _fraction_text(previous)})
        _add_tag(tags, f"modifier:{mid}")
        trace.append({"step": "modifier", "id": mid, "effect": "exempt", "target_meter": target, "matched_lines": len(matched)})

    for modifier in sorted(
        [m for m in active_modifiers if m["effect"] == "cap"],
        key=_sort_key_priority_id,
    ):
        mid = modifier["id"]
        target = modifier.get("target_meter")
        max_micros = modifier["params"]["max_micros"]
        matched = [line for line in _resolve_target_lines(lines, target) if not line.unpriced]
        total = sum((line.amount for line in matched), Fraction(0))
        if total > Fraction(max_micros, 1) and total > 0:
            scale = Fraction(max_micros, 1) / total
            for line in matched:
                line.amount = line.amount * scale
                line.trace.append({"step": "modifier", "id": mid, "effect": "cap", "scale": _fraction_text(scale)})
            trace.append({
                "step": "modifier", "id": mid, "effect": "cap", "target_meter": target,
                "before": _fraction_text(total), "max_micros": max_micros, "applied": True,
            })
        else:
            trace.append({
                "step": "modifier", "id": mid, "effect": "cap", "target_meter": target,
                "before": _fraction_text(total), "max_micros": max_micros, "applied": False,
            })
        _add_tag(tags, f"modifier:{mid}")

    unpriced_now = bool(unpriced_reasons) or any(line.unpriced for line in lines)
    if unpriced_now:
        trace.append({"step": "credits", "status": "skipped", "reason": "unpriced"})
    else:
        subtotal_exact = sum((line.amount for line in lines if not line.unpriced), Fraction(0))
        subtotal_micros = _round_half_up(subtotal_exact)
        for credit in sorted(rule_json.get("credits", []), key=_sort_key_priority_id):
            cid = credit["id"]
            if "when" in credit and not evaluate_condition(credit["when"], ctx):
                trace.append({"step": "credit", "id": cid, "skipped": "condition_false"})
                continue
            primitive = credit["primitive"]
            params = credit["params"]
            tag = credit.get("price_tag") or f"credit:{cid}"
            if primitive == "cel_expression":
                try:
                    value = pricing_cel.evaluate_expression(
                        params["expression"], _cel_variables(ctx, subtotal_micros)
                    )
                except (pricing_cel.CelCompileError, pricing_cel.CelEvalError) as exc:
                    raise PricingConfigError(f"积分表达式求值失败（{cid}）：{exc}") from exc
                detail = {"expression": params["expression"][:200]}
            elif primitive == "price_equivalent":
                value = subtotal_exact / params["micros_per_credit"]
                detail = {"micros_per_credit": params["micros_per_credit"], "total_exact_micros": _fraction_text(subtotal_exact)}
            elif primitive == "per_call":
                count_meter = params.get("count_meter")
                count = 1 if count_meter is None else ctx.meters.get(count_meter, 0)
                value = Fraction(params["credits_per_call"] * count, 1)
                detail = {"credits_per_call": params["credits_per_call"], "count": count}
            else:
                value = Fraction(params["credits"], 1)
                detail = {"credits": params["credits"]}
            if value < 0:
                raise PricingConfigError(f"积分结果不能为负数：{cid}")
            credits_drafts.append(CreditDraft(
                id=cid, primitive=primitive, credits=value, price_tag=tag,
                trace=[{"step": "credit", "id": cid, "primitive": primitive, **detail}],
            ))
            _add_tag(tags, tag)
            trace.append({
                "step": "credit", "id": cid, "primitive": primitive,
                "credits": _fraction_text(value), "price_tag": tag,
            })

    return RuleOutcome(
        lines=lines,
        credits=credits_drafts,
        trace=trace,
        price_tags=tags,
        unpriced_reasons=unpriced_reasons,
    )


def _register_builtin_pricing_model_types() -> None:
    def primitive_validate(primitive: str) -> Callable[[Any, str], None]:
        def run(rule_json: Any, path: str) -> None:
            _validate_rule_set(_wrap_primitive_rule(rule_json, primitive, path), path)
        return run

    def primitive_evaluate(primitive: str) -> Callable[[Any, EvaluationContext], RuleOutcome]:
        def run(rule_json: Any, ctx: EvaluationContext) -> RuleOutcome:
            return _eval_rule_set(_wrap_primitive_rule(rule_json, primitive, "rule"), ctx)
        return run

    register_pricing_model_type(PricingModelTypeDefinition(
        name="rule_set",
        description="组合规则集：基础价 + 组件 + 修饰 + 积分",
        validate=_validate_rule_set,
        evaluate=_eval_rule_set,
        includes_base_price=lambda rule_json: bool(rule_json.get("include_base_price", False)) if isinstance(rule_json, dict) else False,
    ))
    for primitive, definition in PRIMITIVE_DEFINITIONS.items():
        register_pricing_model_type(PricingModelTypeDefinition(
            name=primitive,
            description=f"单计量器原语规则：{definition.description}",
            validate=primitive_validate(primitive),
            evaluate=primitive_evaluate(primitive),
            includes_base_price=lambda rule_json: bool(rule_json.get("include_base_price", False)) if isinstance(rule_json, dict) else False,
        ))


_register_builtin_pricing_model_types()


def _build_context(
    *,
    meters: Any,
    context: Any,
    event_time: Any,
    base_price: Any,
    currency: Any,
) -> EvaluationContext:
    if not isinstance(meters, dict):
        raise PricingInputError("meters 必须是对象")
    if len(meters) > 64:
        raise PricingInputError("meters 最多 64 个计量器")
    clean_meters: dict[str, int] = {}
    for key, value in meters.items():
        if not isinstance(key, str) or not _METER_RE.match(key):
            raise PricingInputError(f"计量器名不合法：{key!r}")
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise PricingInputError(f"计量值必须是非负整数：meters.{key}")
        if value > MAX_USAGE_VALUE:
            raise PricingInputError(f"计量值超出上限：meters.{key}")
        clean_meters[key] = value
    if not isinstance(context, dict):
        raise PricingInputError("context 必须是对象")
    _validate_context_value(context, "context")
    event_dt, event_unix = _parse_event_time(event_time)
    if base_price is not None and not isinstance(base_price, dict):
        raise PricingInputError("base_price 必须是对象或 null")
    if currency is not None and (not isinstance(currency, str) or currency not in ("USD", "CNY")):
        raise PricingInputError("currency 只能是 USD / CNY")
    return EvaluationContext(
        meters=clean_meters,
        context=dict(context),
        event_time=event_time,
        event_dt_utc=event_dt,
        event_unix=event_unix,
        base_price=dict(base_price) if isinstance(base_price, dict) else None,
        currency=currency,
    )


def evaluate_rule_document(
    pricing_model_type: Any,
    rule_json: Any,
    *,
    meters: Any,
    context: Any,
    event_time: Any,
    base_price: Any = None,
    currency: Any = None,
) -> dict[str, Any]:
    ctx = _build_context(
        meters=meters, context=context, event_time=event_time,
        base_price=base_price, currency=currency,
    )
    validate_rule_document(pricing_model_type, rule_json)
    definition = PRICING_MODEL_TYPES[pricing_model_type]
    try:
        outcome = definition.evaluate(rule_json, ctx)
    except PricingConfigError:
        raise
    except PricingInputError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise PricingConfigError(f"定价求值失败：{type(exc).__name__}") from exc
    if not isinstance(outcome, RuleOutcome):
        raise PricingConfigError("定价模型求值器返回的结果类型不合法")
    return _finalize_outcome(outcome, pricing_model_type, ctx)


def _finalize_outcome(outcome: RuleOutcome, pricing_model_type: str, ctx: EvaluationContext) -> dict[str, Any]:
    reasons: list[str] = []
    for reason in outcome.unpriced_reasons:
        if reason and reason not in reasons:
            reasons.append(reason)
    lines_out: list[dict[str, Any]] = []
    tags: list[str] = list(outcome.price_tags)
    total_micros = 0
    any_unpriced = False
    for line in outcome.lines:
        if line.unpriced:
            any_unpriced = True
            if line.unpriced_reason and line.unpriced_reason not in reasons:
                reasons.append(line.unpriced_reason)
            amount_micros: int | None = None
        else:
            amount_micros = _round_half_up(line.amount)
            total_micros += amount_micros
            if not line.price_tag or line.price_tag == "unpriced":
                raise PricingConfigError("计价行缺少 price_tag")
            _add_tag(tags, line.price_tag)
        if line.unpriced and line.price_tag and line.price_tag != "unpriced":
            _add_tag(tags, line.price_tag)
        public_line: dict[str, Any] = {
            "meter": line.meter,
            "primitive": line.primitive,
            "quantity": line.quantity,
            "unit_size": line.unit_size,
            "unit_price_micros": line.unit_price_micros,
            "basis_micros": _round_half_up(line.basis_micros) if line.basis_micros is not None else None,
            "amount_micros": amount_micros,
            "unpriced": line.unpriced,
            "price_tag": line.price_tag,
            "trace": list(line.trace),
        }
        if line.unpriced:
            public_line["unpriced_reason"] = line.unpriced_reason
        lines_out.append(public_line)

    unpriced = any_unpriced or bool(reasons)
    credits_out: list[dict[str, Any]] = []
    if unpriced:
        total_micros_value: int | None = None
        total_credits: int | None = None
    else:
        total_micros_value = total_micros
        credit_sum = 0
        for credit in outcome.credits:
            rounded = _round_half_up(credit.credits)
            credit_sum += rounded
            if credit.price_tag and credit.price_tag != "unpriced":
                _add_tag(tags, credit.price_tag)
            credits_out.append({
                "id": credit.id,
                "primitive": credit.primitive,
                "credits": rounded,
                "price_tag": credit.price_tag,
                "trace": list(credit.trace),
            })
        total_credits = credit_sum

    trace = list(outcome.trace)
    trace.append({
        "step": "result",
        "status": "unpriced" if unpriced else "priced",
        "total_micros": total_micros_value,
        "total_credits": total_credits,
    })
    return {
        "pricing_model_type": pricing_model_type,
        "status": "unpriced" if unpriced else "priced",
        "currency": ctx.currency,
        "event_time": ctx.event_time,
        "total_micros": total_micros_value,
        "total_credits": total_credits,
        "lines": lines_out,
        "credits": credits_out,
        "price_tags": tags,
        "trace": trace,
        "unpriced_reasons": reasons if unpriced else [],
    }
