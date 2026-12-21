"""模型别名（M3.4）：model_alias.upsert 评估 / 落库与只读列表。"""

from __future__ import annotations

import sqlite3
from typing import Any

from server.core.db import connect_admin as _connect_admin
from server.core.db import table_columns as _table_columns
from server.pricing.common import (
    MODEL_ALIAS_OPS,
    PriceDocumentError,
    PricingNotReady,
    _has_control,
    _note_error,
)

MODEL_ALIAS_COLUMNS = (
    "alias", "actual_model", "price_model", "enabled", "note",
    "created_at", "updated_at", "change_id",
)


def _admin_alias_ready(conn: sqlite3.Connection) -> bool:
    return set(MODEL_ALIAS_COLUMNS).issubset(_table_columns(conn, "model_aliases"))


def _require_aliases_ready(admin_db: str | None) -> sqlite3.Connection:
    conn = _connect_admin(admin_db, readonly=True)
    if conn is None:
        raise PricingNotReady("管理库没有配置或文件不存在，无法读取模型别名。")
    try:
        if not _admin_alias_ready(conn):
            raise PricingNotReady(
                "管理库还没有模型别名表（model_aliases），请确认管理库已升级到 v8。"
            )
    except Exception:
        conn.close()
        raise
    return conn


def _shape_alias_op(op: Any) -> dict[str, Any]:
    if not isinstance(op, dict):
        raise PriceDocumentError("变更操作必须是对象")
    name = op.get("op")
    if name not in MODEL_ALIAS_OPS:
        raise PriceDocumentError(f"未知操作：{name}")
    allowed = {"op", "alias", "actual_model", "price_model", "enabled", "note"}
    unknown = sorted(set(op.keys()) - allowed)
    if unknown:
        raise PriceDocumentError(
            "操作 model_alias.upsert 有未知字段：" + "、".join(str(key) for key in unknown)
        )
    for key in ("alias", "actual_model"):
        if not isinstance(op.get(key), str):
            raise PriceDocumentError(f"操作 model_alias.upsert 缺少字符串字段：{key}")
    price_model = op.get("price_model")
    if price_model is not None and not isinstance(price_model, str):
        raise PriceDocumentError("操作 model_alias.upsert 的字段 price_model 必须是字符串或空")
    enabled = op.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        raise PriceDocumentError("操作 model_alias.upsert 的字段 enabled 必须是布尔值")
    note = op.get("note")
    if note is not None and not isinstance(note, str):
        raise PriceDocumentError("操作 model_alias.upsert 的字段 note 必须是字符串或空")
    raw_price_model = price_model.strip() if isinstance(price_model, str) else ""
    return {
        "alias": op["alias"].strip(),
        "actual_model": op["actual_model"].strip(),
        "price_model": raw_price_model or None,
        "enabled": bool(enabled) if enabled is not None else True,
        "note": (note.strip() or None) if isinstance(note, str) else None,
        "raw_note": note,
    }


def _model_name_error(value: str, label: str) -> str | None:
    if not value:
        return f"{label}不能为空"
    if len(value) > 128:
        return f"{label}最长 128 个字符：{len(value)}"
    if _has_control(value):
        return f"{label}里不能有控制字符"
    return None


def validate_alias_draft(draft: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    for key, label in (
        ("alias", "别名（alias）"),
        ("actual_model", "实际模型（actual_model）"),
        ("price_model", "计价模型（price_model）"),
    ):
        value = draft.get(key)
        if key == "price_model" and not value:
            continue
        message = _model_name_error(str(value or ""), label)
        if message:
            errors.append(message)
    note_error = _note_error(draft.get("raw_note"))
    if note_error:
        errors.append(note_error)
    return errors


def _alias_row_view(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "alias": str(row["alias"]),
        "actual_model": str(row["actual_model"]),
        "price_model": str(row.get("price_model") or ""),
        "enabled": bool(row.get("enabled")),
        "note": row.get("note"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "change_id": row.get("change_id"),
    }


def _load_alias(conn: sqlite3.Connection, alias: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT alias, actual_model, price_model, enabled, note, created_at, updated_at, change_id"
        " FROM model_aliases WHERE alias = ?",
        (alias,),
    ).fetchone()
    return _alias_row_view(dict(row)) if row is not None else None


def eval_model_alias_upsert(raw: Any, state: Any) -> None:
    draft = _shape_alias_op(raw)
    target_key = ("model_alias.upsert", draft["alias"])
    if target_key in state.seen_targets:
        state.errors.append(f"同一份文档里同一个模型别名只能写一次：{draft['alias']}")
        state.changes.append({"op": "model_alias.upsert", "id": draft["alias"], "before": None, "after": None})
        return
    state.seen_targets.add(target_key)
    shape_errors = validate_alias_draft(draft)
    state.errors.extend(shape_errors)
    existing = _load_alias(state.conn, draft["alias"]) if draft["alias"] else None
    after = None
    if not shape_errors:
        after = {
            "alias": draft["alias"],
            "actual_model": draft["actual_model"],
            "price_model": draft["price_model"] or "",
            "enabled": draft["enabled"],
            "note": draft["note"],
            "created_at": existing["created_at"] if existing else state.now_iso,
            "updated_at": state.now_iso,
            "change_id": state.change_id,
        }
    state.changes.append({
        "op": "model_alias.upsert",
        "id": draft["alias"],
        "before": existing,
        "after": after,
    })
    if not shape_errors:
        state.ready.append(("model_alias.upsert", draft, {"existing": existing}))


def apply_model_alias_upsert(
    conn: sqlite3.Connection,
    draft: dict[str, Any],
    decision: dict[str, Any],
    inserted_at: str,
    change_id: str,
    doc: dict[str, Any],
) -> None:
    conn.execute(
        "INSERT INTO model_aliases (alias, actual_model, price_model, enabled, note,"
        " created_at, updated_at, change_id) VALUES (?,?,?,?,?,?,?,?)"
        " ON CONFLICT(alias) DO UPDATE SET actual_model = excluded.actual_model,"
        " price_model = excluded.price_model, enabled = excluded.enabled, note = excluded.note,"
        " updated_at = excluded.updated_at, change_id = excluded.change_id",
        (
            draft["alias"], draft["actual_model"], draft["price_model"] or "",
            1 if draft["enabled"] else 0, draft["note"], inserted_at, inserted_at, change_id,
        ),
    )


def list_model_aliases(
    admin_db: str | None,
    *,
    alias_filter: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    conn = _require_aliases_ready(admin_db)
    try:
        sql = (
            "SELECT alias, actual_model, price_model, enabled, note, created_at, updated_at, change_id"
            " FROM model_aliases"
        )
        params: list[Any] = []
        if alias_filter:
            sql += " WHERE alias = ?"
            params.append(alias_filter)
        sql += " ORDER BY alias"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = [dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]
    finally:
        conn.close()
    result: list[dict[str, Any]] = []
    for row in rows:
        view = _alias_row_view(row)
        if view is not None:
            result.append(view)
    return result
