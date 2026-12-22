"""V1.2 自助找回密码（M14.13）与管理员生成重置链接。

- 公开入口提交登录名 / 邮箱：无论账号是否存在都回同样结果（防枚举）。
- 邮箱在册时签发 10 分钟、单次消费的重置令牌；有已启用的邮件通知渠道就发送链接，
  未配置渠道时只把链接交给管理员在账号页生成并人工转发（复制一次性链接）。
- 打开链接由用户自己设置并确认新密码，不生成随机口令、不回传明文；重置成功撤销全部会话并写审计。
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from urllib.parse import quote

from server.system import alerts as alerts
from server.auth.store import LoginRateLimiter

router = APIRouter()

_FORGOT_LIMITER = LoginRateLimiter(window_seconds=900, limit=10, lock_seconds=900)
RESET_TTL_SECONDS = 600
GENERIC_MESSAGE = "如果该账号存在，重置链接已发送到账号邮箱；未收到请联系管理员。"


def _main():
    from server import main

    return main


def _email_channel(admin_db: str | None) -> dict[str, Any] | None:
    if not admin_db or not Path(admin_db).exists():
        return None
    conn = sqlite3.connect("file:" + admin_db + "?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM notification_channels WHERE kind='email' AND enabled=1 ORDER BY id LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        import json

        config = json.loads(row["config_json"] or "{}")
        return {"id": str(row["id"]), "kind": "email", "config": config if isinstance(config, dict) else {}}
    except (sqlite3.Error, ValueError):
        return None
    finally:
        conn.close()


def _system_mail_store(main: Any) -> Any | None:
    try:
        from server.onboarding import mail

        raw = main._get_auth_store()
        return mail.onboarding_store_for(raw, getattr(main, "ADMIN_DB", None))
    except Exception:  # noqa: BLE001 - 系统邮件不可用不影响旧路径
        return None


def _system_recipient(account: dict[str, Any]) -> str | None:
    email = account.get("email")
    if isinstance(email, str) and email.strip():
        return email.strip()
    login = account.get("login_name")
    if isinstance(login, str) and "@" in login:
        return login.strip()
    return None


def _enqueue_password_reset(
    mail_store: Any, account: dict[str, Any], token: str, related_id: str | None = None,
) -> dict[str, Any] | None:
    from server.onboarding import mail

    if mail_store is None or not mail.system_mail_ready(mail_store):
        return None
    recipient = _system_recipient(account)
    if not recipient:
        return None
    try:
        return mail.enqueue_password_reset(
            mail_store,
            recipient,
            token,
            login_name=account.get("login_name"),
            expires_minutes=RESET_TTL_SECONDS // 60,
            related_id=related_id,
        )
    except Exception:  # noqa: BLE001 - 失败关闭并保留旧渠道/人工回退
        return None


def _deliver_link(main: Any, channel: dict[str, Any], login_name: str, link: str) -> str | None:
    event = {
        "title": "AI Gateway 密码重置链接",
        "severity": "info",
        "detail": {
            "login_name": login_name,
            "link": link,
            "expires_minutes": RESET_TTL_SECONDS // 60,
            "note": "如果不是你本人请求，请忽略本邮件；链接只能使用一次。",
        },
    }
    return alerts.deliver_once(channel, event)


@router.post("/api/auth/forgot-password")
async def forgot_password(request: Request) -> JSONResponse:
    main = _main()
    body = await main._json_body(request)
    raw = body.get("login_name") or body.get("email") or ""
    login = raw.strip() if isinstance(raw, str) else ""
    client = main._client_ip(request)
    ua = request.headers.get("user-agent")
    wait = _FORGOT_LIMITER.retry_after(client, login)
    if wait is not None:
        return JSONResponse(
            {"error": "too_many_attempts", "retry_after": wait, "message": "请求过于频繁，请稍后再试。"},
            status_code=429,
            headers={"Retry-After": str(wait)},
        )
    store = main._get_auth_store()
    if store is None:
        return main._admin_db_unavailable()
    account = store.find_account_by_login(login) if login else None
    eligible = bool(account and account.get("kind") == "external" and account.get("status") == "active")
    if not eligible:
        _FORGOT_LIMITER.record_failure(client, login)
        return JSONResponse({"ok": True, "message": GENERIC_MESSAGE})
    try:
        issued = store.issue_password_reset(account["id"], RESET_TTL_SECONDS)
    except main.AuthError:
        return JSONResponse({"ok": True, "message": GENERIC_MESSAGE})
    except Exception:
        return JSONResponse({"ok": True, "message": GENERIC_MESSAGE})
    link = "/reset-password#token=" + quote(issued["token"], safe="")
    try:
        store.record_auth_event(
            "password_reset_requested",
            target_account_id=account["id"],
            login_name=account.get("login_name"),
            source_ip=client,
            user_agent=ua,
            method="forgot",
            result="success",
        )
    except Exception:
        pass
    mail_store = _system_mail_store(main)
    enqueue_account = dict(account)
    try:
        full_account = store.get_account(account["id"])
        if isinstance(full_account.get("email"), str):
            enqueue_account["email"] = full_account["email"]
    except Exception:  # noqa: BLE001 - 读取失败退回 login_name 判断
        pass
    queued = _enqueue_password_reset(mail_store, enqueue_account, issued["token"])
    if queued is not None:
        try:
            store.record_auth_event(
                "password_reset_email_queued",
                target_account_id=account["id"],
                login_name=account.get("login_name"),
                source_ip=client,
                user_agent=ua,
                method="forgot",
                result="success",
                detail={"delivery_id": queued["id"], "status": queued.get("status")},
            )
        except Exception:
            pass
        return JSONResponse({"ok": True, "message": GENERIC_MESSAGE})
    channel = _email_channel(main.ADMIN_DB)
    if channel is not None:
        error = await _to_thread_deliver(main, channel, account.get("login_name") or login, link)
        if error is not None:
            try:
                store.record_auth_event(
                    "password_reset_email_failed",
                    target_account_id=account["id"],
                    login_name=account.get("login_name"),
                    source_ip=client,
                    user_agent=ua,
                    method="forgot",
                    result="failed",
                    detail={"reason": error[:80]},
                )
            except Exception:
                pass
    return JSONResponse({"ok": True, "message": GENERIC_MESSAGE})


async def _to_thread_deliver(main: Any, channel: dict[str, Any], login_name: str, link: str) -> str | None:
    import asyncio

    return await asyncio.to_thread(_deliver_link, main, channel, login_name, link)


@router.post("/api/auth/reset-password/info")
async def reset_password_info(request: Request) -> JSONResponse:
    main = _main()
    body = await main._json_body(request)
    store = main._get_auth_store()
    if store is None:
        return main._admin_db_unavailable()
    info = store.get_password_reset_info(body.get("token"))
    if not info.get("valid"):
        return JSONResponse(info)
    return JSONResponse(
        {
            "valid": True,
            "login_name": info.get("login_name"),
            "display_name": info.get("display_name"),
            "expires_at": info.get("expires_at"),
        }
    )


@router.post("/api/auth/reset-password/accept")
async def reset_password_accept(request: Request) -> JSONResponse:
    main = _main()
    body = await main._json_body(request)
    store = main._get_auth_store()
    if store is None:
        return main._admin_db_unavailable()
    token = body.get("token")
    password = body.get("password")
    confirm = body.get("confirm_password")
    if not isinstance(password, str) or not password:
        return JSONResponse({"error": "password_policy", "message": "密码不能为空。"}, status_code=400)
    if confirm is not None and confirm != password:
        return JSONResponse({"error": "password_mismatch", "message": "两次输入的密码不一致。"}, status_code=400)
    try:
        account = store.consume_password_reset(token, password)
    except main.AuthError as exc:
        return main._auth_error(exc)
    except Exception:
        return main._admin_db_unavailable()
    client = main._client_ip(request)
    ua = request.headers.get("user-agent")
    try:
        store.record_auth_event(
            "password_reset_completed",
            actor_id=account["id"],
            target_account_id=account["id"],
            login_name=account.get("login_name"),
            source_ip=client,
            user_agent=ua,
            method="forgot",
            result="success",
            detail={"revoked_sessions": True},
        )
    except Exception:
        pass
    try:
        await alerts.notify_security_event(
            main.ADMIN_DB,
            "你的密码已通过邮箱重置",
            {"login_name": account.get("login_name"), "method": "self_service_reset"},
            account_login=account.get("login_name"),
        )
    except Exception:
        pass
    return JSONResponse({"ok": True, "login_name": account.get("login_name")})


@router.post("/api/auth/accounts/{account_id}/reset-link")
async def admin_reset_link(account_id: str, request: Request) -> JSONResponse:
    """管理员生成一次性重置链接（未配置邮件渠道时人工转发）；发送失败返回可见错误。"""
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
        issued = store.issue_password_reset(account_id, RESET_TTL_SECONDS)
    except main.AuthError as exc:
        return main._auth_error(exc)
    except Exception:
        return main._admin_db_unavailable()
    link = "/reset-password#token=" + quote(issued["token"], safe="")
    try:
        store.record_auth_event(
            "password_reset_link_issued",
            actor_id=main._actor_id(ctx),
            target_account_id=account_id,
            login_name=account.get("login_name"),
            source_ip=main._client_ip(request),
            user_agent=request.headers.get("user-agent"),
            method="admin_reset_link",
            result="success",
        )
    except Exception:
        pass
    mail_store = _system_mail_store(main)
    queued = _enqueue_password_reset(mail_store, account, issued["token"])
    if queued is not None:
        return JSONResponse(
            {
                "ok": True,
                "link": link,
                "expires_at": issued["expires_at"],
                "expires_in": RESET_TTL_SECONDS,
                "delivered": True,
                "email_channel_configured": True,
                "delivery": {"id": queued["id"], "status": queued.get("status")},
            }
        )
    channel = _email_channel(main.ADMIN_DB)
    delivered = False
    delivery_error = None
    if channel is not None:
        delivery_error = await _to_thread_deliver(main, channel, account.get("login_name") or "", link)
        delivered = delivery_error is None
        if delivery_error is not None:
            return JSONResponse(
                {
                    "error": "reset_email_failed",
                    "detail": f"重置链接邮件发送失败：{delivery_error}",
                    "link": link,
                    "expires_at": issued["expires_at"],
                    "delivered": False,
                },
                status_code=502,
            )
    return JSONResponse(
        {
            "ok": True,
            "link": link,
            "expires_at": issued["expires_at"],
            "expires_in": RESET_TTL_SECONDS,
            "delivered": delivered,
            "email_channel_configured": channel is not None,
        }
    )
