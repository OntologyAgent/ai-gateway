"""管理面上游余额 / 额度快照存储、保留清理与历史趋势聚合（管理库 v13）。

写入只发生在管理面拿到网关真实上游结果时；缓存命中、unsupported 与参数错误不写。
快照 payload 只保存规范化后的余额项与额度池白名单字段，不保存上游原文、地址或密钥。
"""

from __future__ import annotations

import json
import logging
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

RETENTION_DAYS = 90
MAX_PER_PROVIDER = 2000

RANGE_DAYS: dict[str, int] = {"7d": 7, "30d": 30, "90d": 90}
DEFAULT_RANGE = "30d"
DEFAULT_LIMIT = 200
MIN_LIMIT = 1
MAX_LIMIT = 500

BALANCE_ITEM_FIELDS = (
    "type", "currency", "remaining", "total", "used", "granted",
    "topped_up", "unlimited", "available", "components",
)
QUOTA_POOL_FIELDS = (
    "id", "window", "unit", "limit", "used", "remaining",
    "reset_at", "unlimited", "state",
)
COMPONENT_FIELDS = ("name", "amount")

_LOGGER = logging.getLogger("aigateway.admin")


class BalanceHistoryNotReady(Exception):
    """管理库缺失快照表、打不开或读库失败。"""

    code = "balance_history_not_ready"


