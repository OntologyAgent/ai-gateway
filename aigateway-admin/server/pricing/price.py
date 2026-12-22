"""价格表读取与写入层（M5.4）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from server.core.catalog_schema import MAX_PRICE_MICROS, PRICE_COLUMNS, PRICE_CURRENCIES
from server.core.db import connect_admin as _connect_admin
from server.core.db import table_columns as _table_columns
from server.pricing.common import (
    ALLOWED_FORMATS,
    PRICE_OPS,
    PriceDocumentError,
    PricingNotReady,
    _has_control,
    _is_int,
    _normalize_currency,
    _note_error,
    _provider_exists,
    _valid_id,
    normalize_price_time,
)

MIGRATE_HINT = (
    "python -m server.pricing_migration --registry <登记库路径> --admin-db <管理库路径>"
)


def _admin_price_ready(conn: sqlite3.Connection) -> bool:
    return set(PRICE_COLUMNS).issubset(_table_columns(conn, "model_prices"))


def _registry_unmigrated_prices(registry_db: str | None) -> bool:
    """登记库还有 price 数据，而管理库尚未迁入时返回 True（迁移保护）。"""
    if not registry_db or not Path(registry_db).exists():
        return False
    try:
        conn = sqlite3.connect(f"file:{registry_db}?mode=ro", uri=True, timeout=5)
        try:
            cols = _table_columns(conn, "model_prices")
            if not cols:
                return False
            row = conn.execute("SELECT COUNT(*) FROM model_prices").fetchone()
            return bool(row and int(row[0]) > 0)
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def _require_prices_ready(admin_db: str | None, registry_db: str | None) -> sqlite3.Connection:
    conn = _connect_admin(admin_db, readonly=True)
    if conn is None:
        raise PricingNotReady("管理库没有配置或文件不存在，无法读取价格表。")
    try:
        if not _admin_price_ready(conn):
            raise PricingNotReady(
                "管理库还没有价格表（model_prices），请确认管理库已升级到 v5。"
            )
        count = int(conn.execute("SELECT COUNT(*) FROM model_prices").fetchone()[0])
        if count == 0 and _registry_unmigrated_prices(registry_db):
            raise PricingNotReady(
                "价格表尚未迁入管理库：登记库仍有价格数据。请先运行 "
                f"{MIGRATE_HINT}，再运行 admin migrate --registry <登记库路径>。"
            )
    except Exception:
        conn.close()
        raise
    return conn


def list_prices(
    admin_db: str | None,
    registry_db: str | None,
    *,
    id_filter: str | None = None,
    model_filter: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    conn = _require_prices_ready(admin_db, registry_db)
    try:
        sql = (
            "SELECT id, version, provider_id, model, native_format, currency,"
            " input_price_micros, output_price_micros, cache_read_price_micros,"
            " cache_write_price_micros, effective_from, effective_to, note, created_at, change_id"
            " FROM model_prices"
        )
        clauses: list[str] = []
        params: list[Any] = []
        if id_filter:
            clauses.append("id = ?")
            params.append(id_filter)
        if model_filter:
            clauses.append("model = ?")
            params.append(model_filter)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id, version DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = [dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]
    finally:
        conn.close()

    names: dict[str, str] = {}
    if registry_db and Path(registry_db).exists():
        try:
            rconn = sqlite3.connect(f"file:{registry_db}?mode=ro", uri=True, timeout=5)
            try:
                names = {str(row[0]): str(row[1]) for row in rconn.execute("SELECT id, name FROM providers")}
            finally:
                rconn.close()
        except sqlite3.Error:
            names = {}
    for row in rows:
        row["provider_name"] = names.get(str(row.get("provider_id") or ""))
    return rows


def _load_price_versions(
    conn: sqlite3.Connection, price_id: str
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, version, provider_id, model, native_format, currency,"
        " input_price_micros, output_price_micros, cache_read_price_micros, cache_write_price_micros,"
        " effective_from, effective_to, note, created_at, change_id"
        " FROM model_prices WHERE id = ? ORDER BY version DESC",
        (price_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def _price_row_view(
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
        "model": draft["model"],
        "native_format": draft["native_format"],
        "currency": draft["currency"],
        "input_price_micros": draft["input_price_micros"],
        "output_price_micros": draft["output_price_micros"],
        "cache_read_price_micros": draft["cache_read_price_micros"],
        "cache_write_price_micros": draft["cache_write_price_micros"],
        "effective_from": draft["effective_from"],
        "effective_to": draft["effective_to"],
        "note": draft["note"],
        "created_at": now_iso,
        "change_id": change_id,
    }
    if decision and decision.get("close_previous_version") is not None:
        view["closed_previous_version"] = decision["close_previous_version"]
        view["closed_previous_effective_to"] = draft["effective_from"]
    return view


def _shape_price_op(op: Any) -> dict[str, Any]:
    """把一条 price.publish 形状收拢成草稿；缺字段或类型不对按文档拒绝。"""
    if not isinstance(op, dict):
        raise PriceDocumentError("变更操作必须是对象")
    name = op.get("op")
    if name not in PRICE_OPS:
        raise PriceDocumentError(f"未知操作：{name}")
    required_strings = ("id", "model", "effective_from")
    for key in required_strings:
        if not isinstance(op.get(key), str):
            raise PriceDocumentError(f"操作 price.publish 缺少字符串字段：{key}")
    optional_strings = ("provider_id", "native_format", "currency")
    for key in optional_strings:
        value = op.get(key)
        if value is not None and not isinstance(value, str):
            raise PriceDocumentError(f"操作 price.publish 的字段 {key} 必须是字符串")
    for key in ("input_price_micros", "output_price_micros", "cache_read_price_micros"):
        if not _is_int(op.get(key)):
            raise PriceDocumentError(f"操作 price.publish 的字段 {key} 必须是整数")
    cache_write = op.get("cache_write_price_micros")
    if cache_write is not None and not _is_int(cache_write):
        raise PriceDocumentError("操作 price.publish 的字段 cache_write_price_micros 必须是整数或空")
    effective_to = op.get("effective_to")
    if effective_to is not None and not isinstance(effective_to, str):
        raise PriceDocumentError("操作 price.publish 的字段 effective_to 必须是字符串或空")
    note = op.get("note")
    if note is not None and not isinstance(note, str):
        raise PriceDocumentError("操作 price.publish 的字段 note 必须是字符串或空")
    raw_provider = op.get("provider_id") or ""
    raw_format = op.get("native_format") or ""
    raw_currency = op.get("currency") or ""
    raw_note = note
    trimmed_note = note.strip() if isinstance(note, str) else None
    if trimmed_note == "":
        trimmed_note = None
    raw_to = effective_to.strip() if isinstance(effective_to, str) else None
    if raw_to == "":
        raw_to = None
    return {
        "id": op["id"].strip(),
        "provider_id": raw_provider.strip(),
        "model": op["model"].strip(),
        "native_format": raw_format.strip(),
        "currency": _normalize_currency(raw_currency),
        "raw_currency": raw_currency,
        "input_price_micros": op["input_price_micros"],
        "output_price_micros": op["output_price_micros"],
        "cache_read_price_micros": op["cache_read_price_micros"],
        "cache_write_price_micros": cache_write,
        "effective_from": normalize_price_time(op["effective_from"]),
        "raw_effective_from": op["effective_from"],
        "effective_to": normalize_price_time(raw_to) if raw_to is not None else None,
        "raw_effective_to": raw_to,
        "note": trimmed_note,
        "raw_note": raw_note,
    }


def validate_price_draft(draft: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not _valid_id(draft["id"]):
        errors.append(f"价格条目编号非法（只允许小写字母、数字、- _，1 到 64 字节）：{draft['id']}")
    provider = draft["provider_id"]
    if provider and not _valid_id(provider):
        errors.append(f"服务商编号非法（留空表示通用，否则只允许小写字母、数字、- _）：{provider}")
    model = draft["model"]
    if not model:
        errors.append("模型名不能为空")
    else:
        if len(model) > 128:
            errors.append(f"模型名最长 128 个字符：{len(model)}")
        if _has_control(model):
            errors.append("模型名里不能有控制字符")
    fmt = draft["native_format"]
    if fmt and fmt not in ALLOWED_FORMATS:
        errors.append(f"协议面非法：{fmt}（只能是 {' / '.join(ALLOWED_FORMATS)} 或留空表示不限）")
    currency = draft["currency"]
    if currency not in PRICE_CURRENCIES:
        errors.append(f"币种不支持：{draft['raw_currency']}（只能是 {' / '.join(PRICE_CURRENCIES)}）")
    for label, value in (
        ("输入单价（input_price_micros）", draft["input_price_micros"]),
        ("输出单价（output_price_micros）", draft["output_price_micros"]),
        ("缓存读取单价（cache_read_price_micros）", draft["cache_read_price_micros"]),
    ):
        if value < 0:
            errors.append(f"{label} 不能为负数：{value}")
        elif value > MAX_PRICE_MICROS:
            errors.append(f"{label} 超出上限 {MAX_PRICE_MICROS}（原币 1000 / 百万 token）：{value}")
    if draft["cache_write_price_micros"] is not None:
        value = draft["cache_write_price_micros"]
        if value < 0:
            errors.append(f"缓存写入单价（cache_write_price_micros） 不能为负数：{value}")
        elif value > MAX_PRICE_MICROS:
            errors.append(
                f"缓存写入单价（cache_write_price_micros） 超出上限 {MAX_PRICE_MICROS}（原币 1000 / 百万 token）：{value}"
            )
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


def price_publish_errors(
    draft: dict[str, Any], versions: list[dict[str, Any]], scope_owner: str | None
) -> tuple[list[str], dict[str, Any] | None]:
    def scope_text() -> str:
        return (
            f"服务商 {draft['provider_id'] or '通用'} / 模型 {draft['model']} / "
            f"协议面 {draft['native_format'] or '不限'} / 币种 {draft['currency']}"
        )

    if not versions:
        if scope_owner is not None:
            return (
                [f"同一适用范围已存在价格条目 {scope_owner}（{scope_text()}）；改价请在原条目下发布新版本"],
                None,
            )
        return [], {"next_version": 1, "close_previous_version": None}
    latest = versions[0]
    errors: list[str] = []
    if latest["provider_id"] != draft["provider_id"]:
        errors.append(
            f"价格条目 {draft['id']} 的服务商建好后不可修改（版本 {latest['version']} 是 "
            f"{latest['provider_id'] or '通用'}，不能改成 {draft['provider_id'] or '通用'}）"
        )
    if latest["model"] != draft["model"]:
        errors.append(
            f"价格条目 {draft['id']} 的模型建好后不可修改（版本 {latest['version']} 是 "
            f"{latest['model']}，不能改成 {draft['model']}）"
        )
    if latest["native_format"] != draft["native_format"]:
        errors.append(
            f"价格条目 {draft['id']} 的协议面建好后不可修改（版本 {latest['version']} 是 "
            f"{latest['native_format'] or '不限'}，不能改成 {draft['native_format'] or '不限'}）"
        )
    if latest["currency"] != draft["currency"]:
        errors.append(
            f"价格条目 {draft['id']} 的币种建好后不可修改（版本 {latest['version']} 是 "
            f"{latest['currency']}，不能改成 {draft['currency']}）"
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
    close_previous: int | None
    if not latest["effective_to"]:
        close_previous = latest["version"]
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


def _scope_owner(
    conn: sqlite3.Connection,
    provider_id: str,
    model: str,
    native_format: str,
    price_id: str,
) -> str | None:
    row = conn.execute(
        "SELECT id FROM model_prices WHERE provider_id = ? AND model = ? AND native_format = ? AND id <> ? LIMIT 1",
        (provider_id, model, native_format, price_id),
    ).fetchone()
    return str(row[0]) if row else None


def eval_price_publish(raw: Any, state: Any) -> None:
    draft = _shape_price_op(raw)
    target_key = ("price.publish", draft["id"])
    if target_key in state.seen_targets:
        state.errors.append(f"同一份文档里同一个价格条目只能发布一次：{draft['id']}")
        state.changes.append({"op": "price.publish", "id": draft["id"], "before": None, "after": None})
        return
    state.seen_targets.add(target_key)
    shape_errors = validate_price_draft(draft)
    state.errors.extend(shape_errors)
    provider_errors: list[str] = []
    if draft["provider_id"] and not _provider_exists(state.registry_db, draft["provider_id"]):
        provider_errors.append(
            f"服务商不存在：{draft['provider_id']}（先建接入方，或留空表示通用兜底）"
        )
    state.errors.extend(provider_errors)
    versions = _load_price_versions(state.conn, draft["id"])
    owner = None
    if not versions:
        owner = _scope_owner(state.conn, draft["provider_id"], draft["model"], draft["native_format"], draft["id"])
    db_errors, decision = price_publish_errors(draft, versions, owner)
    if provider_errors:
        db_errors = []
    state.errors.extend(db_errors)
    next_version = decision["next_version"] if decision else (
        (versions[0]["version"] + 1) if versions else 1
    )
    local_errors = shape_errors + provider_errors + db_errors
    row = _price_row_view(draft, next_version, state.change_id, state.now_iso, decision) if not local_errors else None
    state.changes.append({
        "op": "price.publish",
        "id": f"{draft['id']}@v{next_version}",
        "before": None,
        "after": row,
    })
    if not local_errors and decision is not None:
        state.ready.append(("price.publish", draft, decision))
        state.pending_prices[draft["id"]] = draft


def apply_price_publish(conn: Any, draft: dict[str, Any], decision: dict[str, Any], inserted_at: str, change_id: str, doc: dict[str, Any]) -> None:
    if decision.get("close_previous_version") is not None:
        cur = conn.execute(
            "UPDATE model_prices SET effective_to = ? WHERE id = ? AND version = ? AND effective_to IS NULL",
            (draft["effective_from"], draft["id"], decision["close_previous_version"]),
        )
        if cur.rowcount != 1:
            raise sqlite3.IntegrityError("previous_version_changed")
    conn.execute(
        "INSERT INTO model_prices (id, version, provider_id, model, native_format, currency,"
        " input_price_micros, output_price_micros, cache_read_price_micros, cache_write_price_micros,"
        " effective_from, effective_to, note, created_at, change_id)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            draft["id"], decision["next_version"], draft["provider_id"], draft["model"],
            draft["native_format"], draft["currency"], draft["input_price_micros"],
            draft["output_price_micros"], draft["cache_read_price_micros"],
            draft["cache_write_price_micros"], draft["effective_from"], draft["effective_to"],
            draft["note"], inserted_at, change_id,
        ),
    )
