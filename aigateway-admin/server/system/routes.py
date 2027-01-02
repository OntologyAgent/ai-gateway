"""系统配置 / 备份 / 统计时区 / 变更记录路由（从 main.py 迁出的 5 条 APIRouter 路由）。

配置（ADMIN_DB / REGISTRY_DB / KEYS_DB / USAGE_DB / BACKUP_DIRS / GATEWAY_* / PLAN_TTL_SECONDS /
COOKIE_SECURE）、助手（_redact / _load_changes / _session / _role_of / scan_backup_dirs /
build_backup_args / usage_summary 助手）与 logger 经 server.main 动态解析。
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from server.system import write_confirm as confirm_layer

router = APIRouter()


def _main():
    from server import main

    return main


@router.get("/api/changes")
async def changes(request: Request, limit: int = 50, category: str | None = None) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    role = main._role_of(ctx.get("account_id"))
    bound = False
    scope = None
    if role in ("org_admin", "org_member"):
        from server import main as main_module
        from server.auth import bindings as bindings

        bound = bindings.bound_ok(main_module, ctx.get("account_id"))
        scope = bindings.scope_for_ctx(main_module, ctx)
    audit_decision = main.evaluate(role, "audit.read", bound=bound)
    if not audit_decision.allowed:
        return main._forbidden("audit.read", reason=audit_decision.reason)
    result = main._load_changes(limit, category, audit_decision.audit_filter)
    if isinstance(result, JSONResponse):
        return result
    if scope is not None:
        from server.system.change_records import mask_changes_for_scope, restrict_changes_for_scope

        mask_scope = scope
        if scope.get("admin_org_ids") is not None:
            visible_orgs = [str(org_id) for org_id in (scope.get("admin_org_ids") or [])]
            mask_scope = {
                **scope,
                "org_ids": visible_orgs,
                "org_id": visible_orgs[0] if visible_orgs else None,
            }
        # #481 选项 A：先按可见范围隐藏范围外组织/成员条目与自由文本；
        # #143 K6：再按可见范围清空范围外团队/项目/密钥等归属标识（含历史不一致快照）。
        result = restrict_changes_for_scope(main, mask_scope, result)
        result = mask_changes_for_scope(main, mask_scope, result)
    return JSONResponse({"changes": result, "sampled_at": main._now_iso()})


@router.get("/api/system/config")
async def system_config(request: Request) -> JSONResponse:
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    return JSONResponse(
        main._redact(
            {
                "gateway_base_url": main.GATEWAY_BASE_URL,
                "gateway_public_url": main.GATEWAY_PUBLIC_URL,
                "gateway_admin_token_configured": bool(main.GATEWAY_ADMIN_TOKEN),
                "admin_db": {"configured": bool(main.ADMIN_DB), "path": main.ADMIN_DB or None},
                "apply_binary": {"configured": bool(main.GATEWAY_BIN), "path": main.GATEWAY_BIN or None},
                "registry_db": {"configured": bool(main.REGISTRY_DB), "path": main.REGISTRY_DB or None},
                "keys_db": {"configured": bool(main.KEYS_DB), "path": main.KEYS_DB or None},
                "usage_db": {"configured": bool(main.USAGE_DB), "path": main.USAGE_DB or None},
                "backup_dirs": [str(directory) for directory in main.BACKUP_DIRS],
                "session_idle_ttl_seconds": main.session_idle_ttl_seconds(),
                "session_max_ttl_seconds": main.session_max_ttl_seconds(),
                "max_sessions_per_account": main.max_sessions_per_account(),
                "plan_ttl_seconds": main.PLAN_TTL_SECONDS,
                "cookie_secure": main.COOKIE_SECURE,
            }
        )
    )


@router.get("/api/system/backups")
async def system_backups(request: Request) -> JSONResponse:
    """最近的数据库备份清单（只读扫描备份目录，不读快照内容）。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    return JSONResponse({"sampled_at": main._now_iso(), **main.scan_backup_dirs(main.BACKUP_DIRS)})


