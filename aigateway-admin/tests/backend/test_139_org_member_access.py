"""议题 #139：管理组织成员关系并保护最后一名组织管理员（管理面成员/用户写路由与权限范围）。

对应 docs/test/139-组织成员管理与最后管理员保护.md（AC-1、AC-2、AC-3、AC-4）。
只改测试与测试夹具，不改产品运行代码；所有密钥材料与哈希都是明显的测试哨兵。

- 页面/对话共用的 `/api/change/plan` → 预览确认 → `/api/change/apply` 链路用 GATEWAY_BIN 测试桩
  按网关 admin apply 子进程契约模拟 org.member.* / user.* 与最后启用组织管理员守卫、写入临时身份库与
  登记库审计；真实网关内部的 SQL 与口径由 gateway/src/admin_apply/tests/org_admin_guard_tests.rs 守卫。
- AC-1：平台超管添加、改角色、启停成员关系、移除经预览确认；取消零变化；成员列表/用户详情/时间线/审计；
  移除不删用户、密钥与登录账号；身份库操作不触发网关重载。
- AC-2：对话线成员写表单/预填/工具权限仅平台超管；非法角色被拒零变化；最后管理员冲突在计划报告显示同一文案。
- AC-3：成员路径（移除、降级、停用成员关系、解绑=移除）与用户路径（user.disable、user.upsert 改停用）
  拒绝零变化，提升第二名启用管理员后成功并留审计；应用时并发重查拒绝且无成功审计。
- AC-4：平台超管维护任意组织；绑定本组织的组织管理员本组织成功、跨组织 403 且不泄露；org_member、
  只读、运维、成本管理员、内部成员直接提交被拒零落库；不存在用户/组织、租户不一致被拒。
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

import server.main as main
from server.auth import bindings
from server.auth import context as auth_context
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore
from server.chat import routes as chat_routes
from server.chat import write as chat_write
from server.chat.validation import validate_detailed

PASSWORD = "StrongPassw0rd!139"
LAST_ADMIN = "至少保留一个启用中的组织管理员"

STUB_TEMPLATE = r'''#!/usr/bin/env python3
"""#139 测试桩：按网关 admin apply 子进程契约模拟身份库成员/用户操作与最后管理员守卫。"""
import json
import sqlite3
import sys
from datetime import datetime, timezone

CONFIG_PATH = __CONFIG_PATH__


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def user_row(conn, uid):
    row = conn.execute(
        "SELECT id, tenant_id, kind, login_name, display_name, enabled, status FROM users WHERE id = ?",
        (uid,),
    ).fetchone()
    return dict(row) if row else None


def user_is_enabled(row):
    return bool(row) and bool(row["enabled"]) and str(row["status"]) != "disabled"


def member_row(conn, uid, org):
    row = conn.execute(
        "SELECT user_id, organization_id, user_role, enabled FROM organization_memberships "
        "WHERE user_id = ? AND organization_id = ?",
        (uid, org),
    ).fetchone()
    if row is None:
        return None
    data = dict(row)
    data["enabled"] = bool(data["enabled"])
    return data


def other_enabled_admins(conn, org, exclude_uid):
    rows = conn.execute(
        "SELECT om.user_id FROM organization_memberships om JOIN users u ON u.id = om.user_id "
        "WHERE om.organization_id = ? AND om.user_role = 'org_admin' AND om.enabled = 1 "
        "AND om.user_id <> ? AND u.enabled = 1 AND u.status <> 'disabled'",
        (org, exclude_uid),
    ).fetchall()
    return len(rows)


def last_admin_errors_for_user(conn, uid):
    orgs = [
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT om.organization_id FROM organization_memberships om JOIN users u ON u.id = om.user_id "
            "WHERE om.user_id = ? AND om.user_role = 'org_admin' AND om.enabled = 1 "
            "AND u.enabled = 1 AND u.status <> 'disabled' ORDER BY om.organization_id",
            (uid,),
        ).fetchall()
    ]
    return [
        "至少保留一个启用中的组织管理员：" + str(org)
        for org in orgs
        if other_enabled_admins(conn, org, uid) == 0
    ]


