"""积分包与积分账本读取层（V1.2 WP3；从 pricing.py 迁出）。"""

from __future__ import annotations

from server.pricing.common import _provider_exists
from server.pricing.common import _valid_id
from server.core.catalog_schema import PRICE_CURRENCIES
from server.pricing.common import CREDIT_LEDGER_OPS
from server.pricing.common import CREDIT_PACK_OPS
from server.pricing.common import MAX_PACK_JSON_BYTES
from server.pricing.common import PriceDocumentError
from server.pricing.common import _has_control
from server.pricing.common import _is_int
from server.pricing.common import _normalize_currency
from server.pricing.common import _note_error
from server.pricing.common import _valid_id
from server.pricing.common import normalize_price_time
from server.pricing import credit_packs as credit_packs_service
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


PACK_COLUMNS = (
    "id", "version", "provider_id", "kind", "name", "currency", "effective_from",
    "effective_to", "price_json", "credits_json", "validity_json", "limits_json",
    "eligibility_json", "application_json", "refund_json", "note", "created_at", "change_id",
)


PACK_JSON_FIELDS = (
    "price_json", "credits_json", "validity_json", "limits_json",
    "eligibility_json", "application_json", "refund_json",
)


LEDGER_COLUMNS = (
    "id", "provider_id", "wallet_id", "block_id", "entry_type", "source_kind",
    "source_id", "source_version", "amount_micros", "credits", "currency", "scope_json",
    "effective_from", "expires_at", "priority", "cost_basis", "created_at", "created_by", "note",
)


def _pack_row_view(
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
        "kind": draft["kind"],
        "name": draft["name"],
        "currency": draft["currency"],
        "effective_from": draft["effective_from"],
        "effective_to": draft["effective_to"],
        "note": draft["note"],
        "created_at": now_iso,
        "change_id": change_id,
    }
    for key in PACK_JSON_FIELDS:
        view[key] = draft[key]
    if decision and decision.get("close_previous_version") is not None:
        view["closed_previous_version"] = decision["close_previous_version"]
        view["closed_previous_effective_to"] = draft["effective_from"]
    return view


