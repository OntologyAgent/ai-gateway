"""官方计价草案解析（V1.2 WP5C-2）：只读接口的解析服务。

按接入方模板键、模型、协议面与币种匹配官方计价模板，再结合管理库现有价格表与规则集
推导「新建」或「发布新版本」的目标编号、版本号与生效期提示。

边界：
- 只读：不写价格表、规则表、审计或跟踪表，不调用网关写接口；
- 草案不是可直接提交的变更文档，落库仍走既有价格类变更计划与二次认证；
- 模板缺失/损坏失败关闭（503 pricing_drafts_not_ready）；
  管理库未升级 v5 或缺表失败关闭（503 pricing_not_ready）；
- 参数不合法返回 422 invalid_draft_query 并指出字段。
"""

from __future__ import annotations

import copy
import re
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any

from server.pricing import service as pricing
from server.pricing import draft_proposals as proposal_service
from server.pricing import templates as templates_service
from server.tracking import store as tracking_store

_ID_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
_PRESET_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_PROTOCOL_SHORT = {
    "anthropic_messages": "anthropic",
    "openai_chat": "chat",
    "openai_responses": "responses",
}
MAX_MODEL_CHARS = 128
CUSTOM_PRESET_KEYS = ("custom",)


class PricingDraftError(Exception):
    """草案接口的可见错误：code 与状态码由路由直接映射。"""

    def __init__(self, code: str, detail: str, status: int, field: str | None = None):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.status = status
        self.field = field


def _has_control(value: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in value)


def _invalid(field: str, detail: str) -> PricingDraftError:
    return PricingDraftError("invalid_draft_query", detail, 422, field=field)


def _validate_query(
    *,
    provider_id: Any,
    model: Any,
    preset_id: Any,
    native_format: Any,
    currency: Any,
) -> dict[str, Any]:
    if not isinstance(provider_id, str) or not provider_id:
        raise _invalid("provider_id", "provider_id 必填")
    if not _ID_RE.match(provider_id):
        raise _invalid("provider_id", "provider_id 只能含小写字母、数字、- 和 _（1 到 64 字节）")
    if not isinstance(model, str) or not model:
        raise _invalid("model", "model 必填")
    if (
        model != model.strip()
        or len(model) > MAX_MODEL_CHARS
        or _has_control(model)
    ):
        raise _invalid("model", f"model 必须是不含控制字符、首尾无空白的文本（最长 {MAX_MODEL_CHARS} 字）")

    normalized_preset: str | None = None
    if preset_id is not None and preset_id != "":
        if not isinstance(preset_id, str) or not _PRESET_ID_RE.match(preset_id):
            raise _invalid("preset_id", "preset_id 只能是小写字母开头、含小写字母/数字/-/_ 的模板键（最长 64）")
        normalized_preset = preset_id

    normalized_format: str | None = None
    if native_format is not None and native_format != "":
        if not isinstance(native_format, str) or native_format not in pricing.ALLOWED_FORMATS:
            raise _invalid("native_format", "native_format 只能是 " + " / ".join(pricing.ALLOWED_FORMATS) + " 或省略")
        normalized_format = native_format

    normalized_currency: str | None = None
    if currency is not None and currency != "":
        if not isinstance(currency, str):
            raise _invalid("currency", "currency 只能是 " + " / ".join(pricing.PRICE_CURRENCIES))
        candidate = currency.strip().upper()
        if candidate not in pricing.PRICE_CURRENCIES:
            raise _invalid("currency", "currency 只能是 " + " / ".join(pricing.PRICE_CURRENCIES))
        normalized_currency = candidate

    return {
        "provider_id": provider_id,
        "model": model,
        "preset_id": normalized_preset,
        "native_format": normalized_format,
        "currency": normalized_currency,
    }


