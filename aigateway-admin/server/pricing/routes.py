"""价格表 / 计价规则 / 订阅 / 成本只读路由（M5.4 起）。

配置（ADMIN_DB / REGISTRY_DB / USAGE_DB）、服务模块与助手（_session / _unauthorized /
_now_iso / _actor_id / _usage_offset_minutes / timezone_fields / _price_state /
_subscription_error_response）每次调用经 server.main 解析，保持测试对 main 属性的 patch 生效。
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from server.subscriptions import cost as subscription_cost
from server.system import write_confirm as confirm_layer
from server.usage import summary as usage_summary

router = APIRouter()


def _main():
    from server import main

    return main


def _price_state(now: float, effective_from: str, effective_to: str | None) -> str:
    """按采样时刻算版本状态：active / scheduled / expired（统一走 pricing.version_state）。"""
    main = _main()
    return main.pricing_service.version_state(now, effective_from, effective_to)


def _current_period(registry_db: str | None) -> str:
    offset = usage_summary.reporting_offset_minutes(registry_db)
    local = datetime.now(timezone.utc) + timedelta(minutes=offset)
    return f"{local.year:04d}-{local.month:02d}"


def _attach_period_summaries(registry_db: str | None, periods: list[dict]) -> list[dict]:
    current_offset = usage_summary.reporting_offset_minutes(registry_db)
    result: list[dict] = []
    for raw in periods:
        item = dict(raw)
        period = str(item.get("period") or "")
        offset = current_offset
        if item.get("day_offset_minutes") is not None:
            try:
                offset = int(item["day_offset_minutes"])
            except (TypeError, ValueError):
                pass
        if subscription_cost.valid_period(period):
            start, end = subscription_cost.period_bounds_utc(period, offset)
            item["period_start"] = start
            item["period_end"] = end
        else:
            item["period_start"] = None
            item["period_end"] = None
        item["timezone_offset_minutes"] = offset
        item["timezone_label"] = usage_summary.offset_label(offset)
        item["api_cost"] = None
        result.append(item)
    return result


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
    """模型别名列表（V1.1 阶段 2）：只读管理库 v8 的 model_aliases，按 alias 排序。"""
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
    """接入点价格绑定列表（V1.1 阶段 2）：只读管理库 v8，并从登记库补全接入点展示信息。"""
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
    """官方计价草案（V1.2 WP5C-2）：只读解析模板与现有目录版本目标，不写库、不写审计。"""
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


@router.get("/api/pricing/rules")
async def pricing_rules(
    request: Request,
    id: str | None = None,
    model: str | None = None,
    provider_id: str | None = None,
    limit: int | None = None,
) -> JSONResponse:
    """规则集列表（V1.2 WP1）：只读管理库 price_rules，按 id, version DESC 排序，带状态。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    if limit is not None and (limit < 1 or limit > 500):
        return JSONResponse({"error": "invalid_limit", "detail": "limit 必须在 1 到 500 之间"}, status_code=422)
    try:
        rows = main.pricing_service.list_price_rules(
            main.ADMIN_DB, main.REGISTRY_DB,
            id_filter=id, model_filter=model, provider_id_filter=provider_id, limit=limit,
        )
    except main.pricing_service.PricingNotReady as exc:
        return JSONResponse({"error": "price_rules_not_ready", "detail": str(exc)}, status_code=503)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "price_rules_not_ready", "detail": "规则读取失败：" + type(exc).__name__},
            status_code=503,
        )
    return JSONResponse({"sampled_at": main._now_iso(), "rules": rows})


