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


# ─── #481 / COO 2026-01-02 新规（选项 A）：受限角色可见审计行范围外标识隐藏/脱敏 ───


def _entry_org_ids(entry: dict) -> set[str]:
    """审计条目归属的组织编号：组织操作 id、成员操作 user@org、organization_id 列、diff 与快照。"""
    found: set[str] = set()

    def add(value) -> None:
        if isinstance(value, (list, tuple)):
            for item in value:
                add(item)
        elif value is not None and str(value).strip():
            found.add(str(value).strip())

    op = str(entry.get("op") or "")
    raw_id = str(entry.get("id") or "")
    if "@" in raw_id:
        tail = raw_id.rsplit("@", 1)[1]
        if tail:
            add(tail)
    elif op.startswith("org.") and raw_id:
        add(raw_id)
    for key in ("organization_id", "org_id"):
        add(entry.get(key))
    snapshot = entry.get("snapshot")
    if isinstance(snapshot, dict):
        add(snapshot.get("id"))
        add(snapshot.get("organization_id"))
    for key in ("before", "after"):
        row = entry.get(key)
        if isinstance(row, dict):
            add(row.get("organization_id"))
            add(row.get("org_id"))
    diff = entry.get("diff")
    if isinstance(diff, dict):
        for field in ("organization_id", "org_id"):
            pair = diff.get(field)
            if isinstance(pair, (list, tuple)):
                for value in pair:
                    add(value)
    return found


def _entry_visible_for_scope(main, scope: dict, entry, out_orgs: set[str]) -> bool:
    """条目是否只属于绑定组织范围：有归属组织时全部可见才保留；无归属时按载荷是否含范围外组织编号判断。"""
    if not isinstance(entry, dict):
        return True
    orgs = _entry_org_ids(entry)
    if orgs:
        return all(main.bindings_module.can_see_org(scope, oid) for oid in orgs)
    try:
        text = json.dumps(entry, ensure_ascii=False)
    except (TypeError, ValueError):
        text = str(entry)
    return not any(oid and str(oid) in text for oid in out_orgs)


def _out_of_scope_identifiers(main, org_ids: list[str]) -> list[str] | None:
    """按身份库解析范围外组织的可识别标识；读不了返回 None（调用方整体替换自由文本）。

    只读取展示/可识别列，不读哈希、密文与元数据；标识按最长优先排列，避免部分替换残留。
    """
    if not org_ids:
        return []
    if not main.KEYS_DB or not Path(main.KEYS_DB).exists():
        return None
    identifiers: set[str] = {str(oid) for oid in org_ids if oid}

    def add(value) -> None:
        if value is None:
            return
        text = str(value).strip()
        if len(text) >= 2:
            identifiers.add(text)

    placeholders = ",".join("?" for _ in org_ids)
    try:
        conn = sqlite3.connect(f"file:{main.KEYS_DB}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            org_cols = main._optional_columns(
                conn, "organizations", ("name", "cost_center", "contact_name", "contact_email")
            )
            if org_cols:
                sql = f"SELECT {', '.join(org_cols)} FROM organizations WHERE id IN ({placeholders})"
                for row in conn.execute(sql, org_ids).fetchall():
                    for column in org_cols:
                        add(row[column])
            team_cols = main._optional_columns(conn, "teams", ("id", "organization_id", "name", "team_alias"))
            teams_ready = "id" in team_cols and "organization_id" in team_cols
            if teams_ready:
                sql = (
                    f"SELECT {', '.join(team_cols)} FROM teams "
                    f"WHERE organization_id IN ({placeholders})"
                )
                for row in conn.execute(sql, org_ids).fetchall():
                    add(row["id"])
                    for column in ("name", "team_alias"):
                        if column in team_cols:
                            add(row[column])
            project_cols = main._optional_columns(
                conn, "projects", ("id", "team_id", "project_alias", "name")
            )
            if teams_ready and "id" in project_cols and "team_id" in project_cols:
                pcols = ", ".join(f"p.{column}" for column in project_cols)
                sql = (
                    f"SELECT {pcols} FROM projects p JOIN teams t ON t.id = p.team_id "
                    f"WHERE t.organization_id IN ({placeholders})"
                )
                for row in conn.execute(sql, org_ids).fetchall():
                    for column in project_cols:
                        add(row[column])
            key_cols = main._optional_columns(
                conn, "virtual_keys", ("id", "key_prefix", "key_alias", "organization_id", "team_id")
            )
            if "id" in key_cols and ("organization_id" in key_cols or ("team_id" in key_cols and teams_ready)):
                kcols = ", ".join(f"k.{column}" for column in key_cols)
                if "organization_id" in key_cols and "team_id" in key_cols and teams_ready:
                    sql = (
                        f"SELECT {kcols} FROM virtual_keys k LEFT JOIN teams t ON t.id = k.team_id "
                        f"WHERE COALESCE(k.organization_id, t.organization_id) IN ({placeholders})"
                    )
                elif "organization_id" in key_cols:
                    sql = f"SELECT {kcols} FROM virtual_keys k WHERE k.organization_id IN ({placeholders})"
                else:
                    sql = (
                        f"SELECT {kcols} FROM virtual_keys k JOIN teams t ON t.id = k.team_id "
                        f"WHERE t.organization_id IN ({placeholders})"
                    )
                for row in conn.execute(sql, org_ids).fetchall():
                    for column in ("id", "key_prefix", "key_alias"):
                        if column in key_cols:
                            add(row[column])
            member_cols = main._optional_columns(
                conn, "organization_memberships", ("user_id", "organization_id")
            )
            if "user_id" in member_cols and "organization_id" in member_cols:
                user_cols = main._optional_columns(conn, "users", ("id", "login_name", "display_name"))
                if "id" in user_cols:
                    select_cols = ["m.user_id"] + [
                        f"u.{column}" for column in user_cols if column != "id"
                    ]
                    sql = (
                        f"SELECT {', '.join(select_cols)} FROM organization_memberships m "
                        f"LEFT JOIN users u ON u.id = m.user_id "
                        f"WHERE m.organization_id IN ({placeholders})"
                    )
                    for row in conn.execute(sql, org_ids).fetchall():
                        add(row["user_id"])
                        for column in ("login_name", "display_name"):
                            if column in user_cols:
                                add(row[column])
                else:
                    sql = (
                        f"SELECT m.user_id FROM organization_memberships m "
                        f"WHERE m.organization_id IN ({placeholders})"
                    )
                    for row in conn.execute(sql, org_ids).fetchall():
                        add(row["user_id"])
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return sorted(identifiers, key=len, reverse=True)


