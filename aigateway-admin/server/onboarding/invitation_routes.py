"""组织/团队邀请管理接口：创建、列表、重发与撤销。

- 路由动作按 WP03 分类（`org.invite` / `team.invite`）执行；处理函数仍调用服务层
  范围校验作为纵深防御，跨范围统一 403 `out_of_scope`。
- 一次性令牌只在创建/重发响应返回；列表与撤销响应不包含令牌或哈希。
- 路由依赖 `main` 注入；挂载由后续接入工作包完成。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from server.auth.store import AuthError
from server.onboarding import invitations, mail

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
    if raw is None:
        return None
    return mail.onboarding_store_for(raw, getattr(target, "ADMIN_DB", None))


def _session_context(request: Request):
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return None, None, main._unauthorized()
    store = _get_store(main)
    if store is None:
        return None, None, main._admin_db_unavailable()
    return ctx, store, None


def _error_response(exc: Any) -> JSONResponse:
    status = getattr(exc, "status", 400)
    body: dict[str, Any] = {"error": getattr(exc, "code", "invalid_request")}
    message = getattr(exc, "message", None)
    if isinstance(message, str) and message:
        body["message"] = message
    fields = getattr(exc, "fields", None)
    if isinstance(fields, Mapping) and fields:
        body["fields"] = dict(fields)
    extra = getattr(exc, "extra", None)
    if isinstance(extra, Mapping):
        body.update(extra)
    return JSONResponse(body, status_code=status if isinstance(status, int) else 400)


def _error(main: Any, exc: Exception) -> JSONResponse:
    if isinstance(exc, (invitations.InvitationError, AuthError)):
        return _error_response(exc)
    return main._admin_db_unavailable()


# ── 组织邀请 ──────────────────────────────────────────────────────


@router.get("/api/organizations/{org_id}/invitations")
async def list_organization_invitations(org_id: str, request: Request) -> JSONResponse:
    ctx, store, failure = _session_context(request)
    if failure is not None:
        return failure
    main = _main()
    status = request.query_params.get("status") or None
    try:
        items = invitations.list_invitations(
            store, main, ctx, target_type="organization",
            organization_id=org_id, status=status,
        )
    except Exception as exc:  # noqa: BLE001
        return _error(main, exc)
    return JSONResponse({"invitations": items})


@router.post("/api/organizations/{org_id}/invitations")
async def create_organization_invitation(org_id: str, request: Request) -> JSONResponse:
    ctx, store, failure = _session_context(request)
    if failure is not None:
        return failure
    main = _main()
    body = await main._json_body(request)
    try:
        result = invitations.create_invitation(
            store,
            main,
            ctx,
            target_type="organization",
            email=body.get("email"),
            organization_id=org_id,
            role=body.get("role"),
            initial_team_ids=body.get("initial_team_ids"),
            source_ip=main._client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    except Exception as exc:  # noqa: BLE001
        return _error(main, exc)
    return JSONResponse(result)


@router.post("/api/organizations/{org_id}/invitations/{invitation_id}/resend")
async def resend_organization_invitation(
    org_id: str, invitation_id: str, request: Request,
) -> JSONResponse:
    ctx, store, failure = _session_context(request)
    if failure is not None:
        return failure
    main = _main()
    try:
        result = invitations.resend_invitation(
            store, main, ctx, invitation_id,
            target_type="organization", organization_id=org_id,
            source_ip=main._client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    except Exception as exc:  # noqa: BLE001
        return _error(main, exc)
    return JSONResponse(result)


@router.post("/api/organizations/{org_id}/invitations/{invitation_id}/revoke")
async def revoke_organization_invitation(
    org_id: str, invitation_id: str, request: Request,
) -> JSONResponse:
    ctx, store, failure = _session_context(request)
    if failure is not None:
        return failure
    main = _main()
    try:
        result = invitations.revoke_invitation(
            store, main, ctx, invitation_id,
            target_type="organization", organization_id=org_id,
            source_ip=main._client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    except Exception as exc:  # noqa: BLE001
        return _error(main, exc)
    return JSONResponse(result)


@router.post("/api/organizations/{org_id}/invitations/{invitation_id}/retry")
async def retry_organization_invitation(
    org_id: str, invitation_id: str, request: Request,
) -> JSONResponse:
    ctx, store, failure = _session_context(request)
    if failure is not None:
        return failure
    main = _main()
    try:
        scope = invitations._authorize_org_scope(main, ctx, org_id)
        record = invitations._load_target_invitation(
            store, invitation_id, target_type="organization",
            organization_id=scope["organization"]["id"],
        )
        result = await invitations.retry_invitation_job(
            store, main, record["id"], ctx=ctx,
            source_ip=main._client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    except Exception as exc:  # noqa: BLE001
        return _error(main, exc)
    return JSONResponse(result)


# ── 团队邀请 ──────────────────────────────────────────────────────


@router.get("/api/teams/{team_id}/invitations")
async def list_team_invitations(team_id: str, request: Request) -> JSONResponse:
    ctx, store, failure = _session_context(request)
    if failure is not None:
        return failure
    main = _main()
    status = request.query_params.get("status") or None
    try:
        items = invitations.list_invitations(
            store, main, ctx, target_type="team",
            team_id=team_id, status=status,
        )
    except Exception as exc:  # noqa: BLE001
        return _error(main, exc)
    return JSONResponse({"invitations": items})


@router.post("/api/teams/{team_id}/invitations")
async def create_team_invitation(team_id: str, request: Request) -> JSONResponse:
    ctx, store, failure = _session_context(request)
    if failure is not None:
        return failure
    main = _main()
    body = await main._json_body(request)
    try:
        result = invitations.create_invitation(
            store,
            main,
            ctx,
            target_type="team",
            email=body.get("email"),
            team_id=team_id,
            role=body.get("role"),
            source_ip=main._client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    except Exception as exc:  # noqa: BLE001
        return _error(main, exc)
    return JSONResponse(result)


@router.post("/api/teams/{team_id}/invitations/{invitation_id}/resend")
async def resend_team_invitation(
    team_id: str, invitation_id: str, request: Request,
) -> JSONResponse:
    ctx, store, failure = _session_context(request)
    if failure is not None:
        return failure
    main = _main()
    try:
        result = invitations.resend_invitation(
            store, main, ctx, invitation_id,
            target_type="team", team_id=team_id,
            source_ip=main._client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    except Exception as exc:  # noqa: BLE001
        return _error(main, exc)
    return JSONResponse(result)


@router.post("/api/teams/{team_id}/invitations/{invitation_id}/revoke")
async def revoke_team_invitation(
    team_id: str, invitation_id: str, request: Request,
) -> JSONResponse:
    ctx, store, failure = _session_context(request)
    if failure is not None:
        return failure
    main = _main()
    try:
        result = invitations.revoke_invitation(
            store, main, ctx, invitation_id,
            target_type="team", team_id=team_id,
            source_ip=main._client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    except Exception as exc:  # noqa: BLE001
        return _error(main, exc)
    return JSONResponse(result)


@router.post("/api/teams/{team_id}/invitations/{invitation_id}/retry")
async def retry_team_invitation(
    team_id: str, invitation_id: str, request: Request,
) -> JSONResponse:
    ctx, store, failure = _session_context(request)
    if failure is not None:
        return failure
    main = _main()
    try:
        scope = invitations._authorize_team_scope(main, ctx, team_id)
        record = invitations._load_target_invitation(
            store, invitation_id, target_type="team", team_id=scope["team"]["id"],
        )
        result = await invitations.retry_invitation_job(
            store, main, record["id"], ctx=ctx,
            source_ip=main._client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    except Exception as exc:  # noqa: BLE001
        return _error(main, exc)
    return JSONResponse(result)
