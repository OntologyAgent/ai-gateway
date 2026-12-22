"""官方计价模板（V1.2 WP5C-1）：加载、校验与匹配纯函数。

模板目录随管理面代码只读发布，不写数据库、不访问网络。本模块只做：
- 把 JSON 文档校验成规范结构（validate_template_document / parse_template_catalog）；
- 按接入方模板键、模型、协议面与币种精确匹配（match_templates）。

草案解析（结合现有价格表/规则集推导版本）在后续 WP5C-2 的 server/pricing_drafts.py；
确认落库仍走既有价格类变更计划与二次认证，本模块不产生任何写入。
"""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from server.pricing import service as pricing
from server.pricing import engine as pricing_engine_service

DEFAULT_TEMPLATE_PATH = Path(__file__).with_name("official_price_templates.json")
MAX_TEMPLATE_BYTES = 512 * 1024
MAX_ENTRIES = 500
MAX_ALIASES_PER_ENTRY = 16
MAX_UNMODELED_TERMS = 32
MAX_TEXT_CHARS = 256
MAX_MODEL_CHARS = 128
MAX_URL_CHARS = 2048

_TEMPLATE_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_DRAFT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_PRESET_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_ENTRY_ID_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_TOP_KEYS = {"template_version", "entries"}
_ENTRY_KEYS = {
    "draft_id", "preset_id", "model", "model_aliases", "native_format", "currency",
    "base_price", "rule", "effective_from_hint", "suggested_price_id",
    "suggested_rule_id", "note", "unmodeled_terms", "source",
}
_BASE_PRICE_KEYS = {
    "input_price_micros", "output_price_micros", "cache_read_price_micros",
    "cache_write_price_micros",
}
_RULE_KEYS = {"pricing_model_type", "rule_json"}
_SOURCE_KEYS = {"label", "url", "captured_at"}


class TemplateCatalogError(Exception):
    """模板目录读取、解析或校验失败。"""


def _has_control(value: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in value)


def _is_text(value: Any, *, max_len: int, allow_empty: bool = False) -> bool:
    if not isinstance(value, str):
        return False
    if not allow_empty and not value:
        return False
    if value != value.strip():
        return False
    if len(value) > max_len:
        return False
    return not _has_control(value)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_keys(prefix: str, value: Any, allowed: set[str], errors: list[str]) -> bool:
    if not isinstance(value, dict):
        errors.append(f"{prefix}：必须是 JSON 对象")
        return False
    unknown = sorted(set(value.keys()) - allowed)
    if unknown:
        errors.append(f"{prefix}：未知字段 " + "、".join(str(key) for key in unknown))
        return False
    return True


def _normalize_base_price(prefix: str, raw: Any, errors: list[str]) -> dict | None:
    if raw is None:
        return None
    if not _check_keys(prefix, raw, _BASE_PRICE_KEYS, errors):
        return None
    ok = True
    for key, label in (
        ("input_price_micros", "输入单价"),
        ("output_price_micros", "输出单价"),
        ("cache_read_price_micros", "缓存读取单价"),
    ):
        value = raw.get(key)
        if not _is_int(value):
            errors.append(f"{prefix}.{key}：{label}必须是整数（1e-6 单位 / 百万 token）")
            ok = False
        elif value < 0 or value > pricing.MAX_PRICE_MICROS:
            errors.append(f"{prefix}.{key}：{label}超出范围 0–{pricing.MAX_PRICE_MICROS}")
            ok = False
    cache_write = raw.get("cache_write_price_micros")
    if cache_write is not None:
        if not _is_int(cache_write):
            errors.append(f"{prefix}.cache_write_price_micros：缓存写入单价必须是整数或 null")
            ok = False
        elif cache_write < 0 or cache_write > pricing.MAX_PRICE_MICROS:
            errors.append(f"{prefix}.cache_write_price_micros：缓存写入单价超出范围 0–{pricing.MAX_PRICE_MICROS}")
            ok = False
    if not ok:
        return None
    return {
        "input_price_micros": raw["input_price_micros"],
        "output_price_micros": raw["output_price_micros"],
        "cache_read_price_micros": raw["cache_read_price_micros"],
        "cache_write_price_micros": cache_write,
    }


