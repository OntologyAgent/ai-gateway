"""订阅套餐与套餐持有实例读取层（V1.2 WP4；从 pricing.py 迁出）。"""

from __future__ import annotations

from server.pricing.common import _provider_exists
from server.pricing.common import _valid_id
from server.pricing import credit_packs as credit_packs_service
from server.core.catalog_schema import PRICE_CURRENCIES
from server.pricing.common import BILLING_HOLDING_OPS
from server.pricing.common import BILLING_PLAN_OPS
from server.pricing.common import MAX_PACK_JSON_BYTES
from server.pricing.common import PriceDocumentError
from server.pricing.common import _has_control
from server.pricing.common import _is_int
from server.pricing.common import _normalize_currency
from server.pricing.common import _note_error
from server.pricing.common import _valid_id
from server.pricing.common import normalize_price_time
from server.pricing import billing_plans as billing_plans_service
from server.core.db import connect_admin as _connect_admin
from server.core.db import table_columns as _table_columns
from server.pricing.common import PricingNotReady
from server.pricing.common import _provider_names
from server.core.timeutil import utc_now_iso
from server.core.timeutil import version_state
from typing import Any
import json
import sqlite3
import time


PLAN_COLUMNS = (
    "id", "version", "provider_id", "product_line", "name", "tier", "currency",
    "effective_from", "effective_to", "price_json", "quotas_json", "credit_charge_json",
    "rate_limits_json", "overage_json", "eligibility_json", "note", "created_at", "change_id",
)


PLAN_JSON_FIELDS = (
    "price_json", "quotas_json", "credit_charge_json", "rate_limits_json",
    "overage_json", "eligibility_json",
)


HOLDING_COLUMNS = (
    "id", "provider_id", "plan_id", "plan_version", "provider_account_ref", "starts_at",
    "ends_at", "paid_amount_micros", "currency", "auto_renew", "status", "note",
    "created_at", "updated_at",
)


def _plan_row_view(
    draft: dict[str, Any],
    next_version: int,
    change_id: str,
    now_iso: str,
    decision: dict[str, Any] | None,
) -> dict[str, Any]:
    view: dict[str, Any] = {
        "id": draft["id"],
        "version": next_version,
        "provider_id": draft["provider_id"],
        "product_line": draft["product_line"],
        "name": draft["name"],
        "tier": draft["tier"],
        "currency": draft["currency"],
        "effective_from": draft["effective_from"],
        "effective_to": draft["effective_to"],
        "note": draft["note"],
        "created_at": now_iso,
        "change_id": change_id,
    }
    for key in PLAN_JSON_FIELDS:
        view[key] = draft[key]
    if decision and decision.get("close_previous_version") is not None:
        view["closed_previous_version"] = decision["close_previous_version"]
        view["closed_previous_effective_to"] = draft["effective_from"]
    return view


