"""管理面账号 / 绑定 → 身份库 users / organization_memberships 的最小同步（keys v7）。

认证与密码仍以管理库 admin_accounts 为准（避免跨库事务）；这里把账号资料、停用状态与
组织绑定镜像到身份库，供数据面按新身份模型校验。旧库没有 users 表或身份库未配置时静默跳过。
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

_USERS_COLUMNS = (
    "id", "tenant_id", "kind", "login_name", "display_name", "name", "enabled", "status",
)
_ORG_MEMBERSHIP_COLUMNS = ("user_id", "organization_id", "user_role", "enabled")
_KEY_OWNERSHIP_COLUMNS = ("user_id", "is_service_account")

LAST_ORG_ADMIN_PREFIX = "至少保留一个启用中的组织管理员"


class LastOrgAdminError(Exception):
    """与网关同口径的最后一名启用组织管理员冲突；org_id 是会让启用管理员归零的组织。"""

    def __init__(self, org_id: str) -> None:
        self.org_id = org_id
        super().__init__(f"{LAST_ORG_ADMIN_PREFIX}：{org_id}")


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _open(keys_db: str | None) -> sqlite3.Connection | None:
    if not keys_db or not Path(keys_db).exists():
        return None
    try:
        conn = sqlite3.connect(keys_db, timeout=5)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def _has_columns(conn: sqlite3.Connection, table: str, columns: tuple[str, ...]) -> bool:
    present = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    return set(columns).issubset(present)


def _guard_ready(conn: sqlite3.Connection) -> bool:
    """身份库具备 users 与 organization_memberships 全列时才有成员关系数据。"""
    return _has_columns(conn, "users", _USERS_COLUMNS) and _has_columns(
        conn, "organization_memberships", _ORG_MEMBERSHIP_COLUMNS
    )


def _account_enabled(account: dict[str, Any]) -> bool:
    return str(account.get("status") or "invited") == "active"


def _user_enabled(conn: sqlite3.Connection, user_id: str) -> bool:
    row = conn.execute(
        "SELECT enabled, status FROM users WHERE id = ?", (user_id,)
    ).fetchone()
    return bool(row) and bool(row["enabled"]) and str(row["status"]) != "disabled"


def _other_enabled_org_admins(
    conn: sqlite3.Connection, org_id: str, exclude_user_id: str
) -> int:
    row = conn.execute(
        "SELECT COUNT(*) FROM organization_memberships m JOIN users u ON u.id = m.user_id "
        "WHERE m.organization_id = ? AND m.user_role = 'org_admin' AND m.enabled = 1 "
        "AND m.user_id <> ? AND u.enabled = 1 AND u.status <> 'disabled'",
        (org_id, exclude_user_id),
    ).fetchone()
    return int(row[0]) if row else 0


def _sole_admin_orgs(conn: sqlite3.Connection, user_id: str) -> list[str]:
    rows = conn.execute(
        "SELECT m.organization_id FROM organization_memberships m JOIN users u ON u.id = m.user_id "
        "WHERE m.user_id = ? AND m.user_role = 'org_admin' AND m.enabled = 1 "
        "AND u.enabled = 1 AND u.status <> 'disabled' "
        "AND NOT EXISTS ("
        "SELECT 1 FROM organization_memberships o JOIN users ou ON ou.id = o.user_id "
        "WHERE o.organization_id = m.organization_id AND o.user_role = 'org_admin' AND o.enabled = 1 "
        "AND o.user_id <> m.user_id AND ou.enabled = 1 AND ou.status <> 'disabled') "
        "ORDER BY m.organization_id",
        (user_id,),
    ).fetchall()
    return [str(row[0]) for row in rows]


def _last_admin_for_disable(conn: sqlite3.Connection, user_id: str) -> str | None:
    """停用该用户会归零启用管理员的第一个组织（按组织编号升序）。"""
    if not _guard_ready(conn) or not _user_enabled(conn, user_id):
        return None
    orgs = _sole_admin_orgs(conn, user_id)
    return orgs[0] if orgs else None


def _membership_change_conflict(
    conn: sqlite3.Connection,
    user_id: str,
    org_id: str,
    *,
    new_role: str,
    new_enabled: bool,
    user_will_be_enabled: bool,
) -> str | None:
    if not _guard_ready(conn):
        return None
    row = conn.execute(
        "SELECT user_role, enabled FROM organization_memberships WHERE user_id = ? AND organization_id = ?",
        (user_id, org_id),
    ).fetchone()
    was_enabled_admin = (
        row is not None
        and bool(row["enabled"])
        and row["user_role"] == "org_admin"
        and _user_enabled(conn, user_id)
    )
    stays_enabled_admin = new_enabled and new_role == "org_admin" and user_will_be_enabled
    if (
        was_enabled_admin
        and not stays_enabled_admin
        and _other_enabled_org_admins(conn, org_id, user_id) == 0
    ):
        return org_id
    return None


def _rollback_quietly(conn: sqlite3.Connection) -> None:
    try:
        conn.rollback()
    except sqlite3.Error:
        pass


def last_org_admin_conflict_on_disable(keys_db: str | None, user_id: str) -> str | None:
    """预检：停用该用户是否会让某组织失去最后一名启用组织管理员。

    返回冲突的组织编号（按组织编号升序取第一个）；不冲突返回 None；身份库未配置或
    缺表按无成员关系处理；身份库存在但读取失败时抛出 sqlite3.Error，由调用方失败关闭。
    """
    conn = _open(keys_db)
    if conn is None:
        return None
    try:
        return _last_admin_for_disable(conn, user_id)
    finally:
        conn.close()


def _default_tenant(conn: sqlite3.Connection) -> str:
    for table in ("organizations", "virtual_keys", "users"):
        try:
            row = conn.execute(
                f"SELECT tenant_id FROM {table} WHERE tenant_id IS NOT NULL AND tenant_id != '' LIMIT 1"
            ).fetchone()
        except sqlite3.Error:
            continue
        if row and row[0]:
            return str(row[0])
    return "t1"


def _org_tenant(conn: sqlite3.Connection, org_id: str | None) -> str | None:
    if not org_id:
        return None
    try:
        row = conn.execute("SELECT tenant_id FROM organizations WHERE id = ?", (org_id,)).fetchone()
    except sqlite3.Error:
        return None
    return str(row["tenant_id"]) if row and row["tenant_id"] else None


def _ensure_user_conn(
    conn: sqlite3.Connection, account: dict[str, Any], *, org_id: str | None = None
) -> bool:
    if not _has_columns(conn, "users", _USERS_COLUMNS):
        return False
    user_id = str(account.get("id") or "")
    if not user_id:
        return False
    status = str(account.get("status") or "invited")
    kind = account.get("kind") if account.get("kind") in ("internal", "external") else "internal"
    login_name = account.get("login_name")
    display_name = account.get("display_name")
    enabled = 1 if status == "active" else 0
    now = _now_iso()
    tenant = _org_tenant(conn, org_id) or _default_tenant(conn)
    try:
        conn.execute(
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET login_name=excluded.login_name, display_name=excluded.display_name, "
            "name=excluded.name, enabled=excluded.enabled, status=excluded.status, updated_at=excluded.updated_at",
            (user_id, tenant, kind, login_name, display_name, display_name, enabled, status, now, now),
        )
    except sqlite3.Error:
        return False
    return True


def ensure_user(keys_db: str | None, account: dict[str, Any], *, org_id: str | None = None) -> bool:
    """账号 → 身份库 users 行（按同 id 对齐；已有行只更新资料与状态，不改租户/种类）。"""
    conn = _open(keys_db)
    if conn is None:
        return False
    try:
        if not _account_enabled(account):
            org = _last_admin_for_disable(conn, str(account.get("id") or ""))
            if org is not None:
                raise LastOrgAdminError(org)
        ok = _ensure_user_conn(conn, account, org_id=org_id)
        if ok:
            conn.commit()
        return ok
    except LastOrgAdminError:
        _rollback_quietly(conn)
        raise
    finally:
        conn.close()


def sync_account_status(keys_db: str | None, account: dict[str, Any]) -> bool:
    """账号启停同步到身份库；停用时级联禁用其名下非服务账号密钥（服务账号保留）。"""
    conn = _open(keys_db)
    if conn is None:
        return False
    try:
        if not _account_enabled(account):
            org = _last_admin_for_disable(conn, str(account.get("id") or ""))
            if org is not None:
                raise LastOrgAdminError(org)
        if not _ensure_user_conn(conn, account):
            return False
        if str(account.get("status") or "") != "active" and _has_columns(
            conn, "virtual_keys", _KEY_OWNERSHIP_COLUMNS
        ):
            try:
                conn.execute(
                    "UPDATE virtual_keys SET enabled = 0 WHERE user_id = ? AND is_service_account = 0",
                    (str(account.get("id")),),
                )
            except sqlite3.Error:
                conn.rollback()
                return False
        conn.commit()
        return True
    except LastOrgAdminError:
        _rollback_quietly(conn)
        raise
    finally:
        conn.close()


def set_binding(
    keys_db: str | None, account: dict[str, Any], org_id: str, role: str
) -> bool:
    """账号绑定 → 身份库 organization_memberships（启用）。缺表/未配置时跳过。"""
    conn = _open(keys_db)
    if conn is None:
        return False
    try:
        if not _has_columns(conn, "organization_memberships", _ORG_MEMBERSHIP_COLUMNS):
            return False
        user_id = str(account.get("id") or "")
        user_will_be_enabled = _account_enabled(account)
        if not user_will_be_enabled:
            org = _last_admin_for_disable(conn, user_id)
            if org is not None:
                raise LastOrgAdminError(org)
        conflict = _membership_change_conflict(
            conn,
            user_id,
            org_id,
            new_role=role,
            new_enabled=True,
            user_will_be_enabled=user_will_be_enabled,
        )
        if conflict is not None:
            raise LastOrgAdminError(conflict)
        if not _ensure_user_conn(conn, account, org_id=org_id):
            return False
        now = _now_iso()
        try:
            conn.execute(
                "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled, updated_at) "
                "VALUES (?,?,?,1,?) ON CONFLICT(user_id, organization_id) DO UPDATE SET "
                "user_role=excluded.user_role, enabled=excluded.enabled, updated_at=excluded.updated_at",
                (user_id, org_id, role, now),
            )
            conn.commit()
        except sqlite3.Error:
            _rollback_quietly(conn)
            return False
        return True
    except LastOrgAdminError:
        _rollback_quietly(conn)
        raise
    finally:
        conn.close()


def remove_binding(keys_db: str | None, account_id: str, org_id: str) -> bool:
    conn = _open(keys_db)
    if conn is None:
        return False
    try:
        if not _has_columns(conn, "organization_memberships", _ORG_MEMBERSHIP_COLUMNS):
            return False
        conflict = _membership_change_conflict(
            conn,
            account_id,
            org_id,
            new_role="",
            new_enabled=False,
            user_will_be_enabled=False,
        )
        if conflict is not None:
            raise LastOrgAdminError(conflict)
        try:
            conn.execute(
                "DELETE FROM organization_memberships WHERE user_id = ? AND organization_id = ?",
                (account_id, org_id),
            )
            conn.commit()
        except sqlite3.Error:
            _rollback_quietly(conn)
            return False
        return True
    except LastOrgAdminError:
        _rollback_quietly(conn)
        raise
    finally:
        conn.close()


def _read_admin_accounts(admin_db: str) -> list[dict[str, Any]]:
    conn = sqlite3.connect(f"file:{admin_db}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT id, kind, login_name, display_name, status FROM admin_accounts ORDER BY id"
            ).fetchall()
        ]
    finally:
        conn.close()


def _read_admin_bindings(admin_db: str) -> list[dict[str, Any]]:
    conn = sqlite3.connect(f"file:{admin_db}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            row["name"]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "admin_account_bindings" not in tables:
            return []
        return [
            dict(row)
            for row in conn.execute(
                "SELECT account_id, org_id, role FROM admin_account_bindings ORDER BY account_id"
            ).fetchall()
        ]
    finally:
        conn.close()


def backfill(
    admin_db: str | None, keys_db: str | None, *, apply: bool = False
) -> dict[str, Any]:
    """旧 admin_accounts / admin_account_bindings → 身份库 users / organization_memberships。

    先算清单再写库：有错误（绑定引用不存在的组织、身份库缺新表）时整体不写，失败关闭。
    `apply=False` 只返回计划，不写任何数据。
    """
    report: dict[str, Any] = {
        "mode": "apply" if apply else "plan",
        "ok": False,
        "errors": [],
        "accounts": [],
        "bindings": [],
        "applied": {"accounts": 0, "bindings": 0},
    }
    if not admin_db or not Path(admin_db).exists():
        report["errors"].append("管理库不存在")
        return report
    if not keys_db or not Path(keys_db).exists():
        report["errors"].append("身份库不存在")
        return report
    try:
        accounts = _read_admin_accounts(admin_db)
        bindings = _read_admin_bindings(admin_db)
    except sqlite3.Error as exc:
        report["errors"].append(f"读管理库失败：{exc}")
        return report
    conn = _open(keys_db)
    if conn is None:
        report["errors"].append("身份库打不开")
        return report
    try:
        if not _has_columns(conn, "users", _USERS_COLUMNS):
            report["errors"].append("身份库缺少 users 表或列不全，先运行 admin migrate --keys <path> 补齐")
        if not _has_columns(conn, "organization_memberships", _ORG_MEMBERSHIP_COLUMNS):
            report["errors"].append(
                "身份库缺少 organization_memberships 表或列不全，先运行 admin migrate --keys <path> 补齐"
            )
        if report["errors"]:
            return report

        existing_users = {
            row["id"]: dict(row)
            for row in conn.execute(
                "SELECT id, login_name, display_name, name, enabled, status FROM users"
            ).fetchall()
        }
        for account in accounts:
            status = str(account.get("status") or "invited")
            expected = {
                "login_name": account.get("login_name"),
                "display_name": account.get("display_name"),
                "name": account.get("display_name"),
                "enabled": 1 if status == "active" else 0,
                "status": status,
            }
            current = existing_users.get(account["id"])
            if current is None:
                action = "create"
            elif any(current.get(key) != value for key, value in expected.items()):
                action = "update"
            else:
                action = "unchanged"
            report["accounts"].append({"account_id": account["id"], "action": action})

        bindings_plan = []
        for binding in bindings:
            org = conn.execute(
                "SELECT enabled FROM organizations WHERE id = ?", (binding["org_id"],)
            ).fetchone()
            if org is None:
                report["errors"].append(
                    f"绑定引用的组织不存在：{binding['account_id']}@{binding['org_id']}"
                )
                continue
            if not bool(org["enabled"]):
                report["errors"].append(
                    f"绑定引用的组织已停用：{binding['account_id']}@{binding['org_id']}"
                )
                continue
            row = conn.execute(
                "SELECT user_role, enabled FROM organization_memberships WHERE user_id = ? AND organization_id = ?",
                (binding["account_id"], binding["org_id"]),
            ).fetchone()
            if row is None:
                action = "create"
            elif row["user_role"] != binding["role"] or not bool(row["enabled"]):
                action = "update"
            else:
                action = "unchanged"
            bindings_plan.append({**binding, "action": action})
        report["bindings"] = bindings_plan
        if report["errors"]:
            return report

        if not apply:
            report["ok"] = True
            return report

        accounts_by_id = {account["id"]: account for account in accounts}
        try:
            for entry in report["accounts"]:
                if entry["action"] == "unchanged":
                    continue
                if not _ensure_user_conn(conn, accounts_by_id[entry["account_id"]]):
                    raise sqlite3.Error("账号写入失败")
                report["applied"]["accounts"] += 1
            for entry in report["bindings"]:
                if entry["action"] == "unchanged":
                    continue
                if not _ensure_user_conn(
                    conn, accounts_by_id[entry["account_id"]], org_id=entry["org_id"]
                ):
                    raise sqlite3.Error("账号写入失败")
                conn.execute(
                    "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled, updated_at) "
                    "VALUES (?,?,?,1,?) ON CONFLICT(user_id, organization_id) DO UPDATE SET "
                    "user_role=excluded.user_role, enabled=excluded.enabled, updated_at=excluded.updated_at",
                    (entry["account_id"], entry["org_id"], entry["role"], _now_iso()),
                )
                report["applied"]["bindings"] += 1
            conn.commit()
        except sqlite3.Error as exc:
            conn.rollback()
            report["errors"].append(f"回填写入失败：{exc}")
            return report
        report["ok"] = True
        return report
    finally:
        conn.close()


def _main(argv: list[str] | None = None) -> int:
    import argparse
    import json
    import sys

    parser = argparse.ArgumentParser(description="旧管理账号/绑定回填身份库")
    parser.add_argument("--admin-db", required=True)
    parser.add_argument("--keys-db", required=True)
    parser.add_argument("--plan", action="store_true")
    args = parser.parse_args(argv)
    report = backfill(args.admin_db, args.keys_db, apply=not args.plan)
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(_main())
