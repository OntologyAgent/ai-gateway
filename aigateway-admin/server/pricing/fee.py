"""平台费与 BYOK 费读取层（V1.2 WP2；从 pricing.py 迁出）。"""

from __future__ import annotations

from server.pricing.common import _provider_exists
from server.pricing.common import _valid_id
from server.pricing import fees as pricing_fees_service
from server.core.catalog_schema import PRICE_CURRENCIES
from server.pricing.common import MAX_FEE_JSON_BYTES
from server.pricing.common import PROVIDER_FEE_OPS
from server.pricing.common import PriceDocumentError
from server.pricing.common import _has_control
from server.pricing.common import _normalize_currency
from server.pricing.common import _note_error
from server.pricing.common import _valid_id
from server.pricing.common import normalize_price_time
from server.core.db import connect_admin as _connect_admin
from server.core.db import table_columns as _table_columns
from server.pricing.common import PricingNotReady
from server.pricing.common import _provider_names
from server.core.timeutil import version_state
from typing import Any
import json
import sqlite3
import time


FEE_COLUMNS = (
    "id", "version", "provider_id", "name", "fee_type", "basis", "currency",
    "effective_from", "effective_to", "condition_json", "effect_json",
    "charge_to", "stack_group", "note", "created_at", "change_id",
)


def _fee_row_view(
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
        "name": draft["name"],
        "fee_type": draft["fee_type"],
        "basis": draft["basis"],
        "currency": draft["currency"],
        "effective_from": draft["effective_from"],
        "effective_to": draft["effective_to"],
        "condition_json": draft["condition_json"],
        "effect_json": draft["effect_json"],
        "charge_to": draft["charge_to"],
        "stack_group": draft["stack_group"],
        "note": draft["note"],
        "created_at": now_iso,
        "change_id": change_id,
    }
    if decision and decision.get("close_previous_version") is not None:
        view["closed_previous_version"] = decision["close_previous_version"]
        view["closed_previous_effective_to"] = draft["effective_from"]
    return view


