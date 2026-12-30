"""入驻路由聚合、策略配置与开通任务重试接口。

- 聚合系统邮件、公开注册与组织/团队邀请路由，供 `server.main` 单次挂载。
- 策略读取要求 `onboarding.read`，策略写与任务重试要求 `onboarding.write`（由 main 中间件默认拒绝校验，
  处理函数再做纵深校验）；策略写操作额外要求 `purpose="onboarding"` 的一次性二次验证令牌。
- 响应与审计不包含密码、令牌、SMTP 授权码或密文。
- V1.6 外部身份绑定事件名称在此预留（不实现路由）：`account_identity_bound` /
  `account_identity_unbound`。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from server.auth.routes import consume_onboarding_reauth
from server.auth.store import AuthError
from server.onboarding import invitation_routes, invitations, mail, mail_routes, policy as policy_mod
from server.onboarding import provisioning, registration_routes

router = APIRouter()
router.include_router(mail_routes.router)
router.include_router(registration_routes.router)
router.include_router(invitation_routes.router)

REAUTH_ACTION_POLICY = "onboarding.policy"
POLICY_TARGET = "1"
FUTURE_BINDING_EVENTS = ("account_identity_bound", "account_identity_unbound")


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


def _session_context(request: Request):
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return None, None, main._unauthorized()
    store = _get_store(main)
    if store is None:
        return None, None, main._admin_db_unavailable()
    return ctx, store, None


def _require_action(main: Any, ctx: dict[str, Any], action: str) -> JSONResponse | None:
    """纵深防御：即使路由脱离 main 中间件挂载，也要求对应动作。"""
    try:
        role = main._role_of(ctx.get("account_id"))
        decision = main.evaluate(role, action)
    except Exception:  # noqa: BLE001
        return main._forbidden(action, reason="forbidden")
    if not decision.allowed:
        return main._forbidden(action, reason=decision.reason)
    return None


def _error(code: str, status: int, message: str | None = None, **extra: Any) -> JSONResponse:
    body: dict[str, Any] = {"error": code}
    if message:
        body["message"] = message
    body.update(extra)
    return JSONResponse(body, status_code=status)


def _error_from_exception(main: Any, exc: Exception) -> JSONResponse:
    if isinstance(exc, invitations.InvitationError):
        status = exc.status if isinstance(exc.status, int) else 400
        body: dict[str, Any] = {"error": exc.code}
        if exc.message:
            body["message"] = exc.message
        if isinstance(exc.fields, Mapping) and exc.fields:
            body["fields"] = dict(exc.fields)
        if isinstance(exc.extra, Mapping):
            body.update(exc.extra)
        return JSONResponse(body, status_code=status)
    return main._admin_db_unavailable()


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


def _policy_payload(main: Any, policy: Mapping[str, Any]) -> dict[str, Any]:
    errors = policy_mod.validate_policy_for_enable(policy, main=main)
    warnings = policy_mod.public_domain_warnings(policy)
    return {
        **dict(policy),
        "validation": {"valid": not errors, "fields": errors},
        "public_domain_warnings": warnings,
    }


def _policy_fields_errors(exc: AuthError) -> JSONResponse:
    return _error("invalid_onboarding_policy", 422, exc.message or "入驻策略无效。", fields={"policy": exc.message or "入驻策略无效。"})


@router.get("/api/onboarding/policy")
async def get_onboarding_policy(request: Request) -> JSONResponse:
    ctx, store, failure = _session_context(request)
    if failure is not None:
        return failure
    main = _main()
    denied = _require_action(main, ctx, "onboarding.read")
    if denied is not None:
        return denied
    try:
        policy = store.get_onboarding_policy()
    except AuthError as exc:
        if exc.code == "invalid_onboarding_policy":
            return _policy_fields_errors(exc)
        return main._admin_db_unavailable()
    except Exception:  # noqa: BLE001
        return main._admin_db_unavailable()
    return JSONResponse(_policy_payload(main, policy))


@router.put("/api/onboarding/policy")
async def put_onboarding_policy(request: Request) -> JSONResponse:
    ctx, store, failure = _session_context(request)
    if failure is not None:
        return failure
    main = _main()
    denied = _require_action(main, ctx, "onboarding.write")
    if denied is not None:
        return denied
    denied = consume_onboarding_reauth(store, ctx, request, REAUTH_ACTION_POLICY, POLICY_TARGET)
    if denied is not None:
        return denied
    body = await main._json_body(request)
    data, errors = policy_mod.extract_policy(body)
    if errors:
        return _error("invalid_onboarding_policy", 422, "入驻策略无效。", fields=errors)
    try:
        current = store.get_onboarding_policy()
    except Exception:  # noqa: BLE001
        return main._admin_db_unavailable()
    prospective = {**current, **data}
    if prospective.get("self_registration_enabled"):
        errors = policy_mod.validate_policy_for_enable(prospective, main=main)
        if errors:
            return _error("invalid_onboarding_policy", 422, "入驻策略无效。", fields=errors)
    try:
        saved = store.save_onboarding_policy(data, actor=main._actor_id(ctx))
    except AuthError as exc:
        return _policy_fields_errors(exc)
    except Exception:  # noqa: BLE001
        return main._admin_db_unavailable()
    _audit(
        store, ctx, request, "onboarding_policy_updated", method="onboarding.policy",
        detail={
            "self_registration_enabled": bool(saved.get("self_registration_enabled")),
            "allowed_domain_count": len(saved.get("allowed_email_domains") or []),
            "default_model_count": len(saved.get("default_models") or []),
            "changed_fields": sorted(data),
        },
    )
    return JSONResponse(_policy_payload(main, saved))


def _raw_job_source_kind(store: Any, job_id: str) -> str | None:
    try:
        with store._ro() as conn:
            row = conn.execute(
                "SELECT source_kind FROM admin_onboarding_jobs WHERE id=?", (job_id,),
            ).fetchone()
    except Exception:  # noqa: BLE001
        return None
    return str(row["source_kind"]) if row is not None else None


@router.post("/api/onboarding/jobs/{job_id}/retry")
async def retry_onboarding_job(job_id: str, request: Request) -> JSONResponse:
    ctx, store, failure = _session_context(request)
    if failure is not None:
        return failure
    main = _main()
    denied = _require_action(main, ctx, "onboarding.write")
    if denied is not None:
        return denied
    try:
        job = store.get_onboarding_job(job_id)
    except AuthError as exc:
        if exc.code != "onboarding_job_payload_invalid":
            return main._admin_db_unavailable()
        source_kind = _raw_job_source_kind(store, job_id)
        if source_kind is None:
            return _error("onboarding_job_not_found", 404, "开通任务不存在。")
        job = {"id": job_id, "source_kind": source_kind}
    except Exception:  # noqa: BLE001
        return main._admin_db_unavailable()
    if job is None:
        return _error("onboarding_job_not_found", 404, "开通任务不存在。")
    source_kind = job.get("source_kind")
    if source_kind == "invitation":
        try:
            result = await invitations.retry_invitation_job(
                store,
                main,
                job_id=job_id,
                ctx=ctx,
                source_ip=main._client_ip(request),
                user_agent=request.headers.get("user-agent"),
            )
        except Exception as exc:  # noqa: BLE001
            return _error_from_exception(main, exc)
        return JSONResponse(result)
    try:
        result = await provisioning.retry_job(store, job_id, main=main)
    except Exception:  # noqa: BLE001
        return main._admin_db_unavailable()
    status = str(result.get("status") or "pending")
    provisioning_state = (
        "applied" if status == "applied" else "failed" if status == "failed" else "pending"
    )
    body: dict[str, Any] = {
        "job_id": result.get("job_id") or job_id,
        "source_kind": source_kind,
        "status": status,
        "provisioning": provisioning_state,
        "ok": bool(result.get("ok")),
        "error": result.get("error"),
        "retryable": bool(result.get("retryable")),
    }
    if "attempts" in result:
        body["attempts"] = result.get("attempts")
    if "available_at" in result:
        body["available_at"] = result.get("available_at")
    return JSONResponse(body)
