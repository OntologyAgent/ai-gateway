"""管理面会话与权限上下文（从 main.py 迁出：存储单例、会话读取、角色/权限与响应助手）。

配置（ADMIN_DB / COOKIE_NAME / COOKIE_SECURE / logger）与助手互相调用经 server.main 动态解析，
保持测试对 main.* 的 patch 生效；AuthStore / PermissionStore 单例仍是进程内唯一。
"""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import JSONResponse

from server.auth.store import (
    AuthError,
    AuthStore,
    LoginRateLimiter,
)
from server.auth.permissions import (
    PermissionStore,
    PermissionStoreError,
)

_AUTH_STORE: AuthStore | None = None
_AUTH_STORE_CHECKED = False
_AUTH_STORE_ERROR = False
_PERMISSION_STORE: PermissionStore | None = None
_LOGIN_LIMITER = LoginRateLimiter()
_REAUTH_LIMITER = LoginRateLimiter()


def _main():
    from server import main

    return main


def _get_auth_store() -> AuthStore | None:
    main = _main()
    global _AUTH_STORE, _AUTH_STORE_CHECKED, _AUTH_STORE_ERROR
    if not _AUTH_STORE_CHECKED:
        _AUTH_STORE_CHECKED = True
        try:
            if not main.ADMIN_DB:
                raise AuthError("admin_db_unavailable", 503, "管理库未配置。")
            store = AuthStore(main.ADMIN_DB)
            store.initialize()
            _AUTH_STORE = store
        except AuthError:
            _AUTH_STORE = None
            _AUTH_STORE_ERROR = True
        except Exception:
            _AUTH_STORE = None
            _AUTH_STORE_ERROR = True
        if _AUTH_STORE is None:
            main.logger.warning("admin auth database unavailable; account login disabled")
    return _AUTH_STORE


def _get_permission_store() -> PermissionStore | None:
    main = _main()
    global _PERMISSION_STORE
    if not main.ADMIN_DB:
        return None
    if _PERMISSION_STORE is None:
        _PERMISSION_STORE = PermissionStore(main.ADMIN_DB)
    return _PERMISSION_STORE


def _role_of(account_id: str | None) -> str | None:
    main = _main()
    if not account_id:
        return None
    store = main._get_permission_store()
    if store is None:
        return None
    try:
        stored = store.get_role(account_id)
    except PermissionStoreError:
        stored = None
    if stored in ("platform_admin", "ops", "cost_admin", "internal_readonly", "machine"):
        return stored
    try:
        from server.auth import bindings

        derived = bindings.derived_org_role(main, account_id)
    except Exception:
        derived = None
    if derived is not None:
        return derived
    return stored


def _permissions_for_account(account_id: str | None) -> dict:
    main = _main()
    empty = {"role": None, "role_label": None, "actions": [], "scope": None, "audit_filter": False}
    if not account_id:
        return empty
    store = main._get_permission_store()
    if store is None:
        return empty
    try:
        role = _role_of(account_id)
        bound = False
        if role in ("org_admin", "org_member", "internal_member"):
            from server.auth import bindings as bindings

            bound = bindings.bound_ok(main, account_id)
        return store.permissions_for(account_id, bound=bound, role_override=role)
    except Exception:
        return empty


def _forbidden(action: str | None, message: str = "当前账号没有该操作权限。", reason: str = "forbidden") -> JSONResponse:
    return JSONResponse(
        {"error": "forbidden", "action": action, "reason": reason, "message": message},
        status_code=403,
    )


def _admin_db_unavailable() -> JSONResponse:
    return JSONResponse({"error": "admin_db_unavailable", "message": "管理库不可用。"}, status_code=503)


def _auth_error(exc: AuthError) -> JSONResponse:
    return JSONResponse({"error": exc.code, "message": exc.message}, status_code=exc.status)


def _session(request: Request) -> dict | None:
    """返回账号服务端会话；没登录或会话失效返回 None。"""
    main = _main()
    raw = request.cookies.get(main.COOKIE_NAME)
    if not raw:
        return None
    store = main._get_auth_store()
    if store is None:
        return None
    try:
        sess = store.resolve_session(raw)
    except Exception:
        return None
    return sess


def _set_account_cookie(response: JSONResponse, token: str, ttl: int) -> None:
    main = _main()
    response.set_cookie(
        main.COOKIE_NAME,
        token,
        max_age=ttl,
        httponly=True,
        samesite="lax",
        secure=main.COOKIE_SECURE,
        path="/",
    )


def _actor_id(ctx: dict) -> str:
    return str(ctx.get("account_id") or "")


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _account_public(ctx: dict) -> dict:
    main = _main()
    account_id = ctx.get("account_id")
    role = main._role_of(account_id)
    binding = None
    if role in ("org_admin", "org_member", "internal_member"):
        from server.auth import bindings as bindings

        binding = bindings.effective_binding(main, account_id)
    return {
        "id": account_id,
        "login_name": ctx.get("login_name"),
        "display_name": ctx.get("display_name"),
        "kind": ctx.get("kind"),
        "role": role,
        "binding": binding,
        "must_change_password": bool(ctx.get("must_change_password")),
        "email": ctx.get("email"),
        "email_verified_at": ctx.get("email_verified_at"),
    }


async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}
