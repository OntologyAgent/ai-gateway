"""定价域写操作预填（价格/规则/平台费/积分包/套餐，从 chat_write 迁出）。"""

from __future__ import annotations

import json
import re
from datetime import datetime

from server.pricing import service as pricing_service
from server.pricing import drafts as pricing_drafts_service

from server.chat.prefills.common import _admin


def _parse_price_time(value: str):
    """带时区秒级 RFC 3339 → datetime；形状不合法返回 None。"""
    text = str(value or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(Z|[+-]\d{2}:\d{2})", text):
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _price_latest(item_id: str) -> tuple[dict | None, str | None]:
    main = _admin()
    try:
        rows = pricing_service.list_prices(
            main.ADMIN_DB, main.REGISTRY_DB, id_filter=item_id, limit=1
        )
    except pricing_service.PricingNotReady as exc:
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001
        return None, "管理库读不了（%s）" % type(exc).__name__
    return (rows[0] if rows else None), None


def _explicit_text(args: dict, key: str) -> str:
    raw = args.get(key)
    if raw is None:
        return ""
    return str(raw).strip()


def _draft_prefill(draft_id: str, args: dict) -> tuple[dict | None, str | None]:
    """按草案编号解析一条官方计价草案（只读）；找不到或解析不了返回错误。"""
    main = _admin()
    try:
        draft = pricing_drafts_service.resolve_draft_by_id(
            main.ADMIN_DB,
            main.REGISTRY_DB,
            draft_id,
            provider_id=_explicit_text(args, "provider_id") or None,
            model=_explicit_text(args, "model") or None,
            native_format=_explicit_text(args, "native_format") or None,
            currency=_explicit_text(args, "currency") or None,
        )
    except pricing_drafts_service.PricingDraftError as exc:
        return None, str(exc.detail)
    except Exception as exc:  # noqa: BLE001
        return None, "草案解析失败（%s）" % type(exc).__name__
    if draft is None:
        return None, "没有这个官方计价草案：" + draft_id
    return draft, None


def _price_values_from_draft(draft_price: dict, args: dict) -> dict:
    """草案基础价字段打底，显式传入的非空字段优先覆盖。"""
    fields = draft_price.get("fields") or {}
    values = {
        "id": str(fields.get("id") or ""),
        "provider_id": str(fields.get("provider_id") or ""),
        "model": str(fields.get("model") or ""),
        "native_format": str(fields.get("native_format") or ""),
        "currency": str(fields.get("currency") or "USD").strip().upper() or "USD",
        "input_price_micros": "" if fields.get("input_price_micros") is None else str(fields.get("input_price_micros")),
        "output_price_micros": "" if fields.get("output_price_micros") is None else str(fields.get("output_price_micros")),
        "cache_read_price_micros": "" if fields.get("cache_read_price_micros") is None else str(fields.get("cache_read_price_micros")),
        "cache_write_price_micros": "" if fields.get("cache_write_price_micros") is None else str(fields.get("cache_write_price_micros")),
        "effective_from": str(fields.get("effective_from") or ""),
        "effective_to": str(fields.get("effective_to") or ""),
        "note": str(fields.get("note") or ""),
    }
    for key in list(values):
        explicit = _explicit_text(args, key)
        if explicit:
            values[key] = explicit
    values["currency"] = values["currency"].strip().upper() or "USD"
    return values


def _rule_values_from_draft(draft_rule: dict, args: dict) -> dict:
    """草案规则字段打底，显式传入的非空字段优先覆盖。"""
    fields = draft_rule.get("fields") or {}
    values = {
        "id": str(fields.get("id") or ""),
        "provider_id": str(fields.get("provider_id") or ""),
        "model": str(fields.get("model") or ""),
        "native_format": str(fields.get("native_format") or ""),
        "currency": str(fields.get("currency") or "USD").strip().upper() or "USD",
        "effective_from": str(fields.get("effective_from") or ""),
        "effective_to": str(fields.get("effective_to") or ""),
        "base_price_id": str(fields.get("base_price_id") or ""),
        "pricing_model_type": str(fields.get("pricing_model_type") or "rule_set"),
        "rule_json": _rule_json_text(fields.get("rule_json")),
        "note": str(fields.get("note") or ""),
    }
    for key in list(values):
        explicit = _rule_json_text(args.get(key)) if key == "rule_json" else _explicit_text(args, key)
        if explicit:
            values[key] = explicit
    values["currency"] = values["currency"].strip().upper() or "USD"
    if not values["rule_json"]:
        values["rule_json"] = _rule_default_json(values["pricing_model_type"])
    return values


def _draft_proposal_id(draft: dict | None) -> str:
    source = (draft or {}).get("source")
    if not isinstance(source, dict):
        return ""
    if source.get("kind") != "tracking_proposal":
        return ""
    proposal_id = source.get("proposal_id")
    return proposal_id.strip() if isinstance(proposal_id, str) else ""


def prefill_price_publish(args: dict) -> tuple[dict | None, str | None]:
    draft_id = _explicit_text(args, "draft_id")
    if draft_id:
        draft, err = _draft_prefill(draft_id, args)
        if err:
            return None, err
        draft_price = (draft or {}).get("base_price")
        if not draft_price:
            return None, "官方计价草案 " + draft_id + " 没有基础价，请改用 propose_price_rule_publish 或手动填写"
        values = _price_values_from_draft(draft_price, args)
        proposal_id = str(args.get("proposal_id") or "").strip() or _draft_proposal_id(draft)
        if proposal_id:
            values["proposal_id"] = proposal_id
        return values, None
    item_id = str(args.get("id") or "").strip()
    values = {
        "id": item_id,
        "provider_id": str(args.get("provider_id") or "").strip(),
        "model": str(args.get("model") or "").strip(),
        "native_format": str(args.get("native_format") or "").strip(),
        "currency": str(args.get("currency") or "USD").strip().upper() or "USD",
        "input_price_micros": str(args.get("input_price_micros") or "").strip(),
        "output_price_micros": str(args.get("output_price_micros") or "").strip(),
        "cache_read_price_micros": str(args.get("cache_read_price_micros") or "").strip(),
        "cache_write_price_micros": str(args.get("cache_write_price_micros") or "").strip(),
        "effective_from": str(args.get("effective_from") or "").strip(),
        "effective_to": str(args.get("effective_to") or "").strip(),
        "note": str(args.get("note") or "").strip(),
    }
    proposal_id = str(args.get("proposal_id") or "").strip()
    if proposal_id:
        values["proposal_id"] = proposal_id
    if item_id:
        row, err = _price_latest(item_id)
        if err:
            return None, err
        if row:
            values.update(
                {
                    "provider_id": str(row.get("provider_id") or ""),
                    "model": str(row.get("model") or ""),
                    "native_format": str(row.get("native_format") or ""),
                    "currency": str(row.get("currency") or "USD"),
                    "input_price_micros": "" if row.get("input_price_micros") is None else str(row.get("input_price_micros")),
                    "output_price_micros": "" if row.get("output_price_micros") is None else str(row.get("output_price_micros")),
                    "cache_read_price_micros": "" if row.get("cache_read_price_micros") is None else str(row.get("cache_read_price_micros")),
                    "cache_write_price_micros": "" if row.get("cache_write_price_micros") is None else str(row.get("cache_write_price_micros")),
                    "note": str(row.get("note") or ""),
                }
            )
    return values, None


def _rule_default_json(model_type: str) -> str:
    payload = {"include_base_price": True} if model_type == "rule_set" else {"meter": "input_tokens", "params": {}}
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _rule_json_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    try:
        return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)
    except (TypeError, ValueError):
        return ""


