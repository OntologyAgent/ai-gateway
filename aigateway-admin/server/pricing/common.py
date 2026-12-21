"""pricing 共用基础：异常、常量、校验原语与提供方名映射（从 pricing.py 迁出，pricing.py 继续重导出）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any
from unicodedata import category

from server.pricing import credit_packs as credit_packs_service
from server.pricing import fees as pricing_fees_service
from server.core.catalog_schema import (
    ID_RE,
    MAX_NOTE_CHARS,
)
from server.core.db import connect_admin as _connect_admin
from server.core.timeutil import (
    normalize_rfc3339_utc,
    unix_from_normalized_utc,
)


class PricingNotReady(Exception):
    """管理库未配置 / 未迁移到 v5 / 旧登记库价格表尚未迁入。"""


class PriceDocumentError(Exception):
    """变更文档形状不合法（缺字段、字段类型不对或操作不支持）。"""


normalize_price_time = normalize_rfc3339_utc


_time_unix = unix_from_normalized_utc


ALLOWED_FORMATS = ("anthropic_messages", "openai_chat", "openai_responses")


PRICE_OPS = frozenset({"price.publish"})


PRICE_RULE_OPS = frozenset({"price_rule.publish"})


PROVIDER_FEE_OPS = frozenset({"provider_fee.publish"})


CREDIT_PACK_OPS = frozenset({"credit_pack.publish"})


CREDIT_LEDGER_OPS = frozenset({"credit_ledger.append"})


BILLING_PLAN_OPS = frozenset({"billing_plan.publish"})


BILLING_HOLDING_OPS = frozenset({"billing_plan_holding.upsert"})


MODEL_ALIAS_OPS = frozenset({"model_alias.upsert"})


ENDPOINT_BINDING_OPS = frozenset({
    "endpoint_price_binding.upsert",
    "endpoint_price_binding.remove",
})


COST_RECOMPUTE_OPS = frozenset({"cost_recompute.run"})


SETTLEMENT_OPS = frozenset({"settlement.generate"})


PRICE_CLASS_OPS = (
    PRICE_OPS | PRICE_RULE_OPS | PROVIDER_FEE_OPS | CREDIT_PACK_OPS
    | CREDIT_LEDGER_OPS | BILLING_PLAN_OPS | BILLING_HOLDING_OPS
    | MODEL_ALIAS_OPS | ENDPOINT_BINDING_OPS | COST_RECOMPUTE_OPS | SETTLEMENT_OPS
)


MAX_RULE_JSON_BYTES = 64 * 1024


MAX_FEE_JSON_BYTES = pricing_fees_service.MAX_FEE_JSON_BYTES


MAX_PACK_JSON_BYTES = credit_packs_service.MAX_JSON_BYTES


def _valid_id(value: Any) -> bool:
    return isinstance(value, str) and bool(ID_RE.match(value))


def _normalize_currency(raw: str) -> str:
    text = raw.strip().upper()
    return text or "USD"


def _has_control(text: str) -> bool:
    return any(category(ch) == "Cc" for ch in text)


def _note_error(note: Any) -> str | None:
    if note is None:
        return None
    if not isinstance(note, str):
        return "备注必须是文本"
    if len(note) > MAX_NOTE_CHARS:
        return f"备注最长 {MAX_NOTE_CHARS} 字：{len(note)}"
    if _has_control(note):
        return "备注里不能有控制字符"
    return None


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _scope_text(provider_id: str, model: str, native_format: str, currency: str) -> str:
    return (
        f"服务商 {provider_id or '通用'} / 模型 {model} / "
        f"协议面 {native_format or '不限'} / 币种 {currency}"
    )


def _provider_names(registry_db: str | None) -> dict[str, str]:
    if not registry_db or not Path(registry_db).exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{registry_db}?mode=ro", uri=True, timeout=5)
        try:
            return {str(row[0]): str(row[1]) for row in conn.execute("SELECT id, name FROM providers")}
        finally:
            conn.close()
    except sqlite3.Error:
        return {}


def _provider_exists(registry_db: str | None, provider_id: str) -> bool:
    if not provider_id:
        return True
    if not registry_db or not Path(registry_db).exists():
        return False
    try:
        conn = sqlite3.connect(f"file:{registry_db}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute("SELECT 1 FROM providers WHERE id = ? LIMIT 1", (provider_id,)).fetchone()
            return row is not None
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def _pricing():
    """延迟取 server.pricing，供 _ready_or_error 调用领域 ready 助手并保留 patch 点。"""
    from server.pricing import service as pricing

    return pricing



def _needs_rule_catalog(ops: list[Any]) -> bool:
    for op in ops:
        if isinstance(op, dict):
            name = str(op.get("op") or "")
            if name in PRICE_RULE_OPS or name.startswith("price_rule."):
                return True
    return False


def _needs_fee_catalog(ops: list[Any]) -> bool:
    for op in ops:
        if isinstance(op, dict):
            name = str(op.get("op") or "")
            if name in PROVIDER_FEE_OPS or name.startswith("provider_fee."):
                return True
    return False


def _needs_pack_catalog(ops: list[Any]) -> bool:
    for op in ops:
        if isinstance(op, dict):
            name = str(op.get("op") or "")
            if name in CREDIT_PACK_OPS or name.startswith("credit_pack."):
                return True
    return False


def _needs_ledger_catalog(ops: list[Any]) -> bool:
    for op in ops:
        if isinstance(op, dict):
            name = str(op.get("op") or "")
            if name in CREDIT_LEDGER_OPS or name.startswith("credit_ledger."):
                return True
    return False


def _needs_plan_catalog(ops: list[Any]) -> bool:
    for op in ops:
        if isinstance(op, dict):
            name = str(op.get("op") or "")
            if name in BILLING_PLAN_OPS or name.startswith(("billing_plan.", "billing_plan_holding.")):
                return True
    return False


def _needs_holding_catalog(ops: list[Any]) -> bool:
    for op in ops:
        if isinstance(op, dict):
            name = str(op.get("op") or "")
            if name in BILLING_HOLDING_OPS or name.startswith("billing_plan_holding."):
                return True
    return False


def _needs_alias_catalog(ops: list[Any]) -> bool:
    for op in ops:
        if isinstance(op, dict):
            name = str(op.get("op") or "")
            if name in MODEL_ALIAS_OPS or name.startswith("model_alias."):
                return True
    return False


def _needs_binding_catalog(ops: list[Any]) -> bool:
    for op in ops:
        if isinstance(op, dict):
            name = str(op.get("op") or "")
            if name in ENDPOINT_BINDING_OPS or name.startswith("endpoint_price_binding."):
                return True
    return False


def _needs_recompute_catalog(ops: list[Any]) -> bool:
    for op in ops:
        if isinstance(op, dict):
            name = str(op.get("op") or "")
            if name in COST_RECOMPUTE_OPS or name.startswith("cost_recompute."):
                return True
    return False


def _needs_settlement_catalog(ops: list[Any]) -> bool:
    for op in ops:
        if isinstance(op, dict):
            name = str(op.get("op") or "")
            if name in SETTLEMENT_OPS or name.startswith("settlement."):
                return True
    return False


def _ready_or_error(
    admin_db: str | None,
    registry_db: str | None,
    *,
    need_rules: bool = False,
    need_fees: bool = False,
    need_packs: bool = False,
    need_ledger: bool = False,
    need_plans: bool = False,
    need_holdings: bool = False,
    need_aliases: bool = False,
    need_bindings: bool = False,
    need_recompute: bool = False,
    need_settlement: bool = False,
) -> tuple[int, dict[str, Any] | None, str | None]:
    p = _pricing()
    try:
        conn = _connect_admin(admin_db, readonly=False)
    except sqlite3.Error:
        conn = None
    if conn is None:
        return 4, None, "admin_db_unavailable"
    try:
        if not p._admin_price_ready(conn):
            conn.close()
            return 4, None, "管理库还没有价格表（model_prices），请确认管理库已升级到 v5。"
        if need_rules and not p._admin_rule_ready(conn):
            conn.close()
            return 4, None, "管理库还没有计价规则表（price_rules），请确认管理库已升级到 v5。"
        if need_fees and not p._admin_fee_ready(conn):
            conn.close()
            return 4, None, "管理库还没有平台费表（provider_fees），请确认管理库已升级到 v5。"
        if need_packs and not p._admin_pack_ready(conn):
            conn.close()
            return 4, None, "管理库还没有积分包表（provider_credit_packs），请确认管理库已升级到 v5。"
        if need_ledger and not p._admin_ledger_ready(conn):
            conn.close()
            return 4, None, "管理库还没有积分账本表（provider_credit_ledger），请确认管理库已升级到 v5。"
        if need_plans and not p._admin_plan_ready(conn):
            conn.close()
            return 4, None, "管理库还没有订阅套餐表（billing_plans），请确认管理库已升级到 v5。"
        if need_holdings and not p._admin_holding_ready(conn):
            conn.close()
            return 4, None, "管理库还没有套餐持有表（billing_plan_holdings），请确认管理库已升级到 v5。"
        if need_aliases and not p._admin_alias_ready(conn):
            conn.close()
            return 4, None, "管理库还没有模型别名表（model_aliases），请确认管理库已升级到 v8。"
        if need_bindings and not p._admin_binding_ready(conn):
            conn.close()
            return 4, None, "管理库还没有接入点价格绑定表（endpoint_price_bindings），请确认管理库已升级到 v8。"
        if need_recompute and not p._admin_recompute_ready(conn):
            conn.close()
            return 4, None, "管理库还没有成本重算记录表（cost_recompute_runs），请确认管理库已升级到 v9。"
        if need_settlement and not p._admin_settlement_ready(conn):
            conn.close()
            return 4, None, "管理库还没有结算单表（settlement_statements），请确认管理库已升级到 v10。"
        count = int(conn.execute("SELECT COUNT(*) FROM model_prices").fetchone()[0])
        if count == 0 and p._registry_unmigrated_prices(registry_db):
            return 2, None, (
                "价格表尚未迁入管理库：登记库仍有价格数据。请先运行 "
                f"{p.MIGRATE_HINT}，再运行 admin migrate --registry <登记库路径>。"
            )
    except sqlite3.Error:
        conn.close()
        return 4, None, "admin_db_unavailable"
    return 0, conn, None


def _is_price_class_op_name(value: str) -> bool:
    return value in PRICE_CLASS_OPS or value.startswith(("price.", "price_rule.", "provider_fee.", "credit_pack.", "credit_ledger.", "billing_plan.", "billing_plan_holding.", "model_alias.", "endpoint_price_binding.", "cost_recompute.", "settlement."))


def has_price_ops(ops: list[Any]) -> bool:
    return any(
        isinstance(op, dict) and _is_price_class_op_name(str(op.get("op") or ""))
        for op in ops
    )


def is_price_only_ops(ops: list[Any]) -> bool:
    return bool(ops) and all(
        isinstance(op, dict) and _is_price_class_op_name(str(op.get("op") or ""))
        for op in ops
    )