@router.get("/api/pricing/rules/{rule_id}/versions")
async def pricing_rule_versions(request: Request, rule_id: str) -> JSONResponse:
    """规则集版本历史（V1.2 WP1）：同一编号的全部版本，按 version DESC。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    try:
        rows = main.pricing_service.list_price_rule_versions(main.ADMIN_DB, main.REGISTRY_DB, rule_id)
    except main.pricing_service.PricingNotReady as exc:
        return JSONResponse({"error": "price_rules_not_ready", "detail": str(exc)}, status_code=503)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "price_rules_not_ready", "detail": "规则读取失败：" + type(exc).__name__},
            status_code=503,
        )
    if not rows:
        return JSONResponse(
            {"error": "price_rule_not_found", "detail": f"找不到规则：{rule_id}"},
            status_code=404,
        )
    return JSONResponse({"sampled_at": main._now_iso(), "id": rule_id, "versions": rows})


@router.get("/api/pricing/rules/{rule_id}")
async def pricing_rule_detail(request: Request, rule_id: str, version: int | None = None) -> JSONResponse:
    """规则集详情（V1.2 WP1）：缺省返回当前生效版本（没有生效版本时回退到最新版本）；可指定 version。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    if version is not None and version < 1:
        return JSONResponse({"error": "invalid_version", "detail": "version 必须是正整数"}, status_code=422)
    try:
        row = main.pricing_service.get_price_rule(
            main.ADMIN_DB, main.REGISTRY_DB, rule_id, version=version
        )
    except main.pricing_service.PricingNotReady as exc:
        return JSONResponse({"error": "price_rules_not_ready", "detail": str(exc)}, status_code=503)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "price_rules_not_ready", "detail": "规则读取失败：" + type(exc).__name__},
            status_code=503,
        )
    if row is None:
        suffix = f" v{version}" if version is not None else ""
        return JSONResponse(
            {"error": "price_rule_not_found", "detail": f"找不到规则：{rule_id}{suffix}"},
            status_code=404,
        )
    return JSONResponse({"sampled_at": main._now_iso(), "rule": row})


@router.get("/api/pricing/fees")
async def pricing_fees(
    request: Request,
    id: str | None = None,
    provider_id: str | None = None,
    fee_type: str | None = None,
    limit: int | None = None,
) -> JSONResponse:
    """平台费与 BYOK 费列表（V1.2 WP2）：只读管理库 provider_fees，按 id, version DESC 排序，带状态。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    if limit is not None and (limit < 1 or limit > 500):
        return JSONResponse({"error": "invalid_limit", "detail": "limit 必须在 1 到 500 之间"}, status_code=422)
    try:
        rows = main.pricing_service.list_provider_fees(
            main.ADMIN_DB, main.REGISTRY_DB,
            id_filter=id, provider_id_filter=provider_id, fee_type_filter=fee_type, limit=limit,
        )
    except main.pricing_service.PricingNotReady as exc:
        return JSONResponse({"error": "provider_fees_not_ready", "detail": str(exc)}, status_code=503)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "provider_fees_not_ready", "detail": "平台费读取失败：" + type(exc).__name__},
            status_code=503,
        )
    return JSONResponse({"sampled_at": main._now_iso(), "fees": rows})


@router.get("/api/pricing/fees/{fee_id}/versions")
async def pricing_fee_versions(request: Request, fee_id: str) -> JSONResponse:
    """平台费版本历史（V1.2 WP2）：同一编号的全部版本，按 version DESC。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    try:
        rows = main.pricing_service.list_provider_fee_versions(main.ADMIN_DB, main.REGISTRY_DB, fee_id)
    except main.pricing_service.PricingNotReady as exc:
        return JSONResponse({"error": "provider_fees_not_ready", "detail": str(exc)}, status_code=503)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "provider_fees_not_ready", "detail": "平台费读取失败：" + type(exc).__name__},
            status_code=503,
        )
    if not rows:
        return JSONResponse(
            {"error": "provider_fee_not_found", "detail": f"找不到平台费：{fee_id}"},
            status_code=404,
        )
    return JSONResponse({"sampled_at": main._now_iso(), "id": fee_id, "versions": rows})


