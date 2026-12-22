"""M5.4 价格表（管理库 ADMIN_DB v5）读写编排与 façade。

- 读取 / 校验 / 写入模型基础价格、模型别名与接入点绑价；
- 本文件保留 plan_price_change / apply_price_change 事务编排与 pricing_changes；
- 数据面不读这张表，修改价格不需要重载网关。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

from server.core.catalog_schema import (
    MAX_NOTE_CHARS,
    MAX_PRICE_MICROS,
    PRICE_COLUMNS,
    PRICE_CURRENCIES,
)
from server.core.db import connect_admin as _connect_admin
from server.core.db import table_columns as _table_columns
from server.core.timeutil import normalize_rfc3339_utc, utc_now_iso, version_state
from server.pricing.common import (
    ALLOWED_FORMATS,
    ENDPOINT_BINDING_OPS,
    MODEL_ALIAS_OPS,
    PRICE_CLASS_OPS,
    PRICE_OPS,
    PriceDocumentError,
    PricingNotReady,
    _has_control,
    _is_int,
    _is_price_class_op_name,
    _needs_alias_catalog,
    _needs_binding_catalog,
    _normalize_currency,
    _note_error,
    _provider_exists,
    _provider_names,
    _ready_or_error,
    _scope_text,
    _time_unix,
    _valid_id,
    has_price_ops,
    is_price_only_ops,
    normalize_price_time,
)
from server.pricing.price import (
    MIGRATE_HINT,
    _admin_price_ready,
    _load_price_versions,
    _price_row_view,
    _registry_unmigrated_prices,
    _require_prices_ready,
    _scope_owner,
    _shape_price_op,
    apply_price_publish,
    eval_price_publish,
    list_prices,
    price_publish_errors,
    validate_price_draft,
)
from server.pricing.aliases import (
    _admin_alias_ready,
    apply_model_alias_upsert,
    eval_model_alias_upsert,
    list_model_aliases,
)
from server.pricing.bindings import (
    _admin_binding_ready,
    apply_endpoint_price_binding_remove,
    apply_endpoint_price_binding_upsert,
    eval_endpoint_price_binding_remove,
    eval_endpoint_price_binding_upsert,
    list_endpoint_bindings,
    registry_available as binding_registry_available,
)
from server.pricing.eval import EVAL_HANDLERS, _eval_ops

APPLY_HANDLERS = {
    "price.publish": apply_price_publish,
    "model_alias.upsert": apply_model_alias_upsert,
    "endpoint_price_binding.upsert": apply_endpoint_price_binding_upsert,
    "endpoint_price_binding.remove": apply_endpoint_price_binding_remove,
}


def plan_price_change(
    ops: list[Any], change_id: str, admin_db: str | None, registry_db: str | None,
    usage_db: str | None = None,
) -> tuple[int, dict[str, Any] | None, str | None]:
    code, conn, detail = _ready_or_error(
        admin_db, registry_db,
        need_aliases=_needs_alias_catalog(ops), need_bindings=_needs_binding_catalog(ops),
    )
    if conn is None:
        if code == 2:
            report = {
                "ok": False, "mode": "plan", "change_id": change_id, "replayed": False,
                "exit_code": 2, "changes": [], "errors": [str(detail)], "reload_required": False,
            }
            return 2, report, None
        return code, None, detail
    try:
        try:
            report, _changes, _ready = _eval_ops(conn, ops, change_id, registry_db, "plan", usage_db)
        except PriceDocumentError as exc:
            return 2, None, str(exc)
        except sqlite3.Error:
            return 4, None, "admin_db_unavailable"
    finally:
        conn.close()
    return report["exit_code"], report, None


def apply_price_change(
    doc: dict[str, Any], admin_db: str | None, registry_db: str | None,
    usage_db: str | None = None,
) -> tuple[int, dict[str, Any] | None, str | None]:
    change_id = str(doc.get("change_id") or "")
    ops = doc.get("ops") if isinstance(doc.get("ops"), list) else []
    conn = _connect_admin(admin_db, readonly=False)
    if conn is None:
        return 4, None, "admin_db_unavailable"
    try:
        if not _admin_price_ready(conn):
            return 4, None, "管理库还没有价格表（model_prices），请确认管理库已升级到 v5。"
        if _needs_alias_catalog(ops) and not _admin_alias_ready(conn):
            return 4, None, "管理库还没有模型别名表（model_aliases），请确认管理库已升级到 v8。"
        if _needs_binding_catalog(ops) and not _admin_binding_ready(conn):
            return 4, None, "管理库还没有接入点价格绑定表（endpoint_price_bindings），请确认管理库已升级到 v8。"
        try:
            report, changes, ready = _eval_ops(conn, ops, change_id, registry_db, "apply", usage_db)
        except PriceDocumentError as exc:
            return 2, None, str(exc)
        if not report["ok"]:
            return 2, report, None
        conn.execute("BEGIN IMMEDIATE")
        try:
            report2, changes2, ready2 = _eval_ops(conn, ops, change_id, registry_db, "apply", usage_db)
            if not report2["ok"]:
                conn.execute("ROLLBACK")
                return 2, report2, None
            inserted_at = utc_now_iso()
            for op_name, draft, decision in ready2:
                handler = APPLY_HANDLERS.get(op_name)
                if handler is None:
                    raise PriceDocumentError(f"未知操作：{op_name}")
                handler(conn, draft, decision, inserted_at, change_id, doc)
            payload = json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
            payload_hash = hashlib.sha256(payload).hexdigest()
            conn.execute(
                "INSERT OR REPLACE INTO pricing_changes (change_id, payload_sha256, ts, actor, source_ip,"
                " reason, ops_json, result, category, scope, detail, changes_json)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    change_id, payload_hash, inserted_at, str(doc.get("actor") or "admin"),
                    str(doc.get("source_ip") or ""), str(doc.get("reason") or ""),
                    json.dumps(ops, ensure_ascii=False), "applied", "price", None, "",
                    json.dumps(changes2, ensure_ascii=False),
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        return 0, report2, None
    except sqlite3.IntegrityError:
        return 3, {
            "ok": False, "mode": "apply", "change_id": change_id, "replayed": False,
            "exit_code": 3, "changes": [], "errors": ["价格版本在预览之后发生变化，请重新预览"], "reload_required": False,
        }, None
    except sqlite3.Error:
        return 4, None, "admin_db_unavailable"
    finally:
        conn.close()


def pricing_changes(admin_db: str | None, limit: int = 50) -> list[dict[str, Any]]:
    """读 pricing_changes，转换成与登记库 admin_changes 相同形状供变更记录页合并。"""
    if not admin_db or not Path(admin_db).exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{admin_db}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            if not _table_columns(conn, "pricing_changes"):
                return []
            rows = [
                dict(row)
                for row in conn.execute(
                    "SELECT change_id, ts, actor, source_ip, reason, result, ops_json,"
                    " category, scope, detail, changes_json"
                    " FROM pricing_changes ORDER BY ts DESC, rowid DESC LIMIT ?",
                    (max(1, min(int(limit), 200)),),
                ).fetchall()
            ]
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    for row in rows:
        try:
            row["ops"] = json.loads(row.pop("ops_json") or "[]")
        except ValueError:
            row["ops"] = []
        scope = row.get("scope")
        row["scope"] = None if scope is None else [item for item in str(scope).split(",") if item]
        try:
            row["changes"] = json.loads(row.pop("changes_json") or "[]")
        except ValueError:
            row["changes"] = []
        row.setdefault("category", "price")
        row.setdefault("detail", "")
        row["source"] = "pricing_changes"
    return rows
