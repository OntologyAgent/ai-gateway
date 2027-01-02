"""变更写入路由（change_plan / change_apply；从 main.py 迁出的 2 条 APIRouter 路由）。

全部状态、配置、权限、定价/订阅服务与网关助手经 server.main 动态解析（保留 main._plans /
_sensitive_ops / pricing_service / _estimate_impact / ADMIN_DB 等 patch 点）。
"""

from __future__ import annotations

import re
import time
import uuid
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter()


def _confirm_layer():
    from server.system import write_confirm

    return write_confirm


def _identity_failure_reason(detail: object, report: object) -> str | None:
    return _confirm_layer().identity_failure_reason(detail, report)


def _main():
    from server import main

    return main


def _plan_form_errors(body: dict, ops: list) -> list[dict]:
    """提交前完整字段校验：声明了 form 按声明值；未声明时按 op 中出现的同名字段还原。"""
    from server.chat import write as chat_write
    from server.chat.validation import validate_detailed

    form = body.get("form")
    if form is not None:
        if not isinstance(form, dict):
            return [{"field": "form", "label": "表单声明", "message": "form 必须是 {kind, values} 对象"}]
        kind = form.get("kind")
        if not isinstance(kind, str) or not kind.strip():
            return [{"field": "kind", "label": "写操作类型", "message": "缺少写操作类型"}]
        values = form.get("values")
        return validate_detailed(kind.strip(), values if isinstance(values, dict) else {}, chat_write.WRITE_KINDS)
    kind_by_op: dict[str, str] = {}
    for kind, meta in chat_write.WRITE_KINDS.items():
        kind_by_op.setdefault(meta.get("op"), kind)
    errors: list[dict] = []
    for op in ops:
        if not isinstance(op, dict):
            continue
        # 只有 usage.day_offset 走表单预校验；其他设置键（含 mcp.policy）交 validate_v12_ops 与网关校验，
        # 与网关同口径返回 change_document_rejected，避免时区规则误拦路由/超时/熔断设置。
        if op.get("op") == "setting.upsert" and str(op.get("key") or "") != "usage.day_offset":
            continue
        kind = kind_by_op.get(op.get("op"))
        if not kind:
            continue
        field_names = {field["name"] for field in chat_write.form_fields(kind)}
        present = {name for name in field_names if name in op}
        if not present:
            continue
        values = {name: op[name] for name in present}
        errors.extend(validate_detailed(kind, values, chat_write.WRITE_KINDS, present_fields=present))
    return errors


_USER_WRITE_OPS = ("user.upsert", "user.disable", "user.enable")


def _identity_model_not_ready_problem(main) -> JSONResponse | None:
    """身份库新身份模型表/列未就绪时返回既有 503 与迁移提示（读接口、用户写前与密钥写前同口径）。"""
    detail_prefix = "身份库还没有新身份模型表/列"
    if not main.KEYS_DB or not Path(main.KEYS_DB).exists():
        return JSONResponse(
            {
                "error": "identity_model_not_ready",
                "detail": detail_prefix + "，先运行 admin migrate --keys <path> 补齐",
            },
            status_code=503,
        )
    from server.usage import routes as usage_routes

    try:
        conn = usage_routes._connect_keys(main)
        try:
            missing = usage_routes._missing_identity_model(main, conn)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return JSONResponse(
            {
                "error": "identity_model_not_ready",
                "detail": "身份库读不了，先确认可读并运行 admin migrate --keys <path> 补齐",
            },
            status_code=503,
        )
    if not missing:
        return None
    return JSONResponse(
        {
            "error": "identity_model_not_ready",
            "detail": detail_prefix + "（缺：" + "、".join(missing) + "），先运行 admin migrate --keys <path> 补齐",
        },
        status_code=503,
    )


