"""表单字段规格与提交校验接口（#237：GET /api/forms/{kind}、POST /api/forms/validate）。

只读：不写库、不生成计划或变更、不调用网关、不触发重载；权限按 kind 现有写动作判。
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from server.chat.form_gate import form_validation_error, form_validation_payload

router = APIRouter()


def _main():
    from server import main

    return main


def _kind_actions(kind: str) -> list[str]:
    from server.auth.permissions import WRITE_KIND_ACTIONS, WRITE_KIND_EXTRA_ACTIONS

    if kind not in WRITE_KIND_ACTIONS:
        return []
    actions = [WRITE_KIND_ACTIONS[kind]]
    for action in WRITE_KIND_EXTRA_ACTIONS.get(kind, ()):
        if action not in actions:
            actions.append(action)
    return actions


def _kind_permission(main, ctx: dict, kind: str) -> JSONResponse | None:
    from server.auth.permissions import evaluate
    from server.system.change_flow import BOUND_SCOPE_ROLES

    role = main._role_of(ctx.get("account_id"))
    bound = False
    if role in BOUND_SCOPE_ROLES:
        try:
            from server.auth import bindings

            bound = bindings.bound_ok(main, ctx.get("account_id"))
        except Exception:
            bound = False
    for action in _kind_actions(kind):
        decision = evaluate(role, action, bound=bound)
        if not decision.allowed:
            return main._forbidden(action, reason=decision.reason)
    return None


@router.get("/api/forms/{kind}")
async def get_form_spec(kind: str, request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    from server.chat import write as chat_write

    if kind not in chat_write.WRITE_KINDS:
        return JSONResponse(
            {"error": "unknown_form_kind", "detail": "没有这种写操作：" + kind},
            status_code=422,
        )
    denied = _kind_permission(main, ctx, kind)
    if denied is not None:
        return denied
    spec = chat_write.form_spec(kind, {})
    return JSONResponse({"kind": kind, **spec})


@router.post("/api/forms/validate")
async def validate_form(request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "invalid_json"}, status_code=422)
    if not isinstance(body, dict):
        return JSONResponse(
            form_validation_payload([{"field": "body", "label": "请求体", "message": "请求体必须是 JSON 对象"}]),
            status_code=422,
        )
    kind = body.get("kind")
    if not isinstance(kind, str) or not kind.strip():
        return JSONResponse(
            form_validation_payload([{"field": "kind", "label": "写操作类型", "message": "缺少写操作类型"}]),
            status_code=422,
        )
    kind = kind.strip()
    from server.chat import write as chat_write

    if kind not in chat_write.WRITE_KINDS:
        return JSONResponse(
            form_validation_payload([{"field": "kind", "label": "写操作类型", "message": "没有这种写操作：" + kind}]),
            status_code=422,
        )
    denied = _kind_permission(main, ctx, kind)
    if denied is not None:
        return denied
    values = body.get("values")
    problem = form_validation_error(kind, values if isinstance(values, dict) else {})
    if problem is not None:
        return problem
    return JSONResponse({"ok": True})
