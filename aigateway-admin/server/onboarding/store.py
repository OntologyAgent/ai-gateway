"""管理库 v12 入驻仓储：邮件配置、模板、投递、策略、注册请求、邀请、任务与外部身份。

与 `AuthStore` 共用 ADMIN_DB 连接、事务、busy_timeout 与时间注入；不保存任何明文令牌、
密码或 SMTP 授权码，不执行业务编排。所有时间均通过注入的 `now_fn` 获取。
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable, Mapping
from typing import Any

from server.auth.store import (
    AuthError,
    AuthStore,
    _clean_ip,
    _env_int,
    _new_id,
    invite_ttl_seconds,
    normalize_email,
    utc_iso,
)

REGISTRATION_TTL_SECONDS_DEFAULT = 30 * 60
TEMPLATE_KEYS = ("account_invite", "organization_invite", "team_invite")
MAIL_TYPES = (
    "account_invite", "organization_invite", "team_invite",
    "registration_verify", "password_reset", "alert", "test",
)
MAIL_STATUSES = ("pending", "sending", "sent", "failed")
SECURITY_MODES = ("ssl", "starttls", "none")
INVITATION_TARGETS = ("account", "organization", "team")
INVITATION_STATUSES = ("pending", "expired", "revoked", "applying", "accepted", "failed")
JOB_SOURCE_KINDS = ("registration", "invitation")
JOB_STATUSES = ("pending", "running", "applied", "failed")
ERROR_CODE_MAX = 128
TOKEN_HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")

_INVITATION_SELECT = (
    "SELECT i.*, a.login_name AS account_login_name, "
    "a.display_name AS account_display_name, a.status AS account_status, "
    "j.status AS job_status, j.last_error AS job_last_error "
    "FROM admin_invitations i "
    "LEFT JOIN admin_accounts a ON a.id = i.account_id "
    "LEFT JOIN admin_onboarding_jobs j ON j.idempotency_key = ('invitation:' || i.id) "
)


def registration_ttl_seconds() -> int:
    return _env_int(
        "REGISTRATION_TTL_SECONDS",
        REGISTRATION_TTL_SECONDS_DEFAULT,
        minimum=60,
        maximum=7 * 24 * 3600,
    )


def _validate_token_hash(value: Any) -> str:
    if not isinstance(value, str):
        raise AuthError("invalid_token_hash", 400, "令牌哈希无效。")
    normalized = value.strip().lower()
    if not TOKEN_HASH_PATTERN.fullmatch(normalized):
        raise AuthError("invalid_token_hash", 400, "令牌哈希无效。")
    return normalized


def _clean_error_code(value: Any) -> str:
    if not isinstance(value, str):
        raise AuthError("invalid_error_code", 400, "错误码无效。")
    code = value.strip()
    if (
        not code
        or len(code) > ERROR_CODE_MAX
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in code)
    ):
        raise AuthError("invalid_error_code", 400, "错误码无效。")
    return code


def _require_int(value: Any, code: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise AuthError(code, 400, "整数参数无效。")
    if minimum is not None and value < minimum:
        raise AuthError(code, 400, "整数参数无效。")
    return value


def _require_positive_int(value: Any, code: str) -> int:
    return _require_int(value, code, minimum=1)


def _clamp_limit(limit: Any, default: int = 100, maximum: int = 500) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        value = default
    return max(1, min(maximum, value))


def _optional_str(value: Any, code: str, field: str = "字段") -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise AuthError(code, 400, f"{field}无效。")
    return value


def _require_str(value: Any, code: str, field: str = "字段") -> str:
    if not isinstance(value, str):
        raise AuthError(code, 400, f"{field}无效。")
    return value


def _coerce_str_list(value: Any, code: str) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            raise AuthError(code, 400, "列表字段必须是 JSON 数组。")
    if not isinstance(value, (list, tuple)):
        raise AuthError(code, 400, "列表字段必须是数组。")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise AuthError(code, 400, "列表元素必须是字符串。")
        result.append(item)
    return result


def _flag(value: Any, code: str) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int) and value in (0, 1):
        return value
    raise AuthError(code, 400, "开关字段无效。")


def _default_mail_settings() -> dict[str, Any]:
    return {
        "enabled": False,
        "host": "",
        "port": 0,
        "security": "starttls",
        "username": None,
        "password_ciphertext": None,
        "password_set_at": None,
        "from_address": "",
        "from_name": "",
        "reply_to": None,
        "public_base_url": "",
        "site_name": "",
        "support_email": None,
        "updated_by": None,
        "updated_at": None,
        "created_at": None,
    }


def _row_to_mail_settings(row: sqlite3.Row | Mapping[str, Any], *, include_secret: bool) -> dict[str, Any]:
    record = dict(row)
    ciphertext = record["password_ciphertext"]
    result = {
        "enabled": bool(record["enabled"]),
        "host": record["host"],
        "port": int(record["port"]),
        "security": record["security"],
        "username": record["username"],
        "password_configured": bool(ciphertext),
        "password_set_at": record["password_set_at"],
        "from_address": record["from_address"],
        "from_name": record["from_name"],
        "reply_to": record["reply_to"],
        "public_base_url": record["public_base_url"],
        "site_name": record["site_name"],
        "support_email": record["support_email"],
        "updated_by": record["updated_by"],
        "updated_at": record["updated_at"],
        "created_at": record["created_at"],
    }
    if include_secret:
        result["password_ciphertext"] = ciphertext
    return result


def _row_to_template(row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
    record = dict(row)
    return {
        "template_key": record["template_key"],
        "subject": record["subject"],
        "html_body": record["html_body"],
        "text_body": record["text_body"],
        "version": int(record["version"]),
        "updated_by": record["updated_by"],
        "updated_at": record["updated_at"],
    }


def _row_to_delivery(row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
    record = dict(row)
    record["attempts"] = int(record["attempts"])
    return record


def _default_policy() -> dict[str, Any]:
    return {
        "self_registration_enabled": False,
        "allowed_email_domains": [],
        "default_account_kind": "internal",
        "default_role": "internal_member",
        "default_organization_id": "",
        "default_org_role": "org_member",
        "default_team_id": "",
        "default_team_role": "user",
        "default_project_id": None,
        "default_models": [],
        "updated_by": None,
        "updated_at": None,
    }


def _row_to_policy(row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
    record = dict(row)
    try:
        domains = json.loads(record["allowed_email_domains_json"])
        models = json.loads(record["default_models_json"])
    except (TypeError, ValueError):
        raise AuthError("invalid_onboarding_policy", 500, "入驻策略数据损坏。")
    if not isinstance(domains, list) or not isinstance(models, list):
        raise AuthError("invalid_onboarding_policy", 500, "入驻策略数据损坏。")
    project_id = record["default_project_id"]
    return {
        "self_registration_enabled": bool(record["self_registration_enabled"]),
        "allowed_email_domains": domains,
        "default_account_kind": record["default_account_kind"],
        "default_role": record["default_role"],
        "default_organization_id": record["default_organization_id"],
        "default_org_role": record["default_org_role"],
        "default_team_id": record["default_team_id"],
        "default_team_role": record["default_team_role"],
        "default_project_id": project_id if project_id not in (None, "") else None,
        "default_models": models,
        "updated_by": record["updated_by"],
        "updated_at": record["updated_at"],
    }


def derive_registration_request_status(record: Mapping[str, Any], now: int) -> str:
    if record.get("consumed_at") is not None:
        return "consumed"
    if record.get("revoked_at") is not None:
        return "revoked"
    if int(record["expires_at"]) <= int(now):
        return "expired"
    return "pending"


def derive_invitation_status(
    invitation: Mapping[str, Any],
    *,
    job_status: str | None = None,
    now: int,
) -> str:
    if invitation.get("consumed_at") is not None:
        if job_status == "applied":
            return "accepted"
        if job_status == "failed":
            return "failed"
        if job_status in ("pending", "running"):
            return "applying"
        # 旧账号激活邀请消费即完成，没有开通任务
        return "accepted" if invitation.get("target_type") == "account" else "applying"
    if invitation.get("revoked_at") is not None:
        return "revoked"
    if int(invitation["expires_at"]) <= int(now):
        return "expired"
    return "pending"


def _row_to_invitation(row: sqlite3.Row | Mapping[str, Any], now: int) -> dict[str, Any]:
    record = dict(row)
    try:
        initial_teams = json.loads(record.get("initial_team_ids_json") or "[]")
    except (TypeError, ValueError):
        raise AuthError("invalid_invitation_record", 500, "邀请记录损坏。")
    if not isinstance(initial_teams, list) or any(not isinstance(item, str) for item in initial_teams):
        raise AuthError("invalid_invitation_record", 500, "邀请记录损坏。")
    result = {
        "id": record["id"],
        "target_type": record["target_type"],
        "email": record["email"],
        "account_id": record["account_id"],
        "organization_id": record["organization_id"],
        "team_id": record["team_id"],
        "role": record["role"],
        "initial_team_ids": initial_teams,
        "token_hash": record["token_hash"],
        "expires_at": record["expires_at"],
        "consumed_at": record["consumed_at"],
        "revoked_at": record["revoked_at"],
        "created_by": record["created_by"],
        "created_at": record["created_at"],
        "updated_at": record["updated_at"],
        "account_login_name": record.get("account_login_name"),
        "account_display_name": record.get("account_display_name"),
        "account_status": record.get("account_status"),
        "job_status": record.get("job_status"),
        "job_last_error": record.get("job_last_error"),
    }
    result["status"] = derive_invitation_status(
        result, job_status=result["job_status"], now=now,
    )
    return result


def _serialize_job_payload(payload: Any) -> str:
    if isinstance(payload, Mapping):
        try:
            return json.dumps(dict(payload), ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            raise AuthError("invalid_job_payload", 400, "任务数据无法序列化。")
    if isinstance(payload, str):
        try:
            parsed = json.loads(payload)
        except ValueError:
            raise AuthError("invalid_job_payload", 400, "任务数据不是合法 JSON。")
        if not isinstance(parsed, dict):
            raise AuthError("invalid_job_payload", 400, "任务数据必须是 JSON 对象。")
        return json.dumps(parsed, ensure_ascii=False, sort_keys=True)
    raise AuthError("invalid_job_payload", 400, "任务数据必须是 JSON 对象。")


def _row_to_job(row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
    record = dict(row)
    try:
        payload = json.loads(record["payload_json"])
    except (TypeError, ValueError):
        raise AuthError("onboarding_job_payload_invalid", 500, "开通任务数据损坏。")
    if not isinstance(payload, dict):
        raise AuthError("onboarding_job_payload_invalid", 500, "开通任务数据损坏。")
    return {
        "id": record["id"],
        "source_kind": record["source_kind"],
        "source_id": record["source_id"],
        "idempotency_key": record["idempotency_key"],
        "payload": payload,
        "status": record["status"],
        "attempts": int(record["attempts"]),
        "last_error": record["last_error"],
        "available_at": record["available_at"],
        "lease_until": record["lease_until"],
        "created_at": record["created_at"],
        "updated_at": record["updated_at"],
        "applied_at": record["applied_at"],
        "retryable": (
            None if record.get("retryable") is None else bool(record.get("retryable"))
        ),
    }


def _clean_identity_part(value: Any) -> str:
    if not isinstance(value, str):
        raise AuthError("invalid_identity", 400, "外部身份参数无效。")
    text = value.strip()
    if not text or len(text) > 256 or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise AuthError("invalid_identity", 400, "外部身份参数无效。")
    return text


class OnboardingStore(AuthStore):
    """ADMIN_DB v11 的入驻仓储；与 AuthStore 共用连接策略与时间注入。"""

    # ── 邮件配置（单例）────────────────────────────────────
    def get_mail_settings(self) -> dict[str, Any]:
        with self._ro() as conn:
            row = conn.execute("SELECT * FROM admin_mail_settings WHERE id=1").fetchone()
        if row is None:
            return _row_to_mail_settings(_default_mail_settings(), include_secret=False)
        return _row_to_mail_settings(row, include_secret=False)

    def get_mail_settings_internal(self) -> dict[str, Any]:
        """内部读取（含密文字段）；只允许服务端发送模块调用，API 不得返回。"""
        with self._ro() as conn:
            row = conn.execute("SELECT * FROM admin_mail_settings WHERE id=1").fetchone()
        if row is None:
            return _row_to_mail_settings(_default_mail_settings(), include_secret=True)
        return _row_to_mail_settings(row, include_secret=True)

    def save_mail_settings(
        self,
        data: Mapping[str, Any],
        *,
        actor: str | None = None,
        clear_password: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(data, Mapping):
            raise AuthError("invalid_mail_settings", 400, "邮件配置无效。")
        if data.get("password") not in (None, "") or data.get("password_plaintext") not in (None, ""):
            raise AuthError("mail_secret_plaintext_rejected", 400, "不支持保存明文密码。")
        now = self.now()
        now_iso = utc_iso(now)
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM admin_mail_settings WHERE id=1").fetchone()
            base = _row_to_mail_settings(
                row if row is not None else _default_mail_settings(), include_secret=True,
            )
            if "enabled" in data:
                base["enabled"] = bool(_flag(data["enabled"], "invalid_mail_settings"))
            for key in ("host", "from_address", "from_name", "public_base_url", "site_name"):
                if key in data:
                    value = data[key]
                    if value is None:
                        value = ""
                    if not isinstance(value, str):
                        raise AuthError("invalid_mail_settings", 400, "邮件配置无效。")
                    base[key] = value
            for key in ("username", "reply_to", "support_email"):
                if key in data:
                    base[key] = _optional_str(data[key], "invalid_mail_settings", key)
            if "port" in data:
                raw_port = data["port"]
                if isinstance(raw_port, bool):
                    raise AuthError("invalid_mail_settings", 400, "端口无效。")
                try:
                    port = int(raw_port)
                except (TypeError, ValueError):
                    raise AuthError("invalid_mail_settings", 400, "端口无效。")
                if port < 0 or port > 65535:
                    raise AuthError("invalid_mail_settings", 400, "端口无效。")
                base["port"] = port
            if "security" in data:
                security = data["security"]
                if security not in SECURITY_MODES:
                    raise AuthError("invalid_mail_settings", 400, "加密方式无效。")
                base["security"] = security
            if "updated_by" in data and actor is None:
                base["updated_by"] = _optional_str(data["updated_by"], "invalid_mail_settings", "updated_by")
            if actor is not None:
                base["updated_by"] = _require_str(actor, "invalid_mail_settings", "updated_by")

            should_clear = bool(clear_password) or bool(data.get("clear_password"))
            if should_clear:
                base["password_ciphertext"] = None
                base["password_set_at"] = None
            elif "password_ciphertext" in data and data["password_ciphertext"] not in (None, ""):
                ciphertext = _require_str(
                    data["password_ciphertext"], "invalid_mail_settings", "password_ciphertext",
                )
                base["password_ciphertext"] = ciphertext
                base["password_set_at"] = now_iso

            created_at = base["created_at"] if row is not None else now_iso
            conn.execute(
                "INSERT INTO admin_mail_settings("
                "id, enabled, host, port, security, username, password_ciphertext, password_set_at, "
                "from_address, from_name, reply_to, public_base_url, site_name, support_email, "
                "updated_by, updated_at, created_at) "
                "VALUES(1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET "
                "enabled=excluded.enabled, host=excluded.host, port=excluded.port, "
                "security=excluded.security, username=excluded.username, "
                "password_ciphertext=excluded.password_ciphertext, "
                "password_set_at=excluded.password_set_at, from_address=excluded.from_address, "
                "from_name=excluded.from_name, reply_to=excluded.reply_to, "
                "public_base_url=excluded.public_base_url, site_name=excluded.site_name, "
                "support_email=excluded.support_email, updated_by=excluded.updated_by, "
                "updated_at=excluded.updated_at, created_at=admin_mail_settings.created_at",
                (
                    1 if base["enabled"] else 0, base["host"], base["port"], base["security"],
                    base["username"], base["password_ciphertext"], base["password_set_at"],
                    base["from_address"], base["from_name"], base["reply_to"],
                    base["public_base_url"], base["site_name"], base["support_email"],
                    base["updated_by"], now_iso, created_at,
                ),
            )
        return self.get_mail_settings()

    # ── 邮件模板与版本 ────────────────────────────────────
    @staticmethod
    def _validate_template_key(template_key: Any) -> str:
        if not isinstance(template_key, str) or template_key not in TEMPLATE_KEYS:
            raise AuthError("invalid_template_key", 400, "模板键无效。")
        return template_key

    @staticmethod
    def _template_fields(subject: Any, html_body: Any, text_body: Any) -> tuple[str, str, str]:
        if not isinstance(subject, str) or not isinstance(html_body, str) or not isinstance(text_body, str):
            raise AuthError("invalid_mail_template", 400, "模板内容无效。")
        return subject, html_body, text_body

    def list_mail_templates(self) -> list[dict[str, Any]]:
        with self._ro() as conn:
            rows = conn.execute(
                "SELECT * FROM admin_mail_templates ORDER BY template_key ASC"
            ).fetchall()
        return [_row_to_template(row) for row in rows]

    def get_mail_template(self, template_key: str) -> dict[str, Any] | None:
        key = self._validate_template_key(template_key)
        with self._ro() as conn:
            row = conn.execute(
                "SELECT * FROM admin_mail_templates WHERE template_key=?", (key,),
            ).fetchone()
        return _row_to_template(row) if row is not None else None

    def get_mail_template_versions(self, template_key: str) -> list[dict[str, Any]]:
        key = self._validate_template_key(template_key)
        with self._ro() as conn:
            rows = conn.execute(
                "SELECT * FROM admin_mail_template_versions WHERE template_key=? ORDER BY version DESC",
                (key,),
            ).fetchall()
        return [dict(row) for row in rows]

    def ensure_default_templates(
        self,
        defaults: Mapping[str, Mapping[str, Any]],
        *,
        actor: str | None = None,
    ) -> list[dict[str, Any]]:
        if not isinstance(defaults, Mapping):
            raise AuthError("invalid_mail_template", 400, "默认模板无效。")
        validated: dict[str, tuple[str, str, str]] = {}
        for key, definition in defaults.items():
            template_key = self._validate_template_key(key)
            if not isinstance(definition, Mapping):
                raise AuthError("invalid_mail_template", 400, "默认模板无效。")
            validated[template_key] = self._template_fields(
                definition.get("subject"), definition.get("html_body"), definition.get("text_body"),
            )
        now_iso = utc_iso(self.now())
        with self._tx() as conn:
            for key in sorted(validated):
                subject, html_body, text_body = validated[key]
                existing = conn.execute(
                    "SELECT version FROM admin_mail_templates WHERE template_key=?", (key,),
                ).fetchone()
                if existing is not None:
                    continue
                conn.execute(
                    "INSERT INTO admin_mail_templates("
                    "template_key, subject, html_body, text_body, version, updated_by, updated_at) "
                    "VALUES(?,?,?,?,1,?,?)",
                    (key, subject, html_body, text_body, actor, now_iso),
                )
                conn.execute(
                    "INSERT INTO admin_mail_template_versions("
                    "template_key, version, subject, html_body, text_body, created_by, created_at) "
                    "VALUES(?,1,?,?,?,?,?)",
                    (key, subject, html_body, text_body, actor, now_iso),
                )
        return self.list_mail_templates()

    def save_mail_template(
        self,
        template_key: str,
        subject: str,
        html_body: str,
        text_body: str,
        *,
        actor: str | None = None,
    ) -> dict[str, Any]:
        key = self._validate_template_key(template_key)
        subject, html_body, text_body = self._template_fields(subject, html_body, text_body)
        now_iso = utc_iso(self.now())
        with self._tx() as conn:
            row = conn.execute(
                "SELECT version FROM admin_mail_templates WHERE template_key=?", (key,),
            ).fetchone()
            version = (int(row["version"]) + 1) if row is not None else 1
            conn.execute(
                "INSERT INTO admin_mail_templates("
                "template_key, subject, html_body, text_body, version, updated_by, updated_at) "
                "VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(template_key) DO UPDATE SET "
                "subject=excluded.subject, html_body=excluded.html_body, "
                "text_body=excluded.text_body, version=excluded.version, "
                "updated_by=excluded.updated_by, updated_at=excluded.updated_at",
                (key, subject, html_body, text_body, version, actor, now_iso),
            )
            conn.execute(
                "INSERT INTO admin_mail_template_versions("
                "template_key, version, subject, html_body, text_body, created_by, created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (key, version, subject, html_body, text_body, actor, now_iso),
            )
        return {
            "template_key": key,
            "subject": subject,
            "html_body": html_body,
            "text_body": text_body,
            "version": version,
            "updated_by": actor,
            "updated_at": now_iso,
        }

    def reset_mail_template(
        self,
        template_key: str,
        default: Mapping[str, Any],
        *,
        actor: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(default, Mapping):
            raise AuthError("invalid_mail_template", 400, "默认模板无效。")
        subject, html_body, text_body = self._template_fields(
            default.get("subject"), default.get("html_body"), default.get("text_body"),
        )
        return self.save_mail_template(template_key, subject, html_body, text_body, actor=actor)

    # ── 投递记录 ──────────────────────────────────────────
    def enqueue_mail_delivery(
        self,
        mail_type: str,
        recipient_email: str,
        *,
        template_key: str | None = None,
        template_version: int | None = None,
        related_kind: str | None = None,
        related_id: str | None = None,
        next_attempt_at: int | None = None,
    ) -> dict[str, Any]:
        if mail_type not in MAIL_TYPES:
            raise AuthError("invalid_mail_type", 400, "邮件类型无效。")
        recipient = normalize_email(recipient_email)
        if template_key is not None:
            self._validate_template_key(template_key)
        if template_version is not None:
            template_version = _require_positive_int(template_version, "invalid_mail_delivery")
        related_kind = _optional_str(related_kind, "invalid_mail_delivery", "related_kind")
        related_id = _optional_str(related_id, "invalid_mail_delivery", "related_id")
        now = self.now()
        if next_attempt_at is None:
            next_attempt_at = now
        else:
            next_attempt_at = _require_int(next_attempt_at, "invalid_mail_delivery", minimum=0)
        now_iso = utc_iso(now)
        delivery_id = _new_id("mail_", 8)
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO admin_mail_deliveries("
                "id, mail_type, template_key, template_version, recipient_email, "
                "related_kind, related_id, status, attempts, next_attempt_at, lease_until, "
                "last_error, created_at, updated_at, sent_at) "
                "VALUES(?,?,?,?,?,?,?,'pending',0,?,NULL,NULL,?,?,NULL)",
                (
                    delivery_id, mail_type, template_key, template_version, recipient,
                    related_kind, related_id, next_attempt_at, now_iso, now_iso,
                ),
            )
            row = conn.execute(
                "SELECT * FROM admin_mail_deliveries WHERE id=?", (delivery_id,),
            ).fetchone()
        return _row_to_delivery(row)

    def get_mail_delivery(self, delivery_id: str) -> dict[str, Any] | None:
        with self._ro() as conn:
            row = conn.execute(
                "SELECT * FROM admin_mail_deliveries WHERE id=?", (delivery_id,),
            ).fetchone()
        return _row_to_delivery(row) if row is not None else None

    def _claim_delivery_in_tx(
        self, conn: sqlite3.Connection, delivery_id: str, now: int, lease_seconds: int,
    ) -> sqlite3.Row | None:
        lease = _require_positive_int(lease_seconds, "invalid_mail_delivery")
        cur = conn.execute(
            "UPDATE admin_mail_deliveries SET status='sending', attempts=attempts+1, "
            "lease_until=?, updated_at=? "
            "WHERE id=? AND ("
            "(status='pending' AND next_attempt_at<=?) OR "
            "(status='sending' AND lease_until IS NOT NULL AND lease_until<=?))",
            (now + lease, utc_iso(now), delivery_id, now, now),
        )
        if cur.rowcount != 1:
            return None
        return conn.execute(
            "SELECT * FROM admin_mail_deliveries WHERE id=?", (delivery_id,),
        ).fetchone()

    def claim_mail_delivery(self, delivery_id: str, *, lease_seconds: int = 60) -> dict[str, Any] | None:
        now = self.now()
        with self._tx() as conn:
            row = self._claim_delivery_in_tx(conn, delivery_id, now, lease_seconds)
        return _row_to_delivery(row) if row is not None else None

    def claim_next_mail_delivery(self, *, lease_seconds: int = 60) -> dict[str, Any] | None:
        now = self.now()
        with self._tx() as conn:
            candidate = conn.execute(
                "SELECT id FROM admin_mail_deliveries WHERE ("
                "(status='pending' AND next_attempt_at<=?) OR "
                "(status='sending' AND lease_until IS NOT NULL AND lease_until<=?)) "
                "ORDER BY next_attempt_at ASC, id ASC LIMIT 1",
                (now, now),
            ).fetchone()
            if candidate is None:
                return None
            row = self._claim_delivery_in_tx(conn, candidate["id"], now, lease_seconds)
        return _row_to_delivery(row) if row is not None else None

    def mark_mail_delivery_sent(self, delivery_id: str) -> bool:
        now = self.now()
        now_iso = utc_iso(now)
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE admin_mail_deliveries SET status='sent', lease_until=NULL, last_error=NULL, "
                "sent_at=?, updated_at=? WHERE id=? AND status='sending'",
                (now_iso, now_iso, delivery_id),
            )
            return cur.rowcount > 0

    def mark_mail_delivery_failed(self, delivery_id: str, error_code: str) -> bool:
        code = _clean_error_code(error_code)
        now_iso = utc_iso(self.now())
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE admin_mail_deliveries SET status='failed', lease_until=NULL, "
                "last_error=?, updated_at=? WHERE id=? AND status='sending'",
                (code, now_iso, delivery_id),
            )
            return cur.rowcount > 0

    def schedule_mail_delivery_retry(
        self, delivery_id: str, error_code: str, next_attempt_at: int,
    ) -> bool:
        code = _clean_error_code(error_code)
        next_at = _require_int(next_attempt_at, "invalid_mail_delivery", minimum=0)
        now_iso = utc_iso(self.now())
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE admin_mail_deliveries SET status='pending', lease_until=NULL, "
                "last_error=?, next_attempt_at=?, updated_at=? WHERE id=? AND status='sending'",
                (code, next_at, now_iso, delivery_id),
            )
            return cur.rowcount > 0

    def requeue_failed_mail_delivery(
        self, delivery_id: str, *, next_attempt_at: int | None = None,
    ) -> bool:
        now = self.now()
        next_at = now if next_attempt_at is None else _require_int(
            next_attempt_at, "invalid_mail_delivery", minimum=0,
        )
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE admin_mail_deliveries SET status='pending', lease_until=NULL, "
                "last_error=NULL, attempts=0, next_attempt_at=?, updated_at=? WHERE id=? AND status='failed'",
                (next_at, utc_iso(now), delivery_id),
            )
            return cur.rowcount > 0

    def list_mail_deliveries(
        self,
        *,
        mail_type: str | None = None,
        status: str | None = None,
        related_kind: str | None = None,
        related_id: str | None = None,
        recipient_email: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        args: list[Any] = []
        if mail_type is not None:
            if mail_type not in MAIL_TYPES:
                raise AuthError("invalid_mail_type", 400, "邮件类型无效。")
            clauses.append("mail_type=?")
            args.append(mail_type)
        if status is not None:
            if status not in MAIL_STATUSES:
                raise AuthError("invalid_delivery_status", 400, "投递状态无效。")
            clauses.append("status=?")
            args.append(status)
        if related_kind is not None:
            clauses.append("related_kind=?")
            args.append(related_kind)
        if related_id is not None:
            clauses.append("related_id=?")
            args.append(related_id)
        if recipient_email is not None:
            clauses.append("recipient_email=?")
            args.append(normalize_email(recipient_email))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._ro() as conn:
            rows = conn.execute(
                f"SELECT * FROM admin_mail_deliveries{where} "
                "ORDER BY created_at DESC, id DESC LIMIT ?",
                (*args, _clamp_limit(limit)),
            ).fetchall()
        return [_row_to_delivery(row) for row in rows]

    # ── 入驻策略（单例）───────────────────────────────────
    def get_onboarding_policy(self) -> dict[str, Any]:
        with self._ro() as conn:
            row = conn.execute("SELECT * FROM admin_onboarding_policy WHERE id=1").fetchone()
        return _row_to_policy(row) if row is not None else _default_policy()

    def save_onboarding_policy(
        self, data: Mapping[str, Any], *, actor: str | None = None,
    ) -> dict[str, Any]:
        code = "invalid_onboarding_policy"
        if not isinstance(data, Mapping):
            raise AuthError(code, 400, "入驻策略无效。")
        current = self.get_onboarding_policy()
        policy = dict(current)
        if "self_registration_enabled" in data:
            policy["self_registration_enabled"] = bool(_flag(data["self_registration_enabled"], code))
        domains_value = None
        if "allowed_email_domains" in data:
            domains_value = data["allowed_email_domains"]
        elif "allowed_email_domains_json" in data:
            domains_value = data["allowed_email_domains_json"]
        if domains_value is not None:
            policy["allowed_email_domains"] = _coerce_str_list(domains_value, code)
        models_value = None
        if "default_models" in data:
            models_value = data["default_models"]
        elif "default_models_json" in data:
            models_value = data["default_models_json"]
        if models_value is not None:
            policy["default_models"] = _coerce_str_list(models_value, code)
        if "default_account_kind" in data and data["default_account_kind"] != "internal":
            raise AuthError(code, 400, "默认账号类型必须为 internal。")
        for key in ("default_role", "default_org_role", "default_team_role"):
            if key in data:
                value = _require_str(data[key], code, key)
                if not value:
                    raise AuthError(code, 400, "角色字段不能为空。")
                policy[key] = value
        for key in ("default_organization_id", "default_team_id"):
            if key in data:
                policy[key] = _require_str(data[key], code, key)
        if "default_project_id" in data:
            value = data["default_project_id"]
            if value in (None, ""):
                policy["default_project_id"] = None
            elif isinstance(value, str):
                policy["default_project_id"] = value
            else:
                raise AuthError(code, 400, "默认项目无效。")
        if "updated_by" in data and actor is None:
            policy["updated_by"] = _optional_str(data["updated_by"], code, "updated_by")
        if actor is not None:
            policy["updated_by"] = _require_str(actor, code, "updated_by")
        now_iso = utc_iso(self.now())
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO admin_onboarding_policy("
                "id, self_registration_enabled, allowed_email_domains_json, default_account_kind, "
                "default_role, default_organization_id, default_org_role, default_team_id, "
                "default_team_role, default_project_id, default_models_json, updated_by, updated_at) "
                "VALUES(1,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET "
                "self_registration_enabled=excluded.self_registration_enabled, "
                "allowed_email_domains_json=excluded.allowed_email_domains_json, "
                "default_account_kind=excluded.default_account_kind, "
                "default_role=excluded.default_role, "
                "default_organization_id=excluded.default_organization_id, "
                "default_org_role=excluded.default_org_role, "
                "default_team_id=excluded.default_team_id, "
                "default_team_role=excluded.default_team_role, "
                "default_project_id=excluded.default_project_id, "
                "default_models_json=excluded.default_models_json, "
                "updated_by=excluded.updated_by, updated_at=excluded.updated_at",
                (
                    1 if policy["self_registration_enabled"] else 0,
                    json.dumps(policy["allowed_email_domains"], ensure_ascii=False),
                    "internal",
                    policy["default_role"],
                    policy["default_organization_id"],
                    policy["default_org_role"],
                    policy["default_team_id"],
                    policy["default_team_role"],
                    policy["default_project_id"],
                    json.dumps(policy["default_models"], ensure_ascii=False),
                    policy["updated_by"],
                    now_iso,
                ),
            )
        return self.get_onboarding_policy()

    # ── 注册请求 ──────────────────────────────────────────
    def create_registration_request(
        self,
        email: str,
        token_hash: str,
        *,
        ttl_seconds: int | None = None,
        source_ip: str | None = None,
    ) -> dict[str, Any]:
        normalized_email = normalize_email(email)
        token_digest = _validate_token_hash(token_hash)
        if ttl_seconds is None:
            ttl = registration_ttl_seconds()
        else:
            ttl = _require_positive_int(ttl_seconds, "invalid_ttl")
        now = self.now()
        now_iso = utc_iso(now)
        request_id = _new_id("reg_", 8)
        try:
            with self._tx() as conn:
                conn.execute(
                    "UPDATE admin_registration_requests SET revoked_at=?, updated_at=? "
                    "WHERE email=? COLLATE NOCASE AND consumed_at IS NULL AND revoked_at IS NULL",
                    (now, now_iso, normalized_email),
                )
                conn.execute(
                    "INSERT INTO admin_registration_requests("
                    "id, email, token_hash, expires_at, consumed_at, revoked_at, source_ip, "
                    "created_at, updated_at) VALUES(?,?,?,?,NULL,NULL,?,?,?)",
                    (
                        request_id, normalized_email, token_digest, now + ttl,
                        _clean_ip(source_ip), now_iso, now_iso,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM admin_registration_requests WHERE id=?", (request_id,),
                ).fetchone()
        except sqlite3.IntegrityError:
            raise AuthError("registration_conflict", 409, "注册请求令牌冲突。")
        return dict(row)

    def get_registration_request_by_token_hash(self, token_hash: str) -> dict[str, Any] | None:
        try:
            token_digest = _validate_token_hash(token_hash)
        except AuthError:
            return None
        with self._ro() as conn:
            row = conn.execute(
                "SELECT * FROM admin_registration_requests WHERE token_hash=?", (token_digest,),
            ).fetchone()
        return dict(row) if row is not None else None

    def get_registration_request_status(self, token_hash: str) -> str | None:
        record = self.get_registration_request_by_token_hash(token_hash)
        if record is None:
            return None
        return derive_registration_request_status(record, self.now())

    def consume_registration_request(self, token_hash: str) -> dict[str, Any] | None:
        try:
            token_digest = _validate_token_hash(token_hash)
        except AuthError:
            return None
        now = self.now()
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE admin_registration_requests SET consumed_at=?, updated_at=? "
                "WHERE token_hash=? AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at>?",
                (now, utc_iso(now), token_digest, now),
            )
            if cur.rowcount != 1:
                return None
            row = conn.execute(
                "SELECT * FROM admin_registration_requests WHERE token_hash=?", (token_digest,),
            ).fetchone()
        return dict(row) if row is not None else None

    def revoke_registration_request(self, request_id: str) -> bool:
        now = self.now()
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE admin_registration_requests SET revoked_at=?, updated_at=? "
                "WHERE id=? AND consumed_at IS NULL AND revoked_at IS NULL",
                (now, utc_iso(now), request_id),
            )
            return cur.rowcount > 0

    # ── 统一邀请 ──────────────────────────────────────────
    def create_invitation(
        self,
        target_type: str,
        email: str,
        token_hash: str,
        *,
        account_id: str | None = None,
        organization_id: str | None = None,
        team_id: str | None = None,
        role: str | None = None,
        initial_team_ids: Iterable[str] | None = None,
        ttl_seconds: int | None = None,
        created_by: str | None = None,
        audit: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if target_type not in INVITATION_TARGETS:
            raise AuthError("invalid_invitation_target", 400, "邀请目标类型无效。")
        normalized_email = normalize_email(email)
        token_digest = _validate_token_hash(token_hash)
        if target_type == "organization" and (
            not isinstance(organization_id, str) or not organization_id.strip()
        ):
            raise AuthError("invalid_invitation_target", 400, "组织邀请缺少组织。")
        if target_type == "team" and (not isinstance(team_id, str) or not team_id.strip()):
            raise AuthError("invalid_invitation_target", 400, "团队邀请缺少团队。")
        if account_id is not None and (not isinstance(account_id, str) or not account_id.strip()):
            raise AuthError("invalid_invitation", 400, "邀请账号无效。")
        if role is not None and not isinstance(role, str):
            raise AuthError("invalid_invitation", 400, "邀请角色无效。")
        if created_by is not None and not isinstance(created_by, str):
            raise AuthError("invalid_invitation", 400, "邀请人无效。")
        teams: list[str] = []
        if initial_team_ids is not None:
            if isinstance(initial_team_ids, (str, bytes)) or not isinstance(initial_team_ids, Iterable):
                raise AuthError("invalid_invitation", 400, "初始团队列表无效。")
            for team in initial_team_ids:
                if not isinstance(team, str) or not team:
                    raise AuthError("invalid_invitation", 400, "初始团队列表无效。")
                teams.append(team)
        if ttl_seconds is None:
            ttl = invite_ttl_seconds()
        else:
            ttl = _require_positive_int(ttl_seconds, "invalid_ttl")
        now = self.now()
        now_iso = utc_iso(now)
        invite_id = _new_id("inv_", 8)
        try:
            with self._tx() as conn:
                if account_id is not None:
                    exists = conn.execute(
                        "SELECT 1 FROM admin_accounts WHERE id=?", (account_id,),
                    ).fetchone()
                    if exists is None:
                        raise AuthError("account_not_found", 404, "账号不存在。")
                if target_type == "account":
                    if account_id is not None:
                        conn.execute(
                            "UPDATE admin_invitations SET revoked_at=?, updated_at=? "
                            "WHERE target_type='account' AND account_id=? "
                            "AND consumed_at IS NULL AND revoked_at IS NULL",
                            (now, now_iso, account_id),
                        )
                    else:
                        conn.execute(
                            "UPDATE admin_invitations SET revoked_at=?, updated_at=? "
                            "WHERE target_type='account' AND email=? COLLATE NOCASE "
                            "AND consumed_at IS NULL AND revoked_at IS NULL",
                            (now, now_iso, normalized_email),
                        )
                elif target_type == "organization":
                    conn.execute(
                        "UPDATE admin_invitations SET revoked_at=?, updated_at=? "
                        "WHERE target_type='organization' AND organization_id=? AND email=? COLLATE NOCASE "
                        "AND consumed_at IS NULL AND revoked_at IS NULL",
                        (now, now_iso, organization_id, normalized_email),
                    )
                else:
                    conn.execute(
                        "UPDATE admin_invitations SET revoked_at=?, updated_at=? "
                        "WHERE target_type='team' AND team_id=? AND email=? COLLATE NOCASE "
                        "AND consumed_at IS NULL AND revoked_at IS NULL",
                        (now, now_iso, team_id, normalized_email),
                    )
                conn.execute(
                    "INSERT INTO admin_invitations("
                    "id, target_type, email, account_id, organization_id, team_id, role, "
                    "initial_team_ids_json, token_hash, expires_at, consumed_at, revoked_at, "
                    "created_by, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,NULL,NULL,?,?,?)",
                    (
                        invite_id, target_type, normalized_email, account_id,
                        organization_id if target_type in ("organization", "team") else None,
                        team_id if target_type == "team" else None,
                        role, json.dumps(teams, ensure_ascii=False), token_digest,
                        now + ttl, created_by, now_iso, now_iso,
                    ),
                )
                self._record_required_audit(
                    conn, audit,
                    detail_extra={
                        "invitation_id": invite_id,
                        "target_type": target_type,
                        "organization_id": organization_id if target_type in ("organization", "team") else None,
                        "team_id": team_id if target_type == "team" else None,
                    },
                )
        except sqlite3.IntegrityError:
            raise AuthError("invite_conflict", 409, "邀请令牌冲突。")
        record = self.get_invitation(invite_id)
        if record is None:  # pragma: no cover - 插入成功后必然可选
            raise AuthError("invalid_invitation_record", 500, "邀请记录损坏。")
        return record

    def get_invitation(self, invitation_id: str) -> dict[str, Any] | None:
        if not isinstance(invitation_id, str) or not invitation_id:
            return None
        with self._ro() as conn:
            row = conn.execute(
                f"{_INVITATION_SELECT}WHERE i.id=?", (invitation_id,),
            ).fetchone()
        return _row_to_invitation(row, self.now()) if row is not None else None

    def get_invitation_by_token_hash(self, token_hash: str) -> dict[str, Any] | None:
        try:
            token_digest = _validate_token_hash(token_hash)
        except AuthError:
            return None
        with self._ro() as conn:
            row = conn.execute(
                f"{_INVITATION_SELECT}WHERE i.token_hash=?", (token_digest,),
            ).fetchone()
        return _row_to_invitation(row, self.now()) if row is not None else None

    def list_invitations(
        self,
        *,
        target_type: str | None = None,
        account_id: str | None = None,
        organization_id: str | None = None,
        team_id: str | None = None,
        email: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        args: list[Any] = []
        if target_type is not None:
            if target_type not in INVITATION_TARGETS:
                raise AuthError("invalid_invitation_target", 400, "邀请目标类型无效。")
            clauses.append("i.target_type=?")
            args.append(target_type)
        for column, value in (
            ("i.account_id", account_id),
            ("i.organization_id", organization_id),
            ("i.team_id", team_id),
        ):
            if value is not None:
                clauses.append(f"{column}=?")
                args.append(value)
        if email is not None:
            clauses.append("i.email=? COLLATE NOCASE")
            args.append(normalize_email(email))
        if status is not None and status not in INVITATION_STATUSES:
            raise AuthError("invalid_invitation_status", 400, "邀请状态无效。")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        now = self.now()
        with self._ro() as conn:
            rows = conn.execute(
                f"{_INVITATION_SELECT}{where} ORDER BY i.created_at DESC, i.id ASC",
                tuple(args),
            ).fetchall()
        records = [_row_to_invitation(row, now) for row in rows]
        if status is not None:
            records = [record for record in records if record["status"] == status]
        return records[: _clamp_limit(limit)]

    def revoke_invitation(
        self, invitation_id: str, *, audit: dict[str, Any] | None = None,
    ) -> bool:
        now = self.now()
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE admin_invitations SET revoked_at=?, updated_at=? "
                "WHERE id=? AND consumed_at IS NULL AND revoked_at IS NULL",
                (now, utc_iso(now), invitation_id),
            )
            if cur.rowcount > 0:
                self._record_required_audit(
                    conn, audit, detail_extra={"invitation_id": invitation_id},
                )
            return cur.rowcount > 0

    def update_invitation_account_id(self, invitation_id: str, account_id: str | None) -> bool:
        now_iso = utc_iso(self.now())
        with self._tx() as conn:
            invite = conn.execute(
                "SELECT 1 FROM admin_invitations WHERE id=?", (invitation_id,),
            ).fetchone()
            if invite is None:
                return False
            if account_id is not None:
                account = conn.execute(
                    "SELECT 1 FROM admin_accounts WHERE id=?", (account_id,),
                ).fetchone()
                if account is None:
                    raise AuthError("account_not_found", 404, "账号不存在。")
            cur = conn.execute(
                "UPDATE admin_invitations SET account_id=?, updated_at=? WHERE id=?",
                (account_id, now_iso, invitation_id),
            )
            return cur.rowcount > 0

    def consume_invitation_by_token_hash(self, token_hash: str) -> dict[str, Any] | None:
        try:
            token_digest = _validate_token_hash(token_hash)
        except AuthError:
            return None
        now = self.now()
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE admin_invitations SET consumed_at=?, updated_at=? "
                "WHERE token_hash=? AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at>?",
                (now, utc_iso(now), token_digest, now),
            )
            if cur.rowcount != 1:
                return None
            row = conn.execute(
                f"{_INVITATION_SELECT}WHERE i.token_hash=?", (token_digest,),
            ).fetchone()
        return _row_to_invitation(row, now) if row is not None else None

    def get_invitation_status(self, invitation_id: str) -> str | None:
        record = self.get_invitation(invitation_id)
        return record["status"] if record is not None else None

    # ── 幂等开通任务 ──────────────────────────────────────
    def get_or_create_onboarding_job(
        self,
        source_kind: str,
        source_id: str,
        payload: Mapping[str, Any] | str,
        *,
        available_at: int | None = None,
        idempotency_key: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        code = "invalid_onboarding_job"
        if source_kind not in JOB_SOURCE_KINDS:
            raise AuthError(code, 400, "任务来源无效。")
        if not isinstance(source_id, str) or not source_id.strip():
            raise AuthError(code, 400, "任务来源编号无效。")
        key = f"{source_kind}:{source_id}" if idempotency_key is None else idempotency_key
        if not isinstance(key, str) or not key.strip() or len(key) > 256:
            raise AuthError(code, 400, "幂等键无效。")
        payload_text = _serialize_job_payload(payload)
        now = self.now()
        if available_at is None:
            available_ts = now
        else:
            available_ts = _require_int(available_at, code, minimum=0)
        now_iso = utc_iso(now)
        job_id = _new_id("job_", 8)
        try:
            with self._tx() as conn:
                existing = conn.execute(
                    "SELECT * FROM admin_onboarding_jobs WHERE idempotency_key=?", (key,),
                ).fetchone()
                if existing is not None:
                    return _row_to_job(existing), False
                conn.execute(
                    "INSERT INTO admin_onboarding_jobs("
                    "id, source_kind, source_id, idempotency_key, payload_json, status, attempts, "
                    "last_error, available_at, lease_until, created_at, updated_at, applied_at) "
                    "VALUES(?,?,?,?,?,'pending',0,NULL,?,NULL,?,?,NULL)",
                    (job_id, source_kind, source_id, key, payload_text, available_ts, now_iso, now_iso),
                )
                row = conn.execute(
                    "SELECT * FROM admin_onboarding_jobs WHERE id=?", (job_id,),
                ).fetchone()
                return _row_to_job(row), True
        except sqlite3.IntegrityError:
            existing = self.get_onboarding_job_by_idempotency_key(key)
            if existing is not None:
                return existing, False
            raise AuthError("onboarding_job_conflict", 409, "开通任务冲突。")

    def get_onboarding_job(self, job_id: str) -> dict[str, Any] | None:
        if not isinstance(job_id, str) or not job_id:
            return None
        with self._ro() as conn:
            row = conn.execute(
                "SELECT * FROM admin_onboarding_jobs WHERE id=?", (job_id,),
            ).fetchone()
        return _row_to_job(row) if row is not None else None

    def get_onboarding_job_by_idempotency_key(self, idempotency_key: str) -> dict[str, Any] | None:
        with self._ro() as conn:
            row = conn.execute(
                "SELECT * FROM admin_onboarding_jobs WHERE idempotency_key=?", (idempotency_key,),
            ).fetchone()
        return _row_to_job(row) if row is not None else None

    def get_onboarding_job_by_source(self, source_kind: str, source_id: str) -> dict[str, Any] | None:
        return self.get_onboarding_job_by_idempotency_key(f"{source_kind}:{source_id}")

    def claim_onboarding_job(self, job_id: str, *, lease_seconds: int = 60) -> dict[str, Any] | None:
        lease = _require_positive_int(lease_seconds, "invalid_onboarding_job")
        now = self.now()
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE admin_onboarding_jobs SET status='running', attempts=attempts+1, "
                "lease_until=?, updated_at=? "
                "WHERE id=? AND ("
                "(status='pending' AND available_at<=?) OR "
                "(status='running' AND lease_until IS NOT NULL AND lease_until<=?))",
                (now + lease, utc_iso(now), job_id, now, now),
            )
            if cur.rowcount != 1:
                return None
            row = conn.execute(
                "SELECT * FROM admin_onboarding_jobs WHERE id=?", (job_id,),
            ).fetchone()
            return _row_to_job(row)

    def mark_onboarding_job_applied(self, job_id: str) -> bool:
        now_iso = utc_iso(self.now())
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE admin_onboarding_jobs SET status='applied', applied_at=?, "
                "lease_until=NULL, last_error=NULL, updated_at=? WHERE id=? AND status='running'",
                (now_iso, now_iso, job_id),
            )
            return cur.rowcount > 0

    def mark_onboarding_job_failed(
        self, job_id: str, error_code: str, *, available_at: int | None = None,
        retryable: bool | None = None,
    ) -> bool:
        code = _clean_error_code(error_code)
        now_iso = utc_iso(self.now())
        if available_at is not None:
            available_at = _require_int(available_at, "invalid_onboarding_job", minimum=0)
        retry_value = None if retryable is None else (1 if retryable else 0)
        with self._tx() as conn:
            if available_at is None:
                if retry_value is None:
                    cur = conn.execute(
                        "UPDATE admin_onboarding_jobs SET status='failed', last_error=?, "
                        "lease_until=NULL, updated_at=? WHERE id=? AND status='running'",
                        (code, now_iso, job_id),
                    )
                else:
                    cur = conn.execute(
                        "UPDATE admin_onboarding_jobs SET status='failed', last_error=?, "
                        "lease_until=NULL, retryable=?, updated_at=? WHERE id=? AND status='running'",
                        (code, retry_value, now_iso, job_id),
                    )
            else:
                if retry_value is None:
                    cur = conn.execute(
                        "UPDATE admin_onboarding_jobs SET status='failed', last_error=?, "
                        "lease_until=NULL, available_at=?, updated_at=? WHERE id=? AND status='running'",
                        (code, available_at, now_iso, job_id),
                    )
                else:
                    cur = conn.execute(
                        "UPDATE admin_onboarding_jobs SET status='failed', last_error=?, "
                        "lease_until=NULL, available_at=?, retryable=?, updated_at=? "
                        "WHERE id=? AND status='running'",
                        (code, available_at, retry_value, now_iso, job_id),
                    )
            return cur.rowcount > 0

    def reset_failed_onboarding_job(self, job_id: str) -> bool:
        now = self.now()
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE admin_onboarding_jobs SET status='pending', lease_until=NULL, "
                "last_error=NULL, retryable=NULL, available_at=?, updated_at=? "
                "WHERE id=? AND status='failed'",
                (now, utc_iso(now), job_id),
            )
            return cur.rowcount > 0

    def list_due_failed_onboarding_jobs(
        self, now: int, *, max_attempts: int, limit: int = 20,
    ) -> list[dict[str, Any]]:
        """可重试、未超上限且已到点的 failed 任务（供自动重跑 worker 使用）。"""
        with self._ro() as conn:
            rows = conn.execute(
                "SELECT * FROM admin_onboarding_jobs WHERE status='failed' "
                "AND retryable=1 AND attempts<? AND available_at<=? "
                "ORDER BY available_at ASC, id ASC LIMIT ?",
                (int(max_attempts), int(now), _clamp_limit(limit)),
            ).fetchall()
        return [_row_to_job(row) for row in rows]

    def list_onboarding_jobs(
        self,
        *,
        source_kind: str | None = None,
        source_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        args: list[Any] = []
        if source_kind is not None:
            if source_kind not in JOB_SOURCE_KINDS:
                raise AuthError("invalid_onboarding_job", 400, "任务来源无效。")
            clauses.append("source_kind=?")
            args.append(source_kind)
        if source_id is not None:
            clauses.append("source_id=?")
            args.append(source_id)
        if status is not None:
            if status not in JOB_STATUSES:
                raise AuthError("invalid_onboarding_job", 400, "任务状态无效。")
            clauses.append("status=?")
            args.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._ro() as conn:
            rows = conn.execute(
                f"SELECT * FROM admin_onboarding_jobs{where} "
                "ORDER BY created_at DESC, id ASC LIMIT ?",
                (*args, _clamp_limit(limit)),
            ).fetchall()
        return [_row_to_job(row) for row in rows]

    # ── 外部身份绑定 ──────────────────────────────────────
    def create_account_identity(
        self,
        provider: str,
        external_subject: str,
        account_id: str,
        *,
        email_at_provider: str | None = None,
        verified_at: str | None = None,
        last_login_at: str | None = None,
    ) -> dict[str, Any]:
        provider_key = _clean_identity_part(provider)
        subject = _clean_identity_part(external_subject)
        if not isinstance(account_id, str) or not account_id.strip():
            raise AuthError("invalid_identity", 400, "外部身份参数无效。")
        provider_email = None
        if email_at_provider not in (None, ""):
            provider_email = normalize_email(email_at_provider)
        verified = _optional_str(verified_at, "invalid_identity", "verified_at")
        last_login = _optional_str(last_login_at, "invalid_identity", "last_login_at")
        now_iso = utc_iso(self.now())
        try:
            with self._tx() as conn:
                account = conn.execute(
                    "SELECT 1 FROM admin_accounts WHERE id=?", (account_id,),
                ).fetchone()
                if account is None:
                    raise AuthError("account_not_found", 404, "账号不存在。")
                existing = conn.execute(
                    "SELECT 1 FROM admin_account_identities WHERE provider=? AND external_subject=?",
                    (provider_key, subject),
                ).fetchone()
                if existing is not None:
                    raise AuthError("identity_conflict", 409, "外部身份已绑定。")
                same_provider = conn.execute(
                    "SELECT 1 FROM admin_account_identities WHERE account_id=? AND provider=?",
                    (account_id, provider_key),
                ).fetchone()
                if same_provider is not None:
                    raise AuthError("identity_provider_conflict", 409, "账号已绑定该提供商。")
                conn.execute(
                    "INSERT INTO admin_account_identities("
                    "provider, external_subject, account_id, email_at_provider, verified_at, "
                    "last_login_at, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        provider_key, subject, account_id, provider_email, verified,
                        last_login, now_iso, now_iso,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM admin_account_identities WHERE provider=? AND external_subject=?",
                    (provider_key, subject),
                ).fetchone()
        except sqlite3.IntegrityError as exc:
            message = str(exc)
            if "admin_account_identities.account_id" in message:
                raise AuthError("identity_provider_conflict", 409, "账号已绑定该提供商。")
            if "admin_account_identities.external_subject" in message:
                raise AuthError("identity_conflict", 409, "外部身份已绑定。")
            raise AuthError("identity_conflict", 409, "外部身份冲突。")
        return dict(row)

    def get_account_identity(self, provider: str, external_subject: str) -> dict[str, Any] | None:
        provider_key = _clean_identity_part(provider)
        subject = _clean_identity_part(external_subject)
        with self._ro() as conn:
            row = conn.execute(
                "SELECT * FROM admin_account_identities WHERE provider=? AND external_subject=?",
                (provider_key, subject),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_account_identities(self, account_id: str) -> list[dict[str, Any]]:
        with self._ro() as conn:
            rows = conn.execute(
                "SELECT * FROM admin_account_identities WHERE account_id=? "
                "ORDER BY provider ASC, external_subject ASC",
                (account_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def delete_account_identity(self, provider: str, external_subject: str) -> bool:
        provider_key = _clean_identity_part(provider)
        subject = _clean_identity_part(external_subject)
        with self._tx() as conn:
            cur = conn.execute(
                "DELETE FROM admin_account_identities WHERE provider=? AND external_subject=?",
                (provider_key, subject),
            )
            return cur.rowcount > 0

    # ── SSO 一次性事务 ────────────────────────────────────
    def create_sso_transaction(
        self,
        provider: str,
        state_hash: str,
        *,
        redirect_uri: str,
        kind: str,
        expires_at: int,
        nonce: str | None = None,
        code_verifier: str | None = None,
        account_id: str | None = None,
    ) -> dict[str, Any]:
        provider_key = _clean_identity_part(provider)
        if not isinstance(state_hash, str) or not TOKEN_HASH_PATTERN.fullmatch(state_hash):
            raise AuthError("invalid_sso_transaction", 400, "SSO 事务参数无效。")
        if not isinstance(redirect_uri, str) or not redirect_uri.strip():
            raise AuthError("invalid_sso_transaction", 400, "SSO 事务参数无效。")
        if kind not in ("login", "bind"):
            raise AuthError("invalid_sso_transaction", 400, "SSO 事务参数无效。")
        expires = _require_int(expires_at, "invalid_sso_transaction", minimum=1)
        for label, value in (("nonce", nonce), ("code_verifier", code_verifier)):
            if value is not None and (
                not isinstance(value, str) or not value or len(value) > 512
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
            ):
                raise AuthError("invalid_sso_transaction", 400, "SSO 事务参数无效。")
        if account_id is not None:
            if not isinstance(account_id, str) or not account_id.strip():
                raise AuthError("invalid_sso_transaction", 400, "SSO 事务参数无效。")
            account_id = account_id.strip()
        now_iso = utc_iso(self.now())
        tx_id = _new_id("sso")
        try:
            with self._tx() as conn:
                if account_id is not None:
                    row = conn.execute("SELECT 1 FROM admin_accounts WHERE id=?", (account_id,)).fetchone()
                    if row is None:
                        raise AuthError("account_not_found", 404, "账号不存在。")
                conn.execute(
                    "INSERT INTO admin_sso_transactions(id, provider, state_hash, nonce, code_verifier, "
                    "redirect_uri, kind, account_id, expires_at, consumed_at, created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        tx_id, provider_key, state_hash, nonce, code_verifier,
                        redirect_uri.strip(), kind, account_id, expires, None, now_iso,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM admin_sso_transactions WHERE id=?", (tx_id,),
                ).fetchone()
        except sqlite3.IntegrityError as exc:
            raise AuthError("sso_transaction_conflict", 409, "SSO 事务冲突。") from exc
        return dict(row)

    def get_sso_transaction_by_state_hash(self, state_hash: str) -> dict[str, Any] | None:
        if not isinstance(state_hash, str) or not TOKEN_HASH_PATTERN.fullmatch(state_hash):
            return None
        with self._ro() as conn:
            row = conn.execute(
                "SELECT * FROM admin_sso_transactions WHERE state_hash=?", (state_hash,),
            ).fetchone()
        return dict(row) if row is not None else None

    def consume_sso_transaction(self, state_hash: str) -> dict[str, Any]:
        """原子消费 SSO 事务；不存在/过期/已消费返回稳定错误，不修改状态。"""
        if not isinstance(state_hash, str) or not TOKEN_HASH_PATTERN.fullmatch(state_hash):
            raise AuthError("sso_transaction_invalid", 400, "SSO 登录状态无效，请重新发起登录。")
        now = int(self.now())
        now_iso = utc_iso(now)
        try:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT * FROM admin_sso_transactions WHERE state_hash=?", (state_hash,),
                ).fetchone()
                if row is None:
                    raise AuthError("sso_transaction_invalid", 400, "SSO 登录状态无效，请重新发起登录。")
                current = dict(row)
                if current.get("consumed_at") is not None:
                    raise AuthError("sso_transaction_invalid", 400, "SSO 登录状态已使用，请重新发起登录。")
                if int(current["expires_at"]) <= now:
                    raise AuthError("sso_transaction_expired", 400, "SSO 登录状态已过期，请重新发起登录。")
                updated = conn.execute(
                    "UPDATE admin_sso_transactions SET consumed_at=? "
                    "WHERE id=? AND consumed_at IS NULL AND expires_at>?",
                    (now, current["id"], now),
                )
                if updated.rowcount != 1:
                    raise AuthError("sso_transaction_invalid", 400, "SSO 登录状态已使用，请重新发起登录。")
                current["consumed_at"] = now
                current["attempts"] = int(current.get("attempts") or 0) + 1
                return current
        except AuthError:
            raise
        except sqlite3.Error as exc:
            raise AuthError("sso_transaction_unavailable", 503, "SSO 登录暂时不可用。") from exc

    def cleanup_expired_sso_transactions(self) -> int:
        now = int(self.now())
        with self._tx() as conn:
            cur = conn.execute(
                "DELETE FROM admin_sso_transactions WHERE expires_at<=?", (now,),
            )
            return int(cur.rowcount)

    # ── SSO 邮箱补录与验证（M17.22）────────────────────────
    def cleanup_expired_sso_email_requests(self) -> int:
        now = int(self.now())
        with self._tx() as conn:
            cur = conn.execute(
                "DELETE FROM admin_sso_email_requests WHERE expires_at<=?", (now,),
            )
            return int(cur.rowcount)

    def create_sso_email_request(
        self,
        provider: str,
        external_subject: str,
        display_name: str | None,
        ticket_hash: str,
        *,
        expires_at: int,
        source_ip: Any = None,
        user_agent: Any = None,
    ) -> dict[str, Any]:
        provider_key = _clean_identity_part(provider)
        subject = _clean_identity_part(external_subject)
        ticket = _validate_token_hash(ticket_hash)
        expires = _require_int(expires_at, "invalid_sso_email_request", minimum=1)
        name = display_name if isinstance(display_name, str) else ""
        name = "".join(ch for ch in name if ord(ch) >= 32 and ord(ch) != 127).strip()[:64]
        now_iso = utc_iso(self.now())
        request_id = _new_id("sso_em_")
        ua = user_agent if isinstance(user_agent, str) and user_agent else None
        if ua is not None:
            ua = ua[:512]
        try:
            with self._tx() as conn:
                conn.execute(
                    "INSERT INTO admin_sso_email_requests("
                    "id, ticket_hash, provider, external_subject, display_name, email, token_hash, "
                    "expires_at, consumed_at, revoked_at, send_count, attempts, source_ip, user_agent, "
                    "created_at, updated_at) VALUES(?,?,?,?,?,NULL,NULL,?,NULL,NULL,0,0,?,?,?,?)",
                    (
                        request_id, ticket, provider_key, subject, name, expires,
                        _clean_ip(source_ip), ua, now_iso, now_iso,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM admin_sso_email_requests WHERE id=?", (request_id,),
                ).fetchone()
        except sqlite3.IntegrityError as exc:
            raise AuthError("sso_email_request_conflict", 409, "邮箱验证请求冲突。") from exc
        except sqlite3.Error as exc:
            raise AuthError("sso_email_unavailable", 503, "SSO 登录暂时不可用。") from exc
        return dict(row)

    def get_sso_email_request_by_ticket_hash(self, ticket_hash: Any) -> dict[str, Any] | None:
        try:
            ticket = _validate_token_hash(ticket_hash)
        except AuthError:
            return None
        with self._ro() as conn:
            row = conn.execute(
                "SELECT * FROM admin_sso_email_requests WHERE ticket_hash=?", (ticket,),
            ).fetchone()
        return dict(row) if row is not None else None

    def get_sso_email_request_by_token_hash(self, token_hash: Any) -> dict[str, Any] | None:
        try:
            token = _validate_token_hash(token_hash)
        except AuthError:
            return None
        with self._ro() as conn:
            row = conn.execute(
                "SELECT * FROM admin_sso_email_requests WHERE token_hash=?", (token,),
            ).fetchone()
        return dict(row) if row is not None else None

    def issue_sso_email_token(
        self,
        request_id: str,
        email: str,
        token_hash: str,
        expires_at: int,
        *,
        max_sends: int = 5,
    ) -> dict[str, Any]:
        """为待验证请求绑定邮箱并签发新验证令牌；旧令牌随之失效。"""
        token = _validate_token_hash(token_hash)
        normalized = normalize_email(email)
        expires = _require_int(expires_at, "invalid_sso_email_request", minimum=1)
        limit = _require_int(max_sends, "invalid_sso_email_request", minimum=1)
        now = int(self.now())
        now_iso = utc_iso(now)
        try:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT * FROM admin_sso_email_requests WHERE id=?", (request_id,),
                ).fetchone()
                if row is None:
                    raise AuthError("sso_email_ticket_invalid", 400, "邮箱验证请求无效，请重新登录。")
                current = dict(row)
                if current.get("revoked_at") is not None:
                    raise AuthError("sso_email_ticket_invalid", 400, "邮箱验证请求无效，请重新登录。")
                if current.get("consumed_at") is not None:
                    raise AuthError("sso_email_ticket_used", 400, "邮箱验证请求已使用，请重新登录。")
                if int(current["expires_at"]) <= now:
                    raise AuthError("sso_email_ticket_expired", 400, "邮箱验证请求已过期，请重新登录。")
                if int(current.get("send_count") or 0) >= limit:
                    raise AuthError("too_many_attempts", 429, "请求过于频繁，请稍后再试。")
                updated = conn.execute(
                    "UPDATE admin_sso_email_requests SET email=?, token_hash=?, expires_at=?, "
                    "send_count=send_count+1, updated_at=? "
                    "WHERE id=? AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at>?",
                    (normalized, token, expires, now_iso, request_id, now),
                )
                if updated.rowcount != 1:
                    raise AuthError("sso_email_ticket_invalid", 400, "邮箱验证请求无效，请重新登录。")
                row = conn.execute(
                    "SELECT * FROM admin_sso_email_requests WHERE id=?", (request_id,),
                ).fetchone()
                return dict(row)
        except AuthError:
            raise
        except sqlite3.Error as exc:
            raise AuthError("sso_email_unavailable", 503, "SSO 登录暂时不可用。") from exc

    def consume_sso_email_token(self, token_hash: Any) -> dict[str, Any]:
        """原子消费邮箱验证令牌；不存在/过期/已使用返回稳定错误。"""
        try:
            token = _validate_token_hash(token_hash)
        except AuthError as exc:
            raise AuthError("sso_email_invalid", 400, "邮箱验证链接无效。") from exc
        now = int(self.now())
        now_iso = utc_iso(now)
        try:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT * FROM admin_sso_email_requests WHERE token_hash=?", (token,),
                ).fetchone()
                if row is None:
                    raise AuthError("sso_email_invalid", 400, "邮箱验证链接无效。")
                current = dict(row)
                if current.get("revoked_at") is not None:
                    raise AuthError("sso_email_invalid", 400, "邮箱验证链接无效。")
                if current.get("consumed_at") is not None:
                    raise AuthError("sso_email_used", 400, "邮箱验证链接已使用，请重新登录。")
                if int(current["expires_at"]) <= now:
                    raise AuthError("sso_email_expired", 400, "邮箱验证链接已过期，请重新发送或重新登录。")
                if not current.get("email"):
                    raise AuthError("sso_email_invalid", 400, "邮箱验证链接无效。")
                updated = conn.execute(
                    "UPDATE admin_sso_email_requests SET consumed_at=?, attempts=attempts+1, updated_at=? "
                    "WHERE id=? AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at>?",
                    (now, now_iso, current["id"], now),
                )
                if updated.rowcount != 1:
                    raise AuthError("sso_email_used", 400, "邮箱验证链接已使用，请重新登录。")
                current["consumed_at"] = now
                current["attempts"] = int(current.get("attempts") or 0) + 1
                return current
        except AuthError:
            raise
        except sqlite3.Error as exc:
            raise AuthError("sso_email_unavailable", 503, "SSO 登录暂时不可用。") from exc

    def touch_account_identity_login(
        self, provider: str, external_subject: str, login_at: str | None = None,
    ) -> dict[str, Any]:
        provider_key = _clean_identity_part(provider)
        subject = _clean_identity_part(external_subject)
        login_iso = _optional_str(login_at, "invalid_identity", "login_at") or utc_iso(self.now())
        with self._tx() as conn:
            updated = conn.execute(
                "UPDATE admin_account_identities SET last_login_at=?, updated_at=? "
                "WHERE provider=? AND external_subject=?",
                (login_iso, login_iso, provider_key, subject),
            )
            if updated.rowcount != 1:
                raise AuthError("identity_not_found", 404, "外部身份绑定不存在。")
            row = conn.execute(
                "SELECT * FROM admin_account_identities WHERE provider=? AND external_subject=?",
                (provider_key, subject),
            ).fetchone()
        return dict(row)