def _user_write_identity_problem(main, ops: list) -> JSONResponse | None:
    """老库身份模型未就绪时，用户写操作在管理面写前即拒绝并给迁移提示（#137）。"""
    if not any(isinstance(op, dict) and op.get("op") in _USER_WRITE_OPS for op in ops):
        return None
    return _identity_model_not_ready_problem(main)


@router.post("/api/change/plan")
async def change_plan(request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "invalid_json"}, status_code=422)

    ops = body.get("ops")
    if not isinstance(ops, list) or not ops or len(ops) > 50:
        return JSONResponse({"error": "invalid_ops", "detail": "ops 必须是 1–50 条操作"}, status_code=422)
    denied = main._check_ops_permission(ctx, ops)
    if denied is not None:
        return denied
    from server.chat.form_gate import form_validation_payload

    form_errors = _plan_form_errors(body, ops)
    if form_errors:
        return JSONResponse(form_validation_payload(form_errors), status_code=422)
    # 租户只是内置参数，不由用户/界面提供：这里统一注入。
    main._inject_builtin_tenant(ops)
    identity_problem = _user_write_identity_problem(main, ops)
    if identity_problem is not None:
        return identity_problem
    v12_problem = main.catalog_governance_module.validate_v12_ops(
        ops,
        registry_db=main.REGISTRY_DB,
        keys_db=main.KEYS_DB,
        admin_db=main.ADMIN_DB,
        usage_db=main.USAGE_DB,
    )
    if v12_problem is not None:
        return JSONResponse(
            {"error": "change_document_rejected", "detail": v12_problem, "exit_code": 2},
            status_code=422,
        )
    if main.pricing_service.has_price_ops(ops) and not main.pricing_service.is_price_only_ops(ops):
        return JSONResponse(
            {
                "error": "change_document_rejected",
                "detail": "价格类操作必须单独成文档，不能与其他类别混在一起。",
                "exit_code": 2,
            },
            status_code=422,
        )
    if main.subscription_service.has_subscription_ops(ops) and not main.subscription_service.is_subscription_only_ops(ops):
        return JSONResponse(
            {
                "error": "change_document_rejected",
                "detail": "订阅管理与订阅成本操作必须单独成文档，不能与配置/价格操作混在一起。",
                "exit_code": 2,
            },
            status_code=422,
        )

    proposal_id = body.get("proposal_id")
    proposal_detail = None
    if proposal_id is not None:
        if not isinstance(proposal_id, str) or not re.match(r"^[A-Za-z0-9_-]{1,64}$", proposal_id):
            return JSONResponse({"error": "invalid_proposal_id", "detail": "提案编号非法"}, status_code=422)
        proposal_error, proposal_detail = main._validate_change_proposal(proposal_id, ops)
        if proposal_error is not None:
            return proposal_error

    # 网关没认得到期列就不许签「带到期时间」的密钥、也不许改旧 key 的到期（M4.1 / M4.4）：
    # 网关在加列之前启动的话看不到这一列，写进去也不会生效。取不到结构报告一律按「没看到」处理。
    # 表单也置灰，这里是绕过界面也拦得住的那一道。
    wants_expiry = any(
        isinstance(op, dict)
        and (
            (op.get("op") == "key.create" and op.get("expires_at"))
            or op.get("op") == "key.set_expiry"
        )
        for op in ops
    )
    if wants_expiry:
        if not await main._gateway_sees_expiry():
            return JSONResponse(
                {
                    "error": "expiry_column_not_seen_by_gateway",
                    "detail": "网关启动时没有看到密钥库的 expires_at 列，写进去的到期时间不会生效。给 virtual_keys 表补上这一列后重启网关，再来签发或轮换；不填到期时间则照常。",
                },
                status_code=422,
            )

    main._prune_plans()
    ip = request.client.host if request.client else "unknown"
    doc = {
        "change_id": "c_" + uuid.uuid4().hex[:20],

        "actor": main._actor_id(ctx) or "admin",
        "reason": str(body.get("reason", ""))[:500],
        "source_ip": ip,
        "ops": ops,
    }
    if proposal_id is not None:
        doc["proposal_id"] = proposal_id
    preview_orgs = main.team_preview_affected_orgs(ops)
    if preview_orgs is not None:
        doc["affected_orgs"] = preview_orgs
    if main.subscription_service.has_subscription_ops(ops):
        code, report, detail = main.subscription_service.plan_change(ops, doc["change_id"], main.ADMIN_DB, main.REGISTRY_DB)
    elif main.pricing_service.has_price_ops(ops):
        code, report, detail = main.pricing_service.plan_price_change(ops, doc["change_id"], main.ADMIN_DB, main.REGISTRY_DB, main.USAGE_DB)
    else:
        code, report, detail, _ = await main._run_admin(doc, plan_only=True)
    main.logger.info("change.plan ip=%s ops=%d ok=%s", ip, len(ops), bool(report and report.get("ok")))

    if report is None:
        # 二进制连变更文档都没解析出来（stdout 为空），stderr 是唯一线索
        status = 422 if code == 2 else 500
        detail = _identity_failure_reason(detail, report) or detail
        return JSONResponse({"error": "change_document_rejected", "detail": detail, "exit_code": code}, status_code=status)
    if code not in (0, 2):
        # 退出码 4 多是库打不开或结构不匹配：报告里有逐条原因，要带给前端，别只剩一句 plan_failed
        errors = "；".join(str(item) for item in report.get("errors", []))
        return JSONResponse(
            {
                "error": "plan_failed",
                "detail": _identity_failure_reason(detail, report) or errors or detail,
                "exit_code": code,
                "write_blocked": report.get("write_blocked"),
                "report": report,
            },
            status_code=500,
        )

    # M2.8 / M8.2：预览的同时算出影响面。算不出来时 impact.available=False，前端不给确认按钮。
    impact = main._estimate_impact(report)
    # M9.1 数据范围：影响面估出来了，就把受影响的组织记进这份计划，应用时随文档落进审计；
    # 没估出来（没接用量库）就不带这个字段——审计里记的是「未知」，不是「没有人用」。
    team_orgs = sorted(
        {*main.team_member_affected_orgs(report), *main.team_lifecycle_affected_orgs(report)}
    )
    if team_orgs:
        base = [org["org_id"] for org in impact.get("organizations", [])] if impact.get("available") else []
        doc["affected_orgs"] = sorted({str(org_id) for org_id in [*base, *team_orgs]})
    elif impact.get("available"):
        doc["affected_orgs"] = [org["org_id"] for org in impact.get("organizations", [])]
    sensitive = main._sensitive_ops(ops)
    confirm = _confirm_layer().build_plan_confirm(report, impact)
    response = {
        "change_id": doc["change_id"],
        "report": report,
        "impact": impact,
        "confirm": confirm,
        "exit_code": code,
        "change_token": None,
        "reauth": {"required": bool(sensitive), "ops": sensitive, "ttl_seconds": main.REAUTH_TTL_SECONDS},
    }
    if proposal_detail is not None:
        proposal_row = proposal_detail["proposal"]
        response["proposal"] = {
            key: proposal_row.get(key)
            for key in (
                "id", "provider_id", "change_type", "logical_key", "status", "target_op",
                "effective_from", "effective_to", "title", "merge_count",
            )
        }
    # #243 确认卡三项门禁：报告通过还不够，改了什么、影响哪些模型组、是否需要重载
    # 三项服务端可判条件齐备才签发一次性 change_token；缺任一项不写计划表，直接调 apply 会被 422 拒绝。
    changes = report.get("changes")
    three_items_ready = (
        report.get("ok") is True
        and isinstance(changes, list)
        and len(changes) > 0
        and impact.get("available") is True
        and isinstance(report.get("reload_required"), bool)
    )
    # #235 统一确认投影：confirmable=false 同样不签发令牌、不写入计划表。
    if three_items_ready and confirm["confirmable"]:
        token = uuid.uuid4().hex
        main._plans[token] = {
            "doc": doc, "expires_at": time.time() + main.PLAN_TTL_SECONDS,
            "used": False, "confirm": confirm,
        }
        response["change_token"] = token
        response["expires_in"] = main.PLAN_TTL_SECONDS
    return JSONResponse(response)