def _rule_latest(rule_id: str) -> tuple[dict | None, str | None]:
    main = _admin()
    try:
        rows = pricing_service.list_price_rules(
            main.ADMIN_DB, main.REGISTRY_DB, id_filter=rule_id, limit=1
        )
    except pricing_service.PricingNotReady as exc:
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001
        return None, "管理库读不了（%s）" % type(exc).__name__
    return (rows[0] if rows else None), None


def prefill_price_rule_publish(args: dict) -> tuple[dict | None, str | None]:
    draft_id = _explicit_text(args, "draft_id")
    if draft_id:
        draft, err = _draft_prefill(draft_id, args)
        if err:
            return None, err
        draft_rule = (draft or {}).get("rule")
        if not draft_rule:
            return None, "官方计价草案 " + draft_id + " 没有计价规则，请改用 propose_price_publish 或手动填写"
        values = _rule_values_from_draft(draft_rule, args)
        proposal_id = str(args.get("proposal_id") or "").strip() or _draft_proposal_id(draft)
        if proposal_id:
            values["proposal_id"] = proposal_id
        return values, None
    rule_id = str(args.get("id") or "").strip()
    model_type = str(args.get("pricing_model_type") or "").strip()
    values = {
        "id": rule_id,
        "provider_id": str(args.get("provider_id") or "").strip(),
        "model": str(args.get("model") or "").strip(),
        "native_format": str(args.get("native_format") or "").strip(),
        "currency": str(args.get("currency") or "USD").strip().upper() or "USD",
        "effective_from": str(args.get("effective_from") or "").strip(),
        "effective_to": str(args.get("effective_to") or "").strip(),
        "base_price_id": str(args.get("base_price_id") or "").strip(),
        "pricing_model_type": model_type or "rule_set",
        "rule_json": _rule_json_text(args.get("rule_json")),
        "note": str(args.get("note") or "").strip(),
    }
    proposal_id = str(args.get("proposal_id") or "").strip()
    if proposal_id:
        values["proposal_id"] = proposal_id
    if rule_id:
        row, err = _rule_latest(rule_id)
        if err:
            return None, err
        if row:
            values.update(
                {
                    "provider_id": str(row.get("provider_id") or ""),
                    "model": str(row.get("model") or ""),
                    "native_format": str(row.get("native_format") or ""),
                    "currency": str(row.get("currency") or "USD"),
                    "pricing_model_type": str(row.get("pricing_model_type") or values["pricing_model_type"]),
                    "rule_json": _rule_json_text(row.get("rule_json")) or values["rule_json"],
                    "base_price_id": str(row.get("base_price_id") or ""),
                    "note": str(row.get("note") or ""),
                }
            )
    if not values["rule_json"]:
        values["rule_json"] = _rule_default_json(values["pricing_model_type"])
    return values, None