@router.get("/api/pricing/fees/{fee_id}")
async def pricing_fee_detail(request: Request, fee_id: str, version: int | None = None) -> JSONResponse:
    """平台费详情（V1.2 WP2）：缺省返回当前生效版本（没有生效版本时回退到最新版本）；可指定 version。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    if version is not None and version < 1:
        return JSONResponse({"error": "invalid_version", "detail": "version 必须是正整数"}, status_code=422)
    try:
        row = main.pricing_service.get_provider_fee(
            main.ADMIN_DB, main.REGISTRY_DB, fee_id, version=version
        )
    except main.pricing_service.PricingNotReady as exc:
        return JSONResponse({"error": "provider_fees_not_ready", "detail": str(exc)}, status_code=503)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "provider_fees_not_ready", "detail": "平台费读取失败：" + type(exc).__name__},
            status_code=503,
        )
    if row is None:
        suffix = f" v{version}" if version is not None else ""
        return JSONResponse(
            {"error": "provider_fee_not_found", "detail": f"找不到平台费：{fee_id}{suffix}"},
            status_code=404,
        )
    return JSONResponse({"sampled_at": main._now_iso(), "fee": row})


@router.get("/api/pricing/credit-packs")
async def pricing_credit_packs(
    request: Request,
    id: str | None = None,
    provider_id: str | None = None,
    kind: str | None = None,
    limit: int | None = None,
) -> JSONResponse:
    """积分包目录列表（V1.2 WP3）：只读管理库 provider_credit_packs，按 id, version DESC 排序，带状态。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    if limit is not None and (limit < 1 or limit > 500):
        return JSONResponse({"error": "invalid_limit", "detail": "limit 必须在 1 到 500 之间"}, status_code=422)
    try:
        rows = main.pricing_service.list_credit_packs(
            main.ADMIN_DB, main.REGISTRY_DB,
            id_filter=id, provider_id_filter=provider_id, kind_filter=kind, limit=limit,
        )
    except main.pricing_service.PricingNotReady as exc:
        return JSONResponse({"error": "credit_packs_not_ready", "detail": str(exc)}, status_code=503)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "credit_packs_not_ready", "detail": "积分包读取失败：" + type(exc).__name__},
            status_code=503,
        )
    return JSONResponse({"sampled_at": main._now_iso(), "packs": rows})


@router.get("/api/pricing/credit-packs/{pack_id}/versions")
async def pricing_credit_pack_versions(request: Request, pack_id: str) -> JSONResponse:
    """积分包版本历史（V1.2 WP3）：同一编号的全部版本，按 version DESC。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    try:
        rows = main.pricing_service.list_credit_pack_versions(main.ADMIN_DB, main.REGISTRY_DB, pack_id)
    except main.pricing_service.PricingNotReady as exc:
        return JSONResponse({"error": "credit_packs_not_ready", "detail": str(exc)}, status_code=503)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "credit_packs_not_ready", "detail": "积分包读取失败：" + type(exc).__name__},
            status_code=503,
        )
    if not rows:
        return JSONResponse(
            {"error": "credit_pack_not_found", "detail": f"找不到积分包：{pack_id}"},
            status_code=404,
        )
    return JSONResponse({"sampled_at": main._now_iso(), "id": pack_id, "versions": rows})


@router.get("/api/pricing/credit-packs/{pack_id}")
async def pricing_credit_pack_detail(request: Request, pack_id: str, version: int | None = None) -> JSONResponse:
    """积分包详情（V1.2 WP3）：缺省返回当前生效版本（没有生效版本时回退到最新版本）；可指定 version。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    if version is not None and version < 1:
        return JSONResponse({"error": "invalid_version", "detail": "version 必须是正整数"}, status_code=422)
    try:
        row = main.pricing_service.get_credit_pack(
            main.ADMIN_DB, main.REGISTRY_DB, pack_id, version=version
        )
    except main.pricing_service.PricingNotReady as exc:
        return JSONResponse({"error": "credit_packs_not_ready", "detail": str(exc)}, status_code=503)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "credit_packs_not_ready", "detail": "积分包读取失败：" + type(exc).__name__},
            status_code=503,
        )
    if row is None:
        suffix = f" v{version}" if version is not None else ""
        return JSONResponse(
            {"error": "credit_pack_not_found", "detail": f"找不到积分包：{pack_id}{suffix}"},
            status_code=404,
        )
    return JSONResponse({"sampled_at": main._now_iso(), "pack": row})


