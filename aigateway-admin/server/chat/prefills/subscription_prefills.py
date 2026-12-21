"""订阅/成本/跟踪提案域写操作预填（从 chat_write 迁出）。"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from server.pricing import service as pricing_service
from server.subscriptions import cost as subscription_cost_service
from server.subscriptions import service as subscription_service

from server.core.catalog_schema import ID_RE
from server.chat.forms.common import (
    _SUBSCRIPTION_SCOPE_KINDS,
    _template_catalog,
)
from server.chat.prefills.common import _admin


_SUBSCRIPTION_ID_RE = ID_RE


_DECIMAL_RE = re.compile(r"^-?\d+(\.\d{1,6})?$")


def _valid_date(text: str) -> bool:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return False
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        return False
    return True


def _decimal_to_micros(text: str, *, allow_negative: bool = False) -> int | None:
    """把「元 / 美元」文本换算成整数 micros；格式或范围不对返回 None。"""
    value = str(text or "").strip()
    if not _DECIMAL_RE.fullmatch(value):
        return None
    negative = value.startswith("-")
    if negative and not allow_negative:
        return None
    body = value[1:] if negative else value
    whole, _, frac = body.partition(".")
    frac = (frac + "000000")[:6]
    try:
        micros = int(whole) * 1_000_000 + int(frac or "0")
    except ValueError:
        return None
    return -micros if negative else micros


def _micros_to_decimal(micros: int) -> str:
    sign = "-" if micros < 0 else ""
    whole, frac = divmod(abs(int(micros)), 1_000_000)
    if frac == 0:
        return sign + str(whole)
    return sign + str(whole) + "." + ("%06d" % frac).rstrip("0")


def _subscription_row(holding_id: str) -> tuple[dict | None, str | None]:
    main = _admin()
    try:
        row = subscription_service.get_subscription(main.ADMIN_DB, main.REGISTRY_DB, holding_id)
    except subscription_service.SubscriptionError as exc:
        return None, exc.detail
    except Exception as exc:  # noqa: BLE001
        return None, "订阅读不了（%s）" % type(exc).__name__
    if row is None:
        return None, "找不到订阅：" + holding_id
    return row, None


def _existing_holding_ids() -> set[str]:
    main = _admin()
    try:
        rows = pricing_service.list_billing_plan_holdings(main.ADMIN_DB, main.REGISTRY_DB, limit=500)
    except Exception:  # noqa: BLE001
        return set()
    return {str(row.get("id")) for row in rows if isinstance(row, dict)}


def _generate_subscription_id(plan_id: str, term: str, date_text: str) -> str:
    existing = _existing_holding_ids()
    base = ("sub-" + plan_id + "-" + term + "-" + date_text.replace("-", ""))[:60]
    candidate = base
    suffix = 2
    while candidate in existing:
        candidate = (base + "-" + str(suffix))[:64]
        suffix += 1
    return candidate


def _current_period() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def prefill_subscription_create(args: dict) -> tuple[dict | None, str | None]:
    templates, err = _template_catalog()
    if err:
        return None, err
    by_id = {item["template_id"]: item for item in templates}
    wanted = str(args.get("template_id") or "").strip()
    if wanted:
        template = by_id.get(wanted)
        if template is None:
            return None, "没有这个订阅模板：" + wanted
    else:
        pool = list(templates)
        preset = str(args.get("preset_id") or args.get("provider_id") or "").strip()
        if preset:
            pool = [item for item in pool if item.get("preset_id") == preset]
        product_line = str(args.get("product_line") or "").strip()
        if product_line:
            pool = [item for item in pool if item.get("product_line") == product_line]
        plan_id = str(args.get("plan_id") or "").strip()
        if plan_id:
            pool = [item for item in pool if item.get("plan_id") == plan_id]
        tier = str(args.get("tier") or "").strip()
        if tier:
            pool = [item for item in pool if str(item.get("tier") or "").lower() == tier.lower()]
        model = str(args.get("model") or "").strip()
        if model:
            pool = [item for item in pool if model in (item.get("models") or [])]
        if not pool:
            return None, "没有匹配的订阅模板"
        template = pool[0]
    allowed_terms = [item["term"] for item in template.get("terms") or []]
    term = str(args.get("term") or "").strip()
    if term and term not in allowed_terms:
        return None, "该订阅模板不支持这个周期：" + term + "（可选：" + " / ".join(allowed_terms) + "）"
    if not term:
        term = "month" if "month" in allowed_terms else (allowed_terms[0] if allowed_terms else "month")
    date_text = str(args.get("date") or "").strip()
    if date_text:
        if not _valid_date(date_text):
            return None, "订阅起始日期格式应为 YYYY-MM-DD"
    else:
        date_text = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    subscription_id = str(args.get("subscription_id") or args.get("id") or "").strip()
    if subscription_id:
        if not _SUBSCRIPTION_ID_RE.fullmatch(subscription_id):
            return None, "订阅编号只允许小写字母、数字、- 和 _（1–64）"
    else:
        subscription_id = _generate_subscription_id(str(template["plan_id"]), term, date_text)
    account_ref = str(args.get("account_ref") or "").strip()
    if len(account_ref) > 128 or any(ord(ch) < 32 or ord(ch) == 127 for ch in account_ref):
        return None, "服务商账号标识最长 128 字且不能有控制字符"
    note = str(args.get("note") or "").strip()
    if len(note) > 256:
        return None, "备注最长 256 字"
    return {
        "template_id": str(template["template_id"]),
        "term": term,
        "subscription_id": subscription_id,
        "date": date_text,
        "account_ref": account_ref,
        "note": note,
    }, None


def prefill_subscription_binding_upsert(args: dict) -> tuple[dict | None, str | None]:
    holding_id = str(args.get("holding_id") or args.get("subscription_id") or "").strip()
    scope_kind = str(args.get("scope_kind") or "").strip() or "provider_id"
    scope_value = str(args.get("scope_value") or "").strip()
    if scope_kind not in _SUBSCRIPTION_SCOPE_KINDS:
        return None, "绑定范围类型只能是 " + " / ".join(_SUBSCRIPTION_SCOPE_KINDS)
    if holding_id:
        _row, err = _subscription_row(holding_id)
        if err:
            return None, err
    return {"holding_id": holding_id, "scope_kind": scope_kind, "scope_value": scope_value}, None


def prefill_subscription_binding_remove(args: dict) -> tuple[dict | None, str | None]:
    holding_id = str(args.get("holding_id") or args.get("subscription_id") or "").strip()
    scope_kind = str(args.get("scope_kind") or "").strip() or "provider_id"
    scope_value = str(args.get("scope_value") or "").strip()
    if scope_kind not in _SUBSCRIPTION_SCOPE_KINDS:
        return None, "绑定范围类型只能是 " + " / ".join(_SUBSCRIPTION_SCOPE_KINDS)
    if holding_id:
        row, err = _subscription_row(holding_id)
        if err:
            return None, err
        if scope_value:
            bindings = row.get("bindings") if isinstance(row, dict) else []
            match = any(
                isinstance(item, dict) and item.get("scope_kind") == scope_kind and item.get("scope_value") == scope_value
                for item in (bindings or [])
            )
            if not match:
                return None, "该订阅没有这条绑定：" + holding_id + " / " + scope_kind + " / " + scope_value
    return {"holding_id": holding_id, "scope_kind": scope_kind, "scope_value": scope_value}, None


def prefill_subscription_cost_record(args: dict) -> tuple[dict | None, str | None]:
    period = str(args.get("period") or "").strip() or _current_period()
    if not subscription_cost_service.valid_period(period):
        return None, "账期格式应为 YYYY-MM"
    holding_id = str(args.get("holding_id") or args.get("subscription_id") or "").strip()
    amount_text = str(args.get("amount") or "").strip()
    if not amount_text and args.get("amount_micros") is not None:
        try:
            amount_text = _micros_to_decimal(int(args.get("amount_micros")))
        except (TypeError, ValueError):
            return None, "金额必须是数字"
    if holding_id:
        _row, err = _subscription_row(holding_id)
        if err:
            return None, err
        if not amount_text:
            main = _admin()
            try:
                bills = subscription_service.list_bills(main.ADMIN_DB, main.REGISTRY_DB, period).get("bills") or []
            except Exception:  # noqa: BLE001
                bills = []
            current = next((item for item in bills if isinstance(item, dict) and item.get("holding_id") == holding_id), None)
            if current is not None:
                amount_text = _micros_to_decimal(int(current.get("amount_micros") or 0))
    if amount_text:
        micros = _decimal_to_micros(amount_text)
        if micros is None:
            return None, "本期实际金额要是非负数字（最多 6 位小数）"
        if micros > 10 ** 12:
            return None, "本期实际金额超出上限（原币 1000000）"
    invoice_ref = str(args.get("invoice_ref") or "").strip()
    if len(invoice_ref) > 128:
        return None, "对账凭证号最长 128 字"
    note = str(args.get("note") or "").strip()
    if len(note) > 256:
        return None, "备注最长 256 字"
    return {
        "period": period,
        "holding_id": holding_id,
        "amount": amount_text,
        "invoice_ref": invoice_ref,
        "note": note,
    }, None


def prefill_cost_adjustment_create(args: dict) -> tuple[dict | None, str | None]:
    period = str(args.get("period") or "").strip() or _current_period()
    if not subscription_cost_service.valid_period(period):
        return None, "账期格式应为 YYYY-MM"
    target: dict = {}
    raw_target = args.get("target_json")
    if isinstance(raw_target, dict):
        target = raw_target
    elif isinstance(raw_target, str) and raw_target.strip():
        try:
            parsed = json.loads(raw_target)
        except ValueError:
            return None, "目标范围（target_json）不是合法 JSON"
        if isinstance(parsed, dict):
            target = parsed
    values = {
        "period": period,
        "org_id": str(args.get("org_id") or target.get("org_id") or "").strip(),
        "project_id": str(args.get("project_id") or target.get("project_id") or "").strip(),
        "model": str(args.get("model") or target.get("model") or "").strip(),
        "virtual_key_id": str(args.get("virtual_key_id") or target.get("virtual_key_id") or "").strip(),
        "amount": "",
        "currency": str(args.get("currency") or "CNY").strip().upper() or "CNY",
        "reason": str(args.get("reason") or "").strip(),
    }
    if values["currency"] not in ("USD", "CNY"):
        return None, "币种只能是 USD / CNY"
    amount_text = str(args.get("amount") or "").strip()
    if not amount_text and args.get("amount_micros") is not None:
        try:
            amount_text = _micros_to_decimal(int(args.get("amount_micros")))
        except (TypeError, ValueError):
            return None, "调整金额必须是数字"
    if amount_text:
        micros = _decimal_to_micros(amount_text, allow_negative=True)
        if micros is None or micros == 0:
            return None, "调整金额要是非零数字（可负数，最多 6 位小数）"
        if abs(micros) > 10 ** 12:
            return None, "调整金额绝对值不能超过 1000000"
        values["amount"] = amount_text
    if len(values["reason"]) > 256:
        return None, "理由最长 256 字"
    return values, None


def prefill_cost_period_lock(args: dict) -> tuple[dict | None, str | None]:
    period = str(args.get("period") or "").strip() or _current_period()
    if not subscription_cost_service.valid_period(period):
        return None, "账期格式应为 YYYY-MM"
    main = _admin()
    try:
        rows = subscription_service.list_periods(main.ADMIN_DB, main.REGISTRY_DB)
    except Exception:  # noqa: BLE001
        rows = []
    for row in rows:
        if isinstance(row, dict) and row.get("period") == period and row.get("status") == "locked":
            return None, "账期已锁定：" + period
    return {"period": period}, None



def prefill_cost_recompute_run(args: dict) -> tuple[dict | None, str | None]:
    period = str(args.get("period") or "").strip() or _current_period()
    if not subscription_cost_service.valid_period(period):
        return None, "账期格式应为 YYYY-MM"
    main = _admin()
    try:
        rows = subscription_service.list_periods(main.ADMIN_DB, main.REGISTRY_DB)
    except Exception:  # noqa: BLE001
        rows = []
    for row in rows:
        if isinstance(row, dict) and row.get("period") == period and row.get("status") == "locked":
            return None, "账期已锁定，只能开调整单：" + period
    values = {"period": period}
    note = str(args.get("note") or "").strip()
    if note:
        values["note"] = note
    return values, None


def prefill_settlement_generate(args: dict) -> tuple[dict | None, str | None]:
    period = str(args.get("period") or "").strip() or _current_period()
    if not subscription_cost_service.valid_period(period):
        return None, "账期格式应为 YYYY-MM"
    org_id = str(args.get("org_id") or "").strip()
    if not org_id:
        return None, "要给组织编号"
    main = _admin()
    try:
        rows = subscription_service.list_periods(main.ADMIN_DB, main.REGISTRY_DB)
    except Exception:  # noqa: BLE001
        rows = []
    status = None
    for row in rows:
        if isinstance(row, dict) and row.get("period") == period:
            status = row.get("status")
            break
    if status != "locked":
        return None, "账期尚未锁定，请先锁定账期再生成结算单：" + period
    values = {"period": period, "org_id": org_id}
    note = str(args.get("note") or "").strip()
    if note:
        values["note"] = note
    return values, None

def _tracking_proposal_row(proposal_id: str) -> tuple[dict | None, str | None]:
    main = _admin()
    from server.tracking import store as tracking_store

    try:
        detail = tracking_store.get_proposal(main.ADMIN_DB, proposal_id)
    except tracking_store.TrackingNotReady as exc:
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001
        return None, "跟踪数据读不了（%s）" % type(exc).__name__
    if detail is None:
        return None, "找不到跟踪提案：" + proposal_id
    return detail["proposal"], None


def prefill_tracking_proposal_decision(args: dict) -> tuple[dict | None, str | None]:
    proposal_id = str(args.get("proposal_id") or "").strip()
    values = {
        "proposal_id": proposal_id,
        "title": "",
        "status": "",
        "reason": str(args.get("reason") or "").strip(),
    }
    if not proposal_id:
        return values, None
    row, err = _tracking_proposal_row(proposal_id)
    if err:
        return None, err
    values["title"] = str(row.get("title") or "")
    values["status"] = str(row.get("status") or "")
    if values["status"] != "pending":
        return None, "提案当前状态为 " + values["status"] + "，只有待处理提案可以忽略或驳回。"
    return values, None