def _load_plan_versions(conn: sqlite3.Connection, plan_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, version, provider_id, product_line, name, tier, currency, effective_from,"
        " effective_to, price_json, quotas_json, credit_charge_json, rate_limits_json,"
        " overage_json, eligibility_json, note, created_at, change_id"
        " FROM billing_plans WHERE id = ? ORDER BY version DESC",
        (plan_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def _load_plan_version(conn: sqlite3.Connection, plan_id: str, plan_version: int) -> dict[str, Any] | None:
    for row in _load_plan_versions(conn, plan_id):
        if int(row["version"]) == int(plan_version):
            return row
    return None


def _holding_row_view(
    draft: dict[str, Any],
    plan_row: dict[str, Any],
    existing: dict[str, Any] | None,
    now_iso: str,
) -> dict[str, Any]:
    return {
        "id": draft["id"],
        "provider_id": draft["provider_id"],
        "plan_id": draft["plan_id"],
        "plan_version": draft["plan_version"],
        "provider_account_ref": draft["provider_account_ref"] or "",
        "starts_at": draft["starts_at"],
        "ends_at": draft["ends_at"],
        "paid_amount_micros": draft["paid_amount_micros"],
        "currency": plan_row["currency"],
        "auto_renew": draft["auto_renew"],
        "status": draft["status"],
        "note": draft["note"],
        "plan_name": plan_row["name"],
        "plan_tier": plan_row["tier"],
        "product_line": plan_row["product_line"],
        "created_at": existing["created_at"] if existing else now_iso,
        "updated_at": now_iso,
    }


def _load_holding(conn: sqlite3.Connection, holding_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, provider_id, plan_id, plan_version, provider_account_ref, starts_at, ends_at,"
        " paid_amount_micros, currency, auto_renew, status, note, created_at, updated_at"
        " FROM billing_plan_holdings WHERE id = ?",
        (holding_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def _admin_plan_ready(conn: sqlite3.Connection) -> bool:
    return set(PLAN_COLUMNS).issubset(_table_columns(conn, "billing_plans"))


def _admin_holding_ready(conn: sqlite3.Connection) -> bool:
    return set(HOLDING_COLUMNS).issubset(_table_columns(conn, "billing_plan_holdings"))


def _require_plans_ready(admin_db: str | None) -> sqlite3.Connection:
    conn = _connect_admin(admin_db, readonly=True)
    if conn is None:
        raise PricingNotReady("管理库没有配置或文件不存在，无法读取订阅套餐目录。")
    try:
        if not _admin_plan_ready(conn):
            raise PricingNotReady(
                "管理库还没有订阅套餐表（billing_plans），请确认管理库已升级到 v5。"
            )
    except Exception:
        conn.close()
        raise
    return conn


def _decode_plan_row(row: dict[str, Any]) -> dict[str, Any]:
    for key in PLAN_JSON_FIELDS:
        raw = row.get(key)
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError as exc:
            raise PricingNotReady(
                f"管理库里的套餐配置 JSON 不合法：{row.get('id')} v{row.get('version')}（{key}）"
            ) from exc
        if not isinstance(parsed, dict):
            raise PricingNotReady(
                f"管理库里的套餐配置 JSON 不是对象：{row.get('id')} v{row.get('version')}（{key}）"
            )
        row[key] = parsed
    return row


def _decorate_plan_rows(
    rows: list[dict[str, Any]], registry_db: str | None, now: float | None
) -> list[dict[str, Any]]:
    sample = time.time() if now is None else float(now)
    names = _provider_names(registry_db)
    decorated: list[dict[str, Any]] = []
    for row in rows:
        item = _decode_plan_row(row)
        item["provider_name"] = names.get(str(item.get("provider_id") or ""))
        item["state"] = version_state(sample, item.get("effective_from"), item.get("effective_to"))
        decorated.append(item)
    return decorated


def list_billing_plans(
    admin_db: str | None,
    registry_db: str | None,
    *,
    id_filter: str | None = None,
    provider_id_filter: str | None = None,
    product_line_filter: str | None = None,
    limit: int | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    conn = _require_plans_ready(admin_db)
    try:
        sql = (
            "SELECT id, version, provider_id, product_line, name, tier, currency,"
            " effective_from, effective_to, price_json, quotas_json, credit_charge_json,"
            " rate_limits_json, overage_json, eligibility_json, note, created_at, change_id"
            " FROM billing_plans"
        )
        clauses: list[str] = []
        params: list[Any] = []
        if id_filter:
            clauses.append("id = ?")
            params.append(id_filter)
        if provider_id_filter is not None:
            clauses.append("provider_id = ?")
            params.append(provider_id_filter)
        if product_line_filter:
            clauses.append("product_line = ?")
            params.append(product_line_filter)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id, version DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = [dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]
    finally:
        conn.close()
    return _decorate_plan_rows(rows, registry_db, now)


def get_billing_plan(
    admin_db: str | None,
    registry_db: str | None,
    plan_id: str,
    *,
    version: int | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    conn = _require_plans_ready(admin_db)
    try:
        rows = _load_plan_versions(conn, plan_id)
    finally:
        conn.close()
    if not rows:
        return None
    sample = time.time() if now is None else float(now)
    if version is not None:
        chosen = next((row for row in rows if int(row["version"]) == version), None)
        if chosen is None:
            return None
    else:
        active = next(
            (row for row in rows if version_state(sample, row.get("effective_from"), row.get("effective_to")) == "active"),
            None,
        )
        chosen = active or rows[0]
    decorated = _decorate_plan_rows([chosen], registry_db, sample)
    return decorated[0]


def list_billing_plan_versions(
    admin_db: str | None,
    registry_db: str | None,
    plan_id: str,
    *,
    now: float | None = None,
) -> list[dict[str, Any]]:
    conn = _require_plans_ready(admin_db)
    try:
        rows = _load_plan_versions(conn, plan_id)
    finally:
        conn.close()
    if not rows:
        return []
    return _decorate_plan_rows(rows, registry_db, now)


def _require_holdings_ready(admin_db: str | None) -> sqlite3.Connection:
    conn = _connect_admin(admin_db, readonly=True)
    if conn is None:
        raise PricingNotReady("管理库没有配置或文件不存在，无法读取套餐持有。")
    try:
        if not _admin_holding_ready(conn):
            raise PricingNotReady(
                "管理库还没有套餐持有表（billing_plan_holdings），请确认管理库已升级到 v5。"
            )
    except Exception:
        conn.close()
        raise
    return conn


def _decorate_holding_rows(
    conn: sqlite3.Connection,
    rows: list[dict[str, Any]],
    now: float | None,
) -> list[dict[str, Any]]:
    sample = time.time() if now is None else float(now)
    at = utc_now_iso(sample)
    plans: dict[tuple[str, int], dict[str, Any]] = {}
    if _admin_plan_ready(conn):
        for row in conn.execute(
            "SELECT id, version, product_line, name, tier FROM billing_plans"
        ).fetchall():
            plans[(str(row["id"]), int(row["version"]))] = dict(row)
    decorated: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        plan = plans.get((str(item.get("plan_id")), int(item.get("plan_version") or 0)))
        item["plan_name"] = plan["name"] if plan else None
        item["plan_tier"] = plan["tier"] if plan else None
        item["product_line"] = plan["product_line"] if plan else None
        item["effective_state"] = billing_plans_service.holding_effective_state(item, at)
        decorated.append(item)
    return decorated


def list_billing_plan_holdings(
    admin_db: str | None,
    registry_db: str | None,
    *,
    provider_id_filter: str | None = None,
    plan_id_filter: str | None = None,
    state_filter: str | None = None,
    limit: int | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    conn = _require_holdings_ready(admin_db)
    try:
        sql = (
            "SELECT id, provider_id, plan_id, plan_version, provider_account_ref, starts_at,"
            " ends_at, paid_amount_micros, currency, auto_renew, status, note, created_at, updated_at"
            " FROM billing_plan_holdings"
        )
        clauses: list[str] = []
        params: list[Any] = []
        if provider_id_filter is not None:
            clauses.append("provider_id = ?")
            params.append(provider_id_filter)
        if plan_id_filter:
            clauses.append("plan_id = ?")
            params.append(plan_id_filter)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id ASC"
        rows = [dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]
        decorated = _decorate_holding_rows(conn, rows, now)
    finally:
        conn.close()
    if state_filter:
        decorated = [item for item in decorated if item["effective_state"] == state_filter]
    if limit is not None:
        decorated = decorated[:limit]
    return decorated


def get_billing_plan_holding(
    admin_db: str | None,
    registry_db: str | None,
    holding_id: str,
    *,
    now: float | None = None,
) -> dict[str, Any] | None:
    conn = _require_holdings_ready(admin_db)
    try:
        row = _load_holding(conn, holding_id)
        if row is None:
            return None
        return _decorate_holding_rows(conn, [row], now)[0]
    finally:
        conn.close()


def _shape_billing_plan_op(op: Any) -> dict[str, Any]:
    """把一条 billing_plan.publish 形状收拢成草稿；缺字段、类型不对或未知字段按文档拒绝。"""
    if not isinstance(op, dict):
        raise PriceDocumentError("变更操作必须是对象")
    name = op.get("op")
    if name not in BILLING_PLAN_OPS:
        raise PriceDocumentError(f"未知操作：{name}")
    allowed = {
        "op", "id", "provider_id", "product_line", "name", "tier", "currency",
        "effective_from", "effective_to", "price_json", "quotas_json",
        "credit_charge_json", "rate_limits_json", "overage_json",
        "eligibility_json", "note",
    }
    unknown = sorted(set(op.keys()) - allowed)
    if unknown:
        raise PriceDocumentError("操作 billing_plan.publish 有未知字段：" + "、".join(str(key) for key in unknown))
    for key in ("id", "product_line", "name", "effective_from"):
        if not isinstance(op.get(key), str):
            raise PriceDocumentError(f"操作 billing_plan.publish 缺少字符串字段：{key}")
    for key in ("provider_id", "tier", "currency", "effective_to", "note"):
        value = op.get(key)
        if value is not None and not isinstance(value, str):
            raise PriceDocumentError(f"操作 billing_plan.publish 的字段 {key} 必须是字符串或空")
    draft: dict[str, Any] = {}
    for key in PLAN_JSON_FIELDS:
        raw = op.get(key)
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise PriceDocumentError(f"操作 billing_plan.publish 的字段 {key} 必须是 JSON 对象")
        try:
            text = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise PriceDocumentError(f"操作 billing_plan.publish 的字段 {key} 必须是合法 JSON") from exc
        draft[key] = raw
        draft[key + "_text"] = text
    raw_provider = op.get("provider_id") or ""
    raw_currency = op.get("currency") or ""
    raw_tier = op.get("tier")
    trimmed_tier = raw_tier.strip() if isinstance(raw_tier, str) and raw_tier.strip() else None
    raw_note = op.get("note")
    trimmed_note = raw_note.strip() if isinstance(raw_note, str) else None
    if trimmed_note == "":
        trimmed_note = None
    raw_to = op.get("effective_to")
    raw_to = raw_to.strip() if isinstance(raw_to, str) else None
    if raw_to == "":
        raw_to = None
    draft.update({
        "id": op["id"].strip(),
        "provider_id": raw_provider.strip(),
        "product_line": op["product_line"].strip(),
        "name": op["name"].strip(),
        "tier": trimmed_tier,
        "currency": _normalize_currency(raw_currency),
        "raw_currency": raw_currency,
        "effective_from": normalize_price_time(op["effective_from"]),
        "raw_effective_from": op["effective_from"],
        "effective_to": normalize_price_time(raw_to) if raw_to is not None else None,
        "raw_effective_to": raw_to,
        "note": trimmed_note,
        "raw_note": raw_note,
    })
    return draft


def validate_billing_plan_draft(draft: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not _valid_id(draft["id"]):
        errors.append(f"套餐编号非法（只允许小写字母、数字、- _，1 到 64 字节）：{draft['id']}")
    provider = draft["provider_id"]
    if provider and not _valid_id(provider):
        errors.append(f"服务商编号非法（留空表示通用，否则只允许小写字母、数字、- _）：{provider}")
    if not _valid_id(draft["product_line"]):
        errors.append(f"产品线(product_line)非法（只允许小写字母、数字、- _，1 到 64 字节）：{draft['product_line']}")
    name_text = draft["name"]
    if not name_text:
        errors.append("套餐名称不能为空")
    else:
        if len(name_text) > billing_plans_service.MAX_NAME_CHARS:
            errors.append(f"套餐名称最长 {billing_plans_service.MAX_NAME_CHARS} 字：{len(name_text)}")
        if _has_control(name_text):
            errors.append("套餐名称里不能有控制字符")
    tier = draft["tier"]
    if tier is not None:
        if len(tier) > billing_plans_service.MAX_TEXT_CHARS:
            errors.append(f"档位(tier)最长 {billing_plans_service.MAX_TEXT_CHARS} 字：{len(tier)}")
        if _has_control(tier):
            errors.append("档位(tier) 不能有控制字符")
    currency = draft["currency"]
    if currency not in PRICE_CURRENCIES:
        errors.append(f"币种不支持：{draft['raw_currency']}（只能是 {' / '.join(PRICE_CURRENCIES)}）")
    validators = (
        ("price_json", billing_plans_service.validate_price),
        ("quotas_json", billing_plans_service.validate_quotas),
        ("credit_charge_json", billing_plans_service.validate_credit_charge),
        ("rate_limits_json", billing_plans_service.validate_rate_limits),
        ("overage_json", billing_plans_service.validate_overage),
        ("eligibility_json", billing_plans_service.validate_eligibility),
    )
    for key, validator in validators:
        if len(draft[key + "_text"].encode("utf-8")) > MAX_PACK_JSON_BYTES:
            errors.append(f"{key} 超过上限 {MAX_PACK_JSON_BYTES} 字节")
            continue
        for item in validator(draft[key]):
            errors.append(f"{key}：" + item)
    if draft["effective_from"] is None:
        errors.append(
            f"生效起时间不合法：{draft['raw_effective_from']}（只接受带时区的秒级 RFC 3339，"
            "如 2026-12-01T00:00:00+08:00，且不早于 1970-01-01T00:00:00Z）"
        )
    if draft["raw_effective_to"] is not None:
        if draft["effective_to"] is None:
            errors.append(
                f"生效止时间不合法：{draft['raw_effective_to']}（只接受带时区的秒级 RFC 3339，"
                "且不早于 1970-01-01T00:00:00Z）"
            )
        elif draft["effective_from"] is not None and draft["effective_to"] <= draft["effective_from"]:
            errors.append(
                f"生效止必须晚于生效起：{draft['effective_to']} 不晚于 {draft['effective_from']}"
            )
    note_error = _note_error(draft["raw_note"])
    if note_error:
        errors.append(note_error)
    return errors


def billing_plan_publish_errors(
    draft: dict[str, Any], versions: list[dict[str, Any]]
) -> tuple[list[str], dict[str, Any] | None]:
    if not versions:
        return [], {"next_version": 1, "close_previous_version": None}
    latest = versions[0]
    errors: list[str] = []
    for key, label in (
        ("provider_id", "服务商"),
        ("product_line", "产品线"),
        ("currency", "币种"),
    ):
        if latest[key] != draft[key]:
            left = (latest[key] or "通用") if key == "provider_id" else latest[key]
            right = (draft[key] or "通用") if key == "provider_id" else draft[key]
            errors.append(
                f"套餐条目 {draft['id']} 的{label}建好后不可修改（版本 {latest['version']} 是 "
                f"{left}，不能改成 {right}）"
            )
    if errors:
        return errors, None
    new_from = normalize_price_time(draft["effective_from"])
    latest_from = normalize_price_time(latest["effective_from"])
    if new_from is None:
        return [f"生效起时间不合法：{draft['effective_from']}"], None
    if latest_from is None:
        return [f"库里版本 {latest['version']} 的生效起时间读不出来：{latest['effective_from']}"], None
    if new_from <= latest_from:
        return (
            [
                f"生效期不能早于或等于最近版本（版本 {latest['version']} 从 {latest['effective_from']} 起，"
                f"新版本从 {draft['effective_from']} 起）"
            ],
            None,
        )
    if not latest["effective_to"]:
        close_previous: int | None = latest["version"]
    else:
        latest_to = normalize_price_time(latest["effective_to"])
        if latest_to is None:
            return [f"库里版本 {latest['version']} 的生效止时间读不出来：{latest['effective_to']}"], None
        if new_from < latest_to:
            return (
                [
                    f"生效期与版本 {latest['version']} 重叠（该版本到 {latest['effective_to']} 结束，"
                    f"新版本从 {draft['effective_from']} 开始）"
                ],
                None,
            )
        close_previous = None
    return [], {"next_version": latest["version"] + 1, "close_previous_version": close_previous}


def _shape_plan_holding_op(op: Any) -> dict[str, Any]:
    """把一条 billing_plan_holding.upsert 形状收拢成草稿；未知字段与类型错误按文档拒绝。"""
    if not isinstance(op, dict):
        raise PriceDocumentError("变更操作必须是对象")
    name = op.get("op")
    if name not in BILLING_HOLDING_OPS:
        raise PriceDocumentError(f"未知操作：{name}")
    allowed = {
        "op", "id", "provider_id", "plan_id", "plan_version", "provider_account_ref",
        "starts_at", "ends_at", "paid_amount_micros", "auto_renew", "status", "note",
    }
    unknown = sorted(set(op.keys()) - allowed)
    if unknown:
        raise PriceDocumentError("操作 billing_plan_holding.upsert 有未知字段：" + "、".join(str(key) for key in unknown))
    for key in ("id", "provider_id", "plan_id", "starts_at"):
        if not isinstance(op.get(key), str):
            raise PriceDocumentError(f"操作 billing_plan_holding.upsert 缺少字符串字段：{key}")
    plan_version = op.get("plan_version")
    if not _is_int(plan_version):
        raise PriceDocumentError("操作 billing_plan_holding.upsert 的字段 plan_version 必须是整数")
    for key in ("provider_account_ref", "ends_at", "status", "note"):
        value = op.get(key)
        if value is not None and not isinstance(value, str):
            raise PriceDocumentError(f"操作 billing_plan_holding.upsert 的字段 {key} 必须是字符串或空")
    if "paid_amount_micros" in op and op.get("paid_amount_micros") is not None and not _is_int(op.get("paid_amount_micros")):
        raise PriceDocumentError("操作 billing_plan_holding.upsert 的字段 paid_amount_micros 必须是整数")
    if "auto_renew" in op and op.get("auto_renew") is not None and not isinstance(op.get("auto_renew"), bool):
        raise PriceDocumentError("操作 billing_plan_holding.upsert 的字段 auto_renew 必须是布尔值")

    def optional_text(key: str) -> str | None:
        value = op.get(key)
        if value is None:
            return None
        trimmed = value.strip()
        return trimmed or None

    starts_raw = op["starts_at"].strip()
    ends_raw = optional_text("ends_at")
    status = optional_text("status") or "active"
    return {
        "id": op["id"].strip(),
        "provider_id": op["provider_id"].strip(),
        "plan_id": op["plan_id"].strip(),
        "plan_version": plan_version,
        "provider_account_ref": optional_text("provider_account_ref"),
        "starts_at": normalize_price_time(starts_raw),
        "raw_starts_at": starts_raw,
        "ends_at": normalize_price_time(ends_raw) if ends_raw else None,
        "raw_ends_at": ends_raw,
        "paid_amount_micros": op.get("paid_amount_micros") if op.get("paid_amount_micros") is not None else 0,
        "auto_renew": bool(op.get("auto_renew")) if op.get("auto_renew") is not None else False,
        "status": status,
        "note": optional_text("note"),
        "raw_note": op.get("note"),
    }


def validate_plan_holding_draft(draft: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not _valid_id(draft["id"]):
        errors.append(f"持有实例编号非法（只允许小写字母、数字、- _，1 到 64 字节）：{draft['id']}")
    if not draft["provider_id"]:
        errors.append("服务商编号(provider_id)必填")
    elif not _valid_id(draft["provider_id"]):
        errors.append(f"服务商编号非法（只允许小写字母、数字、- _，1 到 64 字节）：{draft['provider_id']}")
    if not _valid_id(draft["plan_id"]):
        errors.append(f"套餐条目编号非法（只允许小写字母、数字、- _，1 到 64 字节）：{draft['plan_id']}")
    if not _is_int(draft["plan_version"]) or draft["plan_version"] < 1:
        errors.append("套餐版本(plan_version) 必须是正整数")
    if draft["raw_starts_at"] and draft["starts_at"] is None:
        errors.append(f"开始时间不合法：{draft['raw_starts_at']}（需带时区的秒级 RFC 3339）")
    elif draft["starts_at"] is None:
        errors.append("开始时间(starts_at)必填")
    if draft["raw_ends_at"] is not None:
        if draft["ends_at"] is None:
            errors.append(f"结束时间不合法：{draft['raw_ends_at']}（需带时区的秒级 RFC 3339）")
        elif draft["starts_at"] and draft["ends_at"] <= draft["starts_at"]:
            errors.append("结束时间必须晚于开始时间")
    paid = draft["paid_amount_micros"]
    if not _is_int(paid) or paid < 0 or paid > credit_packs_service.MAX_AMOUNT_MICROS:
        errors.append(f"支付金额(paid_amount_micros) 必须是 0–{credit_packs_service.MAX_AMOUNT_MICROS} 的整数")
    if draft["status"] not in billing_plans_service.HOLDING_STATUSES:
        errors.append("持有状态(status) 只能是 " + " / ".join(billing_plans_service.HOLDING_STATUSES))
    ref = draft["provider_account_ref"]
    if ref is not None:
        if len(ref) > 128 or _has_control(ref):
            errors.append("服务商账号引用(provider_account_ref) 最长 128 字且不能有控制字符")
    note_error = _note_error(draft["raw_note"])
    if note_error:
        errors.append(note_error)
    return errors


def eval_billing_plan_publish(raw: Any, state: Any) -> None:
    draft = _shape_billing_plan_op(raw)
    target_key = ("billing_plan.publish", draft["id"])
    if target_key in state.seen_targets:
        state.errors.append(f"同一份文档里同一个套餐条目只能发布一次：{draft['id']}")
        state.changes.append({"op": "billing_plan.publish", "id": draft["id"], "before": None, "after": None})
        return
    state.seen_targets.add(target_key)
    shape_errors = validate_billing_plan_draft(draft)
    state.errors.extend(shape_errors)
    provider_errors = []
    if draft["provider_id"] and not _provider_exists(state.registry_db, draft["provider_id"]):
        provider_errors.append(
            f"服务商不存在：{draft['provider_id']}（先建接入方，或留空表示通用兜底）"
        )
    state.errors.extend(provider_errors)
    versions = _load_plan_versions(state.conn, draft["id"])
    db_errors, decision = billing_plan_publish_errors(draft, versions)
    if shape_errors or provider_errors:
        db_errors = []
    state.errors.extend(db_errors)
    next_version = decision["next_version"] if decision else (
        (versions[0]["version"] + 1) if versions else 1
    )
    local_errors = shape_errors + provider_errors + db_errors
    row = _plan_row_view(draft, next_version, state.change_id, state.now_iso, decision) if not local_errors else None
    state.changes.append({
        "op": "billing_plan.publish",
        "id": f"{draft['id']}@v{next_version}",
        "before": None,
        "after": row,
    })
    if not local_errors and decision is not None:
        state.ready.append(("billing_plan.publish", draft, decision))
        if row is not None:
            state.pending_plans[(draft["id"], next_version)] = row



def eval_billing_plan_holding_upsert(raw: Any, state: Any) -> None:
    draft = _shape_plan_holding_op(raw)
    shape_errors = validate_plan_holding_draft(draft)
    state.errors.extend(shape_errors)
    provider_errors = []
    if (
        draft["provider_id"]
        and _valid_id(draft["provider_id"])
        and not _provider_exists(state.registry_db, draft["provider_id"])
    ):
        provider_errors.append(f"服务商不存在：{draft['provider_id']}（先建接入方）")
    state.errors.extend(provider_errors)
    plan_errors = []
    plan_row = None
    if _valid_id(draft["plan_id"]) and _is_int(draft["plan_version"]) and draft["plan_version"] >= 1:
        plan_row = _load_plan_version(state.conn, draft["plan_id"], draft["plan_version"])
        if plan_row is None:
            # 同一份文档里先发布套餐再登记持有是新建订阅的常规写法：
            # 用已校验通过的待发布套餐行（版本号已按库现状 + 同文档发布推导）。
            plan_row = state.pending_plans.get((draft["plan_id"], int(draft["plan_version"])))
        if plan_row is None:
            plan_errors.append(
                f"套餐条目不存在：{draft['plan_id']} v{draft['plan_version']}（先发布套餐）"
            )
        elif plan_row["provider_id"] and plan_row["provider_id"] != draft["provider_id"]:
            plan_errors.append(
                f"套餐条目的服务商（{plan_row['provider_id']}）与持有实例的服务商"
                f"（{draft['provider_id']}）不一致"
            )
    state.errors.extend(plan_errors)
    existing = None
    immutable_errors: list[str] = []
    if not shape_errors:
        existing = _load_holding(state.conn, draft["id"])
        if existing is not None and plan_row is not None:
            for key, label in (
                ("provider_id", "服务商"),
                ("plan_id", "套餐条目"),
                ("plan_version", "套餐版本"),
                ("starts_at", "开始时间"),
            ):
                if str(existing[key]) != str(draft[key]):
                    immutable_errors.append(
                        f"持有实例 {draft['id']} 的{label}建好后不可修改（原为 "
                        f"{existing[key]}，不能改成 {draft[key]}）"
                    )
    state.errors.extend(immutable_errors)
    local_errors = shape_errors + provider_errors + plan_errors + immutable_errors
    row = _holding_row_view(draft, plan_row, existing, state.now_iso) if (not local_errors and plan_row is not None) else None
    state.changes.append({
        "op": "billing_plan_holding.upsert",
        "id": draft["id"],
        "before": existing,
        "after": row,
    })
    if not local_errors and plan_row is not None:
        state.ready.append(("billing_plan_holding.upsert", draft, {"plan_row": plan_row, "existing": existing}))



def apply_billing_plan_publish(conn: Any, draft: dict[str, Any], decision: dict[str, Any], inserted_at: str, change_id: str, doc: dict[str, Any]) -> None:
    if decision.get("close_previous_version") is not None:
        cur = conn.execute(
            "UPDATE billing_plans SET effective_to = ? WHERE id = ? AND version = ? AND effective_to IS NULL",
            (draft["effective_from"], draft["id"], decision["close_previous_version"]),
        )
        if cur.rowcount != 1:
            raise sqlite3.IntegrityError("previous_version_changed")
    conn.execute(
        "INSERT INTO billing_plans (id, version, provider_id, product_line, name, tier,"
        " currency, effective_from, effective_to, price_json, quotas_json,"
        " credit_charge_json, rate_limits_json, overage_json, eligibility_json,"
        " note, created_at, change_id)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            draft["id"], decision["next_version"], draft["provider_id"],
            draft["product_line"], draft["name"], draft["tier"], draft["currency"],
            draft["effective_from"], draft["effective_to"], draft["price_json_text"],
            draft["quotas_json_text"], draft["credit_charge_json_text"],
            draft["rate_limits_json_text"], draft["overage_json_text"],
            draft["eligibility_json_text"], draft["note"], inserted_at, change_id,
        ),
    )



def apply_billing_plan_holding_upsert(conn: Any, draft: dict[str, Any], decision: dict[str, Any], inserted_at: str, change_id: str, doc: dict[str, Any]) -> None:
    plan_row = decision["plan_row"]
    existing = decision["existing"]
    if existing is not None:
        conn.execute(
            "UPDATE billing_plan_holdings SET provider_account_ref = ?, ends_at = ?,"
            " paid_amount_micros = ?, auto_renew = ?, status = ?, note = ?, updated_at = ?"
            " WHERE id = ?",
            (
                draft["provider_account_ref"] or "", draft["ends_at"],
                draft["paid_amount_micros"], 1 if draft["auto_renew"] else 0,
                draft["status"], draft["note"], inserted_at, draft["id"],
            ),
        )
    else:
        conn.execute(
            "INSERT INTO billing_plan_holdings (id, provider_id, plan_id, plan_version,"
            " provider_account_ref, starts_at, ends_at, paid_amount_micros, currency,"
            " auto_renew, status, note, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                draft["id"], draft["provider_id"], draft["plan_id"],
                draft["plan_version"], draft["provider_account_ref"] or "",
                draft["starts_at"], draft["ends_at"], draft["paid_amount_micros"],
                plan_row["currency"], 1 if draft["auto_renew"] else 0,
                draft["status"], draft["note"], inserted_at, inserted_at,
            ),
        )