@router.get("/api/pricing/ledger")
async def pricing_credit_ledger(
    request: Request,
    provider_id: str | None = None,
    wallet_id: str | None = None,
    entry_type: str | None = None,
    limit: int | None = None,
) -> JSONResponse:
    """积分账本（V1.2 WP3）：只追加流水与按事件时点重算的余额快照，只读不写。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    if limit is not None and (limit < 1 or limit > 500):
        return JSONResponse({"error": "invalid_limit", "detail": "limit 必须在 1 到 500 之间"}, status_code=422)
    try:
        result = main.pricing_service.list_credit_ledger(
            main.ADMIN_DB, main.REGISTRY_DB,
            provider_id_filter=provider_id, wallet_id_filter=wallet_id,
            entry_type_filter=entry_type, limit=limit,
        )
    except main.pricing_service.PricingNotReady as exc:
        return JSONResponse({"error": "credit_ledger_not_ready", "detail": str(exc)}, status_code=503)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "credit_ledger_not_ready", "detail": "积分账本读取失败：" + type(exc).__name__},
            status_code=503,
        )
    return JSONResponse(result)


@router.get("/api/pricing/plans")
async def pricing_billing_plans(
    request: Request,
    id: str | None = None,
    provider_id: str | None = None,
    product_line: str | None = None,
    limit: int | None = None,
) -> JSONResponse:
    """订阅套餐目录列表（V1.2 WP4）：只读管理库 billing_plans，按 id, version DESC 排序，带状态。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    if limit is not None and (limit < 1 or limit > 500):
        return JSONResponse({"error": "invalid_limit", "detail": "limit 必须在 1 到 500 之间"}, status_code=422)
    try:
        rows = main.pricing_service.list_billing_plans(
            main.ADMIN_DB, main.REGISTRY_DB,
            id_filter=id, provider_id_filter=provider_id,
            product_line_filter=product_line, limit=limit,
        )
    except main.pricing_service.PricingNotReady as exc:
        return JSONResponse({"error": "billing_plans_not_ready", "detail": str(exc)}, status_code=503)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "billing_plans_not_ready", "detail": "套餐读取失败：" + type(exc).__name__},
            status_code=503,
        )
    return JSONResponse({"sampled_at": main._now_iso(), "plans": rows})


@router.get("/api/pricing/plans/{plan_id}/versions")
async def pricing_billing_plan_versions(request: Request, plan_id: str) -> JSONResponse:
    """订阅套餐版本历史（V1.2 WP4）：同一编号的全部版本，按 version DESC。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    try:
        rows = main.pricing_service.list_billing_plan_versions(main.ADMIN_DB, main.REGISTRY_DB, plan_id)
    except main.pricing_service.PricingNotReady as exc:
        return JSONResponse({"error": "billing_plans_not_ready", "detail": str(exc)}, status_code=503)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "billing_plans_not_ready", "detail": "套餐读取失败：" + type(exc).__name__},
            status_code=503,
        )
    if not rows:
        return JSONResponse(
            {"error": "billing_plan_not_found", "detail": f"找不到套餐：{plan_id}"},
            status_code=404,
        )
    return JSONResponse({"sampled_at": main._now_iso(), "id": plan_id, "versions": rows})


@router.get("/api/pricing/plans/{plan_id}")
async def pricing_billing_plan_detail(request: Request, plan_id: str, version: int | None = None) -> JSONResponse:
    """订阅套餐详情（V1.2 WP4）：缺省返回当前生效版本（没有生效版本时回退到最新版本）；可指定 version。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    if version is not None and version < 1:
        return JSONResponse({"error": "invalid_version", "detail": "version 必须是正整数"}, status_code=422)
    try:
        row = main.pricing_service.get_billing_plan(
            main.ADMIN_DB, main.REGISTRY_DB, plan_id, version=version
        )
    except main.pricing_service.PricingNotReady as exc:
        return JSONResponse({"error": "billing_plans_not_ready", "detail": str(exc)}, status_code=503)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "billing_plans_not_ready", "detail": "套餐读取失败：" + type(exc).__name__},
            status_code=503,
        )
    if row is None:
        suffix = f" v{version}" if version is not None else ""
        return JSONResponse(
            {"error": "billing_plan_not_found", "detail": f"找不到套餐：{plan_id}{suffix}"},
            status_code=404,
        )
    return JSONResponse({"sampled_at": main._now_iso(), "plan": row})


