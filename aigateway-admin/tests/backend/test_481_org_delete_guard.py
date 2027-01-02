"""议题 #481：删除组织时受引用保护并留审计快照（管理面路由、确认链路与审计可见性）。

对应 docs/test/481-组织删除引用保护与审计快照.md 的 AC-1 至 AC-4 与风险验证项。
本文件用按网关 admin apply 子进程契约实现的夹具（桩网关）读写临时身份库/登记库，
管理面路由、权限、二次验证、确认投影、审计可见性与对话工具走真实代码；
真实网关的删除判定、快照与拒绝审计口径由
`gateway/src/admin_apply/tests/org_delete_guard_tests.rs` 在 CI 覆盖。
口令、哈希与令牌全部是明显测试哨兵；不读取 .local/ 或 keys/，不写死端口与绝对日期。
"""

from __future__ import annotations

import hashlib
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
from server.auth import password_reset as password_reset_routes
from server.auth.permissions import PermissionStore
from server.auth.store import AuthStore, LoginRateLimiter
from server.chat import routes as chat_routes
from server.chat import tools as chat_tools
from server.chat import write as chat_write

PASSWORD = "StrongPassw0rd!481"
SENSITIVE_NEEDLES = (
    "SENTINEL-HASH-481",
    "SENTINEL-META-481",
    "SENTINEL-INVITE-TOKEN-HASH",
    "key_hash",
    "password_hash",
)

STUB_TEMPLATE = r'''#!/usr/bin/env python3
import json
import sqlite3
import sys

CALLS_PATH = __CALLS_PATH__
ORG_DISPLAY_COLUMNS = ("name", "cost_center", "contact_name", "contact_email", "models")


def table_columns(conn, table):
    try:
        return {row[1] for row in conn.execute("PRAGMA table_info(" + table + ")").fetchall()}
    except sqlite3.Error:
        return set()


def org_snapshot(row, columns):
    row_keys = set(row.keys())
    data = {
        "id": row["id"],
        "tenant_id": row["tenant_id"] if "tenant_id" in row_keys else None,
        "kind": row["kind"],
        "enabled": bool(row["enabled"]),
    }
    for column in ORG_DISPLAY_COLUMNS:
        if column not in columns:
            continue
        value = row[column] if column in row_keys else None
        if column == "models" and isinstance(value, str) and value:
            try:
                value = json.loads(value)
            except ValueError:
                value = None
        data[column] = value
    return data


def org_delete_check(conn, org_id):
    org_row = conn.execute("SELECT * FROM organizations WHERE id = ?", (org_id,)).fetchone()
    if org_row is None:
        return None, None, ["组织不存在：" + org_id]
    org_cols = table_columns(conn, "organizations")
    team_cols = table_columns(conn, "teams")
    key_cols = table_columns(conn, "virtual_keys")
    user_cols = table_columns(conn, "users")
    membership_cols = table_columns(conn, "organization_memberships")
    snapshot = org_snapshot(org_row, org_cols)

    teams = []
    if "teams" in {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}:
        for row in conn.execute(
            "SELECT * FROM teams WHERE organization_id = ? ORDER BY id", (org_id,)
        ).fetchall():
            item = {"id": row["id"]}
            if "name" in team_cols:
                item["name"] = row["name"]
            if "team_alias" in team_cols:
                item["team_alias"] = row["team_alias"]
            item["enabled"] = bool(row["enabled"])
            project_count = conn.execute(
                "SELECT COUNT(*) FROM projects WHERE team_id = ?", (row["id"],)
            ).fetchone()[0]
            item["project_count"] = int(project_count)
            teams.append(item)

    keys = []
    key_sql = (
        "SELECT k.* FROM virtual_keys k LEFT JOIN teams t ON t.id = k.team_id "
        "WHERE COALESCE(k.organization_id, t.organization_id) = ? ORDER BY k.id"
    )
    for row in conn.execute(key_sql, (org_id,)).fetchall():
        item = {"id": row["id"]}
        item["key_prefix"] = row["key_prefix"] if "key_prefix" in key_cols else None
        item["key_alias"] = row["key_alias"] if "key_alias" in key_cols else None
        item["enabled"] = bool(row["enabled"])
        keys.append(item)

    members = []
    member_sql = (
        "SELECT m.user_id, m.enabled AS membership_enabled, m.user_role, "
        "u.login_name, u.display_name "
        "FROM organization_memberships m LEFT JOIN users u ON u.id = m.user_id "
        "WHERE m.organization_id = ? ORDER BY m.user_id"
    )
    for row in conn.execute(member_sql, (org_id,)).fetchall():
        members.append(
            {
                "user_id": row["user_id"],
                "login_name": row["login_name"] if "login_name" in user_cols else None,
                "display_name": row["display_name"] if "display_name" in user_cols else None,
                "user_role": row["user_role"] if "user_role" in membership_cols else None,
                "enabled": bool(row["membership_enabled"]),
            }
        )

    errors = []
    if bool(org_row["enabled"]):
        errors.append("启用中的组织不可删除，请先停用：" + org_id)
    if teams:
        labels = "、".join(
            (team.get("name") or team.get("team_alias") or team["id"]) + "（" + team["id"] + "）"
            for team in teams
        )
        errors.append(
            "组织仍有团队引用 %d 个：%s（项目请先按既有规则清理，不单列阻断类别）"
            % (len(teams), labels)
        )
    if keys:
        labels = "、".join(
            (key.get("key_prefix") or key["id"]) + "（" + key["id"] + "）" for key in keys
        )
        errors.append("组织仍有密钥引用 %d 个：%s" % (len(keys), labels))
    info = {
        "id": org_id,
        "enabled": bool(org_row["enabled"]),
        "blocking": {"teams": teams, "keys": keys},
        "member_impact": {"count": len(members), "members": members},
    }
    return snapshot, info, errors


def scope_for_doc(doc):
    affected = doc.get("affected_orgs")
    if isinstance(affected, list):
        return ",".join(str(item) for item in affected)
    ids = []
    for op in doc.get("ops") or []:
        if not isinstance(op, dict):
            continue
        if str(op.get("op") or "").startswith("org."):
            target = str(op.get("id") or "")
            if target:
                ids.append(target)
    return ",".join(sorted(set(ids))) if ids else None


def category_for(doc):
    ops = [str(op.get("op") or "") for op in doc.get("ops") or [] if isinstance(op, dict)]
    if ops and all(name.startswith("key.") for name in ops):
        return "key"
    if ops and all(
        name.startswith(("org.", "user.", "team.", "project.", "agent.")) for name in ops
    ):
        return "permission"
    return "config"


def write_audit(registry, doc, result, changes_json, detail):
    conn = sqlite3.connect(registry)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS admin_changes ("
            "change_id TEXT PRIMARY KEY, payload_sha256 TEXT, ts TEXT, actor TEXT, "
            "source_ip TEXT, reason TEXT, ops_json TEXT, result TEXT, category TEXT, "
            "scope TEXT, detail TEXT, changes_json TEXT)"
        )
        change_id = doc.get("change_id") or "c_unknown"
        conn.execute(
            "INSERT OR REPLACE INTO admin_changes "
            "(change_id, payload_sha256, ts, actor, source_ip, reason, ops_json, result, category, scope, detail, changes_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                change_id,
                "hash-" + str(change_id),
                "ts-" + str(change_id),
                doc.get("actor") or "admin",
                doc.get("source_ip") or "",
                doc.get("reason") or "",
                json.dumps(doc.get("ops") or [], ensure_ascii=False),
                result,
                category_for(doc),
                scope_for_doc(doc),
                detail,
                changes_json,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def build_state(conn, doc):
    changes = []
    errors = []
    cache = {}
    for index, op in enumerate(doc.get("ops") or []):
        if not isinstance(op, dict):
            errors.append("操作必须是对象")
            continue
        name = str(op.get("op") or "")
        target = str(op.get("id") or "")
        if name == "org.delete":
            snapshot, info, errs = org_delete_check(conn, target)
            errors.extend(errs)
            entry = {"op": "org.delete", "id": target, "before": snapshot, "after": None}
            if info is not None:
                entry["org_delete"] = info
                if not errs:
                    cache[index] = {
                        "op": "org.delete",
                        "id": target,
                        "snapshot": snapshot,
                        "member_impact": info["member_impact"],
                    }
            changes.append(entry)
        elif name == "org.disable":
            row = conn.execute("SELECT id, enabled FROM organizations WHERE id = ?", (target,)).fetchone()
            if row is None:
                errors.append("组织不存在：" + target)
                before = None
            else:
                before = {"id": target, "enabled": bool(row["enabled"])}
            changes.append({"op": "org.disable", "id": target, "before": before, "after": {"id": target, "enabled": False}})
        elif name == "key.delete":
            row = conn.execute("SELECT id, enabled FROM virtual_keys WHERE id = ?", (target,)).fetchone()
            if row is None:
                errors.append("密钥不存在：" + target)
                before = None
            else:
                before = {"id": target, "enabled": bool(row["enabled"])}
            changes.append({"op": "key.delete", "id": target, "before": before, "after": None})
        elif name == "project.delete":
            row = conn.execute("SELECT id, enabled FROM projects WHERE id = ?", (target,)).fetchone()
            if row is None:
                errors.append("项目不存在：" + target)
                before = None
            else:
                before = {"id": target, "enabled": bool(row["enabled"])}
                if conn.execute("SELECT COUNT(*) FROM virtual_keys WHERE project_id = ?", (target,)).fetchone()[0]:
                    errors.append("项目下还有密钥引用，先清理再删除：" + target)
            changes.append({"op": "project.delete", "id": target, "before": before, "after": None})
        elif name == "team.delete":
            row = conn.execute("SELECT id, enabled FROM teams WHERE id = ?", (target,)).fetchone()
            if row is None:
                errors.append("团队不存在：" + target)
                before = None
            else:
                before = {"id": target, "enabled": bool(row["enabled"])}
                if conn.execute("SELECT COUNT(*) FROM projects WHERE team_id = ?", (target,)).fetchone()[0]:
                    errors.append("团队下还有项目引用，先清理再删除：" + target)
                if conn.execute("SELECT COUNT(*) FROM virtual_keys WHERE team_id = ?", (target,)).fetchone()[0]:
                    errors.append("团队下还有密钥引用，先清理再删除：" + target)
            changes.append({"op": "team.delete", "id": target, "before": before, "after": None})
        else:
            errors.append("不支持的写操作：" + name)
    return changes, errors, cache


def execute_ops(conn, doc, cache):
    audit_entries = []
    for index, op in enumerate(doc.get("ops") or []):
        name = str(op.get("op") or "")
        target = str(op.get("id") or "")
        if name == "org.delete":
            conn.execute("DELETE FROM organization_memberships WHERE organization_id = ?", (target,))
            conn.execute("DELETE FROM organizations WHERE id = ?", (target,))
            audit_entries.append(cache.get(index, {"op": "org.delete", "id": target}))
        elif name == "org.disable":
            conn.execute("UPDATE organizations SET enabled = 0 WHERE id = ?", (target,))
            audit_entries.append({"op": "org.disable", "id": target, "diff": {"enabled": [True, False]}})
        elif name == "key.delete":
            conn.execute("DELETE FROM virtual_keys WHERE id = ?", (target,))
            audit_entries.append({"op": "key.delete", "id": target, "diff": {"enabled": [True, False]}})
        elif name == "project.delete":
            conn.execute("DELETE FROM projects WHERE id = ?", (target,))
            audit_entries.append({"op": "project.delete", "id": target, "diff": {"enabled": [True, False]}})
        elif name == "team.delete":
            conn.execute("DELETE FROM team_memberships WHERE team_id = ?", (target,))
            conn.execute("DELETE FROM teams WHERE id = ?", (target,))
            audit_entries.append({"op": "team.delete", "id": target, "diff": {"enabled": [True, False]}})
    return audit_entries


def main():
    argv = sys.argv[1:]
    plan_only = "--plan" in argv
    registry = argv[argv.index("--registry") + 1]
    keys = argv[argv.index("--keys") + 1]
    doc = json.load(sys.stdin)
    with open(CALLS_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": argv, "plan": plan_only, "doc": doc}, ensure_ascii=False) + "\n")
    conn = sqlite3.connect(keys)
    conn.row_factory = sqlite3.Row
    try:
        changes, errors, cache = build_state(conn, doc)
        ok = not errors
        change_id = doc.get("change_id") or "c_unknown"
        report = {
            "ok": ok,
            "mode": "plan" if plan_only else "apply",
            "change_id": change_id,
            "replayed": False,
            "exit_code": 0 if ok else 2,
            "changes": changes,
            "errors": errors,
            "reload_required": False,
        }
        if not plan_only:
            if not ok:
                write_audit(registry, doc, "rejected", "[]", "；".join(errors)[:500])
            else:
                audit_entries = execute_ops(conn, doc, cache)
                conn.commit()
                write_audit(
                    registry,
                    doc,
                    "applied",
                    json.dumps(audit_entries, ensure_ascii=False),
                    "",
                )
        sys.stdout.write(json.dumps(report, ensure_ascii=False))
        return 0 if ok else 2
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
'''

KEYS_DDL = """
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
"""