def _load_pack_versions(conn: sqlite3.Connection, pack_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, version, provider_id, kind, name, currency, effective_from, effective_to,"
        " price_json, credits_json, validity_json, limits_json, eligibility_json,"
        " application_json, refund_json, note, created_at, change_id"
        " FROM provider_credit_packs WHERE id = ? ORDER BY version DESC",
        (pack_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def _ledger_row_view(draft: dict[str, Any], now_iso: str) -> dict[str, Any]:
    return {
        "provider_id": draft["provider_id"],
        "wallet_id": draft["wallet_id"] or "",
        "block_id": draft["block_id"] or "",
        "entry_type": draft["entry_type"],
        "source_kind": draft["source_kind"],
        "source_id": draft["source_id"],
        "source_version": draft["source_version"],
        "amount_micros": draft["amount_micros"],
        "credits": draft["credits"],
        "currency": draft["currency"],
        "scope_json": draft["scope_json"],
        "effective_from": draft["effective_from"],
        "expires_at": draft["expires_at"],
        "priority": draft["priority"],
        "cost_basis": draft["cost_basis"],
        "note": draft["note"],
        "created_at": now_iso,
    }


def _load_ledger_entries(
    conn: sqlite3.Connection,
    *,
    provider_id_filter: str | None = None,
    wallet_id_filter: str | None = None,
) -> list[dict[str, Any]]:
    sql = (
        "SELECT id, provider_id, wallet_id, block_id, entry_type, source_kind, source_id,"
        " source_version, amount_micros, credits, currency, scope_json, effective_from,"
        " expires_at, priority, cost_basis, created_at, created_by, note"
        " FROM provider_credit_ledger"
    )
    clauses: list[str] = []
    params: list[Any] = []
    if provider_id_filter is not None:
        clauses.append("provider_id = ?")
        params.append(provider_id_filter)
    if wallet_id_filter is not None:
        clauses.append("wallet_id = ?")
        params.append(wallet_id_filter)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id ASC"
    rows = [dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]
    for row in rows:
        raw = row.get("scope_json")
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError as exc:
            raise PricingNotReady(
                f"管理库里的账本 scope_json 不合法：#{row.get('id')}"
            ) from exc
        if not isinstance(parsed, dict):
            raise PricingNotReady(f"管理库里的账本 scope_json 不是对象：#{row.get('id')}")
        row["scope_json"] = parsed
    return rows


def _admin_pack_ready(conn: sqlite3.Connection) -> bool:
    return set(PACK_COLUMNS).issubset(_table_columns(conn, "provider_credit_packs"))


def _admin_ledger_ready(conn: sqlite3.Connection) -> bool:
    return set(LEDGER_COLUMNS).issubset(_table_columns(conn, "provider_credit_ledger"))


def _require_packs_ready(admin_db: str | None) -> sqlite3.Connection:
    conn = _connect_admin(admin_db, readonly=True)
    if conn is None:
        raise PricingNotReady("管理库没有配置或文件不存在，无法读取积分包目录。")
    try:
        if not _admin_pack_ready(conn):
            raise PricingNotReady(
                "管理库还没有积分包表（provider_credit_packs），请确认管理库已升级到 v5。"
            )
    except Exception:
        conn.close()
        raise
    return conn


def _decode_pack_row(row: dict[str, Any]) -> dict[str, Any]:
    for key in PACK_JSON_FIELDS:
        raw = row.get(key)
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError as exc:
            raise PricingNotReady(
                f"管理库里的积分包配置 JSON 不合法：{row.get('id')} v{row.get('version')}（{key}）"
            ) from exc
        if not isinstance(parsed, dict):
            raise PricingNotReady(
                f"管理库里的积分包配置 JSON 不是对象：{row.get('id')} v{row.get('version')}（{key}）"
            )
        row[key] = parsed
    return row


def _decorate_pack_rows(
    rows: list[dict[str, Any]], registry_db: str | None, now: float | None
) -> list[dict[str, Any]]:
    sample = time.time() if now is None else float(now)
    names = _provider_names(registry_db)
    decorated: list[dict[str, Any]] = []
    for row in rows:
        item = _decode_pack_row(row)
        item["provider_name"] = names.get(str(item.get("provider_id") or ""))
        item["state"] = version_state(sample, item.get("effective_from"), item.get("effective_to"))
        decorated.append(item)
    return decorated


def list_credit_packs(
    admin_db: str | None,
    registry_db: str | None,
    *,
    id_filter: str | None = None,
    provider_id_filter: str | None = None,
    kind_filter: str | None = None,
    limit: int | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    conn = _require_packs_ready(admin_db)
    try:
        sql = (
            "SELECT id, version, provider_id, kind, name, currency, effective_from, effective_to,"
            " price_json, credits_json, validity_json, limits_json, eligibility_json,"
            " application_json, refund_json, note, created_at, change_id FROM provider_credit_packs"
        )
        clauses: list[str] = []
        params: list[Any] = []
        if id_filter:
            clauses.append("id = ?")
            params.append(id_filter)
        if provider_id_filter is not None:
            clauses.append("provider_id = ?")
            params.append(provider_id_filter)
        if kind_filter:
            clauses.append("kind = ?")
            params.append(kind_filter)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id, version DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = [dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]
    finally:
        conn.close()
    return _decorate_pack_rows(rows, registry_db, now)


def get_credit_pack(
    admin_db: str | None,
    registry_db: str | None,
    pack_id: str,
    *,
    version: int | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    conn = _require_packs_ready(admin_db)
    try:
        rows = _load_pack_versions(conn, pack_id)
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
    decorated = _decorate_pack_rows([chosen], registry_db, sample)
    return decorated[0]


def list_credit_pack_versions(
    admin_db: str | None,
    registry_db: str | None,
    pack_id: str,
    *,
    now: float | None = None,
) -> list[dict[str, Any]]:
    conn = _require_packs_ready(admin_db)
    try:
        rows = _load_pack_versions(conn, pack_id)
    finally:
        conn.close()
    if not rows:
        return []
    return _decorate_pack_rows(rows, registry_db, now)


def _require_ledger_ready(admin_db: str | None) -> sqlite3.Connection:
    conn = _connect_admin(admin_db, readonly=True)
    if conn is None:
        raise PricingNotReady("管理库没有配置或文件不存在，无法读取积分账本。")
    try:
        if not _admin_ledger_ready(conn):
            raise PricingNotReady(
                "管理库还没有积分账本表（provider_credit_ledger），请确认管理库已升级到 v5。"
            )
    except Exception:
        conn.close()
        raise
    return conn


def list_credit_ledger(
    admin_db: str | None,
    registry_db: str | None,
    *,
    provider_id_filter: str | None = None,
    wallet_id_filter: str | None = None,
    entry_type_filter: str | None = None,
    limit: int | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    conn = _require_ledger_ready(admin_db)
    try:
        rows = _load_ledger_entries(
            conn, provider_id_filter=provider_id_filter, wallet_id_filter=wallet_id_filter
        )
    finally:
        conn.close()
    sample = time.time() if now is None else float(now)
    at = utc_now_iso(sample)
    replay = credit_packs_service.replay_ledger(rows, at)
    display = rows
    if entry_type_filter:
        display = [row for row in display if row.get("entry_type") == entry_type_filter]
    display = list(reversed(display))
    if limit is not None:
        display = display[:limit]
    return {
        "sampled_at": at,
        "entries": display,
        "balances": replay["balances"],
    }


def _shape_credit_pack_op(op: Any) -> dict[str, Any]:
    """把一条 credit_pack.publish 形状收拢成草稿；缺字段、类型不对或未知字段按文档拒绝。"""
    if not isinstance(op, dict):
        raise PriceDocumentError("变更操作必须是对象")
    name = op.get("op")
    if name not in CREDIT_PACK_OPS:
        raise PriceDocumentError(f"未知操作：{name}")
    allowed = {
        "op", "id", "provider_id", "kind", "name", "currency", "effective_from",
        "effective_to", "price_json", "credits_json", "validity_json", "limits_json",
        "eligibility_json", "application_json", "refund_json", "note",
    }
    unknown = sorted(set(op.keys()) - allowed)
    if unknown:
        raise PriceDocumentError("操作 credit_pack.publish 有未知字段：" + "、".join(str(key) for key in unknown))
    for key in ("id", "kind", "name", "effective_from"):
        if not isinstance(op.get(key), str):
            raise PriceDocumentError(f"操作 credit_pack.publish 缺少字符串字段：{key}")
    for key in ("provider_id", "currency", "effective_to", "note"):
        value = op.get(key)
        if value is not None and not isinstance(value, str):
            raise PriceDocumentError(f"操作 credit_pack.publish 的字段 {key} 必须是字符串或空")
    draft: dict[str, Any] = {}
    for key in PACK_JSON_FIELDS:
        raw = op.get(key)
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise PriceDocumentError(f"操作 credit_pack.publish 的字段 {key} 必须是 JSON 对象")
        try:
            text = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise PriceDocumentError(f"操作 credit_pack.publish 的字段 {key} 必须是合法 JSON") from exc
        draft[key] = raw
        draft[key + "_text"] = text
    raw_provider = op.get("provider_id") or ""
    raw_currency = op.get("currency") or ""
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
        "kind": op["kind"].strip(),
        "name": op["name"].strip(),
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


def validate_credit_pack_draft(draft: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not _valid_id(draft["id"]):
        errors.append(f"积分包编号非法（只允许小写字母、数字、- _，1 到 64 字节）：{draft['id']}")
    provider = draft["provider_id"]
    if provider and not _valid_id(provider):
        errors.append(f"服务商编号非法（留空表示通用，否则只允许小写字母、数字、- _）：{provider}")
    kind = draft["kind"]
    if kind not in credit_packs_service.PACK_KINDS:
        errors.append(
            f"积分包类型(kind)非法：{kind}（只能是 {' / '.join(credit_packs_service.PACK_KINDS)}）"
        )
    name_text = draft["name"]
    if not name_text:
        errors.append("积分包名称不能为空")
    else:
        if len(name_text) > credit_packs_service.MAX_NAME_CHARS:
            errors.append(f"积分包名称最长 {credit_packs_service.MAX_NAME_CHARS} 字：{len(name_text)}")
        if _has_control(name_text):
            errors.append("积分包名称里不能有控制字符")
    currency = draft["currency"]
    if currency not in PRICE_CURRENCIES:
        errors.append(f"币种不支持：{draft['raw_currency']}（只能是 {' / '.join(PRICE_CURRENCIES)}）")
    validators = (
        ("price_json", credit_packs_service.validate_price),
        ("credits_json", lambda value: credit_packs_service.validate_credits(value, kind)),
        ("validity_json", credit_packs_service.validate_validity),
        ("limits_json", credit_packs_service.validate_limits),
        ("eligibility_json", credit_packs_service.validate_eligibility),
        ("application_json", credit_packs_service.validate_application),
        ("refund_json", credit_packs_service.validate_refund),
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


def credit_pack_publish_errors(
    draft: dict[str, Any], versions: list[dict[str, Any]]
) -> tuple[list[str], dict[str, Any] | None]:
    if not versions:
        return [], {"next_version": 1, "close_previous_version": None}
    latest = versions[0]
    errors: list[str] = []
    for key, label in (
        ("provider_id", "服务商"),
        ("kind", "类型"),
        ("currency", "币种"),
    ):
        if latest[key] != draft[key]:
            left = (latest[key] or "通用") if key == "provider_id" else latest[key]
            right = (draft[key] or "通用") if key == "provider_id" else draft[key]
            errors.append(
                f"积分包条目 {draft['id']} 的{label}建好后不可修改（版本 {latest['version']} 是 "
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


def _shape_ledger_append_op(op: Any) -> dict[str, Any]:
    """把一条 credit_ledger.append 形状收拢成草稿；未知字段与类型错误按文档拒绝。"""
    if not isinstance(op, dict):
        raise PriceDocumentError("变更操作必须是对象")
    name = op.get("op")
    if name not in CREDIT_LEDGER_OPS:
        raise PriceDocumentError(f"未知操作：{name}")
    allowed = {
        "op", "provider_id", "wallet_id", "block_id", "entry_type", "source_kind",
        "source_id", "source_version", "amount_micros", "credits", "currency",
        "scope_json", "effective_from", "expires_at", "priority", "cost_basis", "note",
    }
    unknown = sorted(set(op.keys()) - allowed)
    if unknown:
        raise PriceDocumentError("操作 credit_ledger.append 有未知字段：" + "、".join(str(key) for key in unknown))
    for key in ("provider_id", "entry_type", "source_kind"):
        if not isinstance(op.get(key), str):
            raise PriceDocumentError(f"操作 credit_ledger.append 缺少字符串字段：{key}")
    for key in ("wallet_id", "block_id", "source_id", "currency", "effective_from", "expires_at", "cost_basis", "note"):
        value = op.get(key)
        if value is not None and not isinstance(value, str):
            raise PriceDocumentError(f"操作 credit_ledger.append 的字段 {key} 必须是字符串或空")
    if not _is_int(op.get("credits")):
        raise PriceDocumentError("操作 credit_ledger.append 的字段 credits 必须是整数")
    for key in ("source_version", "amount_micros", "priority"):
        value = op.get(key)
        if value is not None and not _is_int(value):
            raise PriceDocumentError(f"操作 credit_ledger.append 的字段 {key} 必须是整数或空")
    scope_raw = op.get("scope_json")
    if scope_raw is None:
        scope_raw = {}
    if not isinstance(scope_raw, dict):
        raise PriceDocumentError("操作 credit_ledger.append 的字段 scope_json 必须是 JSON 对象")
    try:
        scope_text = json.dumps(
            scope_raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    except (TypeError, ValueError) as exc:
        raise PriceDocumentError("操作 credit_ledger.append 的字段 scope_json 必须是合法 JSON") from exc

    def optional_text(key: str) -> str | None:
        value = op.get(key)
        if value is None:
            return None
        trimmed = value.strip()
        return trimmed or None

    raw_currency = op.get("currency") or ""
    raw_effective_from = optional_text("effective_from")
    raw_expires_at = optional_text("expires_at")
    return {
        "provider_id": op["provider_id"].strip(),
        "wallet_id": optional_text("wallet_id"),
        "block_id": optional_text("block_id"),
        "entry_type": op["entry_type"].strip(),
        "source_kind": op["source_kind"].strip(),
        "source_id": optional_text("source_id"),
        "source_version": op.get("source_version"),
        "amount_micros": op.get("amount_micros"),
        "credits": op["credits"],
        "currency": _normalize_currency(raw_currency),
        "raw_currency": raw_currency,
        "scope_json": scope_raw,
        "scope_json_text": scope_text,
        "effective_from": normalize_price_time(raw_effective_from) if raw_effective_from else None,
        "raw_effective_from": raw_effective_from,
        "expires_at": normalize_price_time(raw_expires_at) if raw_expires_at else None,
        "raw_expires_at": raw_expires_at,
        "priority": op.get("priority") if op.get("priority") is not None else 0,
        "cost_basis": optional_text("cost_basis"),
        "note": optional_text("note"),
        "raw_note": op.get("note"),
    }


def validate_ledger_append_draft(draft: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    provider = draft["provider_id"]
    if not provider:
        errors.append("服务商编号(provider_id)必填")
    elif not _valid_id(provider):
        errors.append(f"服务商编号非法（只允许小写字母、数字、- _，1 到 64 字节）：{provider}")
    for key, label in (("wallet_id", "钱包编号"), ("block_id", "批次编号"), ("source_id", "来源编号")):
        value = draft[key]
        if value is not None:
            if len(value) > 64:
                errors.append(f"{label}({key}) 最长 64 个字符：{len(value)}")
            if _has_control(value):
                errors.append(f"{label}({key}) 不能有控制字符")
    entry_type = draft["entry_type"]
    credits = draft["credits"]
    if entry_type not in credit_packs_service.ENTRY_TYPES:
        errors.append(
            f"账本条目类型(entry_type)非法：{entry_type}（只能是 {' / '.join(credit_packs_service.ENTRY_TYPES)}）"
        )
    else:
        if abs(credits) > credit_packs_service.MAX_CREDITS:
            errors.append(f"积分数量超出上限 {credit_packs_service.MAX_CREDITS}")
        if entry_type in ("topup", "grant") and credits <= 0:
            errors.append(f"{entry_type} 条目的 credits 必须是正整数")
        elif entry_type in ("deduct", "expire", "refund") and credits >= 0:
            errors.append(f"{entry_type} 条目的 credits 必须是负整数")
        elif entry_type == "adjust" and credits == 0:
            errors.append("adjust 条目的 credits 不能为 0")
    source_kind = draft["source_kind"]
    if not source_kind:
        errors.append("来源类型(source_kind)必填")
    elif len(source_kind) > 64 or _has_control(source_kind):
        errors.append("来源类型(source_kind) 最长 64 字且不能有控制字符")
    if draft["source_version"] is not None:
        if not _is_int(draft["source_version"]) or draft["source_version"] < 1:
            errors.append("来源版本(source_version) 必须是正整数")
    if draft["amount_micros"] is not None:
        if not _is_int(draft["amount_micros"]) or draft["amount_micros"] < 0 or draft["amount_micros"] > credit_packs_service.MAX_AMOUNT_MICROS:
            errors.append(f"金额(amount_micros) 必须是 0–{credit_packs_service.MAX_AMOUNT_MICROS} 的整数")
    if draft["currency"] not in PRICE_CURRENCIES:
        errors.append(f"币种不支持：{draft['raw_currency']}（只能是 {' / '.join(PRICE_CURRENCIES)}）")
    if len(draft["scope_json_text"].encode("utf-8")) > MAX_PACK_JSON_BYTES:
        errors.append(f"scope_json 超过上限 {MAX_PACK_JSON_BYTES} 字节")
    else:
        for item in credit_packs_service.validate_scope(draft["scope_json"]):
            errors.append("scope_json：" + item)
    if draft["raw_effective_from"] is not None and draft["effective_from"] is None:
        errors.append(f"生效时间不合法：{draft['raw_effective_from']}（需带时区的秒级 RFC 3339）")
    if draft["raw_expires_at"] is not None and draft["expires_at"] is None:
        errors.append(f"到期时间不合法：{draft['raw_expires_at']}（需带时区的秒级 RFC 3339）")
    if draft["effective_from"] and draft["expires_at"] and draft["expires_at"] <= draft["effective_from"]:
        errors.append("到期时间必须晚于生效时间")
    priority = draft["priority"]
    if not _is_int(priority) or abs(priority) > credit_packs_service.MAX_PRIORITY_ABS:
        errors.append(f"优先级(priority) 必须是 -{credit_packs_service.MAX_PRIORITY_ABS} 到 {credit_packs_service.MAX_PRIORITY_ABS} 的整数")
    cost_basis = draft["cost_basis"]
    if cost_basis is not None:
        if len(cost_basis) > credit_packs_service.MAX_COST_BASIS_CHARS:
            errors.append(f"成本基础(cost_basis) 最长 {credit_packs_service.MAX_COST_BASIS_CHARS} 字：{len(cost_basis)}")
        if _has_control(cost_basis):
            errors.append("成本基础(cost_basis) 不能有控制字符")
    note_error = _note_error(draft["raw_note"])
    if note_error:
        errors.append(note_error)
    return errors


def eval_credit_pack_publish(raw: Any, state: Any) -> None:
    draft = _shape_credit_pack_op(raw)
    target_key = ("credit_pack.publish", draft["id"])
    if target_key in state.seen_targets:
        state.errors.append(f"同一份文档里同一个积分包条目只能发布一次：{draft['id']}")
        state.changes.append({"op": "credit_pack.publish", "id": draft["id"], "before": None, "after": None})
        return
    state.seen_targets.add(target_key)
    shape_errors = validate_credit_pack_draft(draft)
    state.errors.extend(shape_errors)
    provider_errors = []
    if draft["provider_id"] and not _provider_exists(state.registry_db, draft["provider_id"]):
        provider_errors.append(
            f"服务商不存在：{draft['provider_id']}（先建接入方，或留空表示通用兜底）"
        )
    state.errors.extend(provider_errors)
    versions = _load_pack_versions(state.conn, draft["id"])
    db_errors, decision = credit_pack_publish_errors(draft, versions)
    if shape_errors or provider_errors:
        db_errors = []
    state.errors.extend(db_errors)
    next_version = decision["next_version"] if decision else (
        (versions[0]["version"] + 1) if versions else 1
    )
    local_errors = shape_errors + provider_errors + db_errors
    row = _pack_row_view(draft, next_version, state.change_id, state.now_iso, decision) if not local_errors else None
    state.changes.append({
        "op": "credit_pack.publish",
        "id": f"{draft['id']}@v{next_version}",
        "before": None,
        "after": row,
    })
    if not local_errors and decision is not None:
        state.ready.append(("credit_pack.publish", draft, decision))



def eval_credit_ledger_append(raw: Any, state: Any) -> None:
    draft = _shape_ledger_append_op(raw)
    shape_errors = validate_ledger_append_draft(draft)
    state.errors.extend(shape_errors)
    provider_errors = []
    if (
        draft["provider_id"]
        and _valid_id(draft["provider_id"])
        and not _provider_exists(state.registry_db, draft["provider_id"])
    ):
        provider_errors.append(f"服务商不存在：{draft['provider_id']}（先建接入方）")
    state.errors.extend(provider_errors)
    local_errors = shape_errors + provider_errors
    row = _ledger_row_view(draft, state.now_iso) if not local_errors else None
    state.changes.append({
        "op": "credit_ledger.append",
        "id": f"{draft['provider_id'] or 'generic'}:{draft['entry_type']}",
        "before": None,
        "after": row,
    })
    if not local_errors:
        state.ready.append(("credit_ledger.append", draft, {}))



def apply_credit_pack_publish(conn: Any, draft: dict[str, Any], decision: dict[str, Any], inserted_at: str, change_id: str, doc: dict[str, Any]) -> None:
    if decision.get("close_previous_version") is not None:
        cur = conn.execute(
            "UPDATE provider_credit_packs SET effective_to = ? WHERE id = ? AND version = ? AND effective_to IS NULL",
            (draft["effective_from"], draft["id"], decision["close_previous_version"]),
        )
        if cur.rowcount != 1:
            raise sqlite3.IntegrityError("previous_version_changed")
    conn.execute(
        "INSERT INTO provider_credit_packs (id, version, provider_id, kind, name, currency,"
        " effective_from, effective_to, price_json, credits_json, validity_json, limits_json,"
        " eligibility_json, application_json, refund_json, note, created_at, change_id)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            draft["id"], decision["next_version"], draft["provider_id"], draft["kind"],
            draft["name"], draft["currency"], draft["effective_from"], draft["effective_to"],
            draft["price_json_text"], draft["credits_json_text"], draft["validity_json_text"],
            draft["limits_json_text"], draft["eligibility_json_text"],
            draft["application_json_text"], draft["refund_json_text"], draft["note"],
            inserted_at, change_id,
        ),
    )



def apply_credit_ledger_append(conn: Any, draft: dict[str, Any], decision: dict[str, Any], inserted_at: str, change_id: str, doc: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO provider_credit_ledger (provider_id, wallet_id, block_id, entry_type,"
        " source_kind, source_id, source_version, amount_micros, credits, currency, scope_json,"
        " effective_from, expires_at, priority, cost_basis, created_at, created_by, note)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            draft["provider_id"], draft["wallet_id"] or "", draft["block_id"] or "",
            draft["entry_type"], draft["source_kind"], draft["source_id"],
            draft["source_version"], draft["amount_micros"], draft["credits"],
            draft["currency"], draft["scope_json_text"], draft["effective_from"],
            draft["expires_at"], draft["priority"], draft["cost_basis"], inserted_at,
            str(doc.get("actor") or "admin"), draft["note"],
        ),
    )

