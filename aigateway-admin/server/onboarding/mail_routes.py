"""平台入驻系统邮件配置、模板、预览、测试发送与投递管理接口。

- 所有写操作要求会话 + 一次性 `x-reauth-token`（scope=`onboarding`，context=`{action}:{target}`）。
- 响应永不返回密码、密文或渲染后的正文/令牌；错误只给稳定错误码。
- 路由挂载与动作权限分类由后续接入工作包完成，本模块只提供 APIRouter。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from server.auth.store import AuthError
from server.onboarding import crypto, mail, templates
from server.onboarding.store import MAIL_STATUSES, TEMPLATE_KEYS

router = APIRouter()

REAUTH_SCOPE = "onboarding"
ACTION_MAIL_SETTINGS = "mail.settings"
ACTION_MAIL_TEST = "mail.test"
ACTION_MAIL_TEMPLATE = "mail.template"
ACTION_MAIL_DELIVERY = "mail.delivery"
SETTINGS_TARGET = "1"

_SETTING_FIELDS = (
    "enabled", "host", "port", "security", "username",
    "from_address", "from_name", "reply_to", "public_base_url",
    "site_name", "support_email",
)
_DELIVERY_PUBLIC_FIELDS = (
    "id", "mail_type", "template_key", "template_version", "recipient_email",
    "related_kind", "related_id", "status", "attempts", "next_attempt_at",
    "last_error", "created_at", "updated_at", "sent_at",
)


def _main():
    from server import main

    return main


def _error(code: str, status: int, message: str | None = None, **extra: Any) -> JSONResponse:
    body: dict[str, Any] = {"error": code}
    if message:
        body["message"] = message
    body.update(extra)
    return JSONResponse(body, status_code=status)


def _get_store() -> Any | None:
    main = _main()
    try:
        raw = main._get_auth_store()
    except Exception:  # noqa: BLE001
        raw = None
    return mail.onboarding_store_for(raw, getattr(main, "ADMIN_DB", None))


def _session_context(request: Request) -> tuple[dict[str, Any] | None, dict[str, Any] | None, JSONResponse | None]:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return None, None, main._unauthorized()
    store = _get_store()
    if store is None:
        return None, None, main._admin_db_unavailable()
    return ctx, store, None


def _consume_reauth(
    store: Any, ctx: dict[str, Any], request: Request, action: str, target: str | None = "",
) -> JSONResponse | None:
    main = _main()
    proof = request.headers.get("x-reauth-token") or ""
    if not proof:
        return _error("reauth_required", 403, "敏感操作需要输入当前密码再次验证。")
    context = f"{action}:{target or ''}"
    try:
        ok, reason = store.consume_reauth_token(
            proof,
            main._actor_id(ctx),
            str(ctx.get("session_id") or ""),
            REAUTH_SCOPE,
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
    return _error(code, 403, message)


def _audit(
    store: Any, ctx: dict[str, Any], request: Request, event: str,
    *, method: str, result: str = "success", detail: dict[str, Any] | None = None,
) -> None:
    main = _main()
    try:
        store.record_auth_event(
            event,
            actor_id=main._actor_id(ctx),
            login_name=ctx.get("login_name"),
            source_ip=main._client_ip(request),
            user_agent=request.headers.get("user-agent"),
            method=method,
            result=result,
            detail=detail,
        )
    except Exception:  # noqa: BLE001 - 审计失败不影响主流程
        pass


def _public_settings(store: Any) -> dict[str, Any]:
    data = dict(store.get_mail_settings())
    data.pop("password_ciphertext", None)
    data["secret_key_available"] = crypto.secret_key_available()
    return data


def _public_delivery(record: dict[str, Any]) -> dict[str, Any]:
    return {key: record.get(key) for key in _DELIVERY_PUBLIC_FIELDS}


def _map_mail_service_error(exc: mail.MailServiceError) -> JSONResponse:
    if exc.code == "invalid_recipient":
        return _error("invalid_recipient", 422, exc.message)
    if exc.code in ("mail_not_configured", "mail_secret_key_unavailable", "mail_secret_unavailable"):
        return _error(exc.code, 409, exc.message)
    if exc.code == "mail_template_invalid":
        return _error("invalid_mail_template", 422, exc.message)
    return _error(exc.code, 422, exc.message)


def _template_payload(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "template_key": record.get("template_key"),
        "version": record.get("version"),
        "subject": record.get("subject"),
        "html_body": record.get("html_body"),
        "text_body": record.get("text_body"),
        "updated_by": record.get("updated_by"),
        "updated_at": record.get("updated_at"),
    }


def _build_preview_context(template_key: str, sample: Any) -> dict[str, Any]:
    context: dict[str, Any] = templates.sample_context()
    if sample is None:
        return context
    if not isinstance(sample, dict):
        raise templates.TemplateError("invalid_mail_template", "sample", "预览样例必须是对象。")
    allowed = set(templates.ALLOWED_VARIABLES) | {"token", "invitation_token"}
    for key in allowed:
        if key not in sample:
            continue
        value = sample[key]
        if value is None:
            continue
        if not isinstance(value, str):
            raise templates.TemplateError("invalid_mail_template", "sample", f"样例变量必须是字符串：{key}")
        if key == "invitation_link":
            continue
        context[key] = value
    if "invitation_token" in sample and "token" not in sample:
        context["token"] = sample["invitation_token"]
    return context


def _require_template(store: Any, template_key: str) -> JSONResponse | None:
    if template_key not in TEMPLATE_KEYS:
        return _error("invalid_template_key", 404, "模板键无效。")
    return None


@router.get("/api/onboarding/mail")
async def get_mail_settings(request: Request) -> JSONResponse:
    ctx, store, failure = _session_context(request)
    if failure is not None:
        return failure
    return JSONResponse(_public_settings(store))


@router.put("/api/onboarding/mail")
async def put_mail_settings(request: Request) -> JSONResponse:
    ctx, store, failure = _session_context(request)
    if failure is not None:
        return failure
    denied = _consume_reauth(store, ctx, request, ACTION_MAIL_SETTINGS, SETTINGS_TARGET)
    if denied is not None:
        return denied
    main = _main()
    body = await main._json_body(request)
    existing = store.get_mail_settings_internal()

    clear_password = bool(body.get("clear_password"))
    raw_password = body.get("password")
    password_provided = raw_password not in (None, "")
    problems: dict[str, str] = {}
    if password_provided and not isinstance(raw_password, str):
        problems["password"] = "授权码必须是字符串。"
    if clear_password and password_provided:
        problems["password"] = "不能同时清除并设置授权码。"
    has_password = bool(password_provided and not clear_password) or (
        not clear_password and bool(existing.get("password_ciphertext"))
    )
    problems.update(mail.validate_mail_settings(body, existing, has_password=has_password))
    if problems:
        return _error("invalid_mail_settings", 422, "邮件配置无效。", fields=problems)

    if body.get("enabled") in (True, 1) and not crypto.secret_key_available():
        return _error("mail_secret_key_unavailable", 409, "系统邮件密钥未配置，无法启用。")

    new_ciphertext: str | None = None
    if password_provided and isinstance(raw_password, str):
        try:
            new_ciphertext = crypto.encrypt_secret(raw_password)
        except crypto.MailSecretError as exc:
            return _error(exc.code, 409, exc.message)

    payload: dict[str, Any] = {field: body[field] for field in _SETTING_FIELDS if field in body}
    if new_ciphertext is not None:
        payload["password_ciphertext"] = new_ciphertext
    try:
        store.save_mail_settings(
            payload, actor=main._actor_id(ctx), clear_password=clear_password,
        )
    except AuthError as exc:
        if exc.code == "mail_secret_plaintext_rejected":
            return _error("invalid_mail_settings", 422, exc.message, fields={"password": exc.message})
        return _error("invalid_mail_settings", 422, exc.message, fields={"settings": exc.message})
    except Exception:  # noqa: BLE001
        return main._admin_db_unavailable()
    _audit(
        store, ctx, request, "mail_settings_updated", method="onboarding.mail.settings",
        detail={
            "enabled": bool(body.get("enabled")) if "enabled" in body else bool(existing.get("enabled")),
            "password_updated": new_ciphertext is not None,
            "password_cleared": clear_password,
        },
    )
    return JSONResponse(_public_settings(store))


@router.post("/api/onboarding/mail/test")
async def post_mail_test(request: Request) -> JSONResponse:
    ctx, store, failure = _session_context(request)
    if failure is not None:
        return failure
    denied = _consume_reauth(store, ctx, request, ACTION_MAIL_TEST, SETTINGS_TARGET)
    if denied is not None:
        return denied
    main = _main()
    body = await main._json_body(request)
    to = body.get("to")
    try:
        delivery = mail.enqueue_system_mail(store, "test", to if isinstance(to, str) else "", context={})
    except mail.MailServiceError as exc:
        return _map_mail_service_error(exc)
    except AuthError:
        return _error("invalid_recipient", 422, "收件人邮箱格式无效。")
    _audit(
        store, ctx, request, "mail_test_enqueued", method="onboarding.mail.test",
        detail={"delivery_id": delivery["id"], "status": delivery["status"]},
    )
    return JSONResponse({"delivery": {"id": delivery["id"], "status": delivery["status"]}}, status_code=202)


@router.get("/api/onboarding/mail/templates")
async def list_mail_templates(request: Request) -> JSONResponse:
    ctx, store, failure = _session_context(request)
    if failure is not None:
        return failure
    try:
        templates.init_default_templates(store, actor="system")
        rows = store.list_mail_templates()
    except Exception:  # noqa: BLE001
        return _main()._admin_db_unavailable()
    items = []
    for row in rows:
        key = row.get("template_key")
        item = dict(row)
        try:
            item["default"] = templates.get_default_template(key)
        except templates.TemplateError:
            item["default"] = None
        items.append(item)
    return JSONResponse(
        {
            "templates": items,
            "allowed_variables": list(templates.ALLOWED_VARIABLES),
            "limits": {
                "subject": templates.SUBJECT_MAX_LENGTH,
                "html_body": templates.BODY_MAX_LENGTH,
                "text_body": templates.BODY_MAX_LENGTH,
            },
        }
    )


@router.put("/api/onboarding/mail/templates/{template_key}")
async def put_mail_template(template_key: str, request: Request) -> JSONResponse:
    ctx, store, failure = _session_context(request)
    if failure is not None:
        return failure
    denied = _consume_reauth(store, ctx, request, ACTION_MAIL_TEMPLATE, template_key)
    if denied is not None:
        return denied
    invalid = _require_template(store, template_key)
    if invalid is not None:
        return invalid
    main = _main()
    body = await main._json_body(request)
    subject = body.get("subject")
    html_body = body.get("html_body")
    text_body = body.get("text_body")
    try:
        templates.validate_template(template_key, subject, html_body, text_body)
    except templates.TemplateError as exc:
        return _error(
            "invalid_mail_template", 422, exc.message,
            field=exc.field or "subject",
        )
    try:
        saved = templates.save_template(
            store, template_key, subject, html_body, text_body, actor=main._actor_id(ctx),
        )
    except templates.TemplateError as exc:
        return _error("invalid_mail_template", 422, exc.message, field=exc.field or "subject")
    except AuthError as exc:
        return _error("invalid_mail_template", 422, exc.message, field="subject")
    _audit(
        store, ctx, request, "mail_template_saved", method="onboarding.mail.template",
        detail={"template_key": template_key, "version": saved.get("version")},
    )
    return JSONResponse(_template_payload(saved))


@router.post("/api/onboarding/mail/templates/{template_key}/preview")
async def preview_mail_template(template_key: str, request: Request) -> JSONResponse:
    ctx, store, failure = _session_context(request)
    if failure is not None:
        return failure
    invalid = _require_template(store, template_key)
    if invalid is not None:
        return invalid
    main = _main()
    body = await main._json_body(request)
    subject = body.get("subject")
    html_body = body.get("html_body")
    text_body = body.get("text_body")
    try:
        templates.validate_template(template_key, subject, html_body, text_body)
        context = _build_preview_context(template_key, body.get("sample"))
        settings = store.get_mail_settings_internal()
        rendered = templates.render_template(
            {"subject": subject, "html_body": html_body, "text_body": text_body},
            context,
            settings.get("public_base_url"),
        )
    except templates.TemplateError as exc:
        if exc.code == "public_base_url_invalid":
            return _error("public_base_url_invalid", 422, exc.message, field="public_base_url")
        return _error("invalid_mail_template", 422, exc.message, field=exc.field or "subject")
    return JSONResponse({"subject": rendered["subject"], "html": rendered["html"], "text": rendered["text"]})


@router.post("/api/onboarding/mail/templates/{template_key}/reset")
async def reset_mail_template(template_key: str, request: Request) -> JSONResponse:
    ctx, store, failure = _session_context(request)
    if failure is not None:
        return failure
    denied = _consume_reauth(store, ctx, request, ACTION_MAIL_TEMPLATE, template_key)
    if denied is not None:
        return denied
    invalid = _require_template(store, template_key)
    if invalid is not None:
        return invalid
    main = _main()
    try:
        saved = templates.reset_template(store, template_key, actor=main._actor_id(ctx))
    except templates.TemplateError as exc:
        return _error("invalid_mail_template", 422, exc.message, field=exc.field or "subject")
    except AuthError as exc:
        return _error("invalid_mail_template", 422, exc.message, field="subject")
    _audit(
        store, ctx, request, "mail_template_reset", method="onboarding.mail.template.reset",
        detail={"template_key": template_key, "version": saved.get("version")},
    )
    return JSONResponse(_template_payload(saved))


@router.post("/api/onboarding/mail/templates/{template_key}/test")
async def test_mail_template(template_key: str, request: Request) -> JSONResponse:
    ctx, store, failure = _session_context(request)
    if failure is not None:
        return failure
    denied = _consume_reauth(store, ctx, request, ACTION_MAIL_TEMPLATE, template_key)
    if denied is not None:
        return denied
    invalid = _require_template(store, template_key)
    if invalid is not None:
        return invalid
    main = _main()
    body = await main._json_body(request)
    to = body.get("to")
    try:
        templates.init_default_templates(store, actor="system")
        current = store.get_mail_template(template_key)
        if current is None:
            return _error("invalid_template_key", 404, "模板键无效。")
        context = _build_preview_context(template_key, body.get("sample"))
        delivery = mail.enqueue_system_mail(
            store, "test", to if isinstance(to, str) else "", template_key=template_key,
            context=context, template_version=int(current["version"]),
        )
    except templates.TemplateError as exc:
        return _error("invalid_mail_template", 422, exc.message, field=exc.field or "subject")
    except mail.MailServiceError as exc:
        return _map_mail_service_error(exc)
    except AuthError:
        return _error("invalid_recipient", 422, "收件人邮箱格式无效。")
    _audit(
        store, ctx, request, "mail_template_test_enqueued", method="onboarding.mail.template.test",
        detail={
            "template_key": template_key,
            "template_version": current.get("version"),
            "delivery_id": delivery["id"],
            "status": delivery["status"],
        },
    )
    return JSONResponse({"delivery": {"id": delivery["id"], "status": delivery["status"]}}, status_code=202)


@router.get("/api/onboarding/deliveries")
async def list_deliveries(request: Request) -> JSONResponse:
    ctx, store, failure = _session_context(request)
    if failure is not None:
        return failure
    params = request.query_params
    status = params.get("status") or None
    if status is not None and status not in MAIL_STATUSES:
        return _error("invalid_delivery_status", 422, "投递状态无效。")
    related_kind = params.get("related_kind") or None
    related_id = params.get("related_id") or None
    try:
        limit = int(params.get("limit", "100"))
        offset = int(params.get("offset", "0"))
    except (TypeError, ValueError):
        return _error("invalid_parameters", 422, "分页参数无效。")
    if limit < 1:
        return _error("invalid_parameters", 422, "分页参数无效。")
    limit = min(limit, 500)
    if offset < 0:
        return _error("invalid_parameters", 422, "分页参数无效。")
    try:
        rows = store.list_mail_deliveries(
            status=status,
            related_kind=related_kind,
            related_id=related_id,
            limit=min(limit + offset, 500),
        )
    except AuthError as exc:
        return _error(exc.code, 422, exc.message)
    page = rows[offset : offset + limit]
    return JSONResponse({"deliveries": [_public_delivery(row) for row in page]})


@router.post("/api/onboarding/deliveries/{delivery_id}/retry")
async def retry_delivery(delivery_id: str, request: Request) -> JSONResponse:
    ctx, store, failure = _session_context(request)
    if failure is not None:
        return failure
    denied = _consume_reauth(store, ctx, request, ACTION_MAIL_DELIVERY, delivery_id)
    if denied is not None:
        return denied
    try:
        record = store.get_mail_delivery(delivery_id)
    except Exception:  # noqa: BLE001
        return _main()._admin_db_unavailable()
    if record is None:
        return _error("delivery_not_found", 404, "投递记录不存在。")
    if record.get("status") != "failed":
        return _error("delivery_not_failed", 409, "只有失败的投递可以重试。")
    try:
        requeued = store.requeue_failed_mail_delivery(delivery_id)
    except Exception:  # noqa: BLE001
        return _main()._admin_db_unavailable()
    if not requeued:
        return _error("delivery_not_failed", 409, "只有失败的投递可以重试。")
    updated = store.get_mail_delivery(delivery_id) or record
    _audit(
        store, ctx, request, "mail_delivery_retried", method="onboarding.mail.delivery.retry",
        detail={"delivery_id": delivery_id, "status": updated.get("status")},
    )
    return JSONResponse({"delivery": _public_delivery(updated), "requeued": True})