def _restorable_identity_account(store, account_id: str) -> bool:
    """启用用户时只恢复由用户停用同步停用、且停用前为 active 的关联登录账号；读不到按不能恢复（失败关闭）。"""
    try:
        events = store.list_auth_events(limit=200, account_id=account_id)
    except Exception:  # noqa: BLE001
        return False
    for item in events:
        if item.get("target_account_id") != account_id:
            continue
        if item.get("event") not in ("account_disabled", "account_enabled"):
            continue
        detail = item.get("detail") if isinstance(item.get("detail"), dict) else {}
        return (
            item.get("event") == "account_disabled"
            and item.get("method") == "identity_change"
            and detail.get("status_before") == "active"
        )
    return False


async def _sync_auth_account_status(main, ctx: dict, request: Request, ops: list, report: dict | None) -> None:
    """身份库 user.disable / user.enable 落库后，把同一编号的登录账号状态一并同步。"""
    if not isinstance(report, dict) or report.get("ok") is not True:
        return
    store = main._get_auth_store()
    if store is None:
        return
    from server.auth import identity_sync

    for op in ops:
        if not isinstance(op, dict) or op.get("op") not in ("user.disable", "user.enable"):
            continue
        account_id = str(op.get("id") or "")
        if not account_id:
            continue
        want_enabled = op.get("op") == "user.enable"
        try:
            account = store.get_account(account_id)
        except main.AuthError:
            continue
        except Exception:
            continue
        before_status = account.get("status")
        if want_enabled:
            if before_status != "disabled" or not _restorable_identity_account(store, account_id):
                continue
        elif before_status == "disabled":
            continue
        try:
            updated = store.set_account_status(account_id, want_enabled)
        except Exception:
            continue
        try:
            identity_sync.sync_account_status(main.KEYS_DB, updated)
        except Exception:
            pass
        try:
            store.record_auth_event(
                "account_enabled" if want_enabled else "account_disabled",
                actor_id=main._actor_id(ctx),
                target_account_id=account_id,
                login_name=updated.get("login_name"),
                source_ip=main._client_ip(request),
                user_agent=request.headers.get("user-agent"),
                method="identity_change",
                result="success",
                detail={"status_before": before_status, "status_after": updated.get("status")},
            )
        except Exception:
            pass