@router.get("/api/pricing/holdings")
async def pricing_billing_plan_holdings(
    request: Request,
    provider_id: str | None = None,
    plan_id: str | None = None,
    state: str | None = None,
    limit: int | None = None,
) -> JSONResponse:
    """套餐持有实例列表（V1.2 WP4）：引用目录版本，带按时点推导的生效状态。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    if limit is not None and (limit < 1 or limit > 500):
        return JSONResponse({"error": "invalid_limit", "detail": "limit 必须在 1 到 500 之间"}, status_code=422)
    if state is not None and state not in ("active", "scheduled", "expired", "cancelled", "invalid"):
        return JSONResponse({"error": "invalid_state", "detail": "state 只能是 active / scheduled / expired / cancelled / invalid"}, status_code=422)
    try:
        rows = main.pricing_service.list_billing_plan_holdings(
            main.ADMIN_DB, main.REGISTRY_DB,
            provider_id_filter=provider_id, plan_id_filter=plan_id,
            state_filter=state, limit=limit,
        )
    except main.pricing_service.PricingNotReady as exc:
        return JSONResponse({"error": "billing_plan_holdings_not_ready", "detail": str(exc)}, status_code=503)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "billing_plan_holdings_not_ready", "detail": "套餐持有读取失败：" + type(exc).__name__},
            status_code=503,
        )
    return JSONResponse({"sampled_at": main._now_iso(), "holdings": rows})


@router.get("/api/pricing/holdings/{holding_id}")
async def pricing_billing_plan_holding_detail(request: Request, holding_id: str) -> JSONResponse:
    """套餐持有实例详情（V1.2 WP4）。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    try:
        row = main.pricing_service.get_billing_plan_holding(main.ADMIN_DB, main.REGISTRY_DB, holding_id)
    except main.pricing_service.PricingNotReady as exc:
        return JSONResponse({"error": "billing_plan_holdings_not_ready", "detail": str(exc)}, status_code=503)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "billing_plan_holdings_not_ready", "detail": "套餐持有读取失败：" + type(exc).__name__},
            status_code=503,
        )
    if row is None:
        return JSONResponse(
            {"error": "billing_plan_holding_not_found", "detail": f"找不到套餐持有实例：{holding_id}"},
            status_code=404,
        )
    return JSONResponse({"sampled_at": main._now_iso(), "holding": row})


def _subscription_error_response(exc: main.subscription_service.SubscriptionError) -> JSONResponse:
    return JSONResponse({"error": exc.code, "detail": exc.detail}, status_code=exc.status)


@router.get("/api/pricing/subscription-templates")
async def pricing_subscription_templates(
    request: Request,
    preset_id: str | None = None,
    model: str | None = None,
) -> JSONResponse:
    """订阅方案模板（M5.15）：只读，按模板键与模型返回固定档位/金额/积分规则。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    try:
        result = main.subscription_service.list_templates(preset_id=preset_id, model=model)
    except main.subscription_service.SubscriptionError as exc:
        return main._subscription_error_response(exc)
    return JSONResponse(result)


@router.post("/api/subscriptions/verify-key")
async def subscription_verify_key(request: Request) -> JSONResponse:
    """验证订阅 API-Key 是否可用（M5.15 扩展）：按订阅模板厂商调一次上游模型列表接口。

    请求体 {"template_id": "...", "api_key": "..."}；api_key 只用于这一次验证：不落库、不进日志、不回显。
    验证通过返回上游可用模型数量与命中模板的模型，以及建接入所需的协议面 / 默认地址。
    """
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "invalid_json", "detail": "请求体不是合法 JSON"}, status_code=422)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid_json", "detail": "请求体必须是 JSON 对象"}, status_code=422)
    template_id = body.get("template_id")
    if not isinstance(template_id, str) or not template_id.strip():
        return JSONResponse({"error": "template_id_required", "detail": "缺少订阅模板编号"}, status_code=422)
    api_key = body.get("api_key")
    try:
        result = await main.subscription_access.verify_key(template_id.strip(), api_key)
    except main.subscription_access.SubscriptionAccessError as exc:
        return JSONResponse({"error": exc.code, "detail": exc.detail}, status_code=exc.status)
    except main.subscription_service.SubscriptionError as exc:
        return main._subscription_error_response(exc)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "verify_failed", "detail": "API-Key 验证失败：" + type(exc).__name__},
            status_code=503,
        )
    return JSONResponse(result)


@router.get("/api/subscriptions")
async def subscriptions_list(
    request: Request,
    preset_id: str | None = None,
    provider_id: str | None = None,
    product_line: str | None = None,
    model: str | None = None,
    state: str | None = None,
    limit: int | None = None,
) -> JSONResponse:
    """订阅实例列表（M5.15）：独立管理页与接入选择框使用。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    if limit is not None and (limit < 1 or limit > 500):
        return JSONResponse({"error": "invalid_limit", "detail": "limit 必须在 1 到 500 之间"}, status_code=422)
    if state is not None and state not in ("active", "scheduled", "expired", "cancelled", "invalid"):
        return JSONResponse({"error": "invalid_state", "detail": "state 只能是 active / scheduled / expired / cancelled / invalid"}, status_code=422)
    try:
        rows = main.subscription_service.list_subscriptions(
            main.ADMIN_DB, main.REGISTRY_DB,
            preset_id=preset_id, provider_id=provider_id, product_line=product_line,
            model=model, state=state,
        )
    except main.subscription_service.SubscriptionError as exc:
        return main._subscription_error_response(exc)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "subscriptions_unavailable", "detail": "订阅读取失败：" + type(exc).__name__}, status_code=503)
    if limit is not None:
        rows = rows[:limit]
    return JSONResponse({"sampled_at": main._now_iso(), "subscriptions": rows})


