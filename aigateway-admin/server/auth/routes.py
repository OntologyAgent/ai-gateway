"""认证 / 账号 / 会话 / 邀请 / 改密 / 权限事件路由（从 main.py 迁出的 19 条 APIRouter 路由）。

存储/会话助手、限流器、计划表与敏感操作判断经 server.main 动态解析，
保持测试对 main.* 的 patch 生效；强制改密中间件留在 main。
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from server.auth import identity_sync
from server.auth.store import AuthError, normalize_email
from server.system import write_confirm as confirm_layer

router = APIRouter()

ONBOARDING_REAUTH_SCOPE = "onboarding"
ONBOARDING_REAUTH_TTL_SECONDS = 300
LIFECYCLE_REAUTH_SCOPE = "subscription_lifecycle"
LIFECYCLE_REAUTH_CONTEXT = "run"
ACCOUNT_EMAIL_REAUTH_ACTION = "account.email"
ONBOARDING_REAUTH_ACTIONS = frozenset({
    "mail.settings",
    "mail.template",
    "mail.test",
    "mail.delivery",
    "onboarding.policy",
    "account.email",
})


def _main():
    from server import main

    return main


def _onboarding_store(main=None):
    """返回带入驻表的仓储（AuthStore 为唯一下位；测试 patch 的 store 也能包装）。"""
    from server.onboarding import mail

    target = main if main is not None else _main()
    try:
        raw = target._get_auth_store()
    except Exception:  # noqa: BLE001
        raw = None
    if raw is None:
        return None
    return mail.onboarding_store_for(raw, getattr(target, "ADMIN_DB", None))


def consume_onboarding_reauth(
    store, ctx: dict, request: Request, action: str, target: str | None = "",
) -> JSONResponse | None:
    """消费 onboarding 用途一次性二次验证令牌；成功返回 None，否则返回 403 错误响应。"""
    main = _main()
    proof = request.headers.get("x-reauth-token") or ""
    if not proof:
        return JSONResponse(
            {"error": "reauth_required", "message": "敏感操作需要输入当前密码再次验证。"},
            status_code=403,
        )
    context = f"{action}:{target or ''}"
    try:
        ok, reason = store.consume_reauth_token(
            proof,
            str(ctx.get("account_id") or ""),
            str(ctx.get("session_id") or ""),
            ONBOARDING_REAUTH_SCOPE,
            context,
        )
    except Exception:  # noqa: BLE001
        return main._admin_db_unavailable()
    if ok:
        return None
    failures = {
        "expired": ("reauth_expired", "二次验证已过期，请重新输入当前密码。"),
        "scope_mismatch": ("reauth_scope_mismatch", "二次验证与当前操作不匹配，请重新验证。"),
        "consumed": ("reauth_consumed", "这次二次验证已经用过，请重新输入当前密码。"),
    }
    code, message = failures.get(reason or "", ("reauth_invalid", "二次验证无效，请重新输入当前密码。"))
    return JSONResponse({"error": code, "message": message}, status_code=403)


def _audit_action(
    store, ctx: dict, request: Request, event: str, *, method: str,
    result: str = "success", detail: dict | None = None,
    target_account_id: str | None = None, login_name: str | None = None,
) -> None:
    main = _main()
    try:
        store.record_auth_event(
            event,
            actor_id=main._actor_id(ctx),
            target_account_id=target_account_id,
            login_name=login_name if login_name is not None else ctx.get("login_name"),
            source_ip=main._client_ip(request),
            user_agent=request.headers.get("user-agent"),
            method=method,
            result=result,
            detail=detail,
        )
    except Exception:  # noqa: BLE001 - 审计失败不影响主流程
        pass


def _format_expiry(expires_at: int) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(int(expires_at)))
    except (TypeError, ValueError, OverflowError):
        return ""


def _enqueue_account_invite(
    actor_id: str | None, account: dict, token: str, expires_at: int, invitation_id: str,
) -> dict | None:
    """入队账号邀请邮件；邮件服务未启用或入队失败返回 None，不影响邀请本身。"""
    from server.onboarding import mail

    email = account.get("email")
    if not isinstance(email, str) or not email.strip():
        return None
    onboarding = _onboarding_store()
    if onboarding is None:
        return None
    try:
        if not mail.system_mail_ready(onboarding):
            return None
    except Exception:  # noqa: BLE001
        return None
    inviter_name = ""
    if actor_id:
        try:
            actor = onboarding.get_account(actor_id)
            inviter_name = str(actor.get("display_name") or "")
        except Exception:  # noqa: BLE001
            inviter_name = ""
    context = {
        "token": token,
        "recipient_email": email.strip(),
        "inviter_name": inviter_name,
        "expires_at": _format_expiry(expires_at),
        "organization_name": "",
        "team_name": "",
        "role_name": "",
        "invitation_scope": "账号激活",
    }
    try:
        delivery = mail.enqueue_system_mail(
            onboarding,
            "account_invite",
            email.strip(),
            "account_invite",
            context,
            related_kind="invitation",
            related_id=invitation_id,
        )
    except Exception:  # noqa: BLE001 - 投递失败降级为人工链接
        return None
    return {"id": delivery.get("id"), "status": delivery.get("status")}


def _invitation_error_response(exc) -> JSONResponse:
    status = exc.status if isinstance(getattr(exc, "status", None), int) else 400
    body: dict = {"error": getattr(exc, "code", "invalid_request")}
    message = getattr(exc, "message", None)
    if isinstance(message, str) and message:
        body["message"] = message
    fields = getattr(exc, "fields", None)
    if isinstance(fields, dict) and fields:
        body["fields"] = fields
    extra = getattr(exc, "extra", None)
    if isinstance(extra, dict):
        body.update(extra)
    return JSONResponse(body, status_code=status)


@router.post("/api/auth/login")
async def login(request: Request) -> JSONResponse:
    main = _main()
    body = await main._json_body(request)
    client = main._client_ip(request)
    ua = request.headers.get("user-agent")

    store = main._get_auth_store()
    if store is None:
        return main._admin_db_unavailable()
    username = body.get("username", "")
    password = body.get("password", "")
    if not isinstance(username, str) or not isinstance(password, str) or not username or not password:
        return JSONResponse({"error": "invalid_parameters"}, status_code=400)
    wait = main._LOGIN_LIMITER.retry_after(client, username)
    if wait is not None:
        return JSONResponse(
            {"error": "too_many_attempts", "retry_after": wait},
            status_code=429,
            headers={"Retry-After": str(wait)},
        )
    try:
        account = store.authenticate_password(username, password)
    except Exception:
        return main._admin_db_unavailable()
    if account is None:
        main._LOGIN_LIMITER.record_failure(client, username)
        try:
            store.record_auth_event(
                "login_failed", login_name=username.strip() if isinstance(username, str) else None,
                source_ip=client, user_agent=ua, method="password", result="failed",
                detail={"reason": "invalid_credentials"},
            )
        except Exception:
            pass
        return JSONResponse({"error": "invalid_credentials", "message": "登录名或密码不正确。"}, status_code=401)
    main._LOGIN_LIMITER.clear(client, username)
    try:
        sess = store.create_session(account["id"], client, ua)
        store.mark_login_success(account["id"])
        store.record_auth_event(
            "login_success", target_account_id=account["id"], login_name=account["login_name"],
            source_ip=client, user_agent=ua, method="password", result="success",
            detail={"session_id": sess["id"]},
        )
    except main.AuthError as exc:
        return main._auth_error(exc)
    except Exception:
        return main._admin_db_unavailable()
    account_out = {**account, "role": main._role_of(account["id"])}
    response = JSONResponse({
        "authenticated": True, "via": "password",
        "account": account_out, "permissions": main._permissions_for_account(account["id"]),
        "expires_at": sess["expires_at"], "ttl": sess["ttl"], "idle_ttl": sess["idle_ttl"],
    })
    main._set_account_cookie(response, sess["token"], sess["ttl"])
    return response


@router.post("/api/auth/logout")
async def logout(request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    raw = request.cookies.get(main.COOKIE_NAME)
    if ctx is not None and raw:
        store = main._get_auth_store()
        if store is not None:
            try:
                store.revoke_session_by_token(raw, "logout")
                store.record_auth_event(
                    "logout", actor_id=ctx.get("account_id"), target_account_id=ctx.get("account_id"),
                    login_name=ctx.get("login_name"), source_ip=main._client_ip(request),
                    user_agent=request.headers.get("user-agent"), method="password", result="success",
                )
            except Exception:
                pass
    response = JSONResponse({"authenticated": False})
    response.delete_cookie(main.COOKIE_NAME, path="/")
    return response


@router.get("/api/auth/session")
async def session(request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    return JSONResponse({
        "authenticated": True, "via": ctx.get("via") or "password",
        "account": main._account_public(ctx), "permissions": main._permissions_for_account(ctx.get("account_id")),
        "expires_at": ctx.get("expires_at"),
        "idle_ttl": ctx.get("idle_ttl"), "idle_expires_at": ctx.get("idle_expires_at"),
    })


@router.post("/api/auth/reauth")
async def reauth(request: Request) -> JSONResponse:
    """敏感操作二次验证（M9.4）：核对当前密码，签发绑定账号 + 会话 + 计划的一次性凭证。"""
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    store = main._get_auth_store()
    if store is None:
        return main._admin_db_unavailable()
    body = await main._json_body(request)
    client = main._client_ip(request)
    ua = request.headers.get("user-agent")
    login_name = str(ctx.get("login_name") or "")
    wait = main._REAUTH_LIMITER.retry_after(client, login_name)
    if wait is not None:
        return JSONResponse(
            {"error": "too_many_attempts", "retry_after": wait, "message": "尝试次数太多，请稍后再试。"},
            status_code=429,
            headers={"Retry-After": str(wait)},
        )
    password = body.get("password", "")
    purpose = body.get("purpose")
    if purpose is not None:
        if purpose == LIFECYCLE_REAUTH_SCOPE:
            if not isinstance(password, str) or not password:
                return JSONResponse({"error": "invalid_parameters", "message": "需要当前密码。"}, status_code=400)
            try:
                ok = store.verify_account_password(ctx.get("account_id"), password)
            except Exception:
                return main._admin_db_unavailable()
            if not ok:
                main._REAUTH_LIMITER.record_failure(client, login_name)
                try:
                    store.record_auth_event(
                        "reauth_failed", actor_id=main._actor_id(ctx), target_account_id=main._actor_id(ctx),
                        login_name=login_name, source_ip=client, user_agent=ua, method="password",
                        result="failed",
                        detail={"reason": "invalid_credentials", "scope": LIFECYCLE_REAUTH_SCOPE},
                    )
                except Exception:
                    pass
                return JSONResponse({"error": "invalid_credentials", "message": "密码不正确。"}, status_code=401)
            main._REAUTH_LIMITER.clear(client, login_name)
            try:
                issued = store.issue_reauth_token(
                    main._actor_id(ctx), str(ctx.get("session_id") or ""),
                    LIFECYCLE_REAUTH_SCOPE, LIFECYCLE_REAUTH_CONTEXT, main.REAUTH_TTL_SECONDS,
                )
                store.record_auth_event(
                    "reauth_success", actor_id=main._actor_id(ctx), target_account_id=main._actor_id(ctx),
                    login_name=login_name, source_ip=client, user_agent=ua, method="password",
                    result="success", detail={"scope": LIFECYCLE_REAUTH_SCOPE},
                )
            except Exception:
                return main._admin_db_unavailable()
            return JSONResponse({"ok": True, "reauth_token": issued["token"], "expires_in": issued["ttl"]})
        if purpose != ONBOARDING_REAUTH_SCOPE:
            return JSONResponse({"error": "invalid_parameters", "message": "二次验证用途无效。"}, status_code=400)
        action = body.get("action")
        if not isinstance(action, str) or action not in ONBOARDING_REAUTH_ACTIONS:
            return JSONResponse({"error": "invalid_reauth_action", "message": "二次验证动作无效。"}, status_code=400)
        raw_target = body.get("target")
        if raw_target is None:
            target_value = ""
        elif isinstance(raw_target, str):
            target_value = raw_target.strip()
        else:
            return JSONResponse({"error": "invalid_parameters", "message": "二次验证目标无效。"}, status_code=400)
        if not isinstance(password, str) or not password:
            return JSONResponse({"error": "invalid_parameters", "message": "需要当前密码。"}, status_code=400)
        try:
            ok = store.verify_account_password(ctx.get("account_id"), password)
        except Exception:
            return main._admin_db_unavailable()
        if not ok:
            main._REAUTH_LIMITER.record_failure(client, login_name)
            try:
                store.record_auth_event(
                    "reauth_failed", actor_id=main._actor_id(ctx), target_account_id=main._actor_id(ctx),
                    login_name=login_name, source_ip=client, user_agent=ua, method="password",
                    result="failed",
                    detail={
                        "reason": "invalid_credentials",
                        "scope": ONBOARDING_REAUTH_SCOPE,
                        "action": action,
                        "target": target_value,
                    },
                )
            except Exception:
                pass
            return JSONResponse({"error": "invalid_credentials", "message": "密码不正确。"}, status_code=401)
        main._REAUTH_LIMITER.clear(client, login_name)
        context = f"{action}:{target_value}"
        try:
            issued = store.issue_reauth_token(
                main._actor_id(ctx), str(ctx.get("session_id") or ""),
                ONBOARDING_REAUTH_SCOPE, context, ONBOARDING_REAUTH_TTL_SECONDS,
            )
            store.record_auth_event(
                "reauth_success", actor_id=main._actor_id(ctx), target_account_id=main._actor_id(ctx),
                login_name=login_name, source_ip=client, user_agent=ua, method="password",
                result="success",
                detail={"scope": ONBOARDING_REAUTH_SCOPE, "action": action, "target": target_value},
            )
        except Exception:
            return main._admin_db_unavailable()
        return JSONResponse({"ok": True, "reauth_token": issued["token"], "expires_in": issued["ttl"]})

    change_token = body.get("change_token", "")
    if not isinstance(password, str) or not password or not isinstance(change_token, str) or not change_token:
        return JSONResponse({"error": "invalid_parameters", "message": "需要当前密码与变更计划编号。"}, status_code=400)
    entry = main._plans.get(change_token)
    if entry is None or entry.get("used") or entry["expires_at"] < time.time():
        return JSONResponse({"error": "change_token_invalid", "detail": "先预览再应用"}, status_code=422)
    if not main._sensitive_ops(entry["doc"].get("ops")):
        return JSONResponse({"error": "reauth_not_required", "detail": "这份计划不包含需要二次验证的操作"}, status_code=422)
    try:
        ok = store.verify_account_password(ctx.get("account_id"), password)
    except Exception:
        return main._admin_db_unavailable()
    if not ok:
        main._REAUTH_LIMITER.record_failure(client, login_name)
        try:
            store.record_auth_event(
                "reauth_failed", actor_id=main._actor_id(ctx), target_account_id=main._actor_id(ctx),
                login_name=login_name, source_ip=client, user_agent=ua, method="password",
                result="failed", detail={"reason": "invalid_credentials", "scope": main.REAUTH_SCOPE},
            )
        except Exception:
            pass
        return JSONResponse({"error": "invalid_credentials", "message": "密码不正确。"}, status_code=401)
    main._REAUTH_LIMITER.clear(client, login_name)
    try:
        issued = store.issue_reauth_token(
            main._actor_id(ctx), str(ctx.get("session_id") or ""), main.REAUTH_SCOPE,
            main._change_context(change_token), main.REAUTH_TTL_SECONDS,
        )
        store.record_auth_event(
            "reauth_success", actor_id=main._actor_id(ctx), target_account_id=main._actor_id(ctx),
            login_name=login_name, source_ip=client, user_agent=ua, method="password",
            result="success", detail={"scope": main.REAUTH_SCOPE},
        )
    except Exception:
        return main._admin_db_unavailable()
    return JSONResponse({"ok": True, "reauth_token": issued["token"], "expires_in": issued["ttl"]})


@router.get("/api/auth/accounts")
async def list_auth_accounts(request: Request) -> JSONResponse:
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    store = main._get_auth_store()
    if store is None:
        return main._admin_db_unavailable()
    perm = main._get_permission_store()
    if perm is None:
        return main._admin_db_unavailable()
    try:
        accounts = store.list_accounts()
        roles = {item["id"]: main._role_of(item["id"]) for item in accounts}
    except main.PermissionStoreError:
        return main._admin_db_unavailable()
    except Exception:
        return main._admin_db_unavailable()
    for item in accounts:
        item["role"] = roles.get(item["id"])
    return JSONResponse({"accounts": accounts})


@router.get("/api/auth/accounts/{account_id}")
async def get_auth_account_detail(account_id: str, request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    store = main._get_auth_store()
    if store is None:
        return main._admin_db_unavailable()
    try:
        account = store.get_account(account_id)
    except main.AuthError as exc:
        return main._auth_error(exc)
    except Exception:
        return main._admin_db_unavailable()
    try:
        role = main._role_of(account_id)
    except Exception:
        role = None
    try:
        sessions = store.list_sessions(account_id, ctx.get("session_id"))
    except Exception:
        return main._admin_db_unavailable()
    return JSONResponse({
        "account": {**account, "role": role},
        "sessions": sessions,
    })


@router.delete("/api/auth/accounts/{account_id}/sessions/{session_id}")
async def revoke_account_session(account_id: str, session_id: str, request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    store = main._get_auth_store()
    if store is None:
        return main._admin_db_unavailable()
    try:
        target = store.get_account(account_id)
    except main.AuthError as exc:
        return main._auth_error(exc)
    except Exception:
        return main._admin_db_unavailable()
    audit = {
        "event": "session_revoked",
        "actor_id": main._actor_id(ctx),
        "target_account_id": account_id,
        "login_name": target.get("login_name"),
        "source_ip": main._client_ip(request),
        "user_agent": request.headers.get("user-agent"),
        "method": "admin_session",
        "result": "success",
        "detail": {"session_id": session_id},
    }
    try:
        revoked = store.revoke_session(session_id, account_id, "admin_revoked", audit=audit)
    except Exception:
        return main._admin_db_unavailable()
    if not revoked:
        return JSONResponse({"error": "session_not_found", "message": "会话不存在。"}, status_code=404)
    response = JSONResponse({"revoked": True})
    if account_id == ctx.get("account_id") and session_id == ctx.get("session_id"):
        response.delete_cookie(main.COOKIE_NAME, path="/")
    return response


@router.post("/api/auth/accounts/{account_id}/sessions/revoke-all")
async def revoke_all_account_sessions(account_id: str, request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    store = main._get_auth_store()
    if store is None:
        return main._admin_db_unavailable()
    try:
        target = store.get_account(account_id)
    except main.AuthError as exc:
        return main._auth_error(exc)
    except Exception:
        return main._admin_db_unavailable()
    audit = {
        "event": "session_revoked",
        "actor_id": main._actor_id(ctx),
        "target_account_id": account_id,
        "login_name": target.get("login_name"),
        "source_ip": main._client_ip(request),
        "user_agent": request.headers.get("user-agent"),
        "method": "admin_session",
        "result": "success",
        "detail": {},
    }
    try:
        count = store.revoke_all_sessions(account_id, "admin_revoked", audit=audit)
    except Exception:
        return main._admin_db_unavailable()
    response = JSONResponse({"revoked": count})
    if account_id == ctx.get("account_id"):
        response.delete_cookie(main.COOKIE_NAME, path="/")
    return response


@router.get("/api/auth/permissions")
async def auth_permissions_matrix(request: Request) -> JSONResponse:
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    return JSONResponse(main.matrix_payload())


def _identity_user_row(main, user_id: str) -> tuple[dict | None, int | None, str | None]:
    """读身份库 users 行（只用于把登录账号挂到已有用户上）。"""
    if not main.KEYS_DB or not Path(main.KEYS_DB).exists():
        return None, 503, "keys_store_not_configured"
    try:
        conn = sqlite3.connect("file:" + main.KEYS_DB + "?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT id, kind, login_name, display_name, name FROM users WHERE id = ?", (user_id,)
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None, 503, "identity_model_not_ready"
    return (dict(row), None, None) if row is not None else (None, 404, "user_not_found")


def _last_org_admin_guard_response(main, user_id: str) -> JSONResponse | None:
    """停用身份库用户前的最后组织管理员预检；身份库存在但读取失败按失败关闭拒绝。"""
    try:
        conflict_org = identity_sync.last_org_admin_conflict_on_disable(main.KEYS_DB, user_id)
    except Exception:
        return JSONResponse(
            {
                "error": "identity_model_not_ready",
                "message": "读取身份库失败，无法校验最后一名启用组织管理员，已拒绝操作。",
            },
            status_code=503,
        )
    if conflict_org is None:
        return None
    return JSONResponse(
        {
            "error": "last_org_admin",
            "message": f"至少保留一个启用中的组织管理员：{conflict_org}",
        },
        status_code=409,
    )


@router.post("/api/auth/accounts")
async def create_auth_account(request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    store = main._get_auth_store()
    if store is None:
        return main._admin_db_unavailable()
    body = await main._json_body(request)
    from server.chat.form_gate import form_validation_error

    invalid = form_validation_error(
        "account_create",
        {
            "login_name": body.get("login_name"),
            "kind": body.get("kind", "internal"),
            "role": body.get("role"),
            "display_name": body.get("display_name"),
        },
    )
    if invalid is not None:
        return invalid
    invite = body.get("invite", True) is not False
    kind = body.get("kind", "internal")
    login_name = body.get("login_name")
    display_name = body.get("display_name", "")
    account_id = None
    user_id = body.get("user_id")
    email_value: str | None = None
    raw_email = body.get("email")
    if raw_email not in (None, ""):
        try:
            email_value = normalize_email(raw_email)
        except AuthError as exc:
            status = 422 if exc.code == "invalid_email" else exc.status
            return JSONResponse({"error": exc.code, "message": exc.message}, status_code=status)
        try:
            existing_email_account = store.find_account_by_email(email_value)
        except Exception:
            return main._admin_db_unavailable()
        if existing_email_account is not None:
            return JSONResponse({"error": "email_conflict", "message": "邮箱已被其他账号使用。"}, status_code=409)
        if not login_name and user_id is None:
            login_name = email_value
    if user_id is not None:
        if not isinstance(user_id, str) or not user_id.strip():
            return JSONResponse({"error": "invalid_parameters", "detail": "user_id 非法"}, status_code=422)
        user_id = user_id.strip()
        try:
            store.get_account(user_id)
            return JSONResponse({"error": "account_exists", "message": "该用户已经有登录账号。"}, status_code=409)
        except main.AuthError as exc:
            if exc.code != "account_not_found":
                return main._auth_error(exc)
        except Exception:
            return main._admin_db_unavailable()
        row, status, error = _identity_user_row(main, user_id)
        if row is None:
            return JSONResponse({"error": error}, status_code=status or 404)
        kind = row.get("kind") if row.get("kind") in ("internal", "external") else "internal"
        login_name = login_name or row.get("login_name") or user_id
        display_name = display_name or row.get("display_name") or row.get("name") or ""
        account_id = user_id
    role = body.get("role")
    if kind == "internal":
        role = role or "internal_readonly"
        if role not in main.INTERNAL_ROLES:
            return JSONResponse({"error": "invalid_role", "message": "角色无效。"}, status_code=400)
    else:
        role = None
    perm = main._get_permission_store()
    if kind == "internal" and perm is None:
        return main._admin_db_unavailable()
    if user_id is not None:
        guarded = _last_org_admin_guard_response(main, user_id)
        if guarded is not None:
            return guarded
    actor_id = main._actor_id(ctx)
    client_ip = main._client_ip(request)
    user_agent = request.headers.get("user-agent")
    audit = {
        "event": "account_created",
        "actor_id": actor_id,
        "source_ip": client_ip,
        "user_agent": user_agent,
        "method": "account_create",
        "result": "success",
        "detail": {"kind": kind, "role": role},
    }
    invite_audit = {
        "event": "invite_issued",
        "actor_id": actor_id,
        "source_ip": client_ip,
        "user_agent": user_agent,
        "method": "invite",
        "result": "success",
        "detail": {"delivery_status": None},
    }
    confirm_entry, denied = confirm_layer.confirm_gate(
        request, "account_create", confirm_layer.account_create_target(body), body,
    )
    if denied is not None:
        return denied
    try:
        account, inv = store.create_account(
            login_name, kind, display_name,
            created_by=actor_id, invite=invite, account_id=account_id,
            email=email_value, audit=audit,
            invite_audit=invite_audit if invite else None,
        )
    except main.AuthError as exc:
        return main._auth_error(exc)
    except Exception:
        return main._admin_db_unavailable()
    if role is not None:
        try:
            perm.set_role(account["id"], role, updated_by=actor_id)
        except main.PermissionStoreError:
            return main._admin_db_unavailable()
    account = {**account, "role": role}
    try:
        identity_sync.ensure_user(main.KEYS_DB, account)
    except Exception:
        pass
    delivery = None
    if inv is not None and email_value:
        delivery = _enqueue_account_invite(
            actor_id, account, inv["token"], inv["expires_at"], inv["id"],
        )
    result: dict = {"account": account}
    if inv is not None:
        result["invite"] = {
            "token": inv["token"],
            "link": "/accept-invite#token=" + quote(inv["token"], safe=""),
            "expires_at": inv["expires_at"],
        }
        result["delivery"] = delivery
    confirm_layer.record_write_confirmed(request, confirm_entry, execution_ref=str(account.get("id") or ""))
    return JSONResponse(result)


@router.post("/api/auth/accounts/{account_id}/disable")
async def disable_auth_account(account_id: str, request: Request) -> JSONResponse:
    main = _main()
    return await main._set_account_enabled(account_id, request, enabled=False)


@router.post("/api/auth/accounts/{account_id}/enable")
async def enable_auth_account(account_id: str, request: Request) -> JSONResponse:
    main = _main()
    return await main._set_account_enabled(account_id, request, enabled=True)


@router.post("/api/auth/accounts/{account_id}/role")
async def set_auth_account_role(account_id: str, request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    store = main._get_auth_store()
    perm = main._get_permission_store()
    if store is None or perm is None:
        return main._admin_db_unavailable()
    body = await main._json_body(request)
    role = body.get("role")
    from server.chat.form_gate import form_validation_error

    invalid = form_validation_error("account_role", {"id": account_id, "role": role})
    if invalid is not None:
        return invalid
    if not isinstance(role, str) or role not in main.INTERNAL_ROLES:
        return JSONResponse({"error": "invalid_role", "message": "角色无效。"}, status_code=400)
    try:
        target = store.get_account(account_id)
    except main.AuthError as exc:
        return main._auth_error(exc)
    except Exception:
        return main._admin_db_unavailable()
    if target.get("kind") != "internal":
        return JSONResponse({"error": "role_not_applicable", "message": "只有内部账号可以设置内部角色。"}, status_code=400)
    confirm_entry, denied = confirm_layer.confirm_gate(
        request, "account_role", account_id, {"role": role},
    )
    if denied is not None:
        return denied
    try:
        before = perm.get_role(account_id)
        if before == role:
            return JSONResponse({"account": {**target, "role": role}, "before": before, "revoked_sessions": 0})
        if before == "platform_admin" and role != "platform_admin" and perm.active_platform_admin_count() <= 1:
            return JSONResponse({"error": "last_platform_admin", "message": "至少保留一个启用的平台超管。"}, status_code=409)
        before, revoked = perm.change_role(
            account_id, role, actor_id=main._actor_id(ctx), login_name=target.get("login_name"),
            source_ip=main._client_ip(request), user_agent=request.headers.get("user-agent"),
        )
    except main.PermissionStoreError:
        return main._admin_db_unavailable()
    confirm_layer.record_write_confirmed(request, confirm_entry, execution_ref=account_id)
    response = JSONResponse({"account": {**target, "role": role}, "before": before, "revoked_sessions": revoked})
    if account_id == ctx.get("account_id"):
        response.delete_cookie(main.COOKIE_NAME, path="/")
    return response


async def _set_account_enabled(account_id: str, request: Request, *, enabled: bool) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    from server.chat.form_gate import form_validation_error

    invalid = form_validation_error(
        "account_enable" if enabled else "account_disable", {"id": account_id}
    )
    if invalid is not None:
        return invalid
    store = main._get_auth_store()
    if store is None:
        return main._admin_db_unavailable()
    kind = "account_enable" if enabled else "account_disable"
    confirm_entry, denied = confirm_layer.confirm_gate(request, kind, account_id, {})
    if denied is not None:
        return denied
    try:
        target = store.get_account(account_id)
    except main.AuthError as exc:
        return main._auth_error(exc)
    except Exception:
        return main._admin_db_unavailable()
    before_status = target.get("status")
    if not enabled:
        perm = main._get_permission_store()
        if perm is not None:
            try:
                if target.get("status") == "active" and main._role_of(account_id) == "platform_admin" and perm.active_platform_admin_count() <= 1:
                    return JSONResponse({"error": "last_platform_admin", "message": "至少保留一个启用的平台超管。"}, status_code=409)
            except main.AuthError:
                pass
            except main.PermissionStoreError:
                return main._admin_db_unavailable()
        guarded = _last_org_admin_guard_response(main, account_id)
        if guarded is not None:
            return guarded
    status_after = "disabled" if not enabled else ("invited" if target.get("status") == "invited" else "active")
    audit = {
        "event": "account_enabled" if enabled else "account_disabled",
        "actor_id": main._actor_id(ctx),
        "target_account_id": account_id,
        "login_name": target.get("login_name"),
        "source_ip": main._client_ip(request),
        "user_agent": request.headers.get("user-agent"),
        "method": "account_status",
        "result": "success",
        "detail": {"status_before": before_status, "status_after": status_after},
    }
    try:
        account = store.set_account_status(account_id, enabled, audit=audit)
    except main.AuthError as exc:
        return main._auth_error(exc)
    except Exception:
        return main._admin_db_unavailable()
    try:
        identity_sync.sync_account_status(main.KEYS_DB, account)
    except Exception:
        pass
    confirm_layer.record_write_confirmed(request, confirm_entry, execution_ref=account_id)
    return JSONResponse({"account": {**account, "role": main._role_of(account_id)}})


@router.post("/api/auth/accounts/{account_id}/invite")
async def invite_auth_account(account_id: str, request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    from server.chat.form_gate import form_validation_error

    invalid = form_validation_error("account_invite", {"id": account_id})
    if invalid is not None:
        return invalid
    store = main._get_auth_store()
    if store is None:
        return main._admin_db_unavailable()
    actor_id = main._actor_id(ctx)
    audit = {
        "event": "invite_issued",
        "actor_id": actor_id,
        "source_ip": main._client_ip(request),
        "user_agent": request.headers.get("user-agent"),
        "method": "invite",
        "result": "success",
        "detail": {"delivery_status": None},
    }
    confirm_entry, denied = confirm_layer.confirm_gate(request, "account_invite", account_id, {})
    if denied is not None:
        return denied
    try:
        account, inv = store.issue_invite(
            account_id, created_by=actor_id, audit=audit,
        )
    except main.AuthError as exc:
        return main._auth_error(exc)
    except Exception:
        return main._admin_db_unavailable()
    delivery = _enqueue_account_invite(
        actor_id, account, inv["token"], inv["expires_at"], inv["id"],
    )
    confirm_layer.record_write_confirmed(request, confirm_entry, execution_ref=account_id)
    return JSONResponse({
        "account": account,
        "invite": {
            "token": inv["token"],
            "link": "/accept-invite#token=" + quote(inv["token"], safe=""),
            "expires_at": inv["expires_at"],
        },
        "delivery": delivery,
    })


@router.put("/api/auth/accounts/{account_id}/email")
async def update_auth_account_email(account_id: str, request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    store = main._get_auth_store()
    if store is None:
        return main._admin_db_unavailable()
    denied = consume_onboarding_reauth(
        store, ctx, request, ACCOUNT_EMAIL_REAUTH_ACTION, account_id,
    )
    if denied is not None:
        return denied
    body = await main._json_body(request)
    verified = body.get("verified") is True
    audit = {
        "event": "account_email_updated",
        "actor_id": main._actor_id(ctx),
        "target_account_id": account_id,
        "source_ip": main._client_ip(request),
        "user_agent": request.headers.get("user-agent"),
        "method": "account_email",
        "result": "success",
        "detail": {},
    }
    try:
        account = store.set_account_email(account_id, body.get("email"), verified=verified, audit=audit)
    except main.AuthError as exc:
        if exc.code == "invalid_email":
            return JSONResponse({"error": "invalid_email", "message": exc.message}, status_code=422)
        return main._auth_error(exc)
    except Exception:
        return main._admin_db_unavailable()
    try:
        role = main._role_of(account_id)
    except Exception:
        role = None
    return JSONResponse({"account": {**account, "role": role}})


def _account_invitation_public(onboarding: Any, record: dict) -> dict:
    from server.onboarding import invitations

    return invitations._public_invitation(
        record,
        invitations._latest_delivery(onboarding, record["id"]),
        detailed_delivery=True,
    )


@router.get("/api/auth/accounts/{account_id}/invitations")
async def list_account_invitations(
    account_id: str, request: Request, status: str | None = None,
) -> JSONResponse:
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    store = main._get_auth_store()
    onboarding = _onboarding_store(main)
    if store is None or onboarding is None:
        return main._admin_db_unavailable()
    try:
        store.get_account(account_id)
    except main.AuthError as exc:
        return main._auth_error(exc)
    except Exception:
        return main._admin_db_unavailable()
    try:
        records = onboarding.list_invitations(
            target_type="account", account_id=account_id, status=status or None,
        )
    except main.AuthError as exc:
        return main._auth_error(exc)
    except Exception:
        return main._admin_db_unavailable()
    items = [_account_invitation_public(onboarding, record) for record in records]
    return JSONResponse({"invitations": items})


@router.post("/api/auth/accounts/{account_id}/invitations/{invitation_id}/revoke")
async def revoke_account_invitation(
    account_id: str, invitation_id: str, request: Request,
) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    store = main._get_auth_store()
    onboarding = _onboarding_store(main)
    if store is None or onboarding is None:
        return main._admin_db_unavailable()
    try:
        store.get_account(account_id)
    except main.AuthError as exc:
        return main._auth_error(exc)
    except Exception:
        return main._admin_db_unavailable()
    try:
        record = onboarding.get_invitation(invitation_id)
    except Exception:
        return main._admin_db_unavailable()
    if (
        record is None
        or record.get("target_type") != "account"
        or record.get("account_id") != account_id
    ):
        return JSONResponse({"error": "invite_not_found", "message": "邀请不存在。"}, status_code=404)
    if record.get("consumed_at") is not None:
        return JSONResponse(
            {"error": "invite_state_conflict", "message": "邀请已使用，无法撤销。"}, status_code=409,
        )
    if record.get("revoked_at") is None:
        audit = {
            "event": "invitation_revoked",
            "actor_id": main._actor_id(ctx),
            "target_account_id": account_id,
            "login_name": record.get("email"),
            "source_ip": main._client_ip(request),
            "user_agent": request.headers.get("user-agent"),
            "method": "invitation",
            "result": "success",
            "detail": {
                "invitation_id": record.get("id"),
                "target_type": "account",
                "account_id": account_id,
            },
        }
        try:
            onboarding.revoke_invitation(record["id"], audit=audit)
            record = onboarding.get_invitation(record["id"]) or record
        except Exception:
            return main._admin_db_unavailable()
    return JSONResponse({"invitation": _account_invitation_public(onboarding, record)})


@router.post("/api/auth/accounts/{account_id}/reset-password")
async def reset_auth_account_password(account_id: str, request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    from server.chat.form_gate import form_validation_error

    invalid = form_validation_error("account_reset_password", {"id": account_id})
    if invalid is not None:
        return invalid
    store = main._get_auth_store()
    if store is None:
        return main._admin_db_unavailable()
    body = await main._json_body(request)
    admin_password = body.get("admin_password", "")
    new_password = body.get("new_password", "")
    client = main._client_ip(request)
    ua = request.headers.get("user-agent")
    login_name = str(ctx.get("login_name") or "")
    wait = main._REAUTH_LIMITER.retry_after(client, login_name)
    if wait is not None:
        return JSONResponse(
            {"error": "too_many_attempts", "retry_after": wait, "message": "尝试次数太多，请稍后再试。"},
            status_code=429,
            headers={"Retry-After": str(wait)},
        )
    try:
        ok = store.verify_account_password(ctx.get("account_id"), admin_password)
    except Exception:
        return main._admin_db_unavailable()
    if not ok:
        main._REAUTH_LIMITER.record_failure(client, login_name)
        try:
            store.record_auth_event(
                "reauth_failed", actor_id=main._actor_id(ctx), target_account_id=main._actor_id(ctx),
                login_name=login_name, source_ip=client, user_agent=ua, method="password",
                result="failed",
                detail={"reason": "invalid_credentials", "scope": "account.reset_password"},
            )
        except Exception:
            pass
        return JSONResponse({"error": "admin_password_invalid", "message": "管理员密码不正确。"}, status_code=403)
    main._REAUTH_LIMITER.clear(client, login_name)
    confirm_entry, denied = confirm_layer.confirm_gate(
        request, "account_reset_password", account_id,
        {"admin_password": admin_password, "new_password": new_password},
    )
    if denied is not None:
        return denied
    try:
        before_account = store.get_account(account_id)
    except main.AuthError as exc:
        return main._auth_error(exc)
    except Exception:
        return main._admin_db_unavailable()
    audit = {
        "event": "password_reset",
        "actor_id": main._actor_id(ctx),
        "target_account_id": account_id,
        "login_name": before_account["login_name"],
        "source_ip": client,
        "user_agent": ua,
        "method": "admin_reset",
        "result": "success",
        "detail": {
            "must_change_password_before": bool(before_account.get("must_change_password")),
            "must_change_password_after": True,
            "revoked_sessions": True,
        },
    }
    try:
        account = store.admin_reset_password(account_id, new_password, audit=audit)
    except main.AuthError as exc:
        return main._auth_error(exc)
    except Exception:
        return main._admin_db_unavailable()
    try:
        from server.system import alerts as alerts

        await alerts.notify_security_event(
            main.ADMIN_DB,
            "管理员已重置你的密码",
            {"login_name": account.get("login_name"), "method": "admin_reset"},
            account_login=account.get("login_name"),
        )
    except Exception:
        pass
    confirm_layer.record_write_confirmed(request, confirm_entry, execution_ref=account_id)
    return JSONResponse({"account": account})


@router.post("/api/auth/invite/info")
async def auth_invite_info(request: Request) -> JSONResponse:
    main = _main()
    store = _onboarding_store(main)
    if store is None:
        return main._admin_db_unavailable()
    body = await main._json_body(request)
    from server.onboarding import invitations

    try:
        return JSONResponse(invitations.get_invite_info_for_accept(store, main, body.get("token")))
    except Exception:
        return main._admin_db_unavailable()


def _attach_invite_session(main: Any, store: Any, account: dict | None, request: Request, response: JSONResponse) -> None:
    """邀请接受激活成功后签发本地密码会话并写账号 Cookie。"""
    if not isinstance(account, dict) or account.get("status") != "active":
        return
    try:
        sess = store.create_session(
            account["id"], main._client_ip(request),
            request.headers.get("user-agent"), via="password",
        )
        main._set_account_cookie(response, sess["token"], sess["ttl"])
    except Exception:  # noqa: BLE001 - 会话签发失败不影响邀请接受结果
        pass


@router.post("/api/auth/invite/accept")
async def auth_invite_accept(request: Request) -> JSONResponse:
    main = _main()
    store = _onboarding_store(main)
    if store is None:
        return main._admin_db_unavailable()
    body = await main._json_body(request)
    from server.onboarding import invitations

    client_ip = main._client_ip(request)
    user_agent = request.headers.get("user-agent")
    try:
        result = await invitations.accept_invitation(
            store,
            main,
            body.get("token"),
            body.get("password"),
            body.get("display_name"),
            source_ip=client_ip,
            user_agent=user_agent,
        )
    except invitations.InvitationError as exc:
        return _invitation_error_response(exc)
    except main.AuthError as exc:
        return main._auth_error(exc)
    except Exception:
        return main._admin_db_unavailable()
    if result.get("activated"):
        account = None
        try:
            found = store.find_account_by_login(result.get("login_name"))
            if found is not None:
                account = store.get_account(found["id"])
        except Exception:
            account = None
        if account is not None:
            try:
                identity_sync.sync_account_status(main.KEYS_DB, account)
            except Exception:
                pass
            try:
                store.record_auth_event(
                    "invite_accepted", actor_id=account["id"], target_account_id=account["id"],
                    login_name=account["login_name"], source_ip=client_ip,
                    user_agent=user_agent, method="invite", result="success",
                    detail={"target_type": "account"},
                )
            except Exception:
                pass
        response = JSONResponse({"activated": True, "login_name": result.get("login_name")})
        _attach_invite_session(main, store, account, request, response)
        return response
    state = result.get("provisioning")
    if state == "failed":
        return JSONResponse(
            {
                "error": "provisioning_failed",
                "accepted": True,
                "message": "开通未完成，可点击「重试开通」再试；若仍失败，请联系组织管理员或平台管理员重试。",
            },
            status_code=503,
        )
    status_code = 200 if state == "applied" else 202
    response = JSONResponse(result, status_code=status_code)
    if result.get("created_account") and state == "applied":
        account = None
        try:
            found = store.find_account_by_login(result.get("login_name"))
            if found is not None:
                account = store.get_account(found["id"])
        except Exception:
            account = None
        _attach_invite_session(main, store, account, request, response)
    return response


@router.post("/api/auth/password/change")
async def change_auth_password(request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    store = main._get_auth_store()
    if store is None:
        return main._admin_db_unavailable()
    body = await main._json_body(request)
    audit = {
        "event": "password_changed",
        "actor_id": ctx["account_id"],
        "target_account_id": ctx["account_id"],
        "login_name": ctx.get("login_name"),
        "source_ip": main._client_ip(request),
        "user_agent": request.headers.get("user-agent"),
        "method": "password",
        "result": "success",
        "detail": {},
    }
    try:
        account = store.change_password(
            ctx["account_id"], body.get("current_password", ""), body.get("new_password", ""),
            ctx.get("session_id"), via=ctx.get("via") or "password", audit=audit,
        )
    except main.AuthError as exc:
        return main._auth_error(exc)
    except Exception:
        return main._admin_db_unavailable()
    try:
        from server.system import alerts as alerts

        await alerts.notify_security_event(
            main.ADMIN_DB,
            "你的密码已修改",
            {"login_name": ctx.get("login_name"), "method": "password_change"},
            account_login=ctx.get("login_name"),
        )
    except Exception:
        pass
    return JSONResponse({"account": account, "must_change_password": False})


@router.get("/api/auth/sessions")
async def list_auth_sessions(request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    store = main._get_auth_store()
    if store is None:
        return main._admin_db_unavailable()
    try:
        return JSONResponse({"sessions": store.list_sessions(ctx["account_id"], ctx.get("session_id"))})
    except Exception:
        return main._admin_db_unavailable()


@router.delete("/api/auth/sessions/{session_id}")
async def revoke_auth_session(session_id: str, request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    store = main._get_auth_store()
    if store is None:
        return main._admin_db_unavailable()
    audit = {
        "event": "session_revoked",
        "actor_id": ctx["account_id"],
        "target_account_id": ctx["account_id"],
        "login_name": ctx.get("login_name"),
        "source_ip": main._client_ip(request),
        "user_agent": request.headers.get("user-agent"),
        "method": "session",
        "result": "success",
        "detail": {"session_id": session_id},
    }
    try:
        revoked = store.revoke_session(session_id, ctx["account_id"], "kicked", audit=audit)
    except Exception:
        return main._admin_db_unavailable()
    if not revoked:
        return JSONResponse({"error": "session_not_found", "message": "会话不存在。"}, status_code=404)
    response = JSONResponse({"revoked": True})
    if session_id == ctx.get("session_id"):
        response.delete_cookie(main.COOKIE_NAME, path="/")
    return response


@router.post("/api/auth/sessions/revoke-others")
async def revoke_other_auth_sessions(request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    store = main._get_auth_store()
    if store is None:
        return main._admin_db_unavailable()
    audit = {
        "event": "session_revoked",
        "actor_id": ctx["account_id"],
        "target_account_id": ctx["account_id"],
        "login_name": ctx.get("login_name"),
        "source_ip": main._client_ip(request),
        "user_agent": request.headers.get("user-agent"),
        "method": "session",
        "result": "success",
        "detail": {},
    }
    try:
        count = store.revoke_other_sessions(
            ctx["account_id"], ctx["session_id"], "revoke_others", audit=audit,
        )
    except Exception:
        return main._admin_db_unavailable()
    return JSONResponse({"revoked": count})


@router.get("/api/auth/events")
async def list_auth_events(request: Request, event: str | None = None, account_id: str | None = None, limit: int = 200) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    store = main._get_auth_store()
    if store is None:
        return main._admin_db_unavailable()
    from server.auth import bindings

    role = main._role_of(ctx.get("account_id"))
    bound = role in bindings.BOUND_ROLES and bindings.bound_ok(main, ctx.get("account_id"))
    decision = main.evaluate(role, "audit.read", bound=bound)
    if not decision.allowed:
        return main._forbidden("audit.read", reason=decision.reason)
    if decision.audit_filter is not None:
        return main._forbidden("audit.read", "当前角色只能查看部分审计类别。", reason="partial_audit")
    try:
        events = store.list_auth_events(limit=limit, event=event, account_id=account_id)
    except Exception:
        return main._admin_db_unavailable()
    if decision.scope == "org":
        # org_admin 只能看本组织成员相关的事件；admin_auth_events 没有组织列，按成员账号过滤。
        scope = bindings.scope_for_ctx(main, ctx)
        if scope.get("invalid"):
            events = []
        else:
            member_ids = set(bindings.org_member_ids(main, list(scope.get("admin_org_ids") or [])))
            events = [
                item for item in events
                if str(item.get("actor_id") or "") in member_ids
                or str(item.get("target_account_id") or "") in member_ids
            ]
    return JSONResponse({"events": events})