REGISTRY_DDL = """
CREATE TABLE admin_changes (
    change_id TEXT PRIMARY KEY, payload_sha256 TEXT, ts TEXT, actor TEXT,
    source_ip TEXT, reason TEXT, ops_json TEXT, result TEXT, category TEXT,
    scope TEXT, detail TEXT, changes_json TEXT
);
CREATE TABLE model_group_visibility (
    model_group_id TEXT NOT NULL, org_id TEXT NOT NULL,
    PRIMARY KEY (model_group_id, org_id)
);
CREATE TABLE quota_policies (
    scope_kind TEXT NOT NULL, scope_id TEXT NOT NULL, period TEXT NOT NULL DEFAULT 'month',
    max_amount_micros INTEGER, max_tokens INTEGER, max_requests INTEGER, rpm INTEGER,
    tpm INTEGER, concurrency INTEGER, limit_mode TEXT NOT NULL DEFAULT 'soft',
    overage_action TEXT NOT NULL DEFAULT 'alert', reason TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (scope_kind, scope_id)
);
"""

USAGE_DDL = """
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


class OrgDeleteGuardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        self.calls_path = root / "gateway-calls.jsonl"
        self.stub_path = root / "fake_gateway.py"

        self.store = AuthStore(str(self.admin))
        self.store.initialize()
        self.perm = PermissionStore(self.admin)

        root_acc, invite = self.store.create_account(
            "root481", "internal", "Root481", created_by="bootstrap"
        )
        self.store.accept_invite(invite["token"], PASSWORD)
        self.root_id = root_acc["id"]
        self.perm.set_role(self.root_id, "platform_admin", updated_by="test")

        def add_account(account_id: str, login: str, kind: str, role: str | None = None) -> str:
            account, _ = self.store.create_account(
                login, kind, login, created_by=self.root_id, account_id=account_id, invite=False
            )
            if role:
                self.perm.set_role(account["id"], role, updated_by="test")
            return account["id"]

        self.account_ops = add_account("acct-ops", "ops481", "internal", "ops")
        self.account_cost = add_account("acct-cost", "cost481", "internal", "cost_admin")
        self.account_readonly = add_account("acct-readonly", "readonly481", "internal", "internal_readonly")
        self.account_member = add_account("acct-member", "member481", "internal", "internal_member")
        add_account("acct-orgadmin-z", "orgadmin-z", "external")
        add_account("acct-orgmember-z", "orgmember-z", "external")
        add_account("acct-orgadmin-x", "orgadmin-x", "external")
        add_account("acct-orgadmin-w", "orgadmin-w", "external")

        conn = sqlite3.connect(self.keys)
        conn.executescript(KEYS_DDL)
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.registry)
        conn.executescript(REGISTRY_DDL)
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.usage)
        conn.executescript(USAGE_DDL)
        conn.commit()
        conn.close()

        self.stub_path.write_text(
            STUB_TEMPLATE.replace("__CALLS_PATH__", repr(str(self.calls_path))),
            encoding="utf-8",
        )
        self.stub_path.chmod(0o755)

        # 公共绑定组织数据：org-z 启用（绑定管理员可见本组织审计），org-w 停用（原管理员失败关闭）。
        self._seed_org("org-z", True, name="绑定组织")
        self._seed_org("org-w", False, name="停用组织")
        self._seed_user("acct-orgadmin-z", "orgadmin-z", "组织管理员Z", True)
        self._seed_user("acct-orgmember-z", "orgmember-z", "组织成员Z", True)
        self._seed_member("acct-orgadmin-z", "org-z", "org_admin", True)
        self._seed_member("acct-orgmember-z", "org-z", "org_member", True)
        self._seed_member("acct-orgadmin-w", "org-w", "org_admin", True)

        self.ctx = self._ctx(self.root_id, "root481", "sess-481-root")
        self.gateway_reload = mock.AsyncMock(
            return_value={"called": True, "ok": True, "detail": None}
        )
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
            mock.patch.object(main, "BACKUP_DIRS", []),
            mock.patch.object(main, "_LOGIN_LIMITER", LoginRateLimiter()),
            mock.patch.object(main, "_REAUTH_LIMITER", LoginRateLimiter()),
            mock.patch.object(password_reset_routes, "_FORGOT_LIMITER", LoginRateLimiter()),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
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

    @staticmethod
    def _ctx(account_id: str, login: str, session_id: str) -> dict:
        return {
            "account_id": account_id,
            "login_name": login,
            "display_name": login,
            "kind": "internal",
            "session_id": session_id,
        }

    def _as(self, account_id: str, login: str) -> None:
        self.ctx = self._ctx(account_id, login, "sess-481-" + login)

    def _as_root(self) -> None:
        self.ctx = self._ctx(self.root_id, "root481", "sess-481-root")

    def _role_of(self, account_id: str | None = None) -> str | None:
        if not account_id:
            return None
        stored = self.perm.get_role(account_id)
        if stored in ("platform_admin", "ops", "cost_admin", "internal_readonly", "machine"):
            return stored
        derived = bindings.derived_org_role(main, account_id)
        return derived if derived is not None else stored

    def _conn(self, path: Path) -> sqlite3.Connection:
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        return conn

    def _seed_org(
        self,
        org_id: str,
        enabled: bool,
        *,
        name: str | None = None,
        cost_center: str | None = None,
        contact_name: str | None = None,
        contact_email: str | None = None,
        models: str | None = None,
        kind: str = "internal",
        tenant_id: str = "t1",
    ) -> None:
        conn = self._conn(self.keys)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO organizations "
                "(id, tenant_id, kind, enabled, name, cost_center, contact_name, contact_email, models) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (org_id, tenant_id, kind, 1 if enabled else 0, name, cost_center, contact_name, contact_email, models),
            )
            conn.commit()
        finally:
            conn.close()

    def _seed_user(
        self,
        user_id: str,
        login_name: str | None = None,
        display_name: str | None = None,
        enabled: bool = True,
        tenant_id: str = "t1",
    ) -> None:
        conn = self._conn(self.keys)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO users "
                "(id, tenant_id, kind, login_name, display_name, name, enabled, status) "
                "VALUES (?,?,'internal',?,?,?,?,?)",
                (
                    user_id,
                    tenant_id,
                    login_name or user_id,
                    display_name or user_id,
                    display_name or user_id,
                    1 if enabled else 0,
                    "active" if enabled else "disabled",
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def _seed_member(self, user_id: str, org_id: str, role: str = "org_member", enabled: bool = True) -> None:
        conn = self._conn(self.keys)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO organization_memberships "
                "(user_id, organization_id, user_role, enabled) VALUES (?,?,?,?)",
                (user_id, org_id, role, 1 if enabled else 0),
            )
            conn.commit()
        finally:
            conn.close()

    def _seed_team(
        self,
        team_id: str,
        org_id: str | None,
        *,
        name: str | None = None,
        team_alias: str | None = None,
        enabled: bool = True,
    ) -> None:
        conn = self._conn(self.keys)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO teams "
                "(id, tenant_id, organization_id, name, team_alias, description, enabled) "
                "VALUES (?,'t1',?,?,?,'desc',?)",
                (team_id, org_id, name, team_alias, 1 if enabled else 0),
            )
            conn.commit()
        finally:
            conn.close()

    def _seed_project(self, project_id: str, team_id: str) -> None:
        conn = self._conn(self.keys)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO projects "
                "(id, tenant_id, team_id, project_alias, name, description, enabled) "
                "VALUES (?,'t1',?,NULL,?,'desc',1)",
                (project_id, team_id, project_id),
            )
            conn.commit()
        finally:
            conn.close()

    def _seed_key(
        self,
        key_id: str,
        *,
        org_id: str | None = None,
        team_id: str | None = None,
        prefix: str | None = None,
        alias: str | None = None,
        enabled: bool = True,
    ) -> None:
        conn = self._conn(self.keys)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO virtual_keys "
                "(id, tenant_id, key_hash, enabled, key_prefix, key_alias, user_id, "
                "organization_id, team_id, is_service_account, metadata) "
                "VALUES (?,'t1',?,?,?,?,NULL,?,?,0,?)",
                (
                    key_id,
                    "SENTINEL-HASH-481-" + key_id,
                    1 if enabled else 0,
                    prefix,
                    alias,
                    org_id,
                    team_id,
                    "SENTINEL-META-481-" + key_id,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def _rows(self, path: Path, sql: str, params: tuple = ()) -> list[dict]:
        conn = self._conn(path)
        try:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    def _identity_snapshot(self) -> dict:
        tables = (
            "organizations",
            "users",
            "organization_memberships",
            "teams",
            "team_memberships",
            "projects",
            "virtual_keys",
        )
        return {
            table: [
                tuple(row)
                for row in self._rows(self.keys, f"SELECT * FROM {table} ORDER BY 1, 2")
            ]
            for table in tables
        }

    def _audit_rows(self) -> list[dict]:
        try:
            return self._rows(
                self.registry, "SELECT * FROM admin_changes ORDER BY rowid"
            )
        except sqlite3.Error:
            return []

    def _calls(self) -> list[dict]:
        if not self.calls_path.exists():
            return []
        return [
            json.loads(line)
            for line in self.calls_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _apply_calls(self) -> list[dict]:
        return [call for call in self._calls() if not call["plan"]]

    def _assert_no_sensitive(self, text: str, label: str = "") -> None:
        for needle in SENSITIVE_NEEDLES:
            self.assertNotIn(needle, text, f"{label} 不得泄露敏感字段或哨兵：{needle}")

    def _assert_no_identifiers(self, text: str, needles, label: str = "") -> None:
        leaked = [needle for needle in needles if needle and needle in text]
        self.assertEqual(leaked, [], f"{label} 不得出现可见范围外可识别标识：{leaked}")

    def _seed_audit_row(
        self,
        change_id: str,
        *,
        scope: str | None,
        ops_json: str = "[]",
        changes_json: str = "[]",
        result: str = "applied",
        category: str = "permission",
        detail: str = "",
    ) -> None:
        conn = self._conn(self.registry)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO admin_changes "
                "(change_id, payload_sha256, ts, actor, source_ip, reason, ops_json, result, category, scope, detail, changes_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    change_id,
                    "hash-" + change_id,
                    "ts-" + change_id,
                    "admin",
                    "127.0.0.1",
                    "测试 481",
                    ops_json,
                    result,
                    category,
                    scope,
                    detail,
                    changes_json,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    async def _plan(self, ops: list[dict], *, form: dict | None = None, reason: str = "测试 481"):
        body: dict = {"ops": ops, "reason": reason}
        if form is not None:
            body["form"] = form
        return await self.client.post("/api/change/plan", json=body)

    async def _apply(self, token: str, proof: str | None = None):
        headers = {"X-Reauth-Token": proof} if proof else None
        return await self.client.post("/api/change/apply", json={"change_token": token}, headers=headers)

    async def _reauth(self, token: str, password: str):
        return await self.client.post(
            "/api/auth/reauth", json={"change_token": token, "password": password}
        )

    def _issue_proof(self, token: str) -> str:
        issued = self.store.issue_reauth_token(
            self.root_id,
            self.ctx["session_id"],
            main.REAUTH_SCOPE,
            main._change_context(token),
            300,
        )
        return issued["token"]

    async def _plan_apply_with_reauth(self, ops: list[dict]) -> tuple[httpx.Response, dict, httpx.Response]:
        plan = await self._plan(ops)
        self.assertEqual(plan.status_code, 200, plan.text)
        plan_body = plan.json()
        self.assertTrue(plan_body["report"]["ok"], plan_body)
        token = plan_body.get("change_token")
        self.assertTrue(token, plan_body)
        proof_resp = await self._reauth(token, PASSWORD)
        self.assertEqual(proof_resp.status_code, 200, proof_resp.text)
        applied = await self._apply(token, proof_resp.json()["reauth_token"])
        return plan, plan_body, applied

    @staticmethod
    def _strip_report(body: dict) -> dict:
        report = dict(body["report"])
        report.pop("change_id", None)
        return report

    @staticmethod
    def _sorted_by(items: list[dict], key: str = "id") -> list[dict]:
        return sorted(items, key=lambda item: str(item.get(key) or ""))

    # ── AC-1：预览一次列全、成员影响面、阻断与零变化 ─────────────────────────

    async def test_ac1_preview_lists_all_team_and_key_refs_member_impact_and_blocks_confirm(self):
        self._as_root()
        # A 多类别；B 仅密钥；C 仅团队；D 无引用；E 启用中；另有无关组织对照
        self._seed_org("org-a", False, name="甲组织")
        self._seed_org("org-b", False, name="乙组织")
        self._seed_org("org-c", False, name="丙组织")
        self._seed_org("org-d", False, name="丁组织")
        self._seed_org("org-e", True, name="戊组织")
        self._seed_org("org-other", False, name="无关组织")
        for user_id, login, display_name, enabled in [
            ("u-1", "alice", "Alice", True),
            ("u-2", "bob", "Bob", True),
            ("u-3", "carol", "Carol", False),
            ("u-4", "dave", "Dave", True),
        ]:
            self._seed_user(user_id, login, display_name, enabled)
        self._seed_team("tm-a1", "org-a", name="平台组", team_alias=None, enabled=True)
        self._seed_team("tm-a2", "org-a", name="运维组", team_alias="ops-alias", enabled=False)
        self._seed_project("p-a1", "tm-a1")
        self._seed_key("k-a1", org_id="org-a", prefix="agw-p1", alias="主密钥", enabled=True)
        self._seed_key("k-a2", team_id="tm-a1", prefix="agw-p2", alias=None, enabled=False)
        self._seed_key("k-b1", org_id="org-b", prefix="agw-b1", alias=None, enabled=True)
        self._seed_key("k-other", org_id="org-other", prefix="agw-other", alias=None, enabled=True)
        self._seed_team("tm-c1", "org-c", name="仅团队团队", enabled=True)
        self._seed_member("u-3", "org-a", "org_member", False)
        self._seed_member("u-1", "org-a", "org_admin", True)
        self._seed_member("u-2", "org-a", "org_member", True)
        self._seed_member("u-1", "org-d", "org_admin", True)
        self._seed_member("u-2", "org-d", "org_member", True)
        self._seed_member("u-4", "org-e", "org_admin", True)

        detail_resp = await self.client.get("/api/organizations/org-a")
        self.assertEqual(detail_resp.status_code, 200, detail_resp.text)
        detail_body = detail_resp.json()
        list_resp = await self.client.get("/api/organizations")
        self.assertEqual(list_resp.status_code, 200, list_resp.text)
        list_rows = {row["id"]: row for row in list_resp.json()["organizations"]}

        before = self._identity_snapshot()
        audit_before = self._audit_rows()

        expectations = {
            "org-a": {"ok": False},
            "org-b": {"ok": False},
            "org-c": {"ok": False},
            "org-d": {"ok": True},
            "org-e": {"ok": False},
            "org-missing": {"ok": False},
        }
        seen: dict[str, dict] = {}
        for org_id, expected in expectations.items():
            page = await self._plan([{"op": "org.delete", "id": org_id}], reason="页面预览 " + org_id)
            chat = await self._plan(
                [{"op": "org.delete", "id": org_id}],
                form={"kind": "org_delete", "values": {"id": org_id}},
                reason="对话预览 " + org_id,
            )
            for label, response in (("页面", page), ("对话", chat)):
                self.assertEqual(response.status_code, 200, f"{label}/{org_id}: {response.text}")
                body = response.json()
                self._assert_no_sensitive(response.text, f"{label}/{org_id}")
                self.assertIs(body["report"]["ok"], expected["ok"], f"{label}/{org_id}")
                self.assertFalse(body["report"]["reload_required"], f"{label}/{org_id}")
                change = body["report"]["changes"][0]
                self.assertEqual(change["op"], "org.delete", f"{label}/{org_id}")
                self.assertEqual(change["id"], org_id, f"{label}/{org_id}")
                confirm = body["confirm"]
                if expected["ok"]:
                    self.assertTrue(confirm["confirmable"], f"{label}/{org_id}: {confirm}")
                    self.assertEqual(confirm["missing"], [], f"{label}/{org_id}")
                    self.assertIn("org.delete", confirm["what"], f"{label}/{org_id}")
                    self.assertIn("不涉及（这份变更动的是身份库", confirm["model_groups"], f"{label}/{org_id}")
                    self.assertEqual(confirm["reload"], "不需要重载", f"{label}/{org_id}")
                    token = body.get("change_token")
                    self.assertTrue(token, f"{label}/{org_id}: 可确认应签发令牌")
                    self.assertIn(token, self.plans, f"{label}/{org_id}")
                    self.assertTrue(body["reauth"]["required"], f"{label}/{org_id}")
                    self.assertEqual(body["reauth"]["ops"], ["org.delete"], f"{label}/{org_id}")
                else:
                    self.assertIs(confirm["confirmable"], False, f"{label}/{org_id}: {confirm}")
                    self.assertIsNone(body.get("change_token"), f"{label}/{org_id}")
                    self.assertNotEqual(confirm["missing"], [], f"{label}/{org_id}")
                    self.assertTrue(confirm["missing"], f"{label}/{org_id}: 必须写入拒绝原因")
                    missing_text = "\n".join(str(item) for item in confirm["missing"])
                    for error in body["report"]["errors"]:
                        self.assertIn(str(error), missing_text, f"{label}/{org_id}")
            # 两线口径一致：report（去掉随机 change_id）、confirm、impact 与 org_delete 一致
            page_body, chat_body = page.json(), chat.json()
            self.assertEqual(self._strip_report(page_body), self._strip_report(chat_body), org_id)
            self.assertEqual(page_body["confirm"], chat_body["confirm"], org_id)
            self.assertEqual(page_body["impact"], chat_body["impact"], org_id)
            self.assertEqual(
                page_body["report"]["changes"][0].get("org_delete"),
                chat_body["report"]["changes"][0].get("org_delete"),
                org_id,
            )
            seen[org_id] = page_body

        # A：全部团队/密钥与成员影响面一次列全，有阻断不可确认
        body_a = seen["org-a"]
        errors_a = "\n".join(body_a["report"]["errors"])
        self.assertTrue(any("团队" in e and "2" in e for e in body_a["report"]["errors"]), errors_a)
        self.assertTrue(any("密钥" in e and "2" in e for e in body_a["report"]["errors"]), errors_a)
        for needle in ("平台组", "运维组", "agw-p1", "agw-p2"):
            self.assertIn(needle, errors_a)
        info_a = body_a["report"]["changes"][0]["org_delete"]
        self.assertEqual(info_a["id"], "org-a")
        self.assertIs(info_a["enabled"], False)
        self.assertEqual(
            self._sorted_by(info_a["blocking"]["teams"]),
            [
                {"id": "tm-a1", "name": "平台组", "team_alias": None, "enabled": True, "project_count": 1},
                {"id": "tm-a2", "name": "运维组", "team_alias": "ops-alias", "enabled": False, "project_count": 0},
            ],
        )
        self.assertEqual(
            self._sorted_by(info_a["blocking"]["keys"]),
            [
                {
                    "id": "k-a1",
                    "key_prefix": "agw-p1",
                    "key_alias": "主密钥",
                    "enabled": True,
                },
                {
                    "id": "k-a2",
                    "key_prefix": "agw-p2",
                    "key_alias": None,
                    "enabled": False,
                },
            ],
        )
        self.assertEqual(info_a["member_impact"]["count"], 3)
        members_a = info_a["member_impact"]["members"]
        self.assertEqual([m["user_id"] for m in members_a], ["u-1", "u-2", "u-3"])
        self.assertEqual(
            members_a,
            [
                {"user_id": "u-1", "login_name": "alice", "display_name": "Alice", "user_role": "org_admin", "enabled": True},
                {"user_id": "u-2", "login_name": "bob", "display_name": "Bob", "user_role": "org_member", "enabled": True},
                {"user_id": "u-3", "login_name": "carol", "display_name": "Carol", "user_role": "org_member", "enabled": False},
            ],
        )
        # 字段白名单：team/key/member 条目只出现设计列出的字段
        self.assertEqual(
            set(info_a["blocking"]["teams"][0]),
            {"id", "name", "team_alias", "enabled", "project_count"},
        )
        self.assertEqual(set(info_a["blocking"]["keys"][0]), {"id", "key_prefix", "key_alias", "enabled"})
        self.assertEqual(
            set(members_a[0]),
            {"user_id", "login_name", "display_name", "user_role", "enabled"},
        )
        # 可见行内跨范围归属标识：平台超管原始展示团队/密钥/成员标识，但预览不列项目编号、
        # 不出现范围外组织/团队/密钥标识，也不出现归属/来源字段（COO 2027-01-02 新规）。
        self.assertIn("平台组", errors_a)
        self.assertIn("agw-p1", errors_a)
        body_a_text = json.dumps(body_a, ensure_ascii=False)
        info_a_text = json.dumps(info_a, ensure_ascii=False)
        for field in ("team_id", "project_id", "owner_project_id", "default_project_id", "subject_id", "agent_id"):
            self.assertNotIn('"' + field + '"', info_a_text, f"删除预览不得出现归属/来源字段 {field}")
        for needle in ("org-other", "k-other", "agw-other", "p-a1"):
            self.assertNotIn(needle, body_a_text, f"删除预览不得出现范围外或项目可识别标识 {needle}")
        # 与组织详情/列表/停用影响面同一口径
        self.assertEqual(len(detail_body["members"]), info_a["member_impact"]["count"])
        self.assertEqual(len(detail_body["teams"]), len(info_a["blocking"]["teams"]))
        self.assertEqual(
            sum(team["project_count"] for team in info_a["blocking"]["teams"]),
            len(detail_body["projects"]),
        )
        self.assertEqual(len(detail_body["keys"]), len(info_a["blocking"]["keys"]))
        self.assertEqual(list_rows["org-a"]["subject_count"], info_a["member_impact"]["count"])
        self.assertEqual(list_rows["org-a"]["key_count"], len(info_a["blocking"]["keys"]))
        impact_a = body_a["impact"]
        self.assertTrue(impact_a["available"])
        self.assertEqual(impact_a["organizations"], [{"org_id": "org-a"}])
        self.assertEqual(impact_a["subjects"], info_a["member_impact"]["count"])
        self.assertEqual(impact_a["keys"], len(info_a["blocking"]["keys"]))

        # B 仅密钥；C 仅团队
        info_b = seen["org-b"]["report"]["changes"][0]["org_delete"]
        self.assertEqual(info_b["blocking"]["teams"], [])
        self.assertEqual([k["id"] for k in info_b["blocking"]["keys"]], ["k-b1"])
        self.assertIn("agw-b1", "\n".join(seen["org-b"]["report"]["errors"]))
        info_c = seen["org-c"]["report"]["changes"][0]["org_delete"]
        self.assertEqual(info_c["blocking"]["keys"], [])
        self.assertEqual([t["id"] for t in info_c["blocking"]["teams"]], ["tm-c1"])
        self.assertIn("仅团队团队", "\n".join(seen["org-c"]["report"]["errors"]))

        # D 无引用：只列将随删成员影响面，可进入确认
        info_d = seen["org-d"]["report"]["changes"][0]["org_delete"]
        self.assertEqual(info_d["blocking"], {"teams": [], "keys": []})
        self.assertEqual(
            info_d["member_impact"],
            {
                "count": 2,
                "members": [
                    {"user_id": "u-1", "login_name": "alice", "display_name": "Alice", "user_role": "org_admin", "enabled": True},
                    {"user_id": "u-2", "login_name": "bob", "display_name": "Bob", "user_role": "org_member", "enabled": True},
                ],
            },
        )

        # E 启用中：提示先停用，仍列成员影响面
        errors_e = "\n".join(seen["org-e"]["report"]["errors"])
        self.assertIn("启用中的组织不可删除，请先停用：org-e", errors_e)
        info_e = seen["org-e"]["report"]["changes"][0]["org_delete"]
        self.assertIs(info_e["enabled"], True)
        self.assertEqual(info_e["member_impact"]["count"], 1)

        # 不存在：统一提示未找到，不带 org_delete
        missing_change = seen["org-missing"]["report"]["changes"][0]
        self.assertIn("组织不存在：org-missing", "\n".join(seen["org-missing"]["report"]["errors"]))
        self.assertNotIn("org_delete", missing_change)
        self.assertNotIn("启用中的组织不可删除", "\n".join(seen["org-missing"]["report"]["errors"]))

        # 预览只读零变化；预览被拒不写审计；只有可确认的 D（页面与对话两次预览）进了计划表
        self.assertEqual(self._identity_snapshot(), before)
        self.assertEqual(self._audit_rows(), audit_before)
        self.assertTrue(all(call["plan"] for call in self._calls()), "预览阶段不得调用 apply")
        self.assertEqual(self._apply_calls(), [])
        self.gateway_reload.assert_not_awaited()
        self.record_reload.assert_not_awaited()
        self.assertEqual(len(self.plans), 2, "只有可确认的 D 页面与对话预览签发计划")
        for entry in self.plans.values():
            self.assertEqual(entry["doc"]["ops"], [{"op": "org.delete", "id": "org-d"}])

    # ── AC-1 / AC-4：应用阶段被拒审计、零变化与并发复查 ────────────────────

    async def test_ac1_ac4_apply_recheck_rejected_writes_readable_detail_and_scope(self):
        self._as_root()
        self._seed_org("org-p", False, name="并发组织")
        self._seed_org("org-q", False, name="预览拒绝组织")
        self._seed_user("u-p", "p1", "P1", True)
        self._seed_member("u-p", "org-p", "org_admin", True)
        self._seed_team("tm-q", "org-q", name="预览拒绝团队", enabled=True)

        plan = await self._plan([{"op": "org.delete", "id": "org-p"}])
        self.assertEqual(plan.status_code, 200, plan.text)
        plan_body = plan.json()
        self.assertTrue(plan_body["report"]["ok"], plan_body)
        token = plan_body["change_token"]
        self.assertTrue(token)

        # 预览后、应用前并发新增团队：应用阶段复查拒绝
        self._seed_team("tm-p", "org-p", name="并发新增团队", enabled=True)
        proof = self._issue_proof(token)
        applied = await self._apply(token, proof)
        self.assertEqual(applied.status_code, 422, applied.text)
        applied_body = applied.json()
        self.assertEqual(applied_body["exit_code"], 2, applied_body)
        self.assertIs(applied_body["report"]["ok"], False)
        self.assertIn("并发新增团队", str(applied_body.get("detail") or ""))
        self.assertIn("并发新增团队", "\n".join(applied_body["report"]["errors"]))
        org_delete = applied_body["report"]["changes"][0]["org_delete"]
        self.assertEqual([t["id"] for t in org_delete["blocking"]["teams"]], ["tm-p"])
        self.assertIn(
            "团队",
            "\n".join(applied_body["report"]["errors"]),
        )

        # 零变化：组织、成员关系与并发新增团队都保留，没有被删
        self.assertEqual(
            self._rows(self.keys, "SELECT id FROM organizations WHERE id='org-p'"),
            [{"id": "org-p"}],
        )
        self.assertEqual(
            self._rows(
                self.keys,
                "SELECT user_id FROM organization_memberships WHERE organization_id='org-p'",
            ),
            [{"user_id": "u-p"}],
        )
        self.assertEqual(
            self._rows(self.keys, "SELECT id FROM teams WHERE id='tm-p'"),
            [{"id": "tm-p"}],
        )

        # 被拒审计：result rejected、changes_json=[]、detail 可读、scope=被删组织、无敏感
        rows = self._audit_rows()
        self.assertEqual(len(rows), 1, rows)
        row = rows[0]
        self.assertEqual(row["change_id"], plan_body["change_id"])
        self.assertEqual(row["result"], "rejected")
        self.assertEqual(row["category"], "permission")
        self.assertEqual(row["changes_json"], "[]")
        self.assertEqual(row["scope"], "org-p")
        self.assertIn("并发新增团队", row["detail"])
        self.assertIn("tm-p", row["detail"], "平台超管被拒 detail 保持原始团队标识")
        self.assertLessEqual(len(row["detail"]), 500)
        self.assertTrue(row["detail"].strip())
        self._assert_no_sensitive(row["detail"], "被拒审计")
        self.assertFalse(any(item["result"] == "applied" for item in rows))
        listed = await self.client.get("/api/changes?limit=50")
        self.assertEqual(listed.status_code, 200, listed.text)
        listed_row = {r["change_id"]: r for r in listed.json()["changes"]}[plan_body["change_id"]]
        self.assertEqual(listed_row["result"], "rejected")
        self.assertEqual(listed_row["detail"], row["detail"])
        self.assertEqual(listed_row["changes"], [])

        # 预览阶段被拒不写审计：只做只读 --plan
        audit_before = len(self._audit_rows())
        calls_before = len(self._calls())
        preview_rejected = await self._plan([{"op": "org.delete", "id": "org-q"}])
        self.assertEqual(preview_rejected.status_code, 200, preview_rejected.text)
        preview_body = preview_rejected.json()
        self.assertIs(preview_body["report"]["ok"], False)
        self.assertIs(preview_body["confirm"]["confirmable"], False)
        self.assertIsNone(preview_body.get("change_token"))
        self.assertEqual(len(self._audit_rows()), audit_before, "预览被拒不写审计")
        self.assertEqual(len(self._calls()), calls_before + 1)
        self.assertTrue(self._calls()[-1]["plan"])

    # ── AC-2：启用中不可删、停用后可删并清理成员、清理引用、404 与不存在 ─────

    async def test_ac2_enabled_rejected_disabled_deletes_and_refs_cleanup(self):
        self._as_root()
        self._seed_org("org-e", True, name="启用组织")
        self._seed_org("org-d", False, name="停用组织")
        self._seed_org("org-a", False, name="有引用组织")
        self._seed_org("org-b", False, name="对照组织")
        self._seed_user("u-admin", "admin-e", "管理员E", True)
        self._seed_member("u-admin", "org-e", "org_admin", True)
        self._seed_member("u-admin", "org-d", "org_admin", True)
        self._seed_member("u-admin", "org-a", "org_admin", True)
        self._seed_team("tm-a", "org-a", name="清理团队", enabled=True)
        self._seed_project("p-a", "tm-a")
        self._seed_key("k-a", org_id="org-a", prefix="agw-a", enabled=True)
        self._seed_team("tm-b", "org-b", name="对照团队", enabled=True)
        self._seed_key("k-b", org_id="org-b", prefix="agw-b", enabled=True)
        self._seed_member("u-b", "org-b", "org_admin", True)

        # 启用中组织：预览与提交（无令牌的直接提交）均拒绝、提示先停用、零变化
        before = self._identity_snapshot()
        plan_e = await self._plan([{"op": "org.delete", "id": "org-e"}])
        self.assertEqual(plan_e.status_code, 200, plan_e.text)
        body_e = plan_e.json()
        self.assertIs(body_e["report"]["ok"], False)
        self.assertIn("启用中的组织不可删除，请先停用：org-e", "\n".join(body_e["report"]["errors"]))
        self.assertIs(body_e["confirm"]["confirmable"], False)
        self.assertIsNone(body_e.get("change_token"))
        self.assertEqual(body_e["report"]["changes"][0]["org_delete"]["enabled"], True)
        direct = await self._apply("forged-token-481")
        self.assertEqual(direct.status_code, 422, direct.text)
        self.assertEqual(self._identity_snapshot(), before, "启用中组织拒绝后零变化")
        self.assertEqual(self._audit_rows(), [], "预览与无效令牌不写审计")
        self.assertEqual(self._apply_calls(), [])

        # 停用 E → 无引用可删（含启用中 org_admin 不被 #139 阻拦）
        disable_plan = await self._plan([{"op": "org.disable", "id": "org-e"}])
        disable_body = disable_plan.json()
        self.assertTrue(disable_body["report"]["ok"], disable_body)
        self.assertFalse(disable_body["reauth"]["required"])
        disabled = await self._apply(disable_body["change_token"])
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertEqual(
            self._rows(self.keys, "SELECT enabled FROM organizations WHERE id='org-e'"),
            [{"enabled": 0}],
        )
        _, delete_plan, delete_resp = await self._plan_apply_with_reauth(
            [{"op": "org.delete", "id": "org-e"}]
        )
        self.assertEqual(delete_resp.status_code, 200, delete_resp.text)
        delete_body = delete_resp.json()
        self.assertEqual(delete_body["exit_code"], 0)
        self.assertEqual(delete_body["reload"], {"called": False, "ok": None, "detail": None})
        self.assertEqual(
            self._rows(self.keys, "SELECT id FROM organizations WHERE id='org-e'"), []
        )
        self.assertEqual(
            self._rows(
                self.keys,
                "SELECT user_id FROM organization_memberships WHERE organization_id='org-e'",
            ),
            [],
            "成员关系随组织删除",
        )
        self.assertEqual(
            self._rows(self.keys, "SELECT id FROM users WHERE id='u-admin'"),
            [{"id": "u-admin"}],
            "不删除用户",
        )
        self.gateway_reload.assert_not_awaited()

        # 重复使用变更令牌：422 零变化
        replay = await self._apply(
            delete_plan["change_token"],
            self._issue_proof(delete_plan["change_token"]),
        )
        self.assertEqual(replay.status_code, 422, replay.text)
        self.assertEqual(replay.json()["error"], "change_token_used")

        # 目录消失、详情与直接访问提示未找到；删除后与不存在组织同一 404 响应
        orgs = await self.client.get("/api/organizations")
        self.assertEqual(orgs.status_code, 200, orgs.text)
        self.assertNotIn("org-e", [row["id"] for row in orgs.json()["organizations"]])
        detail_e = await self.client.get("/api/organizations/org-e")
        self.assertEqual(detail_e.status_code, 404, detail_e.text)
        self.assertEqual(detail_e.json(), {"error": "organization_not_found"})
        detail_missing = await self.client.get("/api/organizations/org-missing")
        self.assertEqual(detail_missing.status_code, 404)
        self.assertEqual(detail_missing.json(), detail_e.json())
        detail_b = await self.client.get("/api/organizations/org-b")
        self.assertEqual(detail_b.status_code, 200, detail_b.text)

        # 已停用 D（含启用中组织管理员，成员关系不预先清理）可直接删除
        _, _, d_resp = await self._plan_apply_with_reauth(
            [{"op": "org.delete", "id": "org-d"}]
        )
        self.assertEqual(d_resp.status_code, 200, d_resp.text)
        self.assertEqual(
            self._rows(self.keys, "SELECT id FROM organizations WHERE id='org-d'"), []
        )
        self.assertEqual(
            self._rows(
                self.keys,
                "SELECT user_id FROM organization_memberships WHERE organization_id='org-d'",
            ),
            [],
        )

        # 有引用 A：拒绝 → 清理密钥、项目、团队 → 删除成功
        plan_a = await self._plan([{"op": "org.delete", "id": "org-a"}])
        body_a = plan_a.json()
        self.assertIs(body_a["report"]["ok"], False)
        info_a = body_a["report"]["changes"][0]["org_delete"]
        self.assertEqual(info_a["blocking"]["teams"][0]["id"], "tm-a")
        self.assertEqual(info_a["blocking"]["teams"][0]["project_count"], 1)
        self.assertEqual(info_a["blocking"]["keys"][0]["id"], "k-a")
        self.assertIsNone(body_a.get("change_token"))
        for op in (
            {"op": "key.delete", "id": "k-a"},
            {"op": "project.delete", "id": "p-a"},
            {"op": "team.delete", "id": "tm-a"},
        ):
            _, _, cleanup_resp = await self._plan_apply_with_reauth([op])
            self.assertEqual(cleanup_resp.status_code, 200, f"{op}: {cleanup_resp.text}")
        self.assertEqual(self._rows(self.keys, "SELECT id FROM virtual_keys WHERE id='k-a'"), [])
        self.assertEqual(self._rows(self.keys, "SELECT id FROM projects WHERE id='p-a'"), [])
        self.assertEqual(self._rows(self.keys, "SELECT id FROM teams WHERE id='tm-a'"), [])
        _, _, a_resp = await self._plan_apply_with_reauth([{"op": "org.delete", "id": "org-a"}])
        self.assertEqual(a_resp.status_code, 200, a_resp.text)
        self.assertEqual(
            self._rows(self.keys, "SELECT id FROM organizations WHERE id='org-a'"), []
        )
        self.assertEqual(
            self._rows(
                self.keys,
                "SELECT user_id FROM organization_memberships WHERE organization_id='org-a'",
            ),
            [],
        )
        # 不误伤对照组织 B
        self.assertEqual(
            self._rows(self.keys, "SELECT id FROM organizations WHERE id='org-b'"),
            [{"id": "org-b"}],
        )
        self.assertEqual(
            self._rows(self.keys, "SELECT id FROM teams WHERE organization_id='org-b'"),
            [{"id": "tm-b"}],
        )
        self.assertEqual(
            self._rows(self.keys, "SELECT id FROM virtual_keys WHERE organization_id='org-b'"),
            [{"id": "k-b"}],
        )

        # 不存在的组织：统一未找到、零变化、无审计
        audit_before = len(self._audit_rows())
        snapshot_before = self._identity_snapshot()
        missing = await self._plan([{"op": "org.delete", "id": "org-missing"}])
        missing_body = missing.json()
        self.assertIs(missing_body["report"]["ok"], False)
        self.assertIn("组织不存在：org-missing", "\n".join(missing_body["report"]["errors"]))
        self.assertNotIn("org_delete", missing_body["report"]["changes"][0])
        self.assertIs(missing_body["confirm"]["confirmable"], False)
        self.assertIsNone(missing_body.get("change_token"))
        self.assertEqual(self._identity_snapshot(), snapshot_before)
        self.assertEqual(len(self._audit_rows()), audit_before)
        self.assertEqual((await self.client.get("/api/organizations/org-missing")).status_code, 404)

    # ── AC-3：权限边界与跨组织不泄露存在性 ────────────────────────────────

    async def test_ac3_only_platform_admin_can_preview_submit_and_cross_org_no_leak(self):
        self._as_root()
        self._seed_org("org-d", False, name="待删组织")
        self._seed_org("org-b", False, name="另一组织")
        self._seed_user("u-d", "d1", "D1", True)
        self._seed_member("u-d", "org-d", "org_admin", True)
        before = self._identity_snapshot()
        audit_before = self._audit_rows()

        negatives = [
            (self.account_ops, "ops481", "ops"),
            (self.account_cost, "cost481", "cost_admin"),
            (self.account_readonly, "readonly481", "internal_readonly"),
            (self.account_member, "member481", "internal_member"),
            ("acct-orgadmin-z", "orgadmin-z", "org_admin"),
            ("acct-orgmember-z", "orgmember-z", "org_member"),
        ]
        for account_id, login, role in negatives:
            self._as(account_id, login)
            bodies = []
            for org_id in ("org-d", "org-b", "org-missing"):
                response = await self._plan([{"op": "org.delete", "id": org_id}])
                self.assertEqual(response.status_code, 403, f"{role}/{org_id}: {response.text}")
                bodies.append(response.json())
            self.assertEqual(
                bodies[1], bodies[0], f"{role}: 跨组织必须同一响应不泄露存在性"
            )
            self.assertEqual(
                bodies[2], bodies[0], f"{role}: 不存在组织必须同一响应不泄露存在性"
            )
            for item in bodies:
                item_text = json.dumps(item, ensure_ascii=False)
                self.assertNotIn("org_delete", item_text, f"{role}: 403 不得带删除清单")
                self.assertNotIn("blocking", item_text, f"{role}: 403 不得带阻断清单")
                self.assertNotIn("member_impact", item_text, f"{role}: 403 不得带成员影响面")
                self.assertNotIn("org-d", item_text, f"{role}: 403 不得泄露组织编号")
                self.assertNotIn("org-b", item_text, f"{role}: 403 不得泄露组织编号")
                self.assertNotIn("待删组织", item_text, f"{role}: 403 不得泄露组织名称")
            self.assertEqual(self._apply_calls(), [], f"{role}: 不得进入网关应用")
            # 对话写工具：入口不可见且直接调用被拒
            self.assertFalse(
                chat_routes._tool_allowed(role, "propose_org_delete", {}),
                f"{role}: 不得具备 propose_org_delete 工具权限",
            )
            schemas = {item["function"]["name"] for item in chat_routes._tool_schemas(role)}
            self.assertNotIn("propose_org_delete", schemas, f"{role}: 不得暴露删除组织工具")
            denied_tool = chat_routes.run_tool("propose_org_delete", {"id": "org-d"}, role=role)
            self.assertFalse(denied_tool["ok"], f"{role}: {denied_tool}")
            self.assertIn("权限", denied_tool["error"], f"{role}: {denied_tool}")

        self.assertEqual(self._identity_snapshot(), before, "无权限直接提交零变化")
        self.assertEqual(self._audit_rows(), audit_before)
        self.assertEqual(self._calls(), [], "无权限提交不得调用网关")
        self.gateway_reload.assert_not_awaited()

        # 平台超管可见入口、可预览并进入二次验证
        self._as_root()
        self.assertTrue(chat_routes._tool_allowed("platform_admin", "propose_org_delete", {}))
        schemas = {item["function"]["name"] for item in chat_routes._tool_schemas("platform_admin")}
        self.assertIn("propose_org_delete", schemas)
        proposed = chat_routes.run_tool("propose_org_delete", {"id": "org-d"}, role="platform_admin")
        self.assertTrue(proposed["ok"], proposed)
        self.assertEqual(proposed["op"], "org.delete")
        plan = await self._plan([{"op": "org.delete", "id": "org-d"}])
        self.assertEqual(plan.status_code, 200, plan.text)
        body = plan.json()
        self.assertTrue(body["report"]["ok"], body)
        self.assertTrue(body["change_token"])
        self.assertTrue(body["reauth"]["required"])
        self.assertEqual(body["reauth"]["ops"], ["org.delete"])

    # ── AC-3：取消与各类二次验证失败零变化，成功留可查审计 ─────────────────

    async def test_ac3_reauth_cancel_missing_wrong_expired_consumed_zero_change_and_success(self):
        self._as_root()
        self._seed_org("org-d", False, name="二次验证组织")
        self._seed_user("u-d", "d1", "D1", True)
        self._seed_member("u-d", "org-d", "org_admin", True)
        before = self._identity_snapshot()

        plan = await self._plan([{"op": "org.delete", "id": "org-d"}])
        self.assertEqual(plan.status_code, 200, plan.text)
        plan_body = plan.json()
        self.assertTrue(plan_body["report"]["ok"], plan_body)
        self.assertTrue(plan_body["reauth"]["required"])
        self.assertEqual(plan_body["reauth"]["ops"], ["org.delete"])
        token = plan_body["change_token"]
        self.assertTrue(token)
        self.assertEqual(len(self._calls()), 1, "预览只调用一次 --plan")

        # 取消：不调用应用、零变化、无审计
        self.assertEqual(self._identity_snapshot(), before)
        self.assertEqual(self._audit_rows(), [])
        self.assertEqual(self._apply_calls(), [])

        # 缺少二次验证
        missing = await self._apply(token)
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json()["error"], "reauth_required")
        self.assertEqual(self._identity_snapshot(), before)
        self.assertEqual(self._audit_rows(), [])
        self.assertEqual(self._apply_calls(), [])

        # 错误二次验证：密码不正确
        wrong = await self._reauth(token, "wrong-password-481")
        self.assertEqual(wrong.status_code, 401, wrong.text)
        self.assertEqual(wrong.json()["error"], "invalid_credentials")
        self.assertEqual(self._identity_snapshot(), before)

        # 伪造二次验证凭证
        forged = await self._apply(token, "forged-proof-481")
        self.assertEqual(forged.status_code, 403, forged.text)
        self.assertEqual(forged.json()["error"], "reauth_invalid")
        self.assertEqual(self._identity_snapshot(), before)
        self.assertEqual(self._audit_rows(), [])

        # 过期二次验证
        expired_proof = self._issue_proof(token)
        conn = sqlite3.connect(self.admin)
        conn.execute(
            "UPDATE admin_reauth_tokens SET expires_at = 0 WHERE token_hash = ?",
            (hashlib.sha256(expired_proof.encode()).hexdigest(),),
        )
        conn.commit()
        conn.close()
        expired = await self._apply(token, expired_proof)
        self.assertEqual(expired.status_code, 403, expired.text)
        self.assertEqual(expired.json()["error"], "reauth_expired")
        self.assertEqual(self._identity_snapshot(), before)
        self.assertEqual(self._audit_rows(), [])

        # 已使用过的二次验证
        consumed_proof = self._issue_proof(token)
        ok_consumed, _ = self.store.consume_reauth_token(
            consumed_proof,
            self.root_id,
            self.ctx["session_id"],
            main.REAUTH_SCOPE,
            main._change_context(token),
        )
        self.assertTrue(ok_consumed)
        consumed = await self._apply(token, consumed_proof)
        self.assertEqual(consumed.status_code, 403, consumed.text)
        self.assertEqual(consumed.json()["error"], "reauth_consumed")
        self.assertEqual(self._identity_snapshot(), before)
        self.assertEqual(self._audit_rows(), [])
        self.assertEqual(self._apply_calls(), [], "二次验证未通过不得调用应用")

        # 正确二次验证：成功删除并留可查审计（无敏感信息）
        fresh = await self._reauth(token, PASSWORD)
        self.assertEqual(fresh.status_code, 200, fresh.text)
        proof = fresh.json()["reauth_token"]
        applied = await self._apply(token, proof)
        self.assertEqual(applied.status_code, 200, applied.text)
        applied_body = applied.json()
        self.assertNotIn(PASSWORD, applied.text)
        self.assertNotIn(proof, applied.text)
        self.assertEqual(applied_body["exit_code"], 0)
        self.assertEqual(applied_body["reload"], {"called": False, "ok": None, "detail": None})
        self.assertEqual(self._rows(self.keys, "SELECT id FROM organizations WHERE id='org-d'"), [])
        self.assertEqual(
            self._rows(
                self.keys,
                "SELECT user_id FROM organization_memberships WHERE organization_id='org-d'",
            ),
            [],
        )
        rows = self._audit_rows()
        self.assertEqual(len(rows), 1, rows)
        row = rows[0]
        self.assertEqual(row["change_id"], plan_body["change_id"])
        self.assertEqual(row["result"], "applied")
        self.assertEqual(row["category"], "permission")
        self.assertEqual(row["actor"], self.root_id)
        self.assertEqual(row["scope"], "org-d")
        self.assertTrue(row["ts"])
        self._assert_no_sensitive(row["changes_json"], "成功审计")
        self._assert_no_sensitive(row["detail"], "成功审计")
        changes = json.loads(row["changes_json"])
        self.assertEqual(len(changes), 1)
        self.assertEqual(set(changes[0]), {"op", "id", "snapshot", "member_impact"})
        self.assertNotIn("diff", changes[0])
        self.assertEqual(changes[0]["snapshot"]["id"], "org-d")
        self.assertIs(changes[0]["snapshot"]["enabled"], False)
        self.assertEqual(changes[0]["member_impact"]["count"], 1)

        # 重复使用变更令牌：422 零变化
        replay = await self._apply(token, proof)
        self.assertEqual(replay.status_code, 422, replay.text)
        self.assertEqual(replay.json()["error"], "change_token_used")
        self.assertEqual(len(self._audit_rows()), 1)
        self.assertNotIn(token, self.plans)

    # ── AC-4：成功审计快照/成员影响面、旧审计行与可见性 ────────────────────

    async def test_ac4_audit_snapshot_member_impact_legacy_row_and_visibility_by_role(self):
        self._as_root()
        self._seed_org(
            "org-x",
            False,
            name="研发一部",
            cost_center="CC-481",
            contact_name="张三",
            contact_email="owner-481@example.com",
            models='["m-a","m-b"]',
        )
        self._seed_user("u-1", "alice", "Alice", True)
        self._seed_user("u-2", "bob", "Bob", True)
        self._seed_user("u-3", "carol", "Carol", False)
        self._seed_user("u-x", "xadmin", "XAdmin", True)
        self._seed_member("u-3", "org-x", "org_member", False)
        self._seed_member("u-1", "org-x", "org_admin", True)
        self._seed_member("u-2", "org-x", "org_member", True)
        self._seed_member("acct-orgadmin-x", "org-x", "org_admin", True)
        # 绑定本组织（启用中）的其他组织管理员：org-z 可见本组织，org-x 已停用/删除后不可见。
        self._seed_user("acct-orgadmin-x", "orgadmin-x", "组织管理员X", True)
        self._seed_org("org-w-disabled", False, name="停用绑定组织")
        self._seed_member("acct-orgadmin-w", "org-w-disabled", "org_admin", True)

        detail_resp = await self.client.get("/api/organizations/org-x")
        self.assertEqual(detail_resp.status_code, 200, detail_resp.text)
        detail_body = detail_resp.json()

        # 成功删除 org-x（经预览确认 + 二次验证）
        _, plan_body, applied = await self._plan_apply_with_reauth(
            [{"op": "org.delete", "id": "org-x"}]
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        change_id = plan_body["change_id"]

        # 旧审计行（无 snapshot/member_impact，只有旧 diff）与绑定组织相关记录
        conn = self._conn(self.registry)
        try:
            conn.execute(
                "INSERT INTO admin_changes (change_id, payload_sha256, ts, actor, source_ip, reason, "
                "ops_json, result, category, scope, detail, changes_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "c-legacy-481",
                    "hash-legacy",
                    "ts-legacy",
                    "admin",
                    "127.0.0.1",
                    "旧记录",
                    '[{"op":"org.delete","id":"org-old"}]',
                    "applied",
                    "permission",
                    "org-old",
                    "",
                    '[{"op":"org.delete","id":"org-old","diff":{"enabled":[false,false]}}]',
                ),
            )
            conn.execute(
                "INSERT INTO admin_changes (change_id, payload_sha256, ts, actor, source_ip, reason, "
                "ops_json, result, category, scope, detail, changes_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "c-scope-z-481",
                    "hash-z",
                    "ts-z",
                    "admin",
                    "127.0.0.1",
                    "本组织记录",
                    '[{"op":"org.member.remove","id":"u-1@org-z"}]',
                    "applied",
                    "permission",
                    "org-z",
                    "",
                    "[]",
                ),
            )
            conn.commit()
        finally:
            conn.close()

        # 平台超管：审计快照/成员影响面与删除前详情逐项一致
        listed = await self.client.get("/api/changes?limit=100")
        self.assertEqual(listed.status_code, 200, listed.text)
        self._assert_no_sensitive(listed.text, "/api/changes")
        rows = {row["change_id"]: row for row in listed.json()["changes"]}
        row = rows[change_id]
        self.assertEqual(row["result"], "applied")
        self.assertEqual(row["category"], "permission")
        self.assertEqual(row["scope"], ["org-x"])
        self.assertEqual(row["actor"], self.root_id)
        self.assertTrue(row["ts"])
        self._assert_no_sensitive(json.dumps(row, ensure_ascii=False), "变更记录")
        changes = row["changes"]
        self.assertEqual(len(changes), 1)
        entry = changes[0]
        self.assertEqual(set(entry), {"op", "id", "snapshot", "member_impact"})
        self.assertNotIn("diff", entry)
        self.assertEqual(entry["op"], "org.delete")
        self.assertEqual(entry["id"], "org-x")
        expected_snapshot = {
            key: detail_body["organization"].get(key)
            for key in (
                "id",
                "tenant_id",
                "kind",
                "enabled",
                "name",
                "cost_center",
                "contact_name",
                "contact_email",
                "models",
            )
        }
        self.assertEqual(entry["snapshot"], expected_snapshot)
        self.assertIs(entry["snapshot"]["enabled"], False)
        expected_members = [
            {
                "user_id": member["user_id"],
                "login_name": member.get("login_name"),
                "display_name": member.get("display_name"),
                "user_role": member["user_role"],
                "enabled": member["enabled"],
            }
            for member in sorted(detail_body["members"], key=lambda item: item["user_id"])
        ]
        self.assertEqual(
            entry["member_impact"],
            {"count": len(expected_members), "members": expected_members},
        )
        self.assertEqual(
            [member["user_id"] for member in entry["member_impact"]["members"]],
            sorted(member["user_id"] for member in detail_body["members"]),
        )
        # 平台超管保持原始展示：快照/成员影响面可识别标识原样返回，审计行不含归属/来源字段。
        for needle in ("研发一部", "CC-481", "张三", "owner-481@example.com", "alice", "Alice", "u-1"):
            self.assertIn(needle, listed.text, f"平台超管 /api/changes 保持原始展示 {needle}")
        listed_payload = json.dumps(
            [item["changes"] for item in listed.json()["changes"]], ensure_ascii=False
        )
        for field in ("team_id", "project_id", "owner_project_id", "default_project_id", "subject_id", "agent_id"):
            self.assertNotIn('"' + field + '"', listed_payload, f"/api/changes 审计行不得出现归属/来源字段 {field}")

        # 旧审计行旧格式保留：仍带 diff、不带 snapshot/member_impact
        legacy = rows["c-legacy-481"]
        self.assertEqual(
            legacy["changes"],
            [{"op": "org.delete", "id": "org-old", "diff": {"enabled": [False, False]}}],
        )
        self.assertNotIn("snapshot", legacy["changes"][0])
        self.assertEqual(legacy["detail"], "")

        # 内部只读可见 permission 类；运维（配置类）与成本管理员（价格与配额类）不可见
        for account_id, login, should_see in (
            (self.account_readonly, "readonly481", True),
            (self.account_ops, "ops481", False),
            (self.account_cost, "cost481", False),
        ):
            self._as(account_id, login)
            response = await self.client.get("/api/changes?limit=100")
            self.assertEqual(response.status_code, 200, f"{login}: {response.text}")
            found = {r["change_id"]: r for r in response.json()["changes"]}
            if should_see:
                self.assertIn(change_id, found, login)
                self.assertEqual(found[change_id]["changes"][0]["snapshot"], expected_snapshot)
                self.assertIn("c-legacy-481", found, login)
            else:
                self.assertNotIn(change_id, found, login)
                self.assertNotIn("c-legacy-481", found, login)
                self.assertNotIn("c-scope-z-481", found, login)

        # 绑定启用中组织管理员：按 scope 与启用中组织交集可见；可见行不含范围外组织/团队/
        # 项目/归属标识，可见性与计数不变（COO 2027-01-02 新规、#143 D-3 口径）。
        self._as("acct-orgadmin-z", "orgadmin-z")
        bound_list = await self.client.get("/api/changes?limit=100")
        self.assertEqual(bound_list.status_code, 200, bound_list.text)
        bound_ids = {r["change_id"] for r in bound_list.json()["changes"]}
        self.assertIn("c-scope-z-481", bound_ids)
        self.assertNotIn(change_id, bound_ids, "不得看到其他组织的删除审计")
        self.assertNotIn("c-legacy-481", bound_ids)
        self.assertEqual(len(bound_list.json()["changes"]), 1, "绑定组织管理员可见行计数不变")
        self.assertTrue(
            all(
                row.get("scope") and "org-z" in row["scope"]
                for row in bound_list.json()["changes"]
            ),
            "绑定组织管理员只能看到 scope 含本组织的记录",
        )
        out_of_scope = (
            "org-x", "研发一部", "CC-481", "张三", "owner-481@example.com", "m-a", "m-b",
            "alice", "bob", "carol", "org-old", "xadmin", "XAdmin",
        )
        self._assert_no_identifiers(bound_list.text, out_of_scope, "绑定组织管理员 /api/changes")
        bound_payload = json.dumps(bound_list.json(), ensure_ascii=False)
        for field in ("team_id", "project_id", "owner_project_id", "default_project_id", "subject_id", "agent_id"):
            self.assertNotIn('"' + field + '"', bound_payload, f"绑定组织管理员可见行不得出现归属/来源字段 {field}")

        # 被删/停用组织的原管理员：绑定失效失败关闭
        self._as("acct-orgadmin-x", "orgadmin-x")
        deleted_admin = await self.client.get("/api/changes?limit=100")
        self.assertEqual(deleted_admin.status_code, 403, deleted_admin.text)
        self._as("acct-orgadmin-w", "orgadmin-w")
        disabled_admin = await self.client.get("/api/changes?limit=100")
        self.assertEqual(disabled_admin.status_code, 403, disabled_admin.text)

        # 对话 list_changes：透传新字段，按既有审计角色裁剪
        self._as_root()
        tool_rows = {r["change_id"]: r for r in chat_tools.dispatch("list_changes", {"limit": 100}, role="platform_admin")["changes"]}
        self.assertIn(change_id, tool_rows)
        self.assertEqual(tool_rows[change_id]["category"], "permission")
        self.assertEqual(tool_rows[change_id]["changes"][0]["snapshot"], expected_snapshot)
        self.assertEqual(
            tool_rows[change_id]["changes"][0]["member_impact"],
            {"count": len(expected_members), "members": expected_members},
        )
        self.assertEqual(tool_rows["c-legacy-481"]["changes"][0]["diff"], {"enabled": [False, False]})
        self.assertEqual(tool_rows[change_id]["changes"][0]["snapshot"]["name"], "研发一部")
        self.assertIn("alice", json.dumps(tool_rows, ensure_ascii=False), "对话 list_changes 原始展示成员标识")
        readonly_tool = {
            r["change_id"]: r
            for r in chat_tools.dispatch("list_changes", {"limit": 100}, role="internal_readonly")["changes"]
        }
        self.assertIn(change_id, readonly_tool)
        self.assertEqual(
            readonly_tool[change_id]["changes"][0]["snapshot"]["tenant_id"], expected_snapshot["tenant_id"]
        )
        self.assertEqual(readonly_tool[change_id]["changes"][0]["snapshot"]["name"], "研发一部")
        for role in ("ops", "cost_admin"):
            trimmed = chat_tools.dispatch("list_changes", {"limit": 100}, role=role)
            self.assertTrue(trimmed["ok"], (role, trimmed))
            ids = {r["change_id"] for r in trimmed["changes"]}
            self.assertNotIn(change_id, ids, role)
            self.assertNotIn("c-legacy-481", ids, role)
            self._assert_no_identifiers(
                json.dumps(trimmed, ensure_ascii=False),
                ("研发一部", "owner-481@example.com", "alice", "u-1"),
                f"{role} list_changes",
            )

    # ── 可见行内跨范围归属标识/来源字段（COO 2027-01-02 新规、#143 D-3 口径）──────

    async def test_attribution_preview_and_audit_platform_admin_keeps_raw_identifiers(self):
        self._as_root()
        self._seed_org(
            "org-a",
            False,
            name="甲组织-481",
            cost_center="CC-A-481",
            contact_name="联系人A-481",
            contact_email="owner-a-481@example.com",
            models='["m-a-481"]',
        )
        self._seed_org("org-d", False, name="丁组织-481")
        self._seed_org("org-other", False, name="无关组织-481")
        for user_id, login, display_name in [
            ("u-a-481", "alice481", "Alice481"),
            ("u-d-481", "dave481", "Dave481"),
            ("u-other-481", "other481", "Other481"),
        ]:
            self._seed_user(user_id, login, display_name, True)
        self._seed_team("tm-a-481", "org-a", name="平台组-481", team_alias="platform-alias-481", enabled=True)
        self._seed_project("p-a-481", "tm-a-481")
        self._seed_key("k-a-481", org_id="org-a", prefix="agw-a-481", alias="主密钥-481", enabled=True)
        self._seed_member("u-a-481", "org-a", "org_admin", True)
        self._seed_member("u-d-481", "org-d", "org_admin", True)
        self._seed_team("tm-other-481", "org-other", name="其他团队-481", enabled=True)
        self._seed_project("p-other-481", "tm-other-481")
        self._seed_key("k-other-481", org_id="org-other", prefix="agw-other-481", alias="其他密钥-481", enabled=True)
        self._seed_member("u-other-481", "org-other", "org_member", True)
        out_of_scope = (
            "org-other", "tm-other-481", "其他团队-481", "p-other-481",
            "k-other-481", "agw-other-481", "其他密钥-481", "u-other-481", "other481", "Other481",
        )
        attribution_fields = (
            "team_id", "project_id", "owner_project_id", "default_project_id", "subject_id", "agent_id",
        )

        # 平台超管预览：团队/密钥/成员可识别标识保持原始展示，白名单外字段与范围外标识不出现。
        preview = await self._plan([{"op": "org.delete", "id": "org-a"}])
        self.assertEqual(preview.status_code, 200, preview.text)
        body = preview.json()
        info = body["report"]["changes"][0]["org_delete"]
        self.assertEqual(
            info["blocking"]["teams"],
            [{"id": "tm-a-481", "name": "平台组-481", "team_alias": "platform-alias-481", "enabled": True, "project_count": 1}],
        )
        self.assertEqual(
            info["blocking"]["keys"],
            [{"id": "k-a-481", "key_prefix": "agw-a-481", "key_alias": "主密钥-481", "enabled": True}],
        )
        self.assertEqual(
            info["member_impact"],
            {
                "count": 1,
                "members": [{
                    "user_id": "u-a-481",
                    "login_name": "alice481",
                    "display_name": "Alice481",
                    "user_role": "org_admin",
                    "enabled": True,
                }],
            },
        )
        for needle in ("tm-a-481", "平台组-481", "platform-alias-481", "agw-a-481", "主密钥-481", "u-a-481", "alice481", "Alice481"):
            self.assertIn(needle, preview.text, f"平台超管预览保持原始展示 {needle}")
        self._assert_no_identifiers(preview.text, out_of_scope, "平台超管预览")
        self.assertNotIn("p-a-481", preview.text, "删除预览不单列项目编号")
        self.assertEqual(set(info["blocking"]["teams"][0]), {"id", "name", "team_alias", "enabled", "project_count"})
        self.assertEqual(set(info["blocking"]["keys"][0]), {"id", "key_prefix", "key_alias", "enabled"})
        self.assertEqual(
            set(info["member_impact"]["members"][0]),
            {"user_id", "login_name", "display_name", "user_role", "enabled"},
        )
        preview_info_text = json.dumps({"report": body["report"], "impact": body["impact"]}, ensure_ascii=False)
        for field in attribution_fields:
            self.assertNotIn('"' + field + '"', preview_info_text, f"删除预览不得出现归属/来源字段 {field}")

        # 平台超管审计与对话 list_changes：新格式快照/影响面原样展示，范围外标识不出现。
        _, plan_body, applied = await self._plan_apply_with_reauth([{"op": "org.delete", "id": "org-d"}])
        self.assertEqual(applied.status_code, 200, applied.text)
        listed = await self.client.get("/api/changes?limit=100")
        self.assertEqual(listed.status_code, 200, listed.text)
        self._assert_no_sensitive(listed.text, "/api/changes")
        row = {r["change_id"]: r for r in listed.json()["changes"]}[plan_body["change_id"]]
        self.assertEqual(row["changes"][0]["snapshot"]["name"], "丁组织-481")
        self.assertEqual(row["changes"][0]["member_impact"]["members"][0]["user_id"], "u-d-481")
        for needle in ("丁组织-481", "u-d-481", "dave481", "Dave481"):
            self.assertIn(needle, listed.text, f"平台超管审计保持原始展示 {needle}")
        self._assert_no_identifiers(
            listed.text,
            out_of_scope + ("tm-a-481", "平台组-481", "agw-a-481", "u-a-481"),
            "平台超管审计",
        )
        changes_text = json.dumps(row["changes"], ensure_ascii=False)
        for field in attribution_fields:
            self.assertNotIn('"' + field + '"', changes_text, f"审计快照/影响面不得出现归属/来源字段 {field}")
        tool_rows = {
            r["change_id"]: r
            for r in chat_tools.dispatch("list_changes", {"limit": 100}, role="platform_admin")["changes"]
        }
        self.assertEqual(tool_rows[plan_body["change_id"]]["changes"][0]["snapshot"]["name"], "丁组织-481")

    async def test_attribution_restricted_roles_visible_rows_guard_no_cross_scope_identifiers(self):
        self._as_root()
        # 绑定组织 org-z（公共夹具启用并绑定 orgadmin-z/orgmember-z）与其可识别标识
        self._seed_team("tm-z-481", "org-z", name="本组织团队Z-481", enabled=True)
        self._seed_project("p-z-481", "tm-z-481")
        self._seed_key("k-z-481", org_id="org-z", prefix="agw-z-481", alias="本组织密钥Z-481", enabled=True)
        self._seed_user("u-z-481", "zuser481", "ZUser481", True)
        self._seed_user("u-zm-481", "zmember481", "ZMember481", True)
        self._seed_member("u-z-481", "org-z", "org_admin", True)
        self._seed_member("u-zm-481", "org-z", "org_member", True)
        # 范围外组织 org-x / org-other（停用）与完整可识别标识
        self._seed_org("org-x-481", False, name="机密组织X-481")
        self._seed_team("tm-x-481", "org-x-481", name="机密团队X-481", enabled=True)
        self._seed_project("p-x-481", "tm-x-481")
        self._seed_key("k-x-481", org_id="org-x-481", prefix="agw-x-481", alias="机密密钥X-481", enabled=True)
        self._seed_user("u-x-481", "xuser481", "XUser481", True)
        self._seed_member("u-x-481", "org-x-481", "org_admin", True)
        # org-x-481 已停用：其原管理员因绑定失效应失败关闭（403）。
        self._seed_member("acct-orgadmin-x", "org-x-481", "org_admin", True)
        self._seed_org("org-other-481", False, name="无关组织O-481")
        self._seed_team("tm-o-481", "org-other-481", name="无关团队O-481", enabled=True)
        self._seed_key("k-o-481", org_id="org-other-481", prefix="agw-o-481", alias="无关密钥O-481", enabled=True)
        out_of_scope = (
            "org-x-481", "机密组织X-481", "CC-X-481", "联系人X-481", "owner-x-481@example.com",
            "m-x-481", "tm-x-481", "机密团队X-481", "p-x-481", "k-x-481", "agw-x-481",
            "机密密钥X-481", "u-x-481", "xuser481", "XUser481",
            "org-other-481", "无关组织O-481", "tm-o-481", "无关团队O-481", "k-o-481",
            "agw-o-481", "无关密钥O-481",
        )
        attribution_fields = (
            "team_id", "project_id", "owner_project_id", "default_project_id", "subject_id", "agent_id",
        )
        # 审计行：本组织 scope（绑定管理员可见）、范围外 scope（绑定管理员不可见）
        self._seed_audit_row(
            "c-z-rejected-481",
            scope="org-z",
            result="rejected",
            ops_json='[{"op":"org.delete","id":"org-z"}]',
            detail=(
                "启用中的组织不可删除，请先停用：org-z；组织仍有团队引用 1 个：本组织团队Z-481（tm-z-481）"
                "（项目请先按既有规则清理，不单列阻断类别）；组织仍有密钥引用 1 个：agw-z-481（k-z-481）"
            ),
            changes_json="[]",
        )
        self._seed_audit_row(
            "c-z-applied-481",
            scope="org-z",
            ops_json='[{"op":"org.member.upsert","id":"u-zm-481@org-z"}]',
            changes_json='[{"op":"org.member.upsert","id":"u-zm-481@org-z","diff":{"enabled":[false,true]}}]',
        )
        self._seed_audit_row(
            "c-z-legacy-481",
            scope="org-z",
            ops_json='[{"op":"org.disable","id":"org-z"}]',
            changes_json='[{"op":"org.disable","id":"org-z","diff":{"enabled":[true,false]}}]',
        )
        self._seed_audit_row(
            "c-x-delete-481",
            scope="org-x-481",
            ops_json='[{"op":"org.delete","id":"org-x-481"}]',
            changes_json=json.dumps(
                [{
                    "op": "org.delete",
                    "id": "org-x-481",
                    "snapshot": {
                        "id": "org-x-481",
                        "tenant_id": "t1",
                        "kind": "internal",
                        "enabled": False,
                        "name": "机密组织X-481",
                        "cost_center": "CC-X-481",
                        "contact_name": "联系人X-481",
                        "contact_email": "owner-x-481@example.com",
                        "models": ["m-x-481"],
                    },
                    "member_impact": {
                        "count": 1,
                        "members": [{
                            "user_id": "u-x-481",
                            "login_name": "xuser481",
                            "display_name": "XUser481",
                            "user_role": "org_admin",
                            "enabled": True,
                        }],
                    },
                }],
                ensure_ascii=False,
            ),
        )
        self._seed_audit_row(
            "c-legacy-x-481",
            scope="org-x-481",
            ops_json='[{"op":"org.delete","id":"org-x-481"}]',
            changes_json='[{"op":"org.delete","id":"org-x-481","diff":{"enabled":[false,false]}}]',
        )

        # 绑定启用中组织管理员：只看到 scope 含本组织的行，可见行数与内容不变，无范围外标识。
        self._as("acct-orgadmin-z", "orgadmin-z")
        bound = await self.client.get("/api/changes?limit=100")
        self.assertEqual(bound.status_code, 200, bound.text)
        bound_rows = {row["change_id"]: row for row in bound.json()["changes"]}
        self.assertEqual(set(bound_rows), {"c-z-rejected-481", "c-z-applied-481", "c-z-legacy-481"})
        self.assertEqual(len(bound.json()["changes"]), 3, "可见行计数不因范围裁剪改变")
        for row in bound.json()["changes"]:
            self.assertEqual(row.get("scope"), ["org-z"], "绑定组织管理员可见行 scope 只含本组织")
        self._assert_no_identifiers(bound.text, out_of_scope, "绑定组织管理员 /api/changes")
        for needle in ("本组织团队Z-481", "tm-z-481", "agw-z-481", "k-z-481", "u-zm-481@org-z"):
            self.assertIn(needle, bound.text, "本组织可见行内容保持原样")
        bound_payload = json.dumps(
            {
                "changes": [row["changes"] for row in bound.json()["changes"]],
                "detail": [row["detail"] for row in bound.json()["changes"]],
            },
            ensure_ascii=False,
        )
        for field in attribution_fields:
            self.assertNotIn('"' + field + '"', bound_payload, f"可见行不得出现归属/来源字段 {field}")

        # 组织成员无权读审计；运维/成本管理员看不到 permission 类行；被删/停用组织原管理员失败关闭。
        self._as("acct-orgmember-z", "orgmember-z")
        member_resp = await self.client.get("/api/changes?limit=100")
        self.assertEqual(member_resp.status_code, 403, member_resp.text)
        self._assert_no_identifiers(member_resp.text, out_of_scope, "组织成员 /api/changes")
        for account_id, login in ((self.account_ops, "ops481"), (self.account_cost, "cost481")):
            self._as(account_id, login)
            trimmed = await self.client.get("/api/changes?limit=100")
            self.assertEqual(trimmed.status_code, 200, f"{login}: {trimmed.text}")
            self.assertEqual(trimmed.json()["changes"], [], f"{login}: permission 类行不可见")
            self._assert_no_identifiers(trimmed.text, out_of_scope, f"{login} /api/changes")
        for account_id, login in (("acct-orgadmin-x", "orgadmin-x"), ("acct-orgadmin-w", "orgadmin-w")):
            self._as(account_id, login)
            denied = await self.client.get("/api/changes?limit=100")
            self.assertEqual(denied.status_code, 403, f"{login}: {denied.text}")
            self._assert_no_identifiers(denied.text, out_of_scope, f"{login} /api/changes")

        # 内部只读完整可见并保持原始展示（含范围外新格式快照/成员影响面与旧审计行）。
        self._as(self.account_readonly, "readonly481")
        readonly = await self.client.get("/api/changes?limit=100")
        self.assertEqual(readonly.status_code, 200, readonly.text)
        readonly_rows = {row["change_id"]: row for row in readonly.json()["changes"]}
        self.assertIn("c-x-delete-481", readonly_rows, "内部只读完整可见")
        self.assertEqual(readonly_rows["c-x-delete-481"]["changes"][0]["snapshot"]["name"], "机密组织X-481")
        self.assertEqual(
            readonly_rows["c-x-delete-481"]["changes"][0]["member_impact"]["members"][0]["user_id"],
            "u-x-481",
        )
        self.assertEqual(
            readonly_rows["c-legacy-x-481"]["changes"][0]["diff"],
            {"enabled": [False, False]},
        )

        # 页面 /api/changes 与对话 list_changes 同源：平台超管/内部只读原样透传，受限角色无行或无权。
        root_tool = chat_routes.run_tool("list_changes", {"limit": 100}, role="platform_admin")
        self.assertTrue(root_tool["ok"], root_tool)
        root_tool_rows = {r["change_id"]: r for r in root_tool["changes"]}
        self.assertEqual(
            root_tool_rows["c-x-delete-481"]["changes"],
            readonly_rows["c-x-delete-481"]["changes"],
            "对话 list_changes 与 /api/changes 同源透传新字段",
        )
        readonly_tool = chat_routes.run_tool("list_changes", {"limit": 100}, role="internal_readonly")
        self.assertTrue(readonly_tool["ok"], readonly_tool)
        self.assertEqual(
            {r["change_id"]: r for r in readonly_tool["changes"]}["c-x-delete-481"]["changes"],
            readonly_rows["c-x-delete-481"]["changes"],
        )
        for role in ("ops", "cost_admin"):
            trimmed_tool = chat_routes.run_tool("list_changes", {"limit": 100}, role=role)
            self.assertTrue(trimmed_tool["ok"], (role, trimmed_tool))
            self.assertEqual(trimmed_tool["changes"], [], f"{role}: permission 类行不可见")
            self._assert_no_identifiers(
                json.dumps(trimmed_tool, ensure_ascii=False), out_of_scope, f"{role} list_changes"
            )
        for role in ("org_admin", "org_member"):
            denied_tool = chat_routes.run_tool("list_changes", {"limit": 100}, role=role)
            self.assertFalse(denied_tool["ok"], (role, denied_tool))
            self.assertIn("权限", denied_tool["error"])
            self._assert_no_identifiers(
                json.dumps(denied_tool, ensure_ascii=False), out_of_scope, f"{role} list_changes"
            )

        # 预览仅平台超管：受限角色 403 无行、跨组织与不存在同一响应，不泄露任何标识。
        restricted = (
            (self.account_ops, "ops481"),
            (self.account_cost, "cost481"),
            (self.account_readonly, "readonly481"),
            (self.account_member, "member481"),
            ("acct-orgadmin-z", "orgadmin-z"),
            ("acct-orgmember-z", "orgmember-z"),
        )
        for account_id, login in restricted:
            self._as(account_id, login)
            previews = []
            for target in ("org-x-481", "org-z", "org-missing-481"):
                response = await self._plan([{"op": "org.delete", "id": target}])
                self.assertEqual(response.status_code, 403, f"{login}/{target}: {response.text}")
                previews.append(response.json())
                self._assert_no_identifiers(response.text, out_of_scope, f"{login} 预览 {target}")
                for token in (
                    "org_delete", "blocking", "member_impact", "org-z", "org-x-481",
                    "tm-z-481", "k-z-481", "agw-z-481", "本组织团队Z-481",
                ):
                    self.assertNotIn(token, response.text, f"{login} 预览不得出现 {token}")
            self.assertEqual(previews[1], previews[0], f"{login}: 跨组织同响应")
            self.assertEqual(previews[2], previews[0], f"{login}: 不存在组织同响应")

        # 组织详情既有范围裁剪回归：本组织详情不含范围外标识；跨组织与不存在同 404 不泄露存在性。
        self._as("acct-orgadmin-z", "orgadmin-z")
        z_detail = await self.client.get("/api/organizations/org-z")
        self.assertEqual(z_detail.status_code, 200, z_detail.text)
        for needle in ("本组织团队Z-481", "tm-z-481", "p-z-481", "k-z-481", "u-z-481", "u-zm-481"):
            self.assertIn(needle, z_detail.text, f"本组织详情保持既有可见范围 {needle}")
        self._assert_no_identifiers(z_detail.text, out_of_scope, "绑定组织管理员组织详情")
        x_detail = await self.client.get("/api/organizations/org-x-481")
        self.assertEqual(x_detail.status_code, 404, x_detail.text)
        missing_detail = await self.client.get("/api/organizations/org-missing-481")
        self.assertEqual(missing_detail.status_code, 404)
        self.assertEqual(x_detail.json(), missing_detail.json())
        self.assertEqual(x_detail.json(), {"error": "organization_not_found"})
        self._assert_no_identifiers(x_detail.text, out_of_scope, "跨组织详情 404")

    async def test_attribution_bound_org_admin_masks_cross_scope_rejected_detail_on_multi_org_change(self):
        # 多组织变更的被拒审计行：scope 与本组织有交集，对绑定管理员仍可见（可见性与计数不变），
        # 但可见行载荷不得展示范围外组织的团队/项目/密钥/成员标识。
        self._as_root()
        self._seed_org("org-x-481", False, name="机密组织X-481")
        self._seed_org("org-y-481", True, name="协作组织Y-481")
        self._seed_user("u-x-481", "xuser481", "XUser481", True)
        self._seed_member("u-x-481", "org-x-481", "org_admin", True)
        # org_admin-z 同时绑定启用中的 org-y-481 与 org-z（公共夹具 org-z）
        self._seed_member("acct-orgadmin-z", "org-y-481", "org_admin", True)

        plan = await self._plan([
            {"op": "org.disable", "id": "org-y-481"},
            {"op": "org.delete", "id": "org-x-481"},
        ])
        self.assertEqual(plan.status_code, 200, plan.text)
        plan_body = plan.json()
        self.assertTrue(plan_body["report"]["ok"], plan_body)
        token = plan_body["change_token"]
        self.assertTrue(token, plan_body)
        self.assertIn("org.delete", plan_body["reauth"]["ops"])

        # 预览后并发新增引用：应用阶段复查拒绝、零变化、写被拒审计
        self._seed_team("tm-x-481", "org-x-481", name="机密团队X-481", enabled=True)
        self._seed_project("p-x-481", "tm-x-481")
        self._seed_key("k-x-481", org_id="org-x-481", prefix="agw-x-481", alias="机密密钥X-481", enabled=True)
        proof = self._issue_proof(token)
        applied = await self._apply(token, proof)
        self.assertEqual(applied.status_code, 422, applied.text)
        self.assertEqual(applied.json()["exit_code"], 2, applied)
        self.assertIs(applied.json()["report"]["ok"], False)
        self.assertEqual(
            self._rows(self.keys, "SELECT enabled FROM organizations WHERE id='org-y-481'"),
            [{"enabled": 1}],
            "被拒零变化：org-y 仍启用",
        )
        self.assertEqual(
            self._rows(self.keys, "SELECT id FROM organizations WHERE id='org-x-481'"),
            [{"id": "org-x-481"}],
            "被拒零变化：org-x 未删",
        )
        self.assertEqual(
            self._rows(self.keys, "SELECT id FROM teams WHERE id='tm-x-481'"),
            [{"id": "tm-x-481"}],
        )

        audit_rows = {r["change_id"]: r for r in self._audit_rows()}
        audit_row = audit_rows.get(plan_body["change_id"])
        self.assertIsNotNone(audit_row, self._audit_rows())
        self.assertEqual(audit_row["result"], "rejected")
        self.assertEqual(audit_row["category"], "permission")
        self.assertEqual(audit_row["changes_json"], "[]")
        self.assertIn("org-x-481", audit_row["scope"] or "")
        self.assertIn("org-y-481", audit_row["scope"] or "")
        self.assertIn("机密团队X-481", audit_row["detail"])
        self.assertIn("tm-x-481", audit_row["detail"])

        out_of_scope = (
            "org-x-481", "机密组织X-481", "tm-x-481", "机密团队X-481", "p-x-481",
            "k-x-481", "agw-x-481", "机密密钥X-481", "u-x-481", "xuser481", "XUser481",
        )
        attribution_fields = (
            "team_id", "project_id", "owner_project_id", "default_project_id", "subject_id", "agent_id",
        )

        # 平台超管保持原始展示（同一行含完整范围外团队/密钥标识）。
        self._as_root()
        root_listed = await self.client.get("/api/changes?limit=100")
        self.assertEqual(root_listed.status_code, 200, root_listed.text)
        root_row = {r["change_id"]: r for r in root_listed.json()["changes"]}[plan_body["change_id"]]
        for needle in ("机密团队X-481", "tm-x-481", "agw-x-481", "k-x-481"):
            self.assertIn(needle, root_row["detail"], f"平台超管被拒 detail 保持原始展示 {needle}")

        # 绑定启用中组织管理员：行仍可见（scope 交集、计数不变），载荷不得出现范围外团队/密钥/项目标识。
        self._as("acct-orgadmin-z", "orgadmin-z")
        bound = await self.client.get("/api/changes?limit=100")
        self.assertEqual(bound.status_code, 200, bound.text)
        bound_rows = {r["change_id"]: r for r in bound.json()["changes"]}
        self.assertIn(plan_body["change_id"], bound_rows, "scope 含本组织的行仍可见（可见性与计数不变）")
        self.assertEqual(len(bound.json()["changes"]), 1)
        row = bound_rows[plan_body["change_id"]]
        visible_payload = json.dumps(
            {"changes": row.get("changes"), "detail": row.get("detail")},
            ensure_ascii=False,
        )
        self._assert_no_identifiers(visible_payload, out_of_scope, "绑定组织管理员可见行载荷")
        for field in attribution_fields:
            self.assertNotIn('"' + field + '"', visible_payload, f"可见行不得出现归属/来源字段 {field}")
        # QA 裁定 8289820702 A：多组织可见行仅呈现本组织范围，scope[] 隐藏范围外组织编号；
        # ops[].organization_id 如出现不得为范围外组织。
        row_scope_text = json.dumps(row.get("scope"), ensure_ascii=False)
        self._assert_no_identifiers(row_scope_text, ["org-x-481"], "绑定组织管理员可见行 scope 不得含范围外组织")
        self.assertIn("org-y-481", row_scope_text, "本组织 range 保持可见")
        row_ops = row.get("ops") or []
        self.assertEqual(len(row_ops), 1, "ops[] 只保留本组织条目（范围外 org.delete 条目省略）")
        self.assertIn("org-y-481", json.dumps(row_ops, ensure_ascii=False), "本组织 ops 条目保留")
        self._assert_no_identifiers(json.dumps(row_ops, ensure_ascii=False), ["org-x-481"], "ops[] 不得呈现范围外组织")
        # 设计修订 031349eb：被拒 detail 自由文本按最长优先替换为固定占位「[已隐藏]」，不留范围外标识。
        self.assertIn("[已隐藏]", row.get("detail") or "", "范围外标识按固定占位替换")
        self._assert_no_identifiers(row.get("detail") or "", out_of_scope, "被拒 detail 不得残留范围外标识")

    async def test_attribution_bound_org_admin_masks_cross_scope_snapshot_on_multi_scope_audit_row(self):
        # 多组织 scope 的成功删除审计行：scope 与本组织有交集，对绑定管理员仍可见、行数不变，
        # 但可见行 changes 不得展示范围外组织的快照、成员影响面与其标识。
        self._as_root()
        self._seed_org("org-x-481", False, name="机密组织X-481")
        self._seed_org("org-y-481", True, name="协作组织Y-481")
        self._seed_member("acct-orgadmin-z", "org-y-481", "org_admin", True)
        snapshot_x = {
            "id": "org-x-481",
            "tenant_id": "t1",
            "kind": "internal",
            "enabled": False,
            "name": "机密组织X-481",
            "cost_center": "CC-X-481",
            "contact_name": "联系人X-481",
            "contact_email": "owner-x-481@example.com",
            "models": ["m-x-481"],
        }
        self._seed_audit_row(
            "c-multi-success-481",
            scope="org-x-481,org-y-481",
            ops_json='[{"op":"org.member.upsert","id":"u-y-481@org-y-481"},{"op":"org.delete","id":"org-x-481"}]',
            changes_json=json.dumps(
                [
                    {"op": "org.member.upsert", "id": "u-y-481@org-y-481", "diff": {"enabled": [False, True]}},
                    {
                        "op": "org.delete",
                        "id": "org-x-481",
                        "snapshot": snapshot_x,
                        "member_impact": {
                            "count": 1,
                            "members": [{
                                "user_id": "u-x-481",
                                "login_name": "xuser481",
                                "display_name": "XUser481",
                                "user_role": "org_admin",
                                "enabled": True,
                            }],
                        },
                    },
                ],
                ensure_ascii=False,
            ),
        )
        self._seed_audit_row(
            "c-z-only-481",
            scope="org-z",
            ops_json='[{"op":"org.member.upsert","id":"u-zm-481@org-z"}]',
            changes_json='[{"op":"org.member.upsert","id":"u-zm-481@org-z","diff":{"enabled":[false,true]}}]',
        )
        out_of_scope = (
            "org-x-481", "机密组织X-481", "CC-X-481", "联系人X-481", "owner-x-481@example.com",
            "m-x-481", "u-x-481", "xuser481", "XUser481",
        )
        attribution_fields = (
            "team_id", "project_id", "owner_project_id", "default_project_id", "subject_id", "agent_id",
        )

        # 平台超管与内部只读保持原始展示，对话 list_changes 同源透传。
        for account_id, login, role in (
            (self.root_id, "root481", "platform_admin"),
            (self.account_readonly, "readonly481", "internal_readonly"),
        ):
            self._as(account_id, login)
            listed = await self.client.get("/api/changes?limit=100")
            self.assertEqual(listed.status_code, 200, listed.text)
            row = {r["change_id"]: r for r in listed.json()["changes"]}["c-multi-success-481"]
            self.assertEqual(row["changes"][1]["snapshot"], snapshot_x)
            self.assertEqual(row["changes"][1]["member_impact"]["members"][0]["user_id"], "u-x-481")
            tool = chat_routes.run_tool("list_changes", {"limit": 100}, role=role)
            self.assertTrue(tool["ok"], tool)
            tool_row = {r["change_id"]: r for r in tool["changes"]}["c-multi-success-481"]
            self.assertEqual(tool_row["changes"][1]["snapshot"], snapshot_x)

        self._as("acct-orgadmin-z", "orgadmin-z")
        bound = await self.client.get("/api/changes?limit=100")
        self.assertEqual(bound.status_code, 200, bound.text)
        rows = {r["change_id"]: r for r in bound.json()["changes"]}
        self.assertEqual(set(rows), {"c-multi-success-481", "c-z-only-481"}, "可见性与计数不变")
        self.assertEqual(len(bound.json()["changes"]), 2)
        multi = rows["c-multi-success-481"]
        multi_changes = json.dumps(multi.get("changes") or [], ensure_ascii=False)
        self.assertIn("u-y-481@org-y-481", multi_changes, "本组织 scope 内条目保持可见")
        self._assert_no_identifiers(multi_changes, out_of_scope, "绑定组织管理员多组织可见行 changes")
        multi_scope_text = json.dumps(multi.get("scope"), ensure_ascii=False)
        self._assert_no_identifiers(multi_scope_text, ["org-x-481"], "多组织可见行 scope 不得含范围外组织")
        self.assertIn("org-y-481", multi_scope_text, "本组织范围保持可见")
        multi_ops = multi.get("ops") or []
        self.assertEqual(len(multi_ops), 1, "ops[] 只保留本组织条目（范围外 org.delete 条目省略）")
        self.assertIn("org-y-481", json.dumps(multi_ops, ensure_ascii=False), "本组织 ops 条目保留")
        self._assert_no_identifiers(json.dumps(multi_ops, ensure_ascii=False), ["org-x-481"], "ops[] 不得呈现范围外组织")
        multi_changes_list = multi.get("changes") or []
        self.assertEqual(len(multi_changes_list), 1, "changes[] 只保留本组织条目（范围外 org.delete 快照整条不返回）")
        bound_text = json.dumps(bound.json(), ensure_ascii=False)
        for field in attribution_fields:
            self.assertNotIn('"' + field + '"', bound_text, f"可见行不得出现归属/来源字段 {field}")

    # ── AC-4 / 风险：对话表单新口径、六类跨库引用不清理、大清单完整 ──────────

    async def test_ac4_chat_org_delete_form_copy_and_unchanged_prefill(self):
        self._seed_org("org-d", False, name="表单组织")
        before = self._identity_snapshot()
        proposed = chat_write.propose("org_delete", {"id": "org-d"})
        self.assertTrue(proposed["ok"], proposed)
        self.assertEqual(proposed["op"], "org.delete")
        self.assertEqual(
            proposed["prefill"],
            {"id": "org-d", "name": "表单组织", "kind": "internal", "enabled": False},
        )
        self.assertEqual(
            [field["name"] for field in proposed["form"]["fields"]],
            ["id", "name", "kind", "enabled"],
        )
        description = proposed["form"]["description"]
        summary = chat_write.WRITE_KINDS["org_delete"]["summary"]
        self.assertNotIn("没有成员关系", description, "旧口径「仅当没有成员关系」必须更新")
        for word in ("停用", "成员", "团队", "密钥"):
            self.assertIn(word, description, description)
            self.assertIn(word, summary, summary)
        self.assertTrue("清理" in description or "随" in description, description)
        self.assertTrue("快照" in description or "影响面" in description or "审计" in description, description)
        missing = chat_write.propose("org_delete", {"id": "org-missing"})
        self.assertFalse(missing["ok"])
        self.assertIn("没有这个组织", missing["error"])
        self.assertEqual(self._identity_snapshot(), before)

    async def test_risk_cross_db_six_references_untouched_and_large_lists_complete(self):
        self._as_root()
        self._seed_org("org-x", False, name="跨库组织")
        self._seed_user("u-x", "x1", "X1", True)
        self._seed_member("u-x", "org-x", "org_admin", True)

        # 跨库六类引用：管理库四类与登记库两类（模型可见范围、组织配额）
        admin_conn = self._conn(self.admin)
        reg_conn = self._conn(self.registry)
        try:
            admin_conn.execute(
                "INSERT INTO subscription_bindings (holding_id, scope_kind, scope_value, created_at) "
                "VALUES ('h-481','org','org-x','ts-481')"
            )
            admin_conn.execute(
                "INSERT INTO admin_invitations (id, target_type, organization_id, token_hash, expires_at, "
                "created_at, updated_at) VALUES ('inv-481','organization','org-x','SENTINEL-INVITE-TOKEN-HASH',"
                "4102444800,'ts-481','ts-481')"
            )
            admin_conn.execute(
                "INSERT OR REPLACE INTO admin_onboarding_policy (id, default_organization_id, updated_by, updated_at) "
                "VALUES (1,'org-x','test','ts-481')"
            )
            admin_conn.execute(
                "INSERT INTO admin_account_bindings (account_id, org_id, scope_kind, project_ids_json, role, "
                "created_by, created_at, updated_at) VALUES (?,'org-x','org','[]','org_admin','test','ts-481','ts-481')",
                (self.root_id,),
            )
            admin_conn.commit()
            reg_conn.execute(
                "INSERT INTO model_group_visibility (model_group_id, org_id) VALUES ('mg-481','org-x')"
            )
            reg_conn.execute(
                "INSERT INTO quota_policies (scope_kind, scope_id) VALUES ('org','org-x')"
            )
            reg_conn.commit()
        finally:
            admin_conn.close()
            reg_conn.close()

        def cross_db_snapshot() -> dict:
            return {
                "admin": {
                    table: self._rows(self.admin, f"SELECT * FROM {table} ORDER BY 1")
                    for table in (
                        "subscription_bindings",
                        "admin_invitations",
                        "admin_onboarding_policy",
                        "admin_account_bindings",
                    )
                },
                "registry": {
                    table: self._rows(self.registry, f"SELECT * FROM {table} ORDER BY 1")
                    for table in ("model_group_visibility", "quota_policies")
                },
            }

        cross_before = cross_db_snapshot()
        _, _, applied = await self._plan_apply_with_reauth([{"op": "org.delete", "id": "org-x"}])
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(self._rows(self.keys, "SELECT id FROM organizations WHERE id='org-x'"), [])
        self.assertEqual(
            self._rows(
                self.keys,
                "SELECT user_id FROM organization_memberships WHERE organization_id='org-x'",
            ),
            [],
        )
        self.assertEqual(cross_db_snapshot(), cross_before, "六类跨库引用只登记不修改不清理")
        for call in self._apply_calls():
            self.assertNotIn(str(self.admin), " ".join(call["argv"]), "网关只拿登记库与身份库，不碰管理库")

        # 大组织引用/成员清单：完整、不截断、零变化
        self._seed_org("org-large", False, name="大组织")
        for index in range(25):
            team_id = f"tm-l{index:02}"
            self._seed_team(team_id, "org-large", name=f"大团队-{index:02}", enabled=True)
        self._seed_project("p-l00", "tm-l00")
        for index in range(30):
            user_id = f"u-l{index:02}"
            self._seed_user(user_id, f"login-l{index:02}", f"成员-{index:02}", index % 6 != 0)
            self._seed_member(user_id, "org-large", "org_admin" if index == 0 else "org_member", index % 6 != 0)
        for index in range(30):
            key_id = f"k-l{index:02}"
            prefix = f"agw-large-{index:02}"
            if index % 2 == 0:
                self._seed_key(key_id, org_id="org-large", prefix=prefix, enabled=True)
            else:
                self._seed_key(key_id, team_id="tm-l01", prefix=prefix, enabled=True)
        snapshot_before = self._identity_snapshot()
        calls_before = len(self._calls())
        large_plan = await self._plan([{"op": "org.delete", "id": "org-large"}])
        self.assertEqual(large_plan.status_code, 200, large_plan.text)
        self._assert_no_sensitive(large_plan.text, "大清单预览")
        large_body = large_plan.json()
        self.assertIs(large_body["report"]["ok"], False)
        self.assertIs(large_body["confirm"]["confirmable"], False)
        self.assertIsNone(large_body.get("change_token"))
        info = large_body["report"]["changes"][0]["org_delete"]
        self.assertEqual(len(info["blocking"]["teams"]), 25)
        self.assertEqual(len(info["blocking"]["keys"]), 30)
        self.assertEqual(info["blocking"]["teams"][0]["project_count"], 1)
        self.assertEqual(
            {team["id"] for team in info["blocking"]["teams"]},
            {f"tm-l{index:02}" for index in range(25)},
        )
        self.assertEqual(
            {key["id"] for key in info["blocking"]["keys"]},
            {f"k-l{index:02}" for index in range(30)},
        )
        members = info["member_impact"]["members"]
        self.assertEqual(info["member_impact"]["count"], 30)
        self.assertEqual(len(members), 30)
        self.assertEqual(
            [member["user_id"] for member in members],
            [f"u-l{index:02}" for index in range(30)],
        )
        errors_text = "\n".join(large_body["report"]["errors"])
        for needle in ("大团队-00", "大团队-24", "agw-large-00", "agw-large-29"):
            self.assertIn(needle, errors_text)
        self.assertEqual(self._identity_snapshot(), snapshot_before)
        new_calls = self._calls()[calls_before:]
        self.assertEqual(len(new_calls), 1, "大清单预览只读调用一次 --plan")
        self.assertTrue(all(call["plan"] for call in new_calls))


if __name__ == "__main__":
    unittest.main()
