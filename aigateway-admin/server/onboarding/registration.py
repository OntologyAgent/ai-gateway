"""自助注册受理、防枚举/限流、一次性邮箱验证与原子账号创建。

安全约定：
- 白名单外、已有账号、策略关闭等不可受理情况统一返回同一响应，不创建请求或可用令牌。
- 验证令牌只保存 SHA-256；明文只交给系统邮件模板渲染，不进审计、日志或投递记录。
- 账号、角色、注册消费与开通任务在同一个管理库事务内创建；身份库写入失败保留任务可重试。
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

from server.auth.store import (
    DISPLAY_NAME_MAX,
    AuthError,
    LoginRateLimiter,
    hash_password,
    normalize_email,
    utc_iso,
    validate_password_policy,
)
from server.onboarding import mail, policy as policy_mod, provisioning
from server.onboarding.store import derive_registration_request_status

GENERIC_MESSAGE = "如果该邮箱符合条件，验证邮件已发送，请查收；否则请联系外部组织管理员邀请加入。"

_REGISTRATION_LIMITER = LoginRateLimiter(window_seconds=900, limit=10, lock_seconds=900)
_SAFE_CODE_RE = re.compile(r"^[a-z0-9_]{1,64}$")


class RegistrationError(Exception):
    """带稳定错误码、HTTP 状态码与可选字段错误的注册领域异常。"""

    def __init__(
        self,
        code: str,
        status: int = 400,
        message: str = "",
        *,
        fields: dict[str, str] | None = None,
        retry_after: int | None = None,
    ):
        super().__init__(message or code)
        self.code = code
        self.status = status
        self.message = message or code
        self.fields = fields
        self.retry_after = retry_after


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _generic_success() -> dict[str, Any]:
    return {"ok": True, "message": GENERIC_MESSAGE}


def _invalid(reason: str = "invalid") -> dict[str, Any]:
    return {"valid": False, "reason": reason}


def _audit(
    store: Any,
    event: str,
    *,
    login_name: str | None = None,
    target_account_id: str | None = None,
    source_ip: Any = None,
    user_agent: Any = None,
    method: str = "register",
    result: str = "success",
    detail: dict[str, Any] | None = None,
) -> None:
    try:
        store.record_auth_event(
            event,
            target_account_id=target_account_id,
            login_name=login_name,
            source_ip=source_ip,
            user_agent=user_agent,
            method=method,
            result=result,
            detail=detail,
        )
    except Exception:  # noqa: BLE001 - 审计失败不影响主流程
        pass


def _email_in_use(store: Any, email: str) -> bool:
    """已有账号占用邮箱或登录名时返回 True；读库异常失败关闭。"""
    try:
        if store.find_account_by_email(email) is not None:
            return True
    except Exception:  # noqa: BLE001
        return True
    try:
        if store.find_account_by_login(email) is not None:
            return True
    except Exception:  # noqa: BLE001
        return True
    return False


def _safe_error_code(exc: BaseException) -> str:
    code = getattr(exc, "code", None)
    if isinstance(code, str) and _SAFE_CODE_RE.fullmatch(code):
        return code
    return "mail_enqueue_failed"


def submit_registration(
    store: Any,
    main: Any,
    email: Any,
    source_ip: Any,
    *,
    user_agent: Any = None,
    limiter: LoginRateLimiter | None = None,
) -> dict[str, Any]:
    """受理自助注册请求：防枚举、限流、创建一次性请求并入队验证邮件。"""
    del main  # 由路由层传入运行环境；提交路径只需要存储与邮件服务
    try:
        normalized = normalize_email(email)
    except AuthError:
        raise RegistrationError("invalid_email", 422, "邮箱格式无效。")

    active_limiter = limiter if limiter is not None else _REGISTRATION_LIMITER
    wait = active_limiter.retry_after(source_ip, normalized)
    if wait is not None:
        _audit(
            store, "registration_rate_limited", login_name=normalized, source_ip=source_ip,
            user_agent=user_agent, result="rate_limited", detail={"retry_after": int(wait)},
        )
        raise RegistrationError(
            "too_many_attempts", 429, "请求过于频繁，请稍后再试。", retry_after=int(wait),
        )
    try:
        active_limiter.record_failure(source_ip, normalized)
    except Exception:  # noqa: BLE001 - 限流记录失败不影响本次受理
        pass

    try:
        policy = store.get_onboarding_policy()
    except Exception:  # noqa: BLE001 - 读不到策略时按不可受理处理
        policy = None
    if not isinstance(policy, Mapping) or not policy.get("self_registration_enabled"):
        eligible = False
        reason = "policy_disabled"
    elif not policy_mod.domain_allowed(normalized, policy.get("allowed_email_domains", [])):
        eligible = False
        reason = "domain_not_allowed"
    elif _email_in_use(store, normalized):
        eligible = False
        reason = "email_in_use"
    else:
        eligible = True
        reason = "eligible"

    if not eligible:
        _audit(
            store, "registration_submitted", login_name=normalized, source_ip=source_ip,
            user_agent=user_agent, result="ignored", detail={"reason": reason},
        )
        return _generic_success()

    token = secrets.token_urlsafe(32)
    try:
        request = store.create_registration_request(
            normalized, _hash_token(token), source_ip=source_ip,
        )
    except Exception:  # noqa: BLE001 - 库写入失败也不泄露给公开接口
        _audit(
            store, "registration_submitted", login_name=normalized, source_ip=source_ip,
            user_agent=user_agent, result="failed", detail={"reason": "request_create_failed"},
        )
        return _generic_success()

    try:
        ttl_seconds = max(1, int(request["expires_at"]) - int(store.now()))
        expires_minutes = max(1, (ttl_seconds + 59) // 60)
        delivery = mail.enqueue_system_mail(
            store,
            "registration_verify",
            normalized,
            None,
            {
                "token": token,
                "login_name": normalized,
                "expires_minutes": expires_minutes,
            },
            related_kind="registration_request",
            related_id=request["id"],
        )
    except Exception as exc:  # noqa: BLE001 - 投递失败保留待验证请求并返回一次性链接供人工复制
        link = "/register/verify#token=" + quote(token, safe="")
        _audit(
            store, "registration_mail_enqueue_failed", login_name=normalized,
            source_ip=source_ip, user_agent=user_agent, result="failed",
            detail={"reason": _safe_error_code(exc), "request_id": request["id"]},
        )
        return {
            "ok": True,
            "message": GENERIC_MESSAGE,
            "verification_link": link,
            "verification_expires_at": request["expires_at"],
        }

    _audit(
        store, "registration_requested", login_name=normalized, source_ip=source_ip,
        user_agent=user_agent, result="success",
        detail={"request_id": request["id"], "delivery_id": delivery.get("id")},
    )
    return _generic_success()


def get_verification_info(store: Any, token: Any) -> dict[str, Any]:
    """查询注册验证令牌状态；只返回公开字段。"""
    if not isinstance(token, str) or not token:
        return _invalid()
    token_hash = _hash_token(token)
    try:
        record = store.get_registration_request_by_token_hash(token_hash)
    except Exception:  # noqa: BLE001
        return _invalid()
    if record is None:
        return _invalid()
    status = derive_registration_request_status(record, store.now())
    if status == "consumed":
        return _invalid("used")
    if status == "expired":
        return _invalid("expired")
    if status != "pending":
        return _invalid()

    site_name = "AI Gateway"
    try:
        settings = store.get_mail_settings()
        candidate = settings.get("site_name") if isinstance(settings, Mapping) else None
        if isinstance(candidate, str) and candidate.strip():
            site_name = candidate.strip()
    except Exception:  # noqa: BLE001 - 站点名读取失败用默认值
        pass
    return {
        "valid": True,
        "reason": "ok",
        "email": record["email"],
        "expires_at": int(record["expires_at"]),
        "site_name": site_name,
    }


def _resolve_display_name(display_name: Any, fallback: str) -> str:
    if display_name is None:
        return fallback
    if not isinstance(display_name, str):
        raise ValueError("invalid display name")
    name = display_name.strip()
    if not name:
        return fallback
    if len(name) > DISPLAY_NAME_MAX:
        raise ValueError("invalid display name")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise ValueError("invalid display name")
    return name


def _provisioning_status(result: Mapping[str, Any]) -> str:
    status = result.get("status")
    if status == "applied":
        return "applied"
    if status == "failed":
        return "failed"
    return "pending"


async def accept_registration(
    store: Any,
    main: Any,
    token: Any,
    password: Any,
    display_name: Any = None,
    *,
    source_ip: Any = None,
    user_agent: Any = None,
    change_flow_module: Any = None,
    runner: Any = None,
) -> dict[str, Any]:
    """验证令牌、原子创建 internal 账号/角色/开通任务，并尝试立即开通。"""
    if not isinstance(token, str) or not token:
        raise RegistrationError("registration_invalid", 400, "注册验证链接无效。")
    token_hash = _hash_token(token)
    try:
        record = store.get_registration_request_by_token_hash(token_hash)
        now = store.now()
    except Exception:  # noqa: BLE001
        raise RegistrationError("registration_unavailable", 503, "注册暂时不可用。")
    if record is None:
        raise RegistrationError("registration_invalid", 400, "注册验证链接无效。")
    status = derive_registration_request_status(record, now)
    if status == "consumed":
        raise RegistrationError("registration_used", 400, "注册验证链接已使用。")
    if status == "revoked":
        raise RegistrationError("registration_invalid", 400, "注册验证链接无效。")
    if status == "expired":
        raise RegistrationError("registration_expired", 400, "注册验证链接已过期。")
    if status != "pending":
        raise RegistrationError("registration_invalid", 400, "注册验证链接无效。")
    email = record["email"]
    request_id = record["id"]

    try:
        policy = store.get_onboarding_policy()
    except Exception:  # noqa: BLE001
        raise RegistrationError("registration_unavailable", 503, "注册暂时不可用。")
    if not isinstance(policy, Mapping) or not policy.get("self_registration_enabled"):
        _audit(
            store, "registration_rejected", login_name=email, source_ip=source_ip,
            user_agent=user_agent, result="rejected", detail={"reason": "policy_disabled"},
        )
        raise RegistrationError("onboarding_policy_invalid", 409, "自助注册配置不可用。")
    policy_errors = policy_mod.validate_policy_for_enable(policy, main=main)
    if policy_errors:
        _audit(
            store, "registration_rejected", login_name=email, source_ip=source_ip,
            user_agent=user_agent, result="rejected",
            detail={"reason": "policy_invalid", "fields": sorted(policy_errors)},
        )
        raise RegistrationError(
            "onboarding_policy_invalid", 409, "自助注册配置不可用。",
        )
    if not policy_mod.domain_allowed(email, policy.get("allowed_email_domains", [])):
        _audit(
            store, "registration_rejected", login_name=email, source_ip=source_ip,
            user_agent=user_agent, result="rejected", detail={"reason": "domain_not_allowed"},
        )
        raise RegistrationError("onboarding_policy_invalid", 409, "自助注册配置不可用。")

    try:
        validate_password_policy(password)
        password_hash = hash_password(password)
    except AuthError as exc:
        raise RegistrationError(
            exc.code or "password_policy",
            exc.status if exc.status in (400, 422) else 400,
            exc.message or "密码不符合要求。",
        )
    local_part = email.split("@", 1)[0]
    try:
        resolved_display = _resolve_display_name(display_name, local_part)
    except ValueError:
        raise RegistrationError("invalid_display_name", 400, "展示名无效。")

    account_id = "u-" + secrets.token_hex(6)
    job_id = "job_" + secrets.token_hex(8)
    try:
        plan = provisioning.build_provision_plan(policy, account_id)
    except ValueError as exc:
        raise RegistrationError("onboarding_policy_invalid", 409, str(exc) or "自助注册配置不可用。")
    payload_text = json.dumps(plan, ensure_ascii=False, sort_keys=True)
    role = policy.get("default_role") or "internal_member"
    if role != "internal_member":
        role = "internal_member"
    now = store.now()
    now_iso = utc_iso(now)

    try:
        with store._tx() as conn:
            current = conn.execute(
                "SELECT * FROM admin_registration_requests WHERE token_hash=?", (token_hash,),
            ).fetchone()
            if current is None:
                raise RegistrationError("registration_invalid", 400, "注册验证链接无效。")
            current_status = derive_registration_request_status(dict(current), now)
            if current_status == "consumed":
                raise RegistrationError("registration_used", 400, "注册验证链接已使用。")
            if current_status == "revoked":
                raise RegistrationError("registration_invalid", 400, "注册验证链接无效。")
            if current_status == "expired":
                raise RegistrationError("registration_expired", 400, "注册验证链接已过期。")
            if current_status != "pending":
                raise RegistrationError("registration_invalid", 400, "注册验证链接无效。")
            existing = conn.execute(
                "SELECT id FROM admin_accounts WHERE email=? COLLATE NOCASE "
                "OR login_name=? COLLATE NOCASE LIMIT 1",
                (email, email),
            ).fetchone()
            if existing is not None:
                raise RegistrationError("email_conflict", 409, "邮箱已被其他账号使用。")
            updated = conn.execute(
                "UPDATE admin_registration_requests SET consumed_at=?, updated_at=? "
                "WHERE id=? AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at>?",
                (now, now_iso, current["id"], now),
            )
            if updated.rowcount != 1:
                raise RegistrationError("registration_used", 400, "注册验证链接已使用。")
            try:
                conn.execute(
                    "INSERT INTO admin_accounts(id, kind, login_name, display_name, status, "
                    "password_hash, must_change_password, created_by, created_at, email, "
                    "email_verified_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        account_id, "internal", email, resolved_display, "active",
                        password_hash, 0, None, now_iso, email, now_iso,
                    ),
                )
            except sqlite3.IntegrityError:
                raise RegistrationError("email_conflict", 409, "邮箱已被其他账号使用。")
            conn.execute(
                "INSERT INTO admin_account_roles(account_id, role, updated_by, updated_at) "
                "VALUES(?,?,?,?)",
                (account_id, role, "registration", now_iso),
            )
            conn.execute(
                "INSERT INTO admin_onboarding_jobs(id, source_kind, source_id, idempotency_key, "
                "payload_json, status, attempts, last_error, available_at, lease_until, "
                "created_at, updated_at, applied_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    job_id, "registration", request_id, f"registration:{request_id}",
                    payload_text, "pending", 0, None, now, None, now_iso, now_iso, None,
                ),
            )
    except RegistrationError:
        raise
    except sqlite3.Error:
        raise RegistrationError("registration_unavailable", 503, "注册暂时不可用。")

    try:
        provision_result = await provisioning.run_job(
            store, change_flow_module, job_id, runner=runner, main=main,
        )
        provisioning_state = _provisioning_status(provision_result)
    except Exception:  # noqa: BLE001 - 任务已落库，保留待重试状态
        provisioning_state = "pending"

    result = {
        "activated": True,
        "login_name": email,
        "provisioning": provisioning_state,
    }
    _audit(
        store, "registration_completed", login_name=email, target_account_id=account_id,
        source_ip=source_ip, user_agent=user_agent, result="success",
        detail={
            "provisioning": provisioning_state,
            "request_id": request_id,
            "job_id": job_id,
        },
    )
    return result
