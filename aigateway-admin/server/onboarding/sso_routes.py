"""V1.6 企业 SSO HTTP 路由：公开登录/回调、自助绑定与管理员绑定查看/解绑。

- 公开路由只返回已配置提供商元数据与授权地址，不暴露 secret 或原始错误。
- 回调固定跳转：登录回 `/`，绑定回 `/security`；不接受客户端提供的 return_to。
- 公开访问地址优先 `SSO_PUBLIC_BASE_URL`，否则读 V1.5 邮件设置 `public_base_url`，
  不使用请求 Host 拼接。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, urlparse

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from server.auth.store import AuthError
from server.onboarding import mail
from server.onboarding.identities import IdentityProviderRegistry
from server.onboarding.sso import (
    complete_sso_bind,
    complete_sso_login,
    exchange_sso_callback,
    list_sso_identities,
    start_sso_flow,
    unbind_sso_identity,
)
from server.onboarding.sso_providers import build_registry_from_env

router = APIRouter()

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
async def start_sso_login(provider: str):
    main = _main()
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
    return {"authorization_url": result["authorization_url"], "expires_at": result["expires_at"]}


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
        return _redirect_error("/", exc.code)
    except Exception:  # noqa: BLE001
        return _redirect_error("/", "sso_provider_error")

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
            return _redirect_error("/security", "sso_bind_session_mismatch")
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
            return _redirect_error("/security", exc.code)
        except Exception:  # noqa: BLE001
            return _redirect_error("/security", "sso_provider_error")
        return _redirect_ok("/security", "sso_bind=ok")

    try:
        result = await complete_sso_login(
            store,
            main,
            identity,
            source_ip=source_ip,
            user_agent=user_agent,
        )
    except AuthError as exc:
        return _redirect_error("/", exc.code)
    except Exception:  # noqa: BLE001
        return _redirect_error("/", "sso_provider_error")
    session = result.get("session") or {}
    token = session.get("token")
    if not isinstance(token, str) or not token:
        return _redirect_error("/", "sso_provider_error")
    response = RedirectResponse("/", status_code=302)
    main._set_account_cookie(response, token, int(session.get("ttl") or 0))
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
