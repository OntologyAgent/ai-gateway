"""V1.2 账号绑定组织 / 项目（M14.5）与数据范围强制。

- 账号只能绑一个组织；绑定角色为 org_admin（看整组织）或 org_member（整组织或指定项目）。
- 内部固定角色账号不挂组织；外部账号绑定后获得组织角色。
- 绑定只收窄读取范围、不授予写动作；绑定变更与组织停用下一请求生效，无需重载。
- 组织 / 项目跨库校验存在且启用；查不到按无权限（失败关闭）。
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter()

ORG_ROLES = ("org_admin", "org_member")
INTERNAL_ROLES = ("platform_admin", "ops", "cost_admin", "internal_readonly")


from server.auth import identity_sync

def _main():
    from server import main

    return main


def _iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _admin_conn(admin_db: str | None, *, write: bool = False) -> sqlite3.Connection | None:
    if not admin_db or not Path(admin_db).exists():
        return None
    conn = sqlite3.connect(admin_db, timeout=5, isolation_level=None if write else "")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    if not write:
        conn.execute("PRAGMA query_only=ON")
    return conn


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


def _row_to_binding(row: sqlite3.Row) -> dict[str, Any]:
    try:
        project_ids = json.loads(row["project_ids_json"] or "[]")
    except ValueError:
        project_ids = []
    if not isinstance(project_ids, list):
        project_ids = []
    return {
        "account_id": str(row["account_id"]),
        "org_id": str(row["org_id"]),
        "scope_kind": str(row["scope_kind"]),
        "project_ids": [str(item) for item in project_ids],
        "role": str(row["role"]),
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def get_binding(admin_db: str | None, account_id: str | None) -> dict[str, Any] | None:
    if not admin_db or not account_id:
        return None
    conn = _admin_conn(admin_db)
    if conn is None:
        return None
    try:
        if not _table_exists(conn, "admin_account_bindings"):
            return None
        row = conn.execute(
            "SELECT * FROM admin_account_bindings WHERE account_id=?", (account_id,)
        ).fetchone()
        return _row_to_binding(row) if row is not None else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def validate_binding(main: Any, binding: dict[str, Any] | None) -> tuple[bool, str | None]:
    """跨库校验：组织存在且启用；项目范围时项目都在字典且启用。"""
    if binding is None:
        return False, "no_binding"
    org_id = binding.get("org_id")
    projects = binding.get("project_ids") or []
    conn = _keys_conn(main.KEYS_DB)
    if conn is None:
        return False, "keys_store_not_configured"
    try:
        org = conn.execute(
            "SELECT enabled FROM organizations WHERE id=?", (org_id,)
        ).fetchone()
        if org is None:
            return False, "organization_missing"
        if not bool(org["enabled"]):
            return False, "organization_disabled"
        if binding.get("scope_kind") == "project":
            if not projects:
                return False, "project_scope_empty"
            if not _table_exists(conn, "dictionary_entries"):
                return False, "dictionary_not_ready"
            for project_id in projects:
                row = conn.execute(
                    "SELECT enabled FROM dictionary_entries WHERE kind='project' AND id=?",
                    (project_id,),
                ).fetchone()
                if row is None:
                    return False, "project_missing"
                if not bool(row["enabled"]):
                    return False, "project_disabled"
        return True, None
    except sqlite3.Error:
        return False, "keystore_unreadable"
    finally:
        conn.close()


def effective_binding(main: Any, account_id: str | None) -> dict[str, Any] | None:
    binding = get_binding(main.ADMIN_DB, account_id)
    if binding is None:
        return None
    ok, reason = validate_binding(main, binding)
    binding = {**binding, "valid": ok, "invalid_reason": reason}
    return binding


def bound_ok(main: Any, account_id: str | None) -> bool:
    binding = effective_binding(main, account_id)
    return bool(binding and binding.get("valid"))


def scope_for_ctx(main: Any, ctx: dict | None) -> dict[str, Any]:
    """当前请求的数据范围。

    内部固定角色返回 {"unrestricted": True}；组织角色按绑定返回 org / projects；
    绑定失效（组织停用、项目停用、查不到）返回 {"invalid": True}（查询强制零行）。
    """
    if ctx is None:
        return {"invalid": True}
    account_id = ctx.get("account_id")
    role = main._role_of(account_id)
    if role in INTERNAL_ROLES:
        return {"unrestricted": True}
    if role not in ORG_ROLES:
        return {"invalid": True}
    binding = effective_binding(main, account_id)
    if binding is None or not binding.get("valid"):
        return {"invalid": True, "reason": (binding or {}).get("invalid_reason") or "no_binding"}
    projects = binding["project_ids"] if binding["scope_kind"] == "project" else None
    return {
        "unrestricted": False,
        "org_id": binding["org_id"],
        "projects": projects,
        "scope_kind": binding["scope_kind"],
        "role": role,
    }


def scope_filters(scope: dict[str, Any]) -> dict[str, Any]:
    """转成 usage_summary 过滤条件；invalid 用不存在的组织保证零行。"""
    if scope.get("unrestricted"):
        return {}
    if scope.get("invalid") or not scope.get("org_id"):
        return {"org": "__no_permission__"}
    filters: dict[str, Any] = {"org": scope["org_id"]}
    if scope.get("projects") is not None:
        filters["project"] = list(scope["projects"])
    return filters


def can_see_org(scope: dict[str, Any], org_id: str | None) -> bool:
    if scope.get("unrestricted"):
        return True
    return bool(scope.get("org_id")) and not scope.get("invalid") and org_id == scope.get("org_id")


def can_see_project(scope: dict[str, Any], project_id: str | None) -> bool:
    if scope.get("unrestricted"):
        return True
    if scope.get("invalid") or not scope.get("org_id"):
        return False
    if scope.get("projects") is None:
        return True
    return project_id in (scope.get("projects") or [])


# ─── 路由 ─────────────────────────────────────────────────────────────────────


@router.get("/api/auth/bindings")
async def list_bindings(request: Request) -> JSONResponse:
    main = _main()
    if main._session(request) is None:
        return main._unauthorized()
    conn = _admin_conn(main.ADMIN_DB)
    if conn is None:
        return main._admin_db_unavailable()
    bindings = []
    try:
        if not _table_exists(conn, "admin_account_bindings"):
            return JSONResponse({"bindings": [], "ready": False})
        rows = conn.execute(
            "SELECT b.*, a.login_name, a.display_name, a.kind, a.status FROM admin_account_bindings b "
            "LEFT JOIN admin_accounts a ON a.id = b.account_id ORDER BY b.org_id, b.account_id"
        ).fetchall()
        for row in rows:
            item = _row_to_binding(row)
            item.update(
                {
                    "login_name": row["login_name"],
                    "display_name": row["display_name"],
                    "account_kind": row["kind"],
                    "account_status": row["status"],
                }
            )
            ok, reason = validate_binding(main, item)
            item["valid"] = ok
            item["invalid_reason"] = reason
            bindings.append(item)
    except sqlite3.Error:
        return main._admin_db_unavailable()
    finally:
        conn.close()
    keys = _keys_conn(main.KEYS_DB)
    orgs: dict[str, dict[str, Any]] = {}
    projects: dict[str, str] = {}
    if keys is not None:
        try:
            if _table_exists(keys, "organizations"):
                cols = {row[1] for row in keys.execute("PRAGMA table_info(organizations)").fetchall()}
                name_expr = "name" if "name" in cols else "NULL"
                for row in keys.execute(
                    f"SELECT id, enabled, {name_expr} AS name FROM organizations"
                ).fetchall():
                    orgs[str(row["id"])] = {
                        "id": str(row["id"]),
                        "name": row["name"],
                        "enabled": bool(row["enabled"]),
                    }
            if _table_exists(keys, "dictionary_entries"):
                for row in keys.execute(
                    "SELECT id, name, enabled FROM dictionary_entries WHERE kind='project'"
                ).fetchall():
                    projects[str(row["id"])] = {
                        "id": str(row["id"]),
                        "name": row["name"],
                        "enabled": bool(row["enabled"]),
                    }
        except sqlite3.Error:
            pass
        finally:
            keys.close()
    for item in bindings:
        item["org"] = orgs.get(item["org_id"])
        item["projects"] = [projects.get(pid) or {"id": pid, "name": None, "enabled": False} for pid in item["project_ids"]]
    return JSONResponse(
        {
            "sampled_at": _iso(),
            "bindings": bindings,
            "organizations": list(orgs.values()),
            "projects": list(projects.values()),
        }
    )


@router.post("/api/auth/accounts/{account_id}/binding")
async def set_binding(account_id: str, request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    store = main._get_auth_store()
    if store is None:
        return main._admin_db_unavailable()
    body = await main._json_body(request)
    org_id = body.get("org_id")
    role = body.get("role")
    scope_kind = body.get("scope_kind", "org")
    project_ids = body.get("project_ids", [])
    if not isinstance(org_id, str) or not org_id.strip():
        return JSONResponse({"error": "invalid_parameters", "detail": "org_id 必填"}, status_code=422)
    if role not in ORG_ROLES:
        return JSONResponse({"error": "invalid_parameters", "detail": "role 只能是 org_admin / org_member"}, status_code=422)
    if scope_kind not in ("org", "project"):
        return JSONResponse({"error": "invalid_parameters", "detail": "scope_kind 只能是 org / project"}, status_code=422)
    if not isinstance(project_ids, list) or any(not isinstance(item, str) or not item for item in project_ids):
        return JSONResponse({"error": "invalid_parameters", "detail": "project_ids 必须是字符串数组"}, status_code=422)
    project_ids = list(dict.fromkeys(project_ids))
    if scope_kind == "project" and not project_ids:
        return JSONResponse({"error": "invalid_parameters", "detail": "项目范围至少选一个项目"}, status_code=422)
    if scope_kind == "org":
        project_ids = []
    try:
        account = store.get_account(account_id)
    except main.AuthError as exc:
        return main._auth_error(exc)
    except Exception:
        return main._admin_db_unavailable()
    existing_role = main._role_of(account_id)
    if account.get("kind") == "internal" and existing_role in INTERNAL_ROLES:
        return JSONResponse(
            {"error": "internal_role_not_bindable", "detail": "内部固定角色账号不绑定组织；绑定只适用于外部账号。"},
            status_code=400,
        )
    if existing_role not in (None, *ORG_ROLES):
        return JSONResponse({"error": "role_not_bindable", "detail": "该账号已有内部角色，不能改用组织角色。"}, status_code=400)
    binding = {
        "account_id": account_id,
        "org_id": org_id.strip(),
        "scope_kind": scope_kind,
        "project_ids": project_ids,
        "role": role,
    }
    ok, reason = validate_binding(main, binding)
    if not ok:
        return JSONResponse(
            {"error": "binding_invalid", "detail": f"绑定校验失败：{reason}", "reason": reason},
            status_code=422,
        )
    conn = _admin_conn(main.ADMIN_DB, write=True)
    if conn is None:
        return main._admin_db_unavailable()
    now = _iso()
    before = get_binding(main.ADMIN_DB, account_id)
    try:
        conn.execute(
            "INSERT INTO admin_account_bindings (account_id, org_id, scope_kind, project_ids_json, role, "
            "created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?) "
            "ON CONFLICT(account_id) DO UPDATE SET org_id=excluded.org_id, scope_kind=excluded.scope_kind, "
            "project_ids_json=excluded.project_ids_json, role=excluded.role, updated_at=excluded.updated_at",
            (
                account_id,
                org_id.strip(),
                scope_kind,
                json.dumps(project_ids, ensure_ascii=False),
                role,
                main._actor_id(ctx),
                before["created_at"] if before else now,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO admin_account_roles (account_id, role, updated_by, updated_at) VALUES (?,?,?,?) "
            "ON CONFLICT(account_id) DO UPDATE SET role=excluded.role, updated_by=excluded.updated_by, "
            "updated_at=excluded.updated_at",
            (account_id, role, main._actor_id(ctx), now),
        )
    except sqlite3.Error:
        return main._admin_db_unavailable()
    finally:
        conn.close()
    try:
        identity_sync.set_binding(main.KEYS_DB, account, org_id.strip(), role)
    except Exception:
        pass
    try:
        store.record_auth_event(
            "binding_set",
            actor_id=main._actor_id(ctx),
            target_account_id=account_id,
            login_name=account.get("login_name"),
            source_ip=main._client_ip(request),
            user_agent=request.headers.get("user-agent"),
            method="binding",
            result="success",
            detail={"before": before, "after": binding},
        )
    except Exception:
        pass
    after = get_binding(main.ADMIN_DB, account_id)
    return JSONResponse({"binding": {**after, "valid": True}})


@router.post("/api/auth/accounts/{account_id}/binding/remove")
async def remove_binding(account_id: str, request: Request) -> JSONResponse:
    main = _main()
    ctx = main._session(request)
    if ctx is None:
        return main._unauthorized()
    store = main._get_auth_store()
    if store is None:
        return main._admin_db_unavailable()
    try:
        account = store.get_account(account_id)
    except main.AuthError as exc:
        return main._auth_error(exc)
    except Exception:
        return main._admin_db_unavailable()
    before = get_binding(main.ADMIN_DB, account_id)
    if before is None:
        return JSONResponse({"error": "binding_not_found"}, status_code=404)
    conn = _admin_conn(main.ADMIN_DB, write=True)
    if conn is None:
        return main._admin_db_unavailable()
    try:
        conn.execute("DELETE FROM admin_account_bindings WHERE account_id=?", (account_id,))
        conn.execute(
            "DELETE FROM admin_account_roles WHERE account_id=? AND role IN ('org_admin','org_member')",
            (account_id,),
        )
    except sqlite3.Error:
        return main._admin_db_unavailable()
    finally:
        conn.close()
    try:
        identity_sync.remove_binding(main.KEYS_DB, account_id, before["org_id"])
    except Exception:
        pass
    try:
        store.record_auth_event(
            "binding_removed",
            actor_id=main._actor_id(ctx),
            target_account_id=account_id,
            login_name=account.get("login_name"),
            source_ip=main._client_ip(request),
            user_agent=request.headers.get("user-agent"),
            method="binding",
            result="success",
            detail={"before": before, "after": None},
        )
    except Exception:
        pass
    return JSONResponse({"ok": True, "account_id": account_id})
