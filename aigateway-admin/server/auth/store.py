"""管理面身份认证存储与安全底座（M14 / V1.0）。

只管理 admin.db 中的账号、邀请、服务端会话与认证审计；不读取也不修改网关三个库。
安全约定：口令只存 Argon2id 哈希；邀请与会话令牌只存 SHA-256；审计不记录任何敏感明文。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from argon2 import low_level
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from argon2.low_level import Type

from server.core.v12_schema import (
    V12_REQUIRED_TABLES,
    V12_SCHEMA_SQL,
)
from server.core.v13_schema import (
    BALANCE_HISTORY_REQUIRED_TABLES,
    BALANCE_HISTORY_SCHEMA_SQL,
    BALANCE_HISTORY_SCHEMA_STATEMENTS,
)

SCHEMA_VERSION = 15

# 与设计文档保持一致的 Argon2id 参数（单位：KiB / 次数 / 线程）
ARGON2_TIME_COST = 2
ARGON2_MEMORY_COST = 19456
ARGON2_PARALLELISM = 1
ARGON2_SALT_BYTES = 16
ARGON2_HASH_BYTES = 32

PASSWORD_MIN_DEFAULT = 12
PASSWORD_MIN_FLOOR = 8
PASSWORD_MAX = 128
PASSWORD_MAX_CAP = 256
DISPLAY_NAME_MAX = 64
LOGIN_NAME_MAX = 128
EMAIL_MAX_LENGTH = 254
USER_AGENT_MAX = 512

INVITE_TTL_SECONDS_DEFAULT = 7 * 24 * 3600
SESSION_IDLE_TTL_SECONDS_DEFAULT = 30 * 60
SESSION_MAX_TTL_SECONDS_DEFAULT = 12 * 3600
MAX_SESSIONS_PER_ACCOUNT_DEFAULT = 1

ACCOUNT_KINDS = ("internal", "external")
ACCOUNT_STATUSES = ("invited", "active", "disabled")


class AuthError(Exception):
    """带错误码与 HTTP 状态码的认证错误；msg 不包含敏感值。"""

    def __init__(self, code: str, status: int = 400, message: str = ""):
        super().__init__(message or code)
        self.code = code
        self.status = status
        self.message = message or code


class SchemaError(AuthError):
    def __init__(self, message: str):
        super().__init__("admin_db_schema_invalid", 503, message)


def _env_int(name: str, default: int, *, minimum: int = 1, maximum: int | None = None) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    if value < minimum:
        value = minimum
    if maximum is not None and value > maximum:
        value = maximum
    return value


def session_idle_ttl_seconds() -> int:
    return _env_int("SESSION_IDLE_TTL_SECONDS", SESSION_IDLE_TTL_SECONDS_DEFAULT, minimum=60, maximum=30 * 24 * 3600)


def session_max_ttl_seconds() -> int:
    return _env_int("SESSION_MAX_TTL_SECONDS", SESSION_MAX_TTL_SECONDS_DEFAULT, minimum=60, maximum=30 * 24 * 3600)


def invite_ttl_seconds() -> int:
    return _env_int("INVITE_TTL_SECONDS", INVITE_TTL_SECONDS_DEFAULT, minimum=60, maximum=30 * 24 * 3600)


def max_sessions_per_account() -> int:
    return _env_int("MAX_SESSIONS_PER_ACCOUNT", MAX_SESSIONS_PER_ACCOUNT_DEFAULT, minimum=1, maximum=500)


def password_min_length() -> int:
    return _env_int("PASSWORD_MIN_LENGTH", PASSWORD_MIN_DEFAULT, minimum=PASSWORD_MIN_FLOOR, maximum=PASSWORD_MAX)


def password_max_length() -> int:
    return _env_int("PASSWORD_MAX_LENGTH", PASSWORD_MAX, minimum=16, maximum=PASSWORD_MAX_CAP)


def utc_iso(ts: float | int | None = None) -> str:
    value = time.time() if ts is None else ts
    return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_password_policy(password: Any) -> str:
    """新设 / 修改密码的统一策略：12–128 个字符（配置下限 8），不强制字符类别，不规范化。"""
    if not isinstance(password, str) or password == "":
        raise AuthError("password_policy", 400, "密码不能为空。")
    try:
        password.encode("utf-8")
    except UnicodeEncodeError:
        raise AuthError("password_policy", 400, "密码包含无效字符。")
    length = len(password)
    minimum = password_min_length()
    maximum = password_max_length()
    if length < minimum:
        raise AuthError("password_policy", 400, f"密码至少 {minimum} 个字符。")
    if length > maximum:
        raise AuthError("password_policy", 400, f"密码最多 {maximum} 个字符。")
    return password


def hash_password(password: str) -> str:
    validate_password_policy(password)
    salt = secrets.token_bytes(ARGON2_SALT_BYTES)
    encoded = low_level.hash_secret(
        password.encode("utf-8"),
        salt,
        time_cost=ARGON2_TIME_COST,
        memory_cost=ARGON2_MEMORY_COST,
        parallelism=ARGON2_PARALLELISM,
        hash_len=ARGON2_HASH_BYTES,
        type=Type.ID,
    )
    return encoded.decode("ascii")


def verify_password(password: str, encoded: str | None) -> bool:
    if not isinstance(password, str) or not password or not isinstance(encoded, str) or not encoded:
        return False
    try:
        low_level.verify_secret(encoded.encode("ascii"), password.encode("utf-8"), Type.ID)
        return True
    except (VerifyMismatchError, InvalidHashError, ValueError, UnicodeError, TypeError):
        return False


def password_needs_rehash(encoded: str) -> bool:
    return not (
        isinstance(encoded, str)
        and encoded.startswith("$argon2id$")
        and f"m={ARGON2_MEMORY_COST},t={ARGON2_TIME_COST},p={ARGON2_PARALLELISM}" in encoded
    )


def _sha256_hex(raw: str | bytes) -> str:
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _new_id(prefix: str, nbytes: int = 8) -> str:
    return prefix + secrets.token_hex(nbytes)


def _validate_login_name(login_name: Any) -> str:
    if not isinstance(login_name, str):
        raise AuthError("invalid_login_name", 400, "登录名无效。")
    name = login_name.strip()
    if not name or len(name) > LOGIN_NAME_MAX:
        raise AuthError("invalid_login_name", 400, "登录名长度不合法。")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise AuthError("invalid_login_name", 400, "登录名不能包含控制字符。")
    return name


def normalize_email(value: Any) -> str:
    """规范化权威邮箱：去除首尾空白并转小写；格式不合法时拒绝。"""
    if not isinstance(value, str):
        raise AuthError("invalid_email", 400, "邮箱格式无效。")
    email = value.strip().lower()
    if not email or len(email) > EMAIL_MAX_LENGTH:
        raise AuthError("invalid_email", 400, "邮箱格式无效。")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in email):
        raise AuthError("invalid_email", 400, "邮箱格式无效。")
    if email.count("@") != 1:
        raise AuthError("invalid_email", 400, "邮箱格式无效。")
    local, domain = email.split("@", 1)
    if not local or len(local) > 64 or local.startswith(".") or local.endswith(".") or ".." in local:
        raise AuthError("invalid_email", 400, "邮箱格式无效。")
    if not domain or len(domain) > 253 or domain.startswith(".") or domain.endswith(".") or ".." in domain:
        raise AuthError("invalid_email", 400, "邮箱格式无效。")
    if "." not in domain or any(not label for label in domain.split(".")):
        raise AuthError("invalid_email", 400, "邮箱格式无效。")
    return email


def _validate_display_name(display_name: Any, fallback: str) -> str:
    if display_name is None:
        return fallback
    if not isinstance(display_name, str):
        raise AuthError("invalid_display_name", 400, "展示名无效。")
    name = display_name.strip()
    if len(name) > DISPLAY_NAME_MAX:
        raise AuthError("invalid_display_name", 400, f"展示名最多 {DISPLAY_NAME_MAX} 个字符。")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise AuthError("invalid_display_name", 400, "展示名不能包含控制字符。")
    return name or fallback


def _clean_ua(user_agent: Any) -> str | None:
    if not isinstance(user_agent, str) or not user_agent:
        return None
    return user_agent[:USER_AGENT_MAX]


def _clean_ip(source_ip: Any) -> str | None:
    if not isinstance(source_ip, str) or not source_ip:
        return None
    return source_ip[:64]


REQUIRED_TABLES: dict[str, tuple[str, ...]] = {
    "admin_accounts": (
        "id", "kind", "login_name", "display_name", "password_hash", "status",
        "must_change_password", "created_by", "created_at", "last_login_at", "disabled_at",
        "email", "email_verified_at",
    ),
    "admin_invitations": (
        "id", "target_type", "email", "account_id", "organization_id", "team_id", "role",
        "initial_team_ids_json", "token_hash", "expires_at", "consumed_at", "revoked_at",
        "created_by", "created_at", "updated_at",
    ),
    "admin_sessions": (
        "id", "account_id", "token_hash", "created_at", "expires_at", "last_seen_at",
        "source_ip", "user_agent", "revoked_at", "revoke_reason", "via",
    ),
    "admin_auth_events": (
        "id", "ts", "event", "actor_id", "target_account_id", "login_name",
        "source_ip", "user_agent", "method", "result", "detail",
    ),
    "admin_account_roles": (
        "account_id", "role", "updated_by", "updated_at",
    ),
    "chat_turn_logs": (
        "id", "ts", "conversation_id", "account_id", "role", "user_message",
        "answer", "tool_calls_json", "diagnostics_json", "model", "status", "error",
    ),
    "admin_reauth_tokens": (
        "id", "account_id", "session_id", "scope", "context", "token_hash",
        "created_at", "expires_at", "consumed_at",
    ),
    "billing_meters": ("id", "name", "unit", "aggregation", "dimension_keys_json", "created_at", "updated_at"),
    "model_prices": (
        "id", "version", "provider_id", "model", "native_format", "currency",
        "input_price_micros", "output_price_micros", "cache_read_price_micros",
        "cache_write_price_micros", "effective_from", "effective_to", "note",
        "created_at", "change_id",
    ),
    "price_rules": (
        "id", "version", "provider_id", "model", "native_format", "currency",
        "effective_from", "effective_to", "base_price_id", "pricing_model_type",
        "rule_json", "note", "created_at", "change_id",
    ),
    "model_aliases": (
        "alias", "actual_model", "price_model", "enabled", "note",
        "created_at", "updated_at", "change_id",
    ),
    "endpoint_price_bindings": (
        "endpoint_id", "price_id", "note", "created_at", "updated_at", "change_id",
    ),
    "billing_plans": (
        "id", "version", "provider_id", "product_line", "name", "tier", "currency",
        "effective_from", "effective_to", "price_json", "quotas_json", "credit_charge_json",
        "rate_limits_json", "overage_json", "eligibility_json", "note", "created_at", "change_id",
    ),
    "provider_credit_packs": (
        "id", "version", "provider_id", "kind", "name", "currency", "effective_from",
        "effective_to", "price_json", "credits_json", "validity_json", "limits_json",
        "eligibility_json", "application_json", "refund_json", "note", "created_at", "change_id",
    ),
    "provider_fees": (
        "id", "version", "provider_id", "name", "fee_type", "basis", "currency",
        "effective_from", "effective_to", "condition_json", "effect_json", "charge_to",
        "stack_group", "note", "created_at", "change_id",
    ),
    "billing_plan_holdings": (
        "id", "provider_id", "plan_id", "plan_version", "provider_account_ref", "starts_at",
        "ends_at", "paid_amount_micros", "currency", "auto_renew", "status", "note",
        "created_at", "updated_at",
    ),
    "provider_credit_ledger": (
        "id", "provider_id", "wallet_id", "block_id", "entry_type", "source_kind",
        "source_id", "source_version", "amount_micros", "credits", "currency", "scope_json",
        "effective_from", "expires_at", "priority", "cost_basis", "created_at", "created_by", "note",
    ),
    "pricing_changes": (
        "change_id", "payload_sha256", "ts", "actor", "source_ip", "reason", "ops_json",
        "result", "category", "scope", "detail", "changes_json",
    ),
    "usage_ratings": (
        "id", "usage_event_id", "aggregate_key", "ts", "catalog_versions_json", "total_micros",
        "currency", "breakdown_json", "price_tag", "trace_json", "created_at",
    ),
    "rating_lines": (
        "id", "rating_id", "meter", "quantity", "unit_price_micros", "amount_micros",
        "price_tag", "trace_json",
    ),
    "tracking_providers": ("provider_id", "enabled", "updated_by", "updated_at"),
    "tracking_sources": (
        "provider_id", "source_id", "kind", "url", "label", "extract_hint", "enabled", "origin",
        "template_overridden", "last_checked_at", "last_changed_at", "last_http_status",
        "last_error", "last_content_hash", "last_snapshot_id", "created_at", "updated_at",
    ),
    "tracking_snapshots": (
        "id", "provider_id", "source_id", "url", "fetched_at", "content_hash", "raw_hash",
        "http_status", "content_type", "title", "text_content", "raw_body_gz", "created_at",
    ),
    "tracking_runs": (
        "run_id", "started_at", "finished_at", "trigger", "status", "provider_count",
        "source_count", "changed_count", "failed_count", "analysis_mode", "error_summary", "triggered_by",
    ),
    "tracking_run_items": (
        "run_id", "provider_id", "source_id", "status", "http_status", "snapshot_id", "error",
    ),
    "tracking_proposals": (
        "id", "provider_id", "change_type", "change_level", "logical_key", "title", "status",
        "target_op", "payload_json", "effective_from", "effective_to", "confidence",
        "analysis_mode", "analysis_model", "prompt_version", "merge_count", "first_seen_at",
        "last_seen_at", "applied_change_id", "decided_by", "decided_at", "decision_reason",
        "created_at", "updated_at",
    ),
    "tracking_proposal_evidence": (
        "id", "proposal_id", "snapshot_id", "source_id", "url", "excerpt", "observed_at",
        "is_latest", "created_at",
    ),
    "tracking_proposal_revisions": (
        "id", "proposal_id", "revision", "created_at", "reason", "payload_json",
        "effective_from", "effective_to", "snapshot_id",
    ),
    "tracking_events": ("id", "ts", "proposal_id", "event", "actor_id", "detail_json"),
    "billing_periods": (
        "period", "day_offset_minutes", "status", "locked_at", "locked_by", "note",
        "created_at", "updated_at",
    ),
    "subscription_bindings": ("holding_id", "scope_kind", "scope_value", "created_at"),
    "subscription_cost_bills": (
        "id", "period", "holding_id", "provider_id", "provider_account_ref", "currency",
        "amount_micros", "source", "invoice_ref", "note", "created_at", "created_by",
        "change_id", "updated_at",
    ),
    "subscription_usage_daily": (
        "period_day", "holding_id", "plan_id", "plan_version", "provider_id", "org_id",
        "project_id", "application_id", "tool_id", "virtual_key_id", "model", "event_count",
        "tokens_in", "tokens_out", "cached_tokens", "credits_consumed", "weight_value",
        "weight_basis", "rating_status", "unrated_reason", "trace_json",
    ),
    "cost_allocation_runs": (
        "id", "period", "status", "rule_version", "summary_json", "created_at",
        "created_by", "locked_at",
    ),
    "cost_allocation_lines": (
        "id", "run_id", "period", "bill_id", "holding_id", "provider_id", "currency",
        "org_id", "project_id", "application_id", "tool_id", "virtual_key_id", "model",
        "weight_value", "weight_basis", "credits_consumed", "tokens_in", "tokens_out",
        "tokens_total", "event_count", "amount_micros", "reference_unit_price_micros",
        "unallocated", "unallocated_reason", "trace_json",
    ),
}
REQUIRED_TABLES.update(V12_REQUIRED_TABLES)
REQUIRED_TABLES.update(BALANCE_HISTORY_REQUIRED_TABLES)
ONBOARDING_REQUIRED_TABLES: dict[str, tuple[str, ...]] = {
    "admin_registration_requests": (
        "id", "email", "token_hash", "expires_at", "consumed_at", "revoked_at",
        "source_ip", "created_at", "updated_at",
    ),
    "admin_mail_settings": (
        "id", "enabled", "host", "port", "security", "username", "password_ciphertext",
        "password_set_at", "from_address", "from_name", "reply_to", "public_base_url",
        "site_name", "support_email", "updated_by", "updated_at", "created_at",
    ),
    "admin_mail_templates": (
        "template_key", "subject", "html_body", "text_body", "version", "updated_by", "updated_at",
    ),
    "admin_mail_template_versions": (
        "template_key", "version", "subject", "html_body", "text_body", "created_by", "created_at",
    ),
    "admin_mail_deliveries": (
        "id", "mail_type", "template_key", "template_version", "recipient_email",
        "related_kind", "related_id", "status", "attempts", "next_attempt_at", "lease_until",
        "last_error", "created_at", "updated_at", "sent_at",
    ),
    "admin_onboarding_policy": (
        "id", "self_registration_enabled", "allowed_email_domains_json", "default_account_kind",
        "default_role", "default_organization_id", "default_org_role", "default_team_id",
        "default_team_role", "default_project_id", "default_models_json", "updated_by", "updated_at",
    ),
    "admin_onboarding_jobs": (
        "id", "source_kind", "source_id", "idempotency_key", "payload_json", "status",
        "attempts", "last_error", "available_at", "lease_until", "created_at", "updated_at",
        "applied_at", "retryable",
    ),
    "admin_account_identities": (
        "provider", "external_subject", "account_id", "email_at_provider",
        "verified_at", "last_login_at", "created_at", "updated_at",
    ),
    "admin_sso_transactions": (
        "id", "provider", "state_hash", "nonce", "code_verifier", "redirect_uri",
        "kind", "account_id", "expires_at", "consumed_at", "created_at",
    ),
    "admin_sso_email_requests": (
        "id", "ticket_hash", "provider", "external_subject", "display_name", "email",
        "token_hash", "expires_at", "consumed_at", "revoked_at", "send_count", "attempts",
        "source_ip", "user_agent", "created_at", "updated_at",
    ),
}
REQUIRED_TABLES.update(ONBOARDING_REQUIRED_TABLES)

# 敏感操作二次验证（M9.4）：短时、一次性、绑定账号 + 会话 + 动作作用域 + 计划上下文。
# 只存令牌的 SHA-256；写入与核销由 AuthStore 的 issue_reauth_token / consume_reauth_token 负责。
REAUTH_TOKENS_SCHEMA = """
CREATE TABLE IF NOT EXISTS admin_reauth_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL REFERENCES admin_accounts(id) ON DELETE CASCADE,
    session_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    context TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    consumed_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_admin_reauth_tokens_account ON admin_reauth_tokens(account_id, created_at);