_FEE_DEFAULT_CONDITION = "{}"


_FEE_DEFAULT_EFFECT = json.dumps({"percentage": "5", "period": "one_time"}, ensure_ascii=False, indent=2)


def _fee_json_text(value, default_text: str) -> str:
    if value is None:
        return default_text
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default_text
        try:
            parsed = json.loads(text)
        except ValueError:
            return text
        if isinstance(parsed, dict):
            return json.dumps(parsed, ensure_ascii=False, indent=2, sort_keys=True)
        return text
    try:
        return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)
    except (TypeError, ValueError):
        return default_text


def _fee_latest(fee_id: str) -> tuple[dict | None, str | None]:
    main = _admin()
    try:
        rows = pricing_service.list_provider_fees(
            main.ADMIN_DB, main.REGISTRY_DB, id_filter=fee_id, limit=1
        )
    except pricing_service.PricingNotReady as exc:
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001
        return None, "管理库读不了（%s）" % type(exc).__name__
    return (rows[0] if rows else None), None


def prefill_provider_fee_publish(args: dict) -> tuple[dict | None, str | None]:
    fee_id = str(args.get("id") or "").strip()
    values = {
        "id": fee_id,
        "provider_id": str(args.get("provider_id") or "").strip(),
        "name": str(args.get("name") or "").strip(),
        "fee_type": str(args.get("fee_type") or "").strip() or "platform_fee",
        "basis": str(args.get("basis") or "").strip() or "topup_amount",
        "currency": str(args.get("currency") or "USD").strip().upper() or "USD",
        "charge_to": str(args.get("charge_to") or "").strip() or "on_top",
        "stack_group": str(args.get("stack_group") or "").strip(),
        "condition_json": _fee_json_text(args.get("condition_json"), _FEE_DEFAULT_CONDITION),
        "effect_json": _fee_json_text(args.get("effect_json"), _FEE_DEFAULT_EFFECT),
        "effective_from": str(args.get("effective_from") or "").strip(),
        "effective_to": str(args.get("effective_to") or "").strip(),
        "note": str(args.get("note") or "").strip(),
    }
    proposal_id = str(args.get("proposal_id") or "").strip()
    if proposal_id:
        values["proposal_id"] = proposal_id
    if fee_id:
        row, err = _fee_latest(fee_id)
        if err:
            return None, err
        if row:
            values.update(
                {
                    "provider_id": str(row.get("provider_id") or ""),
                    "name": str(row.get("name") or ""),
                    "fee_type": str(row.get("fee_type") or values["fee_type"]),
                    "basis": str(row.get("basis") or values["basis"]),
                    "currency": str(row.get("currency") or "USD"),
                    "charge_to": str(row.get("charge_to") or values["charge_to"]),
                    "stack_group": str(row.get("stack_group") or ""),
                    "condition_json": _fee_json_text(row.get("condition_json"), _FEE_DEFAULT_CONDITION),
                    "effect_json": _fee_json_text(row.get("effect_json"), _FEE_DEFAULT_EFFECT),
                    "note": str(row.get("note") or ""),
                }
            )
    return values, None


