"""M5.4 价格表（管理库 ADMIN_DB v5）读写编排与 façade。

V1.2 WP0：价格表从登记库迁入管理面独占的管理库(ADMIN_DB) v5。
- 读取/校验/评估/领域写入 handler 已按领域拆到 pricing_price / pricing_fee / pricing_pack / pricing_plan；
- 本文件保留 plan_price_change / apply_price_change 事务编排与 pricing_changes，并重导出全部历史公开名；
- 数据面不读这张表，修改价格不需要重载网关。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

from server.pricing import billing_plans as billing_plans_service
from server.pricing import credit_packs as credit_packs_service
from server.pricing import engine as pricing_engine_service
from server.pricing import fees as pricing_fees_service
from server.core.catalog_schema import (
    ID_RE,
    MAX_NOTE_CHARS,
    MAX_PRICE_MICROS,
    PRICE_COLUMNS,
    PRICE_CURRENCIES,
)
from server.core.db import (
    connect_admin as _connect_admin,
    table_columns as _table_columns,
)
from server.core.timeutil import (
    normalize_rfc3339_utc,
    unix_from_normalized_utc,
    utc_now_iso,
    version_state,
)

from server.pricing.common import (
    ALLOWED_FORMATS,
    BILLING_HOLDING_OPS,
    BILLING_PLAN_OPS,
    ENDPOINT_BINDING_OPS,
    MODEL_ALIAS_OPS,
    CREDIT_LEDGER_OPS,
    CREDIT_PACK_OPS,
    MAX_FEE_JSON_BYTES,
    MAX_PACK_JSON_BYTES,
    MAX_RULE_JSON_BYTES,
    PRICE_CLASS_OPS,
    PRICE_OPS,
    PRICE_RULE_OPS,
    PROVIDER_FEE_OPS,
    PriceDocumentError,
    PricingNotReady,
    _has_control,
    _is_int,
    _is_price_class_op_name,
    _needs_fee_catalog,
    _needs_holding_catalog,
    _needs_ledger_catalog,
    _needs_pack_catalog,
    _needs_plan_catalog,
    _needs_rule_catalog,
    _needs_alias_catalog,
    _needs_binding_catalog,
    _needs_recompute_catalog,
    _needs_settlement_catalog,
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
    RULE_COLUMNS,
    _admin_price_ready,
    _admin_rule_ready,
    _decode_rule_json_row,
    _decorate_rule_rows,
    _load_price_versions,
    _load_rule_versions,
    _price_row_view,
    _registry_unmigrated_prices,
    _require_prices_ready,
    _require_rules_ready,
    _rule_base_price_errors,
    _rule_row_view,
    _scope_owner,
    _shape_price_op,
    _shape_price_rule_op,
    apply_price_publish,
    apply_price_rule_publish,
    eval_price_publish,
    eval_price_rule_publish,
    get_price_rule,
    list_price_rule_versions,
    list_price_rules,
    list_prices,
    price_publish_errors,
    price_rule_publish_errors,
    validate_price_draft,
    validate_price_rule_draft,
)
from server.pricing.fee import (
    FEE_COLUMNS,
    _admin_fee_ready,
    _decode_fee_row,
    _decorate_fee_rows,
    _fee_row_view,
    _load_fee_versions,
    _require_fees_ready,
    _shape_provider_fee_op,
    apply_provider_fee_publish,
    eval_provider_fee_publish,
    get_provider_fee,
    list_provider_fee_versions,
    list_provider_fees,
    provider_fee_publish_errors,
    validate_provider_fee_draft,
)
from server.pricing.pack import (
    LEDGER_COLUMNS,
    PACK_COLUMNS,
    PACK_JSON_FIELDS,
    _admin_ledger_ready,
    _admin_pack_ready,
    _decode_pack_row,
    _decorate_pack_rows,
    _ledger_row_view,
    _load_ledger_entries,
    _load_pack_versions,
    _pack_row_view,
    _require_ledger_ready,
    _require_packs_ready,
    _shape_credit_pack_op,
    _shape_ledger_append_op,
    apply_credit_ledger_append,
    apply_credit_pack_publish,
    credit_pack_publish_errors,
    eval_credit_ledger_append,
    eval_credit_pack_publish,
    get_credit_pack,
    list_credit_ledger,
    list_credit_pack_versions,
    list_credit_packs,
    validate_credit_pack_draft,
    validate_ledger_append_draft,
)
from server.pricing.plan import (
    HOLDING_COLUMNS,
    PLAN_COLUMNS,
    PLAN_JSON_FIELDS,
    _admin_holding_ready,
    _admin_plan_ready,
    _decode_plan_row,
    _decorate_holding_rows,
    _decorate_plan_rows,
    _holding_row_view,
    _load_holding,
    _load_plan_version,
    _load_plan_versions,
    _plan_row_view,
    _require_holdings_ready,
    _require_plans_ready,
    _shape_billing_plan_op,
    _shape_plan_holding_op,
    apply_billing_plan_holding_upsert,
    apply_billing_plan_publish,
    billing_plan_publish_errors,
    eval_billing_plan_holding_upsert,
    eval_billing_plan_publish,
    get_billing_plan,
    get_billing_plan_holding,
    list_billing_plan_holdings,
    list_billing_plan_versions,
    list_billing_plans,
    validate_billing_plan_draft,
    validate_plan_holding_draft,
)
from server.pricing.eval import (
    EVAL_HANDLERS,
    _eval_ops,
)
from server.pricing.price import (
    apply_price_publish,
    apply_price_rule_publish,
    eval_price_publish,
    eval_price_rule_publish,
)
from server.pricing.fee import (
    apply_provider_fee_publish,
    eval_provider_fee_publish,
)
from server.pricing.pack import (
    apply_credit_ledger_append,
    apply_credit_pack_publish,
    eval_credit_ledger_append,
    eval_credit_pack_publish,
)
from server.pricing.plan import (
    apply_billing_plan_holding_upsert,
    apply_billing_plan_publish,
    eval_billing_plan_holding_upsert,
    eval_billing_plan_publish,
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
from server.costing import (
    _admin_recompute_ready,
    apply_cost_recompute_run,
)
from server.settlement import (
    _admin_settlement_ready,
    apply_settlement_generate,
)



APPLY_HANDLERS = {
    "price.publish": apply_price_publish,
    "price_rule.publish": apply_price_rule_publish,
    "provider_fee.publish": apply_provider_fee_publish,
    "credit_pack.publish": apply_credit_pack_publish,
    "credit_ledger.append": apply_credit_ledger_append,
    "billing_plan.publish": apply_billing_plan_publish,
    "billing_plan_holding.upsert": apply_billing_plan_holding_upsert,
    "model_alias.upsert": apply_model_alias_upsert,
    "endpoint_price_binding.upsert": apply_endpoint_price_binding_upsert,
    "endpoint_price_binding.remove": apply_endpoint_price_binding_remove,
    "cost_recompute.run": apply_cost_recompute_run,
    "settlement.generate": apply_settlement_generate,
}


def plan_price_change(
    ops: list[Any], change_id: str, admin_db: str | None, registry_db: str | None,
    usage_db: str | None = None,
) -> tuple[int, dict[str, Any] | None, str | None]:
    code, conn, detail = _ready_or_error(
        admin_db, registry_db,
        need_rules=_needs_rule_catalog(ops), need_fees=_needs_fee_catalog(ops),
        need_packs=_needs_pack_catalog(ops), need_ledger=_needs_ledger_catalog(ops),
        need_plans=_needs_plan_catalog(ops), need_holdings=_needs_holding_catalog(ops),
        need_aliases=_needs_alias_catalog(ops), need_bindings=_needs_binding_catalog(ops),
        need_recompute=_needs_recompute_catalog(ops),
        need_settlement=_needs_settlement_catalog(ops),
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
        if _needs_rule_catalog(ops) and not _admin_rule_ready(conn):
            return 4, None, "管理库还没有计价规则表（price_rules），请确认管理库已升级到 v5。"
        if _needs_fee_catalog(ops) and not _admin_fee_ready(conn):
            return 4, None, "管理库还没有平台费表（provider_fees），请确认管理库已升级到 v5。"
        if _needs_pack_catalog(ops) and not _admin_pack_ready(conn):
            return 4, None, "管理库还没有积分包表（provider_credit_packs），请确认管理库已升级到 v5。"
        if _needs_ledger_catalog(ops) and not _admin_ledger_ready(conn):
            return 4, None, "管理库还没有积分账本表（provider_credit_ledger），请确认管理库已升级到 v5。"
        if _needs_plan_catalog(ops) and not _admin_plan_ready(conn):
            return 4, None, "管理库还没有订阅套餐表（billing_plans），请确认管理库已升级到 v5。"
        if _needs_holding_catalog(ops) and not _admin_holding_ready(conn):
            return 4, None, "管理库还没有套餐持有表（billing_plan_holdings），请确认管理库已升级到 v5。"
        if _needs_alias_catalog(ops) and not _admin_alias_ready(conn):
            return 4, None, "管理库还没有模型别名表（model_aliases），请确认管理库已升级到 v8。"
        if _needs_binding_catalog(ops) and not _admin_binding_ready(conn):
            return 4, None, "管理库还没有接入点价格绑定表（endpoint_price_bindings），请确认管理库已升级到 v8。"
        if _needs_recompute_catalog(ops) and not _admin_recompute_ready(conn):
            return 4, None, "管理库还没有成本重算记录表（cost_recompute_runs），请确认管理库已升级到 v9。"
        if _needs_settlement_catalog(ops) and not _admin_settlement_ready(conn):
            return 4, None, "管理库还没有结算单表（settlement_statements），请确认管理库已升级到 v10。"
        try:
            report, changes, ready = _eval_ops(conn, ops, change_id, registry_db, "apply", usage_db)
        except PriceDocumentError as exc:
            return 2, None, str(exc)
        if not report["ok"]:
            return 2, report, None
        conn.execute("BEGIN IMMEDIATE")
        try:
            # 事务内重算，防止预览之后同一条目被别的请求写入新版本。
            report2, changes2, ready2 = _eval_ops(conn, ops, change_id, registry_db, "apply", usage_db)
            if not report2["ok"]:
                conn.execute("ROLLBACK")
                return 2, report2, None
            inserted_at = utc_now_iso()
            for op_name, draft, decision in ready2:
                handler = APPLY_HANDLERS.get(op_name, apply_billing_plan_holding_upsert)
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
            "exit_code": 3, "changes": [], "errors": ["价格、规则、费用、积分包或套餐版本在预览之后发生变化，请重新预览"], "reload_required": False,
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