def _provider_type(registry_db: str | None, provider_id: str) -> str | None:
    """读登记库 providers.type；表缺列、库未接或查询失败都返回 None（由调用方兜底）。"""
    if not registry_db:
        return None
    path = Path(registry_db)
    if not path.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(providers)").fetchall()}
            if "type" not in columns:
                return None
            row = conn.execute("SELECT type FROM providers WHERE id = ?", (provider_id,)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    value = row[0]
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    return trimmed or None


def _resolve_preset_id(registry_db: str | None, provider_id: str, explicit: str | None) -> str:
    """解析用于匹配模板的接入方模板键。

    顺序：显式 preset_id（custom 视为未指定）→ 登记库 providers.type（非 custom）→ provider_id 兜底。
    provider_id 兜底让没有网关模板键的接入方（如目前网关模板目录尚无的 minimax，
    或 type=custom/缺列的库）仍可用同名的官方模板。
    """
    if explicit and explicit not in CUSTOM_PRESET_KEYS:
        return explicit
    provider_type = _provider_type(registry_db, provider_id)
    if provider_type and provider_type not in CUSTOM_PRESET_KEYS:
        return provider_type
    return provider_id


def _latest_by_id(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        item_id = str(row.get("id") or "")
        if not item_id:
            continue
        version = int(row.get("version") or 0)
        current = latest.get(item_id)
        if current is None or version > int(current.get("version") or 0):
            latest[item_id] = row
    return latest


def _scope_matches(row: dict[str, Any], provider_id: str, model: str, native_format: str, currency: str) -> bool:
    return (
        str(row.get("provider_id") or "") == provider_id
        and str(row.get("model") or "") == model
        and str(row.get("native_format") or "") == native_format
        and str(row.get("currency") or "") == currency
    )


def _find_target(
    latest_rows: dict[str, dict[str, Any]],
    *,
    provider_id: str,
    model: str,
    native_format: str,
    currency: str,
    base_price_id: Any = ...,
) -> dict[str, Any] | None:
    candidates = [
        row
        for row in latest_rows.values()
        if _scope_matches(row, provider_id, model, native_format, currency)
        and (
            base_price_id is ...
            or (row.get("base_price_id") or None) == base_price_id
        )
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda row: (int(row.get("version") or 0), str(row.get("id") or "")), reverse=True)
    return candidates[0]


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _derive_price_id(provider_id: str, model: str, native_format: str) -> str:
    parts = [provider_id, _slug(model) or "model"]
    if native_format:
        parts.append(_PROTOCOL_SHORT.get(native_format, _slug(native_format) or "protocol"))
    raw = "-".join(part for part in parts if part)
    raw = re.sub(r"[^a-z0-9_-]+", "-", raw.lower()).strip("-")
    return (raw or "draft")[:64].rstrip("-") or "draft"


def _unique_id(base: str, taken: set[str]) -> str:
    candidate = base[:64].rstrip("-") or "draft"
    if candidate not in taken:
        return candidate
    for index in range(2, 10001):
        suffix = f"-{index}"
        prefix = base[: 64 - len(suffix)].rstrip("-") or "draft"
        candidate = prefix + suffix
        if candidate not in taken:
            return candidate
    raise RuntimeError("无法分配唯一条目编号")


def _effective_for(
    hint: str | None,
    latest: dict[str, Any] | None,
    default_effective_from: str | None,
) -> tuple[str | None, str | None]:
    """按模板提示与现有最新版本决定草案生效起；不合法时留空并给出原因。

    官方价目页（按量/按请求计费的 API 价）通常不标生效时间：模板未给出 hint 时
    按解析时刻立即生效（default_effective_from），不再要求人工手填。
    """
    candidate = hint if hint is not None else default_effective_from
    if candidate is None:
        return None, "effective_from_missing"
    if latest is None:
        return candidate, None
    latest_from = pricing.normalize_price_time(latest.get("effective_from"))
    if latest_from is not None and candidate <= latest_from:
        return None, "effective_from_must_be_after_latest"
    latest_to_raw = latest.get("effective_to")
    if latest_to_raw:
        latest_to = pricing.normalize_price_time(latest_to_raw)
        if latest_to is not None and candidate < latest_to:
            return None, "effective_from_overlaps_latest"
    return candidate, None


def _pending_price_proposals(admin_db: str | None, provider_id: str) -> list[dict[str, Any]]:
    """读待处理的价格 / 规则跟踪提案；跟踪表缺失或读取失败时跳过提案来源，退回内置模板。"""
    try:
        return tracking_store.pending_price_proposals(admin_db, provider_id)
    except tracking_store.TrackingNotReady:
        return []


def _proposal_effective(
    proposal: dict[str, Any],
    existing: dict[str, Any] | None,
    default_effective_from: str,
    add_reason: Any,
) -> tuple[str | None, str | None]:
    """按提案生效期决定草案生效起止；缺生效起时留空并记原因，避免确认时与提案不一致。"""
    effective_from, effective_to = proposal_service.proposal_times(proposal)
    if effective_from is None:
        add_reason(proposal_service.REASON_EFFECTIVE_FROM_MISSING)
        return None, effective_to
    effective, reason = _effective_for(effective_from, existing, default_effective_from)
    add_reason(reason)
    return effective, effective_to


def _apply_effective(part: dict[str, Any] | None, effective: str | None, effective_to: str | None) -> None:
    """同一草案的各部分生效期保持一致：带提案确认时 WP5B 要求所有 op 与提案生效期一致。"""
    if part is None:
        return
    part["suggested_effective_from"] = effective
    fields = part.get("fields")
    if isinstance(fields, dict):
        fields["effective_from"] = effective
        fields["effective_to"] = effective_to


def _build_standalone_draft(
    proposal: dict[str, Any],
    *,
    query: dict[str, Any],
    preset_id: str,
    latest_prices: dict[str, dict[str, Any]],
    latest_rules: dict[str, dict[str, Any]],
    taken_price_ids: set[str],
    taken_rule_ids: set[str],
    default_effective_from: str,
    template_version: str,
) -> dict[str, Any] | None:
    """待处理提案没有命中模板条目时，按提案字段生成独立草案（只含提案目标部分）。"""
    kind = proposal_service.proposal_kind(proposal)
    if kind is None:
        return None
    latest_rows = list(latest_prices.values()) + list(latest_rules.values())
    scope = proposal_service.standalone_scope(proposal, query, latest_rows)
    if scope is None:
        return None
    payload, fields = proposal_service.payload_fields(proposal)
    provider_id = scope["provider_id"]
    model = scope["model"]
    native_format = scope["native_format"]
    currency = scope["currency"]
    reasons: list[str] = []

    def add_reason(reason: str | None) -> None:
        if reason and reason not in reasons:
            reasons.append(reason)

    if proposal_service.requires_review(payload):
        add_reason(proposal_service.REASON_PROPOSAL_REQUIRES_REVIEW)

    proposed_id = fields.get("id")
    proposed_id = proposed_id.strip() if isinstance(proposed_id, str) else ""
    existing_price = _find_target(
        latest_prices,
        provider_id=provider_id,
        model=model,
        native_format=native_format,
        currency=currency,
    )
    if existing_price is None and proposed_id and proposed_id in latest_prices:
        candidate = latest_prices[proposed_id]
        if str(candidate.get("provider_id") or "") == provider_id and str(candidate.get("model") or "") == model:
            existing_price = candidate

    base_price_draft: dict[str, Any] | None = None
    rule_draft: dict[str, Any] | None = None

    if kind == "price":
        price_fields: dict[str, Any] = {
            "id": "",
            "provider_id": provider_id,
            "model": model,
            "native_format": native_format,
            "currency": currency,
            "input_price_micros": None,
            "output_price_micros": None,
            "cache_read_price_micros": None,
            "cache_write_price_micros": None,
            "note": None,
        }
        if existing_price is not None:
            for key in proposal_service.PRICE_RATE_KEYS:
                price_fields[key] = existing_price.get(key)
            price_fields["note"] = existing_price.get("note")
            price_entry_id = str(existing_price["id"])
            price_mode = "next_version"
            price_latest_version: int | None = int(existing_price.get("version") or 0)
        else:
            base_id = proposed_id if proposed_id and _ID_RE.match(proposed_id) else _derive_price_id(provider_id, model, native_format)
            price_entry_id = _unique_id(base_id, taken_price_ids)
            taken_price_ids.add(price_entry_id)
            price_mode = "new"
            price_latest_version = None
        price_fields["id"] = price_entry_id
        price_fields = proposal_service.apply_price_fields(
            price_fields, fields, add_reason, conflict_reason=None
        )
        effective, effective_to = _proposal_effective(
            proposal, existing_price, default_effective_from, add_reason
        )
        price_fields["effective_from"] = effective
        price_fields["effective_to"] = effective_to
        base_price_draft = {
            "mode": price_mode,
            "entry_id": price_entry_id,
            "latest_version": price_latest_version,
            "suggested_effective_from": effective,
            "fields": price_fields,
        }
    else:
        base_ref_filter: Any = fields.get("base_price_id")
        if not isinstance(base_ref_filter, str) or not base_ref_filter.strip():
            base_ref_filter = ...
        existing_rule = _find_target(
            latest_rules,
            provider_id=provider_id,
            model=model,
            native_format=native_format,
            currency=currency,
            base_price_id=base_ref_filter,
        )
        if existing_rule is None and proposed_id and proposed_id in latest_rules:
            candidate = latest_rules[proposed_id]
            if str(candidate.get("provider_id") or "") == provider_id and str(candidate.get("model") or "") == model:
                existing_rule = candidate
        if existing_rule is not None:
            rule_entry_id = str(existing_rule["id"])
            rule_mode = "next_version"
            rule_latest_version: int | None = int(existing_rule.get("version") or 0)
        else:
            base_id = proposed_id if proposed_id and _ID_RE.match(proposed_id) else (
                _derive_price_id(provider_id, model, native_format) + "-rule"
            )
            rule_entry_id = _unique_id(base_id, taken_rule_ids)
            taken_rule_ids.add(rule_entry_id)
            rule_mode = "new"
            rule_latest_version = None
        existing_rule_json: dict[str, Any] | None = None
        if existing_rule is not None:
            raw_rule = existing_rule.get("rule_json")
            existing_rule_json = raw_rule if isinstance(raw_rule, dict) else proposal_service.parse_rule_json(raw_rule)
        base_price_ref = fields.get("base_price_id")
        if not isinstance(base_price_ref, str) or not base_price_ref.strip():
            base_price_ref = str(existing_rule.get("base_price_id") or "") if existing_rule is not None else ""
        rule_fields: dict[str, Any] = {
            "id": rule_entry_id,
            "provider_id": provider_id,
            "model": model,
            "native_format": native_format,
            "currency": currency,
            "effective_from": None,
            "effective_to": None,
            "base_price_id": base_price_ref or None,
            "pricing_model_type": (
                str(existing_rule.get("pricing_model_type") or "rule_set")
                if existing_rule is not None
                else str(fields.get("pricing_model_type") or "rule_set")
            ),
            "rule_json": copy.deepcopy(existing_rule_json),
            "note": existing_rule.get("note") if existing_rule is not None else None,
        }
        rule_fields = proposal_service.apply_rule_fields(
            rule_fields, fields, add_reason, conflict_reason=None
        )
        if not isinstance(rule_fields.get("rule_json"), dict):
            return None
        effective, effective_to = _proposal_effective(
            proposal, existing_rule, default_effective_from, add_reason
        )
        rule_fields["effective_from"] = effective
        rule_fields["effective_to"] = effective_to
        rule_draft = {
            "mode": rule_mode,
            "entry_id": rule_entry_id,
            "latest_version": rule_latest_version,
            "suggested_effective_from": effective,
            "fields": rule_fields,
        }

    source, evidence = proposal_service.source_and_evidence(proposal, template_version)
    return {
        "draft_id": str(proposal.get("id") or ""),
        "source": source,
        "match": {
            "provider_id": provider_id,
            "preset_id": preset_id,
            "model": model,
            "native_format": native_format,
            "currency": currency,
        },
        "base_price": base_price_draft,
        "rule": rule_draft,
        "needs_review": bool(reasons),
        "review_reasons": reasons,
        "unmodeled_terms": [],
        "evidence": evidence,
    }


def _build_drafts(
    catalog: dict[str, Any],
    *,
    query: dict[str, Any],
    preset_id: str,
    prices: list[dict[str, Any]],
    rules: list[dict[str, Any]],
    default_effective_from: str,
    proposals: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    matched = templates_service.match_templates(
        catalog,
        preset_id=preset_id,
        model=query["model"],
        native_format=query["native_format"],
        currency=query["currency"],
    )
    latest_prices = _latest_by_id(prices)
    latest_rules = _latest_by_id(rules)
    taken_price_ids = set(latest_prices)
    taken_rule_ids = set(latest_rules)
    template_version = str(catalog.get("template_version") or "")
    provider_id = query["provider_id"]
    model = query["model"]
    pending = [item for item in (proposals or []) if isinstance(item, dict)]
    used_proposal_ids: set[str] = set()

    drafts: list[dict[str, Any]] = []
    for entry in matched:
        native_format = str(entry.get("native_format") or "")
        currency = str(entry.get("currency") or "")
        hint = entry.get("effective_from_hint")
        reasons: list[str] = []

        def add_reason(reason: str | None) -> None:
            if reason and reason not in reasons:
                reasons.append(reason)

        existing_price = _find_target(
            latest_prices,
            provider_id=provider_id,
            model=model,
            native_format=native_format,
            currency=currency,
        )
        price_entry_id: str | None = None
        price_draft: dict[str, Any] | None = None
        rule_entry_id: str | None = None
        existing_rule: dict[str, Any] | None = None
        if entry.get("base_price") is not None:
            if existing_price is not None:
                price_entry_id = str(existing_price["id"])
                price_mode = "next_version"
                price_latest_version: int | None = int(existing_price.get("version") or 0)
            else:
                base_id = entry.get("suggested_price_id") or _derive_price_id(provider_id, model, native_format)
                price_entry_id = _unique_id(base_id, taken_price_ids)
                taken_price_ids.add(price_entry_id)
                price_mode = "new"
                price_latest_version = None
            effective, reason = _effective_for(hint, existing_price, default_effective_from)
            add_reason(reason)
            price_draft = {
                "mode": price_mode,
                "entry_id": price_entry_id,
                "latest_version": price_latest_version,
                "suggested_effective_from": effective,
                "fields": {
                    "id": price_entry_id,
                    "provider_id": provider_id,
                    "model": model,
                    "native_format": native_format,
                    "currency": currency,
                    **entry["base_price"],
                    "effective_from": effective,
                    "effective_to": None,
                    "note": entry.get("note"),
                },
            }
        else:
            price_entry_id = str(existing_price["id"]) if existing_price is not None else None

        rule_draft: dict[str, Any] | None = None
        if entry.get("rule") is not None:
            base_ref = price_entry_id
            existing_rule = _find_target(
                latest_rules,
                provider_id=provider_id,
                model=model,
                native_format=native_format,
                currency=currency,
                base_price_id=base_ref,
            )
            if existing_rule is not None:
                rule_entry_id = str(existing_rule["id"])
                rule_mode = "next_version"
                rule_latest_version: int | None = int(existing_rule.get("version") or 0)
            else:
                if entry.get("suggested_rule_id"):
                    base_rule_id = entry["suggested_rule_id"]
                elif price_entry_id:
                    suffix = "-rule"
                    base_rule_id = price_entry_id[: 64 - len(suffix)].rstrip("-") + suffix
                else:
                    base_rule_id = _derive_price_id(provider_id, model, native_format) + "-rule"
                rule_entry_id = _unique_id(base_rule_id, taken_rule_ids)
                taken_rule_ids.add(rule_entry_id)
                rule_mode = "new"
                rule_latest_version = None
            effective, reason = _effective_for(hint, existing_rule, default_effective_from)
            add_reason(reason)
            rule_draft = {
                "mode": rule_mode,
                "entry_id": rule_entry_id,
                "latest_version": rule_latest_version,
                "suggested_effective_from": effective,
                "fields": {
                    "id": rule_entry_id,
                    "provider_id": provider_id,
                    "model": model,
                    "native_format": native_format,
                    "currency": currency,
                    "effective_from": effective,
                    "effective_to": None,
                    "base_price_id": base_ref,
                    "pricing_model_type": entry["rule"]["pricing_model_type"],
                    "rule_json": copy.deepcopy(entry["rule"]["rule_json"]),
                    "note": entry.get("note"),
                },
            }

        unmodeled_terms = list(entry.get("unmodeled_terms") or [])
        draft: dict[str, Any] = {
            "draft_id": entry["draft_id"],
            "source": {
                "kind": "official_template",
                "label": entry["source"]["label"],
                "url": entry["source"]["url"],
                "captured_at": entry["source"]["captured_at"],
                "template_version": template_version,
            },
            "match": {
                "provider_id": provider_id,
                "preset_id": preset_id,
                "model": model,
                "native_format": native_format,
                "currency": currency,
            },
            "base_price": price_draft,
            "rule": rule_draft,
            "needs_review": bool(reasons) or bool(unmodeled_terms),
            "review_reasons": reasons,
            "unmodeled_terms": unmodeled_terms,
        }
        # WP5E-2：同一范围有待处理跟踪提案时，优先以提案为来源，不再出模板草案
        keys = proposal_service.template_keys(query, entry, price_entry_id, rule_entry_id)
        matching = [item for item in pending if proposal_service.matches_template(item, query, entry, keys)]
        matching.sort(
            key=lambda item: str(item.get("updated_at") or item.get("last_seen_at") or ""),
            reverse=True,
        )
        if matching:
            primary = matching[0]
            payload, fields = proposal_service.payload_fields(primary)
            kind = proposal_service.proposal_kind(primary)
            prop_reasons: list[str] = []

            def add_prop_reason(reason: str | None) -> None:
                if reason and reason not in prop_reasons:
                    prop_reasons.append(reason)

            effective, effective_to = _proposal_effective(
                primary,
                existing_price if kind == "price" else existing_rule,
                default_effective_from,
                add_prop_reason,
            )
            _apply_effective(price_draft, effective, effective_to)
            _apply_effective(rule_draft, effective, effective_to)
            if proposal_service.requires_review(payload):
                add_prop_reason(proposal_service.REASON_PROPOSAL_REQUIRES_REVIEW)
            if kind == "price" and price_draft is not None:
                price_draft["fields"] = proposal_service.apply_price_fields(
                    price_draft["fields"], fields, add_prop_reason
                )
            elif kind == "rule" and rule_draft is not None:
                rule_draft["fields"] = proposal_service.apply_rule_fields(
                    rule_draft["fields"], fields, add_prop_reason
                )
            source, evidence = proposal_service.source_and_evidence(primary, template_version)
            draft = {
                "draft_id": entry["draft_id"],
                "source": source,
                "match": draft["match"],
                "base_price": price_draft,
                "rule": rule_draft,
                "needs_review": bool(prop_reasons) or bool(unmodeled_terms),
                "review_reasons": prop_reasons,
                "unmodeled_terms": unmodeled_terms,
                "evidence": evidence,
            }
            used_proposal_ids.add(str(primary.get("id") or ""))
        drafts.append(draft)

    # 未命中模板条目的待处理提案，按查询的模型独立成草案
    for proposal in pending:
        proposal_id = str(proposal.get("id") or "")
        if not proposal_id or proposal_id in used_proposal_ids:
            continue
        standalone = _build_standalone_draft(
            proposal,
            query=query,
            preset_id=preset_id,
            latest_prices=latest_prices,
            latest_rules=latest_rules,
            taken_price_ids=taken_price_ids,
            taken_rule_ids=taken_rule_ids,
            default_effective_from=default_effective_from,
            template_version=template_version,
        )
        if standalone is not None:
            drafts.append(standalone)
            used_proposal_ids.add(proposal_id)
    return drafts


def resolve_drafts(
    admin_db: str | None,
    registry_db: str | None,
    *,
    provider_id: Any,
    model: Any,
    preset_id: Any = None,
    native_format: Any = None,
    currency: Any = None,
    now: float | None = None,
    catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """解析官方计价草案（只读）。参数、模板或库不可用时抛 PricingDraftError。"""
    query = _validate_query(
        provider_id=provider_id,
        model=model,
        preset_id=preset_id,
        native_format=native_format,
        currency=currency,
    )
    if catalog is None:
        try:
            catalog = templates_service.load_template_catalog()
        except templates_service.TemplateCatalogError as exc:
            raise PricingDraftError("pricing_drafts_not_ready", str(exc), 503) from exc
    try:
        prices = pricing.list_prices(admin_db, registry_db)
        rules = pricing.list_price_rules(admin_db, registry_db)
    except pricing.PricingNotReady as exc:
        raise PricingDraftError("pricing_not_ready", str(exc), 503) from exc
    resolved_preset = _resolve_preset_id(registry_db, query["provider_id"], query["preset_id"])
    sampled_at = pricing.utc_now_iso(now)
    pending = _pending_price_proposals(admin_db, query["provider_id"])
    drafts = _build_drafts(
        catalog,
        query=query,
        preset_id=resolved_preset,
        prices=prices,
        rules=rules,
        default_effective_from=sampled_at,
        proposals=pending,
    )
    return {
        "sampled_at": sampled_at,
        "template_version": str(catalog.get("template_version") or ""),
        "drafts": drafts,
    }


def resolve_draft_by_id(
    admin_db: str | None,
    registry_db: str | None,
    draft_id: Any,
    *,
    provider_id: Any = None,
    model: Any = None,
    native_format: Any = None,
    currency: Any = None,
    now: float | None = None,
    catalog: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """按模板条目编号解析单条官方计价草案（只读）；未知编号返回 None。

    provider_id / model / 协议面 / 币种未给时取模板条目自身的值；显式给出时按它定位
    目标范围（例如真实接入方编号与模板键不同）。参数、模板或库不可用时抛 PricingDraftError。
    """
    if not isinstance(draft_id, str) or not draft_id.strip():
        return None
    wanted = draft_id.strip()
    if catalog is None:
        try:
            catalog = templates_service.load_template_catalog()
        except templates_service.TemplateCatalogError as exc:
            raise PricingDraftError("pricing_drafts_not_ready", str(exc), 503) from exc
    entry = templates_service.get_template_entry(catalog, wanted)
    if entry is None:
        return _resolve_proposal_draft_by_id(
            admin_db,
            registry_db,
            wanted,
            provider_id=provider_id,
            model=model,
            native_format=native_format,
            currency=currency,
            now=now,
            catalog=catalog,
        )
    provider_text = str(provider_id or "").strip() or str(entry.get("preset_id") or "")
    model_text = str(model or "").strip() or str(entry.get("model") or "")
    format_text = str(native_format or "").strip() or (entry.get("native_format") or None)
    currency_text = str(currency or "").strip() or str(entry.get("currency") or "")
    result = resolve_drafts(
        admin_db,
        registry_db,
        provider_id=provider_text,
        model=model_text,
        preset_id=entry.get("preset_id"),
        native_format=format_text,
        currency=currency_text,
        now=now,
        catalog=catalog,
    )
    for draft in result.get("drafts") or []:
        if isinstance(draft, dict) and draft.get("draft_id") == wanted:
            return draft
    return None


def _resolve_proposal_draft_by_id(
    admin_db: str | None,
    registry_db: str | None,
    proposal_id: str,
    *,
    provider_id: Any = None,
    model: Any = None,
    native_format: Any = None,
    currency: Any = None,
    now: float | None = None,
    catalog: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """按待处理跟踪提案编号找到对应草案（WP5E-2：提案独立成草案时 draft_id 即提案编号）。"""
    try:
        proposal = tracking_store.get_pending_price_proposal(admin_db, proposal_id)
    except tracking_store.TrackingNotReady:
        return None
    if proposal is None:
        return None
    payload, fields = proposal_service.payload_fields(proposal)
    provider_text = str(provider_id or "").strip() or str(proposal.get("provider_id") or "")
    model_text = str(model or "").strip() or proposal_service.proposal_model(proposal)
    if not provider_text or not model_text:
        return None
    scope_format, scope_currency = proposal_service.scope_fields(fields)
    format_text = str(native_format or "").strip() or scope_format or None
    currency_text = str(currency or "").strip() or scope_currency or None
    result = resolve_drafts(
        admin_db,
        registry_db,
        provider_id=provider_text,
        model=model_text,
        preset_id=None,
        native_format=format_text,
        currency=currency_text,
        now=now,
        catalog=catalog,
    )
    for draft in result.get("drafts") or []:
        if not isinstance(draft, dict):
            continue
        source = draft.get("source") if isinstance(draft.get("source"), dict) else {}
        if draft.get("draft_id") == proposal_id or source.get("proposal_id") == proposal_id:
            return draft
    return None