@router.post("/api/system/backups")
async def create_system_backup(request: Request) -> JSONResponse:
    """立即备份：调网关二进制的 admin backup，由它落快照；写操作需要 ops.run。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    from server.chat.form_gate import form_validation_error

    invalid = form_validation_error("backup", {})
    if invalid is not None:
        return invalid
    if not main.GATEWAY_BIN:
        return JSONResponse(
            {"error": "apply_binary_not_configured", "detail": "管理面没有配置网关写入二进制"}, status_code=503
        )
    if not any((main.REGISTRY_DB, main.KEYS_DB, main.USAGE_DB, main.ADMIN_DB)):
        return JSONResponse(
            {"error": "backup_no_databases", "detail": "没有配置任何要备份的数据库"}, status_code=503
        )
    confirm_entry, denied = confirm_layer.confirm_gate(request, "backup", "backups", {})
    if denied is not None:
        return denied
    args = main.build_backup_args(
        main.GATEWAY_BIN,
        main.BACKUP_DIRS,
        registry=main.REGISTRY_DB,
        keys=main.KEYS_DB,
        usage=main.USAGE_DB,
        admin_db=main.ADMIN_DB,
    )

    def run() -> subprocess.CompletedProcess:
        return subprocess.run(args, capture_output=True, text=True, timeout=120)

    try:
        proc = await asyncio.to_thread(run)
    except (OSError, subprocess.SubprocessError) as exc:
        main.logger.warning("admin backup spawn failed: %s", type(exc).__name__)
        return JSONResponse(
            {"error": "backup_failed", "detail": type(exc).__name__}, status_code=503
        )
    text = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    try:
        report = json.loads(text) if text else None
    except ValueError:
        report = None
    if proc.returncode == 0 and isinstance(report, dict) and report.get("ok"):
        main.logger.info(
            "system.backup ok bundle=%s dirs=%d",
            report.get("bundle"),
            len(report.get("dirs") or []),
        )
        confirm_layer.record_write_confirmed(
            request, confirm_entry, execution_ref=str(report.get("bundle") or "backups"),
        )
        return JSONResponse({"ok": True, "exit_code": 0, "report": report})
    detail = (report or {}).get("error") or stderr[:400] or "备份失败"
    main.logger.warning("system.backup failed code=%s", proc.returncode)
    status = 422 if proc.returncode == 2 else 500
    return JSONResponse(
        {
            "error": "backup_failed",
            "detail": detail,
            "exit_code": proc.returncode,
            "report": report,
        },
        status_code=status,
    )


@router.get("/api/system/usage-health")
async def system_usage_health(request: Request) -> JSONResponse:
    """用量通道健康与容量（M0.6 / M13.4）：网关队列/丢弃/写库指标 + 本地用量库大小与重建时间。

    网关不可达或未配置令牌时仍返回 200，并把降级原因放在 `gateway` 里，方便页面同时展示本地库信息。
    """
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    gateway: dict = {"ok": False, "kind": "disabled", "detail": "管理面未配置网关管理令牌"}
    if main.GATEWAY_ADMIN_TOKEN:
        try:
            async with main._gateway_client(5.0) as client:
                upstream = await client.get(
                    f"{main.GATEWAY_BASE_URL}/admin/usage-health",
                    headers={
                        "Authorization": f"Bearer {main.GATEWAY_ADMIN_TOKEN}",
                        "Accept": "application/json",
                    },
                )
            if upstream.status_code == 200:
                try:
                    gateway = main.normalize_gateway_health(upstream.json())
                except ValueError:
                    gateway = {"ok": False, "kind": "error", "detail": "网关返回的不是 JSON"}
            elif upstream.status_code == 404:
                gateway = {"ok": False, "kind": "disabled", "detail": "网关管理接口未开启（GATEWAY_ADMIN_TOKEN 未配置）"}
            else:
                gateway = {"ok": False, "kind": "error", "detail": f"网关返回 HTTP {upstream.status_code}"}
        except httpx.HTTPError as exc:
            gateway = {"ok": False, "kind": "unreachable", "detail": f"网关不可达（{type(exc).__name__}）"}
    return JSONResponse(
        {
            "sampled_at": main._now_iso(),
            "gateway": gateway,
            "usage_db": main.usage_db_health(main.USAGE_DB),
        }
    )


@router.get("/api/system/usage-timezone")
async def system_usage_timezone(request: Request) -> JSONResponse:
    """统计时区设置：当前配置、日汇总实际生成的偏移、是否需要重载并重算。"""
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    raw = main.registry_day_offset_raw(main.REGISTRY_DB)
    offset = main.reporting_offset_minutes(main.REGISTRY_DB)
    stored = main.stored_day_offset(main.USAGE_DB)
    usage_ready = bool(main.USAGE_DB and Path(main.USAGE_DB).exists())
    # 老库没有 usage_meta 时查询层按 UTC（0）处理，这里保持同一口径，不误报「待重算」
    effective_stored = stored if stored is not None else 0
    from server.system import usage_rebuild

    return JSONResponse(
        {
            "key": main.DAY_OFFSET_KEY,
            "value": main.normalize_offset(offset),
            "offset_minutes": offset,
            "label": main.offset_label(offset),
            "config_valid": raw is None or main.parse_offset_minutes(raw) is not None,
            "stored_offset_minutes": stored,
            "stored_label": main.offset_label(effective_stored),
            "usage_db_configured": usage_ready,
            "rebuild_required": bool(usage_ready and effective_stored != offset),
            "rebuilding": usage_rebuild.is_rebuilding(),
        }
    )


@router.post("/api/system/usage-rebuild")
async def system_usage_rebuild(request: Request) -> JSONResponse:
    """重试重建用量日汇总：先幂等重载网关，再按当前统计时区全量重建；页面与对话共用。"""
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    if not main.GATEWAY_BIN:
        return JSONResponse(
            {"error": "apply_binary_not_configured", "detail": "管理面没有配置网关写入二进制"},
            status_code=503,
        )
    if not main.REGISTRY_DB:
        return JSONResponse(
            {"error": "registry_not_configured", "detail": "管理面没有配置登记库"},
            status_code=503,
        )
    if not main.USAGE_DB:
        return JSONResponse(
            {"error": "usage_db_not_configured", "detail": "管理面没有配置用量库"},
            status_code=503,
        )
    from server.system import usage_rebuild

    if not await usage_rebuild.try_acquire_change():
        return JSONResponse(
            {
                "error": "usage_change_in_progress",
                "detail": "统计时区变更或日汇总重建正在进行，请稍后重试",
            },
            status_code=409,
        )
    try:
        actor = main._actor_id(ctx) or "admin"
        ip = request.client.host if request.client else "unknown"
        followup = await usage_rebuild.run_timezone_followup(actor, ip, None, retry=True)
    finally:
        usage_rebuild.release_change()
    reload_info = followup["reload"]
    rebuild = followup["rebuild"]
    ok = bool(reload_info.get("ok") is True and rebuild.get("ok") is True)
    body: dict = {"ok": ok, "reload": reload_info, "rebuild": rebuild}
    if not ok:
        body["error"] = "usage_rebuild_failed"
        body["detail"] = rebuild.get("detail") or reload_info.get("detail") or "重建失败"
    return JSONResponse(body)