def build_plan(conn, doc):
    changes = []
    errors = []
    for op in doc.get("ops") or []:
        name = op.get("op") if isinstance(op, dict) else ""
        if name == "org.member.upsert":
            uid = str(op.get("user_id") or "")
            org = str(op.get("organization_id") or "")
            role = str(op.get("user_role") or "org_member")
            enabled = bool(op.get("enabled", True))
            before = member_row(conn, uid, org)
            user = user_row(conn, uid)
            org_row = conn.execute(
                "SELECT tenant_id FROM organizations WHERE id = ?", (org,)
            ).fetchone()
            if role not in ("org_admin", "org_member"):
                errors.append("组织内角色非法：" + role + "（只能是 org_admin / org_member）")
            if user is None:
                errors.append("用户不存在：" + uid)
            if org_row is None:
                errors.append("组织不存在：" + org)
            if user is not None and org_row is not None and str(user["tenant_id"]) != str(org_row["tenant_id"]):
                errors.append(
                    "组织成员的用户与组织必须在同一个租户（用户 " + uid + " 属于 "
                    + str(user["tenant_id"]) + "，组织 " + org + " 属于 " + str(org_row["tenant_id"]) + "）"
                )
            stays_enabled_admin = enabled and role == "org_admin"
            if (
                before is not None
                and before["enabled"]
                and before["user_role"] == "org_admin"
                and not stays_enabled_admin
                and other_enabled_admins(conn, org, uid) == 0
            ):
                errors.append("至少保留一个启用中的组织管理员：" + org)
            after = {
                "user_id": uid,
                "organization_id": org,
                "user_role": role,
                "enabled": enabled,
            }
            changes.append(
                {"op": "org.member.upsert", "id": uid + "@" + org, "before": before, "after": after}
            )
        elif name == "org.member.remove":
            uid = str(op.get("user_id") or "")
            org = str(op.get("organization_id") or "")
            before = member_row(conn, uid, org)
            if before is None:
                errors.append("组织成员关系不存在：" + uid + "@" + org)
            elif (
                before["enabled"]
                and before["user_role"] == "org_admin"
                and other_enabled_admins(conn, org, uid) == 0
            ):
                errors.append("至少保留一个启用中的组织管理员：" + org)
            changes.append(
                {"op": "org.member.remove", "id": uid + "@" + org, "before": before, "after": None}
            )
        elif name == "user.disable":
            uid = str(op.get("id") or "")
            before = user_row(conn, uid)
            if before is None:
                errors.append("用户不存在：" + uid)
            else:
                if user_is_enabled(before):
                    errors.extend(last_admin_errors_for_user(conn, uid))
                changes.append(
                    {
                        "op": "user.disable",
                        "id": uid,
                        "before": {"enabled": bool(before["enabled"]), "status": before["status"]},
                        "after": {"enabled": False, "status": "disabled"},
                    }
                )
        elif name == "user.enable":
            uid = str(op.get("id") or "")
            before = user_row(conn, uid)
            if before is None:
                errors.append("用户不存在：" + uid)
            else:
                changes.append(
                    {
                        "op": "user.enable",
                        "id": uid,
                        "before": {"enabled": bool(before["enabled"]), "status": before["status"]},
                        "after": {"enabled": True, "status": "active"},
                    }
                )
        elif name == "user.upsert":
            uid = str(op.get("id") or "")
            before = user_row(conn, uid)
            kind = str(op.get("kind") or "internal")
            tenant = str(op.get("tenant_id") or "t1")
            status = str(op.get("status") or "active")
            submitted_enabled = bool(op.get("enabled", True)) and status != "disabled"
            if before is not None:
                if kind != before["kind"]:
                    errors.append("用户类型建好后不可修改：" + uid)
                if tenant != before["tenant_id"]:
                    errors.append("用户所属租户建好后不可修改：" + uid)
                if user_is_enabled(before) and not submitted_enabled:
                    errors.extend(last_admin_errors_for_user(conn, uid))
            changes.append(
                {
                    "op": "user.upsert",
                    "id": uid,
                    "before": (
                        {"enabled": bool(before["enabled"]), "status": before["status"]}
                        if before is not None
                        else None
                    ),
                    "after": {"enabled": submitted_enabled, "status": status},
                }
            )
        else:
            errors.append("测试桩不支持的操作：" + str(name))
    return {
        "ok": not errors,
        "mode": "plan",
        "change_id": doc.get("change_id"),
        "replayed": False,
        "exit_code": 0 if not errors else 2,
        "changes": changes,
        "errors": errors,
        "reload_required": False,
    }


def execute_ops(conn, ops):
    for op in ops:
        name = op.get("op")
        if name == "org.member.upsert":
            conn.execute(
                "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) "
                "VALUES (?,?,?,?) ON CONFLICT(user_id, organization_id) DO UPDATE SET "
                "user_role=excluded.user_role, enabled=excluded.enabled",
                (
                    str(op.get("user_id") or ""),
                    str(op.get("organization_id") or ""),
                    str(op.get("user_role") or "org_member"),
                    1 if bool(op.get("enabled", True)) else 0,
                ),
            )
        elif name == "org.member.remove":
            conn.execute(
                "DELETE FROM organization_memberships WHERE user_id = ? AND organization_id = ?",
                (str(op.get("user_id") or ""), str(op.get("organization_id") or "")),
            )
        elif name == "user.disable":
            uid = str(op.get("id") or "")
            conn.execute("UPDATE users SET enabled = 0, status = 'disabled' WHERE id = ?", (uid,))
            conn.execute(
                "UPDATE virtual_keys SET enabled = 0 WHERE user_id = ? AND is_service_account = 0",
                (uid,),
            )
        elif name == "user.enable":
            conn.execute(
                "UPDATE users SET enabled = 1, status = 'active' WHERE id = ?",
                (str(op.get("id") or ""),),
            )
        elif name == "user.upsert":
            uid = str(op.get("id") or "")
            enabled = 1 if (bool(op.get("enabled", True)) and str(op.get("status") or "active") != "disabled") else 0
            status = str(op.get("status") or "active")
            exists = conn.execute("SELECT 1 FROM users WHERE id = ?", (uid,)).fetchone()
            if exists:
                conn.execute(
                    "UPDATE users SET login_name = ?, display_name = ?, enabled = ?, status = ? WHERE id = ?",
                    (op.get("login_name"), op.get("display_name"), enabled, status, uid),
                )
            else:
                conn.execute(
                    "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (
                        uid,
                        str(op.get("tenant_id") or "t1"),
                        str(op.get("kind") or "internal"),
                        op.get("login_name"),
                        op.get("display_name"),
                        enabled,
                        status,
                    ),
                )


