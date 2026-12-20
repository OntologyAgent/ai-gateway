"""数据范围（M14.5 绑定退场后改为组织成员关系 + 团队关系）。

- 内部固定角色（platform_admin / ops / cost_admin / internal_readonly）看全量。
- 组织角色不再读写旧的 admin_account_bindings：启用中的 organization_memberships
  （且所属组织启用）决定可看的组织；org_admin 看整组织，org_member 若已加入团队则
  收窄到所在团队的项目，否则看整组织。
- 不再有独立绑定写接口；成员关系由 admin_apply 的 org.member.upsert/remove 维护。
- 查不到成员关系、组织全部停用或身份库不可读都按无权限（失败关闭）。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

ORG_ROLES = ("org_admin", "org_member")
INTERNAL_ROLES = ("platform_admin", "ops", "cost_admin", "internal_readonly")


def _keys_conn(keys_db: str | None) -> sqlite3.Connection | None:
    if not keys_db or not Path(keys_db).exists():
        return None
    conn = sqlite3.connect("file:" + keys_db + "?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def _read_memberships(main: Any, account_id: str | None) -> list[dict[str, str]]:
    """启用中的组织成员关系（要求组织也启用）。缺表/读不了返回空列表（失败关闭）。"""
    if not account_id:
        return []
    try:
        conn = _keys_conn(main.KEYS_DB)
    except sqlite3.Error:
        return []
    if conn is None:
        return []
    try:
        if not (_table_exists(conn, "organization_memberships") and _table_exists(conn, "organizations")):
            return []
        rows = conn.execute(
            "SELECT m.organization_id, m.user_role FROM organization_memberships m "
            "JOIN organizations o ON o.id = m.organization_id "
            "WHERE m.user_id = ? AND m.enabled = 1 AND o.enabled = 1 "
            "ORDER BY m.organization_id",
            (account_id,),
        ).fetchall()
        return [
            {"organization_id": str(row["organization_id"]), "role": str(row["user_role"])}
            for row in rows
            if row["user_role"] in ORG_ROLES
        ]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def derived_org_role(main: Any, account_id: str | None) -> str | None:
    """外部账号没有平台角色时，从启用中的组织成员关系推出 org_admin / org_member。"""
    rows = _read_memberships(main, account_id)
    if not rows:
        return None
    if any(row["role"] == "org_admin" for row in rows):
        return "org_admin"
    return "org_member"


def _team_scoped_projects(main: Any, account_id: str, org_ids: list[str]) -> list[str] | None:
    """org_member 加入过团队时，读取范围收窄到这些团队的项目；没加入团队返回 None（整组织）。"""
    try:
        conn = _keys_conn(main.KEYS_DB)
    except sqlite3.Error:
        return []
    if conn is None:
        return []
    try:
        needed = ("team_memberships", "teams", "projects")
        if not all(_table_exists(conn, table) for table in needed):
            return None
        has_any_team = conn.execute(
            "SELECT 1 FROM team_memberships WHERE user_id = ? AND enabled = 1 LIMIT 1", (account_id,)
        ).fetchone()
        if has_any_team is None:
            return None
        if not org_ids:
            return []
        placeholders = ",".join("?" for _ in org_ids)
        rows = conn.execute(
            "SELECT DISTINCT p.id FROM team_memberships tm "
            "JOIN teams t ON t.id = tm.team_id "
            "JOIN projects p ON p.team_id = t.id "
            f"WHERE tm.user_id = ? AND tm.enabled = 1 AND t.enabled = 1 AND p.enabled = 1 "
            f"AND t.organization_id IN ({placeholders}) ORDER BY p.id",
            (account_id, *org_ids),
        ).fetchall()
        return [str(row["id"]) for row in rows]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _admin_team_ids(main: Any, account_id: str | None, org_ids: list[str]) -> list[str]:
    """当前账号在绑定组织内担任管理员（team_memberships.role=admin）的启用团队。"""
    if not account_id or not org_ids:
        return []
    try:
        conn = _keys_conn(main.KEYS_DB)
    except sqlite3.Error:
        return []
    if conn is None:
        return []
    try:
        if not (_table_exists(conn, "team_memberships") and _table_exists(conn, "teams")):
            return []
        placeholders = ",".join("?" for _ in org_ids)
        rows = conn.execute(
            "SELECT DISTINCT tm.team_id FROM team_memberships tm "
            "JOIN teams t ON t.id = tm.team_id "
            "WHERE tm.user_id = ? AND tm.role = 'admin' AND tm.enabled = 1 AND t.enabled = 1 "
            f"AND t.organization_id IN ({placeholders}) ORDER BY tm.team_id",
            (account_id, *org_ids),
        ).fetchall()
        return [str(row["team_id"]) for row in rows]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def scope_for_ctx(main: Any, ctx: dict | None) -> dict[str, Any]:
    """当前请求的数据范围。

    内部固定角色返回 {"unrestricted": True}；组织角色按启用中的组织成员关系返回
    org_ids 与（org_member 加入团队时的）项目范围；无有效成员关系返回 {"invalid": True}。
    """
    if ctx is None:
        return {"invalid": True}
    account_id = ctx.get("account_id")
    try:
        role = main._role_of(account_id)
    except Exception:
        role = None
    if role in INTERNAL_ROLES:
        return {"unrestricted": True}
    if role not in ORG_ROLES:
        return {"invalid": True, "reason": "no_role"}
    rows = _read_memberships(main, account_id)
    if not rows:
        return {"invalid": True, "reason": "no_binding"}
    org_ids = sorted({row["organization_id"] for row in rows})
    effective_role = "org_admin" if any(row["role"] == "org_admin" for row in rows) else "org_member"
    projects = None
    if effective_role == "org_member":
        projects = _team_scoped_projects(main, str(account_id), org_ids)
    return {
        "unrestricted": False,
        "org_id": org_ids[0],
        "org_ids": org_ids,
        "projects": projects,
        "scope_kind": "project" if projects is not None else "org",
        "role": effective_role,
        "memberships": rows,
        "admin_team_ids": _admin_team_ids(main, str(account_id), org_ids),
    }


def effective_binding(main: Any, account_id: str | None) -> dict[str, Any] | None:
    scope = scope_for_ctx(main, {"account_id": account_id})
    if scope.get("unrestricted") or scope.get("invalid"):
        return None
    org_ids = list(scope.get("org_ids") or [])
    projects = scope.get("projects")
    return {
        "account_id": account_id,
        "org_id": org_ids[0] if org_ids else None,
        "org_ids": org_ids,
        "scope_kind": scope.get("scope_kind"),
        "project_ids": list(projects or []),
        "role": scope.get("role"),
        "valid": True,
    }


def bound_ok(main: Any, account_id: str | None) -> bool:
    if not account_id:
        return False
    scope = scope_for_ctx(main, {"account_id": account_id})
    if scope.get("unrestricted"):
        return True
    return not scope.get("invalid") and bool(scope.get("org_ids") or scope.get("org_id"))


def scope_filters(scope: dict[str, Any]) -> dict[str, Any]:
    """转成 usage_summary 过滤条件；invalid 用不存在的组织保证零行。"""
    if scope.get("unrestricted"):
        return {}
    org_ids = list(scope.get("org_ids") or [])
    if not org_ids and scope.get("org_id"):
        org_ids = [str(scope["org_id"])]
    if scope.get("invalid") or not org_ids:
        return {"org": "__no_permission__"}
    filters: dict[str, Any] = {"org": org_ids[0] if len(org_ids) == 1 else org_ids}
    if scope.get("projects") is not None:
        projects = list(scope.get("projects") or [])
        filters["project"] = projects if projects else ["__no_permission__"]
    return filters


def can_see_org(scope: dict[str, Any], org_id: str | None) -> bool:
    if scope.get("unrestricted"):
        return True
    if scope.get("invalid") or not org_id:
        return False
    org_ids = scope.get("org_ids")
    if org_ids:
        return org_id in org_ids
    return bool(scope.get("org_id")) and org_id == scope.get("org_id")


def can_see_project(scope: dict[str, Any], project_id: str | None) -> bool:
    if scope.get("unrestricted"):
        return True
    if scope.get("invalid") or not (scope.get("org_id") or scope.get("org_ids")):
        return False
    if scope.get("projects") is None:
        return True
    return project_id in (scope.get("projects") or [])
