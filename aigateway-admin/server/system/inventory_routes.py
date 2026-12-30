"""库存 / 接入点 / 模型列表 / 接入方读路由（从 main.py 迁出的 4 条 APIRouter 路由；providers 在独立 router，保持原注册顺序）。

配置与助手（REGISTRY_DB / GATEWAY_ADMIN_TOKEN / GATEWAY_BASE_URL / _gateway_client /
_forward / _session / _unauthorized / _optional_columns / _select_columns /
_decode_json_lists / _ENDPOINT_DISPLAY_COLUMNS / _ENDPOINT_ID）经 server.main 动态解析。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter()


def _main():
    from server import main

    return main


def _no_store(response: JSONResponse) -> JSONResponse:
    response.headers["Cache-Control"] = "no-store"
    return response


def _error(code: str, status: int = 422, *, ok: bool = False) -> JSONResponse:
    payload = {"ok": ok, "error": code}
    return _no_store(JSONResponse(payload, status_code=status))


async def _json_object(request: Request) -> dict | None:
    raw = await request.body()
    if not raw or not raw.strip():
        return {}
    try:
        body = json.loads(raw)
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


@router.get("/api/endpoints")
async def endpoints(request: Request) -> JSONResponse:
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    if not main.REGISTRY_DB or not Path(main.REGISTRY_DB).exists():
        return JSONResponse({"error": "registry_not_configured"}, status_code=503)

    sql = """
        SELECT d.id, d.provider_id, p.name AS provider_name, p.credential_ref,
               d.model_name, d.native_format, d.upstream_model, d.base_url,
               d.model_kind, d.priority, d.enabled,
               d.model_version, d.context_window, d.max_output_tokens{display}{bridge}
        FROM endpoints d JOIN providers p ON p.id = d.provider_id
    """
    try:
        conn = sqlite3.connect(f"file:{main.REGISTRY_DB}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            display = main._optional_columns(conn, "endpoints", main._ENDPOINT_DISPLAY_COLUMNS)
            # #349：老库缺 mcp_bridge_enabled 列也返回该键，按关闭（false）处理。
            has_bridge = "mcp_bridge_enabled" in main._optional_columns(
                conn, "endpoints", ("mcp_bridge_enabled",)
            )
            bridge = ", d.mcp_bridge_enabled" if has_bridge else ", 0 AS mcp_bridge_enabled"
            rows = [
                dict(r)
                for r in conn.execute(
                    sql.format(display=main._select_columns("d", display), bridge=bridge)
                ).fetchall()
            ]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return JSONResponse({"error": "registry_unreadable", "detail": str(exc)}, status_code=503)

    for r in rows:
        r["enabled"] = bool(r["enabled"])
        r["mcp_bridge_enabled"] = bool(r["mcp_bridge_enabled"])
        main._decode_json_lists(r)
    return JSONResponse({"sampled_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "endpoints": rows})


@router.post("/api/endpoints/{endpoint_id}/probe")
async def probe_endpoint(request: Request, endpoint_id: str) -> JSONResponse:
    """M2.4 连通性测试：由网关侧发一个最小请求，只回答能不能到达。不写熔断状态，不落用量事件。

    请求体原样转给网关：可带 {"stream": true} 选流式（200 字自我介绍，回速度指标），不带是非流式（只回响应时间）。
    路径参数先卡死字符集再拼进转发地址——它会被拼进 URL，不能放任意字符串。
    """
    main = _main()
    if not main._ENDPOINT_ID.fullmatch(endpoint_id):
        return JSONResponse({"error": "invalid_endpoint_id"}, status_code=422)
    body = await request.body()
    # 流式探测最长 30 秒（200 字写完，思考模型更慢），转发超时要比它宽
    return await main._forward(request, f"/admin/endpoints/{endpoint_id}/probe", "POST", body=body or None, timeout=35.0)


@router.post("/api/providers/{provider_id}/model-sync")
async def provider_model_sync(request: Request, provider_id: str) -> JSONResponse:
    """M2.5：已有接入方检测上游模型差异（只读；应用仍走现有变更预览与确认）。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    from server.chat.form_gate import form_validation_error

    invalid = form_validation_error("model_sync", {"provider_id": provider_id})
    if invalid is not None:
        return invalid
    if not main._ENDPOINT_ID.fullmatch(provider_id):
        return JSONResponse({"ok": False, "error": "invalid_provider_id"}, status_code=422)
    from server.system import model_sync

    status, body = await asyncio.to_thread(
        model_sync.detect_for_provider,
        provider_id,
        registry_db=main.REGISTRY_DB,
        gateway_base_url=main.GATEWAY_BASE_URL,
        admin_token=main.GATEWAY_ADMIN_TOKEN,
    )
    return JSONResponse(body, status_code=status)


