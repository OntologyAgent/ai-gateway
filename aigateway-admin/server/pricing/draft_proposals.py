"""官方计价草案与上游跟踪提案的衔接（V1.2 WP5E-2）。

职责（纯函数，不读写数据库）：
- 解析跟踪提案的 payload / proposed_fields，判断其目标是基础价（price）还是规则（rule）；
- 判断提案是否与某个模板条目或查询范围匹配（按模型、标识与协议面/币种窄匹配，不做模糊猜测）；
- 生成来源（kind=tracking_proposal，带 proposal_id）与证据摘要；
- 把提案字段叠加到模板草案字段上，并记录「与模板不一致」「提案要求人工核对」「字段不可读」等原因。

读写仍集中在 pricing_drafts.py 与 tracking/store.py；本模块不依赖 pricing_drafts，避免循环导入。
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any, Callable

from server.pricing import service as pricing
from server.pricing import engine as pricing_engine

TRACKING_SOURCE_KIND = "tracking_proposal"
REASON_DIFFERS_FROM_TEMPLATE = "tracking_proposal_differs_from_template"
REASON_PROPOSAL_REQUIRES_REVIEW = "tracking_proposal_requires_review"
REASON_EFFECTIVE_FROM_MISSING = "tracking_proposal_effective_from_missing"
REASON_UNREADABLE_FIELDS = "tracking_proposal_unreadable_fields"

PRICE_RATE_KEYS = (
    "input_price_micros",
    "output_price_micros",
    "cache_read_price_micros",
    "cache_write_price_micros",
)
MAX_EVIDENCE_ITEMS = 3
MAX_EXCERPT_CHARS = 500
MAX_LABEL_CHARS = 120


def payload_fields(proposal: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """返回 (payload, proposed_fields)；形状不对按空对象处理。"""
    payload = proposal.get("payload_json")
    if not isinstance(payload, dict):
        payload = {}
    fields = payload.get("proposed_fields")
    return payload, fields if isinstance(fields, dict) else {}


def proposal_kind(proposal: dict[str, Any]) -> str | None:
    """提案目标是基础价（price）还是规则（rule）；其它类型返回 None。"""
    change_type = str(proposal.get("change_type") or "")
    target_op = str(proposal.get("target_op") or "")
    if target_op == "price_rule.publish" or change_type == "rule":
        return "rule"
    if target_op == "price.publish" or change_type == "price":
        return "price"
    return None


def requires_review(payload: dict[str, Any]) -> bool:
    """提案本身是否被标记为需人工核对。"""
    return payload.get("requires_review") is True


def _valid_model_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    return text if text and len(text) <= 128 else ""


def proposal_model(proposal: dict[str, Any]) -> str:
    """尽量取出提案指向的模型名（只用于按提案编号查草案时定位查询范围）。"""
    payload, fields = payload_fields(proposal)
    model = _valid_model_text(fields.get("model"))
    if model:
        return model
    hint = _valid_model_text(payload.get("logical_key_hint"))
    if hint:
        return hint
    logical = proposal.get("logical_key")
    if isinstance(logical, str):
        parts = logical.split("|")
        if len(parts) >= 3:
            ident = parts[2].strip()
            if ident:
                return ident.split("|", 1)[0]
    return ""


def identity_values(proposal: dict[str, Any], payload: dict[str, Any], fields: dict[str, Any]) -> set[str]:
    """提案可能用来标识目标条目的值：模型、条目编号与逻辑键提示。"""
    values: set[str] = set()
    for raw in (fields.get("model"), payload.get("logical_key_hint"), fields.get("id")):
        if isinstance(raw, str) and raw.strip():
            values.add(raw.strip())
    logical = proposal.get("logical_key")
    if isinstance(logical, str):
        parts = logical.split("|")
        if len(parts) >= 3 and parts[2].strip():
            ident = parts[2].strip()
            values.add(ident)
            if "|" in ident:
                values.add(ident.split("|", 1)[0])
    return values


def scope_fields(fields: dict[str, Any]) -> tuple[str, str]:
    """提案显式给出的协议面与币种（不合法按空）。"""
    raw_format = fields.get("native_format")
    native_format = raw_format.strip() if isinstance(raw_format, str) else ""
    if native_format and native_format not in pricing.ALLOWED_FORMATS:
        native_format = ""
    raw_currency = fields.get("currency")
    currency = raw_currency.strip().upper() if isinstance(raw_currency, str) else ""
    if currency and currency not in pricing.PRICE_CURRENCIES:
        currency = ""
    return native_format, currency


def template_keys(
    query: dict[str, Any],
    entry: dict[str, Any],
    price_entry_id: str | None,
    rule_entry_id: str | None,
) -> set[str]:
    """模板条目可被提案身份值命中的标识集合。"""
    keys: set[str] = set()
    for value in (
        query.get("model"),
        entry.get("model"),
        entry.get("draft_id"),
        entry.get("suggested_price_id"),
        entry.get("suggested_rule_id"),
        price_entry_id,
        rule_entry_id,
    ):
        if isinstance(value, str) and value.strip():
            keys.add(value.strip())
    return keys


def matches_template(
    proposal: dict[str, Any],
    query: dict[str, Any],
    entry: dict[str, Any],
    keys: set[str],
) -> bool:
    """待处理提案是否命中某个模板条目（窄匹配：范围过滤 + 标识命中）。"""
    kind = proposal_kind(proposal)
    if kind is None:
        return False
    if kind == "price" and entry.get("base_price") is None:
        return False
    if kind == "rule" and entry.get("rule") is None:
        return False
    payload, fields = payload_fields(proposal)
    fmt, cur = scope_fields(fields)
    q_format = str(query.get("native_format") or "")
    q_currency = str(query.get("currency") or "")
    e_format = str(entry.get("native_format") or "")
    e_currency = str(entry.get("currency") or "")
    if q_format and fmt and fmt != q_format:
        return False
    if q_currency and cur and cur != q_currency:
        return False
    if e_format and fmt and fmt != e_format:
        return False
    if e_currency and cur and cur != e_currency:
        return False
    explicit_model = _valid_model_text(fields.get("model"))
    if explicit_model and explicit_model != query["model"]:
        return False
    identity = identity_values(proposal, payload, fields)
    if identity:
        return bool(keys & identity)
    return (not fmt or fmt == e_format) and (not cur or cur == e_currency)


def standalone_scope(
    proposal: dict[str, Any],
    query: dict[str, Any],
    latest_rows: list[dict[str, Any]],
) -> dict[str, str] | None:
    """没有命中模板时，判断提案能否按查询的模型独立成草案，并推导范围。"""
    kind = proposal_kind(proposal)
    if kind is None:
        return None
    payload, fields = payload_fields(proposal)
    fmt, cur = scope_fields(fields)
    q_format = str(query.get("native_format") or "")
    q_currency = str(query.get("currency") or "")
    if q_format and fmt and fmt != q_format:
        return None
    if q_currency and cur and cur != q_currency:
        return None
    explicit_model = _valid_model_text(fields.get("model"))
    identity = identity_values(proposal, payload, fields)
    if explicit_model:
        if explicit_model != query["model"]:
            return None
    elif identity and query["model"] not in identity:
        return None
    provider_id = str(query["provider_id"])
    model = str(query["model"])
    candidates = [
        row
        for row in latest_rows
        if str(row.get("provider_id") or "") == provider_id
        and str(row.get("model") or "") == model
        and (not fmt or str(row.get("native_format") or "") == fmt)
        and (not cur or str(row.get("currency") or "") == cur)
    ]
    candidates.sort(key=lambda row: (int(row.get("version") or 0), str(row.get("id") or "")), reverse=True)
    anchor = candidates[0] if candidates else {}
    effective_format = fmt or str(anchor.get("native_format") or "") or q_format or ""
    effective_currency = cur or str(anchor.get("currency") or "") or q_currency or "USD"
    return {
        "kind": kind,
        "provider_id": provider_id,
        "model": model,
        "native_format": effective_format,
        "currency": effective_currency,
    }


def proposal_evidence(proposal: dict[str, Any]) -> list[dict[str, str]]:
    """提案最新证据摘要（最多 3 条，只保留可展示字段，不带内部行号）。"""
    rows = proposal.get("evidence")
    if not isinstance(rows, list):
        return []
    result: list[dict[str, str]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        excerpt = row.get("excerpt")
        if not isinstance(excerpt, str) or not excerpt.strip():
            continue
        item = {"excerpt": excerpt.strip()[:MAX_EXCERPT_CHARS]}
        url = row.get("url")
        if isinstance(url, str) and url.strip():
            item["url"] = url.strip()
        observed_at = row.get("observed_at")
        if isinstance(observed_at, str) and observed_at.strip():
            item["observed_at"] = observed_at.strip()
        source_id = row.get("source_id")
        if isinstance(source_id, str) and source_id.strip():
            item["source_id"] = source_id.strip()
        result.append(item)
        if len(result) >= MAX_EVIDENCE_ITEMS:
            break
    return result


def source_and_evidence(
    proposal: dict[str, Any], catalog_version: str
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """草案来源块与证据列表：kind=tracking_proposal 并带 proposal_id。"""
    evidence = proposal_evidence(proposal)
    title = str(proposal.get("title") or "").strip() or "上游变化"
    label = ("上游跟踪：" + title)[:MAX_LABEL_CHARS]
    url = next((item["url"] for item in evidence if item.get("url")), "")
    observed = next((item.get("observed_at") for item in evidence if item.get("observed_at")), "")
    if not observed:
        observed = str(
            proposal.get("last_seen_at") or proposal.get("updated_at") or proposal.get("created_at") or ""
        )
    captured_at = observed[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", observed) else ""
    source = {
        "kind": TRACKING_SOURCE_KIND,
        "label": label,
        "url": url,
        "captured_at": captured_at,
        "template_version": catalog_version,
        "proposal_id": str(proposal.get("id") or ""),
    }
    return source, evidence



def proposal_times(proposal: dict[str, Any]) -> tuple[str | None, str | None]:
    """规范化提案生效起止（不合法或缺失按 None）。"""
    raw_from = proposal.get("effective_from")
    raw_to = proposal.get("effective_to")
    effective_from = pricing.normalize_price_time(raw_from) if raw_from else None
    effective_to = pricing.normalize_price_time(raw_to) if raw_to else None
    return effective_from, effective_to


def _parse_rate(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value <= 1_000_000_000 else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if 0 <= parsed <= 1_000_000_000 else None
    return None


def apply_price_fields(
    base_fields: dict[str, Any],
    fields: dict[str, Any],
    add_reason: Callable[[str], None],
    *,
    conflict_reason: str | None = REASON_DIFFERS_FROM_TEMPLATE,
) -> dict[str, Any]:
    """把提案的基础价字段叠加到模板/现有字段上；不改 effective_from/effective_to。"""
    result = copy.deepcopy(base_fields)
    for key in PRICE_RATE_KEYS:
        if key not in fields:
            continue
        raw = fields.get(key)
        if raw is None or raw == "":
            continue
        parsed = _parse_rate(raw)
        if parsed is None:
            add_reason(REASON_UNREADABLE_FIELDS)
            continue
        baseline = result.get(key)
        if conflict_reason and baseline is not None and baseline != parsed:
            add_reason(conflict_reason)
        result[key] = parsed
    note = fields.get("note")
    if isinstance(note, str) and note.strip():
        result["note"] = note.strip()[:256]
    return result


def parse_rule_json(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def apply_rule_fields(
    base_fields: dict[str, Any],
    fields: dict[str, Any],
    add_reason: Callable[[str], None],
    *,
    conflict_reason: str | None = REASON_DIFFERS_FROM_TEMPLATE,
) -> dict[str, Any]:
    """把提案的规则字段叠加到模板/现有字段上；非法类型或非法规则不覆盖并记原因。"""
    result = copy.deepcopy(base_fields)
    model_type = fields.get("pricing_model_type")
    if isinstance(model_type, str) and model_type.strip():
        candidate_type = model_type.strip()
        if candidate_type not in pricing_engine.PRICING_MODEL_TYPES:
            add_reason(REASON_UNREADABLE_FIELDS)
        else:
            baseline_type = result.get("pricing_model_type")
            if conflict_reason and baseline_type and baseline_type != candidate_type:
                add_reason(conflict_reason)
            result["pricing_model_type"] = candidate_type
    raw_rule = fields.get("rule_json")
    if raw_rule is not None and raw_rule != "":
        parsed = parse_rule_json(raw_rule)
        valid = False
        if parsed is not None:
            try:
                pricing_engine.validate_rule_document(result.get("pricing_model_type"), parsed)
                valid = True
            except Exception:  # noqa: BLE001 - 校验失败的说明不需要泄漏给草案响应
                valid = False
        if not valid:
            add_reason(REASON_UNREADABLE_FIELDS)
        else:
            baseline_rule = result.get("rule_json")
            if conflict_reason and baseline_rule is not None and baseline_rule != parsed:
                add_reason(conflict_reason)
            result["rule_json"] = parsed
    note = fields.get("note")
    if isinstance(note, str) and note.strip():
        result["note"] = note.strip()[:256]
    return result
