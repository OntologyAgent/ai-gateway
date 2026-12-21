"""pricing 求值分派：EVAL_HANDLERS 注册表与 _eval_ops（从 pricing.py 迁出，pricing.py 继续重导出）。"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from typing import Any

from server.pricing.common import (
    PRICE_CLASS_OPS,
    PriceDocumentError,
)
from server.core.timeutil import utc_now_iso

from server.pricing.price import (
    eval_price_publish,
    eval_price_rule_publish,
)
from server.pricing.fee import eval_provider_fee_publish
from server.pricing.pack import (
    eval_credit_ledger_append,
    eval_credit_pack_publish,
)
from server.pricing.plan import (
    eval_billing_plan_holding_upsert,
    eval_billing_plan_publish,
)
from server.pricing.aliases import eval_model_alias_upsert
from server.pricing.bindings import (
    eval_endpoint_price_binding_remove,
    eval_endpoint_price_binding_upsert,
)
from server.costing import eval_cost_recompute_run
from server.settlement import eval_settlement_generate


EVAL_HANDLERS = {
    "price.publish": eval_price_publish,
    "price_rule.publish": eval_price_rule_publish,
    "provider_fee.publish": eval_provider_fee_publish,
    "credit_pack.publish": eval_credit_pack_publish,
    "credit_ledger.append": eval_credit_ledger_append,
    "billing_plan.publish": eval_billing_plan_publish,
    "billing_plan_holding.upsert": eval_billing_plan_holding_upsert,
    "model_alias.upsert": eval_model_alias_upsert,
    "endpoint_price_binding.upsert": eval_endpoint_price_binding_upsert,
    "endpoint_price_binding.remove": eval_endpoint_price_binding_remove,
    "cost_recompute.run": eval_cost_recompute_run,
    "settlement.generate": eval_settlement_generate,
}


def _eval_ops(
    conn: sqlite3.Connection,
    ops: list[Any],
    change_id: str,
    registry_db: str | None,
    mode: str,
    usage_db: str | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[tuple[str, dict[str, Any], dict[str, Any]]]]:
    """按 handler 注册表逐条评估写操作；错误顺序、changes/ready 与事务由调用方保持不变。"""
    errors: list[str] = []
    changes: list[dict[str, Any]] = []
    ready: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    pending_prices: dict[str, dict[str, Any]] = {}
    pending_plans: dict[tuple[str, int], dict[str, Any]] = {}
    seen_targets: set[tuple[str, str]] = set()
    now_iso = utc_now_iso()
    state = SimpleNamespace(
        conn=conn, errors=errors, changes=changes, ready=ready,
        seen_targets=seen_targets, pending_prices=pending_prices, pending_plans=pending_plans,
        change_id=change_id, registry_db=registry_db, usage_db=usage_db, now_iso=now_iso,
    )
    for raw in ops:
        if not isinstance(raw, dict):
            raise PriceDocumentError("变更操作必须是对象")
        op_name = raw.get("op")
        if op_name not in PRICE_CLASS_OPS:
            raise PriceDocumentError(f"未知操作：{op_name}")
        handler = EVAL_HANDLERS.get(op_name, eval_billing_plan_holding_upsert)
        handler(raw, state)
    ok = not errors
    report = {
        "ok": ok,
        "mode": mode,
        "change_id": change_id,
        "replayed": False,
        "exit_code": 0 if ok else 2,
        "changes": changes,
        "errors": errors,
        "reload_required": False,
    }
    return report, changes, ready
