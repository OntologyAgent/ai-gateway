"""网关代理与运维读路由（从 main.py 迁出的 9 条 APIRouter 路由）。

配置与助手（GATEWAY_BASE_URL / GATEWAY_ADMIN_TOKEN / _forward / _gateway_* /
_record_reload / _reload_outcome / _MODEL_NAME / _get_auth_store / session TTL 助手）经 server.main 动态解析。
"""

from __future__ import annotations

import json
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from server.system import write_confirm as confirm_layer

router = APIRouter()


def _main():
    from server import main

    return main


@router.get("/api/health")
async def health() -> dict:
    main = _main()
    return {
        "ok": True,
        "gateway": main.GATEWAY_BASE_URL,
        "gateway_token_configured": bool(main.GATEWAY_ADMIN_TOKEN),
        "admin_db_ready": main._get_auth_store() is not None,
        "session_idle_ttl_seconds": main.session_idle_ttl_seconds(),
        "session_max_ttl_seconds": main.session_max_ttl_seconds(),
        "max_sessions_per_account": main.max_sessions_per_account(),
    }


@router.get("/api/gateway/status")
async def gateway_status(request: Request) -> JSONResponse:
    main = _main()
    return await main._forward(request, "/admin/snapshot", "GET")


@router.get("/api/gateway/version")
async def gateway_version(request: Request) -> JSONResponse:
    """M0.1：网关版本、构建提交号、启动时刻、运行时长。不依赖登记库，单上游模式也能答。"""
    main = _main()
    return await main._forward(request, "/admin/version", "GET")


@router.get("/api/gateway/schema")
async def gateway_schema(request: Request) -> JSONResponse:
    """M0.4：登记库与密钥库各自的结构是否齐、缺什么，以及现在能不能写。"""
    main = _main()
    return await main._forward(request, "/admin/schema", "GET")


@router.get("/api/gateway/config")
async def gateway_config(request: Request) -> JSONResponse:
    """M0.5：网关读取的环境变量清单，每项只有「是否已配置」。网关侧永不返回值，这里原样转发。"""
    main = _main()
    return await main._forward(request, "/admin/config", "GET")


@router.get("/api/presets")
async def presets(request: Request) -> JSONResponse:
    """M2.1：接入方模板目录。只读、随网关二进制版本走；网关这版还没有就原样回 404。"""
    main = _main()
    return await main._forward(request, "/admin/presets", "GET")


@router.get("/api/gateway/circuits")
async def gateway_circuits(request: Request) -> JSONResponse:
    """M1.4 / 7.4：熔断器只读快照（真实状态、打开与冷却时间、最近失败时刻）。原样转发网关 /admin/circuits。"""
    main = _main()
    return await main._forward(request, "/admin/circuits", "GET")


@router.get("/api/gateway/routes")
async def gateway_routes(request: Request, model: str | None = None) -> JSONResponse:
    """M3.1：网关**已加载**的选路表。给 model 只回一个组；参数先卡死字符集再拼进转发地址。"""
    main = _main()
    path = "/admin/routes"
    if model is not None:
        if not main._MODEL_NAME.fullmatch(model):
            return JSONResponse({"error": "invalid_model"}, status_code=422)
        path += "?model=" + quote(model, safe="")
    return await main._forward(request, path, "GET")


@router.post("/api/gateway/reload")
async def gateway_reload(request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    from server.chat.form_gate import form_validation_error

    invalid = form_validation_error("reload", {})
    if invalid is not None:
        return invalid
    raw = await request.body()
    params: dict = {}
    if raw and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                params = parsed
        except ValueError:
            params = {}
    confirm_entry, denied = confirm_layer.confirm_gate(request, "reload", "gateway", params)
    if denied is not None:
        return denied
    # #188：可选请求体（如 confirm_empty_endpoints）原样转给网关，状态与响应体原样回传。
    response = await main._forward(request, "/admin/reload", "POST", body=raw)
    # 会话没通过时 _forward 已经回了 401，那不是一次重载，不记
    if response.status_code != 401:
        ip = request.client.host if request.client else "unknown"
        actor = (main._actor_id(ctx) if ctx else "") or "admin"
        outcome = main._reload_outcome(response)
        await main._record_reload(ip, outcome, None, actor=actor)
        if response.status_code < 400:
            confirm_layer.record_write_confirmed(
                request, confirm_entry, execution_ref="gateway",
                reload_ok=outcome.get("ok") is True,
            )
    return response
