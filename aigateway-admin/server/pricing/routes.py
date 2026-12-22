"""价格表 / 模型别名 / 接入点绑价 / 官方计价草案只读路由（M5.4 起）。

配置（ADMIN_DB / REGISTRY_DB）与服务模块每次调用经 server.main 解析，保持测试对 main 属性的 patch 生效。
"""

from __future__ import annotations

import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter()


def _main():
    from server import main

    return main


def _price_state(now: float, effective_from: str, effective_to: str | None) -> str:
    """按采样时刻算版本状态：active / scheduled / expired（统一走 pricing.version_state）。"""
    main = _main()
    return main.pricing_service.version_state(now, effective_from, effective_to)


@router.get("/api/prices")
async def prices(request: Request) -> JSONResponse:
    """模型价格表（M5.4）：只读管理库 ADMIN_DB v5 的 model_prices；写入走管理面 price.publish。

    行按 id, version DESC 排序；state 按采样时刻算（active / scheduled / expired）；
    provider_id 为空表示通用兜底，provider_name 为 null。
    若登记库仍有旧价格表且管理库为空，返回 503 提示先运行价格表迁入工具。
    """
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    try:
        rows = main.pricing_service.list_prices(main.ADMIN_DB, main.REGISTRY_DB)
    except main.pricing_service.PricingNotReady as exc:
        return JSONResponse({"error": "prices_not_ready", "detail": str(exc)}, status_code=503)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "prices_not_ready", "detail": "价格表读取失败：" + type(exc).__name__},
            status_code=503,
        )
    now = time.time()
    for row in rows:
        row["state"] = main._price_state(now, row.get("effective_from"), row.get("effective_to"))
    return JSONResponse({"sampled_at": main._now_iso(), "prices": rows})


@router.get("/api/pricing/aliases")
async def pricing_aliases(request: Request, alias: str | None = None) -> JSONResponse:
    """模型别名列表：只读管理库 v8 的 model_aliases，按 alias 排序。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    try:
        rows = main.pricing_service.list_model_aliases(
            main.ADMIN_DB, alias_filter=(alias or "").strip() or None, limit=500,
        )
    except main.pricing_service.PricingNotReady as exc:
        return JSONResponse({"error": "model_aliases_not_ready", "detail": str(exc)}, status_code=503)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "model_aliases_not_ready", "detail": "模型别名读取失败：" + type(exc).__name__},
            status_code=503,
        )
    return JSONResponse({"sampled_at": main._now_iso(), "aliases": rows})


@router.get("/api/pricing/endpoint-bindings")
async def pricing_endpoint_bindings(request: Request, endpoint_id: str | None = None) -> JSONResponse:
    """接入点价格绑定列表：只读管理库 v8，并从登记库补全接入点展示信息。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    try:
        rows = main.pricing_service.list_endpoint_bindings(
            main.ADMIN_DB, main.REGISTRY_DB,
            endpoint_filter=(endpoint_id or "").strip() or None, limit=500,
        )
    except main.pricing_service.PricingNotReady as exc:
        return JSONResponse({"error": "endpoint_bindings_not_ready", "detail": str(exc)}, status_code=503)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "endpoint_bindings_not_ready", "detail": "接入点绑定读取失败：" + type(exc).__name__},
            status_code=503,
        )
    return JSONResponse({
        "sampled_at": main._now_iso(),
        "registry_available": main.pricing_service.binding_registry_available(main.REGISTRY_DB),
        "bindings": rows,
    })


@router.get("/api/pricing/official-drafts")
async def pricing_official_drafts(
    request: Request,
    provider_id: str | None = None,
    model: str | None = None,
    preset_id: str | None = None,
    native_format: str | None = None,
    currency: str | None = None,
) -> JSONResponse:
    """官方计价草案：只读解析模板与现有目录版本目标，不写库、不写审计。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    try:
        result = main.pricing_drafts_service.resolve_drafts(
            main.ADMIN_DB,
            main.REGISTRY_DB,
            provider_id=provider_id,
            model=model,
            preset_id=preset_id,
            native_format=native_format,
            currency=currency,
        )
    except main.pricing_drafts_service.PricingDraftError as exc:
        body: dict[str, object] = {"error": exc.code, "detail": exc.detail}
        if exc.field:
            body["field"] = exc.field
        return JSONResponse(body, status_code=exc.status)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "pricing_drafts_not_ready", "detail": "草案解析失败：" + type(exc).__name__},
            status_code=503,
        )
    return JSONResponse(result)