@router.post("/api/subscriptions/lifecycle/run")
async def subscription_lifecycle_run(request: Request) -> JSONResponse:
    """手动触发一轮订阅续费/失效检查：需要价格、接入配置与重载权限，并完成二次验证。"""
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    role = main._role_of(ctx.get("account_id"))
    for action in ("price.write", "config.write", "reload.run"):
        decision = main.evaluate(role, action)
        if not decision.allowed:
            return main._forbidden(action, reason=decision.reason)
    from server.chat.form_gate import form_validation_error

    invalid = form_validation_error("subscription_lifecycle_run", {})
    if invalid is not None:
        return invalid
    store = main._get_auth_store()
    if store is None:
        return main._admin_db_unavailable()
    lifecycle = main.subscription_lifecycle_service
    proof = request.headers.get("x-reauth-token") or ""
    ok, reason = store.consume_reauth_token(
        proof,
        main._actor_id(ctx),
        str(ctx.get("session_id") or ""),
        lifecycle.LIFECYCLE_REAUTH_SCOPE,
        lifecycle.LIFECYCLE_REAUTH_CONTEXT,
    )
    if not ok:
        failures = {
            "missing": ("reauth_required", "敏感操作需要输入当前密码再次验证。"),
            "expired": ("reauth_expired", "二次验证已过期，请重新输入当前密码。"),
            "scope_mismatch": ("reauth_scope_mismatch", "二次验证与当前操作不匹配，请重新验证。"),
            "consumed": ("reauth_consumed", "这次二次验证已经用过，请重新输入当前密码。"),
        }
        code, message = failures.get(reason or "", ("reauth_invalid", "二次验证无效，请重新输入当前密码。"))
        return JSONResponse({"error": code, "message": message}, status_code=403)
    confirm_entry, denied = confirm_layer.confirm_gate(
        request, "subscription_lifecycle_run", "subscriptions", {},
    )
    if denied is not None:
        return denied
    try:
        result = await lifecycle.run_once(
            main.ADMIN_DB,
            main.REGISTRY_DB,
            gateway_base_url=main.GATEWAY_BASE_URL,
            admin_token=main.GATEWAY_ADMIN_TOKEN,
            renew_before_hours=lifecycle.renew_before_hours_from_env(),
            actor=main._actor_id(ctx),
            source_ip=main._client_ip(request),
        )
    except main.subscription_service.SubscriptionError as exc:
        return main._subscription_error_response(exc)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"ok": False, "status": "failed", "error": "subscription_lifecycle_failed",
             "detail": "订阅生命周期检查失败：" + type(exc).__name__},
            status_code=503,
        )
    confirm_layer.record_write_confirmed(
        request, confirm_entry, execution_ref="subscriptions",
        reload_ok=None,
    )
    return JSONResponse(result)


@router.get("/api/subscriptions/{subscription_id}")
async def subscription_detail(request: Request, subscription_id: str) -> JSONResponse:
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    try:
        row = main.subscription_service.get_subscription(main.ADMIN_DB, main.REGISTRY_DB, subscription_id)
    except main.subscription_service.SubscriptionError as exc:
        return main._subscription_error_response(exc)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "subscriptions_unavailable", "detail": "订阅读取失败：" + type(exc).__name__}, status_code=503)
    if row is None:
        return JSONResponse({"error": "subscription_not_found", "detail": f"找不到订阅：{subscription_id}"}, status_code=404)
    return JSONResponse({"sampled_at": main._now_iso(), "subscription": row})


