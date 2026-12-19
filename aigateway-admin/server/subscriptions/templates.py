"""订阅方案模板（M5.15）：加载、校验与按模板键/模型匹配纯函数。

模板文件 official_subscription_templates.json 随管理面代码只读发布；固定档位、金额、额度池、
积分规则与模型白名单。接入时只选档位 + 订阅日期，不在表单里改档位/金额。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from server.pricing import billing_plans as billing_plans

DEFAULT_TEMPLATE_PATH = Path(__file__).with_name("official_subscription_templates.json")
MAX_TEMPLATE_BYTES = 512 * 1024
MAX_ENTRIES = 200
MAX_TEXT_CHARS = 256
MAX_MODEL_CHARS = 128
MAX_MODELS = 32

_PRESET_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_TOP_KEYS = {"template_version", "entries"}
_ENTRY_KEYS = {
    "template_id", "preset_id", "provider_name", "product_line", "plan_id", "tier", "name", "models",
    "currency", "terms", "price_json", "quotas_json", "credit_charge_json", "rate_limits_json",
    "overage_json", "eligibility_json", "note", "unmodeled_terms", "source",
}
_TERM_KEYS = {"term", "label", "discount_label", "price_micros", "original_price_micros"}
_TERM_ORDER = ("month", "quarter", "year")
_SOURCE_KEYS = {"label", "url", "captured_at"}


class SubscriptionTemplateError(Exception):
    """模板读取、校验或匹配失败。"""


def _has_control(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _is_text(value: Any, max_len: int = MAX_TEXT_CHARS) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip() and len(value) <= max_len and not _has_control(value)


def _normalize_entry(index: int, raw: Any, errors: list[str]) -> dict[str, Any] | None:
    prefix = f"entries[{index}]"
    if not isinstance(raw, dict):
        errors.append(f"{prefix}：必须是 JSON 对象")
        return None
    unknown = sorted(set(raw.keys()) - _ENTRY_KEYS)
    if unknown:
        errors.append(f"{prefix}：未知字段 " + "、".join(unknown))
        return None
    ok = True
    template_id = raw.get("template_id")
    if not isinstance(template_id, str) or not _ID_RE.match(template_id):
        errors.append(f"{prefix}.template_id：非法编号")
        ok = False
    preset_id = raw.get("preset_id")
    if not isinstance(preset_id, str) or not _PRESET_RE.match(preset_id):
        errors.append(f"{prefix}.preset_id：非法模板键")
        ok = False
    provider_name = raw.get("provider_name")
    if not _is_text(provider_name, max_len=128):
        errors.append(f"{prefix}.provider_name：必须是非空文本")
        ok = False
    product_line = raw.get("product_line")
    if not isinstance(product_line, str) or not _ID_RE.match(product_line):
        errors.append(f"{prefix}.product_line：非法产品线编号")
        ok = False
    plan_id = raw.get("plan_id")
    if not isinstance(plan_id, str) or not _ID_RE.match(plan_id):
        errors.append(f"{prefix}.plan_id：非法套餐编号")
        ok = False
    for key in ("tier", "name"):
        if not _is_text(raw.get(key), max_len=billing_plans.MAX_TEXT_CHARS if key == "tier" else billing_plans.MAX_NAME_CHARS):
            errors.append(f"{prefix}.{key}：必须是非空文本")
            ok = False
    models_raw = raw.get("models")
    models: list[str] = []
    if not isinstance(models_raw, list) or not models_raw or len(models_raw) > MAX_MODELS:
        errors.append(f"{prefix}.models：必须是非空模型列表（最多 {MAX_MODELS} 个）")
        ok = False
    else:
        for item in models_raw:
            if not _is_text(item, max_len=MAX_MODEL_CHARS):
                errors.append(f"{prefix}.models：模型名不合法")
                ok = False
            elif item in models:
                errors.append(f"{prefix}.models：模型重复：{item}")
                ok = False
            else:
                models.append(item)
    currency = raw.get("currency")
    if not isinstance(currency, str) or currency not in ("USD", "CNY"):
        errors.append(f"{prefix}.currency：只能是 USD / CNY")
        ok = False
    terms_raw_cycles = raw.get("terms")
    term_options: list[dict[str, Any]] = []
    if not isinstance(terms_raw_cycles, list) or not terms_raw_cycles or len(terms_raw_cycles) > 3:
        errors.append(f"{prefix}.terms：必须是非空周期列表（最多 3 个）")
        ok = False
    else:
        seen_terms: set[str] = set()
        for term_index, item in enumerate(terms_raw_cycles):
            tprefix = f"{prefix}.terms[{term_index}]"
            if not isinstance(item, dict):
                errors.append(f"{tprefix}：必须是 JSON 对象")
                ok = False
                continue
            unknown_term = sorted(set(item.keys()) - _TERM_KEYS)
            if unknown_term:
                errors.append(f"{tprefix}：未知字段 " + "、".join(unknown_term))
                ok = False
                continue
            term_name = item.get("term")
            if not isinstance(term_name, str) or term_name not in _TERM_ORDER:
                errors.append(f"{tprefix}.term：只能是 " + " / ".join(_TERM_ORDER))
                ok = False
                continue
            if term_name in seen_terms:
                errors.append(f"{tprefix}.term：周期重复：{term_name}")
                ok = False
                continue
            seen_terms.add(term_name)
            label = item.get("label")
            if not _is_text(label, max_len=64):
                errors.append(f"{tprefix}.label：必须是非空文本")
                ok = False
            price = item.get("price_micros")
            if not isinstance(price, int) or isinstance(price, bool) or price < 0 or price > 10 ** 12:
                errors.append(f"{tprefix}.price_micros：必须是 0–1000000000000 的整数")
                ok = False
            discount_label = item.get("discount_label")
            if discount_label is not None and not _is_text(discount_label, max_len=32):
                errors.append(f"{tprefix}.discount_label：最长 32 字")
                ok = False
            original = item.get("original_price_micros")
            if original is not None and (not isinstance(original, int) or isinstance(original, bool) or original < 0 or original > 10 ** 12):
                errors.append(f"{tprefix}.original_price_micros：必须是 0–1000000000000 的整数或省略")
                ok = False
            if isinstance(term_name, str) and term_name in _TERM_ORDER and isinstance(price, int) and not isinstance(price, bool):
                option = {"term": term_name, "label": label if isinstance(label, str) else "", "price_micros": price}
                if discount_label is not None and isinstance(discount_label, str):
                    option["discount_label"] = discount_label
                if original is not None and isinstance(original, int) and not isinstance(original, bool):
                    option["original_price_micros"] = original
                term_options.append(option)
        if "month" not in seen_terms:
            errors.append(f"{prefix}.terms：必须包含 month（连续包月）档")
            ok = False
    config: dict[str, dict[str, Any]] = {}
    for field, validator in (
        ("price_json", billing_plans.validate_price),
        ("quotas_json", billing_plans.validate_quotas),
        ("credit_charge_json", billing_plans.validate_credit_charge),
        ("rate_limits_json", billing_plans.validate_rate_limits),
        ("overage_json", billing_plans.validate_overage),
        ("eligibility_json", billing_plans.validate_eligibility),
    ):
        value = raw.get(field)
        if not isinstance(value, dict):
            errors.append(f"{prefix}.{field}：必须是 JSON 对象")
            ok = False
            continue
        try:
            encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError):
            errors.append(f"{prefix}.{field}：不是合法 JSON")
            ok = False
            continue
        if len(encoded.encode("utf-8")) > billing_plans.MAX_JSON_BYTES:
            errors.append(f"{prefix}.{field}：超过 {billing_plans.MAX_JSON_BYTES} 字节")
            ok = False
            continue
        for err in validator(value):
            errors.append(f"{prefix}.{field}：{err}")
            ok = False
        config[field] = value
    note = raw.get("note")
    if note is not None and not _is_text(note, max_len=billing_plans.MAX_NOTE_CHARS):
        errors.append(f"{prefix}.note：最长 {billing_plans.MAX_NOTE_CHARS} 字")
        ok = False
    unmodeled_raw = raw.get("unmodeled_terms", [])
    unmodeled_terms_list: list[str] = []
    if not isinstance(unmodeled_raw, list) or len(unmodeled_raw) > 32:
        errors.append(f"{prefix}.unmodeled_terms：必须是最多 32 条的列表")
        ok = False
    else:
        for term_text in unmodeled_raw:
            if not _is_text(term_text, max_len=MAX_TEXT_CHARS):
                errors.append(f"{prefix}.unmodeled_terms：条目必须是非空文本")
                ok = False
            else:
                unmodeled_terms_list.append(term_text)
    source = raw.get("source")
    if not isinstance(source, dict) or set(source.keys()) != _SOURCE_KEYS:
        errors.append(f"{prefix}.source：必须含 label / url / captured_at")
        ok = False
    else:
        if not _is_text(source.get("label"), max_len=128):
            errors.append(f"{prefix}.source.label：不合法")
            ok = False
        url = source.get("url")
        if not isinstance(url, str) or not url.startswith("https://") or len(url) > 2048:
            errors.append(f"{prefix}.source.url：必须是 https 地址")
            ok = False
        if not isinstance(source.get("captured_at"), str) or not re.match(r"^\d{4}-\d{2}-\d{2}$", source["captured_at"]):
            errors.append(f"{prefix}.source.captured_at：必须是 YYYY-MM-DD")
            ok = False
    if ok:
        month_term = next((item for item in term_options if item["term"] == "month"), None)
        price_cfg = config.get("price_json") or {}
        if month_term is None:
            ok = False
        else:
            if price_cfg.get("cycle") != "month":
                errors.append(f"{prefix}.price_json.cycle：必须为 month（其他周期用 term_prices）")
                ok = False
            if price_cfg.get("price_micros") != month_term["price_micros"]:
                errors.append(f"{prefix}.price_json.price_micros：必须与 terms[month].price_micros 一致")
                ok = False
            term_prices = price_cfg.get("term_prices") if isinstance(price_cfg.get("term_prices"), dict) else {}
            for option in term_options:
                if option["term"] in ("quarter", "year") and term_prices.get(option["term"]) != option["price_micros"]:
                    errors.append(
                        f"{prefix}.price_json.term_prices.{option['term']}：必须与 terms[{option['term']}].price_micros 一致"
                    )
                    ok = False
    if not ok:
        return None
    entry = {
        "template_id": template_id,
        "preset_id": preset_id,
        "provider_name": provider_name,
        "product_line": product_line,
        "plan_id": plan_id,
        "tier": raw["tier"],
        "name": raw["name"],
        "models": models,
        "currency": currency,
        "terms": term_options,
        "note": note,
        "unmodeled_terms": unmodeled_terms_list,
        "source": source,
    }
    entry.update(config)
    return entry


def parse_template_catalog(document: Any) -> dict[str, Any]:
    errors: list[str] = []
    if not isinstance(document, dict) or set(document.keys()) != _TOP_KEYS:
        raise SubscriptionTemplateError("模板文档顶层必须只有 template_version 与 entries")
    version = document.get("template_version")
    if not isinstance(version, str) or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", version):
        errors.append("template_version 不合法")
    entries_raw = document.get("entries")
    if not isinstance(entries_raw, list) or not entries_raw or len(entries_raw) > MAX_ENTRIES:
        raise SubscriptionTemplateError("entries 必须是非空列表（最多 %d 条）" % MAX_ENTRIES)
    entries: list[dict[str, Any]] = []
    seen_template: set[str] = set()
    seen_plan: set[tuple[str, str]] = set()
    for index, raw in enumerate(entries_raw):
        entry = _normalize_entry(index, raw, errors)
        if entry is None:
            continue
        if entry["template_id"] in seen_template:
            errors.append(f"entries[{index}].template_id：重复：{entry['template_id']}")
            continue
        seen_template.add(entry["template_id"])
        plan_key = (entry["preset_id"], entry["plan_id"])
        if plan_key in seen_plan:
            errors.append(f"entries[{index}].plan_id：模板键下重复：{entry['preset_id']} / {entry['plan_id']}")
            continue
        seen_plan.add(plan_key)
        entries.append(entry)
    if errors:
        raise SubscriptionTemplateError("；".join(errors))
    return {"template_version": version, "entries": entries}


def load_template_catalog(path: str | Path | None = None) -> dict[str, Any]:
    file_path = Path(path) if path is not None else DEFAULT_TEMPLATE_PATH
    try:
        size = file_path.stat().st_size
    except OSError as exc:
        raise SubscriptionTemplateError(f"读不到订阅方案模板：{file_path}") from exc
    if size > MAX_TEMPLATE_BYTES:
        raise SubscriptionTemplateError(f"订阅方案模板超过上限：{file_path}")
    try:
        document = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SubscriptionTemplateError(f"订阅方案模板不是合法 JSON：{file_path}") from exc
    return parse_template_catalog(document)


def match_templates(
    catalog: dict[str, Any],
    *,
    preset_id: str | None = None,
    model: str | None = None,
) -> list[dict[str, Any]]:
    """按模板键与模型（白名单）精确匹配；不按名称或前缀猜。"""
    entries = catalog.get("entries") if isinstance(catalog, dict) else None
    if not isinstance(entries, list):
        return []
    matched: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if preset_id and entry.get("preset_id") != preset_id:
            continue
        if model and model not in (entry.get("models") or []):
            continue
        matched.append(entry)
    return matched


def get_template(catalog: dict[str, Any], template_id: str) -> dict[str, Any] | None:
    for entry in catalog.get("entries") or []:
        if isinstance(entry, dict) and entry.get("template_id") == template_id:
            return entry
    return None