@router.post("/api/providers/{provider_id}/balance")
async def provider_balance_query(request: Request, provider_id: str) -> JSONResponse:
    """M2.6：查询单个接入方的上游余额 / 套餐额度（经网关出站，真实结果写快照）。"""
    main = _main()
    if main._session(request) is None:
        return _no_store(main._unauthorized())
    if not main._ENDPOINT_ID.fullmatch(provider_id):
        return _error("invalid_provider_id")
    body = await _json_object(request)
    if body is None or ("refresh" in body and not isinstance(body.get("refresh"), bool)):
        return _error("invalid_request")
    from server.system import provider_balance

    status, payload = await asyncio.to_thread(
        provider_balance.query_provider_balance,
        provider_id,
        refresh=bool(body.get("refresh", False)),
        registry_db=main.REGISTRY_DB,
        admin_db=main.ADMIN_DB,
        gateway_base_url=main.GATEWAY_BASE_URL,
        admin_token=main.GATEWAY_ADMIN_TOKEN,
    )
    return _no_store(JSONResponse(payload, status_code=status))


@router.post("/api/providers/balances/query")
async def provider_balances_query(request: Request) -> JSONResponse:
    """M2.6：批量查询余额；不支持的接入方不调用网关，整体始终 200。"""
    main = _main()
    if main._session(request) is None:
        return _no_store(main._unauthorized())
    body = await _json_object(request)
    if body is None or ("refresh" in body and not isinstance(body.get("refresh"), bool)):
        return _error("invalid_request")
    if "provider_ids" in body and body.get("provider_ids") is None:
        return _error("invalid_provider_ids")
    from server.system import provider_balance

    status, payload = await asyncio.to_thread(
        provider_balance.query_balances,
        body.get("provider_ids"),
        bool(body.get("refresh", False)),
        registry_db=main.REGISTRY_DB,
        admin_db=main.ADMIN_DB,
        gateway_base_url=main.GATEWAY_BASE_URL,
        admin_token=main.GATEWAY_ADMIN_TOKEN,
    )
    return _no_store(JSONResponse(payload, status_code=status))


@router.get("/api/providers/{provider_id}/balance/history")
async def provider_balance_history(request: Request, provider_id: str) -> JSONResponse:
    """M2.6：按范围查询接入方余额快照历史与趋势（只读管理库）。"""
    main = _main()
    if main._session(request) is None:
        return _no_store(main._unauthorized())
    if not main._ENDPOINT_ID.fullmatch(provider_id):
        return _error("invalid_provider_id")
    range_key = request.query_params.get("range") if "range" in request.query_params else None
    limit_raw = request.query_params.get("limit") if "limit" in request.query_params else None
    limit: int | None = None
    if limit_raw is not None:
        try:
            limit = int(limit_raw)
        except (TypeError, ValueError):
            return _error("invalid_history_query")
    from server.system import provider_balance

    status, payload = await asyncio.to_thread(
        provider_balance.history,
        provider_id,
        range_key,
        limit,
        registry_db=main.REGISTRY_DB,
        admin_db=main.ADMIN_DB,
    )
    return _no_store(JSONResponse(payload, status_code=status))


@router.get("/api/providers/balances/latest")
async def provider_balances_latest(request: Request) -> JSONResponse:
    """M2.6：最新快照摘要（只读管理库与模板目录，不调用余额接口、不写快照）。"""
    main = _main()
    if main._session(request) is None:
        return _no_store(main._unauthorized())
    provider_ids = (
        request.query_params.get("provider_ids")
        if "provider_ids" in request.query_params
        else None
    )
    from server.system import provider_balance

    status, payload = await asyncio.to_thread(
        provider_balance.latest_balances,
        provider_ids,
        registry_db=main.REGISTRY_DB,
        admin_db=main.ADMIN_DB,
        gateway_base_url=main.GATEWAY_BASE_URL,
        admin_token=main.GATEWAY_ADMIN_TOKEN,
    )
    return _no_store(JSONResponse(payload, status_code=status))


