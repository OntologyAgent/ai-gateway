"""结算单与导出路由（V1.1 阶段 4，M5.6 / M5.7）。

全部状态经 server.main 动态解析，保持测试对 main.* 的 patch 生效。
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from server import settlement

router = APIRouter()

_REAUTH_ERRORS = {
    "invalid": ("reauth_invalid", "二次验证无效，请重新输入当前密码。"),
    "expired": ("reauth_expired", "二次验证已过期，请重新输入当前密码。"),
    "consumed": ("reauth_consumed", "这次二次验证已经用过，请重新输入当前密码。"),
    "scope_mismatch": ("reauth_scope_mismatch", "二次验证与这次导出请求不匹配，请重新验证。"),
}


def _main():
    from server import main

    return main


def _scope_orgs(scope: dict) -> list[str] | None:
    if scope.get("unrestricted"):
        return None
    org_ids = list(scope.get("org_ids") or [])
    if not org_ids and scope.get("org_id"):
        org_ids = [str(scope["org_id"])]
    if scope.get("invalid") or not org_ids:
        return []
    return org_ids


@router.get("/api/costs/statements")
async def costs_statements(
    request: Request,
    period: str | None = None,
    org_id: str | None = None,
    limit: int | None = None,
) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if period is not None and not settlement.subscription_cost.valid_period(period):
        return JSONResponse({"error": "invalid_period", "detail": "period 必须是 YYYY-MM"}, status_code=422)
    if limit is not None and (limit < 1 or limit > settlement.MAX_LIMIT):
        return JSONResponse({"error": "invalid_limit", "detail": "limit 必须在 1 到 200 之间"}, status_code=422)
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    allowed = _scope_orgs(scope)
    if not scope.get("unrestricted"):
        if scope.get("projects") is not None:
            return JSONResponse(
                {"error": "scope_forbidden", "detail": "组织结算单需要组织级数据范围。"}, status_code=403
            )
        if allowed is not None and org_id and org_id not in allowed:
            return JSONResponse(
                {"error": "scope_forbidden", "detail": "结算单超出当前账号的数据范围。"}, status_code=403
            )
    try:
        result = settlement.list_statements(
            main.ADMIN_DB, main.REGISTRY_DB, period, org_id,
            limit=limit or settlement.DEFAULT_LIMIT, allowed_orgs=allowed,
        )
    except ValueError:
        return JSONResponse({"error": "invalid_period", "detail": "period 必须是 YYYY-MM"}, status_code=422)
    except settlement.PricingNotReady as exc:
        return JSONResponse({"error": "settlement_tables_not_ready", "detail": str(exc)}, status_code=503)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "settlement_unavailable", "detail": "结算单读取失败：" + type(exc).__name__}, status_code=503
        )
    return JSONResponse(result)


@router.get("/api/costs/statements/{statement_id}")
async def costs_statement_detail(request: Request, statement_id: str) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    try:
        statement = settlement.get_statement(main.ADMIN_DB, statement_id)
    except settlement.PricingNotReady as exc:
        return JSONResponse({"error": "settlement_tables_not_ready", "detail": str(exc)}, status_code=503)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "settlement_unavailable", "detail": "结算单读取失败：" + type(exc).__name__}, status_code=503
        )
    if statement is None:
        return JSONResponse({"error": "statement_not_found", "detail": "找不到指定的结算单。"}, status_code=404)
    if not scope.get("unrestricted"):
        allowed = _scope_orgs(scope) or []
        if scope.get("projects") is not None or statement.get("org_id") not in allowed:
            return JSONResponse(
                {"error": "scope_forbidden", "detail": "结算单超出当前账号的数据范围。"}, status_code=403
            )
    return JSONResponse(statement)


@router.post("/api/exports")
async def create_export(request: Request) -> Response:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "invalid_json"}, status_code=422)
    try:
        normalized = settlement.normalize_export_request(body)
    except ValueError as exc:
        return JSONResponse({"error": "invalid_export_request", "detail": str(exc)}, status_code=422)
    proof = request.headers.get("x-reauth-token") or ""
    if not proof:
        return JSONResponse(
            {"error": "reauth_required", "message": "导出前需要输入当前密码再次验证。"},
            status_code=403,
        )
    store = main._get_auth_store()
    if store is None:
        return main._admin_db_unavailable()
    context = settlement.export_context(normalized)
    try:
        ok, reason = store.consume_reauth_token(
            proof, main._actor_id(ctx), str(ctx.get("session_id") or ""),
            settlement.EXPORT_REAUTH_SCOPE, context,
        )
    except Exception:  # noqa: BLE001
        return main._admin_db_unavailable()
    if not ok:
        code, message = _REAUTH_ERRORS.get(reason or "", ("reauth_invalid", "二次验证无效，请重新输入当前密码。"))
        return JSONResponse({"error": code, "message": message}, status_code=403)
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    try:
        result = settlement.export_file(
            main.ADMIN_DB, main.USAGE_DB, main.REGISTRY_DB, normalized,
            actor=str(ctx.get("login_name") or main._actor_id(ctx) or "admin"),
            source_ip=main._client_ip(request),
            scope=scope,
        )
    except settlement.SettlementError as exc:
        return JSONResponse({"error": exc.code, "detail": exc.detail}, status_code=exc.status)
    except settlement.PricingNotReady as exc:
        return JSONResponse({"error": "settlement_tables_not_ready", "detail": str(exc)}, status_code=503)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "export_failed", "detail": "导出失败：" + type(exc).__name__}, status_code=503
        )
    headers = {
        "Content-Disposition": 'attachment; filename="' + result["filename"] + '"',
        "X-Export-Id": result["id"],
        "X-Export-Sha256": result["sha256"],
        "X-Export-Signature": result["signature"],
        "X-Export-Rows": str(result["rows"]),
        "X-Export-Truncated": "1" if result["truncated"] else "0",
        "X-Content-Type-Options": "nosniff",
    }
    return Response(content=result["content"], media_type=result["content_type"], headers=headers)


@router.get("/api/exports/runs")
async def export_runs(request: Request, limit: int | None = None) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if limit is not None and (limit < 1 or limit > settlement.MAX_LIMIT):
        return JSONResponse({"error": "invalid_limit", "detail": "limit 必须在 1 到 200 之间"}, status_code=422)
    scope = main.bindings_module.scope_for_ctx(main, ctx)
    allowed = _scope_orgs(scope)
    try:
        result = settlement.list_export_runs(
            main.ADMIN_DB, limit=limit or settlement.DEFAULT_LIMIT, allowed_orgs=allowed
        )
    except settlement.PricingNotReady as exc:
        return JSONResponse({"error": "settlement_tables_not_ready", "detail": str(exc)}, status_code=503)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "export_runs_unavailable", "detail": "导出记录读取失败：" + type(exc).__name__}, status_code=503
        )
    return JSONResponse(result)
