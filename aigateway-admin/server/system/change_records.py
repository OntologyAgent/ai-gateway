"""变更记录读取：登记库 admin_changes 与管理库权限/计价/跟踪生命周期审计合并投影。

从 main.py 迁出；配置与审计源经 server.main 动态解析，保持 main.ADMIN_DB / REGISTRY_DB 与 pricing_service patch 点。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fastapi.responses import JSONResponse

CHANGE_CATEGORIES = ("config", "key", "quota", "price", "permission", "reload")


def _main():
    from server import main

    return main


def _changes_legacy(limit: int) -> list[dict] | JSONResponse:
    """审计表还没有 M9.1 那几列时用：只读旧列，新字段由调用方补默认值。"""
    main = _main()
    try:
        conn = sqlite3.connect(f"file:{main.REGISTRY_DB}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            return [
                dict(r)
                for r in conn.execute(
                    """SELECT change_id, ts, actor, source_ip, reason, result, ops_json
                       FROM admin_changes ORDER BY ts DESC, rowid DESC LIMIT ?""",
                    (limit,),
                ).fetchall()
            ]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return JSONResponse({"error": "registry_unreadable", "detail": str(exc)}, status_code=503)


def _load_changes(limit: int, category: str | None, audit_filter: str | None) -> list[dict] | JSONResponse:
    """合并读取变更记录（登记库 admin_changes + 管理库权限审计投影），供 /api/changes 与对话读工具共用。"""
    main = _main()
    if not main.REGISTRY_DB or not Path(main.REGISTRY_DB).exists():
        return JSONResponse({"error": "registry_not_configured"}, status_code=503)
    limit = max(1, min(int(limit), 200))
    wanted = (category or "").strip() or None
    if wanted is not None and wanted not in CHANGE_CATEGORIES:
        return JSONResponse({"error": "invalid_category", "detail": "未知的审计分类"}, status_code=422)

    try:
        conn = sqlite3.connect(f"file:{main.REGISTRY_DB}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            rows = [
                dict(r)
                for r in conn.execute(
                    """SELECT change_id, ts, actor, source_ip, reason, result, ops_json,
                              category, scope, detail, changes_json
                       FROM admin_changes ORDER BY ts DESC, rowid DESC LIMIT ?""",
                    (limit,),
                ).fetchall()
            ]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        if "no such table" in str(exc):
            rows = []
        elif "no such column" not in str(exc):
            return JSONResponse({"error": "registry_unreadable", "detail": str(exc)}, status_code=503)
        else:
            rows = _changes_legacy(limit)
            if isinstance(rows, JSONResponse):
                return rows

    for row in rows:
        try:
            row["ops"] = json.loads(row.pop("ops_json") or "[]")
        except ValueError:
            row["ops"] = []
        scope = row.get("scope")
        row["scope"] = None if scope is None else [item for item in scope.split(",") if item]
        try:
            row["changes"] = json.loads(row.pop("changes_json", "") or "[]")
        except ValueError:
            row["changes"] = []
        row.setdefault("category", "config")
        row.setdefault("detail", "")
        row["source"] = "admin_changes"
    if audit_filter == "config":
        rows = [r for r in rows if r.get("category") in ("config", "reload")]
    elif audit_filter == "price_quota":
        rows = [r for r in rows if r.get("category") in ("price", "quota")]
    if wanted is not None:
        rows = [r for r in rows if r.get("category") == wanted]
    if wanted in (None, "permission") and audit_filter is None:
        rows.extend(main.permission_changes(main.ADMIN_DB, limit=limit))
    if wanted in (None, "price") and audit_filter in (None, "price_quota"):
        rows.extend(main.pricing_service.pricing_changes(main.ADMIN_DB, limit=limit))
    # M15.11：跟踪提案生命周期（发现/合并/编辑/忽略/驳回/确认中/已生效/失败）投影进变更记录
    if audit_filter is not False:
        try:
            from server.tracking import store as tracking_store

            tracking_rows = tracking_store.tracking_changes(main.ADMIN_DB, limit=limit)
        except Exception:  # noqa: BLE001
            tracking_rows = []
        if audit_filter == "config":
            tracking_rows = [r for r in tracking_rows if r.get("category") in ("config", "reload")]
        elif audit_filter == "price_quota":
            tracking_rows = [r for r in tracking_rows if r.get("category") in ("price", "quota")]
        if wanted is not None:
            tracking_rows = [r for r in tracking_rows if r.get("category") == wanted]
        rows.extend(tracking_rows)
    # #235：统一确认审计 write_confirmed 的只读投影，遵守同一套分类与 audit_filter
    if audit_filter is not False:
        from server.system.write_confirm import write_confirm_changes

        confirm_rows = write_confirm_changes(main.ADMIN_DB, limit=limit)
        if audit_filter == "config":
            confirm_rows = [r for r in confirm_rows if r.get("category") in ("config", "reload")]
        elif audit_filter == "price_quota":
            confirm_rows = [r for r in confirm_rows if r.get("category") in ("price", "quota")]
        if wanted is not None:
            confirm_rows = [r for r in confirm_rows if r.get("category") == wanted]
        rows.extend(confirm_rows)
    rows.sort(key=lambda r: str(r.get("ts") or ""), reverse=True)
    return rows[:limit]