class BalanceHistoryValidationError(ValueError):
    """历史查询参数（range / limit）不合法。"""

    code = "invalid_history_query"


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_utc_iso(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text[-1] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    try:
        parsed = parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None
    if parsed.year < 1970:
        return None
    return _format_utc(parsed)


def _text_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _project(source: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {field: source[field] for field in fields if field in source}


def _canonical_components(raw: Any) -> list[dict[str, Any]] | None:
    if not isinstance(raw, list):
        return None
    components = []
    for item in raw:
        if isinstance(item, dict):
            components.append(_project(item, COMPONENT_FIELDS))
    return components


def _canonical_payload(response: dict[str, Any]) -> dict[str, Any]:
    """把网关成功结果裁剪为 `{balance, quota}` 白名单结构。"""
    balance = response.get("balance")
    raw_items = balance.get("items") if isinstance(balance, dict) else None
    items = []
    for item in raw_items if isinstance(raw_items, list) else []:
        if not isinstance(item, dict):
            continue
        cleaned = _project(item, BALANCE_ITEM_FIELDS)
        if "components" in cleaned:
            components = _canonical_components(cleaned["components"])
            if components is None:
                cleaned.pop("components")
            else:
                cleaned["components"] = components
        items.append(cleaned)

    quota = response.get("quota")
    raw_pools = quota.get("pools") if isinstance(quota, dict) else None
    pools = []
    for pool in raw_pools if isinstance(raw_pools, list) else []:
        if isinstance(pool, dict):
            pools.append(_project(pool, QUOTA_POOL_FIELDS))

    return {"balance": {"items": items}, "quota": {"pools": pools}}


def _extract_error_code(response: dict[str, Any]) -> str | None:
    for key in ("error_code", "error", "reason"):
        value = response.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _open_write(admin_db: Any) -> tuple[sqlite3.Connection | None, bool]:
    if isinstance(admin_db, sqlite3.Connection):
        try:
            admin_db.execute("PRAGMA busy_timeout=5000")
        except sqlite3.Error:
            pass
        return admin_db, False
    if not admin_db:
        return None, False
    path = Path(admin_db)
    if not path.exists():
        return None, False
    try:
        conn = sqlite3.connect(str(path), timeout=5, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error:
        return None, False
    return conn, True


def _open_read(admin_db: Any) -> tuple[sqlite3.Connection, bool]:
    if isinstance(admin_db, sqlite3.Connection):
        return admin_db, False
    if not admin_db:
        raise BalanceHistoryNotReady("管理库没有配置。")
    path = Path(admin_db)
    if not path.exists():
        raise BalanceHistoryNotReady("管理库文件不存在。")
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error as exc:
        raise BalanceHistoryNotReady("管理库打不开：" + type(exc).__name__) from exc
    return conn, True


@contextmanager
def _write_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    nested = conn.in_transaction
    if nested:
        conn.execute("SAVEPOINT balance_history_write")
    else:
        conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except Exception:
        try:
            if nested:
                conn.execute("ROLLBACK TO balance_history_write")
                conn.execute("RELEASE balance_history_write")
            else:
                conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    else:
        try:
            if nested:
                conn.execute("RELEASE balance_history_write")
            else:
                conn.execute("COMMIT")
        except sqlite3.Error:
            try:
                if nested:
                    conn.execute("ROLLBACK TO balance_history_write")
                    conn.execute("RELEASE balance_history_write")
                else:
                    conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise


def _cleanup_snapshots(conn: sqlite3.Connection, now: datetime) -> None:
    cutoff = _format_utc(now - timedelta(days=RETENTION_DAYS))
    with _write_transaction(conn):
        conn.execute("DELETE FROM provider_balance_snapshots WHERE fetched_at < ?", (cutoff,))
        provider_rows = conn.execute(
            "SELECT DISTINCT provider_id FROM provider_balance_snapshots"
        ).fetchall()
        for row in provider_rows:
            provider_id = row[0]
            conn.execute(
                "DELETE FROM provider_balance_snapshots WHERE provider_id = ? AND id NOT IN ("
                " SELECT id FROM provider_balance_snapshots WHERE provider_id = ?"
                " ORDER BY fetched_at DESC, id DESC LIMIT ?)",
                (provider_id, provider_id, MAX_PER_PROVIDER),
            )


def _log_write_failed(exc: BaseException) -> None:
    _LOGGER.warning("provider_balance_snapshot_write_failed error=%s", type(exc).__name__)


def _log_cleanup_failed(exc: BaseException) -> None:
    _LOGGER.warning("provider_balance_snapshot_cleanup_failed error=%s", type(exc).__name__)


def _log_invalid_payload(snapshot_id: Any) -> None:
    _LOGGER.warning("balance_history_payload_invalid snapshot_id=%s", snapshot_id)


def record_snapshot(
    admin_db: Any,
    provider_id: str,
    preset_id: str | None,
    adapter: str | None,
    response: dict[str, Any],
) -> bool:
    """写入一条真实上游结果快照；规则不满足、缺表或写失败时返回 False，不抛异常。"""
    if not isinstance(response, dict) or not isinstance(provider_id, str) or not provider_id:
        return False
    if response.get("cached") not in (False, 0, None):
        return False
    status = response.get("status")
    if status not in ("ok", "error"):
        return False
    fetched_at = _normalize_utc_iso(response.get("fetched_at"))
    if fetched_at is None:
        return False

    conn, owned = _open_write(admin_db)
    if conn is None:
        return False
    try:
        now = _now_utc()
        error_code = _extract_error_code(response) if status == "error" else None
        if status == "error":
            payload_json = "{}"
        else:
            payload_json = json.dumps(
                _canonical_payload(response), ensure_ascii=False, separators=(",", ":")
            )
        snapshot_id = "pb_" + secrets.token_hex(12)
        try:
            with _write_transaction(conn):
                conn.execute(
                    "INSERT OR IGNORE INTO provider_balance_snapshots"
                    "(id, provider_id, preset_id, adapter, status, fetched_at, recorded_at,"
                    " cached, error_code, payload_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        snapshot_id, provider_id, _text_or_none(preset_id),
                        _text_or_none(adapter), status, fetched_at, _format_utc(now),
                        0, error_code, payload_json,
                    ),
                )
        except sqlite3.Error as exc:
            _log_write_failed(exc)
            return False
        try:
            _cleanup_snapshots(conn, now)
        except Exception as exc:  # 清理失败不影响已写入的快照
            _log_cleanup_failed(exc)
        return True
    finally:
        if owned:
            conn.close()


def _validate_range(range_key: Any) -> str:
    if range_key is None:
        return DEFAULT_RANGE
    if not isinstance(range_key, str) or range_key not in RANGE_DAYS:
        raise BalanceHistoryValidationError("invalid_history_query")
    return range_key


def _validate_limit(limit: Any) -> int:
    if limit is None:
        return DEFAULT_LIMIT
    if isinstance(limit, bool) or not isinstance(limit, int) or not (MIN_LIMIT <= limit <= MAX_LIMIT):
        raise BalanceHistoryValidationError("invalid_history_query")
    return limit


def _parse_payload(raw: Any, snapshot_id: Any) -> dict[str, Any] | None:
    if not isinstance(raw, str) or not raw.strip():
        _log_invalid_payload(snapshot_id)
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        _log_invalid_payload(snapshot_id)
        return None
    if not isinstance(parsed, dict):
        _log_invalid_payload(snapshot_id)
        return None
    return parsed


def _snapshot_from_row(row: Any) -> dict[str, Any] | None:
    snapshot_id, status, fetched_at, adapter, error_code, payload_json = (
        row[0], row[1], row[2], row[3], row[4], row[5],
    )
    if status == "ok":
        payload = _parse_payload(payload_json, snapshot_id)
        if payload is None:
            return None
        canonical = _canonical_payload(payload)
    else:
        canonical = {"balance": {"items": []}, "quota": {"pools": []}}
    return {
        "id": snapshot_id,
        "status": status,
        "fetched_at": fetched_at,
        "adapter": adapter,
        "error_code": error_code,
        "balance": canonical["balance"],
        "quota": canonical["quota"],
    }


def build_trend(snapshots_asc: list[dict[str, Any]]) -> dict[str, Any]:
    """按 `(currency, type)` 与 `pool.id` 聚合成功快照，点按时间升序。"""
    ordered = [item for item in snapshots_asc if isinstance(item, dict)]
    ordered.sort(key=lambda item: (str(item.get("fetched_at") or ""), str(item.get("id") or "")))

    balance_groups: dict[tuple[str, str], dict[str, Any]] = {}
    quota_groups: dict[str, dict[str, Any]] = {}

    for snapshot in ordered:
        if snapshot.get("status") != "ok":
            continue
        fetched_at = snapshot.get("fetched_at")

        balance = snapshot.get("balance")
        items = balance.get("items") if isinstance(balance, dict) else None
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            currency = item.get("currency")
            kind = item.get("type")
            if not isinstance(currency, str) or not currency:
                continue
            if not isinstance(kind, str) or not kind:
                continue
            key = (currency, kind)
            series = balance_groups.get(key)
            if series is None:
                series = {"currency": currency, "type": kind, "points": []}
                balance_groups[key] = series
            series["points"].append({
                "fetched_at": fetched_at,
                "remaining": item.get("remaining"),
                "total": item.get("total"),
            })

        quota = snapshot.get("quota")
        pools = quota.get("pools") if isinstance(quota, dict) else None
        for pool in pools if isinstance(pools, list) else []:
            if not isinstance(pool, dict):
                continue
            pool_id = pool.get("id")
            if not isinstance(pool_id, str) or not pool_id:
                continue
            series = quota_groups.get(pool_id)
            if series is None:
                series = {
                    "pool_id": pool_id,
                    "window": pool.get("window"),
                    "unit": pool.get("unit"),
                    "points": [],
                }
                quota_groups[pool_id] = series
            else:
                if series.get("window") is None and pool.get("window") is not None:
                    series["window"] = pool.get("window")
                if series.get("unit") is None and pool.get("unit") is not None:
                    series["unit"] = pool.get("unit")
            series["points"].append({
                "fetched_at": fetched_at,
                "used": pool.get("used"),
                "remaining": pool.get("remaining"),
                "limit": pool.get("limit"),
            })

    return {
        "balance_series": [balance_groups[key] for key in sorted(balance_groups)],
        "quota_series": [quota_groups[key] for key in sorted(quota_groups)],
    }


def query_history(
    admin_db: Any,
    provider_id: str,
    range_key: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """按范围查历史快照（倒序）并生成趋势；缺表 / 读库失败抛 BalanceHistoryNotReady。"""
    selected_range = _validate_range(range_key)
    selected_limit = _validate_limit(limit)
    conn, owned = _open_read(admin_db)
    now = _now_utc()
    from_iso = _format_utc(now - timedelta(days=RANGE_DAYS[selected_range]))
    to_iso = _format_utc(now)
    try:
        try:
            rows = conn.execute(
                "SELECT id, status, fetched_at, adapter, error_code, payload_json"
                " FROM provider_balance_snapshots"
                " WHERE provider_id = ? AND fetched_at >= ? AND fetched_at <= ?"
                " ORDER BY fetched_at DESC, id DESC LIMIT ?",
                (provider_id, from_iso, to_iso, selected_limit + 1),
            ).fetchall()
        except sqlite3.Error as exc:
            raise BalanceHistoryNotReady("快照表不可用：" + type(exc).__name__) from exc
    finally:
        if owned:
            conn.close()

    truncated = len(rows) > selected_limit
    snapshots = []
    for row in rows[:selected_limit]:
        snapshot = _snapshot_from_row(row)
        if snapshot is not None:
            snapshots.append(snapshot)
    trend = build_trend(list(reversed(snapshots)))
    return {
        "snapshots": snapshots,
        "trend": trend,
        "from": from_iso,
        "to": to_iso,
        "truncated": truncated,
    }
