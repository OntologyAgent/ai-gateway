"""V1.2 管理库结构（ADMIN_DB v7）：账号绑定、告警与通知、找回密码令牌。

表由管理面独占；网关不读。密钥/口令类值只走环境变量（通知渠道配置保存的是环境变量名，不是值）。
"""

from __future__ import annotations

V12_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS admin_account_bindings (
    account_id TEXT PRIMARY KEY REFERENCES admin_accounts(id) ON DELETE CASCADE,
    org_id TEXT NOT NULL,
    scope_kind TEXT NOT NULL CHECK(scope_kind IN ('org', 'project')),
    project_ids_json TEXT NOT NULL DEFAULT '[]',
    role TEXT NOT NULL CHECK(role IN ('org_admin', 'org_member')),
    created_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notification_channels (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN ('webhook', 'feishu', 'wecom', 'email')),
    name TEXT NOT NULL,
    config_json TEXT NOT NULL DEFAULT '{}',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alert_rules (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN ('quota_threshold', 'cost_anomaly', 'upstream_failure', 'credential_expiry', 'security')),
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    config_json TEXT NOT NULL DEFAULT '{}',
    channel_ids_json TEXT NOT NULL DEFAULT '[]',
    recipients_json TEXT NOT NULL DEFAULT '[]',
    subscriber_roles_json TEXT NOT NULL DEFAULT '[]',
    updated_by TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alert_silences (
    id TEXT PRIMARY KEY,
    reason TEXT NOT NULL,
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL,
    kinds_json TEXT NOT NULL DEFAULT '[]',
    created_by TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alert_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    rule_id TEXT,
    kind TEXT NOT NULL,
    severity TEXT NOT NULL,
    title TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    dedupe_key TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    acknowledged_by TEXT,
    acknowledged_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_alert_events_ts ON alert_events(ts);
CREATE INDEX IF NOT EXISTS idx_alert_events_dedupe ON alert_events(dedupe_key, ts);
CREATE TABLE IF NOT EXISTS alert_deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    event_id INTEGER,
    channel_id TEXT,
    channel_kind TEXT,
    target TEXT,
    ok INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 1,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_alert_deliveries_event ON alert_deliveries(event_id);
CREATE TABLE IF NOT EXISTS password_reset_tokens (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES admin_accounts(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    expires_at TEXT NOT NULL,
    consumed_at TEXT,
    created_at TEXT NOT NULL
);
"""

V12_REQUIRED_TABLES: dict[str, tuple[str, ...]] = {
    "admin_account_bindings": (
        "account_id", "org_id", "scope_kind", "project_ids_json", "role",
        "created_by", "created_at", "updated_at",
    ),
    "notification_channels": (
        "id", "kind", "name", "config_json", "enabled", "created_by", "created_at", "updated_at",
    ),
    "alert_rules": (
        "id", "kind", "name", "enabled", "config_json", "channel_ids_json", "recipients_json",
        "subscriber_roles_json", "updated_by", "updated_at",
    ),
    "alert_silences": ("id", "reason", "starts_at", "ends_at", "kinds_json", "created_by", "created_at"),
    "alert_events": (
        "id", "ts", "rule_id", "kind", "severity", "title", "detail_json", "dedupe_key",
        "status", "acknowledged_by", "acknowledged_at",
    ),
    "alert_deliveries": ("id", "ts", "event_id", "channel_id", "channel_kind", "target", "ok", "attempts", "error"),
    "password_reset_tokens": ("id", "account_id", "token_hash", "expires_at", "consumed_at", "created_at"),
}