def _cost_scope(main, ctx):
    """返回当前会话的数据范围；None 表示不受限，invalid 范围返回 {"invalid": True}。"""
    try:
        scope = main.bindings_module.scope_for_ctx(main, ctx)
    except Exception:
        return {"invalid": True}
    if scope.get("unrestricted"):
        return None
    return scope


def filter_allocation_result(scope, result: dict, group_by: str | None = None) -> tuple[dict, set[str] | None]:
    """按数据范围裁剪分摊结果（行与汇总），返回 (裁剪后结果, 可见 holding 集合)。"""
    if scope is None:
        return result, None
    if scope.get("invalid"):
        empty = dict(result)
        empty["lines"] = []
        empty["all_lines"] = [] if result.get("all_lines") is not None else None
        empty["summary"] = {**result.get("summary", {}), "currency_totals": [], "unrated": []}
        return empty, set()
    bindings = _bindings_module()
    raw = result.get("all_lines") if isinstance(result.get("all_lines"), list) else result.get("lines") or []
    visible: list[dict] = []
    for line in raw:
        if not isinstance(line, dict):
            continue
        org_id = str(line.get("org_id") or "")
        project_id = str(line.get("project_id") or "")
        if not bindings.can_see_org(scope, org_id):
            continue
        if not bindings.can_see_project(scope, project_id):
            continue
        visible.append(line)
    totals: dict[str, dict] = {}
    unrated: dict[str, dict] = {}
    for line in visible:
        currency = str(line.get("currency") or "")
        item = totals.setdefault(currency, {
            "currency": currency, "bill_micros": 0, "allocated_micros": 0,
            "unallocated_micros": 0, "tokens_total": 0, "event_count": 0,
        })
        amount = int(line.get("amount_micros") or 0)
        if int(line.get("unallocated") or 0):
            item["unallocated_micros"] += amount
            reason = str(line.get("unallocated_reason") or "unrated")
            entry = unrated.setdefault(reason, {"reason": reason, "event_count": 0, "tokens_in": 0, "tokens_out": 0})
            entry["event_count"] += int(line.get("event_count") or 0)
            entry["tokens_in"] += int(line.get("tokens_in") or 0)
            entry["tokens_out"] += int(line.get("tokens_out") or 0)
        else:
            item["allocated_micros"] += amount
        item["tokens_total"] += int(line.get("tokens_total") or 0)
        item["event_count"] += int(line.get("event_count") or 0)
    for item in totals.values():
        item["bill_micros"] = item["allocated_micros"] + item["unallocated_micros"]
        item["reference_unit_price_micros"] = subscription_cost.reference_unit_price(
            item["allocated_micros"], item["tokens_total"]
        )
    filtered = dict(result)
    if isinstance(result.get("all_lines"), list):
        filtered["all_lines"] = visible
        if group_by:
            try:
                from server.subscriptions import service as subscription_service

                filtered["lines"] = subscription_service._group_lines(visible, group_by)
            except Exception:
                filtered["lines"] = visible
        else:
            filtered["lines"] = visible
    else:
        filtered["lines"] = visible
    filtered["summary"] = {
        **result.get("summary", {}),
        "currency_totals": list(totals.values()),
        "unrated": list(unrated.values()),
    }
    holding_ids = {str(line.get("holding_id")) for line in visible if line.get("holding_id")}
    return filtered, holding_ids


def _bindings_module():
    return main_module().bindings_module


def main_module():
    import server.main as main

    return main


@router.get("/api/costs/periods")
async def costs_periods(request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    scope = _cost_scope(main, ctx)
    try:
        rows = main.subscription_service.list_periods(main.ADMIN_DB, main.REGISTRY_DB)
        rows = _attach_period_summaries(main.REGISTRY_DB, rows)
        if scope is not None:
            rows = [{**row, "summary": {}, "explicit_bills": 0} for row in rows]
    except main.subscription_service.SubscriptionError as exc:
        return main._subscription_error_response(exc)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "cost_tables_not_ready", "detail": "账期读取失败：" + type(exc).__name__}, status_code=503)
    return JSONResponse({
        "sampled_at": main._now_iso(),
        "timezone": main.timezone_fields(main._usage_offset_minutes()),
        "current_period": _current_period(main.REGISTRY_DB),
        "periods": rows,
    })


