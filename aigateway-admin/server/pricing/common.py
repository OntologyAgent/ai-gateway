"""pricing 共用基础：异常、常量、校验原语与提供方名映射。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any
from unicodedata import category

from server.core.catalog_schema import ID_RE, MAX_NOTE_CHARS
from server.core.db import connect_admin as _connect_admin
from server.core.timeutil import normalize_rfc3339_utc, unix_from_normalized_utc


class PricingNotReady(Exception):
    """管理库未配置 / 未迁移到 v5 / 旧登记库价格表尚未迁入。"""


class PriceDocumentError(Exception):
    """变更文档形状不合法（缺字段、字段类型不对或操作不支持）。"""


normalize_price_time = normalize_rfc3339_utc
_time_unix = unix_from_normalized_utc
ALLOWED_FORMATS = ("anthropic_messages", "openai_chat", "openai_responses")

PRICE_OPS = frozenset({"price.publish"})
MODEL_ALIAS_OPS = frozenset({"model_alias.upsert"})
ENDPOINT_BINDING_OPS = frozenset({
    "endpoint_price_binding.upsert",
    "endpoint_price_binding.remove",
})
PRICE_CLASS_OPS = PRICE_OPS | MODEL_ALIAS_OPS | ENDPOINT_BINDING_OPS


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


def _ready_or_error(
    admin_db: str | None,
    registry_db: str | None,
    *,
    need_aliases: bool = False,
    need_bindings: bool = False,
) -> tuple[int, sqlite3.Connection | None, str | None]:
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
        if need_aliases and not p._admin_alias_ready(conn):
            conn.close()
            return 4, None, "管理库还没有模型别名表（model_aliases），请确认管理库已升级到 v8。"
        if need_bindings and not p._admin_binding_ready(conn):
            conn.close()
            return 4, None, "管理库还没有接入点价格绑定表（endpoint_price_bindings），请确认管理库已升级到 v8。"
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
    return value in PRICE_CLASS_OPS or value.startswith(("price.", "model_alias.", "endpoint_price_binding."))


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