@router.post("/api/change/apply")
async def change_apply(request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "invalid_json"}, status_code=422)

    token = str(body.get("change_token", ""))
    entry = main._plans.get(token)
    if entry is None:
        if main._used_tokens.get(token, 0) > time.time():
            return JSONResponse({"error": "change_token_used", "detail": "这份计划已经应用过"}, status_code=422)
        main._used_tokens.pop(token, None)
        return JSONResponse({"error": "change_token_invalid", "detail": "先预览再应用"}, status_code=422)
    if entry["used"]:
        return JSONResponse({"error": "change_token_used", "detail": "这份计划已经应用过"}, status_code=422)
    if entry["expires_at"] < time.time():
        main._plans.pop(token, None)
        return JSONResponse({"error": "change_token_expired", "detail": "计划已过期，重新预览"}, status_code=422)
    denied = main._check_ops_permission(ctx, entry["doc"].get("ops"))
    if denied is not None:
        return denied

    sensitive = main._sensitive_ops(entry["doc"].get("ops"))
    if sensitive:
        proof = request.headers.get("x-reauth-token") or ""
        if not proof:
            return JSONResponse(
                {"error": "reauth_required", "ops": sensitive, "message": "敏感操作需要输入当前密码再次验证。"},
                status_code=403,
            )
        store = main._get_auth_store()
        if store is None:
            return main._admin_db_unavailable()
        try:
            ok, reason = store.consume_reauth_token(
                proof, main._actor_id(ctx), str(ctx.get("session_id") or ""),
                main.REAUTH_SCOPE, main._change_context(token),
            )
        except Exception:
            return main._admin_db_unavailable()
        if not ok:
            failures = {
                "expired": ("reauth_expired", "二次验证已过期，请重新输入当前密码。"),
                "scope_mismatch": ("reauth_scope_mismatch", "二次验证与这份变更计划不匹配，请重新验证。"),
                "consumed": ("reauth_consumed", "这次二次验证已经用过，请重新输入当前密码。"),
            }
            err_code, message = failures.get(reason or "", ("reauth_invalid", "二次验证无效，请重新输入当前密码。"))
            return JSONResponse({"error": err_code, "ops": sensitive, "message": message}, status_code=403)

    from server.system import usage_rebuild

    entry_ops = entry["doc"].get("ops")
    is_timezone_change = usage_rebuild.is_usage_timezone_ops(entry_ops)
    if is_timezone_change and not await usage_rebuild.try_acquire_change():
        return JSONResponse(
            {
                "error": "usage_change_in_progress",
                "detail": "统计时区变更或日汇总重建正在进行，请稍后重试",
            },
            status_code=409,
        )
    try:
        return await _apply_change_after_lock(
            main, ctx, request, token, entry, entry_ops, is_timezone_change
        )
    finally:
        if is_timezone_change:
            usage_rebuild.release_change()


