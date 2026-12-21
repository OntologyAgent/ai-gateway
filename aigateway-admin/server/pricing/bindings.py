"""接入点价格绑定（M2.7）：endpoint_price_binding.upsert / remove 与只读列表。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from server.core.db import connect_admin as _connect_admin
from server.core.db import table_columns as _table_columns
from server.pricing.common import (
    ENDPOINT_BINDING_OPS,
    PriceDocumentError,
    PricingNotReady,
    _note_error,
    _valid_id,
)

ENDPOINT_BINDING_COLUMNS = (
    "endpoint_id", "price_id", "note", "created_at", "updated_at", "change_id",
)


def _admin_binding_ready(conn: sqlite3.Connection) -> bool:
    return set(ENDPOINT_BINDING_COLUMNS).issubset(_table_columns(conn, "endpoint_price_bindings"))


def _require_bindings_ready(admin_db: str | None) -> sqlite3.Connection:
    conn = _connect_admin(admin_db, readonly=True)
    if conn is None:
        raise PricingNotReady("管理库没有配置或文件不存在，无法读取接入点绑定。")
    try:
        if not _admin_binding_ready(conn):
            raise PricingNotReady(
                "管理库还没有接入点价格绑定表（endpoint_price_bindings），请确认管理库已升级到 v8。"
            )
    except Exception:
        conn.close()
        raise
    return conn


def _registry_endpoint(registry_db: str | None, endpoint_id: str) -> tuple[dict[str, Any] | None, str | None]:
    if not registry_db or not Path(registry_db).exists():
        return None, "登记库没有配置或文件不存在，无法校验接入点"
    try:
        conn = sqlite3.connect(f"file:{registry_db}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return None, "登记库读不了，无法校验接入点"
    try:
        cols = _table_columns(conn, "endpoints")
        if not {"id", "provider_id", "model_name"}.issubset(cols):
            return None, "登记库没有接入点表，无法校验接入点"
        row = conn.execute(
            "SELECT id, provider_id, model_name, native_format, upstream_model, enabled"
            " FROM endpoints WHERE id = ?",
            (endpoint_id,),
        ).fetchone()
        if row is None:
            return None, f"接入点不存在：{endpoint_id}（先登记接入点再绑价）"
        data = dict(row)
        data["native_format"] = str(data.get("native_format") or "")
        data["upstream_model"] = str(data.get("upstream_model") or "")
        data["enabled"] = bool(data.get("enabled"))
        return data, None
    except sqlite3.Error:
        return None, "登记库读不了，无法校验接入点"
    finally:
        conn.close()


def _registry_endpoints(registry_db: str | None) -> dict[str, dict[str, Any]] | None:
    """读取登记库接入点 + 服务商名；登记库不可读或没有接入点表返回 None。"""
    if not registry_db or not Path(registry_db).exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{registry_db}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return None
    try:
        cols = _table_columns(conn, "endpoints")
        if not {"id", "provider_id", "model_name"}.issubset(cols):
            return None
        provider_cols = _table_columns(conn, "providers")
        if {"id", "name"}.issubset(provider_cols):
            sql = (
                "SELECT e.id, e.provider_id, p.name AS provider_name, e.model_name,"
                " e.native_format, e.upstream_model, e.enabled"
                " FROM endpoints e LEFT JOIN providers p ON p.id = e.provider_id"
            )
        else:
            sql = (
                "SELECT e.id, e.provider_id, NULL AS provider_name, e.model_name,"
                " e.native_format, e.upstream_model, e.enabled FROM endpoints e"
            )
        result: dict[str, dict[str, Any]] = {}
        for row in conn.execute(sql).fetchall():
            data = dict(row)
            data["id"] = str(data.get("id") or "")
            data["provider_id"] = str(data.get("provider_id") or "")
            data["provider_name"] = data.get("provider_name")
            data["model_name"] = str(data.get("model_name") or "")
            data["native_format"] = str(data.get("native_format") or "")
            data["upstream_model"] = str(data.get("upstream_model") or "")
            data["enabled"] = bool(data.get("enabled"))
            if data["id"]:
                result[data["id"]] = data
        return result
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def registry_available(registry_db: str | None) -> bool:
    return _registry_endpoints(registry_db) is not None


def _price_summaries(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    cols = _table_columns(conn, "model_prices")
    if not {"id", "model"}.issubset(cols):
        return {}
    try:
        rows = conn.execute("SELECT * FROM model_prices").fetchall()
    except sqlite3.Error:
        return {}
    summaries: dict[str, dict[str, Any]] = {}
    for raw in rows:
        row = dict(raw)
        price_id = str(row.get("id") or "")
        if not price_id:
            continue
        version = int(row.get("version") or 0)
        existing = summaries.get(price_id)
        if existing is not None and int(existing.get("latest_version") or 0) > version:
            continue
        summaries[price_id] = {
            "id": price_id,
            "latest_version": version,
            "model": str(row.get("model") or ""),
            "provider_id": str(row.get("provider_id") or ""),
            "native_format": str(row.get("native_format") or ""),
            "currency": str(row.get("currency") or "USD"),
        }
    return summaries


def _shape_binding_upsert_op(op: Any) -> dict[str, Any]:
    if not isinstance(op, dict):
        raise PriceDocumentError("变更操作必须是对象")
    name = op.get("op")
    if name not in ENDPOINT_BINDING_OPS:
        raise PriceDocumentError(f"未知操作：{name}")
    allowed = {"op", "endpoint_id", "price_id", "note"}
    unknown = sorted(set(op.keys()) - allowed)
    if unknown:
        raise PriceDocumentError(
            "操作 endpoint_price_binding.upsert 有未知字段：" + "、".join(str(key) for key in unknown)
        )
    for key in ("endpoint_id", "price_id"):
        if not isinstance(op.get(key), str):
            raise PriceDocumentError(f"操作 endpoint_price_binding.upsert 缺少字符串字段：{key}")
    note = op.get("note")
    if note is not None and not isinstance(note, str):
        raise PriceDocumentError("操作 endpoint_price_binding.upsert 的字段 note 必须是字符串或空")
    return {
        "endpoint_id": op["endpoint_id"].strip(),
        "price_id": op["price_id"].strip(),
        "note": (note.strip() or None) if isinstance(note, str) else None,
        "raw_note": note,
    }


def _shape_binding_remove_op(op: Any) -> dict[str, Any]:
    if not isinstance(op, dict):
        raise PriceDocumentError("变更操作必须是对象")
    name = op.get("op")
    if name not in ENDPOINT_BINDING_OPS:
        raise PriceDocumentError(f"未知操作：{name}")
    allowed = {"op", "endpoint_id"}
    unknown = sorted(set(op.keys()) - allowed)
    if unknown:
        raise PriceDocumentError(
            "操作 endpoint_price_binding.remove 有未知字段：" + "、".join(str(key) for key in unknown)
        )
    if not isinstance(op.get("endpoint_id"), str):
        raise PriceDocumentError("操作 endpoint_price_binding.remove 缺少字符串字段：endpoint_id")
    return {"endpoint_id": op["endpoint_id"].strip()}


def _binding_row_view(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "endpoint_id": str(row["endpoint_id"]),
        "price_id": str(row["price_id"]),
        "note": row.get("note"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "change_id": row.get("change_id"),
    }


def _load_binding(conn: sqlite3.Connection, endpoint_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT endpoint_id, price_id, note, created_at, updated_at, change_id"
        " FROM endpoint_price_bindings WHERE endpoint_id = ?",
        (endpoint_id,),
    ).fetchone()
    return _binding_row_view(dict(row)) if row is not None else None


def eval_endpoint_price_binding_upsert(raw: Any, state: Any) -> None:
    draft = _shape_binding_upsert_op(raw)
    target_key = ("endpoint_price_binding", draft["endpoint_id"])
    if target_key in state.seen_targets:
        state.errors.append(f"同一份文档里同一个接入点只能绑定或解除一次：{draft['endpoint_id']}")
        state.changes.append({
            "op": "endpoint_price_binding.upsert", "id": draft["endpoint_id"], "before": None, "after": None,
        })
        return
    state.seen_targets.add(target_key)
    errors: list[str] = []
    if not _valid_id(draft["endpoint_id"]):
        errors.append(f"接入点编号非法（只允许小写字母、数字、- _，1 到 64 字节）：{draft['endpoint_id']}")
    else:
        _endpoint, registry_error = _registry_endpoint(state.registry_db, draft["endpoint_id"])
        if registry_error:
            errors.append(registry_error)
    if not _valid_id(draft["price_id"]):
        errors.append(f"价格条目编号非法（只允许小写字母、数字、- _，1 到 64 字节）：{draft['price_id']}")
    elif draft["price_id"] not in state.pending_prices:
        found = state.conn.execute(
            "SELECT 1 FROM model_prices WHERE id = ? LIMIT 1", (draft["price_id"],)
        ).fetchone()
        if found is None:
            errors.append(f"价格条目不存在：{draft['price_id']}（先发布价格版本）")
    note_error = _note_error(draft.get("raw_note"))
    if note_error:
        errors.append(note_error)
    state.errors.extend(errors)
    existing = _load_binding(state.conn, draft["endpoint_id"]) if draft["endpoint_id"] else None
    after = None
    if not errors:
        after = {
            "endpoint_id": draft["endpoint_id"],
            "price_id": draft["price_id"],
            "note": draft["note"],
            "created_at": existing["created_at"] if existing else state.now_iso,
            "updated_at": state.now_iso,
            "change_id": state.change_id,
        }
    state.changes.append({
        "op": "endpoint_price_binding.upsert",
        "id": draft["endpoint_id"],
        "before": existing,
        "after": after,
    })
    if not errors:
        state.ready.append(("endpoint_price_binding.upsert", draft, {"existing": existing}))


def eval_endpoint_price_binding_remove(raw: Any, state: Any) -> None:
    draft = _shape_binding_remove_op(raw)
    target_key = ("endpoint_price_binding", draft["endpoint_id"])
    if target_key in state.seen_targets:
        state.errors.append(f"同一份文档里同一个接入点只能绑定或解除一次：{draft['endpoint_id']}")
        state.changes.append({
            "op": "endpoint_price_binding.remove", "id": draft["endpoint_id"], "before": None, "after": None,
        })
        return
    state.seen_targets.add(target_key)
    errors: list[str] = []
    if not _valid_id(draft["endpoint_id"]):
        errors.append(f"接入点编号非法（只允许小写字母、数字、- _，1 到 64 字节）：{draft['endpoint_id']}")
    existing = _load_binding(state.conn, draft["endpoint_id"]) if draft["endpoint_id"] else None
    if not errors and existing is None:
        errors.append(f"接入点价格绑定不存在：{draft['endpoint_id']}")
    state.errors.extend(errors)
    state.changes.append({
        "op": "endpoint_price_binding.remove",
        "id": draft["endpoint_id"],
        "before": existing,
        "after": None,
    })
    if not errors and existing is not None:
        state.ready.append(("endpoint_price_binding.remove", draft, {}))


def apply_endpoint_price_binding_upsert(
    conn: sqlite3.Connection,
    draft: dict[str, Any],
    decision: dict[str, Any],
    inserted_at: str,
    change_id: str,
    doc: dict[str, Any],
) -> None:
    conn.execute(
        "INSERT INTO endpoint_price_bindings (endpoint_id, price_id, note, created_at, updated_at, change_id)"
        " VALUES (?,?,?,?,?,?)"
        " ON CONFLICT(endpoint_id) DO UPDATE SET price_id = excluded.price_id, note = excluded.note,"
        " updated_at = excluded.updated_at, change_id = excluded.change_id",
        (
            draft["endpoint_id"], draft["price_id"], draft["note"],
            inserted_at, inserted_at, change_id,
        ),
    )


def apply_endpoint_price_binding_remove(
    conn: sqlite3.Connection,
    draft: dict[str, Any],
    decision: dict[str, Any],
    inserted_at: str,
    change_id: str,
    doc: dict[str, Any],
) -> None:
    cur = conn.execute(
        "DELETE FROM endpoint_price_bindings WHERE endpoint_id = ?",
        (draft["endpoint_id"],),
    )
    if cur.rowcount != 1:
        raise sqlite3.IntegrityError("binding_changed")


def list_endpoint_bindings(
    admin_db: str | None,
    registry_db: str | None,
    *,
    endpoint_filter: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    conn = _require_bindings_ready(admin_db)
    try:
        sql = (
            "SELECT endpoint_id, price_id, note, created_at, updated_at, change_id"
            " FROM endpoint_price_bindings"
        )
        params: list[Any] = []
        if endpoint_filter:
            sql += " WHERE endpoint_id = ?"
            params.append(endpoint_filter)
        sql += " ORDER BY endpoint_id"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = [dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]
        prices = _price_summaries(conn)
    finally:
        conn.close()
    endpoints = _registry_endpoints(registry_db)
    result: list[dict[str, Any]] = []
    for raw in rows:
        view = _binding_row_view(raw)
        if view is None:
            continue
        endpoint = endpoints.get(view["endpoint_id"]) if endpoints is not None else None
        view["endpoint"] = endpoint
        view["stale"] = bool(endpoints is not None and endpoint is None)
        view["price"] = prices.get(view["price_id"])
        result.append(view)
    return result
