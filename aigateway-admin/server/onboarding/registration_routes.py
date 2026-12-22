"""自助注册公开接口：注册信息、提交受理、验证查询与验证接受。

路由不要求会话、不触发二次认证，也不读写 Cookie；令牌只在请求体传输，
响应与日志不出现密码、令牌或内部账号细节。挂载由后续接入工作包负责。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from server.onboarding import mail, registration

router = APIRouter()


def _main():
    from server import main

    return main


def _get_store(main: Any = None) -> Any | None:
    target = main if main is not None else _main()
    try:
        raw = target._get_auth_store()
    except Exception:  # noqa: BLE001
        raw = None
    return mail.onboarding_store_for(raw, getattr(target, "ADMIN_DB", None))


def _error_response(exc: registration.RegistrationError) -> JSONResponse:
    body: dict[str, Any] = {"error": exc.code}
    if exc.message:
        body["message"] = exc.message
    if exc.fields:
        body["fields"] = exc.fields
    headers: dict[str, str] | None = None
    if exc.retry_after is not None:
        body["retry_after"] = exc.retry_after
        headers = {"Retry-After": str(exc.retry_after)}
    return JSONResponse(body, status_code=exc.status, headers=headers)


@router.get("/api/auth/register/info")
async def get_registration_info(request: Request) -> JSONResponse:
    main = _main()
    store = _get_store(main)
    if store is None:
        return main._admin_db_unavailable()
    try:
        policy = store.get_onboarding_policy()
        settings = store.get_mail_settings()
    except Exception:  # noqa: BLE001
        return main._admin_db_unavailable()
    body: dict[str, Any] = {"enabled": bool(policy.get("self_registration_enabled"))}
    site_name = settings.get("site_name") if isinstance(settings, dict) else None
    body["site_name"] = (
        site_name.strip() if isinstance(site_name, str) and site_name.strip() else "AI Gateway"
    )
    support_email = settings.get("support_email") if isinstance(settings, dict) else None
    if isinstance(support_email, str) and support_email.strip():
        body["support_email"] = support_email.strip()
    return JSONResponse(body)


@router.post("/api/auth/register")
async def post_registration(request: Request) -> JSONResponse:
    main = _main()
    store = _get_store(main)
    if store is None:
        return main._admin_db_unavailable()
    body = await main._json_body(request)
    try:
        result = registration.submit_registration(
            store,
            main,
            body.get("email"),
            main._client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    except registration.RegistrationError as exc:
        return _error_response(exc)
    except Exception:  # noqa: BLE001
        return main._admin_db_unavailable()
    return JSONResponse(result)


@router.post("/api/auth/register/verify/info")
async def post_registration_verify_info(request: Request) -> JSONResponse:
    main = _main()
    store = _get_store(main)
    if store is None:
        return main._admin_db_unavailable()
    body = await main._json_body(request)
    return JSONResponse(registration.get_verification_info(store, body.get("token")))


@router.post("/api/auth/register/verify/accept")
async def post_registration_verify_accept(request: Request) -> JSONResponse:
    main = _main()
    store = _get_store(main)
    if store is None:
        return main._admin_db_unavailable()
    body = await main._json_body(request)
    try:
        result = await registration.accept_registration(
            store,
            main,
            body.get("token"),
            body.get("password"),
            body.get("display_name"),
            source_ip=main._client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    except registration.RegistrationError as exc:
        return _error_response(exc)
    except Exception:  # noqa: BLE001
        return main._admin_db_unavailable()
    status_code = 200 if result.get("provisioning") == "applied" else 202
    return JSONResponse(result, status_code=status_code)