def _normalize_rule(prefix: str, raw: Any, errors: list[str]) -> dict | None:
    if raw is None:
        return None
    if not _check_keys(prefix, raw, _RULE_KEYS, errors):
        return None
    ok = True
    model_type = raw.get("pricing_model_type")
    if not isinstance(model_type, str) or not model_type.strip():
        errors.append(f"{prefix}.pricing_model_type：必须是文本")
        ok = False
        model_type = ""
    elif model_type not in pricing_engine_service.PRICING_MODEL_TYPES:
        errors.append(f"{prefix}.pricing_model_type：未知定价模型类型：{model_type}")
        ok = False
    rule_json = raw.get("rule_json")
    if not isinstance(rule_json, dict):
        errors.append(f"{prefix}.rule_json：必须是 JSON 对象")
        return None
    if ok:
        try:
            encoded = json.dumps(
                rule_json, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode("utf-8")
        except (TypeError, ValueError):
            errors.append(f"{prefix}.rule_json：必须是合法 JSON")
            return None
        if len(encoded) > pricing.MAX_RULE_JSON_BYTES:
            errors.append(f"{prefix}.rule_json：超过上限 {pricing.MAX_RULE_JSON_BYTES} 字节")
            ok = False
        else:
            try:
                pricing_engine_service.validate_rule_document(model_type, rule_json)
            except pricing_engine_service.PricingConfigError as exc:
                errors.append(f"{prefix}.rule_json：校验未通过：{exc}")
                ok = False
    if not ok:
        return None
    return {"pricing_model_type": model_type, "rule_json": rule_json}


def _normalize_source(prefix: str, raw: Any, errors: list[str]) -> dict | None:
    if not _check_keys(prefix, raw, _SOURCE_KEYS, errors):
        return None
    ok = True
    label = raw.get("label")
    if not _is_text(label, max_len=128):
        errors.append(f"{prefix}.label：必须是非空文本，最长 128 字且不能有控制字符")
        ok = False
    url = raw.get("url")
    if not _is_text(url, max_len=MAX_URL_CHARS):
        errors.append(f"{prefix}.url：必须是 https 地址，最长 {MAX_URL_CHARS} 字")
        ok = False
    else:
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
            errors.append(f"{prefix}.url：必须是 https 地址且不能内嵌凭据")
            ok = False
    captured_at = raw.get("captured_at")
    if not isinstance(captured_at, str) or not _DATE_RE.match(captured_at):
        errors.append(f"{prefix}.captured_at：必须是 YYYY-MM-DD 日期")
        ok = False
    else:
        try:
            datetime.strptime(captured_at, "%Y-%m-%d")
        except ValueError:
            errors.append(f"{prefix}.captured_at：不是合法日期：{captured_at}")
            ok = False
    if not ok:
        return None
    return {"label": label, "url": url, "captured_at": captured_at}


def _normalize_entry(index: int, raw: Any, errors: list[str]) -> dict | None:
    prefix = f"entries[{index}]"
    if not _check_keys(prefix, raw, _ENTRY_KEYS, errors):
        return None
    ok = True

    draft_id = raw.get("draft_id")
    if not isinstance(draft_id, str) or not _DRAFT_ID_RE.match(draft_id):
        errors.append(f"{prefix}.draft_id：非法编号（小写字母或数字开头，只含小写字母、数字、. - _，最长 64）")
        ok = False

    preset_id = raw.get("preset_id")
    if not isinstance(preset_id, str) or not _PRESET_ID_RE.match(preset_id):
        errors.append(f"{prefix}.preset_id：非法模板键（小写字母开头，只含小写字母、数字、- _，最长 64）")
        ok = False

    model = raw.get("model")
    if not _is_text(model, max_len=MAX_MODEL_CHARS):
        errors.append(f"{prefix}.model：模型名必须是非空文本，最长 {MAX_MODEL_CHARS} 字且不能有控制字符")
        ok = False

    aliases_raw = raw.get("model_aliases", [])
    aliases: list[str] = []
    if not isinstance(aliases_raw, list):
        errors.append(f"{prefix}.model_aliases：必须是字符串列表")
        ok = False
    else:
        if len(aliases_raw) > MAX_ALIASES_PER_ENTRY:
            errors.append(f"{prefix}.model_aliases：最多 {MAX_ALIASES_PER_ENTRY} 个别名")
            ok = False
        for alias_index, alias in enumerate(aliases_raw):
            if not _is_text(alias, max_len=MAX_MODEL_CHARS):
                errors.append(f"{prefix}.model_aliases[{alias_index}]：模型别名必须是非空文本，最长 {MAX_MODEL_CHARS} 字且不能有控制字符")
                ok = False
            elif alias == model:
                errors.append(f"{prefix}.model_aliases[{alias_index}]：别名不能与模型名相同")
                ok = False
            elif alias in aliases:
                errors.append(f"{prefix}.model_aliases[{alias_index}]：别名重复：{alias}")
                ok = False
            else:
                aliases.append(alias)

    native_format = raw.get("native_format")
    if not isinstance(native_format, str) or (native_format != "" and native_format not in pricing.ALLOWED_FORMATS):
        errors.append(f"{prefix}.native_format：只能是空串（不限协议）或 {' / '.join(pricing.ALLOWED_FORMATS)}")
        ok = False

    currency = raw.get("currency")
    if currency not in pricing.PRICE_CURRENCIES:
        errors.append(f"{prefix}.currency：只能是 {' / '.join(pricing.PRICE_CURRENCIES)}")
        ok = False

    base_price = _normalize_base_price(f"{prefix}.base_price", raw.get("base_price"), errors)
    rule = _normalize_rule(f"{prefix}.rule", raw.get("rule"), errors)
    if raw.get("base_price") is None and raw.get("rule") is None:
        errors.append(f"{prefix}：base_price 与 rule 至少提供一个")
        ok = False

    effective_raw = raw.get("effective_from_hint")
    effective_from_hint = None
    if effective_raw is not None:
        if not isinstance(effective_raw, str):
            errors.append(f"{prefix}.effective_from_hint：必须是带时区的秒级 RFC 3339 时间或 null")
            ok = False
        else:
            normalized = pricing.normalize_price_time(effective_raw)
            if normalized is None:
                errors.append(f"{prefix}.effective_from_hint：时间不合法：{effective_raw}（需带时区的秒级 RFC 3339 且不早于 1970-01-01T00:00:00Z）")
                ok = False
            else:
                effective_from_hint = normalized

    suggested: dict[str, str | None] = {}
    for key in ("suggested_price_id", "suggested_rule_id"):
        value = raw.get(key)
        if value is None:
            suggested[key] = None
        elif not isinstance(value, str) or not _ENTRY_ID_RE.match(value):
            errors.append(f"{prefix}.{key}：非法条目编号（只允许小写字母、数字、- _，1 到 64 字节）")
            ok = False
            suggested[key] = None
        else:
            suggested[key] = value

    note = raw.get("note")
    if note is not None:
        if not _is_text(note, max_len=pricing.MAX_NOTE_CHARS):
            errors.append(f"{prefix}.note：备注必须是非空文本，最长 {pricing.MAX_NOTE_CHARS} 字且不能有控制字符")
            ok = False

    terms_raw = raw.get("unmodeled_terms", [])
    unmodeled_terms: list[str] = []
    if not isinstance(terms_raw, list):
        errors.append(f"{prefix}.unmodeled_terms：必须是字符串列表")
        ok = False
    else:
        if len(terms_raw) > MAX_UNMODELED_TERMS:
            errors.append(f"{prefix}.unmodeled_terms：最多 {MAX_UNMODELED_TERMS} 条")
            ok = False
        for term_index, term in enumerate(terms_raw):
            if not _is_text(term, max_len=MAX_TEXT_CHARS):
                errors.append(f"{prefix}.unmodeled_terms[{term_index}]：必须是非空文本，最长 {MAX_TEXT_CHARS} 字且不能有控制字符")
                ok = False
            else:
                unmodeled_terms.append(term)

    source = _normalize_source(f"{prefix}.source", raw.get("source"), errors)

    if not ok or base_price is None and rule is None or source is None:
        return None
    return {
        "draft_id": draft_id,
        "preset_id": preset_id,
        "model": model,
        "model_aliases": aliases,
        "native_format": native_format,
        "currency": currency,
        "base_price": base_price,
        "rule": rule,
        "effective_from_hint": effective_from_hint,
        "suggested_price_id": suggested["suggested_price_id"],
        "suggested_rule_id": suggested["suggested_rule_id"],
        "note": note,
        "unmodeled_terms": unmodeled_terms,
        "source": source,
    }


def _logical_key(entry: dict) -> tuple[str, str, str, str]:
    return (entry["preset_id"], entry["model"], entry["native_format"], entry["currency"])


def _build_catalog(document: Any) -> tuple[dict | None, list[str]]:
    errors: list[str] = []
    if not _check_keys("模板文档", document, _TOP_KEYS, errors):
        return None, errors
    version = document.get("template_version")
    if not isinstance(version, str) or not _TEMPLATE_VERSION_RE.match(version):
        errors.append("模板文档.template_version：必须是非空版本串（字母数字开头，只含字母、数字、. _ -，最长 64）")
    entries_raw = document.get("entries")
    if not isinstance(entries_raw, list) or not entries_raw:
        errors.append("模板文档.entries：必须是非空列表")
        return None, errors
    if len(entries_raw) > MAX_ENTRIES:
        errors.append(f"模板文档.entries：最多 {MAX_ENTRIES} 条")
        return None, errors

    entries: list[dict] = []
    seen_draft_ids: dict[str, int] = {}
    seen_logical: dict[tuple[str, str, str, str], int] = {}
    for index, raw in enumerate(entries_raw):
        entry = _normalize_entry(index, raw, errors)
        if entry is None:
            continue
        draft_id = entry["draft_id"]
        if draft_id in seen_draft_ids:
            errors.append(f"entries[{index}].draft_id：编号重复：{draft_id}（与 entries[{seen_draft_ids[draft_id]}] 冲突）")
            continue
        seen_draft_ids[draft_id] = index
        keys = [entry["model"]] + list(entry["model_aliases"])
        duplicate = None
        for model_name in keys:
            key = (entry["preset_id"], model_name, entry["native_format"], entry["currency"])
            if key in seen_logical:
                duplicate = (key, seen_logical[key])
                break
            seen_logical[key] = index
        if duplicate is not None:
            (preset, model_name, fmt, currency), other = duplicate
            errors.append(
                f"entries[{index}]：逻辑键重复（{preset} / {model_name} / {fmt or '不限'} / {currency}，"
                f"与 entries[{other}] 冲突）"
            )
            continue
        entries.append(entry)

    if errors:
        return None, errors
    return {"template_version": version, "entries": entries}, []


def validate_template_document(document: Any) -> list[str]:
    """校验模板 JSON 文档，返回错误列表；空列表表示合法。纯函数，不改入参。"""
    _, errors = _build_catalog(document)
    return errors


def parse_template_catalog(document: Any) -> dict:
    """校验并返回规范化模板目录；不合法抛 TemplateCatalogError。"""
    catalog, errors = _build_catalog(document)
    if errors or catalog is None:
        raise TemplateCatalogError("；".join(errors) or "模板文档不合法")
    return catalog


def _reject_constant(token: str) -> None:
    raise ValueError(f"不支持的 JSON 常量：{token}")


def load_template_catalog(path: str | Path | None = None) -> dict:
    """从磁盘读取模板文件并校验。文件不存在、过大、坏 JSON 或校验失败都抛 TemplateCatalogError。"""
    file_path = Path(path) if path is not None else DEFAULT_TEMPLATE_PATH
    try:
        size = file_path.stat().st_size
    except OSError as exc:
        raise TemplateCatalogError(f"读不到模板文件：{file_path}") from exc
    if size > MAX_TEMPLATE_BYTES:
        raise TemplateCatalogError(f"模板文件超过上限 {MAX_TEMPLATE_BYTES} 字节：{file_path}")
    try:
        text = file_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise TemplateCatalogError(f"读不到模板文件：{file_path}") from exc
    try:
        document = json.loads(text, parse_constant=_reject_constant)
    except (ValueError, TypeError) as exc:
        raise TemplateCatalogError(f"模板文件不是合法 JSON：{file_path}（{exc}）") from exc
    return parse_template_catalog(document)


def match_templates(
    catalog: dict,
    *,
    preset_id: str,
    model: str,
    native_format: str | None = None,
    currency: str | None = None,
) -> list[dict]:
    """按接入方模板键 + 模型（含别名）+ 可选协议面/币种精确匹配模板条目。

    - 不按前缀、通配符或大小写模糊匹配；未知 key 返回空列表。
    - native_format 为 None 表示不过滤；传具体协议面时匹配同协议面或空串（不限协议）。
    - 同一模型的精确协议面条目排在通用条目前。返回条目引用，调用方按只读使用。
    """
    if not isinstance(catalog, dict):
        return []
    if not isinstance(preset_id, str) or not preset_id or not isinstance(model, str) or not model:
        return []
    normalized_currency = currency.strip().upper() if isinstance(currency, str) and currency.strip() else None
    matched: list[dict] = []
    for entry in catalog.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("preset_id") != preset_id:
            continue
        names = {entry.get("model")}
        aliases = entry.get("model_aliases") or []
        if isinstance(aliases, list):
            names.update(aliases)
        if model not in names:
            continue
        entry_format = entry.get("native_format") or ""
        if native_format is not None:
            if entry_format not in (native_format or "", ""):
                continue
        if normalized_currency is not None and entry.get("currency") != normalized_currency:
            continue
        matched.append(entry)
    matched.sort(key=lambda item: ((item.get("native_format") or "") == "", str(item.get("draft_id") or "")))
    return matched


def get_template_entry(catalog: dict, draft_id: str) -> dict | None:
    """按模板条目编号取条目；找不到返回 None。纯函数。"""
    if not isinstance(catalog, dict) or not isinstance(draft_id, str):
        return None
    for entry in catalog.get("entries") or []:
        if isinstance(entry, dict) and entry.get("draft_id") == draft_id:
            return entry
    return None