@router.post("/api/provider-models")
async def provider_models(request: Request) -> JSONResponse:
    """按模板里的 models_url 拉该接入方的全部模型列表（GET，OpenAI 兼容的 data[].id）。

    请求体 {"preset_id": "...", "api_key": "..."}；api_key 只用于这一次请求：不落库、不进日志、不回显。
    模板 models_auth = none 时不需要密钥（例如 OpenRouter）；否则缺密钥直接 422。
    只按 preset_id 去网关模板目录里找地址，浏览器不能指定任意 URL。
    """
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    if not main.GATEWAY_ADMIN_TOKEN:
        return JSONResponse({"error": "admin_token_not_configured"}, status_code=503)
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    preset_id = body.get("preset_id")
    api_key = body.get("api_key") if isinstance(body.get("api_key"), str) else ""
    if not isinstance(preset_id, str) or not preset_id:
        return JSONResponse({"error": "preset_required"}, status_code=400)
    try:
        async with main._gateway_client(10.0) as client:
            resp = await client.get(
                f"{main.GATEWAY_BASE_URL}/admin/presets",
                headers={"Authorization": f"Bearer {main.GATEWAY_ADMIN_TOKEN}", "Accept": "application/json"},
            )
        presets = resp.json().get("presets", [])
    except (httpx.HTTPError, ValueError):
        return JSONResponse({"error": "gateway_unreachable"}, status_code=502)
    preset = next(
        (item for item in presets if isinstance(item, dict) and item.get("preset_id") == preset_id), None
    )
    if preset is None:
        return JSONResponse({"error": "preset_not_found"}, status_code=404)
    models_url = preset.get("models_url")
    models_auth = preset.get("models_auth") or "bearer"
    if not isinstance(models_url, str) or not models_url:
        return JSONResponse({"error": "models_url_missing"}, status_code=422)
    headers = {"Accept": "application/json"}
    if models_auth != "none":
        if not api_key:
            return JSONResponse({"error": "api_key_required"}, status_code=422)
        if models_auth == "anthropic":
            headers["x-api-key"] = api_key
            headers["anthropic-version"] = "2023-06-01"
        else:
            headers["Authorization"] = f"Bearer {api_key}"
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            listed = await client.get(models_url, headers=headers)
    except httpx.HTTPError as exc:
        return JSONResponse({"error": "models_unreachable", "detail": type(exc).__name__}, status_code=502)
    if listed.status_code != 200:
        return JSONResponse({"error": "models_http_error", "status": listed.status_code}, status_code=502)
    try:
        payload = listed.json()
    except ValueError:
        return JSONResponse({"error": "models_invalid_json"}, status_code=502)
    items = payload.get("data") if isinstance(payload, dict) else None
    models = []
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                ident = item.get("id") or item.get("model") or item.get("name")
                if isinstance(ident, str) and ident:
                    display = item.get("display_name") or item.get("name")
                    models.append(
                        {"id": ident, "name": display if isinstance(display, str) and display != ident else ""}
                    )
            elif isinstance(item, str) and item:
                models.append({"id": item, "name": ""})
    return JSONResponse({"models": models})

providers_router = APIRouter()


@providers_router.get("/api/providers")
async def providers(request: Request) -> JSONResponse:
    """接入方只读列表（含启用状态与接入点数量，展示列按库实际列探测）。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    if not main.REGISTRY_DB or not Path(main.REGISTRY_DB).exists():
        return JSONResponse({"error": "registry_not_configured"}, status_code=503)

    sql = """
        SELECT p.id, p.name, p.credential_ref, p.enabled,
               COUNT(e.id) AS endpoint_count{display}
        FROM providers p LEFT JOIN endpoints e ON e.provider_id = p.id
        GROUP BY p.id ORDER BY p.id
    """
    try:
        conn = sqlite3.connect(f"file:{main.REGISTRY_DB}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            display = main._optional_columns(conn, "providers", main._PROVIDER_DISPLAY_COLUMNS)
            rows = [dict(r) for r in conn.execute(sql.format(display=main._select_columns("p", display))).fetchall()]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return JSONResponse({"error": "registry_unreadable", "detail": str(exc)}, status_code=503)

    for row in rows:
        row["enabled"] = bool(row["enabled"])
    return JSONResponse({"providers": rows})
