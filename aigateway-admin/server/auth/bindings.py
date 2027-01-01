"""数据范围（M14.5 绑定退场后改为组织成员关系 + 团队关系）。

- 内部固定角色（platform_admin / ops / cost_admin / internal_readonly）看全量。
- 受绑定范围角色（org_admin / org_member / internal_member）不再读写旧的
  admin_account_bindings：启用中的 organization_memberships（且所属组织启用）决定
  可看的组织；org_admin 看整组织，org_member 与 internal_member 若已加入团队则收窄到
  所在团队的项目，否则看整组织。internal_member 是最小权限角色，绝不能并入不受限集合。
- 不再有独立绑定写接口；成员关系由 admin_apply 的 org.member.upsert/remove 维护。
- 查不到成员关系、组织全部停用或身份库不可读都按无权限（失败关闭）。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

ORG_ROLES = ("org_admin", "org_member")
# 受绑定范围约束的角色：写成全局角色但按组织/团队成员关系裁剪，缺关系失败关闭。
BOUND_ROLES = ("org_admin", "org_member", "internal_member")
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


def _stored_global_role(main: Any, account_id: str | None) -> str | None:
    """读管理库保存的全局角色（只读、失败返回 None）；用于避免把 internal_member 改推成组织角色。"""
    if not account_id:
        return None
    db = getattr(main, "ADMIN_DB", "") or ""
    if not db or not Path(db).exists():
        return None
    try:
        conn = sqlite3.connect("file:" + db + "?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return None
    try:
        if not _table_exists(conn, "admin_account_roles"):
            return None
        row = conn.execute(
            "SELECT role FROM admin_account_roles WHERE account_id = ?", (account_id,)
        ).fetchone()
        return str(row["role"]) if row and row["role"] is not None else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def derived_org_role(main: Any, account_id: str | None) -> str | None:
    """外部账号没有平台角色时，从启用中的组织成员关系推出 org_admin / org_member。

    已保存全局角色 internal_member 的账号不推出组织角色：它按绑定范围读取，但保持
    internal_member 的最小权限语义（不能因为组织成员关系是 org_admin 而被提升）。
    """
    if _stored_global_role(main, account_id) == "internal_member":
        return None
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


def _display_scoped_projects(
    main: Any, account_id: str, org_ids: list[str], effective_role: str
) -> list[str]:
    """项目展示范围：启用团队下本账号可见的项目（启用与停用都收），失败关闭返回空列表。

    只用于项目列表、项目详情、团队/组织详情内嵌项目与启用入口的可见性；
    `_team_scoped_projects` 与用量/配额/密钥/计费范围保持只收启用项目，不随展示放宽。
    """
    try:
        conn = _keys_conn(main.KEYS_DB)
    except sqlite3.Error:
        return []
    if conn is None:
        return []
    try:
        if not all(_table_exists(conn, table) for table in ("teams", "projects")):
            return []
        if not org_ids:
            return []
        placeholders = ",".join("?" for _ in org_ids)
        org_filter = f"t.enabled = 1 AND t.organization_id IN ({placeholders})"
        if effective_role == "org_admin" or not _table_exists(conn, "team_memberships"):
            rows = conn.execute(
                "SELECT DISTINCT p.id FROM teams t JOIN projects p ON p.team_id = t.id "
                f"WHERE {org_filter} ORDER BY p.id",
                org_ids,
            ).fetchall()
            return [str(row["id"]) for row in rows]
        has_any_team = conn.execute(
            "SELECT 1 FROM team_memberships WHERE user_id = ? AND enabled = 1 LIMIT 1",
            (account_id,),
        ).fetchone()
        if has_any_team is None:
            rows = conn.execute(
                "SELECT DISTINCT p.id FROM teams t JOIN projects p ON p.team_id = t.id "
                f"WHERE {org_filter} ORDER BY p.id",
                org_ids,
            ).fetchall()
            return [str(row["id"]) for row in rows]
        rows = conn.execute(
            "SELECT DISTINCT p.id FROM team_memberships tm "
            "JOIN teams t ON t.id = tm.team_id "
            "JOIN projects p ON p.team_id = t.id "
            f"WHERE tm.user_id = ? AND tm.enabled = 1 AND {org_filter} ORDER BY p.id",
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


def is_team_admin(main: Any, account_id: str | None, team_id: str | None) -> bool:
    """账号是否是给定启用团队的启用团队管理员（失败关闭）。

    只承认 team_memberships.role='admin' 且 enabled=1、团队启用；团队挂组织时还要求
    该账号在对应组织有启用的成员关系且组织启用。独立团队（organization_id 为空）不要求
    组织关系。缺表、读库失败或任意字段不满足一律返回 False。
    """
    if not account_id or not team_id:
        return False
    try:
        conn = _keys_conn(main.KEYS_DB)
    except sqlite3.Error:
        return False
    if conn is None:
        return False
    try:
        if not (_table_exists(conn, "team_memberships") and _table_exists(conn, "teams")):
            return False
        row = conn.execute(
            "SELECT tm.role AS role, tm.enabled AS member_enabled, "
            "t.enabled AS team_enabled, t.organization_id AS organization_id "
            "FROM team_memberships tm JOIN teams t ON t.id = tm.team_id "
            "WHERE tm.team_id = ? AND tm.user_id = ?",
            (team_id, account_id),
        ).fetchone()
        if row is None:
            return False
        if str(row["role"]) != "admin" or not bool(row["member_enabled"]) or not bool(row["team_enabled"]):
            return False
        org_id = row["organization_id"]
        if not org_id:
            return True
        if not (_table_exists(conn, "organization_memberships") and _table_exists(conn, "organizations")):
            return False
        org_row = conn.execute(
            "SELECT m.enabled AS member_enabled, o.enabled AS org_enabled "
            "FROM organization_memberships m JOIN organizations o ON o.id = m.organization_id "
            "WHERE m.user_id = ? AND m.organization_id = ?",
            (account_id, org_id),
        ).fetchone()
        return bool(
            org_row is not None
            and org_row["member_enabled"]
            and org_row["org_enabled"]
        )
    except sqlite3.Error:
        return False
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
    if role not in BOUND_ROLES:
        return {"invalid": True, "reason": "no_role"}
    rows = _read_memberships(main, account_id)
    if not rows:
        return {"invalid": True, "reason": "no_binding"}
    org_ids = sorted({row["organization_id"] for row in rows})
    if role == "internal_member":
        effective_role = "internal_member"
        admin_org_ids: list[str] = []
    else:
        admin_org_ids = sorted({row["organization_id"] for row in rows if row["role"] == "org_admin"})
        effective_role = "org_admin" if admin_org_ids else "org_member"
    projects = None
    if effective_role != "org_admin":
        projects = _team_scoped_projects(main, str(account_id), org_ids)
    display_projects = _display_scoped_projects(main, str(account_id), org_ids, effective_role)
    return {
        "unrestricted": False,
        "org_id": org_ids[0],
        "org_ids": org_ids,
        "admin_org_ids": admin_org_ids,
        "projects": projects,
        "display_project_ids": display_projects,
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
        "admin_org_ids": list(scope.get("admin_org_ids") or []),
        "scope_kind": scope.get("scope_kind"),
        "project_ids": list(projects or []),
        "role": scope.get("role"),
        "valid": True,
    }


def org_member_ids(main: Any, org_ids: list[str]) -> list[str]:
    """启用组织内启用中的成员账号 ID；缺表/读库失败返回空列表（失败关闭）。

    用于给 admin_auth_events 这类没有组织列的表做组织范围过滤：只有组织成员账号作为
    操作人或目标的事件才算「本组织相关」。
    """
    if not org_ids:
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
        placeholders = ",".join("?" for _ in org_ids)
        rows = conn.execute(
            "SELECT DISTINCT m.user_id FROM organization_memberships m "
            "JOIN organizations o ON o.id = m.organization_id "
            f"WHERE m.enabled = 1 AND o.enabled = 1 AND m.organization_id IN ({placeholders}) "
            "ORDER BY m.user_id",
            tuple(org_ids),
        ).fetchall()
        return [str(row["user_id"]) for row in rows]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def bound_ok(main: Any, account_id: str | None) -> bool:
    """账号是否有有效绑定：内部固定角色看全量，绑定角色要有启用中的组织成员关系。

    直接读成员关系而不是调 scope_for_ctx：调用方单独覆盖请求数据范围时，不改变账号本身是否已绑定。
    """
    if not account_id:
        return False
    try:
        role = main._role_of(account_id)
    except Exception:
        role = None
    if role in INTERNAL_ROLES:
        return True
    return role in BOUND_ROLES and bool(_read_memberships(main, account_id))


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


def can_see_project_display(
    scope: dict[str, Any], project_id: str | None, organization_id: str | None = None
) -> bool:
    """项目展示可见性：启用团队下的停用项目也放行，其它范围规则与展示范围一致。"""
    if scope.get("unrestricted"):
        return True
    if scope.get("invalid") or not project_id:
        return False
    if "display_project_ids" in scope:
        return project_id in (scope.get("display_project_ids") or [])
    if organization_id is not None and not can_see_org(scope, organization_id):
        return False
    return can_see_project(scope, project_id)
