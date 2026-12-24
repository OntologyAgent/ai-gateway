"""V1.6 企业 SSO HTTP 路由：公开登录/回调、自助绑定与管理员绑定查看/解绑。

- 公开路由只返回已配置提供商元数据与授权地址，不暴露 secret 或原始错误。
- 回调固定跳转：登录回 `/`，绑定回 `/security`；不接受客户端提供的 return_to。
- 公开访问地址优先 `SSO_PUBLIC_BASE_URL`，否则读 V1.5 邮件设置 `public_base_url`，
  不使用请求 Host 拼接。
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, urlparse

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse

from server.auth.store import AuthError, LoginRateLimiter
from server.onboarding import mail, sso_email
from server.onboarding.identities import IdentityProviderRegistry, ProviderIdentity
from server.onboarding.sso import (
    SSO_TRANSACTION_TTL_SECONDS,
    _csrf_binding,
    _state_hash,
    complete_sso_bind,
    complete_sso_login,
    complete_sso_login_with_email,
    exchange_sso_callback,
    list_sso_identities,
    start_sso_flow,
    unbind_sso_identity,
)
from server.onboarding.sso_providers import build_registry_from_env

router = APIRouter()

SSO_CSRF_COOKIE = "agw_sso_csrf"
SSO_CSRF_PATH = "/api/auth/sso"
SSO_EMAIL_COOKIE = "agw_sso_email"
SSO_EMAIL_COOKIE_PATH = "/api/auth/sso/email"
SSO_START_RATE_LIMIT = 20
SSO_START_WINDOW_SECONDS = 60
SSO_START_LOCK_SECONDS = 300
_SSO_START_LIMITER = LoginRateLimiter(
    window_seconds=SSO_START_WINDOW_SECONDS,
    limit=SSO_START_RATE_LIMIT,
    lock_seconds=SSO_START_LOCK_SECONDS,
)
_SSO_EMAIL_LIMITER = LoginRateLimiter(window_seconds=600, limit=10, lock_seconds=300)

# 供测试/嵌入方注入注册表；生产默认从环境变量构建。
_REGISTRY_OVERRIDE: IdentityProviderRegistry | None = None


def _main():
    from server import main

    return main


def get_sso_registry() -> IdentityProviderRegistry:
    main = _main()
    getter = getattr(main, "get_sso_registry", None)
    if callable(getter):
        return getter()
    if _REGISTRY_OVERRIDE is not None:
        return _REGISTRY_OVERRIDE
    return build_registry_from_env()


def _get_store(main: Any = None) -> Any | None:
    target = main if main is not None else _main()
    try:
        raw = target._get_auth_store()
    except Exception:  # noqa: BLE001
        raw = None
    return mail.onboarding_store_for(raw, getattr(target, "ADMIN_DB", None))


def _require_session(request: Request):
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return None, None, main._unauthorized()
    store = _get_store(main)
    if store is None:
        return None, None, main._admin_db_unavailable()
    return ctx, store, None


def _require_action(main: Any, ctx: Mapping[str, Any], action: str):
    try:
        role = main._role_of(ctx.get("account_id"))
        decision = main.evaluate(role, action)
    except Exception:  # noqa: BLE001
        return main._forbidden(action, reason="forbidden")
    if not decision.allowed:
        return main._forbidden(action, reason=decision.reason)
    return None


def _error(main: Any, exc: AuthError):
    return main._auth_error(exc)


def _public_base_url(store: Any) -> str:
    raw = os.environ.get("SSO_PUBLIC_BASE_URL", "").strip()
    if not raw:
        try:
            settings = store.get_mail_settings()
        except Exception as exc:  # noqa: BLE001
            raise AuthError("sso_public_url_missing", 400, "管理面公开访问地址未配置。") from exc
        value = settings.get("public_base_url") if isinstance(settings, Mapping) else ""
        raw = value.strip() if isinstance(value, str) else ""
    raw = raw.rstrip("/")
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise AuthError("sso_public_url_missing", 400, "管理面公开访问地址未配置。")
    return raw


def _redirect_uri(base_url: str, provider_id: str) -> str:
    return f"{base_url}/api/auth/sso/{quote(provider_id, safe='')}/callback"


def _safe_error_code(code: Any) -> str:
    value = str(code or "sso_provider_error")
    if value.startswith("sso_") or value.startswith("identity_") or value == "last_login_method":
        return value
    return "sso_provider_error"


def _redirect_error(base: str, code: str) -> RedirectResponse:
    return RedirectResponse(f"{base}?sso_error={_safe_error_code(code)}", status_code=302)


def _redirect_ok(base: str, query: str) -> RedirectResponse:
    return RedirectResponse(f"{base}?{query}", status_code=302)


def _enforce_start_rate_limit(main: Any, request: Request) -> JSONResponse | None:
    client = main._client_ip(request)
    wait = _SSO_START_LIMITER.retry_after(client, "sso_start")
    if wait is not None:
        return JSONResponse(
            {"error": "too_many_attempts", "retry_after": wait, "message": "请求过于频繁，请稍后再试。"},
            status_code=429,
            headers={"Retry-After": str(wait)},
        )
    try:
        _SSO_START_LIMITER.record_failure(client, "sso_start")
    except Exception:  # noqa: BLE001 - 限流记录失败不影响本次启动
        pass
    return None


def _cookie_secure(main: Any, request: Request) -> bool:
    if bool(getattr(main, "COOKIE_SECURE", False)):
        return True
    try:
        return request.url.scheme == "https"
    except Exception:  # noqa: BLE001
        return False


def _clear_sso_csrf_cookie(response: Any) -> Any:
    try:
        response.delete_cookie(SSO_CSRF_COOKIE, path=SSO_CSRF_PATH)
    except Exception:  # noqa: BLE001
        pass
    return response


def _set_sso_email_cookie(response: Any, ticket: str, max_age: int, *, secure: bool) -> Any:
    response.set_cookie(
        SSO_EMAIL_COOKIE,
        ticket,
        max_age=max(60, int(max_age)),
        path=SSO_EMAIL_COOKIE_PATH,
        httponly=True,
        samesite="lax",
        secure=secure,
    )
    return response


def _clear_sso_email_cookie(response: Any) -> Any:
    try:
        response.delete_cookie(SSO_EMAIL_COOKIE, path=SSO_EMAIL_COOKIE_PATH)
    except Exception:  # noqa: BLE001
        pass
    return response


def _enforce_email_rate_limit(main: Any, request: Request) -> JSONResponse | None:
    client = main._client_ip(request)
    wait = _SSO_EMAIL_LIMITER.retry_after(client, "sso_email")
    if wait is not None:
        return JSONResponse(
            {"error": "too_many_attempts", "retry_after": wait, "message": "请求过于频繁，请稍后再试。"},
            status_code=429,
            headers={"Retry-After": str(wait)},
        )
    try:
        _SSO_EMAIL_LIMITER.record_failure(client, "sso_email")
    except Exception:  # noqa: BLE001 - 限流记录失败不影响本次请求
        pass
    return None


def _login_csrf_error(store: Any, state: Any, cookie: Any) -> str | None:
    """login 事务缺少或不匹配 CSRF Cookie 时返回拒绝原因；其他情况交给常规消费校验。"""
    if not isinstance(state, str) or not state.strip():
        return None
    try:
        transaction = store.get_sso_transaction_by_state_hash(_state_hash(state))
    except Exception:  # noqa: BLE001 - 读取失败按常规事务校验处理
        return None
    if not isinstance(transaction, Mapping) or transaction.get("kind") != "login":
        return None
    if transaction.get("consumed_at") is not None:
        return None
    try:
        if int(transaction.get("expires_at") or 0) <= int(store.now()):
            return None
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(cookie, str) or not cookie:
        return "sso_csrf_missing"
    try:
        matched = secrets.compare_digest(cookie, _csrf_binding(state))
    except TypeError:
        matched = False
    if not matched:
        return "sso_csrf_mismatch"
    return None


@router.get("/api/auth/sso/providers")
async def list_sso_providers() -> Any:
    registry = get_sso_registry()
    return {
        "providers": [
            {
                "provider_id": item.provider_id,
                "display_name": item.display_name,
                "icon": item.icon,
            }
            for item in registry.public_providers()
        ]
    }


@router.get("/api/auth/sso/identities")
async def get_my_sso_identities(request: Request):
    ctx, store, failure = _require_session(request)
    if failure is not None:
        return failure
    try:
        return {"identities": list_sso_identities(store, ctx["account_id"])}
    except AuthError as exc:
        return _error(_main(), exc)
    except Exception:  # noqa: BLE001
        return _main()._admin_db_unavailable()


@router.post("/api/auth/sso/bind/{provider}/start")
async def start_sso_bind(provider: str, request: Request):
    main = _main()
    ctx, store, failure = _require_session(request)
    if failure is not None:
        return failure
    limited = _enforce_start_rate_limit(main, request)
    if limited is not None:
        return limited
    registry = get_sso_registry()
    adapter = registry.get(provider)
    if adapter is None:
        return main._auth_error(AuthError("sso_provider_not_configured", 404, "身份提供商未配置。"))
    try:
        base_url = _public_base_url(store)
        result = start_sso_flow(
            store,
            adapter,
            redirect_uri=_redirect_uri(base_url, provider),
            kind="bind",
            account_id=str(ctx["account_id"]),
        )
    except AuthError as exc:
        return _error(main, exc)
    except Exception:  # noqa: BLE001
        return main._admin_db_unavailable()
    return {"authorization_url": result["authorization_url"], "expires_at": result["expires_at"]}


@router.get("/api/auth/sso/{provider}/start")
async def start_sso_login(provider: str, request: Request):
    main = _main()
    limited = _enforce_start_rate_limit(main, request)
    if limited is not None:
        return limited
    store = _get_store(main)
    if store is None:
        return main._admin_db_unavailable()
    registry = get_sso_registry()
    adapter = registry.get(provider)
    if adapter is None:
        return main._auth_error(AuthError("sso_provider_not_configured", 404, "身份提供商未配置。"))
    try:
        base_url = _public_base_url(store)
        result = start_sso_flow(
            store,
            adapter,
            redirect_uri=_redirect_uri(base_url, provider),
            kind="login",
        )
    except AuthError as exc:
        return _error(main, exc)
    except Exception:  # noqa: BLE001
        return main._admin_db_unavailable()
    response = JSONResponse({
        "authorization_url": result["authorization_url"],
        "expires_at": result["expires_at"],
    })
    response.set_cookie(
        SSO_CSRF_COOKIE,
        result["csrf_binding"],
        max_age=SSO_TRANSACTION_TTL_SECONDS,
        path=SSO_CSRF_PATH,
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(main, request),
    )
    return response


@router.get("/api/auth/sso/{provider}/callback")
async def sso_callback(provider: str, request: Request):
    main = _main()
    store = _get_store(main)
    if store is None:
        return main._admin_db_unavailable()
    registry = get_sso_registry()
    code = request.query_params.get("code")
    state = request.query_params.get("state")
    source_ip = main._client_ip(request)
    user_agent = request.headers.get("user-agent")
    csrf_error = _login_csrf_error(store, state, request.cookies.get(SSO_CSRF_COOKIE))
    if csrf_error is not None:
        if isinstance(state, str) and state.strip():
            try:
                store.consume_sso_transaction(_state_hash(state))
            except Exception:  # noqa: BLE001 - 已失效事务无需重复处理
                pass
        try:
            store.record_auth_event(
                "sso_login_denied", source_ip=source_ip, user_agent=user_agent,
                method="sso", result="denied",
                detail={"provider": provider, "reason": csrf_error},
            )
        except Exception:  # noqa: BLE001
            pass
        return _clear_sso_csrf_cookie(_redirect_error("/", csrf_error))
    try:
        transaction, identity = await exchange_sso_callback(
            store,
            registry,
            provider_id=provider,
            code=code,
            state=state,
            source_ip=source_ip,
            user_agent=user_agent,
        )
    except AuthError as exc:
        return _clear_sso_csrf_cookie(_redirect_error("/", exc.code))
    except Exception:  # noqa: BLE001
        return _clear_sso_csrf_cookie(_redirect_error("/", "sso_provider_error"))

    if transaction.get("kind") == "bind":
        ctx = main._session(request)
        if ctx is None or str(ctx.get("account_id") or "") != str(transaction.get("account_id") or ""):
            try:
                store.record_auth_event(
                    "sso_login_denied", actor_id=(ctx or {}).get("account_id"),
                    target_account_id=transaction.get("account_id"), source_ip=source_ip,
                    user_agent=user_agent, method="sso", result="denied",
                    detail={"provider": provider, "reason": "sso_bind_session_mismatch"},
                )
            except Exception:  # noqa: BLE001
                pass
            return _clear_sso_csrf_cookie(_redirect_error("/security", "sso_bind_session_mismatch"))
        try:
            complete_sso_bind(
                store,
                identity,
                str(transaction["account_id"]),
                actor_id=str(ctx.get("account_id") or "") or None,
                source_ip=source_ip,
                user_agent=user_agent,
            )
        except AuthError as exc:
            return _clear_sso_csrf_cookie(_redirect_error("/security", exc.code))
        except Exception:  # noqa: BLE001
            return _clear_sso_csrf_cookie(_redirect_error("/security", "sso_provider_error"))
        return _clear_sso_csrf_cookie(_redirect_ok("/security", "sso_bind=ok"))

    try:
        result = await complete_sso_login(
            store,
            main,
            identity,
            source_ip=source_ip,
            user_agent=user_agent,
        )
    except AuthError as exc:
        return _clear_sso_csrf_cookie(_redirect_error("/", exc.code))
    except Exception:  # noqa: BLE001
        return _clear_sso_csrf_cookie(_redirect_error("/", "sso_provider_error"))
    if result.get("path") == "email_verify":
        ticket = result.get("ticket")
        if not isinstance(ticket, str) or not ticket:
            return _clear_sso_csrf_cookie(_redirect_error("/", "sso_provider_error"))
        try:
            expires_at = int(result.get("expires_at") or 0)
            max_age = max(60, expires_at - int(store.now()))
        except Exception:  # noqa: BLE001
            max_age = sso_email.SSO_EMAIL_PENDING_TTL_SECONDS
        response = RedirectResponse("/sso/email", status_code=302)
        _set_sso_email_cookie(response, ticket, max_age, secure=_cookie_secure(main, request))
        return _clear_sso_csrf_cookie(response)
    session = result.get("session") or {}
    token = session.get("token")
    if not isinstance(token, str) or not token:
        return _clear_sso_csrf_cookie(_redirect_error("/", "sso_provider_error"))
    response = RedirectResponse("/", status_code=302)
    main._set_account_cookie(response, token, int(session.get("ttl") or 0))
    return _clear_sso_csrf_cookie(response)


@router.post("/api/auth/sso/email/info")
async def sso_email_info(request: Request):
    main = _main()
    store = _get_store(main)
    if store is None:
        return main._admin_db_unavailable()
    ticket = request.cookies.get(SSO_EMAIL_COOKIE)
    try:
        result = sso_email.pending_info(store, ticket)
    except Exception:  # noqa: BLE001
        return main._admin_db_unavailable()
    if result.get("valid"):
        try:
            settings = store.get_mail_settings()
            site_name = settings.get("site_name") if isinstance(settings, Mapping) else None
            if isinstance(site_name, str) and site_name.strip():
                result["site_name"] = site_name.strip()
        except Exception:  # noqa: BLE001
            pass
    return JSONResponse(result)


@router.post("/api/auth/sso/email/start")
async def sso_email_start(request: Request):
    main = _main()
    store = _get_store(main)
    if store is None:
        return main._admin_db_unavailable()
    limited = _enforce_email_rate_limit(main, request)
    if limited is not None:
        return limited
    body = await main._json_body(request)
    try:
        result = sso_email.request_verification(
            store,
            request.cookies.get(SSO_EMAIL_COOKIE),
            body.get("email"),
            source_ip=main._client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    except AuthError as exc:
        return _error(main, exc)
    except Exception:  # noqa: BLE001
        return main._admin_db_unavailable()
    return JSONResponse(result)


@router.post("/api/auth/sso/email/verify")
async def sso_email_verify(request: Request):
    main = _main()
    store = _get_store(main)
    if store is None:
        return main._admin_db_unavailable()
    body = await main._json_body(request)
    source_ip = main._client_ip(request)
    user_agent = request.headers.get("user-agent")
    try:
        row = sso_email.consume_verification(store, body.get("token"))
    except AuthError as exc:
        try:
            store.record_auth_event(
                "sso_login_denied", source_ip=source_ip, user_agent=user_agent,
                method="sso", result="denied", detail={"reason": exc.code},
            )
        except Exception:  # noqa: BLE001
            pass
        return _error(main, exc)
    except Exception:  # noqa: BLE001
        return main._admin_db_unavailable()
    try:
        identity = ProviderIdentity(
            provider=str(row["provider"]),
            subject=str(row["external_subject"]),
            email=str(row["email"]),
            email_verified=True,
            display_name=str(row.get("display_name") or ""),
        )
        result = await complete_sso_login_with_email(
            store,
            main,
            identity,
            str(row["email"]),
            email_source="user_verified",
            source_ip=source_ip,
            user_agent=user_agent,
        )
    except AuthError as exc:
        return _error(main, exc)
    except Exception:  # noqa: BLE001
        return _error(main, AuthError("sso_provider_error", 502, "SSO 登录失败，请重新发起登录。"))
    session = result.get("session") or {}
    token = session.get("token")
    if not isinstance(token, str) or not token:
        return _error(main, AuthError("sso_provider_error", 502, "SSO 登录失败，请重新发起登录。"))
    response = JSONResponse({
        "ok": True,
        "path": result.get("path"),
        "provisioning": result.get("provisioning"),
    })
    main._set_account_cookie(response, token, int(session.get("ttl") or 0))
    _clear_sso_email_cookie(response)
    return response


@router.delete("/api/auth/sso/identities/{provider}")
async def delete_my_sso_identity(provider: str, request: Request):
    main = _main()
    ctx, store, failure = _require_session(request)
    if failure is not None:
        return failure
    try:
        result = unbind_sso_identity(
            store,
            str(ctx["account_id"]),
            provider,
            actor_id=str(ctx["account_id"]),
            source_ip=main._client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    except AuthError as exc:
        return _error(main, exc)
    except Exception:  # noqa: BLE001
        return main._admin_db_unavailable()
    return result


@router.get("/api/auth/accounts/{account_id}/identities")
async def admin_list_account_identities(account_id: str, request: Request):
    main = _main()
    ctx, store, failure = _require_session(request)
    if failure is not None:
        return failure
    denied = _require_action(main, ctx, "account.read")
    if denied is not None:
        return denied
    try:
        store.get_account(account_id)
        return {"identities": list_sso_identities(store, account_id)}
    except AuthError as exc:
        return _error(main, exc)
    except Exception:  # noqa: BLE001
        return main._admin_db_unavailable()


@router.delete("/api/auth/accounts/{account_id}/identities/{provider}")
async def admin_delete_account_identity(account_id: str, provider: str, request: Request):
    main = _main()
    ctx, store, failure = _require_session(request)
    if failure is not None:
        return failure
    denied = _require_action(main, ctx, "sso.write")
    if denied is not None:
        return denied
    try:
        store.get_account(account_id)
        result = unbind_sso_identity(
            store,
            account_id,
            provider,
            actor_id=str(ctx.get("account_id") or "") or None,
            source_ip=main._client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    except AuthError as exc:
        return _error(main, exc)
    except Exception:  # noqa: BLE001
        return main._admin_db_unavailable()
    return result