async def _apply_change_after_lock(
    main,
    ctx: dict,
    request: Request,
    token: str,
    entry: dict,
    entry_ops,
    is_timezone_change: bool,
) -> JSONResponse:
    # 应用前按当前登记库复核密钥可用模型仍存在；期间模型组消失或登记库不可读则整单拒绝，
    # 不写任何状态、不消耗计划令牌。
    if isinstance(entry_ops, list):
        problem = main.catalog_governance_module.validate_key_allowed_models(
            entry_ops, registry_db=main.REGISTRY_DB
        )
        if problem is not None:
            return JSONResponse(
                {"error": "change_document_rejected", "detail": problem, "exit_code": 2},
                status_code=422,
            )
    proposal_id = entry["doc"].get("proposal_id")
    proposal_began = False
    if proposal_id:
        try:
            main.tracking_store.begin_proposal_applying(
                main.ADMIN_DB, proposal_id, actor_id=main._actor_id(ctx),
                now_iso=main.tracking_common.utc_now_iso(),
            )
            proposal_began = True
        except main.tracking_store.TrackingNotFound:
            return JSONResponse(
                {"error": "tracking_proposal_not_found", "detail": f"找不到跟踪提案：{proposal_id}"},
                status_code=404,
            )
        except main.tracking_store.TrackingConflict as exc:
            conflict_body: dict = {"error": exc.code, "detail": str(exc)}
            if exc.status:
                conflict_body["status"] = exc.status
            return JSONResponse(conflict_body, status_code=409)
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(
                {"error": "tracking_not_ready", "detail": "跟踪数据写入失败：" + type(exc).__name__},
                status_code=503,
            )

    # 审计的操作人记真正应用这份计划的已认证账号，而不是预览时的人或固定值。
    entry["doc"]["actor"] = main._actor_id(ctx) or entry["doc"].get("actor") or "admin"
    secret = None
    if isinstance(entry_ops, list) and main.subscription_service.has_subscription_ops(entry_ops):
        code, report, detail = main.subscription_service.apply_change(entry["doc"], main.ADMIN_DB, main.REGISTRY_DB, main.USAGE_DB)
    elif isinstance(entry_ops, list) and main.pricing_service.has_price_ops(entry_ops):
        code, report, detail = main.pricing_service.apply_price_change(entry["doc"], main.ADMIN_DB, main.REGISTRY_DB, main.USAGE_DB)
    else:
        code, report, detail, secret = await main._run_admin(entry["doc"], plan_only=False)
    if code == 0:
        entry["used"] = True
        main._plans.pop(token, None)
        main._used_tokens[token] = entry["expires_at"]
        if isinstance(entry_ops, list):
            await _sync_auth_account_status(main, ctx, request, entry_ops, report)

    reload_info = {"called": False, "ok": None, "detail": None}
    rebuild_info = None
    ip = request.client.host if request.client else "unknown"
    if code == 0 and is_timezone_change:
        from server.system import usage_rebuild

        followup = await usage_rebuild.run_timezone_followup(
            entry["doc"].get("actor") or "admin",
            ip,
            entry["doc"]["change_id"],
            retry=False,
        )
        reload_info = followup["reload"]
        rebuild_info = followup["rebuild"]
    elif code == 0 and report and report.get("reload_required"):
        reload_info = await main._gateway_reload()
        await main._record_reload(
            ip,
            reload_info if reload_info.get("called") else {"ok": False, "detail": "没有调用重载：" + str(reload_info.get("detail"))},
            entry["doc"]["change_id"],
            actor=entry["doc"]["actor"],
        )

    main.logger.info(
        "change.apply ip=%s change_id=%s exit=%s reload=%s",
        ip, entry["doc"]["change_id"], code, reload_info["ok"],
    )
    if code == 0:
        _confirm_layer().record_plan_confirmed(
            request,
            ctx,
            entry.get("confirm") or {},
            entry["doc"]["change_id"],
            reload_ok=reload_info.get("ok") if reload_info.get("called") else None,
        )
    proposal_finished = None
    if proposal_began and proposal_id:
        error_text = None
        if code != 0:
            report_errors = report.get("errors") if isinstance(report, dict) else None
            if report_errors:
                error_text = "；".join(str(item) for item in report_errors)
            elif detail:
                error_text = str(detail)
            else:
                error_text = f"exit_code={code}"
        try:
            proposal_finished = main.tracking_store.finish_proposal_applying(
                main.ADMIN_DB,
                proposal_id,
                success=(code == 0),
                change_id=entry["doc"]["change_id"] if code == 0 else None,
                error=error_text,
                actor_id=main._actor_id(ctx),
                now_iso=main.tracking_common.utc_now_iso(),
            )
        except Exception as exc:  # noqa: BLE001
            main.logger.warning(
                "tracking.proposal finish failed proposal=%s error=%s",
                proposal_id, type(exc).__name__,
            )
    status = {0: 200, 2: 422, 3: 409}.get(code, 500)
    error_detail = detail
    if isinstance(report, dict) and report.get("ok") is False:
        report_errors = report.get("errors")
        if isinstance(report_errors, list) and report_errors:
            error_detail = "；".join(str(item) for item in report_errors)
    error_detail = _identity_failure_reason(detail, report) or error_detail
    response = {
        "change_id": entry["doc"]["change_id"],
        "exit_code": code,
        "report": report,
        "reload": reload_info,
        "detail": error_detail,
    }
    if rebuild_info is not None:
        response["rebuild"] = rebuild_info
    if proposal_finished is not None:
        finished_row = proposal_finished["proposal"]
        response["proposal"] = {
            key: finished_row.get(key)
            for key in (
                "id", "provider_id", "change_type", "logical_key", "status",
                "effective_from", "effective_to", "applied_change_id",
                "decision_reason", "updated_at",
            )
        }
    # 明文只在这一个响应里出现一次，放在与 report 并列的顶层：前端的通用确认框会把 report 留在状态里
    if code == 0 and secret:
        response["secret"] = secret
    return JSONResponse(response, status_code=status)