def _mask_free_text(detail: str, identifiers: list[str] | None) -> str:
    """范围外标识自由文本脱敏：最长优先替换为固定占位；无法解析或仍有残留时整体替换为固定摘要。"""
    if not detail:
        return detail
    if identifiers is None:
        return "涉及可见范围外组织的内容已隐藏"
    masked = detail
    for needle in identifiers:
        if needle in masked:
            masked = masked.replace(needle, "[已隐藏]")
    return masked


def restrict_changes_for_scope(main, scope: dict, rows: list[dict]) -> list[dict]:
    """绑定组织管理员可见审计行：保留行可见性与计数，隐藏/脱敏范围外组织标识（#481 选项 A）。"""
    if not isinstance(scope, dict) or scope.get("unrestricted") or scope.get("invalid"):
        return rows
    org_ids = scope.get("org_ids") or ([scope["org_id"]] if scope.get("org_id") else [])
    if not org_ids:
        return []
    visible: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        row_scope = row.get("scope")
        if not isinstance(row_scope, list) or not any(oid in row_scope for oid in org_ids):
            continue
        original_scope = list(row_scope)
        visible_scope = [oid for oid in original_scope if main.bindings_module.can_see_org(scope, oid)]
        out_orgs = {oid for oid in original_scope if not main.bindings_module.can_see_org(scope, oid)}
        ops = row.get("ops") if isinstance(row.get("ops"), list) else []
        changes = row.get("changes") if isinstance(row.get("changes"), list) else []
        for entry in [*ops, *changes]:
            if isinstance(entry, dict):
                for oid in _entry_org_ids(entry):
                    if not main.bindings_module.can_see_org(scope, oid):
                        out_orgs.add(oid)
        if out_orgs:
            row["scope"] = visible_scope
            if isinstance(row.get("ops"), list):
                row["ops"] = [entry for entry in ops if _entry_visible_for_scope(main, scope, entry, out_orgs)]
            if isinstance(row.get("changes"), list):
                row["changes"] = [
                    entry for entry in changes if _entry_visible_for_scope(main, scope, entry, out_orgs)
                ]
            identifiers = _out_of_scope_identifiers(main, sorted(out_orgs))
            detail = row.get("detail")
            if isinstance(detail, str) and detail:
                row["detail"] = _mask_free_text(detail, identifiers)
        visible.append(row)
    return visible
