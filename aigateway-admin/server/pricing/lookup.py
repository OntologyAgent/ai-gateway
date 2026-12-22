"""统一判价入口（V1.1 阶段 2）：模型别名、接入点绑价与生效期版本选择。

判价顺序：
1. 先按原始模型名查启用的模型别名，得到实际模型与计价模型；
2. 请求带 endpoint_id 且该接入点有绑定价条目时，取该条目在事件时间生效的版本；
3. 否则在计价模型下按 服务商+协议面 > 服务商 > 协议面 > 通用 的分数匹配生效版本；
4. 都查不到返回 None 并给出 trace（未计价原因）。

本模块只读，不写库、不访问网络；连接由调用方提供或在 PriceLookup.load 内打开后立即关闭。
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

from server.core.db import connect_admin as _connect_admin
from server.core.db import table_columns as _table_columns
from server.core.timeutil import normalize_rfc3339_utc, unix_from_normalized_utc

MODEL_ALIAS_COLUMNS = (
    "alias", "actual_model", "price_model", "enabled", "note",
    "created_at", "updated_at", "change_id",
)

ENDPOINT_BINDING_COLUMNS = (
    "endpoint_id", "price_id", "note", "created_at", "updated_at", "change_id",
)


def _int_value(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _price_view(raw: dict[str, Any]) -> dict[str, Any]:
    """把 model_prices 行补齐成统一形状；旧库缺列时按安全默认值处理。"""
    cache_write = raw.get("cache_write_price_micros")
    return {
        "id": str(raw.get("id") or ""),
        "version": _int_value(raw.get("version"), 0),
        "provider_id": str(raw.get("provider_id") or ""),
        "model": str(raw.get("model") or ""),
        "native_format": str(raw.get("native_format") or ""),
        "currency": str(raw.get("currency") or "USD"),
        "input_price_micros": _int_value(raw.get("input_price_micros"), 0),
        "output_price_micros": _int_value(raw.get("output_price_micros"), 0),
        "cache_read_price_micros": _int_value(raw.get("cache_read_price_micros"), 0),
        "cache_write_price_micros": (
            None if cache_write is None else _int_value(cache_write, 0)
        ),
        "effective_from": raw.get("effective_from"),
        "effective_to": raw.get("effective_to"),
        "note": raw.get("note"),
        "created_at": raw.get("created_at"),
        "change_id": raw.get("change_id"),
    }


def _active_at(row: dict[str, Any], ts_unix: int, has_effective: bool) -> bool:
    if not has_effective:
        return True
    start_text = normalize_rfc3339_utc(row.get("effective_from"))
    if start_text is None:
        return False
    start = unix_from_normalized_utc(start_text)
    if start is None or start > ts_unix:
        return False
    end_raw = row.get("effective_to")
    if not end_raw:
        return True
    end_text = normalize_rfc3339_utc(end_raw)
    if end_text is None:
        return False
    end = unix_from_normalized_utc(end_text)
    return end is not None and ts_unix < end


def _start_unix(row: dict[str, Any], has_effective: bool) -> int:
    if not has_effective:
        return 0
    start_text = normalize_rfc3339_utc(row.get("effective_from"))
    if start_text is None:
        return 0
    return unix_from_normalized_utc(start_text) or 0


def load_registry_usage_context(registry_db: str | None) -> tuple[dict[str, dict[str, str]], set[str]]:
    """加载登记库接入点元数据：endpoint_id -> provider_id / native_format，以及已知 providers.id。"""
    endpoints: dict[str, dict[str, str]] = {}
    provider_ids: set[str] = set()
    if not registry_db or not Path(registry_db).exists():
        return endpoints, provider_ids
    try:
        conn = sqlite3.connect(f"file:{registry_db}?mode=ro", uri=True, timeout=5)
        try:
            if {"id"}.issubset(_table_columns(conn, "providers")):
                provider_ids = {str(row[0]) for row in conn.execute("SELECT id FROM providers").fetchall() if row[0] is not None}
            ep_cols = _table_columns(conn, "endpoints")
            if {"id"}.issubset(ep_cols):
                provider_expr = "provider_id" if "provider_id" in ep_cols else "''"
                format_expr = "native_format" if "native_format" in ep_cols else "''"
                rows = conn.execute(
                    f"SELECT id, {provider_expr}, {format_expr} FROM endpoints"
                ).fetchall()
                for row in rows:
                    endpoints[str(row[0])] = {
                        "provider_id": str(row[1] or ""),
                        "native_format": str(row[2] or ""),
                    }
        finally:
            conn.close()
    except sqlite3.Error:
        return {}, set()
    return endpoints, provider_ids


def resolve_usage_provider(
    endpoints: dict[str, dict[str, str]],
    provider_ids: set[str],
    endpoint_id: str | None,
    provider_raw: Any,
) -> tuple[str | None, str | None]:
    """把用量事件里保留的上游主机名归回登记库 provider_id / 协议面。

    网关用量事件的 provider 是实际上游主机名；价格表的 provider_id 是登记库服务商 ID。
    有 endpoint_id 时优先用接入点映射；否则仅当原值本身就是已知 provider_id 才沿用，
    上游主机名按服务商未知处理，让统一判价走模型兜底。
    """
    meta = endpoints.get(str(endpoint_id or ""))
    if meta is not None:
        pid = str(meta.get("provider_id") or "")
        fmt = str(meta.get("native_format") or "") or None
        if pid:
            return pid, fmt
    raw = str(provider_raw or "")
    if raw and (not provider_ids or raw in provider_ids):
        return raw, None
    return None, None


class PriceLookup:
    """一次加载别名、绑定与价格版本，在给定事件时间下解析价格条目。"""

    def __init__(self, conn: sqlite3.Connection | None, ts_unix: int | None = None) -> None:
        self.ts_unix = int(time.time()) if ts_unix is None else int(ts_unix)
        self.aliases: dict[str, dict[str, Any]] = {}
        self.bindings: dict[str, dict[str, Any]] = {}
        self._by_id: dict[str, list[dict[str, Any]]] = {}
        self._by_model: dict[str, list[dict[str, Any]]] = {}
        self.has_effective_from = True
        if conn is not None:
            self._load(conn)

    @classmethod
    def load(cls, admin_db: str | None, ts_unix: int | None = None) -> "PriceLookup":
        conn = _connect_admin(admin_db, readonly=True)
        if conn is None:
            return cls(None, ts_unix)
        try:
            return cls(conn, ts_unix)
        except sqlite3.Error:
            return cls(None, ts_unix)
        finally:
            conn.close()

    def _load(self, conn: sqlite3.Connection) -> None:
        alias_cols = _table_columns(conn, "model_aliases")
        if {"alias", "actual_model"}.issubset(alias_cols):
            try:
                rows = conn.execute("SELECT * FROM model_aliases").fetchall()
            except sqlite3.Error:
                rows = []
            for raw in rows:
                row = dict(raw)
                if not bool(row.get("enabled", 1)):
                    continue
                alias = str(row.get("alias") or "")
                actual = str(row.get("actual_model") or "")
                if not alias or not actual:
                    continue
                self.aliases[alias] = {
                    "alias": alias,
                    "actual_model": actual,
                    "price_model": str(row.get("price_model") or ""),
                }

        binding_cols = _table_columns(conn, "endpoint_price_bindings")
        if {"endpoint_id", "price_id"}.issubset(binding_cols):
            try:
                rows = conn.execute("SELECT * FROM endpoint_price_bindings").fetchall()
            except sqlite3.Error:
                rows = []
            for raw in rows:
                row = dict(raw)
                endpoint_id = str(row.get("endpoint_id") or "")
                price_id = str(row.get("price_id") or "")
                if endpoint_id and price_id:
                    self.bindings[endpoint_id] = {"endpoint_id": endpoint_id, "price_id": price_id}

        price_cols = _table_columns(conn, "model_prices")
        self.has_effective_from = "effective_from" in price_cols
        if not {"id", "model"}.issubset(price_cols):
            return
        try:
            rows = conn.execute("SELECT * FROM model_prices").fetchall()
        except sqlite3.Error:
            rows = []
        for raw in rows:
            price = _price_view(dict(raw))
            if not price["id"] or not price["model"]:
                continue
            self._by_id.setdefault(price["id"], []).append(price)
            self._by_model.setdefault(price["model"], []).append(price)

    def resolve_with_trace(
        self,
        model: str,
        *,
        provider_id: str | None = "",
        native_format: str | None = "",
        endpoint_id: str = "",
    ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        requested = str(model or "")
        provider_unknown = provider_id is None
        format_unknown = native_format is None
        provider = str(provider_id or "")
        fmt = str(native_format or "")
        ep = str(endpoint_id or "")

        alias_row = self.aliases.get(requested)
        if alias_row is not None:
            actual_model = alias_row["actual_model"]
            price_model = alias_row["price_model"] or actual_model
            alias_applied = True
        else:
            actual_model = requested
            price_model = requested
            alias_applied = False

        match: dict[str, Any] = {
            "requested_model": requested,
            "actual_model": actual_model,
            "price_model": price_model,
            "alias_applied": alias_applied,
            "endpoint_id": ep,
            "criterion": "unpriced",
        }

        binding = self.bindings.get(ep) if ep else None
        if binding is not None:
            bound_id = binding["price_id"]
            match["bound_price_id"] = bound_id
            bound_rows = self._by_id.get(bound_id, [])
            active_bound = [
                row for row in bound_rows
                if _active_at(row, self.ts_unix, self.has_effective_from)
            ]
            if not bound_rows:
                match["binding_miss"] = "missing_price"
            elif not active_bound:
                match["binding_miss"] = "not_effective_at_ts"
            else:
                chosen = sorted(
                    active_bound,
                    key=lambda row: (
                        _start_unix(row, self.has_effective_from),
                        int(row.get("version") or 0),
                        str(row.get("id") or ""),
                    ),
                )[-1]
                match["criterion"] = "endpoint_binding"
                return dict(chosen), match

        scored: list[tuple[int, int, int, str, bool, bool, dict[str, Any]]] = []
        for row in self._by_model.get(price_model, []):
            if not _active_at(row, self.ts_unix, self.has_effective_from):
                continue
            row_provider = str(row.get("provider_id") or "")
            row_format = str(row.get("native_format") or "")
            if not provider_unknown and row_provider not in (provider, ""):
                continue
            if not format_unknown and row_format not in (fmt, ""):
                continue
            matched_provider = (not provider_unknown) and bool(provider) and row_provider == provider
            matched_format = (not format_unknown) and bool(fmt) and row_format == fmt
            score = (2 if matched_provider else 0) + (1 if matched_format else 0)
            scored.append((
                score,
                _start_unix(row, self.has_effective_from),
                int(row.get("version") or 0),
                str(row.get("id") or ""),
                matched_provider,
                matched_format,
                row,
            ))
        if not scored:
            return None, match
        scored.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
        *_, matched_provider, matched_format, chosen = scored[-1]
        if matched_provider and matched_format:
            criterion = "provider_model_format"
        elif matched_provider:
            criterion = "provider_model"
        elif matched_format:
            criterion = "model_format"
        else:
            criterion = "model"
        match["criterion"] = criterion
        return dict(chosen), match

    def resolve(
        self,
        model: str,
        *,
        provider_id: str | None = "",
        native_format: str | None = "",
        endpoint_id: str = "",
    ) -> dict[str, Any] | None:
        price, _match = self.resolve_with_trace(
            model, provider_id=provider_id, native_format=native_format, endpoint_id=endpoint_id,
        )
        return price
