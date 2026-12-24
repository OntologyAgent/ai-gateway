"""M17.22：联合登录缺少已验证邮箱时的补录与邮箱验证编排。

只在内存里保留明文票据/验证令牌，数据库仅存 SHA-256；验证邮件复用
``registration_verify`` 内置渲染（由 ``purpose=sso_email_verify`` 切换主题与链接），
不把令牌、验证链接或邮箱存在性写进响应、审计 detail 或投递记录。
"""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Mapping
from typing import Any

from server.auth.store import AuthError, normalize_email
from server.onboarding import mail
from server.onboarding.identities import ProviderIdentity
from server.onboarding.oidc import subject_digest

SSO_EMAIL_PENDING_TTL_SECONDS = 600
SSO_EMAIL_VERIFY_TTL_SECONDS = 600
SSO_EMAIL_MAX_SENDS = 5
SSO_EMAIL_GENERIC_MESSAGE = "如果该邮箱可用于登录，验证邮件已发送，请查收并打开邮件中的链接。"


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _audit(
    store: Any,
    event: str,
    *,
    login_name: str | None = None,
    result: str = "success",
    detail: Mapping[str, Any] | None = None,
) -> None:
    safe_detail: dict[str, Any] = {}
    if isinstance(detail, Mapping):
        for key in ("provider", "subject_digest", "reason", "code", "request_id"):
            value = detail.get(key)
            if isinstance(value, (str, int, bool)) or value is None:
                if isinstance(value, str):
                    value = value[:200]
                safe_detail[key] = value
    try:
        store.record_auth_event(
            event,
            login_name=login_name,
            method="sso",
            result=result,
            detail=safe_detail or None,
        )
    except Exception:  # noqa: BLE001 - 审计失败不破坏主流程
        pass


def create_pending_request(
    store: Any,
    identity: ProviderIdentity,
    *,
    source_ip: Any = None,
    user_agent: Any = None,
    ttl_seconds: int = SSO_EMAIL_PENDING_TTL_SECONDS,
) -> dict[str, Any]:
    """为缺少已验证邮箱的 SSO 身份创建短时补录请求；返回明文票据（只给浏览器 Cookie）。"""
    if not isinstance(identity, ProviderIdentity):
        raise AuthError("sso_login_denied", 403, "SSO 身份无效。")
    try:
        store.cleanup_expired_sso_email_requests()
    except Exception:  # noqa: BLE001 - 清理失败不阻塞登录
        pass
    ttl = max(60, min(int(ttl_seconds), 1800))
    ticket = secrets.token_urlsafe(32)
    expires_at = int(store.now()) + ttl
    request = store.create_sso_email_request(
        identity.provider,
        identity.subject,
        getattr(identity, "display_name", ""),
        _hash_token(ticket),
        expires_at=expires_at,
        source_ip=source_ip,
        user_agent=user_agent,
    )
    return {
        "ticket": ticket,
        "expires_at": expires_at,
        "request_id": request["id"],
        "provider": identity.provider,
        "subject": identity.subject,
    }


def _load_pending(store: Any, ticket: Any) -> dict[str, Any]:
    if not isinstance(ticket, str) or not ticket.strip():
        raise AuthError("sso_email_ticket_invalid", 400, "邮箱验证请求无效，请重新登录。")
    row = store.get_sso_email_request_by_ticket_hash(_hash_token(ticket.strip()))
    if row is None:
        raise AuthError("sso_email_ticket_invalid", 400, "邮箱验证请求无效，请重新登录。")
    if row.get("revoked_at") is not None:
        raise AuthError("sso_email_ticket_invalid", 400, "邮箱验证请求无效，请重新登录。")
    if row.get("consumed_at") is not None:
        raise AuthError("sso_email_ticket_used", 400, "邮箱验证请求已使用，请重新登录。")
    if int(row["expires_at"]) <= int(store.now()):
        raise AuthError("sso_email_ticket_expired", 400, "邮箱验证请求已过期，请重新登录。")
    return row


def pending_info(store: Any, ticket: Any) -> dict[str, Any]:
    """页面只读检查补录票据；不返回 subject、邮箱或任何令牌。"""
    try:
        row = _load_pending(store, ticket)
    except AuthError as exc:
        reason = "expired" if exc.code == "sso_email_ticket_expired" else "invalid"
        return {"valid": False, "reason": reason}
    return {
        "valid": True,
        "provider": row.get("provider"),
        "expires_at": int(row["expires_at"]),
    }


def request_verification(
    store: Any,
    ticket: Any,
    email: Any,
    *,
    source_ip: Any = None,
    user_agent: Any = None,
    ttl_seconds: int = SSO_EMAIL_VERIFY_TTL_SECONDS,
) -> dict[str, Any]:
    """为补录请求绑定邮箱并发送一次性验证邮件；不暴露账号是否存在。"""
    row = _load_pending(store, ticket)
    try:
        normalized = normalize_email(email)
    except AuthError as exc:
        raise AuthError("invalid_email", 422, "邮箱格式无效。") from exc
    token = secrets.token_urlsafe(32)
    ttl = max(60, min(int(ttl_seconds), 1800))
    expires_at = int(store.now()) + ttl
    updated = store.issue_sso_email_token(
        str(row["id"]), normalized, _hash_token(token), expires_at,
        max_sends=SSO_EMAIL_MAX_SENDS,
    )
    expires_minutes = max(1, (ttl + 59) // 60)
    try:
        delivery = mail.enqueue_system_mail(
            store,
            "registration_verify",
            normalized,
            None,
            {
                "token": token,
                "login_name": normalized,
                "expires_minutes": expires_minutes,
                "purpose": "sso_email_verify",
            },
            related_kind="sso_email_request",
            related_id=str(updated["id"]),
        )
    except Exception as exc:  # noqa: BLE001 - 失败关闭，绝不把验证链接回给浏览器
        code = getattr(exc, "code", None) or "mail_unavailable"
        _audit(
            store, "sso_email_verification_failed", login_name=normalized,
            result="failed",
            detail={
                "provider": updated.get("provider"),
                "subject_digest": subject_digest(str(updated["external_subject"])),
                "reason": "mail_unavailable",
                "code": str(code),
                "request_id": str(updated["id"]),
            },
        )
        raise AuthError(
            "sso_email_delivery_unavailable", 503,
            "验证邮件暂时无法发送，请稍后重试或联系管理员。",
        ) from exc
    if delivery.get("status") == "failed":
        _audit(
            store, "sso_email_verification_failed", login_name=normalized,
            result="failed",
            detail={
                "provider": updated.get("provider"),
                "subject_digest": subject_digest(str(updated["external_subject"])),
                "reason": "mail_delivery_failed",
                "code": "mail_template_invalid",
                "request_id": str(updated["id"]),
            },
        )
        raise AuthError(
            "sso_email_delivery_unavailable", 503,
            "验证邮件暂时无法发送，请稍后重试或联系管理员。",
        )
    _audit(
        store, "sso_email_verification_sent", login_name=normalized,
        detail={
            "provider": updated.get("provider"),
            "subject_digest": subject_digest(str(updated["external_subject"])),
            "request_id": str(updated["id"]),
        },
    )
    return {"ok": True, "message": SSO_EMAIL_GENERIC_MESSAGE}


def consume_verification(store: Any, token: Any) -> dict[str, Any]:
    """消费邮箱验证令牌，返回待完成登录的补录请求（含已验证邮箱与外部身份）。"""
    if not isinstance(token, str) or not token.strip():
        raise AuthError("sso_email_invalid", 400, "邮箱验证链接无效。")
    return store.consume_sso_email_token(_hash_token(token.strip()))