"""

# 对话每轮日志（M12.8）：正文、回答、工具调用入参与（脱敏后的）结果、诊断。
# 写入由 server/chat_logs.py 负责，结构由这里与 SCHEMA_VERSION 统一维护。
CHAT_TURN_LOGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_turn_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    account_id TEXT,
    role TEXT,
    user_message TEXT NOT NULL,
    answer TEXT NOT NULL DEFAULT '',
    tool_calls_json TEXT NOT NULL DEFAULT '[]',
    diagnostics_json TEXT NOT NULL DEFAULT '[]',
    model TEXT,
    status TEXT NOT NULL DEFAULT 'ok',
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_chat_turn_logs_conversation ON chat_turn_logs(conversation_id, id);
"""

# 计价目录、规则、套餐、积分包、平台费、持有与账本（V1.2 统一计价）：M5.11–M5.14。
# 与 M5.4 迁入的 model_prices 一起放在管理库(ADMIN_DB) v5；网关不读取这些表。
SUBSCRIPTION_COST_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS billing_periods (
    period TEXT PRIMARY KEY,
    day_offset_minutes INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open', 'draft', 'locked')),
    locked_at TEXT,
    locked_by TEXT,
    note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS subscription_bindings (
    holding_id TEXT NOT NULL,
    scope_kind TEXT NOT NULL,
    scope_value TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (holding_id, scope_kind, scope_value)
);
CREATE INDEX IF NOT EXISTS idx_subscription_bindings_scope
  ON subscription_bindings(scope_kind, scope_value);
CREATE TABLE IF NOT EXISTS subscription_cost_bills (
    id TEXT PRIMARY KEY,
    period TEXT NOT NULL,
    holding_id TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    provider_account_ref TEXT NOT NULL DEFAULT '',
    currency TEXT NOT NULL DEFAULT 'CNY',
    amount_micros INTEGER NOT NULL,
    source TEXT NOT NULL DEFAULT 'manual',
    invoice_ref TEXT NOT NULL DEFAULT '',
    note TEXT,
    created_at TEXT NOT NULL,
    created_by TEXT,
    change_id TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_subscription_cost_bills_period
  ON subscription_cost_bills(period, holding_id);
CREATE TABLE IF NOT EXISTS subscription_usage_daily (
    period_day TEXT NOT NULL,
    holding_id TEXT NOT NULL,
    plan_id TEXT NOT NULL DEFAULT '',
    plan_version INTEGER NOT NULL DEFAULT 1,
    provider_id TEXT NOT NULL DEFAULT '',
    org_id TEXT NOT NULL DEFAULT '',
    project_id TEXT NOT NULL DEFAULT '',
    application_id TEXT NOT NULL DEFAULT '',
    tool_id TEXT NOT NULL DEFAULT '',
    virtual_key_id TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    event_count INTEGER NOT NULL DEFAULT 0,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    credits_consumed INTEGER,
    weight_value INTEGER NOT NULL DEFAULT 0,
    weight_basis TEXT NOT NULL DEFAULT 'credits',
    rating_status TEXT NOT NULL DEFAULT 'rated' CHECK(rating_status IN ('rated', 'unrated')),
    unrated_reason TEXT,
    trace_json TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (period_day, holding_id, plan_version, org_id, project_id, application_id,
                 tool_id, virtual_key_id, model)
);
CREATE INDEX IF NOT EXISTS idx_subscription_usage_daily_holding
  ON subscription_usage_daily(holding_id, period_day);
CREATE TABLE IF NOT EXISTS cost_allocation_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    period TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft', 'locked')),
    rule_version TEXT NOT NULL DEFAULT 'v1',
    summary_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    created_by TEXT,
    locked_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_cost_allocation_runs_period
  ON cost_allocation_runs(period, status);
CREATE TABLE IF NOT EXISTS cost_allocation_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    period TEXT NOT NULL,
    bill_id TEXT NOT NULL,
    holding_id TEXT NOT NULL,
    provider_id TEXT NOT NULL DEFAULT '',
    currency TEXT NOT NULL DEFAULT 'CNY',
    org_id TEXT NOT NULL DEFAULT '',
    project_id TEXT NOT NULL DEFAULT '',
    application_id TEXT NOT NULL DEFAULT '',
    tool_id TEXT NOT NULL DEFAULT '',
    virtual_key_id TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    weight_value INTEGER NOT NULL DEFAULT 0,
    weight_basis TEXT NOT NULL DEFAULT 'credits',
    credits_consumed INTEGER,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    tokens_total INTEGER NOT NULL DEFAULT 0,
    event_count INTEGER NOT NULL DEFAULT 0,
    amount_micros INTEGER NOT NULL DEFAULT 0,
    reference_unit_price_micros INTEGER,
    unallocated INTEGER NOT NULL DEFAULT 0 CHECK(unallocated IN (0, 1)),
    unallocated_reason TEXT,
    trace_json TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_cost_allocation_lines_run
  ON cost_allocation_lines(run_id);
"""

PRICING_LOOKUP_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS model_aliases (
    alias         TEXT PRIMARY KEY,
    actual_model  TEXT NOT NULL,
    price_model   TEXT NOT NULL DEFAULT '',
    enabled       INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)),
    note          TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    change_id     TEXT
);
CREATE INDEX IF NOT EXISTS idx_model_aliases_actual_model ON model_aliases(actual_model);
CREATE TABLE IF NOT EXISTS endpoint_price_bindings (
    endpoint_id   TEXT PRIMARY KEY,
    price_id      TEXT NOT NULL,
    note          TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    change_id     TEXT
);
CREATE INDEX IF NOT EXISTS idx_endpoint_price_bindings_price ON endpoint_price_bindings(price_id);
"""

PRICING_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS billing_meters (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    unit TEXT NOT NULL,
    aggregation TEXT NOT NULL DEFAULT 'sum',
    dimension_keys_json TEXT NOT NULL DEFAULT '[]',
    note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS model_prices (
    id TEXT NOT NULL,
    version INTEGER NOT NULL,
    provider_id TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL,
    native_format TEXT NOT NULL DEFAULT '',
    currency TEXT NOT NULL DEFAULT 'USD',
    input_price_micros INTEGER NOT NULL,
    output_price_micros INTEGER NOT NULL,
    cache_read_price_micros INTEGER NOT NULL,
    cache_write_price_micros INTEGER,
    effective_from TEXT NOT NULL,
    effective_to TEXT,
    note TEXT,
    created_at TEXT NOT NULL,
    change_id TEXT,
    PRIMARY KEY (id, version)
);
CREATE INDEX IF NOT EXISTS idx_model_prices_scope
  ON model_prices(provider_id, model, native_format, effective_from);
CREATE INDEX IF NOT EXISTS idx_model_prices_model ON model_prices(model);
CREATE TABLE IF NOT EXISTS price_rules (
    id TEXT NOT NULL,
    version INTEGER NOT NULL,
    provider_id TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL,
    native_format TEXT NOT NULL DEFAULT '',
    currency TEXT NOT NULL DEFAULT 'USD',
    effective_from TEXT NOT NULL,
    effective_to TEXT,
    base_price_id TEXT,
    pricing_model_type TEXT NOT NULL,
    rule_json TEXT NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL,
    change_id TEXT,
    PRIMARY KEY (id, version)
);
CREATE INDEX IF NOT EXISTS idx_price_rules_scope
  ON price_rules(provider_id, model, native_format, effective_from);
CREATE INDEX IF NOT EXISTS idx_price_rules_model ON price_rules(model);
CREATE TABLE IF NOT EXISTS billing_plans (
    id TEXT NOT NULL,
    version INTEGER NOT NULL,
    provider_id TEXT NOT NULL,
    product_line TEXT NOT NULL,
    name TEXT NOT NULL,
    tier TEXT,
    currency TEXT NOT NULL DEFAULT 'USD',
    effective_from TEXT NOT NULL,
    effective_to TEXT,
    price_json TEXT NOT NULL DEFAULT '{}',
    quotas_json TEXT NOT NULL DEFAULT '{}',
    credit_charge_json TEXT NOT NULL DEFAULT '{}',
    rate_limits_json TEXT NOT NULL DEFAULT '{}',
    overage_json TEXT NOT NULL DEFAULT '{}',
    eligibility_json TEXT NOT NULL DEFAULT '{}',
    note TEXT,
    created_at TEXT NOT NULL,
    change_id TEXT,
    PRIMARY KEY (id, version)
);
CREATE TABLE IF NOT EXISTS provider_credit_packs (
    id TEXT NOT NULL,
    version INTEGER NOT NULL,
    provider_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('pack', 'balance_topup', 'extra_usage')),
    name TEXT NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    effective_from TEXT NOT NULL,
    effective_to TEXT,
    price_json TEXT NOT NULL DEFAULT '{}',
    credits_json TEXT NOT NULL DEFAULT '{}',
    validity_json TEXT NOT NULL DEFAULT '{}',
    limits_json TEXT NOT NULL DEFAULT '{}',
    eligibility_json TEXT NOT NULL DEFAULT '{}',
    application_json TEXT NOT NULL DEFAULT '{}',
    refund_json TEXT NOT NULL DEFAULT '{}',
    note TEXT,
    created_at TEXT NOT NULL,
    change_id TEXT,
    PRIMARY KEY (id, version)
);
CREATE TABLE IF NOT EXISTS provider_fees (
    id TEXT NOT NULL,
    version INTEGER NOT NULL,
    provider_id TEXT NOT NULL,
    name TEXT NOT NULL,
    fee_type TEXT NOT NULL,
    basis TEXT NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    effective_from TEXT NOT NULL,
    effective_to TEXT,
    condition_json TEXT NOT NULL DEFAULT '{}',
    effect_json TEXT NOT NULL DEFAULT '{}',
    charge_to TEXT,
    stack_group TEXT,
    note TEXT,
    created_at TEXT NOT NULL,
    change_id TEXT,
    PRIMARY KEY (id, version)
);
CREATE TABLE IF NOT EXISTS billing_plan_holdings (
    id TEXT PRIMARY KEY,
    provider_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    plan_version INTEGER NOT NULL,
    provider_account_ref TEXT NOT NULL DEFAULT '',
    starts_at TEXT NOT NULL,
    ends_at TEXT,
    paid_amount_micros INTEGER NOT NULL DEFAULT 0,
    currency TEXT NOT NULL DEFAULT 'USD',
    auto_renew INTEGER NOT NULL DEFAULT 0 CHECK(auto_renew IN (0, 1)),
    status TEXT NOT NULL DEFAULT 'active',
    note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS provider_credit_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider_id TEXT NOT NULL,
    wallet_id TEXT NOT NULL DEFAULT '',
    block_id TEXT NOT NULL DEFAULT '',
    entry_type TEXT NOT NULL CHECK(entry_type IN ('topup', 'grant', 'deduct', 'expire', 'refund', 'adjust')),
    source_kind TEXT NOT NULL,
    source_id TEXT,
    source_version INTEGER,
    amount_micros INTEGER,
    credits INTEGER,
    currency TEXT NOT NULL DEFAULT 'USD',
    scope_json TEXT NOT NULL DEFAULT '{}',
    effective_from TEXT,
    expires_at TEXT,
    priority INTEGER,
    cost_basis TEXT,
    created_at TEXT NOT NULL,
    created_by TEXT,
    note TEXT
);
CREATE INDEX IF NOT EXISTS idx_provider_credit_ledger_provider
  ON provider_credit_ledger(provider_id, created_at);
CREATE TABLE IF NOT EXISTS pricing_changes (
    change_id TEXT PRIMARY KEY,
    payload_sha256 TEXT NOT NULL DEFAULT '',
    ts TEXT NOT NULL,
    actor TEXT,
    source_ip TEXT NOT NULL DEFAULT '',
    reason TEXT,
    ops_json TEXT NOT NULL,
    result TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'price',
    scope TEXT,
    detail TEXT NOT NULL DEFAULT '',
    changes_json TEXT NOT NULL DEFAULT '[]'

);
CREATE TABLE IF NOT EXISTS usage_ratings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    usage_event_id TEXT,
    aggregate_key TEXT,
    ts TEXT NOT NULL,
    catalog_versions_json TEXT NOT NULL DEFAULT '{}',
    total_micros INTEGER NOT NULL DEFAULT 0,
    currency TEXT NOT NULL DEFAULT 'USD',
    breakdown_json TEXT NOT NULL DEFAULT '[]',
    price_tag TEXT,
    trace_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_ratings_event ON usage_ratings(usage_event_id);
CREATE TABLE IF NOT EXISTS rating_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rating_id INTEGER NOT NULL REFERENCES usage_ratings(id) ON DELETE CASCADE,
    meter TEXT NOT NULL,
    quantity INTEGER NOT NULL DEFAULT 0,
    unit_price_micros INTEGER,
    amount_micros INTEGER NOT NULL DEFAULT 0,
    price_tag TEXT,
    trace_json TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_rating_lines_rating ON rating_lines(rating_id);
"""

# 上游动态跟踪（M15）：与计价表同属管理库 v5，一次迁移建齐。
TRACKING_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tracking_providers (
    provider_id TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL CHECK(enabled IN (0, 1)),
    updated_by TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tracking_sources (
    provider_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    url TEXT NOT NULL,
    label TEXT,
    extract_hint TEXT,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)),
    origin TEXT NOT NULL DEFAULT 'template',
    template_overridden INTEGER NOT NULL DEFAULT 0 CHECK(template_overridden IN (0, 1)),
    last_checked_at TEXT,
    last_changed_at TEXT,
    last_http_status INTEGER,
    last_error TEXT,
    last_content_hash TEXT,
    last_snapshot_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (provider_id, source_id)
);
CREATE TABLE IF NOT EXISTS tracking_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    url TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    raw_hash TEXT,
    http_status INTEGER,
    content_type TEXT,
    title TEXT,
    text_content TEXT NOT NULL DEFAULT '',
    raw_body_gz BLOB,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tracking_snapshots_source
  ON tracking_snapshots(provider_id, source_id, fetched_at DESC);
CREATE TABLE IF NOT EXISTS tracking_runs (
    run_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    trigger TEXT NOT NULL,
    status TEXT NOT NULL,
    provider_count INTEGER NOT NULL DEFAULT 0,
    source_count INTEGER NOT NULL DEFAULT 0,
    changed_count INTEGER NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0,
    analysis_mode TEXT,
    error_summary TEXT,
    triggered_by TEXT
);
CREATE TABLE IF NOT EXISTS tracking_run_items (
    run_id TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    status TEXT NOT NULL,
    http_status INTEGER,
    snapshot_id INTEGER,
    error TEXT,
    PRIMARY KEY (run_id, provider_id, source_id)
);
CREATE TABLE IF NOT EXISTS tracking_proposals (
    id TEXT PRIMARY KEY,
    provider_id TEXT NOT NULL,
    change_type TEXT NOT NULL,
    change_level TEXT NOT NULL,
    logical_key TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    target_op TEXT,
    payload_json TEXT NOT NULL,
    effective_from TEXT,
    effective_to TEXT,
    confidence REAL,
    analysis_mode TEXT,
    analysis_model TEXT,
    prompt_version TEXT,
    merge_count INTEGER NOT NULL DEFAULT 1,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    applied_change_id TEXT,
    decided_by TEXT,
    decided_at TEXT,
    decision_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_tracking_proposals_pending_key
  ON tracking_proposals(logical_key) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS idx_tracking_proposals_status
  ON tracking_proposals(status, updated_at DESC);
CREATE TABLE IF NOT EXISTS tracking_proposal_evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id TEXT NOT NULL REFERENCES tracking_proposals(id) ON DELETE CASCADE,
    snapshot_id INTEGER,
    source_id TEXT,
    url TEXT,
    excerpt TEXT,
    observed_at TEXT,
    is_latest INTEGER NOT NULL DEFAULT 1 CHECK(is_latest IN (0, 1)),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tracking_evidence_proposal
  ON tracking_proposal_evidence(proposal_id, observed_at DESC);
CREATE TABLE IF NOT EXISTS tracking_proposal_revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id TEXT NOT NULL REFERENCES tracking_proposals(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    reason TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    effective_from TEXT,
    effective_to TEXT,
    snapshot_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_tracking_revisions_proposal
  ON tracking_proposal_revisions(proposal_id, revision DESC);
CREATE TABLE IF NOT EXISTS tracking_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    proposal_id TEXT,
    event TEXT NOT NULL,
    actor_id TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_tracking_events_ts ON tracking_events(ts);
"""

# 管理系统邮件与账号入驻底座（v11）：统一邀请、注册请求、邮件配置、模板版本、投递、
# 入驻策略、幂等任务与外部身份绑定。迁移与幂等检查都使用同一组语句。
INVITATIONS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS admin_invitations (
    id TEXT PRIMARY KEY,
    target_type TEXT NOT NULL CHECK(target_type IN ('account', 'organization', 'team')),
    email TEXT COLLATE NOCASE,
    account_id TEXT REFERENCES admin_accounts(id) ON DELETE SET NULL,
    organization_id TEXT,
    team_id TEXT,
    role TEXT,
    initial_team_ids_json TEXT NOT NULL DEFAULT '[]',
    token_hash TEXT NOT NULL UNIQUE,
    expires_at INTEGER NOT NULL,
    consumed_at INTEGER,
    revoked_at INTEGER,
    created_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""
INVITATIONS_INDEX_STATEMENTS: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_admin_invitations_account ON admin_invitations(account_id);",
    "CREATE INDEX IF NOT EXISTS idx_admin_invitations_org ON admin_invitations(target_type, organization_id);",
    "CREATE INDEX IF NOT EXISTS idx_admin_invitations_team ON admin_invitations(target_type, team_id);",
    "CREATE INDEX IF NOT EXISTS idx_admin_invitations_email ON admin_invitations(email);",
)
INVITATIONS_INDEX_SQL = "\n".join(INVITATIONS_INDEX_STATEMENTS)

ONBOARDING_SCHEMA_STATEMENTS: tuple[str, ...] = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_admin_accounts_email "
    "ON admin_accounts(email) WHERE email IS NOT NULL;",
    """
    CREATE TABLE IF NOT EXISTS admin_registration_requests (
        id TEXT PRIMARY KEY,
        email TEXT NOT NULL COLLATE NOCASE,
        token_hash TEXT NOT NULL UNIQUE,
        expires_at INTEGER NOT NULL,
        consumed_at INTEGER,
        revoked_at INTEGER,
        source_ip TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_admin_registration_requests_email "
    "ON admin_registration_requests(email, created_at);",
    """
    CREATE TABLE IF NOT EXISTS admin_mail_settings (
        id INTEGER PRIMARY KEY CHECK(id = 1),
        enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0, 1)),
        host TEXT NOT NULL DEFAULT '',
        port INTEGER NOT NULL DEFAULT 0,
        security TEXT NOT NULL DEFAULT 'starttls' CHECK(security IN ('ssl', 'starttls', 'none')),
        username TEXT,
        password_ciphertext TEXT,
        password_set_at TEXT,
        from_address TEXT NOT NULL DEFAULT '',
        from_name TEXT NOT NULL DEFAULT '',
        reply_to TEXT,
        public_base_url TEXT NOT NULL DEFAULT '',
        site_name TEXT NOT NULL DEFAULT '',
        support_email TEXT,
        updated_by TEXT,
        updated_at TEXT,
        created_at TEXT NOT NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS admin_mail_templates (
        template_key TEXT PRIMARY KEY
            CHECK(template_key IN ('account_invite', 'organization_invite', 'team_invite')),
        subject TEXT NOT NULL,
        html_body TEXT NOT NULL,
        text_body TEXT NOT NULL,
        version INTEGER NOT NULL,
        updated_by TEXT,
        updated_at TEXT
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS admin_mail_template_versions (
        template_key TEXT NOT NULL,
        version INTEGER NOT NULL,
        subject TEXT NOT NULL,
        html_body TEXT NOT NULL,
        text_body TEXT NOT NULL,
        created_by TEXT,
        created_at TEXT,
        PRIMARY KEY (template_key, version)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS admin_mail_deliveries (
        id TEXT PRIMARY KEY,
        mail_type TEXT NOT NULL CHECK(mail_type IN (
            'account_invite', 'organization_invite', 'team_invite',
            'registration_verify', 'password_reset', 'alert', 'test'
        )),
        template_key TEXT,
        template_version INTEGER,
        recipient_email TEXT NOT NULL,
        related_kind TEXT,
        related_id TEXT,
        status TEXT NOT NULL CHECK(status IN ('pending', 'sending', 'sent', 'failed')),
        attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt_at INTEGER NOT NULL,
        lease_until INTEGER,
        last_error TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        sent_at TEXT
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_admin_mail_deliveries_status "
    "ON admin_mail_deliveries(status, next_attempt_at);",
    "CREATE INDEX IF NOT EXISTS idx_admin_mail_deliveries_related "
    "ON admin_mail_deliveries(related_kind, related_id);",
    "CREATE INDEX IF NOT EXISTS idx_admin_mail_deliveries_recipient "
    "ON admin_mail_deliveries(recipient_email);",
    """
    CREATE TABLE IF NOT EXISTS admin_onboarding_policy (
        id INTEGER PRIMARY KEY CHECK(id = 1),
        self_registration_enabled INTEGER NOT NULL DEFAULT 0 CHECK(self_registration_enabled IN (0, 1)),
        allowed_email_domains_json TEXT NOT NULL DEFAULT '[]',
        default_account_kind TEXT NOT NULL DEFAULT 'internal' CHECK(default_account_kind = 'internal'),
        default_role TEXT NOT NULL DEFAULT 'internal_member',
        default_organization_id TEXT NOT NULL DEFAULT '',
        default_org_role TEXT NOT NULL DEFAULT 'org_member',
        default_team_id TEXT NOT NULL DEFAULT '',
        default_team_role TEXT NOT NULL DEFAULT 'user',
        default_project_id TEXT,
        default_models_json TEXT NOT NULL DEFAULT '[]',
        updated_by TEXT,
        updated_at TEXT
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS admin_onboarding_jobs (
        id TEXT PRIMARY KEY,
        source_kind TEXT NOT NULL CHECK(source_kind IN ('registration', 'invitation')),
        source_id TEXT NOT NULL,
        idempotency_key TEXT NOT NULL UNIQUE,
        payload_json TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('pending', 'running', 'applied', 'failed')),
        attempts INTEGER NOT NULL DEFAULT 0,
        last_error TEXT,
        available_at INTEGER NOT NULL DEFAULT 0,
        lease_until INTEGER,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        applied_at TEXT,
        retryable INTEGER
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_admin_onboarding_jobs_source "
    "ON admin_onboarding_jobs(source_kind, source_id);",
    "CREATE INDEX IF NOT EXISTS idx_admin_onboarding_jobs_status "
    "ON admin_onboarding_jobs(status, available_at);",
    """
    CREATE TABLE IF NOT EXISTS admin_account_identities (
        provider TEXT NOT NULL,
        external_subject TEXT NOT NULL,
        account_id TEXT NOT NULL REFERENCES admin_accounts(id) ON DELETE CASCADE,
        email_at_provider TEXT,
        verified_at TEXT,
        last_login_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (provider, external_subject),
        UNIQUE (account_id, provider)
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_admin_account_identities_account "
    "ON admin_account_identities(account_id);",
)
ONBOARDING_SCHEMA_SQL = "\n".join(ONBOARDING_SCHEMA_STATEMENTS)

SSO_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS admin_sso_transactions (
        id TEXT PRIMARY KEY,
        provider TEXT NOT NULL,
        state_hash TEXT NOT NULL UNIQUE,
        nonce TEXT,
        code_verifier TEXT,
        redirect_uri TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('login', 'bind')),
        account_id TEXT REFERENCES admin_accounts(id) ON DELETE CASCADE,
        expires_at INTEGER NOT NULL,
        consumed_at INTEGER,
        created_at TEXT NOT NULL
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_admin_sso_transactions_expires "
    "ON admin_sso_transactions(expires_at);",
)
SSO_SCHEMA_SQL = "\n".join(SSO_SCHEMA_STATEMENTS)

# V1.6 M17.22：SSO 未提供已验证邮箱时，先要求补录邮箱并验证；只存待登录票据与
# 验证令牌的 SHA-256，不存明文票据、令牌或 provider 令牌。
SSO_EMAIL_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS admin_sso_email_requests (
        id TEXT PRIMARY KEY,
        ticket_hash TEXT NOT NULL UNIQUE,
        provider TEXT NOT NULL,
        external_subject TEXT NOT NULL,
        display_name TEXT NOT NULL DEFAULT '',
        email TEXT COLLATE NOCASE,
        token_hash TEXT UNIQUE,
        expires_at INTEGER NOT NULL,
        consumed_at INTEGER,
        revoked_at INTEGER,
        send_count INTEGER NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0,
        source_ip TEXT,
        user_agent TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_admin_sso_email_requests_expires "
    "ON admin_sso_email_requests(expires_at);",
    "CREATE INDEX IF NOT EXISTS idx_admin_sso_email_requests_email "
    "ON admin_sso_email_requests(email);",
)
SSO_EMAIL_SCHEMA_SQL = "\n".join(SSO_EMAIL_SCHEMA_STATEMENTS)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS admin_accounts (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN ('internal', 'external')),
    login_name TEXT NOT NULL COLLATE NOCASE UNIQUE,
    display_name TEXT NOT NULL DEFAULT '',
    password_hash TEXT,
    status TEXT NOT NULL CHECK(status IN ('invited', 'active', 'disabled')),
    must_change_password INTEGER NOT NULL DEFAULT 0 CHECK(must_change_password IN (0, 1)),
    created_by TEXT,
    created_at TEXT NOT NULL,
    last_login_at TEXT,
    disabled_at TEXT,
    email TEXT COLLATE NOCASE,
    email_verified_at TEXT
);
CREATE TABLE IF NOT EXISTS admin_sessions (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES admin_accounts(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    source_ip TEXT,
    user_agent TEXT,
    revoked_at INTEGER,
    revoke_reason TEXT,
    via TEXT NOT NULL DEFAULT 'password'
);
CREATE INDEX IF NOT EXISTS idx_admin_sessions_account ON admin_sessions(account_id);
CREATE TABLE IF NOT EXISTS admin_auth_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    event TEXT NOT NULL,
    actor_id TEXT,
    target_account_id TEXT,
    login_name TEXT,
    source_ip TEXT,
    user_agent TEXT,
    method TEXT,
    result TEXT NOT NULL,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_admin_auth_events_ts ON admin_auth_events(ts);
CREATE TABLE IF NOT EXISTS admin_account_roles (
    account_id TEXT PRIMARY KEY REFERENCES admin_accounts(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    updated_by TEXT,
    updated_at TEXT NOT NULL
);
""" + CHAT_TURN_LOGS_SCHEMA + REAUTH_TOKENS_SCHEMA + PRICING_SCHEMA_SQL + PRICING_LOOKUP_SCHEMA_SQL + TRACKING_SCHEMA_SQL + SUBSCRIPTION_COST_SCHEMA_SQL + V12_SCHEMA_SQL + INVITATIONS_TABLE_SQL + INVITATIONS_INDEX_SQL + ONBOARDING_SCHEMA_SQL + SSO_SCHEMA_SQL + SSO_EMAIL_SCHEMA_SQL + BALANCE_HISTORY_SCHEMA_SQL


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _migrate_to_v11(conn: sqlite3.Connection) -> None:
    """v10→v11：单事务内幂等升级账号邮箱、重建统一邀请表并创建入驻表。"""
    try:
        conn.execute("BEGIN IMMEDIATE")
        account_cols = {row[1] for row in conn.execute("PRAGMA table_info(admin_accounts)").fetchall()}
        if account_cols:
            if "email" not in account_cols:
                conn.execute("ALTER TABLE admin_accounts ADD COLUMN email TEXT COLLATE NOCASE")
            if "email_verified_at" not in account_cols:
                conn.execute("ALTER TABLE admin_accounts ADD COLUMN email_verified_at TEXT")

        invitation_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='admin_invitations'"
        ).fetchone() is not None
        if not invitation_exists:
            conn.execute(INVITATIONS_TABLE_SQL)
            for statement in INVITATIONS_INDEX_STATEMENTS:
                conn.execute(statement)
        else:
            invitation_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(admin_invitations)").fetchall()
            }
            if "target_type" not in invitation_cols:
                if not {"id", "account_id", "token_hash", "expires_at", "created_at"}.issubset(invitation_cols):
                    raise SchemaError("管理库旧邀请表结构无效。")
                if conn.execute(
                    "SELECT 1 FROM admin_invitations WHERE token_hash IS NULL LIMIT 1"
                ).fetchone() is not None:
                    raise SchemaError("管理库旧邀请令牌哈希为空。")
                if conn.execute(
                    "SELECT 1 FROM admin_invitations GROUP BY token_hash HAVING COUNT(*) > 1 LIMIT 1"
                ).fetchone() is not None:
                    raise SchemaError("管理库旧邀请令牌哈希不唯一。")
                old_count, old_distinct = conn.execute(
                    "SELECT COUNT(*), COUNT(DISTINCT token_hash) FROM admin_invitations"
                ).fetchone()
                for index_row in conn.execute("PRAGMA index_list(admin_invitations)").fetchall():
                    # origin='c' 表示 CREATE INDEX 创建的显式索引；唯一约束自动索引随旧表删除
                    if index_row[3] == "c":
                        conn.execute(f"DROP INDEX IF EXISTS {_quote_ident(index_row[1])}")
                conn.execute("DROP TABLE IF EXISTS admin_invitations_v10_legacy")
                conn.execute("ALTER TABLE admin_invitations RENAME TO admin_invitations_v10_legacy")
                conn.execute(INVITATIONS_TABLE_SQL)
                try:
                    conn.execute(
                        "INSERT INTO admin_invitations("
                        "id, target_type, email, account_id, organization_id, team_id, role, "
                        "initial_team_ids_json, token_hash, expires_at, consumed_at, revoked_at, "
                        "created_by, created_at, updated_at) "
                        "SELECT id, 'account', NULL, account_id, NULL, NULL, NULL, '[]', "
                        "token_hash, expires_at, consumed_at, NULL, created_by, created_at, created_at "
                        "FROM admin_invitations_v10_legacy"
                    )
                except sqlite3.Error as exc:
                    raise SchemaError("管理库旧邀请数据无法迁移。") from exc
                new_count, new_distinct = conn.execute(
                    "SELECT COUNT(*), COUNT(DISTINCT token_hash) FROM admin_invitations"
                ).fetchone()
                if (old_count, old_distinct) != (new_count, new_distinct):
                    raise SchemaError("管理库旧邀请迁移行数或令牌不一致。")
                conn.execute("DROP TABLE admin_invitations_v10_legacy")
            for statement in INVITATIONS_INDEX_STATEMENTS:
                conn.execute(statement)

        for statement in ONBOARDING_SCHEMA_STATEMENTS:
            conn.execute(statement)
        conn.execute("PRAGMA user_version=11")
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def _migrate_to_v12(conn: sqlite3.Connection) -> None:
    """v11→v12：新增 SSO 一次性事务表；单事务幂等升级。"""
    try:
        conn.execute("BEGIN IMMEDIATE")
        for statement in SSO_SCHEMA_STATEMENTS:
            conn.execute(statement)
        conn.execute("PRAGMA user_version=12")
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def _migrate_to_v13(conn: sqlite3.Connection) -> None:
    """v12→v13：新增上游余额 / 额度快照表与索引；单事务幂等升级。"""
    try:
        conn.execute("BEGIN IMMEDIATE")
        for statement in BALANCE_HISTORY_SCHEMA_STATEMENTS:
            conn.execute(statement)
        conn.execute("PRAGMA user_version=13")
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def _migrate_to_v14(conn: sqlite3.Connection) -> None:
    """v13→v14：会话登录方式列与开通任务可重试标记；单事务幂等升级。"""
    try:
        conn.execute("BEGIN IMMEDIATE")
        session_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(admin_sessions)").fetchall()
        }
        if session_cols and "via" not in session_cols:
            conn.execute(
                "ALTER TABLE admin_sessions ADD COLUMN via TEXT NOT NULL DEFAULT 'password'"
            )
        job_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(admin_onboarding_jobs)").fetchall()
        }
        if job_cols and "retryable" not in job_cols:
            conn.execute("ALTER TABLE admin_onboarding_jobs ADD COLUMN retryable INTEGER")
        conn.execute("PRAGMA user_version=14")
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def _migrate_to_v15(conn: sqlite3.Connection) -> None:
    """v14→v15：新增 SSO 邮箱补录与验证表；单事务幂等升级。"""
    try:
        conn.execute("BEGIN IMMEDIATE")
        for statement in SSO_EMAIL_SCHEMA_STATEMENTS:
            conn.execute(statement)
        conn.execute("PRAGMA user_version=15")
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA foreign_keys=ON")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise SchemaError("管理库结构版本高于当前程序支持。")
    if version == 0:
        try:
            conn.executescript(
                "BEGIN IMMEDIATE;\n" + SCHEMA_SQL + f"\nPRAGMA user_version={SCHEMA_VERSION};\nCOMMIT;"
            )
        except sqlite3.Error:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    elif version == 1:
        # v1→v2：新增权限角色表并回填已有内部账号角色；幂等、不修改账号表结构
        now = utc_iso()
        conn.executescript(
            "CREATE TABLE IF NOT EXISTS admin_account_roles ("
            "account_id TEXT PRIMARY KEY REFERENCES admin_accounts(id) ON DELETE CASCADE,"
            "role TEXT NOT NULL, updated_by TEXT, updated_at TEXT NOT NULL);"
        )
        cols = {row[1] for row in conn.execute("PRAGMA table_info(admin_accounts)").fetchall()}
        if {"id", "created_by", "kind"}.issubset(cols):
            conn.execute(
                "INSERT OR IGNORE INTO admin_account_roles(account_id, role, updated_by, updated_at) "
                "SELECT id, 'platform_admin', 'migration', ? FROM admin_accounts "
                "WHERE created_by='bootstrap' AND kind='internal'",
                (now,),
            )
            conn.execute(
                "INSERT OR IGNORE INTO admin_account_roles(account_id, role, updated_by, updated_at) "
                "SELECT id, 'internal_readonly', 'migration', ? FROM admin_accounts WHERE kind='internal'",
                (now,),
            )
        conn.executescript(CHAT_TURN_LOGS_SCHEMA)
        conn.executescript(REAUTH_TOKENS_SCHEMA)
        conn.executescript(PRICING_SCHEMA_SQL)
        conn.executescript(PRICING_LOOKUP_SCHEMA_SQL)
        conn.executescript(TRACKING_SCHEMA_SQL)
        conn.execute("PRAGMA user_version=10")
    elif version == 2:
        # v2→v3：新增对话每轮日志表（M12.8）；幂等，不动已有账号 / 角色数据
        conn.executescript(CHAT_TURN_LOGS_SCHEMA)
        conn.executescript(REAUTH_TOKENS_SCHEMA)
        conn.executescript(PRICING_SCHEMA_SQL)
        conn.executescript(PRICING_LOOKUP_SCHEMA_SQL)
        conn.executescript(TRACKING_SCHEMA_SQL)
        conn.execute("PRAGMA user_version=10")
    elif version == 3:
        # v3→v4：新增敏感操作再认证令牌表（M9.4）；幂等
        conn.executescript(REAUTH_TOKENS_SCHEMA)
        conn.executescript(PRICING_SCHEMA_SQL)
        conn.executescript(PRICING_LOOKUP_SCHEMA_SQL)
        conn.executescript(TRACKING_SCHEMA_SQL)
        conn.execute("PRAGMA user_version=10")
    elif version == 4:
        # v4→v5：统一计价目录 / 规则 / 套餐 / 积分包 / 平台费 / 持有与账本 + M15 跟踪表；幂等
        conn.executescript(PRICING_SCHEMA_SQL)
        conn.executescript(PRICING_LOOKUP_SCHEMA_SQL)
        conn.executescript(TRACKING_SCHEMA_SQL)
        conn.execute("PRAGMA user_version=10")
    if 0 < version < 6:
        # v5→v6：订阅绑定、订阅账单、订阅用量评级与账期分摊（M5.15–M5.18）；幂等
        conn.executescript(SUBSCRIPTION_COST_SCHEMA_SQL)
        conn.execute("PRAGMA user_version=10")
    if 0 < version < 7:
        # v6→v7：V1.2 账号绑定、告警与通知、找回密码令牌；幂等
        conn.executescript(V12_SCHEMA_SQL)
        conn.execute("PRAGMA user_version=10")
    if 0 < version < 8:
        # v7→v8：模型别名与接入点价格绑定（V1.1 阶段 2）；幂等
        conn.executescript(PRICING_LOOKUP_SCHEMA_SQL)
        conn.execute("PRAGMA user_version=10")
    if 0 < version < 10:
        # 成本重算 / 结算单 / 导出表已退场；保留结构版本号以兼容既有管理库。
        conn.execute("PRAGMA user_version=10")
    if 0 < version < 11:
        # v10→v11：账号邮箱、统一邀请表重建与入驻底座表；单事务失败回滚。
        _migrate_to_v11(conn)
    if 0 < version < 12:
        # v11→v12：SSO 一次性事务表；幂等，失败回滚。
        _migrate_to_v12(conn)
    if 0 < version < 13:
        # v12→v13：上游余额 / 额度快照表；幂等，失败回滚。
        _migrate_to_v13(conn)
    if 0 < version < 14:
        # v13→v14：会话登录方式与开通任务可重试标记；幂等，失败回滚。
        _migrate_to_v14(conn)
    if 0 < version < 15:
        # v14→v15：SSO 邮箱补录与验证表；幂等，失败回滚。
        _migrate_to_v15(conn)
    missing: list[str] = []
    for table, columns in REQUIRED_TABLES.items():
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        existing = {row[1] for row in rows}
        if not existing:
            missing.append(table)
            continue
        for col in columns:
            if col not in existing:
                missing.append(f"{table}.{col}")
    if missing:
        raise SchemaError("管理库缺少表或列：" + "、".join(missing))


def _row_to_public_account(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "kind": row["kind"],
        "login_name": row["login_name"],
        "display_name": row["display_name"],
        "status": row["status"],
        "must_change_password": bool(row["must_change_password"]),
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "last_login_at": row["last_login_at"],
        "disabled_at": row["disabled_at"],
        "email": row["email"],
        "email_verified_at": row["email_verified_at"],
    }


class AuthStore:
    """admin.db 的唯一读写入口。每个方法独立打开短连接，写操作用 BEGIN IMMEDIATE 事务。"""

    def __init__(self, db_path: str | os.PathLike[str], now_fn: Callable[[], float] | None = None):
        if not db_path:
            raise AuthError("admin_db_unavailable", 503, "管理库未配置。")
        self.path = str(db_path)
        self._now = now_fn or time.time

    def now(self) -> int:
        return int(self._now())

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @contextmanager
    def _tx(self):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    @contextmanager
    def _ro(self):
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def initialize(self) -> None:
        try:
            parent = Path(self.path).expanduser().resolve().parent
            parent.mkdir(parents=True, exist_ok=True)
            conn = self._connect()
            try:
                _ensure_schema(conn)
            finally:
                conn.close()
        except SchemaError:
            raise
        except (sqlite3.Error, OSError):
            raise AuthError("admin_db_unavailable", 503, "管理库无法打开或初始化。")

    # ── 账号 ──────────────────────────────────────────────
    def _insert_invite(self, conn: sqlite3.Connection, account_id: str, created_by: str | None, now: int) -> dict[str, Any]:
        now_iso = utc_iso(now)
        conn.execute(
            "UPDATE admin_invitations SET revoked_at=?, updated_at=? "
            "WHERE account_id=? AND target_type='account' AND consumed_at IS NULL AND revoked_at IS NULL",
            (now, now_iso, account_id),
        )
        account_row = conn.execute("SELECT email FROM admin_accounts WHERE id=?", (account_id,)).fetchone()
        account_email = account_row["email"] if account_row is not None else None
        token = secrets.token_urlsafe(32)
        invite_id = _new_id("inv_")
        expires_at = now + invite_ttl_seconds()
        conn.execute(
            "INSERT INTO admin_invitations("
            "id, target_type, email, account_id, initial_team_ids_json, token_hash, expires_at, "
            "created_by, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                invite_id, "account", account_email, account_id, "[]", _sha256_hex(token),
                expires_at, created_by, now_iso, now_iso,
            ),
        )
        return {"id": invite_id, "token": token, "expires_at": expires_at}

    def _record_required_audit(
        self, conn: sqlite3.Connection, audit: dict[str, Any] | None,
        *, defaults: dict[str, Any] | None = None, detail_extra: dict[str, Any] | None = None,
    ) -> None:
        """在调用方事务内写必需审计；写不进审计就抛错让整笔事务回滚。"""
        if not audit:
            return
        payload = dict(audit)
        for key, value in (defaults or {}).items():
            if payload.get(key) is None:
                payload[key] = value
        detail = payload.get("detail")
        if detail_extra:
            merged = dict(detail) if isinstance(detail, dict) else {}
            merged.update(detail_extra)
            payload["detail"] = merged
        self.record_auth_event(conn=conn, required=True, **payload)

    def create_account(
        self, login_name: Any, kind: Any = "internal", display_name: Any = "",
        created_by: str | None = None, invite: bool = True, account_id: str | None = None,
        *, email: Any = None, audit: dict[str, Any] | None = None,
        invite_audit: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        if kind not in ACCOUNT_KINDS:
            raise AuthError("invalid_kind", 400, "账号类型只能是 internal 或 external。")
        name = _validate_login_name(login_name)
        shown = _validate_display_name(display_name, name)
        email_value: str | None = None
        if email is not None and not (isinstance(email, str) and email.strip() == ""):
            email_value = normalize_email(email)
        now = self.now()
        if account_id is not None:
            if not isinstance(account_id, str) or not account_id or len(account_id) > 64:
                raise AuthError("invalid_account_id", 400, "账号编号非法。")
            account_id = account_id
        else:
            account_id = _new_id("u-", 6)
        invite_info: dict[str, Any] | None = None
        with self._tx() as conn:
            try:
                conn.execute(
                    "INSERT INTO admin_accounts(id, kind, login_name, display_name, status, must_change_password, "
                    "created_by, created_at, email) VALUES(?,?,?,?,?,?,?,?,?)",
                    (account_id, kind, name, shown, "invited", 0, created_by, utc_iso(now), email_value),
                )
            except sqlite3.IntegrityError as exc:
                if "email" in str(exc).lower():
                    raise AuthError("email_conflict", 409, "邮箱已被其他账号使用。") from exc
                raise AuthError("login_name_conflict", 409, "登录名已存在。") from exc
            if invite:
                invite_info = self._insert_invite(conn, account_id, created_by, now)
            defaults = {"target_account_id": account_id, "login_name": name}
            self._record_required_audit(conn, audit, defaults=defaults)
            if invite_info is not None:
                self._record_required_audit(
                    conn, invite_audit, defaults=defaults,
                    detail_extra={
                        "target_type": "account",
                        "invitation_id": invite_info["id"],
                        "created_account": True,
                        "delivery_status": None,
                    },
                )
        return self.get_account(account_id), invite_info

    def get_account(self, account_id: str) -> dict[str, Any]:
        with self._ro() as conn:
            row = conn.execute(
                "SELECT id, kind, login_name, display_name, password_hash, status, must_change_password, "
                "created_by, created_at, last_login_at, disabled_at, email, email_verified_at "
                "FROM admin_accounts WHERE id=?",
                (account_id,),
            ).fetchone()
        if row is None:
            raise AuthError("account_not_found", 404, "账号不存在。")
        return _row_to_public_account(row)

    def list_accounts(self) -> list[dict[str, Any]]:
        with self._ro() as conn:
            rows = conn.execute(
                "SELECT id, kind, login_name, display_name, password_hash, status, must_change_password, "
                "created_by, created_at, last_login_at, disabled_at, email, email_verified_at "
                "FROM admin_accounts ORDER BY created_at DESC, login_name COLLATE NOCASE ASC"
            ).fetchall()
        return [_row_to_public_account(row) for row in rows]

    def set_account_email(
        self, account_id: str, email: Any, *, verified: bool = False,
        audit: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """规范化设置权威邮箱；空值清除邮箱与验证状态；冲突返回 email_conflict。"""
        now_iso = utc_iso(self.now())
        with self._tx() as conn:
            row = conn.execute(
                "SELECT id, email, email_verified_at FROM admin_accounts WHERE id=?", (account_id,),
            ).fetchone()
            if row is None:
                raise AuthError("account_not_found", 404, "账号不存在。")
            if email is None or (isinstance(email, str) and email.strip() == ""):
                normalized: str | None = None
            else:
                normalized = normalize_email(email)
            if normalized is None:
                verified_at: str | None = None
            elif verified:
                verified_at = now_iso
            elif isinstance(row["email"], str) and row["email"] == normalized:
                verified_at = row["email_verified_at"]
            else:
                verified_at = None
            try:
                conn.execute(
                    "UPDATE admin_accounts SET email=?, email_verified_at=? WHERE id=?",
                    (normalized, verified_at, account_id),
                )
            except sqlite3.IntegrityError:
                raise AuthError("email_conflict", 409, "邮箱已被其他账号使用。")
            self._record_required_audit(
                conn, audit, defaults={"target_account_id": account_id},
                detail_extra={
                    "email_present": bool(normalized),
                    "email_verified": bool(verified_at),
                },
            )
        return self.get_account(account_id)

    def find_account_by_email(self, email: Any) -> dict[str, Any] | None:
        """按权威邮箱查找账号（只匹配 admin_accounts.email，不回退 login_name）。"""
        if not isinstance(email, str) or not email.strip():
            return None
        try:
            normalized = normalize_email(email)
        except AuthError:
            return None
        with self._ro() as conn:
            row = conn.execute(
                "SELECT id, kind, login_name, display_name, password_hash, status, must_change_password, "
                "created_by, created_at, last_login_at, disabled_at, email, email_verified_at "
                "FROM admin_accounts WHERE email=? COLLATE NOCASE",
                (normalized,),
            ).fetchone()
        if row is None:
            return None
        return _row_to_public_account(row)

    def get_account_email_status(self, account_id: str) -> dict[str, Any]:
        with self._ro() as conn:
            row = conn.execute(
                "SELECT email, email_verified_at FROM admin_accounts WHERE id=?", (account_id,),
            ).fetchone()
        if row is None:
            raise AuthError("account_not_found", 404, "账号不存在。")
        return {
            "email": row["email"],
            "email_verified_at": row["email_verified_at"],
            "verified": bool(row["email"] and row["email_verified_at"]),
        }

    def _account_row_by_login(self, conn: sqlite3.Connection, login_name: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM admin_accounts WHERE login_name=? COLLATE NOCASE",
            (login_name.strip(),),
        ).fetchone()

    def authenticate_password(self, login_name: Any, password: Any) -> dict[str, Any] | None:
        if not isinstance(login_name, str) or not isinstance(password, str):
            return None
        name = login_name.strip()
        if not name or not password:
            return None
        with self._ro() as conn:
            row = self._account_row_by_login(conn, name)
        if row is None or row["status"] != "active" or not row["password_hash"]:
            return None
        if not verify_password(password, row["password_hash"]):
            return None
        return _row_to_public_account(row)

    def verify_account_password(self, account_id: str, password: Any) -> bool:
        if not isinstance(password, str) or not password:
            return False
        with self._ro() as conn:
            row = conn.execute("SELECT password_hash, status FROM admin_accounts WHERE id=?", (account_id,)).fetchone()
        if row is None or not row["password_hash"]:
            return False
        return verify_password(password, row["password_hash"])

    # ── 敏感操作再认证（M9.4）────────────────────────────
    def issue_reauth_token(
        self, account_id: str, session_id: str, scope: str, context: str, ttl_seconds: int = 300,
    ) -> dict[str, Any]:
        now = self.now()
        ttl = max(30, min(int(ttl_seconds), 3600))
        token = secrets.token_urlsafe(32)
        with self._tx() as conn:
            # 顺手清理过期一天以上的旧凭证，表不会无限长
            conn.execute("DELETE FROM admin_reauth_tokens WHERE expires_at <= ?", (now - 86400,))
            conn.execute(
                "INSERT INTO admin_reauth_tokens(account_id, session_id, scope, context, token_hash, created_at, expires_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (account_id, session_id, scope, context, _sha256_hex(token), now, now + ttl),
            )
        return {"token": token, "expires_at": now + ttl, "ttl": ttl}

    def consume_reauth_token(
        self, token: Any, account_id: str, session_id: str, scope: str, context: str,
    ) -> tuple[bool, str | None]:
        """核销一次性再认证凭证。返回 (是否通过, 失败原因)；通过后立即标记已用。"""
        if not isinstance(token, str) or not token:
            return False, "missing"
        now = self.now()
        with self._tx() as conn:
            row = conn.execute(
                "SELECT id, account_id, session_id, scope, context, consumed_at, expires_at "
                "FROM admin_reauth_tokens WHERE token_hash=?",
                (_sha256_hex(token),),
            ).fetchone()
            if row is None:
                return False, "invalid"
            if row["account_id"] != account_id or row["session_id"] != session_id:
                return False, "invalid"
            if row["scope"] != scope or row["context"] != context:
                return False, "scope_mismatch"
            if row["consumed_at"] is not None:
                return False, "consumed"
            if row["expires_at"] <= now:
                return False, "expired"
            cur = conn.execute(
                "UPDATE admin_reauth_tokens SET consumed_at=? WHERE id=? AND consumed_at IS NULL",
                (now, row["id"]),
            )
            if cur.rowcount <= 0:
                return False, "consumed"
        return True, None

    def mark_login_success(self, account_id: str) -> None:
        with self._tx() as conn:
            conn.execute("UPDATE admin_accounts SET last_login_at=? WHERE id=?", (utc_iso(self.now()), account_id))

    def issue_invite(
        self, account_id: str, created_by: str | None = None, *,
        audit: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        now = self.now()
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM admin_accounts WHERE id=?", (account_id,)).fetchone()
            if row is None:
                raise AuthError("account_not_found", 404, "账号不存在。")
            if row["status"] == "active":
                raise AuthError("account_active", 409, "账号已激活，重发邀请仅适用于待激活或已停用账号。")
            conn.execute(
                "UPDATE admin_accounts SET status='invited', password_hash=NULL, must_change_password=0, disabled_at=NULL WHERE id=?",
                (account_id,),
            )
            info = self._insert_invite(conn, account_id, created_by, now)
            self._record_required_audit(
                conn, audit,
                defaults={
                    "target_account_id": account_id,
                    "login_name": row["login_name"],
                },
                detail_extra={
                    "target_type": "account",
                    "invitation_id": info["id"],
                    "created_account": False,
                },
            )
        return self.get_account(account_id), info

    def get_invite_info(self, token: Any) -> dict[str, Any]:
        invalid = {"valid": False, "reason": "invalid"}
        if not isinstance(token, str) or not token:
            return invalid
        token_hash = _sha256_hex(token)
        with self._ro() as conn:
            row = conn.execute(
                "SELECT i.id, i.account_id, i.expires_at, i.consumed_at, i.revoked_at, "
                "a.login_name, a.display_name, a.status "
                "FROM admin_invitations i JOIN admin_accounts a ON a.id=i.account_id "
                "WHERE i.token_hash=? AND i.target_type='account'",
                (token_hash,),
            ).fetchone()
        if row is None:
            return invalid
        now = self.now()
        if row["consumed_at"] is not None:
            return {"valid": False, "reason": "used"}
        if row["revoked_at"] is not None:
            return invalid
        if row["expires_at"] <= now:
            return {"valid": False, "reason": "expired"}
        if row["status"] not in ("invited", "disabled"):
            return invalid
        return {
            "valid": True, "reason": "ok", "account_id": row["account_id"],
            "login_name": row["login_name"], "display_name": row["display_name"],
            "expires_at": row["expires_at"],
        }

    def accept_invite(self, token: Any, new_password: Any) -> dict[str, Any]:
        if not isinstance(token, str) or not token:
            raise AuthError("invite_invalid", 400, "邀请链接无效，或账号/目标组织与团队已停用。")
        validate_password_policy(new_password)
        password_hash = hash_password(new_password)
        now = self.now()
        token_hash = _sha256_hex(token)
        with self._tx() as conn:
            row = conn.execute(
                "SELECT i.id, i.account_id, i.expires_at, i.consumed_at, i.revoked_at, a.status "
                "FROM admin_invitations i JOIN admin_accounts a ON a.id=i.account_id "
                "WHERE i.token_hash=? AND i.target_type='account'",
                (token_hash,),
            ).fetchone()
            if row is None:
                raise AuthError("invite_invalid", 400, "邀请链接无效，或账号/目标组织与团队已停用。")
            if row["consumed_at"] is not None:
                raise AuthError("invite_used", 400, "邀请链接已使用。")
            if row["revoked_at"] is not None:
                raise AuthError("invite_invalid", 400, "邀请链接无效，或账号/目标组织与团队已停用。")
            if row["expires_at"] <= now:
                raise AuthError("invite_expired", 400, "邀请链接已过期。")
            if row["status"] not in ("invited", "disabled"):
                raise AuthError("invite_invalid", 400, "邀请链接无效，或账号/目标组织与团队已停用。")
            updated = conn.execute(
                "UPDATE admin_invitations SET consumed_at=?, updated_at=? "
                "WHERE id=? AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at>?",
                (now, utc_iso(now), row["id"], now),
            )
            if updated.rowcount != 1:
                raise AuthError("invite_used", 400, "邀请链接已使用。")
            conn.execute(
                "UPDATE admin_accounts SET password_hash=?, status='active', must_change_password=0, disabled_at=NULL WHERE id=?",
                (password_hash, row["account_id"]),
            )
            conn.execute(
                "UPDATE admin_sessions SET revoked_at=?, revoke_reason='invite_accepted' WHERE account_id=? AND revoked_at IS NULL",
                (now, row["account_id"]),
            )
            account_id = row["account_id"]
        return self.get_account(account_id)

    def set_account_status(
        self, account_id: str, enabled: bool, *, audit: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """停用 / 启用账号；给了 audit 就与状态变更同事务写审计，写不进审计整笔回滚。"""
        now = self.now()
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM admin_accounts WHERE id=?", (account_id,)).fetchone()
            if row is None:
                raise AuthError("account_not_found", 404, "账号不存在。")
            if enabled:
                new_status = "active" if row["password_hash"] else "invited"
                conn.execute("UPDATE admin_accounts SET status=?, disabled_at=NULL WHERE id=?", (new_status, account_id))
            else:
                conn.execute(
                    "UPDATE admin_accounts SET status='disabled', disabled_at=? WHERE id=?",
                    (utc_iso(now), account_id),
                )
                conn.execute(
                    "UPDATE admin_sessions SET revoked_at=?, revoke_reason='account_disabled' WHERE account_id=? AND revoked_at IS NULL",
                    (now, account_id),
                )
            if audit:
                self.record_auth_event(conn=conn, required=True, **audit)
        return self.get_account(account_id)

    def admin_reset_password(
        self, account_id: str, new_password: Any, *, audit: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """管理员重置密码并强制下次改密；给了 audit 就与重置同事务写审计，写不进整笔回滚。"""
        validate_password_policy(new_password)
        new_hash = hash_password(new_password)
        now = self.now()
        with self._tx() as conn:
            row = conn.execute("SELECT id, status FROM admin_accounts WHERE id=?", (account_id,)).fetchone()
            if row is None:
                raise AuthError("account_not_found", 404, "账号不存在。")
            if row["status"] != "active":
                raise AuthError("account_not_active", 409, "仅已激活账号可由管理员重置密码。")
            conn.execute(
                "UPDATE admin_accounts SET password_hash=?, must_change_password=1 WHERE id=?",
                (new_hash, account_id),
            )
            conn.execute(
                "UPDATE admin_sessions SET revoked_at=?, revoke_reason='password_reset' WHERE account_id=? AND revoked_at IS NULL",
                (now, account_id),
            )
            if audit:
                self.record_auth_event(conn=conn, required=True, **audit)
        return self.get_account(account_id)

    def change_password(
        self, account_id: str, current_password: Any, new_password: Any,
        current_session_id: str | None = None, *, via: str = "password",
        audit: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if via != "password":
            raise AuthError(
                "password_change_requires_password", 403,
                "单点登录会话不能修改本地密码，请通过身份提供商管理登录方式。",
            )
        if not isinstance(current_password, str) or not current_password:
            raise AuthError("current_password_invalid", 400, "当前密码不正确。")
        validate_password_policy(new_password)
        with self._ro() as conn:
            row = conn.execute("SELECT password_hash, status FROM admin_accounts WHERE id=?", (account_id,)).fetchone()
        if row is None:
            raise AuthError("account_not_found", 404, "账号不存在。")
        if row["status"] != "active" or not row["password_hash"] or not verify_password(current_password, row["password_hash"]):
            raise AuthError("current_password_invalid", 400, "当前密码不正确。")
        if new_password == current_password or verify_password(new_password, row["password_hash"]):
            raise AuthError("password_same", 400, "新密码不能与当前密码相同。")
        new_hash = hash_password(new_password)
        now = self.now()
        with self._tx() as conn:
            cur = conn.execute("SELECT password_hash FROM admin_accounts WHERE id=?", (account_id,)).fetchone()
            if cur is None or cur["password_hash"] != row["password_hash"]:
                raise AuthError("password_state_changed", 409, "密码状态已变化，请重新登录后再试。")
            conn.execute(
                "UPDATE admin_accounts SET password_hash=?, must_change_password=0 WHERE id=?",
                (new_hash, account_id),
            )
            if current_session_id:
                revoked = conn.execute(
                    "UPDATE admin_sessions SET revoked_at=?, revoke_reason='password_changed' "
                    "WHERE account_id=? AND id<>? AND revoked_at IS NULL",
                    (now, account_id, current_session_id),
                )
            else:
                revoked = conn.execute(
                    "UPDATE admin_sessions SET revoked_at=?, revoke_reason='password_changed' WHERE account_id=? AND revoked_at IS NULL",
                    (now, account_id),
                )
            self._record_required_audit(
                conn, audit,
                defaults={"actor_id": account_id, "target_account_id": account_id},
                detail_extra={"revoked_other_sessions": int(revoked.rowcount or 0)},
            )
        return self.get_account(account_id)

    # ── 找回密码令牌（M14.13）────────────────────────────────
    def find_account_by_login(self, login_name: Any) -> dict[str, Any] | None:
        if not isinstance(login_name, str) or not login_name.strip():
            return None
        with self._ro() as conn:
            row = self._account_row_by_login(conn, login_name)
        if row is None:
            return None
        return {"id": row["id"], "kind": row["kind"], "status": row["status"], "login_name": row["login_name"]}

    def issue_password_reset(
        self, account_id: str, ttl_seconds: int = 600, *,
        audit: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """签发一次性重置令牌（只存 SHA-256，10 分钟有效）；内部账号不走自助找回。"""
        now = self.now()
        token = secrets.token_urlsafe(32)
        token_hash = _sha256_hex(token)
        now_iso = utc_iso(now)
        expires_at = utc_iso(now + int(ttl_seconds))
        token_id = _new_id("prt_", 12)
        with self._tx() as conn:
            row = conn.execute("SELECT id, kind, status, login_name FROM admin_accounts WHERE id=?", (account_id,)).fetchone()
            if row is None:
                raise AuthError("account_not_found", 404, "账号不存在。")
            if row["kind"] != "external":
                raise AuthError("reset_not_applicable", 400, "内部账号不提供自助找回，请由管理员重置密码或走单点登录。")
            if row["status"] != "active":
                raise AuthError("account_not_active", 409, "仅已激活账号可以找回密码。")
            conn.execute(
                "UPDATE password_reset_tokens SET consumed_at=? WHERE account_id=? AND consumed_at IS NULL",
                (now_iso, account_id),
            )
            conn.execute(
                "INSERT INTO password_reset_tokens (id, account_id, token_hash, expires_at, consumed_at, created_at) "
                "VALUES (?,?,?,?,NULL,?)",
                (token_id, account_id, token_hash, expires_at, now_iso),
            )
            self._record_required_audit(
                conn, audit,
                defaults={
                    "target_account_id": account_id,
                    "login_name": row["login_name"],
                },
            )
        return {"token": token, "expires_at": expires_at, "ttl_seconds": int(ttl_seconds)}

    def get_password_reset_info(self, token: Any) -> dict[str, Any]:
        invalid = {"valid": False, "reason": "invalid"}
        if not isinstance(token, str) or not token:
            return invalid
        now_iso = utc_iso(self.now())
        with self._ro() as conn:
            row = conn.execute(
                "SELECT t.id, t.account_id, t.expires_at, t.consumed_at, a.login_name, a.display_name, a.status, a.kind "
                "FROM password_reset_tokens t JOIN admin_accounts a ON a.id=t.account_id WHERE t.token_hash=?",
                (_sha256_hex(token),),
            ).fetchone()
        if row is None:
            return invalid
        if row["consumed_at"] is not None:
            return {"valid": False, "reason": "used"}
        if row["expires_at"] <= now_iso:
            return {"valid": False, "reason": "expired"}
        if row["status"] != "active" or row["kind"] != "external":
            return invalid
        return {
            "valid": True,
            "reason": "ok",
            "account_id": row["account_id"],
            "login_name": row["login_name"],
            "display_name": row["display_name"],
            "expires_at": row["expires_at"],
        }

    def consume_password_reset(
        self, token: Any, new_password: Any, *, audit: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """核销重置令牌并设置新密码：撤销全部会话、写审计；令牌只能成功消费一次。"""
        if not isinstance(token, str) or not token:
            raise AuthError("reset_invalid", 400, "重置链接无效。")
        validate_password_policy(new_password)
        new_hash = hash_password(new_password)
        now = self.now()
        now_iso = utc_iso(now)
        with self._tx() as conn:
            row = conn.execute(
                "SELECT t.id, t.account_id, t.expires_at, t.consumed_at, a.status, a.kind, a.login_name "
                "FROM password_reset_tokens t JOIN admin_accounts a ON a.id=t.account_id WHERE t.token_hash=?",
                (_sha256_hex(token),),
            ).fetchone()
            if row is None:
                raise AuthError("reset_invalid", 400, "重置链接无效。")
            if row["consumed_at"] is not None:
                raise AuthError("reset_used", 400, "重置链接已使用。")
            if row["expires_at"] <= now_iso:
                raise AuthError("reset_expired", 400, "重置链接已过期。")
            if row["status"] != "active" or row["kind"] != "external":
                raise AuthError("reset_invalid", 400, "重置链接无效。")
            updated = conn.execute(
                "UPDATE password_reset_tokens SET consumed_at=? WHERE id=? AND consumed_at IS NULL",
                (now_iso, row["id"]),
            )
            if updated.rowcount != 1:
                raise AuthError("reset_used", 400, "重置链接已使用。")
            conn.execute(
                "UPDATE admin_accounts SET password_hash=?, must_change_password=0, status='active', disabled_at=NULL WHERE id=?",
                (new_hash, row["account_id"]),
            )
            revoked = conn.execute(
                "UPDATE admin_sessions SET revoked_at=?, revoke_reason='password_reset' "
                "WHERE account_id=? AND revoked_at IS NULL",
                (now, row["account_id"]),
            )
            account_id = row["account_id"]
            self._record_required_audit(
                conn, audit,
                defaults={
                    "actor_id": account_id,
                    "target_account_id": account_id,
                    "login_name": row["login_name"],
                },
                detail_extra={"revoked_sessions": int(revoked.rowcount or 0)},
            )
        return self.get_account(account_id)

    # ── 会话 ──────────────────────────────────────────────
    def create_session(
        self, account_id: str, source_ip: Any = None, user_agent: Any = None,
        idle_ttl: int | None = None, max_ttl: int | None = None, *, via: str = "password",
    ) -> dict[str, Any]:
        if via not in ("password", "sso"):
            raise AuthError("invalid_session_via", 400, "会话登录方式无效。")
        now = self.now()
        idle_value = int(idle_ttl) if idle_ttl is not None else session_idle_ttl_seconds()
        max_value = int(max_ttl) if max_ttl is not None else session_max_ttl_seconds()
        if idle_value < 60 or max_value < 60:
            raise AuthError("invalid_ttl", 400, "会话时长无效。")
        token = secrets.token_urlsafe(32)
        session_id = _new_id("sess_", 8)
        expires_at = now + max_value
        with self._tx() as conn:
            row = conn.execute("SELECT status, password_hash FROM admin_accounts WHERE id=?", (account_id,)).fetchone()
            if row is None or row["status"] != "active":
                raise AuthError("account_not_active", 403, "账号未激活或已停用。")
            if not row["password_hash"]:
                identity_count = conn.execute(
                    "SELECT COUNT(*) FROM admin_account_identities WHERE account_id=?", (account_id,),
                ).fetchone()[0]
                if int(identity_count or 0) == 0:
                    raise AuthError("account_not_active", 403, "账号未激活或已停用。")
            active = conn.execute(
                "SELECT id, last_seen_at FROM admin_sessions WHERE account_id=? AND revoked_at IS NULL "
                "AND expires_at>? AND last_seen_at>? ORDER BY last_seen_at ASC, created_at ASC",
                (account_id, now, now - idle_value),
            ).fetchall()
            limit = max_sessions_per_account()
            overflow = len(active) - limit + 1
            if overflow > 0:
                for old in active[:overflow]:
                    conn.execute(
                        "UPDATE admin_sessions SET revoked_at=?, revoke_reason='session_cap' WHERE id=? AND revoked_at IS NULL",
                        (now, old["id"]),
                    )
            conn.execute(
                "INSERT INTO admin_sessions(id, account_id, token_hash, created_at, expires_at, last_seen_at, source_ip, user_agent, via) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (session_id, account_id, _sha256_hex(token), now, expires_at, now, _clean_ip(source_ip), _clean_ua(user_agent), via),
            )
        return {
            "id": session_id, "token": token, "expires_at": expires_at,
            "ttl": max_value, "idle_ttl": idle_value, "via": via,
        }

    def resolve_session(self, token: Any) -> dict[str, Any] | None:
        if not isinstance(token, str) or not token:
            return None
        token_hash = _sha256_hex(token)
        now = self.now()
        idle_value = session_idle_ttl_seconds()
        with self._tx() as conn:
            row = conn.execute(
                "SELECT s.*, a.kind, a.login_name, a.display_name, a.must_change_password, "
                "a.status AS account_status, a.email, a.email_verified_at "
                "FROM admin_sessions s JOIN admin_accounts a ON a.id=s.account_id WHERE s.token_hash=?",
                (token_hash,),
            ).fetchone()
            if row is None:
                return None
            if row["revoked_at"] is not None:
                return None
            if row["account_status"] != "active":
                return None
            if row["expires_at"] <= now:
                conn.execute(
                    "UPDATE admin_sessions SET revoked_at=?, revoke_reason='expired' WHERE id=? AND revoked_at IS NULL",
                    (now, row["id"]),
                )
                return None
            if row["last_seen_at"] <= now - idle_value:
                conn.execute(
                    "UPDATE admin_sessions SET revoked_at=?, revoke_reason='idle_expired' WHERE id=? AND revoked_at IS NULL",
                    (now, row["id"]),
                )
                return None
            conn.execute("UPDATE admin_sessions SET last_seen_at=? WHERE id=?", (now, row["id"]))
            return {
                "account_id": row["account_id"],
                "kind": row["kind"],
                "login_name": row["login_name"],
                "display_name": row["display_name"],
                "session_id": row["id"],
                "via": row["via"] or "password",
                "expires_at": row["expires_at"],
                "idle_expires_at": min(row["expires_at"], now + idle_value),
                "idle_ttl": idle_value,
                "must_change_password": bool(row["must_change_password"]),
                "email": row["email"],
                "email_verified_at": row["email_verified_at"],
            }

    def list_sessions(self, account_id: str, current_session_id: str | None = None) -> list[dict[str, Any]]:
        now = self.now()
        idle_value = session_idle_ttl_seconds()
        with self._ro() as conn:
            rows = conn.execute(
                "SELECT id, created_at, expires_at, last_seen_at, source_ip, user_agent, via "
                "FROM admin_sessions WHERE account_id=? AND revoked_at IS NULL AND expires_at>? AND last_seen_at>? "
                "ORDER BY last_seen_at DESC, created_at DESC",
                (account_id, now, now - idle_value),
            ).fetchall()
        result = []
        for row in rows:
            result.append({
                "id": row["id"],
                "created_at": row["created_at"],
                "expires_at": row["expires_at"],
                "last_seen_at": row["last_seen_at"],
                "source_ip": row["source_ip"],
                "user_agent": row["user_agent"],
                "via": row["via"] or "password",
                "is_current": bool(current_session_id and row["id"] == current_session_id),
            })
        return result

    def revoke_session(
        self, session_id: str, account_id: str, reason: str = "kicked", *,
        audit: dict[str, Any] | None = None,
    ) -> bool:
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE admin_sessions SET revoked_at=?, revoke_reason=? WHERE id=? AND account_id=? AND revoked_at IS NULL",
                (self.now(), reason, session_id, account_id),
            )
            if cur.rowcount > 0:
                self._record_required_audit(conn, audit)
            return cur.rowcount > 0

    def revoke_session_by_token(self, token: Any, reason: str = "logout") -> str | None:
        if not isinstance(token, str) or not token:
            return None
        with self._tx() as conn:
            row = conn.execute(
                "SELECT id, account_id FROM admin_sessions WHERE token_hash=? AND revoked_at IS NULL",
                (_sha256_hex(token),),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE admin_sessions SET revoked_at=?, revoke_reason=? WHERE id=?",
                (self.now(), reason, row["id"]),
            )
            return row["account_id"]

    def revoke_other_sessions(
        self, account_id: str, keep_session_id: str, reason: str = "revoke_others", *,
        audit: dict[str, Any] | None = None,
    ) -> int:
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE admin_sessions SET revoked_at=?, revoke_reason=? WHERE account_id=? AND id<>? AND revoked_at IS NULL",
                (self.now(), reason, account_id, keep_session_id),
            )
            count = int(cur.rowcount or 0)
            self._record_required_audit(
                conn, audit, detail_extra={"revoked_others": count},
            )
            return count

    def revoke_all_sessions(
        self, account_id: str, reason: str, *, audit: dict[str, Any] | None = None,
    ) -> int:
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE admin_sessions SET revoked_at=?, revoke_reason=? WHERE account_id=? AND revoked_at IS NULL",
                (self.now(), reason, account_id),
            )
            count = int(cur.rowcount or 0)
            self._record_required_audit(
                conn, audit, detail_extra={"revoked_all": count},
            )
            return count

    # ── 审计 ──────────────────────────────────────────────
    def record_auth_event(
        self, event: str, *, actor_id: str | None = None, target_account_id: str | None = None,
        login_name: str | None = None, source_ip: Any = None, user_agent: Any = None,
        method: str | None = None, result: str = "success", detail: Any = None,
        conn: sqlite3.Connection | None = None, required: bool = False,
    ) -> int | None:
        detail_text: str | None = None
        if detail is not None:
            try:
                detail_text = json.dumps(detail, ensure_ascii=False, sort_keys=True)
            except (TypeError, ValueError):
                detail_text = None
        params = (
            utc_iso(self.now()), str(event), actor_id, target_account_id,
            (login_name.strip() if isinstance(login_name, str) and login_name.strip() else None),
            _clean_ip(source_ip), _clean_ua(user_agent), method, result, detail_text,
        )
        sql = (
            "INSERT INTO admin_auth_events(ts, event, actor_id, target_account_id, login_name, source_ip, user_agent, method, result, detail) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)"
        )
        try:
            if conn is not None:
                cur = conn.execute(sql, params)
                return cur.lastrowid
            with self._tx() as own_conn:
                cur = own_conn.execute(sql, params)
                return cur.lastrowid
        except sqlite3.Error:
            if required:
                raise
            return None

    def list_auth_events(self, limit: int = 200, event: str | None = None, account_id: str | None = None) -> list[dict[str, Any]]:
        try:
            lim = int(limit)
        except (TypeError, ValueError):
            lim = 200
        lim = max(1, min(200, lim))
        clauses: list[str] = []
        args: list[Any] = []
        if event:
            clauses.append("event=?")
            args.append(event)
        if account_id:
            clauses.append(
                "(actor_id=? OR target_account_id=? OR login_name=(SELECT login_name FROM admin_accounts WHERE id=?))"
            )
            args.extend([account_id, account_id, account_id])
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._ro() as conn:
            rows = conn.execute(
                "SELECT id, ts, event, actor_id, target_account_id, login_name, source_ip, user_agent, method, result, detail "
                f"FROM admin_auth_events{where} ORDER BY id DESC LIMIT ?",
                (*args, lim),
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            if item.get("detail"):
                try:
                    item["detail"] = json.loads(item["detail"])
                except (TypeError, ValueError):
                    pass
            out.append(item)
        return out


class LoginRateLimiter:
    """登录失败限流：来源 IP 与「来源 IP + 登录名」两维度。

    - 单个账号 10 次失败只封该账号对；它的失败不把整个 IP 拉黑。
    - 同 IP 出现多个账号的失败合计达到阈值时才封 IP。
    """

    def __init__(
        self,
        window_seconds: int | None = None,
        limit: int | None = None,
        lock_seconds: int | None = None,
        clock: Callable[[], float] | None = None,
    ):
        self.window = window_seconds if window_seconds is not None else _env_int("LOGIN_FAIL_WINDOW_SECONDS", 60, minimum=1, maximum=86400)
        self.limit = limit if limit is not None else _env_int("LOGIN_FAIL_LIMIT", 10, minimum=1, maximum=1000)
        self.lock_seconds = lock_seconds if lock_seconds is not None else _env_int("LOGIN_LOCK_SECONDS", 300, minimum=1, maximum=86400)
        self._clock = clock or time.time
        self._lock = threading.Lock()
        self._pair_failures: dict[tuple[str, str], list[float]] = {}
        self._pair_blocked: dict[tuple[str, str], float] = {}
        self._ip_entries: dict[str, list[tuple[float, str]]] = {}
        self._ip_blocked: dict[str, float] = {}

    @staticmethod
    def _ip_key(source_ip: Any) -> str:
        return (source_ip or "unknown")[:64]

    @staticmethod
    def _name_key(login_name: Any) -> str:
        return login_name.strip().lower() if isinstance(login_name, str) else ""

    def _prune(self, now: float) -> None:
        cutoff = now - self.window
        for key in list(self._pair_blocked):
            if self._pair_blocked[key] <= now:
                self._pair_blocked.pop(key, None)
        for key in list(self._ip_blocked):
            if self._ip_blocked[key] <= now:
                self._ip_blocked.pop(key, None)
        for key, items in list(self._pair_failures.items()):
            kept = [t for t in items if t > cutoff]
            if kept:
                self._pair_failures[key] = kept
            else:
                self._pair_failures.pop(key, None)
        for ip, entries in list(self._ip_entries.items()):
            kept = [(t, n) for t, n in entries if t > cutoff]
            if kept:
                self._ip_entries[ip] = kept
            else:
                self._ip_entries.pop(ip, None)

    def retry_after(self, source_ip: Any, login_name: Any) -> int | None:
        now = self._clock()
        ip = self._ip_key(source_ip)
        pair = (ip, self._name_key(login_name))
        with self._lock:
            self._prune(now)
            waits = []
            if pair in self._pair_blocked:
                waits.append(self._pair_blocked[pair] - now)
            if ip in self._ip_blocked:
                waits.append(self._ip_blocked[ip] - now)
            if not waits:
                return None
            return max(1, int(math.ceil(max(waits))))

    def record_failure(self, source_ip: Any, login_name: Any) -> int | None:
        now = self._clock()
        ip = self._ip_key(source_ip)
        name = self._name_key(login_name)
        pair = (ip, name)
        with self._lock:
            self._prune(now)
            if pair in self._pair_blocked:
                return max(1, int(math.ceil(self._pair_blocked[pair] - now)))
            items = self._pair_failures.setdefault(pair, [])
            items.append(now)
            if len(items) >= self.limit:
                self._pair_blocked[pair] = now + self.lock_seconds
                self._pair_failures.pop(pair, None)
                return self.lock_seconds
            if name:
                entries = self._ip_entries.setdefault(ip, [])
                entries.append((now, name))
                if len(entries) >= self.limit and len({n for _, n in entries}) >= 2:
                    self._ip_blocked[ip] = now + self.lock_seconds
                    return self.lock_seconds
            return None

    def clear(self, source_ip: Any, login_name: Any) -> None:
        now = self._clock()
        ip = self._ip_key(source_ip)
        name = self._name_key(login_name)
        with self._lock:
            self._prune(now)
            self._pair_failures.pop((ip, name), None)
            self._pair_blocked.pop((ip, name), None)
            if ip in self._ip_entries:
                kept = [(t, n) for t, n in self._ip_entries[ip] if n != name]
                if kept:
                    self._ip_entries[ip] = kept
                else:
                    self._ip_entries.pop(ip, None)


def admin_db_path_from_env() -> str:
    return os.environ.get("ADMIN_DB", "").strip()
