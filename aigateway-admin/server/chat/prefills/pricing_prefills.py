"""定价域写操作预填（价格表 / 模型别名 / 接入点绑价）。"""

from __future__ import annotations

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
            return None, "官方计价草案 " + draft_id + " 没有基础价，请手动填写"
        values = _price_values_from_draft(draft_price, args)
        proposal_id = _draft_proposal_id(draft)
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

