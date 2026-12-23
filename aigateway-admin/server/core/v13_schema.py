"""V1.6 管理库结构（ADMIN_DB v13）：上游余额与额度快照历史。

表由管理面独占；网关不读。payload 只保存规范化后的余额 / 额度白名单字段。
"""

from __future__ import annotations

BALANCE_HISTORY_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS provider_balance_snapshots (
        id TEXT PRIMARY KEY,
        provider_id TEXT NOT NULL,
        preset_id TEXT,
        adapter TEXT,
        status TEXT NOT NULL CHECK(status IN ('ok', 'error')),
        fetched_at TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        cached INTEGER NOT NULL DEFAULT 0,
        error_code TEXT,
        payload_json TEXT NOT NULL DEFAULT '{}'
    );
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_provider_balance_snapshots_fetch "
    "ON provider_balance_snapshots(provider_id, fetched_at);",
    "CREATE INDEX IF NOT EXISTS idx_provider_balance_snapshots_time "
    "ON provider_balance_snapshots(provider_id, fetched_at DESC);",
)

BALANCE_HISTORY_SCHEMA_SQL = "\n".join(BALANCE_HISTORY_SCHEMA_STATEMENTS)

BALANCE_HISTORY_REQUIRED_TABLES: dict[str, tuple[str, ...]] = {
    "provider_balance_snapshots": (
        "id", "provider_id", "preset_id", "adapter", "status", "fetched_at",
        "recorded_at", "cached", "error_code", "payload_json",
    ),
}