_PACK_DEFAULTS = {
    "price_json": "{}",
    "credits_json": json.dumps({"mode": "fixed", "credits": 10000}, ensure_ascii=False, indent=2),
    "validity_json": json.dumps({"never_expires": True}, ensure_ascii=False, indent=2),
    "limits_json": "{}",
    "eligibility_json": "{}",
    "application_json": "{}",
    "refund_json": json.dumps({"refundable": False}, ensure_ascii=False, indent=2),
}


def _pack_latest(pack_id: str) -> tuple[dict | None, str | None]:
    main = _admin()
    try:
        rows = pricing_service.list_credit_packs(
            main.ADMIN_DB, main.REGISTRY_DB, id_filter=pack_id, limit=1
        )
    except pricing_service.PricingNotReady as exc:
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001
        return None, "管理库读不了（%s）" % type(exc).__name__
    return (rows[0] if rows else None), None


def prefill_credit_pack_publish(args: dict) -> tuple[dict | None, str | None]:
    pack_id = str(args.get("id") or "").strip()
    values: dict = {
        "id": pack_id,
        "provider_id": str(args.get("provider_id") or "").strip(),
        "kind": str(args.get("kind") or "").strip() or "pack",
        "name": str(args.get("name") or "").strip(),
        "currency": str(args.get("currency") or "USD").strip().upper() or "USD",
        "effective_from": str(args.get("effective_from") or "").strip(),
        "effective_to": str(args.get("effective_to") or "").strip(),
        "note": str(args.get("note") or "").strip(),
    }
    for key, default_text in _PACK_DEFAULTS.items():
        values[key] = _fee_json_text(args.get(key), default_text)
    proposal_id = str(args.get("proposal_id") or "").strip()
    if proposal_id:
        values["proposal_id"] = proposal_id
    if pack_id:
        row, err = _pack_latest(pack_id)
        if err:
            return None, err
        if row:
            values.update(
                {
                    "provider_id": str(row.get("provider_id") or ""),
                    "kind": str(row.get("kind") or values["kind"]),
                    "name": str(row.get("name") or ""),
                    "currency": str(row.get("currency") or "USD"),
                    "note": str(row.get("note") or ""),
                }
            )
            for key, default_text in _PACK_DEFAULTS.items():
                values[key] = _fee_json_text(row.get(key), default_text)
    return values, None


_PLAN_DEFAULTS = {
    "price_json": json.dumps({"cycle": "month", "price_micros": 0}, ensure_ascii=False, indent=2),
    "quotas_json": json.dumps({"pools": [{"id": "monthly", "credits": 10000, "window": "month"}]}, ensure_ascii=False, indent=2),
    "credit_charge_json": json.dumps({"mode": "api_price"}, ensure_ascii=False, indent=2),
    "rate_limits_json": "{}",
    "overage_json": json.dumps({"mode": "wait", "wait_for": "5h"}, ensure_ascii=False, indent=2),
    "eligibility_json": json.dumps({"key_isolation": "shared"}, ensure_ascii=False, indent=2),
}


def _plan_latest(plan_id: str) -> tuple[dict | None, str | None]:
    main = _admin()
    try:
        rows = pricing_service.list_billing_plans(
            main.ADMIN_DB, main.REGISTRY_DB, id_filter=plan_id, limit=1
        )
    except pricing_service.PricingNotReady as exc:
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001
        return None, "管理库读不了（%s）" % type(exc).__name__
    return (rows[0] if rows else None), None