def _load_fee_versions(conn: sqlite3.Connection, fee_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, version, provider_id, name, fee_type, basis, currency,"
        " effective_from, effective_to, condition_json, effect_json, charge_to,"
        " stack_group, note, created_at, change_id"
        " FROM provider_fees WHERE id = ? ORDER BY version DESC",
        (fee_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def _admin_fee_ready(conn: sqlite3.Connection) -> bool:
    return set(FEE_COLUMNS).issubset(_table_columns(conn, "provider_fees"))


def _require_fees_ready(admin_db: str | None) -> sqlite3.Connection:
    conn = _connect_admin(admin_db, readonly=True)
    if conn is None:
        raise PricingNotReady("管理库没有配置或文件不存在，无法读取平台费。")
    try:
        if not _admin_fee_ready(conn):
            raise PricingNotReady(
                "管理库还没有平台费表（provider_fees），请确认管理库已升级到 v5。"
            )
    except Exception:
        conn.close()
        raise
    return conn


def _decode_fee_row(row: dict[str, Any]) -> dict[str, Any]:
    for key in ("condition_json", "effect_json"):
        raw = row.get(key)
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError as exc:
            raise PricingNotReady(
                f"管理库里的平台费配置 JSON 不合法：{row.get('id')} v{row.get('version')}（{key}）"
            ) from exc
        if not isinstance(parsed, dict):
            raise PricingNotReady(
                f"管理库里的平台费配置 JSON 不是对象：{row.get('id')} v{row.get('version')}（{key}）"
            )
        row[key] = parsed
    return row


def _decorate_fee_rows(
    rows: list[dict[str, Any]], registry_db: str | None, now: float | None
) -> list[dict[str, Any]]:
    sample = time.time() if now is None else float(now)
    names = _provider_names(registry_db)
    decorated: list[dict[str, Any]] = []
    for row in rows:
        item = _decode_fee_row(row)
        item["provider_name"] = names.get(str(item.get("provider_id") or ""))
        item["state"] = version_state(sample, item.get("effective_from"), item.get("effective_to"))
        decorated.append(item)
    return decorated


def list_provider_fees(
    admin_db: str | None,
    registry_db: str | None,
    *,
    id_filter: str | None = None,
    provider_id_filter: str | None = None,
    fee_type_filter: str | None = None,
    limit: int | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    conn = _require_fees_ready(admin_db)
    try:
        sql = (
            "SELECT id, version, provider_id, name, fee_type, basis, currency,"
            " effective_from, effective_to, condition_json, effect_json, charge_to,"
            " stack_group, note, created_at, change_id FROM provider_fees"
        )
        clauses: list[str] = []
        params: list[Any] = []
        if id_filter:
            clauses.append("id = ?")
            params.append(id_filter)
        if provider_id_filter is not None:
            clauses.append("provider_id = ?")
            params.append(provider_id_filter)
        if fee_type_filter:
            clauses.append("fee_type = ?")
            params.append(fee_type_filter)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id, version DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = [dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]
    finally:
        conn.close()
    return _decorate_fee_rows(rows, registry_db, now)


def get_provider_fee(
    admin_db: str | None,
    registry_db: str | None,
    fee_id: str,
    *,
    version: int | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    conn = _require_fees_ready(admin_db)
    try:
        rows = _load_fee_versions(conn, fee_id)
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
    decorated = _decorate_fee_rows([chosen], registry_db, sample)
    return decorated[0]


def list_provider_fee_versions(
    admin_db: str | None,
    registry_db: str | None,
    fee_id: str,
    *,
    now: float | None = None,
) -> list[dict[str, Any]]:
    conn = _require_fees_ready(admin_db)
    try:
        rows = _load_fee_versions(conn, fee_id)
    finally:
        conn.close()
    if not rows:
        return []
    return _decorate_fee_rows(rows, registry_db, now)


def _shape_provider_fee_op(op: Any) -> dict[str, Any]:
    """把一条 provider_fee.publish 形状收拢成草稿；缺字段、类型不对或未知字段按文档拒绝。"""
    if not isinstance(op, dict):
        raise PriceDocumentError("变更操作必须是对象")
    name = op.get("op")
    if name not in PROVIDER_FEE_OPS:
        raise PriceDocumentError(f"未知操作：{name}")
    allowed = {
        "op", "id", "provider_id", "name", "fee_type", "basis", "currency",
        "effective_from", "effective_to", "condition_json", "effect_json",
        "charge_to", "stack_group", "note",
    }
    unknown = sorted(set(op.keys()) - allowed)
    if unknown:
        raise PriceDocumentError("操作 provider_fee.publish 有未知字段：" + "、".join(str(key) for key in unknown))
    for key in ("id", "name", "fee_type", "basis", "effective_from", "charge_to"):
        if not isinstance(op.get(key), str):
            raise PriceDocumentError(f"操作 provider_fee.publish 缺少字符串字段：{key}")
    for key in ("provider_id", "currency", "effective_to", "stack_group", "note"):
        value = op.get(key)
        if value is not None and not isinstance(value, str):
            raise PriceDocumentError(f"操作 provider_fee.publish 的字段 {key} 必须是字符串或空")
    condition_raw = op.get("condition_json")
    if condition_raw is None:
        condition_raw = {}
    if not isinstance(condition_raw, dict):
        raise PriceDocumentError("操作 provider_fee.publish 的字段 condition_json 必须是 JSON 对象")
    effect_raw = op.get("effect_json")
    if not isinstance(effect_raw, dict):
        raise PriceDocumentError("操作 provider_fee.publish 的字段 effect_json 必须是 JSON 对象")
    try:
        condition_text = json.dumps(
            condition_raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        effect_text = json.dumps(
            effect_raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    except (TypeError, ValueError) as exc:
        raise PriceDocumentError("操作 provider_fee.publish 的 condition_json / effect_json 必须是合法 JSON") from exc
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
    raw_group = op.get("stack_group")
    trimmed_group = raw_group.strip() if isinstance(raw_group, str) else None
    if trimmed_group == "":
        trimmed_group = None
    return {
        "id": op["id"].strip(),
        "provider_id": raw_provider.strip(),
        "name": op["name"].strip(),
        "fee_type": op["fee_type"].strip(),
        "basis": op["basis"].strip(),
        "currency": _normalize_currency(raw_currency),
        "raw_currency": raw_currency,
        "condition_json": condition_raw,
        "condition_json_text": condition_text,
        "effect_json": effect_raw,
        "effect_json_text": effect_text,
        "charge_to": op["charge_to"].strip(),
        "stack_group": trimmed_group,
        "effective_from": normalize_price_time(op["effective_from"]),
        "raw_effective_from": op["effective_from"],
        "effective_to": normalize_price_time(raw_to) if raw_to is not None else None,
        "raw_effective_to": raw_to,
        "note": trimmed_note,
        "raw_note": raw_note,
    }


def validate_provider_fee_draft(draft: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not _valid_id(draft["id"]):
        errors.append(f"费用条目编号非法（只允许小写字母、数字、- _，1 到 64 字节）：{draft['id']}")
    provider = draft["provider_id"]
    if provider and not _valid_id(provider):
        errors.append(f"服务商编号非法（留空表示通用，否则只允许小写字母、数字、- _）：{provider}")
    name_text = draft["name"]
    if not name_text:
        errors.append("费用名称不能为空")
    else:
        if len(name_text) > pricing_fees_service.MAX_NAME_CHARS:
            errors.append(f"费用名称最长 {pricing_fees_service.MAX_NAME_CHARS} 字：{len(name_text)}")
        if _has_control(name_text):
            errors.append("费用名称里不能有控制字符")
    fee_type = draft["fee_type"]
    if fee_type not in pricing_fees_service.FEE_TYPES:
        errors.append(
            f"费用类型(fee_type)非法：{fee_type}（只能是 {' / '.join(pricing_fees_service.FEE_TYPES)}）"
        )
    basis = draft["basis"]
    if basis not in pricing_fees_service.FEE_BASES:
        errors.append(
            f"费用基数(basis)非法：{basis}（只能是 {' / '.join(pricing_fees_service.FEE_BASES)}）"
        )
    currency = draft["currency"]
    if currency not in PRICE_CURRENCIES:
        errors.append(f"币种不支持：{draft['raw_currency']}（只能是 {' / '.join(PRICE_CURRENCIES)}）")
    charge_to = draft["charge_to"]
    if charge_to not in pricing_fees_service.CHARGE_TO:
        errors.append(
            f"收费方式(charge_to)非法：{charge_to}（只能是 {' / '.join(pricing_fees_service.CHARGE_TO)}）"
        )
    group = draft["stack_group"]
    if group is not None and not _valid_id(group):
        errors.append(f"分组编号(stack_group)非法（只允许小写字母、数字、- _，1 到 64 字节）：{group}")
    if len(draft["condition_json_text"].encode("utf-8")) > MAX_FEE_JSON_BYTES:
        errors.append(f"condition_json 超过上限 {MAX_FEE_JSON_BYTES} 字节")
    else:
        for item in pricing_fees_service.validate_condition(draft["condition_json"]):
            errors.append("condition_json：" + item)
    if len(draft["effect_json_text"].encode("utf-8")) > MAX_FEE_JSON_BYTES:
        errors.append(f"effect_json 超过上限 {MAX_FEE_JSON_BYTES} 字节")
    else:
        for item in pricing_fees_service.validate_effect(draft["effect_json"]):
            errors.append("effect_json：" + item)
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


def provider_fee_publish_errors(
    draft: dict[str, Any], versions: list[dict[str, Any]]
) -> tuple[list[str], dict[str, Any] | None]:
    if not versions:
        return [], {"next_version": 1, "close_previous_version": None}
    latest = versions[0]
    errors: list[str] = []
    for key, label in (
        ("provider_id", "服务商"),
        ("fee_type", "费用类型"),
        ("basis", "费用基数"),
        ("currency", "币种"),
    ):
        if latest[key] != draft[key]:
            errors.append(
                f"费用条目 {draft['id']} 的{label}建好后不可修改（版本 {latest['version']} 是 "
                f"{latest[key] or '通用' if key == 'provider_id' else latest[key]}，不能改成 "
                f"{draft[key] or '通用' if key == 'provider_id' else draft[key]}）"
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


def eval_provider_fee_publish(raw: Any, state: Any) -> None:
    draft = _shape_provider_fee_op(raw)
    target_key = ("provider_fee.publish", draft["id"])
    if target_key in state.seen_targets:
        state.errors.append(f"同一份文档里同一个费用条目只能发布一次：{draft['id']}")
        state.changes.append({"op": "provider_fee.publish", "id": draft["id"], "before": None, "after": None})
        return
    state.seen_targets.add(target_key)
    shape_errors = validate_provider_fee_draft(draft)
    state.errors.extend(shape_errors)
    provider_errors = []
    if draft["provider_id"] and not _provider_exists(state.registry_db, draft["provider_id"]):
        provider_errors.append(
            f"服务商不存在：{draft['provider_id']}（先建接入方，或留空表示通用兜底）"
        )
    state.errors.extend(provider_errors)
    versions = _load_fee_versions(state.conn, draft["id"])
    db_errors, decision = provider_fee_publish_errors(draft, versions)
    if shape_errors or provider_errors:
        db_errors = []
    state.errors.extend(db_errors)
    next_version = decision["next_version"] if decision else (
        (versions[0]["version"] + 1) if versions else 1
    )
    local_errors = shape_errors + provider_errors + db_errors
    row = _fee_row_view(draft, next_version, state.change_id, state.now_iso, decision) if not local_errors else None
    state.changes.append({
        "op": "provider_fee.publish",
        "id": f"{draft['id']}@v{next_version}",
        "before": None,
        "after": row,
    })
    if not local_errors and decision is not None:
        state.ready.append(("provider_fee.publish", draft, decision))



def apply_provider_fee_publish(conn: Any, draft: dict[str, Any], decision: dict[str, Any], inserted_at: str, change_id: str, doc: dict[str, Any]) -> None:
    if decision.get("close_previous_version") is not None:
        cur = conn.execute(
            "UPDATE provider_fees SET effective_to = ? WHERE id = ? AND version = ? AND effective_to IS NULL",
            (draft["effective_from"], draft["id"], decision["close_previous_version"]),
        )
        if cur.rowcount != 1:
            raise sqlite3.IntegrityError("previous_version_changed")
    conn.execute(
        "INSERT INTO provider_fees (id, version, provider_id, name, fee_type, basis, currency,"
        " effective_from, effective_to, condition_json, effect_json, charge_to,"
        " stack_group, note, created_at, change_id)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            draft["id"], decision["next_version"], draft["provider_id"], draft["name"],
            draft["fee_type"], draft["basis"], draft["currency"], draft["effective_from"],
            draft["effective_to"], draft["condition_json_text"], draft["effect_json_text"],
            draft["charge_to"], draft["stack_group"], draft["note"], inserted_at, change_id,
        ),
    )