def insert_audit(registry, change_id, doc, result, changes_json):
    conn = sqlite3.connect(registry)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS admin_changes ("
            "change_id TEXT PRIMARY KEY, payload_sha256 TEXT, ts TEXT, actor TEXT, "
            "source_ip TEXT, reason TEXT, ops_json TEXT, result TEXT, category TEXT, "
            "scope TEXT, detail TEXT, changes_json TEXT)"
        )
        conn.execute(
            "INSERT OR REPLACE INTO admin_changes "
            "(change_id, payload_sha256, ts, actor, source_ip, reason, ops_json, result, category, scope, detail, changes_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                change_id,
                "hash-" + str(change_id),
                now_iso(),
                doc.get("actor") or "admin",
                doc.get("source_ip") or "",
                doc.get("reason") or "",
                json.dumps(doc.get("ops") or [], ensure_ascii=False),
                result,
                "permission",
                None,
                "",
                changes_json,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def main():
    config = json.loads(open(CONFIG_PATH, encoding="utf-8").read())
    argv = sys.argv[1:]
    plan_only = "--plan" in argv
    registry = argv[argv.index("--registry") + 1]
    keys = argv[argv.index("--keys") + 1]
    doc = json.load(sys.stdin)
    with open(config["calls"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": argv, "plan": plan_only, "doc": doc}, ensure_ascii=False) + "\n")
    conn = sqlite3.connect(keys)
    conn.row_factory = sqlite3.Row
    try:
        report = build_plan(conn, doc)
        code = 0 if report["ok"] else 2
        change_id = doc.get("change_id") or "c_unknown"
        if plan_only:
            sys.stdout.write(json.dumps(report, ensure_ascii=False))
            return code
        if not report["ok"]:
            insert_audit(registry, change_id, doc, "rejected", "[]")
            report["mode"] = "apply"
            sys.stdout.write(json.dumps(report, ensure_ascii=False))
            return code
        execute_ops(conn, doc.get("ops") or [])
        conn.commit()
        diffs = []
        for change in report["changes"]:
            before = change.get("before") or {}
            after = change.get("after") or {}
            diff = {}
            for key in set(before) | set(after):
                if before.get(key) != after.get(key):
                    diff[key] = [before.get(key), after.get(key)]
            diffs.append({"op": change["op"], "id": change["id"], "diff": diff})
        insert_audit(registry, change_id, doc, "applied", json.dumps(diffs, ensure_ascii=False))
        report["mode"] = "apply"
        sys.stdout.write(json.dumps(report, ensure_ascii=False))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
'''


def _create_keys_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE organizations (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL,
            enabled INTEGER NOT NULL, name TEXT, cost_center TEXT, contact_name TEXT,
            contact_email TEXT, models TEXT
        );
        CREATE TABLE users (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL,
            login_name TEXT, display_name TEXT, name TEXT,
            enabled INTEGER NOT NULL, status TEXT NOT NULL
        );
        CREATE TABLE organization_memberships (
            user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL,
            enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id)
        );
        CREATE TABLE teams (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT,
            name TEXT, team_alias TEXT, description TEXT, models TEXT, enabled INTEGER NOT NULL
        );
        CREATE TABLE team_memberships (
            team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL,
            enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id)
        );
        CREATE TABLE projects (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT,
            project_alias TEXT, name TEXT, description TEXT, models TEXT, enabled INTEGER NOT NULL
        );
        CREATE TABLE agents (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT,
            enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE virtual_keys (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
            enabled INTEGER NOT NULL, expires_at TEXT, key_prefix TEXT, created_at TEXT,
            note TEXT, allowed_models TEXT, blocked INTEGER NOT NULL DEFAULT 0,
            key_alias TEXT, user_id TEXT, organization_id TEXT, team_id TEXT,
            project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0,
            metadata TEXT
        );
        INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES ('org-a','t1','internal',1,'研发部');
        INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES ('org-b','t1','internal',1,'外部组织');
        INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES ('org-1','t1','internal',1,'组织一');
        INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES ('org-2','t1','internal',1,'组织二');
        INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES ('org-3','t1','internal',1,'组织三');
        INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES ('org-4','t1','internal',1,'组织四');
        INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES ('org-5','t1','internal',1,'组织五');
        INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES ('org-6','t1','internal',1,'组织六');
        INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES ('org-8','t1','internal',1,'组织八');
        INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status)
            VALUES ('u-admin-a','t1','internal','admin-a','Admin A','Admin A',1,'active');
        INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status)
            VALUES ('u-member-a','t1','internal','member-a','Member A','Member A',1,'active');
        INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status)
            VALUES ('u-added','t1','internal','added','Added','Added',1,'active');
        INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status)
            VALUES ('u-admin-b','t1','internal','admin-b','Admin B','Admin B',1,'active');
        INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status)
            VALUES ('u-tenant2','t2','internal','tenant2','Tenant2','Tenant2',1,'active');
        INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status)
            VALUES ('u-p8','t1','internal','p8','P8','P8',1,'active');
        INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status)
            VALUES ('u-q8','t1','internal','q8','Q8','Q8',1,'active');
        INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
            VALUES ('u-admin-a','org-a','org_admin',1);
        INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
            VALUES ('u-member-a','org-a','org_member',1);
        INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
            VALUES ('u-admin-b','org-b','org_admin',1);
        INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
            VALUES ('u-p8','org-8','org_admin',1);
        INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
            VALUES ('u-q8','org-8','org_admin',1);
        INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
            VALUES ('acct-orgadmin-a','org-a','org_admin',1);
        INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
            VALUES ('acct-orgmember-a','org-a','org_member',1);
        INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled)
            VALUES ('acct-internal-member','org-a','org_member',1);
        INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, user_id, organization_id, is_service_account)
            VALUES ('k-member-a','t1','SENTINEL-HASH-139-MEMBER-A',1,'agw-test139-memb','u-member-a','org-a',0);
        INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, user_id, organization_id, is_service_account)
            VALUES ('k-a4','t1','SENTINEL-HASH-139-A4',1,'agw-test139-a4','u-a4','org-4',0);
        INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, user_id, organization_id, is_service_account)
            VALUES ('k-a6','t1','SENTINEL-HASH-139-A6',1,'agw-test139-a6','u-a6','org-6',0);
        """
    )
    for index in range(1, 7):
        conn.execute(
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status) "
            "VALUES (?, 't1', 'internal', ?, ?, ?, 1, 'active')",
            (f"u-a{index}", f"a{index}", f"管理员{index}", f"管理员{index}"),
        )
        conn.execute(
            "INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status) "
            "VALUES (?, 't1', 'internal', ?, ?, ?, 1, 'active')",
            (f"u-b{index}", f"b{index}", f"成员{index}", f"成员{index}"),
        )
        conn.execute(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) "
            "VALUES (?, ?, 'org_admin', 1)",
            (f"u-a{index}", f"org-{index}"),
        )
        conn.execute(
            "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) "
            "VALUES (?, ?, 'org_member', 1)",
            (f"u-b{index}", f"org-{index}"),
        )
    conn.commit()
    conn.close()


class OrgMemberAccessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        self.config_path = root / "gateway-config.json"
        self.calls_path = root / "gateway-calls.jsonl"
        self.stub_path = root / "fake_gateway.py"

        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.perm = PermissionStore(self.admin)
        _create_keys_db(self.keys)

        def add_account(login: str, kind: str, role: str | None = None, account_id: str | None = None) -> str:
            account, _ = self.store.create_account(
                login, kind, login, created_by="bootstrap", account_id=account_id, invite=False
            )
            if role:
                self.perm.set_role(account["id"], role, updated_by="test")
            return account["id"]

        self.root_id = add_account("root139", "internal", "platform_admin")
        add_account("orgadmin-a", "external", account_id="acct-orgadmin-a")
        add_account("orgmember-a", "external", account_id="acct-orgmember-a")
        add_account("ops139", "internal", "ops", account_id="acct-ops")
        add_account("cost139", "internal", "cost_admin", account_id="acct-cost")
        add_account("readonly139", "internal", "internal_readonly", account_id="acct-readonly")
        add_account("member139", "internal", "internal_member", account_id="acct-internal-member")
        # 业务用户的登录账号（用于移除成员后仍在、以及 user.disable 登录账号同步）。
        for uid in ("u-member-a", "u-a4", "u-a6"):
            conn_admin = sqlite3.connect(self.admin)
            conn_admin.execute(
                "INSERT INTO admin_accounts (id, kind, login_name, display_name, status, must_change_password, created_by, created_at) "
                "VALUES (?, 'internal', ?, ?, 'active', 0, 'test', '2027-01-01T00:00:00Z')",
                (uid, uid + "-login", uid),
            )
            conn_admin.commit()
            conn_admin.close()

        conn = sqlite3.connect(self.registry)
        conn.executescript(
            """
            CREATE TABLE admin_changes (
                change_id TEXT PRIMARY KEY, payload_sha256 TEXT, ts TEXT, actor TEXT,
                source_ip TEXT, reason TEXT, ops_json TEXT, result TEXT, category TEXT,
                scope TEXT, detail TEXT, changes_json TEXT
            );
            """
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.usage)
        conn.executescript(
            """
            CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE usage_daily (
                day TEXT, org_id TEXT, org_kind TEXT, project_id TEXT, application_id TEXT,
                virtual_key_id TEXT, model TEXT, provider TEXT, endpoint_id TEXT,
                status_code INTEGER, calls INTEGER, failed INTEGER, rejected INTEGER,
                tokens_in INTEGER, tokens_out INTEGER, cached_tokens INTEGER,
                not_captured INTEGER, last_ts TEXT
            );
            INSERT INTO usage_meta VALUES ('day_offset_minutes', '0');
            """
        )
        conn.commit()
        conn.close()

        self.config_path.write_text(json.dumps({"calls": str(self.calls_path)}), encoding="utf-8")
        self.stub_path.write_text(
            STUB_TEMPLATE.replace("__CONFIG_PATH__", repr(str(self.config_path))),
            encoding="utf-8",
        )
        self.stub_path.chmod(0o755)

        self.session_ctx = self._ctx(self.root_id, "root139", "internal")
        self.gateway_reload = mock.AsyncMock()
        self.record_reload = mock.AsyncMock()
        self.plans: dict = {}
        self.patches = [
            mock.patch.object(auth_context, "_AUTH_STORE", self.store),
            mock.patch.object(auth_context, "_AUTH_STORE_CHECKED", True),
            mock.patch.object(auth_context, "_AUTH_STORE_ERROR", False),
            mock.patch.object(auth_context, "_PERMISSION_STORE", self.perm),
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
            mock.patch.object(main, "GATEWAY_BIN", str(self.stub_path)),
            mock.patch.object(main, "IMPACT_WINDOW_DAYS", 30),
            mock.patch.object(main, "_session", side_effect=lambda request: self.session_ctx),
            mock.patch.object(main, "_role_of", side_effect=self._role_of),
            mock.patch.object(main, "_gateway_reload", new=self.gateway_reload),
            mock.patch.object(main, "_record_reload", new=self.record_reload),
            mock.patch.object(main, "_plans", self.plans),
        ]
        for patcher in self.patches:
            patcher.start()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    # ── 夹具助手 ────────────────────────────────────────────────────────────

    def _role_of(self, account_id: str | None) -> str | None:
        if not account_id:
            return None
        stored = self.perm.get_role(account_id)
        if stored in ("platform_admin", "ops", "cost_admin", "internal_readonly", "machine"):
            return stored
        derived = bindings.derived_org_role(main, account_id)
        return derived if derived is not None else stored

    @staticmethod
    def _ctx(account_id: str, login: str, kind: str) -> dict:
        return {
            "account_id": account_id,
            "login_name": login,
            "display_name": login,
            "kind": kind,
            "session_id": "sess-139-" + login,
        }

    def _as_root(self) -> None:
        self.session_ctx = self._ctx(self.root_id, "root139", "internal")

    def _as(self, account_id: str, login: str, kind: str = "external") -> None:
        self.session_ctx = self._ctx(account_id, login, kind)

    def _calls(self) -> list[dict]:
        if not self.calls_path.exists():
            return []
        return [
            json.loads(line)
            for line in self.calls_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _plan_calls(self) -> list[dict]:
        return [call for call in self._calls() if call["plan"]]

    def _apply_calls(self) -> list[dict]:
        return [call for call in self._calls() if not call["plan"]]

    def _members(self, org_id: str) -> dict[str, tuple[str, bool]]:
        conn = sqlite3.connect(self.keys)
        try:
            return {
                row[0]: (row[1], bool(row[2]))
                for row in conn.execute(
                    "SELECT user_id, user_role, enabled FROM organization_memberships WHERE organization_id = ?",
                    (org_id,),
                ).fetchall()
            }
        finally:
            conn.close()

    def _user_state(self, user_id: str) -> tuple | None:
        conn = sqlite3.connect(self.keys)
        try:
            row = conn.execute(
                "SELECT enabled, status FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            return (int(row[0]), str(row[1])) if row else None
        finally:
            conn.close()

    def _key_enabled(self, key_id: str) -> int:
        conn = sqlite3.connect(self.keys)
        try:
            row = conn.execute("SELECT enabled FROM virtual_keys WHERE id = ?", (key_id,)).fetchone()
            return int(row[0])
        finally:
            conn.close()

    def _audit_rows(self) -> list[tuple]:
        conn = sqlite3.connect(self.registry)
        try:
            return [
                tuple(row)
                for row in conn.execute(
                    "SELECT change_id, result, category, actor, ops_json FROM admin_changes ORDER BY rowid"
                ).fetchall()
            ]
        finally:
            conn.close()

    def _admin_account_status(self, account_id: str) -> str:
        conn = sqlite3.connect(self.admin)
        try:
            row = conn.execute(
                "SELECT status FROM admin_accounts WHERE id = ?", (account_id,)
            ).fetchone()
            return str(row[0])
        finally:
            conn.close()

    async def _plan(self, ops: list[dict], reason: str = "组织成员维护") -> httpx.Response:
        return await self.client.post("/api/change/plan", json={"ops": ops, "reason": reason})

    async def _apply(self, token: str) -> httpx.Response:
        return await self.client.post("/api/change/apply", json={"change_token": token})

    async def _plan_apply_ok(self, ops: list[dict], reason: str = "组织成员维护") -> dict:
        plan = await self._plan(ops, reason)
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"], body)
        self.assertTrue(body["change_token"], body)
        applied = await self._apply(body["change_token"])
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        return applied.json()

    # ── AC-1 页面组织成员维护 ───────────────────────────────────────────────

    async def test_ac1_platform_admin_member_lifecycle_with_preview_cancel_and_no_reload(self):
        add_op = {
            "op": "org.member.upsert",
            "user_id": "u-added",
            "organization_id": "org-a",
            "user_role": "org_member",
            "enabled": True,
        }
        plan = await self._plan([add_op], "添加组织成员")
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"])
        self.assertIs(body["report"]["reload_required"], False, "身份库操作不需要重载")
        self.assertTrue(body["impact"]["available"], body.get("impact"))
        self.assertTrue(body["confirm"]["confirmable"], body.get("confirm"))
        token = body["change_token"]
        self.assertTrue(token)
        # 取消（只预览不应用）：成员列表、登记库审计与调用次数均零变化。
        self.assertNotIn("u-added", self._members("org-a"))
        self.assertEqual(self._audit_rows(), [])
        self.assertEqual(len(self._apply_calls()), 0)
        self.gateway_reload.assert_not_called()

        applied = await self._apply(token)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["exit_code"], 0)
        self.assertIs(applied.json()["reload"]["called"], False)
        self.gateway_reload.assert_not_called()
        self.record_reload.assert_not_awaited()
        self.assertEqual(self._members("org-a")["u-added"], ("org_member", True))

        org_detail = await self.client.get("/api/organizations/org-a")
        self.assertEqual(org_detail.status_code, 200, org_detail.text)
        members = {row["user_id"]: row for row in org_detail.json()["members"]}
        self.assertEqual(
            (members["u-added"]["user_role"], members["u-added"]["enabled"], members["u-added"]["user_enabled"]),
            ("org_member", True, True),
        )
        user_detail = await self.client.get("/api/users/u-added")
        self.assertEqual(user_detail.status_code, 200, user_detail.text)
        self.assertIn("org-a", [row["organization_id"] for row in user_detail.json()["organizations"]])
        self.assertTrue(
            any(
                event.get("source") == "change" and event.get("result") == "applied"
                for event in user_detail.json()["timeline"]
            ),
            user_detail.json()["timeline"],
        )
        audits = self._audit_rows()
        self.assertEqual(len(audits), 1)
        change_id, result, category, actor, ops_json = audits[0]
        self.assertTrue(change_id.startswith("c_"), change_id)
        self.assertEqual((result, category, actor), ("applied", "permission", self.root_id))
        self.assertIn("org.member.upsert", ops_json)

        # 改角色 → 停用成员关系 → 启用成员关系 → 移除，每步走同一预览确认链路。
        steps = [
            (
                {
                    "op": "org.member.upsert",
                    "user_id": "u-added",
                    "organization_id": "org-a",
                    "user_role": "org_admin",
                    "enabled": True,
                },
                ("org_admin", True),
            ),
            (
                {
                    "op": "org.member.upsert",
                    "user_id": "u-added",
                    "organization_id": "org-a",
                    "user_role": "org_admin",
                    "enabled": False,
                },
                ("org_admin", False),
            ),
            (
                {
                    "op": "org.member.upsert",
                    "user_id": "u-added",
                    "organization_id": "org-a",
                    "user_role": "org_admin",
                    "enabled": True,
                },
                ("org_admin", True),
            ),
        ]
        for op, expected in steps:
            result = await self._plan_apply_ok([op])
            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(self._members("org-a")["u-added"], expected)

        removed = await self._plan_apply_ok(
            [
                {
                    "op": "org.member.remove",
                    "user_id": "u-added",
                    "organization_id": "org-a",
                }
            ]
        )
        self.assertEqual(removed["exit_code"], 0)
        self.assertNotIn("u-added", self._members("org-a"))
        self.gateway_reload.assert_not_called()
        self.record_reload.assert_not_awaited()
        self.assertTrue(all(row[1] == "applied" for row in self._audit_rows()))

        # 取消另一个成员的移除预览：零变化。
        count_before = len(self._audit_rows())
        cancel = await self._plan(
            [{"op": "org.member.remove", "user_id": "u-member-a", "organization_id": "org-a"}]
        )
        self.assertEqual(cancel.status_code, 200, cancel.text)
        self.assertTrue(cancel.json()["report"]["ok"])
        self.assertIn("u-member-a", self._members("org-a"))
        self.assertEqual(len(self._audit_rows()), count_before)
        self.assertEqual(len(self._apply_calls()), 5)  # 5 次成功应用，取消不产生应用调用

    async def test_ac1_remove_member_keeps_user_keys_and_login_account(self):
        await self._plan_apply_ok(
            [
                {
                    "op": "org.member.remove",
                    "user_id": "u-member-a",
                    "organization_id": "org-a",
                }
            ],
            "移除组织成员",
        )
        self.assertNotIn("u-member-a", self._members("org-a"))
        self.assertEqual(self._user_state("u-member-a"), (1, "active"), "移除成员关系不删除用户")
        self.assertEqual(self._key_enabled("k-member-a"), 1, "移除成员关系不停用或删除其名下密钥")
        self.assertEqual(self._admin_account_status("u-member-a"), "active", "移除成员关系不删除登录账号")
        account = await self.client.get("/api/auth/accounts/u-member-a")
        self.assertEqual(account.status_code, 200, account.text)
        user_detail = await self.client.get("/api/users/u-member-a")
        self.assertEqual(user_detail.status_code, 200, user_detail.text)
        self.assertEqual([row["id"] for row in user_detail.json()["keys"]], ["k-member-a"])
        self.assertEqual(
            len([row for row in self._audit_rows() if row[1] == "applied"]), 1
        )

    # ── AC-2 对话线成员维护 ─────────────────────────────────────────────────

    async def test_ac2_chat_line_only_platform_admin_and_validation_parity(self):
        self._as_root()
        for name in ("propose_org_member_upsert", "propose_org_member_remove"):
            self.assertTrue(chat_routes._tool_allowed("platform_admin", name, {}), name)
            self.assertIn(name, {item["function"]["name"] for item in chat_routes._tool_schemas("platform_admin")})
        for role in (
            "org_admin",
            "org_member",
            "ops",
            "cost_admin",
            "internal_readonly",
            "internal_member",
            "machine",
        ):
            for name in ("propose_org_member_upsert", "propose_org_member_remove"):
                self.assertFalse(chat_routes._tool_allowed(role, name, {}), (role, name))
                denied = chat_routes.run_tool(name, {}, role=role)
                self.assertFalse(denied["ok"], (role, name))
                self.assertIn("权限", denied["error"], (role, name))

        upsert = chat_write.propose(
            "org_member_upsert", {"user_id": "u-member-a", "organization_id": "org-a"}
        )
        self.assertTrue(upsert["ok"], upsert)
        self.assertEqual(upsert["prefill"]["user_role"], "org_member")
        self.assertTrue(upsert["prefill"]["enabled"])
        remove = chat_write.propose(
            "org_member_remove", {"user_id": "u-member-a", "organization_id": "org-a"}
        )
        self.assertTrue(remove["ok"], remove)
        self.assertEqual(remove["prefill"]["user_role"], "org_member")
        self.assertFalse(
            chat_write.propose("org_member_upsert", {"user_id": "u-member-a"})["ok"],
            "缺少组织编号应被拒",
        )
        missing_member = chat_write.propose(
            "org_member_remove", {"user_id": "u-missing", "organization_id": "org-a"}
        )
        self.assertFalse(missing_member["ok"])
        self.assertIn("不在该组织", missing_member["error"])

        # 非法角色：表单校验与 /api/change/plan 同口径拒绝，零变化、不调网关。
        bad_values = {
            "user_id": "u-member-a",
            "organization_id": "org-a",
            "user_role": "owner",
            "enabled": "true",
        }
        errors = validate_detailed("org_member_upsert", bad_values, chat_write.WRITE_KINDS)
        self.assertTrue(any(item["field"] == "user_role" for item in errors), errors)
        before_calls = len(self._calls())
        bad_plan = await self._plan(
            [
                {
                    "op": "org.member.upsert",
                    "user_id": "u-member-a",
                    "organization_id": "org-a",
                    "user_role": "owner",
                    "enabled": True,
                }
            ]
        )
        self.assertEqual(bad_plan.status_code, 422, bad_plan.text)
        self.assertEqual(bad_plan.json()["error"], "form_validation_failed")
        self.assertEqual(len(self._calls()), before_calls, "表单校验拒绝不得调网关")
        self.assertEqual(self.plans, {})
        self.assertEqual(self._members("org-a")["u-member-a"], ("org_member", True))

        # 最后管理员冲突在计划报告显示同一文案，不签发令牌、不落库。
        last_admin = await self._plan(
            [{"op": "org.member.remove", "user_id": "u-a1", "organization_id": "org-1"}]
        )
        self.assertEqual(last_admin.status_code, 200, last_admin.text)
        body = last_admin.json()
        self.assertIs(body["report"]["ok"], False)
        self.assertIn(f"{LAST_ADMIN}：org-1", "；".join(body["report"]["errors"]))
        self.assertIsNone(body["change_token"])
        self.assertEqual(self.plans, {})
        self.assertEqual(self._members("org-1")["u-a1"], ("org_admin", True))
        self.assertEqual(self._audit_rows(), [])
        self.assertEqual(len(self._apply_calls()), 0)

    # ── AC-3 最后管理员保护（路线层） ──────────────────────────────────────

    async def test_ac3_member_paths_reject_last_admin_zero_change_then_succeed_after_promotion(self):
        paths = [
            (
                "org-1",
                "u-a1",
                "u-b1",
                {"op": "org.member.remove", "user_id": "u-a1", "organization_id": "org-1"},
                None,
            ),
            (
                "org-2",
                "u-a2",
                "u-b2",
                {
                    "op": "org.member.upsert",
                    "user_id": "u-a2",
                    "organization_id": "org-2",
                    "user_role": "org_member",
                    "enabled": True,
                },
                ("org_member", True),
            ),
            (
                "org-3",
                "u-a3",
                "u-b3",
                {
                    "op": "org.member.upsert",
                    "user_id": "u-a3",
                    "organization_id": "org-3",
                    "user_role": "org_admin",
                    "enabled": False,
                },
                ("org_admin", False),
            ),
            (
                "org-6",
                "u-a6",
                "u-b6",
                {"op": "org.member.remove", "user_id": "u-a6", "organization_id": "org-6"},
                None,
            ),
        ]
        for org_id, admin_id, member_id, op, expected in paths:
            with self.subTest(org=org_id):
                before_members = self._members(org_id)
                audits_before = len(self._audit_rows())
                rejected = await self._plan([op])
                self.assertEqual(rejected.status_code, 200, rejected.text)
                body = rejected.json()
                self.assertIs(body["report"]["ok"], False)
                self.assertIn(f"{LAST_ADMIN}：{org_id}", "；".join(body["report"]["errors"]))
                self.assertIsNone(body["change_token"])
                self.assertEqual(self.plans, {})
                self.assertEqual(self._members(org_id), before_members, "拒绝零变化")
                self.assertEqual(len(self._audit_rows()), audits_before, "拒绝不产生成功审计")
                self.assertEqual(len(self._apply_calls()), len(self._audit_rows()))
                if org_id == "org-6":
                    self.assertEqual(self._user_state("u-a6"), (1, "active"))
                    self.assertEqual(self._key_enabled("k-a6"), 1)
                    self.assertEqual(self._admin_account_status("u-a6"), "active")

                promoted = await self._plan_apply_ok(
                    [
                        {
                            "op": "org.member.upsert",
                            "user_id": member_id,
                            "organization_id": org_id,
                            "user_role": "org_admin",
                            "enabled": True,
                        }
                    ],
                    "提升第二名启用管理员",
                )
                self.assertEqual(promoted["exit_code"], 0)
                succeeded = await self._plan_apply_ok([op], "提升后重试")
                self.assertEqual(succeeded["exit_code"], 0)
                if expected is None:
                    self.assertNotIn(admin_id, self._members(org_id))
                else:
                    self.assertEqual(self._members(org_id)[admin_id], expected)
                latest = self._audit_rows()[-1]
                self.assertEqual(latest[1], "applied")
                self.assertEqual(latest[2], "permission")
                if org_id == "org-6":
                    self.assertEqual(self._user_state("u-a6"), (1, "active"))
                    self.assertEqual(self._key_enabled("k-a6"), 1)
                    self.assertEqual(self._admin_account_status("u-a6"), "active")

    async def test_ac3_user_disable_and_user_upsert_paths_reject_then_succeed_after_promotion(self):
        # 路径④ user.disable：拒绝零变化（用户、密钥、登录账号、事件均不变），提升后成功并同步登录账号与密钥。
        disabled_op = {"op": "user.disable", "id": "u-a4"}
        audits_before = len(self._audit_rows())
        rejected = await self._plan([disabled_op])
        self.assertEqual(rejected.status_code, 200, rejected.text)
        body = rejected.json()
        self.assertIs(body["report"]["ok"], False)
        self.assertIn(f"{LAST_ADMIN}：org-4", "；".join(body["report"]["errors"]))
        self.assertIsNone(body["change_token"])
        self.assertEqual(self._user_state("u-a4"), (1, "active"))
        self.assertEqual(self._key_enabled("k-a4"), 1)
        self.assertEqual(self._admin_account_status("u-a4"), "active")
        self.assertEqual(len(self._audit_rows()), audits_before)
        self.assertEqual(len(self._apply_calls()), 0)

        await self._plan_apply_ok(
            [
                {
                    "op": "org.member.upsert",
                    "user_id": "u-b4",
                    "organization_id": "org-4",
                    "user_role": "org_admin",
                    "enabled": True,
                }
            ],
            "提升第二名启用管理员",
        )
        succeeded = await self._plan_apply_ok([disabled_op], "停用用户")
        self.assertEqual(succeeded["exit_code"], 0)
        self.assertEqual(self._user_state("u-a4"), (0, "disabled"))
        self.assertEqual(self._key_enabled("k-a4"), 0, "停用用户级联停用其名下非服务账号密钥")
        self.assertEqual(self._admin_account_status("u-a4"), "disabled", "同步停用同编号登录账号")
        latest = self._audit_rows()[-1]
        self.assertEqual((latest[1], latest[2]), ("applied", "permission"))

        # 路径④第二形态 user.upsert 改停用：拒绝零变化，提升后成功。
        upsert_op = {
            "op": "user.upsert",
            "id": "u-a5",
            "tenant_id": "t1",
            "kind": "internal",
            "login_name": "a5",
            "display_name": "管理员5",
            "enabled": False,
            "status": "disabled",
        }
        rejected_upsert = await self._plan([upsert_op])
        self.assertEqual(rejected_upsert.status_code, 200, rejected_upsert.text)
        body = rejected_upsert.json()
        self.assertIs(body["report"]["ok"], False)
        self.assertIn(f"{LAST_ADMIN}：org-5", "；".join(body["report"]["errors"]))
        self.assertIsNone(body["change_token"])
        self.assertEqual(self._user_state("u-a5"), (1, "active"))
        await self._plan_apply_ok(
            [
                {
                    "op": "org.member.upsert",
                    "user_id": "u-b5",
                    "organization_id": "org-5",
                    "user_role": "org_admin",
                    "enabled": True,
                }
            ],
            "提升第二名启用管理员",
        )
        succeeded_upsert = await self._plan_apply_ok([upsert_op], "停用用户")
        self.assertEqual(succeeded_upsert["exit_code"], 0)
        self.assertEqual(self._user_state("u-a5"), (0, "disabled"))
        self.assertEqual(self._audit_rows()[-1][1], "applied")

    async def test_ac3_apply_time_recheck_rejects_and_records_no_success_audit(self):
        op = {"op": "org.member.remove", "user_id": "u-p8", "organization_id": "org-8"}
        plan = await self._plan([op])
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"], body)
        token = body["change_token"]
        self.assertTrue(token)

        # 预览后、应用前，另一名管理员被直接移出（并发状态变化）。
        conn = sqlite3.connect(self.keys)
        conn.execute(
            "DELETE FROM organization_memberships WHERE user_id = 'u-q8' AND organization_id = 'org-8'"
        )
        conn.commit()
        conn.close()

        applied = await self._apply(token)
        self.assertEqual(applied.status_code, 422, applied.text)
        payload = applied.json()
        self.assertEqual(payload["exit_code"], 2)
        self.assertIs(payload["report"]["ok"], False)
        self.assertIn(f"{LAST_ADMIN}：org-8", payload["detail"])
        self.assertEqual(self._members("org-8")["u-p8"], ("org_admin", True), "应用时重查拒绝并回滚")
        rows = self._audit_rows()
        self.assertEqual(len(rows), 1, "按既有口径只落 rejected 审计")
        self.assertEqual(rows[0][1], "rejected")
        self.assertFalse(any(row[1] == "applied" for row in rows), "拒绝不得出现成功变更审计")

    # ── AC-4 权限范围、租户校验与无越权 ────────────────────────────────────

    async def test_ac4_scope_permissions_and_tenant_rejections_zero_change(self):
        # 绑定本组织的组织管理员（仅 org-a）在本组织维护成功。
        self._as("acct-orgadmin-a", "orgadmin-a")
        await self._plan_apply_ok(
            [
                {
                    "op": "org.member.upsert",
                    "user_id": "u-added",
                    "organization_id": "org-a",
                    "user_role": "org_member",
                    "enabled": True,
                }
            ],
            "组织管理员添加成员",
        )
        self.assertEqual(self._members("org-a")["u-added"], ("org_member", True))

        # 跨组织成员操作 403 零变化，且读接口不泄露其他组织信息。
        calls_before = len(self._calls())
        audits_before = len(self._audit_rows())
        cross = await self._plan(
            [
                {
                    "op": "org.member.upsert",
                    "user_id": "u-admin-b",
                    "organization_id": "org-b",
                    "user_role": "org_member",
                    "enabled": True,
                }
            ]
        )
        self.assertEqual(cross.status_code, 403, cross.text)
        self.assertEqual(cross.json().get("reason"), "out_of_scope")
        self.assertEqual(len(self._calls()), calls_before, "越权拒绝不得调网关")
        self.assertEqual(len(self._audit_rows()), audits_before)
        self.assertEqual(self._members("org-b")["u-admin-b"], ("org_admin", True))
        other_org = await self.client.get("/api/organizations/org-b")
        self.assertEqual(other_org.status_code, 404)
        self.assertNotIn("org-b", other_org.text)
        other_user = await self.client.get("/api/users/u-admin-b")
        self.assertEqual(other_user.status_code, 404)
        own_org = await self.client.get("/api/organizations/org-a")
        self.assertEqual(own_org.status_code, 200, own_org.text)

        # org_member / 只读 / 运维 / 成本管理员 / 内部成员直接提交被拒且零落库。
        denied_roles = [
            ("acct-orgmember-a", "orgmember-a", "org_member", "org-a"),
            ("acct-readonly", "readonly139", "internal_readonly", "org-a"),
            ("acct-ops", "ops139", "ops", "org-a"),
            ("acct-cost", "cost139", "cost_admin", "org-a"),
            ("acct-internal-member", "member139", "internal_member", "org-a"),
        ]
        for account_id, login, role_name, org_id in denied_roles:
            with self.subTest(role=role_name):
                self._as(account_id, login, "internal" if role_name.startswith("internal") else "external")
                calls_before = len(self._calls())
                response = await self._plan(
                    [
                        {
                            "op": "org.member.upsert",
                            "user_id": "u-admin-a",
                            "organization_id": org_id,
                            "user_role": "org_member",
                            "enabled": False,
                        }
                    ]
                )
                self.assertEqual(response.status_code, 403, f"{role_name}: {response.text}")
                self.assertEqual(len(self._calls()), calls_before)
                self.assertEqual(self._members("org-a")["u-admin-a"], ("org_admin", True))

        # 平台超管可维护任意组织（org-b）。
        self._as_root()
        await self._plan_apply_ok(
            [
                {
                    "op": "org.member.upsert",
                    "user_id": "u-added",
                    "organization_id": "org-b",
                    "user_role": "org_member",
                    "enabled": True,
                }
            ],
            "平台超管维护任意组织",
        )
        self.assertEqual(self._members("org-b")["u-added"], ("org_member", True))

        # 不存在用户、不存在组织、租户不一致：计划拒绝且零变化。
        cases = [
            (
                {
                    "op": "org.member.upsert",
                    "user_id": "u-missing",
                    "organization_id": "org-a",
                    "user_role": "org_member",
                    "enabled": True,
                },
                "用户不存在：u-missing",
            ),
            (
                {
                    "op": "org.member.upsert",
                    "user_id": "u-added",
                    "organization_id": "org-missing",
                    "user_role": "org_member",
                    "enabled": True,
                },
                "组织不存在：org-missing",
            ),
            (
                {
                    "op": "org.member.upsert",
                    "user_id": "u-tenant2",
                    "organization_id": "org-a",
                    "user_role": "org_member",
                    "enabled": True,
                },
                "必须在同一个租户",
            ),
        ]
        for op, message in cases:
            with self.subTest(message=message):
                members_before = {org: self._members(org) for org in ("org-a", "org-b")}
                audits_before = len(self._audit_rows())
                response = await self._plan([op])
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertIs(body["report"]["ok"], False)
                self.assertIn(message, "；".join(body["report"]["errors"]))
                self.assertIsNone(body["change_token"])
                self.assertEqual(
                    {org: self._members(org) for org in ("org-a", "org-b")}, members_before
                )
                self.assertEqual(len(self._audit_rows()), audits_before)
                self.assertFalse(any(row[1] == "rejected" for row in self._audit_rows()))


if __name__ == "__main__":
    unittest.main()