def prefill_billing_plan_publish(args: dict) -> tuple[dict | None, str | None]:
    plan_id = str(args.get("id") or "").strip()
    values: dict = {
        "id": plan_id,
        "provider_id": str(args.get("provider_id") or "").strip(),
        "product_line": str(args.get("product_line") or "").strip(),
        "name": str(args.get("name") or "").strip(),
        "tier": str(args.get("tier") or "").strip(),
        "currency": str(args.get("currency") or "USD").strip().upper() or "USD",
        "effective_from": str(args.get("effective_from") or "").strip(),
        "effective_to": str(args.get("effective_to") or "").strip(),
        "note": str(args.get("note") or "").strip(),
    }
    for key, default_text in _PLAN_DEFAULTS.items():
        values[key] = _fee_json_text(args.get(key), default_text)
    proposal_id = str(args.get("proposal_id") or "").strip()
    if proposal_id:
        values["proposal_id"] = proposal_id
    if plan_id:
        row, err = _plan_latest(plan_id)
        if err:
            return None, err
        if row:
            values.update(
                {
                    "provider_id": str(row.get("provider_id") or ""),
                    "product_line": str(row.get("product_line") or ""),
                    "name": str(row.get("name") or ""),
                    "tier": str(row.get("tier") or ""),
                    "currency": str(row.get("currency") or "USD"),
                    "note": str(row.get("note") or ""),
                }
            )
            for key, default_text in _PLAN_DEFAULTS.items():
                values[key] = _fee_json_text(row.get(key), default_text)
    return values, None

def prefill_model_alias_upsert(args: dict) -> tuple[dict | None, str | None]:
    alias = _explicit_text(args, "alias")
    values: dict = {
        "alias": alias,
        "actual_model": _explicit_text(args, "actual_model"),
        "price_model": _explicit_text(args, "price_model"),
        "enabled": True,
        "note": _explicit_text(args, "note"),
    }
    if alias:
        main = _admin()
        try:
            rows = pricing_service.list_model_aliases(main.ADMIN_DB, alias_filter=alias, limit=1)
        except pricing_service.PricingNotReady as exc:
            return None, str(exc)
        except Exception as exc:  # noqa: BLE001
            return None, "管理库读不了（%s）" % type(exc).__name__
        if rows:
            row = rows[0]
            values["actual_model"] = values["actual_model"] or str(row.get("actual_model") or "")
            values["price_model"] = values["price_model"] or str(row.get("price_model") or "")
            values["note"] = values["note"] or str(row.get("note") or "")
            if args.get("enabled") is None:
                values["enabled"] = bool(row.get("enabled"))
    if args.get("enabled") is not None:
        raw = args.get("enabled")
        values["enabled"] = raw if isinstance(raw, bool) else str(raw).strip().lower() not in ("0", "false", "no", "")
    return values, None


def prefill_endpoint_price_binding_upsert(args: dict) -> tuple[dict | None, str | None]:
    endpoint_id = _explicit_text(args, "endpoint_id")
    values: dict = {
        "endpoint_id": endpoint_id,
        "price_id": _explicit_text(args, "price_id"),
        "note": _explicit_text(args, "note"),
    }
    if endpoint_id:
        main = _admin()
        try:
            rows = pricing_service.list_endpoint_bindings(
                main.ADMIN_DB, main.REGISTRY_DB, endpoint_filter=endpoint_id, limit=1
            )
        except pricing_service.PricingNotReady as exc:
            return None, str(exc)
        except Exception as exc:  # noqa: BLE001
            return None, "管理库读不了（%s）" % type(exc).__name__
        if rows:
            row = rows[0]
            values["price_id"] = values["price_id"] or str(row.get("price_id") or "")
            values["note"] = values["note"] or str(row.get("note") or "")
    return values, None


def prefill_endpoint_price_binding_remove(args: dict) -> tuple[dict | None, str | None]:
    endpoint_id = _explicit_text(args, "endpoint_id")
    if not endpoint_id:
        return None, "要给接入点编号"
    main = _admin()
    try:
        rows = pricing_service.list_endpoint_bindings(
            main.ADMIN_DB, main.REGISTRY_DB, endpoint_filter=endpoint_id, limit=1
        )
    except pricing_service.PricingNotReady as exc:
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001
        return None, "管理库读不了（%s）" % type(exc).__name__
    if not rows:
        return None, "没有这个接入点价格绑定：" + endpoint_id
    return {"endpoint_id": endpoint_id}, None

