"""V1.6 企业 SSO 服务编排：事务、首次登录决策、邀请/默认开通、绑定与审计。"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import sqlite3
from collections.abc import Mapping
from typing import Any

from server.auth.store import AuthError, DISPLAY_NAME_MAX, utc_iso
from server.onboarding import policy as policy_mod
from server.onboarding import provisioning
from server.onboarding import sso_email
from server.onboarding.identities import (
    IdentityBindingService,
    IdentityProviderRegistry,
    ProviderError,
    ProviderIdentity,
    eligible_email,
)
from server.onboarding.invitations import accept_invitation_for_identity
from server.onboarding.oidc import subject_digest

SSO_TRANSACTION_TTL_SECONDS = 300
SSO_STATE_MIN_BYTES = 32

_AUDIT_DETAIL_WHITELIST = frozenset({
    "provider",
    "subject_digest",
    "account_id",
    "session_id",
    "path",
    "provisioning",
    "reason",
    "code",
    "retryable",
    "invitation_id",
    "target_type",
    "created_account",
    "job_id",
    "email_source",
    "merge_method",
    "request_id",
})

_PUBLIC_PROVIDER_ERRORS = {
    "oidc_nonce_invalid": ("sso_nonce_invalid", 401, "SSO 回调校验失败，请重新发起登录。"),
    "provider_timeout": ("sso_provider_unavailable", 503, "身份提供商暂时不可用，请稍后再试。"),
    "provider_unreachable": ("sso_provider_unavailable", 503, "身份提供商暂时不可用，请稍后再试。"),
    "provider_unavailable": ("sso_provider_unavailable", 503, "身份提供商暂时不可用，请稍后再试。"),
}


def _safe_audit_detail(detail: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """审计 detail 只保留白名单键与标量值，绝不落令牌、授权码或 state。"""
    if not isinstance(detail, Mapping):
        return None
    filtered: dict[str, Any] = {}
    for key in detail:
        if not isinstance(key, str) or key not in _AUDIT_DETAIL_WHITELIST:
            continue
        value = detail.get(key)
        if value is None or isinstance(value, bool) or isinstance(value, int):
            filtered[key] = value
        elif isinstance(value, str):
            filtered[key] = value[:200]
    return filtered or None


def _audit(
    store: Any,
    event: str,
    *,
    actor_id: str | None = None,
    target_account_id: str | None = None,
    login_name: str | None = None,
    source_ip: Any = None,
    user_agent: Any = None,
    result: str = "success",
    detail: Mapping[str, Any] | None = None,
) -> None:
    try:
        store.record_auth_event(
            event,
            actor_id=actor_id,
            target_account_id=target_account_id,
            login_name=login_name,
            source_ip=source_ip,
            user_agent=user_agent,
            method="sso",
            result=result,
            detail=_safe_audit_detail(detail),
        )
    except Exception:  # noqa: BLE001 - 审计失败不破坏主流程
        pass


def _state_hash(state: str) -> str:
    return hashlib.sha256(state.encode("utf-8")).hexdigest()


def _csrf_binding(state: str) -> str:
    """由 state 派生的 CSRF 绑定摘要；写入 HttpOnly Cookie，不暴露 state 原文。"""
    return hashlib.sha256(("sso-csrf:" + state).encode("utf-8")).hexdigest()


def _code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _resolve_display_name(identity: ProviderIdentity, email: str) -> str:
    fallback = email.split("@", 1)[0][:DISPLAY_NAME_MAX] or "sso-user"
    raw = getattr(identity, "display_name", "")
    name = raw.strip() if isinstance(raw, str) else ""
    if not name:
        return fallback
    name = "".join(ch for ch in name if ord(ch) >= 32 and ord(ch) != 127).strip()
    return name[:DISPLAY_NAME_MAX] or fallback


def _map_provider_error(exc: ProviderError) -> AuthError:
    code, status, message = _PUBLIC_PROVIDER_ERRORS.get(
        exc.code, ("sso_provider_error", 502, "身份提供商校验失败，请重新发起登录。"),
    )
    return AuthError(code, status, message)


def start_sso_flow(
    store: Any,
    adapter: Any,
    *,
    redirect_uri: str,
    kind: str = "login",
    account_id: str | None = None,
    ttl_seconds: int = SSO_TRANSACTION_TTL_SECONDS,
) -> dict[str, Any]:
    """生成 state/nonce/PKCE 事务并返回授权 URL；不保存 state 明文。"""
    if kind not in ("login", "bind"):
        raise AuthError("invalid_sso_transaction", 400, "SSO 事务类型无效。")
    if kind == "bind" and (not isinstance(account_id, str) or not account_id):
        raise AuthError("invalid_sso_transaction", 400, "绑定账号无效。")
    if not isinstance(redirect_uri, str) or not redirect_uri.strip():
        raise AuthError("sso_public_url_missing", 400, "管理面公开访问地址未配置。")
    ttl = max(60, min(int(ttl_seconds), 600))
    provider_id = getattr(adapter, "provider_id", None)
    if not isinstance(provider_id, str) or not provider_id:
        raise AuthError("sso_provider_not_configured", 404, "身份提供商未配置。")
    state = secrets.token_urlsafe(SSO_STATE_MIN_BYTES)
    nonce = secrets.token_urlsafe(SSO_STATE_MIN_BYTES)
    verifier = secrets.token_urlsafe(64)
    try:
        authorization_url = adapter.authorization_url(
            state=state,
            redirect_uri=redirect_uri,
            nonce=nonce,
            code_challenge=_code_challenge(verifier),
        )
    except ProviderError as exc:
        raise _map_provider_error(exc) from exc
    try:
        store.cleanup_expired_sso_transactions()
    except Exception:  # noqa: BLE001 - 清理失败不阻塞发起登录
        pass
    expires_at = int(store.now()) + ttl
    transaction = store.create_sso_transaction(
        provider_id,
        _state_hash(state),
        redirect_uri=redirect_uri,
        kind=kind,
        expires_at=expires_at,
        nonce=nonce,
        code_verifier=verifier,
        account_id=account_id if kind == "bind" else None,
    )
    return {
        "authorization_url": authorization_url,
        "expires_at": expires_at,
        "transaction_id": transaction["id"],
        "csrf_binding": _csrf_binding(state),
    }


async def exchange_sso_callback(
    store: Any,
    registry: IdentityProviderRegistry,
    *,
    provider_id: str,
    code: Any,
    state: Any,
    source_ip: Any = None,
    user_agent: Any = None,
) -> tuple[dict[str, Any], ProviderIdentity]:
    """消费一次性事务并调用适配器；失败关闭并审计提供商错误。"""
    adapter = registry.get(provider_id)
    if adapter is None:
        raise AuthError("sso_provider_not_configured", 404, "身份提供商未配置。")
    if not isinstance(code, str) or not code.strip() or not isinstance(state, str) or not state.strip():
        _audit(
            store, "sso_provider_error", source_ip=source_ip, user_agent=user_agent,
            result="failed", detail={"provider": provider_id, "code": "sso_callback_invalid"},
        )
        raise AuthError("sso_callback_invalid", 400, "SSO 回调参数无效。")
    try:
        transaction = store.consume_sso_transaction(_state_hash(state))
    except AuthError as exc:
        _audit(
            store, "sso_login_denied", source_ip=source_ip, user_agent=user_agent,
            result="denied", detail={"provider": provider_id, "reason": exc.code},
        )
        raise
    if transaction.get("provider") != provider_id:
        _audit(
            store, "sso_login_denied", source_ip=source_ip, user_agent=user_agent,
            result="denied", detail={"provider": provider_id, "reason": "sso_state_mismatch"},
        )
        raise AuthError("sso_state_mismatch", 400, "SSO 登录状态不匹配，请重新发起登录。")
    try:
        identity = await adapter.exchange_callback(
            code=code,
            redirect_uri=transaction["redirect_uri"],
            expected_state=state,
            expected_nonce=transaction.get("nonce"),
            code_verifier=transaction.get("code_verifier"),
        )
    except ProviderError as exc:
        _audit(
            store, "sso_provider_error", source_ip=source_ip, user_agent=user_agent,
            result="failed",
            detail={"provider": provider_id, "code": exc.code, "retryable": bool(exc.retryable)},
        )
        raise _map_provider_error(exc) from exc
    if not isinstance(identity, ProviderIdentity) or identity.provider != provider_id:
        _audit(
            store, "sso_provider_error", source_ip=source_ip, user_agent=user_agent,
            result="failed", detail={"provider": provider_id, "code": "provider_identity_mismatch"},
        )
        raise AuthError("sso_provider_error", 502, "身份提供商返回的身份无效。")
    return transaction, identity


def _session_for_account(
    store: Any,
    account: dict[str, Any],
    *,
    source_ip: Any,
    user_agent: Any,
    path: str,
    provider: str,
    subject: str,
    provisioning_state: str | None = None,
    extra_detail: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    session = store.create_session(account["id"], source_ip, user_agent, via="sso")
    store.mark_login_success(account["id"])
    detail: dict[str, Any] = {
        "provider": provider,
        "subject_digest": subject_digest(subject),
        "account_id": account["id"],
        "session_id": session["id"],
        "path": path,
    }
    if provisioning_state is not None:
        detail["provisioning"] = provisioning_state
    if isinstance(extra_detail, Mapping):
        detail.update(extra_detail)
    _audit(
        store, "sso_login_success", actor_id=account["id"], target_account_id=account["id"],
        login_name=account.get("login_name"), source_ip=source_ip, user_agent=user_agent,
        detail=detail,
    )
    return {
        "account": {**account, "last_login_at": utc_iso(store.now())},
        "session": session,
        "path": path,
        "provisioning": provisioning_state,
    }


async def _create_provisioning_account(
    store: Any,
    main: Any,
    identity: ProviderIdentity,
    email: str,
    policy: Mapping[str, Any],
    *,
    change_flow_module: Any = None,
    runner: Any = None,
) -> dict[str, Any]:
    account_id = "u-" + secrets.token_hex(6)
    job_id = "job_" + secrets.token_hex(8)
    try:
        plan = provisioning.build_provision_plan(policy, account_id)
    except ValueError as exc:
        raise AuthError("sso_login_denied", 403, "自助注册配置不可用。") from exc
    payload_text = json.dumps(plan, ensure_ascii=False, sort_keys=True)
    now = store.now()
    now_iso = utc_iso(now)
    display_name = _resolve_display_name(identity, email)
    idempotency_key = f"sso:{identity.provider}:{identity.subject}"
    try:
        with store._tx() as conn:
            existing = conn.execute(
                "SELECT id FROM admin_accounts WHERE email=? COLLATE NOCASE OR login_name=? COLLATE NOCASE LIMIT 1",
                (email, email),
            ).fetchone()
            if existing is not None:
                raise AuthError("sso_account_exists_bind_required", 409, "该邮箱已有账号，请先登录后绑定身份。")
            conn.execute(
                "INSERT INTO admin_accounts(id, kind, login_name, display_name, status, password_hash, "
                "must_change_password, created_by, created_at, email, email_verified_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    account_id, "internal", email, display_name, "active", None, 0,
                    "sso", now_iso, email, now_iso,
                ),
            )
            conn.execute(
                "INSERT INTO admin_account_roles(account_id, role, updated_by, updated_at) VALUES(?,?,?,?)",
                (account_id, "internal_member", "sso", now_iso),
            )
            existing_job = conn.execute(
                "SELECT id FROM admin_onboarding_jobs WHERE idempotency_key=?", (idempotency_key,),
            ).fetchone()
            if existing_job is not None:
                job_id = str(existing_job["id"])
            else:
                conn.execute(
                    "INSERT INTO admin_onboarding_jobs(id, source_kind, source_id, idempotency_key, "
                    "payload_json, status, attempts, last_error, available_at, lease_until, "
                    "created_at, updated_at, applied_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        job_id, "registration", f"sso:{identity.provider}:{identity.subject}",
                        idempotency_key, payload_text, "pending", 0, None, now, None,
                        now_iso, now_iso, None,
                    ),
                )
            conn.execute(
                "INSERT INTO admin_account_identities(provider, external_subject, account_id, "
                "email_at_provider, verified_at, last_login_at, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (
                    identity.provider, identity.subject, account_id, email, now_iso, None,
                    now_iso, now_iso,
                ),
            )
    except AuthError:
        raise
    except sqlite3.IntegrityError as exc:
        message = str(exc)
        if "admin_account_identities" in message:
            raise AuthError("identity_already_bound", 409, "外部身份已绑定。") from exc
        raise AuthError("sso_account_exists_bind_required", 409, "该邮箱已有账号，请先登录后绑定身份。") from exc
    except sqlite3.Error as exc:
        raise AuthError("sso_unavailable", 503, "SSO 登录暂时不可用。") from exc
    _audit(
        store, "identity_bind", actor_id=account_id, target_account_id=account_id,
        login_name=email, detail={"provider": identity.provider, "subject_digest": subject_digest(identity.subject)},
    )
    try:
        result = await provisioning.run_job(
            store, change_flow_module, job_id, runner=runner, main=main,
        )
        state = "applied" if isinstance(result, Mapping) and result.get("status") == "applied" else (
            "failed" if isinstance(result, Mapping) and result.get("status") == "failed" else "pending"
        )
    except Exception:  # noqa: BLE001
        state = "pending"
    return {
        "account": store.get_account(account_id),
        "created_account": True,
        "provisioning": state,
        "job_id": job_id,
    }


def _bound_login(
    store: Any,
    identity: ProviderIdentity,
    *,
    source_ip: Any = None,
    user_agent: Any = None,
) -> dict[str, Any] | None:
    service = IdentityBindingService(store)
    binding = service.get(identity.provider, identity.subject)
    if binding is None:
        return None
    try:
        account = store.get_account(binding["account_id"])
    except AuthError as exc:
        raise AuthError("sso_account_disabled", 403, "账号不存在或已停用。") from exc
    if account.get("status") != "active":
        _audit(
            store, "sso_login_denied", target_account_id=account.get("id"),
            login_name=account.get("login_name"), source_ip=source_ip, user_agent=user_agent,
            result="denied", detail={"provider": identity.provider, "reason": "account_disabled"},
        )
        raise AuthError("sso_account_disabled", 403, "账号已停用。")
    store.touch_account_identity_login(identity.provider, identity.subject, utc_iso(store.now()))
    return _session_for_account(
        store, account, source_ip=source_ip, user_agent=user_agent,
        path="bound", provider=identity.provider, subject=identity.subject,
    )


def _link_existing_account_by_email(
    store: Any,
    identity: ProviderIdentity,
    account: Mapping[str, Any],
    email: str,
    *,
    email_source: str,
    source_ip: Any = None,
    user_agent: Any = None,
) -> dict[str, Any]:
    """按已验证邮箱把外部身份关联到已有账号；冲突或停用失败关闭，不合并两个已绑定身份。"""
    account_id = str(account.get("id"))
    if account.get("status") != "active":
        _audit(
            store, "sso_login_denied", target_account_id=account_id,
            login_name=account.get("login_name"), source_ip=source_ip, user_agent=user_agent,
            result="denied", detail={"provider": identity.provider, "reason": "account_disabled"},
        )
        raise AuthError("sso_account_disabled", 403, "账号已停用。")
    service = IdentityBindingService(store)
    for item in service.list_for_account(account_id):
        if item.get("provider") == identity.provider:
            _audit(
                store, "sso_login_denied", target_account_id=account_id,
                login_name=account.get("login_name"), source_ip=source_ip, user_agent=user_agent,
                result="denied",
                detail={
                    "provider": identity.provider,
                    "subject_digest": subject_digest(identity.subject),
                    "reason": "identity_account_conflict",
                },
            )
            raise AuthError(
                "sso_account_link_conflict", 409,
                "该账号已绑定其他同提供商身份，无法自动合并，请联系管理员处理。",
            )
    try:
        service.bind_identity(identity, account_id)
    except AuthError as exc:
        _audit(
            store, "sso_login_denied", target_account_id=account_id,
            login_name=account.get("login_name"), source_ip=source_ip, user_agent=user_agent,
            result="denied",
            detail={
                "provider": identity.provider,
                "subject_digest": subject_digest(identity.subject),
                "reason": exc.code or "identity_conflict",
            },
        )
        if exc.code in ("identity_already_bound", "identity_account_conflict"):
            raise AuthError(
                "sso_account_link_conflict", 409,
                "该外部身份或账号已绑定其他身份，无法自动合并，请联系管理员处理。",
            ) from exc
        raise
    _audit(
        store, "identity_bind", actor_id=account_id, target_account_id=account_id,
        login_name=account.get("login_name"), source_ip=source_ip, user_agent=user_agent,
        detail={
            "provider": identity.provider,
            "subject_digest": subject_digest(identity.subject),
            "merge_method": "email",
            "email_source": email_source,
        },
    )
    return _session_for_account(
        store, account, source_ip=source_ip, user_agent=user_agent,
        path="merge", provider=identity.provider, subject=identity.subject,
        extra_detail={"merge_method": "email", "email_source": email_source},
    )


async def complete_sso_login(
    store: Any,
    main: Any,
    identity: ProviderIdentity,
    *,
    source_ip: Any = None,
    user_agent: Any = None,
    change_flow_module: Any = None,
    runner: Any = None,
) -> dict[str, Any]:
    """统一首次登录决策：已绑定 -> 邮箱补录/校验 -> 邀请 -> 邮箱合并 -> 白名单开通 -> 拒绝。

    提供商未返回已验证邮箱时不直接拒绝，而是返回短时重定向票据，由补录页要求
    用户填写邮箱并完成邮箱验证后再继续（M17.22）。
    """
    if not isinstance(identity, ProviderIdentity):
        raise AuthError("sso_login_denied", 403, "SSO 身份无效。")
    bound = _bound_login(store, identity, source_ip=source_ip, user_agent=user_agent)
    if bound is not None:
        return bound
    email = eligible_email(identity)
    if not email:
        pending = sso_email.create_pending_request(
            store, identity, source_ip=source_ip, user_agent=user_agent,
        )
        reason = "email_unverified" if identity.email else "email_missing"
        _audit(
            store, "sso_email_required", login_name=None, source_ip=source_ip, user_agent=user_agent,
            result="pending",
            detail={
                "provider": identity.provider,
                "subject_digest": subject_digest(identity.subject),
                "reason": reason,
                "request_id": pending["request_id"],
            },
        )
        return {
            "path": "email_verify",
            "email_required": True,
            "ticket": pending["ticket"],
            "expires_at": pending["expires_at"],
        }
    return await complete_sso_login_with_email(
        store, main, identity, email,
        email_source="provider",
        source_ip=source_ip, user_agent=user_agent,
        change_flow_module=change_flow_module, runner=runner,
    )


async def complete_sso_login_with_email(
    store: Any,
    main: Any,
    identity: ProviderIdentity,
    email: str,
    *,
    email_source: str = "provider",
    source_ip: Any = None,
    user_agent: Any = None,
    change_flow_module: Any = None,
    runner: Any = None,
) -> dict[str, Any]:
    """在已验证邮箱前提下完成登录：邀请匹配 -> 邮箱合并 -> 白名单开通 -> 拒绝。"""
    if not isinstance(identity, ProviderIdentity):
        raise AuthError("sso_login_denied", 403, "SSO 身份无效。")
    bound = _bound_login(store, identity, source_ip=source_ip, user_agent=user_agent)
    if bound is not None:
        return bound
    try:
        normalized = email.strip().lower()
    except AttributeError as exc:
        raise AuthError("sso_login_denied", 403, "SSO 邮箱无效。") from exc
    if not normalized:
        raise AuthError("sso_login_denied", 403, "SSO 邮箱无效。")
    effective_identity = identity
    if eligible_email(identity) != normalized:
        effective_identity = ProviderIdentity(
            provider=identity.provider,
            subject=identity.subject,
            email=normalized,
            email_verified=True,
            display_name=getattr(identity, "display_name", ""),
            issuer=getattr(identity, "issuer", None),
        )

    try:
        invite_result = await accept_invitation_for_identity(
            store, main, effective_identity, change_flow_module=change_flow_module,
            runner=runner, source_ip=source_ip, user_agent=user_agent,
        )
    except Exception as exc:
        code = getattr(exc, "code", "sso_login_denied")
        _audit(
            store, "sso_login_denied", login_name=normalized, source_ip=source_ip, user_agent=user_agent,
            result="denied", detail={"provider": identity.provider, "reason": code},
        )
        if isinstance(exc, AuthError):
            raise
        raise AuthError("sso_login_denied", 403, "邀请处理失败，请联系管理员。") from exc
    if invite_result is not None:
        account = invite_result["account"]
        if account.get("status") != "active":
            _audit(
                store, "sso_login_denied", target_account_id=account.get("id"),
                login_name=account.get("login_name"), source_ip=source_ip, user_agent=user_agent,
                result="denied", detail={"provider": identity.provider, "reason": "account_disabled"},
            )
            raise AuthError("sso_account_disabled", 403, "账号已停用。")
        _audit(
            store, "identity_bind", actor_id=account["id"], target_account_id=account["id"],
            login_name=normalized, source_ip=source_ip, user_agent=user_agent,
            detail={
                "provider": identity.provider,
                "subject_digest": subject_digest(identity.subject),
                "email_source": email_source,
            },
        )
        return _session_for_account(
            store, account, source_ip=source_ip, user_agent=user_agent,
            path="invite", provider=identity.provider, subject=identity.subject,
            provisioning_state=invite_result.get("provisioning"),
            extra_detail={"email_source": email_source},
        )

    existing = store.find_account_by_email(normalized)
    if existing is not None:
        return _link_existing_account_by_email(
            store, effective_identity, existing, normalized,
            email_source=email_source, source_ip=source_ip, user_agent=user_agent,
        )

    try:
        policy = store.get_onboarding_policy()
    except Exception as exc:  # noqa: BLE001
        raise AuthError("sso_unavailable", 503, "SSO 登录暂时不可用。") from exc
    if not isinstance(policy, Mapping) or not policy.get("self_registration_enabled"):
        _audit(
            store, "sso_login_denied", login_name=normalized, source_ip=source_ip, user_agent=user_agent,
            result="denied", detail={"provider": identity.provider, "reason": "policy_disabled"},
        )
        raise AuthError("sso_login_denied", 403, "当前未开启域名自助开通，请联系管理员邀请。")
    policy_errors = policy_mod.validate_policy_for_enable(policy, main=main)
    if policy_errors:
        _audit(
            store, "sso_login_denied", login_name=normalized, source_ip=source_ip, user_agent=user_agent,
            result="denied", detail={"provider": identity.provider, "reason": "policy_invalid"},
        )
        raise AuthError("sso_login_denied", 403, "自助注册配置不可用，请联系管理员。")
    if not policy_mod.domain_allowed(normalized, policy.get("allowed_email_domains", [])):
        _audit(
            store, "sso_login_denied", login_name=normalized, source_ip=source_ip, user_agent=user_agent,
            result="denied", detail={"provider": identity.provider, "reason": "domain_not_allowed"},
        )
        raise AuthError("sso_login_denied", 403, "邮箱域名不在白名单内，请联系管理员邀请。")

    provisioned = await _create_provisioning_account(
        store, main, effective_identity, normalized, policy,
        change_flow_module=change_flow_module, runner=runner,
    )
    return _session_for_account(
        store, provisioned["account"], source_ip=source_ip, user_agent=user_agent,
        path="provision", provider=identity.provider, subject=identity.subject,
        provisioning_state=provisioned.get("provisioning"),
        extra_detail={"email_source": email_source},
    )

def complete_sso_bind(
    store: Any,
    identity: ProviderIdentity,
    account_id: str,
    *,
    actor_id: str | None = None,
    source_ip: Any = None,
    user_agent: Any = None,
) -> dict[str, Any]:
    """把已验证外部身份绑定到已登录账号；绑定本身不改变账号邮箱或本地密码。"""
    if not isinstance(identity, ProviderIdentity):
        raise AuthError("invalid_identity", 400, "外部身份无效。")
    account = store.get_account(account_id)
    if account.get("status") != "active":
        _audit(
            store, "sso_login_denied", actor_id=actor_id or account_id,
            target_account_id=account_id, login_name=account.get("login_name"),
            source_ip=source_ip, user_agent=user_agent, result="denied",
            detail={
                "provider": identity.provider,
                "subject_digest": subject_digest(identity.subject),
                "reason": "account_disabled",
            },
        )
        raise AuthError("sso_account_disabled", 403, "账号已停用。")
    service = IdentityBindingService(store)
    existing = service.get(identity.provider, identity.subject)
    if existing is not None:
        if existing["account_id"] == account_id:
            return existing
        _audit(
            store, "sso_login_denied", actor_id=actor_id or account_id,
            target_account_id=account_id, login_name=account.get("login_name"),
            source_ip=source_ip, user_agent=user_agent, result="denied",
            detail={
                "provider": identity.provider,
                "subject_digest": subject_digest(identity.subject),
                "reason": "identity_already_bound",
            },
        )
        raise AuthError("identity_already_bound", 409, "外部身份已绑定其他账号。")
    for item in service.list_for_account(account_id):
        if item.get("provider") == identity.provider:
            _audit(
                store, "sso_login_denied", actor_id=actor_id or account_id,
                target_account_id=account_id, login_name=account.get("login_name"),
                source_ip=source_ip, user_agent=user_agent, result="denied",
                detail={
                    "provider": identity.provider,
                    "subject_digest": subject_digest(identity.subject),
                    "reason": "identity_account_conflict",
                },
            )
            raise AuthError("identity_account_conflict", 409, "账号已绑定该提供商。")
    binding = service.bind_identity(identity, account_id)
    _audit(
        store, "identity_bind", actor_id=actor_id or account_id, target_account_id=account_id,
        login_name=account.get("login_name"), source_ip=source_ip, user_agent=user_agent,
        detail={"provider": identity.provider, "subject_digest": subject_digest(identity.subject)},
    )
    return binding


def unbind_sso_identity(
    store: Any,
    account_id: str,
    provider: str,
    *,
    actor_id: str | None = None,
    source_ip: Any = None,
    user_agent: Any = None,
) -> dict[str, Any]:
    """按账号 + provider 解绑；保留最后登录方式，审计不写邮箱/令牌。"""
    service = IdentityBindingService(store)
    bindings = service.list_for_account(account_id)
    target = next((item for item in bindings if item.get("provider") == provider), None)
    if target is None:
        raise AuthError("identity_not_found", 404, "外部身份绑定不存在。")
    try:
        service.unbind(provider, target["external_subject"])
    except AuthError as exc:
        if exc.code == "last_login_method":
            _audit(
                store, "identity_unbind", actor_id=actor_id or account_id,
                target_account_id=account_id, source_ip=source_ip, user_agent=user_agent,
                result="failed",
                detail={
                    "provider": provider,
                    "subject_digest": subject_digest(target["external_subject"]),
                    "reason": "last_login_method",
                },
            )
        raise
    account = store.get_account(account_id)
    _audit(
        store, "identity_unbind", actor_id=actor_id or account_id, target_account_id=account_id,
        login_name=account.get("login_name"), source_ip=source_ip, user_agent=user_agent,
        detail={"provider": provider, "subject_digest": subject_digest(target["external_subject"])},
    )
    return {"provider": provider, "account_id": account_id, "unbound": True}


def list_sso_identities(store: Any, account_id: str) -> list[dict[str, Any]]:
    """对外返回的绑定字段白名单，不暴露内部 subject 以外的任何配置。"""
    out = []
    for item in IdentityBindingService(store).list_for_account(account_id):
        out.append({
            "provider": item.get("provider"),
            "external_subject": item.get("external_subject"),
            "email_at_provider": item.get("email_at_provider"),
            "verified_at": item.get("verified_at"),
            "last_login_at": item.get("last_login_at"),
            "created_at": item.get("created_at"),
        })
    return out