@router.get("/api/costs/subscription-bills")
async def costs_subscription_bills(request: Request, period: str | None = None) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if not period:
        return JSONResponse({"error": "invalid_period", "detail": "period 必填（YYYY-MM）"}, status_code=422)
    scope = _cost_scope(main, ctx)
    try:
        result = main.subscription_service.list_bills(main.ADMIN_DB, main.REGISTRY_DB, period)
        if scope is not None:
            allocation = main.subscription_service.read_allocation(
                main.ADMIN_DB, main.USAGE_DB, main.REGISTRY_DB, period, None
            )
            _filtered, visible_holdings = filter_allocation_result(scope, allocation)
            result = {**result, "bills": [
                bill for bill in result.get("bills", [])
                if visible_holdings and str(bill.get("holding_id")) in visible_holdings
            ]}
    except main.subscription_service.SubscriptionError as exc:
        return main._subscription_error_response(exc)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "cost_tables_not_ready", "detail": "订阅账单读取失败：" + type(exc).__name__}, status_code=503)
    return JSONResponse(result)


@router.get("/api/costs/allocation")
async def costs_allocation(request: Request, period: str | None = None, group_by: str | None = None) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if not period:
        return JSONResponse({"error": "invalid_period", "detail": "period 必填（YYYY-MM）"}, status_code=422)
    if group_by is not None and group_by not in ("org", "project", "model", "key"):
        return JSONResponse({"error": "invalid_group_by", "detail": "group_by 只能是 org / project / model / key"}, status_code=422)
    scope = _cost_scope(main, ctx)
    try:
        result = main.subscription_service.read_allocation(main.ADMIN_DB, main.USAGE_DB, main.REGISTRY_DB, period, group_by)
        if scope is not None:
            result, _visible = filter_allocation_result(scope, result, group_by)
    except main.subscription_service.SubscriptionError as exc:
        return main._subscription_error_response(exc)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "cost_tables_not_ready", "detail": "订阅分摊读取失败：" + type(exc).__name__}, status_code=503)
    return JSONResponse(result)


@router.post("/api/costs/allocation/run")
async def costs_allocation_run(request: Request) -> JSONResponse:
    """重算账期分摊草稿（M5.17）：price.write，不写价格类审计。"""
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "invalid_json"}, status_code=422)
    period = body.get("period") if isinstance(body, dict) else None
    from server.chat.form_gate import form_validation_error

    invalid = form_validation_error("cost_allocation_run", {"period": period})
    if invalid is not None:
        return invalid
    confirm_entry, denied = confirm_layer.confirm_gate(
        request, "cost_allocation_run", str(period or ""),
        body if isinstance(body, dict) else {},
    )
    if denied is not None:
        return denied
    try:
        result = main.subscription_service.run_allocation_draft(main.ADMIN_DB, main.USAGE_DB, main.REGISTRY_DB, str(period or ""), main._actor_id(ctx))
    except main.subscription_service.SubscriptionError as exc:
        return main._subscription_error_response(exc)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "cost_tables_not_ready", "detail": "分摊草稿重算失败：" + type(exc).__name__}, status_code=503)
    confirm_layer.record_write_confirmed(
        request, confirm_entry,
        execution_ref=str(result.get("run_id") if isinstance(result, dict) else "") or str(period or ""),
    )
    return JSONResponse(result)


@router.post("/api/pricing/simulate")
async def pricing_simulate(request: Request) -> JSONResponse:
    """试算接口（V1.2 WP0）：只读，不写库、不写审计、不调用网关二进制。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "invalid_json"}, status_code=422)
    try:
        result = main.pricing_simulate_service.simulate(main.ADMIN_DB, main.REGISTRY_DB, body)
    except main.pricing_simulate_service.SimulateError as exc:
        return JSONResponse({"error": exc.code, "detail": exc.detail}, status_code=exc.status)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "pricing_simulate_failed", "detail": "试算失败：" + type(exc).__name__},
            status_code=500,
        )
    return JSONResponse(result)
