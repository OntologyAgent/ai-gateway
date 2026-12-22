"""WP03 入驻权限边界测试：33×8 矩阵、internal_member 绑定范围、路由分类与受控开通入口。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import server.main as main
from server.auth import bindings
from server.auth import permissions as perm
from server.auth.permissions import Decision
from server.system import change_flow


KEYS_SCHEMA = """
CREATE TABLE organizations (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT, enabled INTEGER NOT NULL, name TEXT
);
CREATE TABLE users (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT, login_name TEXT,
    display_name TEXT, name TEXT, enabled INTEGER NOT NULL, status TEXT
);
CREATE TABLE organization_memberships (
    user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL,
    enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id)
);
CREATE TABLE teams (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT,
    team_alias TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT
);
CREATE TABLE team_memberships (
    team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL,
    PRIMARY KEY (team_id, user_id)
);
CREATE TABLE projects (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT,
    name TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT
);
"""


def _make_keys_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(KEYS_SCHEMA)
    conn.executescript(
        """
        INSERT INTO organizations VALUES ('org-a','t1','internal',1,'组织 A');
        INSERT INTO organizations VALUES ('org-b','t1','internal',1,'组织 B');
        INSERT INTO organizations VALUES ('org-off','t1','internal',0,'停用组织');
        INSERT INTO users (id, tenant_id, kind, login_name, enabled, status)
            VALUES ('u-im','t1','internal','im',1,'active');
        INSERT INTO users (id, tenant_id, kind, login_name, enabled, status)
            VALUES ('u-new','t1','internal','new',1,'active');
        INSERT INTO users (id, tenant_id, kind, login_name, enabled, status)
            VALUES ('u-member','t1','internal','member',1,'active');
        INSERT INTO users (id, tenant_id, kind, login_name, enabled, status)
            VALUES ('u-orgb','t1','internal','orgb',1,'active');
        INSERT INTO teams (id, tenant_id, organization_id, name, enabled)
            VALUES ('tm-a','t1','org-a','团队 A',1);
        INSERT INTO teams (id, tenant_id, organization_id, name, enabled)
            VALUES ('tm-a2','t1','org-a','团队 A2',1);
        INSERT INTO teams (id, tenant_id, organization_id, name, enabled)
            VALUES ('tm-b','t1','org-b','团队 B',1);
        INSERT INTO teams (id, tenant_id, organization_id, name, enabled)
            VALUES ('tm-off','t1','org-a','停用团队',0);
        INSERT INTO teams (id, tenant_id, organization_id, name, enabled)
            VALUES ('tm-standalone','t1',NULL,'独立团队',1);
        INSERT INTO projects (id, tenant_id, team_id, name, enabled)
            VALUES ('p-a','t1','tm-a','项目 A',1);
        INSERT INTO projects (id, tenant_id, team_id, name, enabled)
            VALUES ('p-a2','t1','tm-a2','项目 A2',1);
        INSERT INTO projects (id, tenant_id, team_id, name, enabled)
            VALUES ('p-b','t1','tm-b','项目 B',1);
        INSERT INTO projects (id, tenant_id, team_id, name, enabled)
            VALUES ('p-off','t1','tm-a','停用项目',0);
        """
    )
    conn.commit()
    conn.close()


class MatrixBoundaryTests(unittest.TestCase):
    def test_matrix_payload_has_eight_roles_and_thirty_three_actions(self):
        payload = perm.matrix_payload()
        self.assertEqual([r["id"] for r in payload["roles"]], list(perm.ROLES))
        self.assertEqual(len(payload["roles"]), 8)
        self.assertEqual(len(payload["actions"]), 33)
        self.assertEqual([a["id"] for a in payload["actions"]], list(perm.ACTIONS))
        for action in payload["actions"]:
            self.assertEqual(set(action["rules"]), set(perm.ROLES), action["id"])
        self.assertIn("internal_member", {r["id"] for r in payload["roles"]})

    def test_internal_member_is_minimal_and_never_tenant_wide(self):
        self.assertNotIn("internal_member", bindings.INTERNAL_ROLES)
        self.assertNotIn("internal_member", perm.INTERNAL_ROLES)
        bound_reads = {
            "identity.read", "catalog.read", "key.read", "usage.summary.read",
            "user.read", "team.read", "project.read", "team.invite",
        }
        for action in perm.ACTIONS:
            unbound = perm.evaluate("internal_member", action, bound=False)
            bound = perm.evaluate("internal_member", action, bound=True)
            self.assertFalse(unbound.allowed, action)
            if action in bound_reads:
                self.assertEqual(unbound.reason, "no_binding", action)
                self.assertTrue(bound.allowed, action)
                self.assertEqual(bound.scope, "org", action)
            else:
                self.assertFalse(bound.allowed, action)
        # 不因“内部成员”字样被当成全租户只读内部角色
        for action in ("system.read", "config.read", "usage.events.read", "audit.read", "account.read"):
            self.assertEqual(perm.MATRIX_ZH[action]["internal_member"], "禁止", action)

    def test_new_actions_forbidden_for_prohibited_roles(self):
        for action in ("onboarding.write", "org.invite", "team.invite", "sso.write"):
            for role in ("ops", "cost_admin", "internal_readonly", "machine"):
                self.assertFalse(perm.evaluate(role, action, bound=True).allowed, (role, action))
        for action in ("onboarding.write", "sso.write"):
            for role in ("internal_member", "org_admin", "org_member"):
                self.assertFalse(perm.evaluate(role, action, bound=True).allowed, (role, action))
        self.assertFalse(perm.evaluate("internal_member", "org.invite", bound=True).allowed)
        self.assertFalse(perm.evaluate("org_member", "org.invite", bound=True).allowed)
        self.assertTrue(perm.evaluate("org_admin", "org.invite", bound=True).allowed)
        for role in ("org_admin", "org_member", "internal_member"):
            self.assertFalse(perm.evaluate(role, "team.invite", bound=False).allowed, role)
            self.assertTrue(perm.evaluate(role, "team.invite", bound=True).allowed, role)
        self.assertTrue(perm.evaluate("platform_admin", "onboarding.write").allowed)
        self.assertTrue(perm.evaluate("platform_admin", "sso.write").allowed)

    def test_permission_store_payload_for_internal_member(self):
        store = perm.PermissionStore("/no/such/admin.db")
        unbound = store.permissions_for("u-im", bound=False, role_override="internal_member")
        self.assertEqual(unbound["actions"], [])
        self.assertEqual(unbound["role"], "internal_member")
        bound = store.permissions_for("u-im", bound=True, role_override="internal_member")
        self.assertEqual(bound["role_label"], "内部成员")
        self.assertEqual(bound["scope"], "org")
        self.assertEqual(
            set(bound["actions"]),
            {
                "identity.read", "catalog.read", "key.read", "usage.summary.read",
                "user.read", "team.read", "project.read", "team.invite",
            },
        )

    def test_audit_classification_unaffected_by_new_actions(self):
        self.assertEqual(perm.audit_filter_for("platform_admin"), None)
        self.assertEqual(perm.audit_filter_for("ops"), "config")
        self.assertEqual(perm.audit_filter_for("cost_admin"), "price_quota")
        self.assertEqual(perm.audit_filter_for("internal_readonly"), None)
        self.assertEqual(perm.audit_filter_for("internal_member"), False)
        self.assertEqual(perm.audit_filter_for("org_member"), False)
        for action in ("onboarding.write", "org.invite", "team.invite", "sso.write"):
            decision = perm.evaluate("platform_admin", action)
            self.assertTrue(decision.allowed)
            self.assertIsNone(decision.audit_filter)


class InternalMemberScopeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.keys = root / "keys.db"
        self.admin = root / "admin.db"
        _make_keys_db(self.keys)
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            INSERT INTO organization_memberships VALUES ('u-im','org-a','org_member',1);
            INSERT INTO organization_memberships VALUES ('u-im2','org-a','org_admin',1);
            INSERT INTO organization_memberships VALUES ('u-multi','org-a','org_member',1);
            INSERT INTO organization_memberships VALUES ('u-multi','org-b','org_member',1);
            INSERT INTO organization_memberships VALUES ('u-orgadmin','org-a','org_admin',1);
            INSERT INTO organization_memberships VALUES ('u-disabled','org-a','org_member',0);
            INSERT INTO team_memberships VALUES ('tm-a','u-im','admin',1);
            INSERT INTO team_memberships VALUES ('tm-a2','u-im','user',1);
            INSERT INTO team_memberships VALUES ('tm-b','u-im','admin',1);
            INSERT INTO team_memberships VALUES ('tm-off','u-im','admin',1);
            INSERT INTO team_memberships VALUES ('tm-standalone','u-standalone','admin',1);
            INSERT INTO team_memberships VALUES ('tm-a','u-orgless','admin',1);
            INSERT INTO team_memberships VALUES ('tm-a','u-disabled','admin',1);
            INSERT INTO team_memberships VALUES ('tm-b','u-multi','admin',1);
            """
        )
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.admin)
        conn.execute(
            "CREATE TABLE admin_account_roles (account_id TEXT PRIMARY KEY, role TEXT NOT NULL, "
            "updated_by TEXT, updated_at TEXT)"
        )
        conn.execute(
            "INSERT INTO admin_account_roles VALUES ('u-im','internal_member','bootstrap','2026-12-22T00:00:00Z')"
        )
        conn.commit()
        conn.close()
        self.roles = {
            "u-none": "internal_member",
            "u-im": "internal_member",
            "u-im2": "internal_member",
            "u-multi": "internal_member",
            "u-standalone": "internal_member",
            "u-orgless": "internal_member",
            "u-disabled": "internal_member",
            "u-orgadmin": "org_admin",
        }
        self.main = SimpleNamespace(
            KEYS_DB=str(self.keys),
            ADMIN_DB=str(self.admin),
            _role_of=lambda account_id: self.roles.get(account_id),
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_no_membership_fails_closed(self):
        ctx = {"account_id": "u-none"}
        scope = bindings.scope_for_ctx(self.main, ctx)
        self.assertTrue(scope.get("invalid"))
        self.assertEqual(scope.get("reason"), "no_binding")
        self.assertFalse(bindings.bound_ok(self.main, "u-none"))
        self.assertIsNone(bindings.effective_binding(self.main, "u-none"))
        self.assertEqual(bindings.scope_filters(scope), {"org": "__no_permission__"})
        self.assertFalse(bindings.can_see_org(scope, "org-a"))
        self.assertFalse(bindings.can_see_project(scope, "p-a"))

    def test_internal_member_read_scope_and_admin_team_ids(self):
        ctx = {"account_id": "u-im"}
        scope = bindings.scope_for_ctx(self.main, ctx)
        self.assertFalse(scope.get("unrestricted"))
        self.assertFalse(scope.get("invalid"))
        self.assertEqual(scope["org_ids"], ["org-a"])
        self.assertEqual(scope["role"], "internal_member")
        self.assertEqual(scope["projects"], ["p-a", "p-a2"])
        self.assertEqual(scope["scope_kind"], "project")
        self.assertEqual(scope["admin_team_ids"], ["tm-a"])
        self.assertTrue(bindings.bound_ok(self.main, "u-im"))
        self.assertTrue(bindings.can_see_org(scope, "org-a"))
        self.assertFalse(bindings.can_see_org(scope, "org-b"))
        self.assertTrue(bindings.can_see_project(scope, "p-a"))
        self.assertFalse(bindings.can_see_project(scope, "p-b"))
        self.assertEqual(
            bindings.scope_filters(scope), {"org": "org-a", "project": ["p-a", "p-a2"]}
        )
        effective = bindings.effective_binding(self.main, "u-im")
        self.assertEqual(effective["role"], "internal_member")
        self.assertEqual(effective["org_ids"], ["org-a"])
        self.assertEqual(effective["project_ids"], ["p-a", "p-a2"])

    def test_internal_member_without_team_reads_whole_bound_org(self):
        ctx = {"account_id": "u-im2"}
        scope = bindings.scope_for_ctx(self.main, ctx)
        # 组织成员关系是 org_admin 也不会把全局 internal_member 提升为组织管理员
        self.assertEqual(scope["role"], "internal_member")
        self.assertIsNone(scope["projects"])
        self.assertEqual(scope["scope_kind"], "org")
        self.assertEqual(scope["admin_team_ids"], [])
        self.assertTrue(bindings.can_see_project(scope, "p-any"))
        self.assertEqual(bindings.scope_filters(scope), {"org": "org-a"})

    def test_multi_org_disabled_org_and_disabled_memberships(self):
        scope = bindings.scope_for_ctx(self.main, {"account_id": "u-multi"})
        self.assertEqual(scope["org_ids"], ["org-a", "org-b"])
        self.assertEqual(scope["admin_team_ids"], ["tm-b"])
        self.assertTrue(bindings.can_see_org(scope, "org-b"))
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE organizations SET enabled=0 WHERE id='org-b'")
        conn.commit()
        conn.close()
        scope = bindings.scope_for_ctx(self.main, {"account_id": "u-multi"})
        self.assertEqual(scope["org_ids"], ["org-a"])
        self.assertEqual(scope["admin_team_ids"], [])
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE organizations SET enabled=1 WHERE id='org-b'")
        conn.execute("UPDATE organization_memberships SET enabled=0 WHERE user_id='u-multi'")
        conn.commit()
        conn.close()
        scope = bindings.scope_for_ctx(self.main, {"account_id": "u-multi"})
        self.assertTrue(scope.get("invalid"))
        self.assertFalse(bindings.bound_ok(self.main, "u-multi"))

    def test_disabled_team_memberships_narrow_to_org(self):
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE team_memberships SET enabled=0 WHERE user_id='u-im'")
        conn.commit()
        conn.close()
        scope = bindings.scope_for_ctx(self.main, {"account_id": "u-im"})
        self.assertIsNone(scope["projects"])
        self.assertEqual(scope["scope_kind"], "org")
        self.assertEqual(scope["admin_team_ids"], [])

    def test_derived_org_role_does_not_override_internal_member(self):
        self.assertIsNone(bindings.derived_org_role(self.main, "u-im"))
        self.assertEqual(bindings.derived_org_role(self.main, "u-multi"), "org_member")
        conn = sqlite3.connect(self.keys)
        conn.execute("INSERT INTO organization_memberships VALUES ('u-ext','org-a','org_member',1)")
        conn.commit()
        conn.close()
        self.assertEqual(bindings.derived_org_role(self.main, "u-ext"), "org_member")

    def test_is_team_admin_reads_only_enabled_records(self):
        self.assertTrue(bindings.is_team_admin(self.main, "u-im", "tm-a"))
        self.assertFalse(bindings.is_team_admin(self.main, "u-im", "tm-a2"))
        self.assertFalse(bindings.is_team_admin(self.main, "u-im", "tm-off"))
        self.assertFalse(bindings.is_team_admin(self.main, "u-im", "tm-b"))
        self.assertFalse(bindings.is_team_admin(self.main, "u-orgless", "tm-a"))
        self.assertFalse(bindings.is_team_admin(self.main, "u-disabled", "tm-a"))
        self.assertFalse(bindings.is_team_admin(self.main, "u-im", "no-such-team"))
        self.assertFalse(bindings.is_team_admin(self.main, "", "tm-a"))
        self.assertFalse(bindings.is_team_admin(self.main, "u-im", ""))
        self.assertTrue(bindings.is_team_admin(self.main, "u-standalone", "tm-standalone"))

    def test_is_team_admin_fails_closed_when_store_unreadable(self):
        missing = SimpleNamespace(KEYS_DB=str(Path(self.tmp.name) / "missing.db"), ADMIN_DB="")
        self.assertFalse(bindings.is_team_admin(missing, "u-im", "tm-a"))
        empty = Path(self.tmp.name) / "empty.db"
        sqlite3.connect(empty).close()
        no_tables = SimpleNamespace(KEYS_DB=str(empty), ADMIN_DB="")
        self.assertFalse(bindings.is_team_admin(no_tables, "u-im", "tm-a"))


class RouteClassificationTests(unittest.TestCase):
    def test_public_and_action_routes_are_registered(self):
        for method, path in (
            ("GET", "/api/auth/register/info"),
            ("POST", "/api/auth/register"),
            ("POST", "/api/auth/register/verify/info"),
            ("POST", "/api/auth/register/verify/accept"),
        ):
            self.assertEqual(perm.classify_route(method, path), ("public", None), path)
        actions = (
            ("GET", "/api/onboarding/mail", "onboarding.write"),
            ("PUT", "/api/onboarding/mail", "onboarding.write"),
            ("POST", "/api/onboarding/mail/test", "onboarding.write"),
            ("GET", "/api/onboarding/mail/templates", "onboarding.write"),
            ("PUT", "/api/onboarding/mail/templates/organization_invite", "onboarding.write"),
            ("POST", "/api/onboarding/mail/templates/organization_invite/preview", "onboarding.write"),
            ("POST", "/api/onboarding/mail/templates/organization_invite/reset", "onboarding.write"),
            ("POST", "/api/onboarding/mail/templates/organization_invite/test", "onboarding.write"),
            ("GET", "/api/onboarding/policy", "onboarding.write"),
            ("PUT", "/api/onboarding/policy", "onboarding.write"),
            ("GET", "/api/onboarding/deliveries", "onboarding.write"),
            ("POST", "/api/onboarding/deliveries/mail-1/retry", "onboarding.write"),
            ("POST", "/api/onboarding/jobs/job-1/retry", "onboarding.write"),
            ("GET", "/api/organizations/org-1/invitations", "org.invite"),
            ("POST", "/api/organizations/org-1/invitations", "org.invite"),
            ("POST", "/api/organizations/org-1/invitations/inv-1/resend", "org.invite"),
            ("POST", "/api/organizations/org-1/invitations/inv-1/revoke", "org.invite"),
            ("GET", "/api/teams/team-1/invitations", "team.invite"),
            ("POST", "/api/teams/team-1/invitations", "team.invite"),
            ("POST", "/api/teams/team-1/invitations/inv-1/resend", "team.invite"),
            ("POST", "/api/teams/team-1/invitations/inv-1/revoke", "team.invite"),
            ("PUT", "/api/auth/accounts/acc-1/email", "account.write"),
            ("GET", "/api/auth/accounts/acc-1/invitations", "account.read"),
            ("POST", "/api/auth/accounts/acc-1/invitations/inv-1/revoke", "account.write"),
        )
        for method, path, action in actions:
            self.assertEqual(perm.classify_route(method, path), ("action", action), (method, path))
        self.assertEqual(perm.classify_route("POST", "/api/auth/invite/info"), ("public", None))
        self.assertEqual(perm.classify_route("POST", "/api/auth/invite/accept"), ("public", None))
        self.assertEqual(perm.classify_route("GET", "/api/auth/permissions"), ("action", "account.read"))

    def test_unregistered_paths_stay_default_denied(self):
        for method, path in (
            ("GET", "/api/onboarding/unknown"),
            ("DELETE", "/api/onboarding/mail"),
            ("GET", "/api/onboarding/mail/templates/account_invite"),
            ("POST", "/api/onboarding/mail/"),
            ("GET", "/api/organizations/org-1/invitations/inv-1"),
            ("PUT", "/api/organizations/org-1/invitations"),
            ("POST", "/api/teams/team-1/invitations/inv-1/appoint"),
            ("POST", "/api/auth/accounts/acc-1/invitations/inv-1"),
            ("GET", "/api/auth/register/unknown"),
        ):
            self.assertIsNone(perm.classify_route(method, path), (method, path))


class InternalMemberChangeFlowScopeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.keys = Path(self.tmp.name) / "keys.db"
        _make_keys_db(self.keys)
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            INSERT INTO organization_memberships VALUES ('u-im','org-a','org_member',1);
            INSERT INTO organization_memberships VALUES ('u-member','org-a','org_member',1);
            INSERT INTO team_memberships VALUES ('tm-a','u-im','admin',1);
            """
        )
        conn.commit()
        conn.close()
        self.patch = mock.patch.object(main, "KEYS_DB", str(self.keys))
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def _scope(self, *, admin_team_ids=None):
        return {
            "unrestricted": False,
            "invalid": False,
            "org_id": "org-a",
            "org_ids": ["org-a"],
            "projects": None,
            "scope_kind": "org",
            "role": "internal_member",
            "admin_team_ids": ["tm-a"] if admin_team_ids is None else admin_team_ids,
        }

    def test_internal_member_only_operates_on_admin_teams(self):
        ctx = {"account_id": "u-im"}
        with mock.patch.object(bindings, "scope_for_ctx", return_value=self._scope()):
            allowed = (
                {"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-member"},
                {"op": "project.upsert", "id": "p-new", "team_id": "tm-a"},
            )
            for op in allowed:
                self.assertIsNone(change_flow._scope_problem(main, ctx, [op], "internal_member"), op)
            denied = (
                {"op": "team.member.upsert", "team_id": "tm-a2", "user_id": "u-member"},
                {"op": "team.member.upsert", "team_id": "tm-b", "user_id": "u-orgb"},
                {"op": "org.member.upsert", "user_id": "u-member", "organization_id": "org-a"},
                {"op": "team.upsert", "id": "tm-a", "organization_id": "org-a"},
                {"op": "project.upsert", "id": "p-new", "team_id": "tm-b"},
            )
            for op in denied:
                denied_response = change_flow._scope_problem(main, ctx, [op], "internal_member")
                self.assertIsNotNone(denied_response, op)
                self.assertEqual(denied_response.status_code, 403, op)

    def test_internal_member_team_admin_check_uses_enabled_records(self):
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE team_memberships SET enabled=0 WHERE team_id='tm-a' AND user_id='u-im'")
        conn.commit()
        conn.close()
        ctx = {"account_id": "u-im"}
        with mock.patch.object(bindings, "scope_for_ctx", return_value=self._scope()):
            denied = change_flow._scope_problem(
                main, ctx,
                [{"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-member"}],
                "internal_member",
            )
        self.assertIsNotNone(denied)
        self.assertEqual(denied.status_code, 403)

    def test_check_ops_permission_marks_internal_member_bound(self):
        seen: list[tuple[str, str, bool]] = []

        def fake_evaluate(role, action, *, bound=False):
            seen.append((role, action, bound))
            return Decision(True, scope="org", rule="仅绑定范围")

        with mock.patch.object(main, "_role_of", return_value="internal_member"), \
             mock.patch.object(main, "actions_for_ops", return_value=["team.write"]), \
             mock.patch.object(main, "evaluate", side_effect=fake_evaluate), \
             mock.patch.object(bindings, "bound_ok", return_value=True), \
             mock.patch.object(change_flow, "_scope_problem", return_value=None) as scope_mock:
            denied = change_flow._check_ops_permission(
                {"account_id": "u-im"}, [{"op": "team.member.upsert"}]
            )
        self.assertIsNone(denied)
        self.assertEqual(seen, [("internal_member", "team.write", True)])
        scope_mock.assert_called_once()
        self.assertEqual(scope_mock.call_args.args[3], "internal_member")

        seen.clear()
        with mock.patch.object(main, "_role_of", return_value="internal_member"), \
             mock.patch.object(main, "actions_for_ops", return_value=["team.write"]), \
             mock.patch.object(main, "evaluate", side_effect=fake_evaluate), \
             mock.patch.object(bindings, "bound_ok", return_value=False), \
             mock.patch.object(change_flow, "_scope_problem", return_value=None):
            denied = change_flow._check_ops_permission(
                {"account_id": "u-im"}, [{"op": "team.member.upsert"}]
            )
        self.assertIsNone(denied)
        self.assertEqual(seen, [("internal_member", "team.write", False)])


class _FakeRunner:
    """把规范化后的 ops 以幂等 upsert 写入临时身份库，并记录调用。"""

    def __init__(self, keys_db: Path, outcome=None):
        self.keys_db = keys_db
        self.outcome = outcome
        self.calls: list[dict] = []

    async def __call__(self, doc: dict, plan_only: bool):
        self.calls.append({"doc": doc, "plan_only": plan_only})
        if self.outcome is not None:
            if isinstance(self.outcome, Exception):
                raise self.outcome
            return self.outcome
        conn = sqlite3.connect(self.keys_db)
        try:
            for op in doc["ops"]:
                name = op["op"]
                if name == "org.member.upsert":
                    conn.execute(
                        "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) "
                        "VALUES (?,?,?,?) ON CONFLICT(user_id, organization_id) DO UPDATE SET "
                        "user_role=excluded.user_role, enabled=excluded.enabled",
                        (op["user_id"], op["organization_id"], op["user_role"], int(op["enabled"])),
                    )
                elif name == "team.member.upsert":
                    conn.execute(
                        "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES (?,?,?,?) "
                        "ON CONFLICT(team_id, user_id) DO UPDATE SET role=excluded.role, enabled=excluded.enabled",
                        (op["team_id"], op["user_id"], op["role"], int(op["enabled"])),
                    )
                elif name == "team.upsert":
                    conn.execute(
                        "UPDATE teams SET models=? WHERE id=?",
                        (json.dumps(op.get("models")), op["id"]),
                    )
                elif name == "project.upsert":
                    conn.execute(
                        "UPDATE projects SET models=? WHERE id=?",
                        (json.dumps(op.get("models")), op["id"]),
                    )
            conn.commit()
        finally:
            conn.close()
        return 0, {
            "ok": True,
            "change_id": doc["change_id"],
            "replayed": len(self.calls) > 1,
            "changes": [{"op": op["op"]} for op in doc["ops"]],
            "reload_required": False,
        }, "", None


class OnboardingIdentityOpsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.keys = Path(self.tmp.name) / "keys.db"
        _make_keys_db(self.keys)
        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            INSERT INTO organization_memberships VALUES ('u-member','org-a','org_member',1);
            INSERT INTO organization_memberships VALUES ('u-orgb','org-b','org_member',1);
            """
        )
        conn.commit()
        conn.close()
        self.patch = mock.patch.object(
            change_flow, "_main", return_value=SimpleNamespace(KEYS_DB=str(self.keys))
        )
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def _row(self, sql: str, params: tuple = ()):
        conn = sqlite3.connect(self.keys)
        try:
            return conn.execute(sql, params).fetchone()
        finally:
            conn.close()

    def _count(self, table: str, where: str, params: tuple = ()) -> int:
        row = self._row(f"SELECT COUNT(*) FROM {table} WHERE {where}", params)
        return int(row[0]) if row else 0

    async def test_valid_provision_ops_are_normalized_and_applied(self):
        ops = [
            {"op": "org.member.upsert", "user_id": "u-new", "organization_id": "org-a", "user_role": "org_member"},
            {"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-new", "role": "user"},
            {"op": "team.upsert", "id": "tm-a", "models": ["m-one", "m-two"]},
            {"op": "project.upsert", "id": "p-a", "models": ["m-one"]},
        ]
        runner = _FakeRunner(self.keys)
        result = await change_flow.apply_onboarding_identity_ops(
            ops,
            source_kind="registration",
            source_id="req-1",
            operator="worker-1",
            idempotency_key="registration:req-1",
            runner=runner,
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["status"], "applied")
        self.assertIsNone(result["error"])
        self.assertFalse(result["retryable"])
        self.assertEqual(result["ops_count"], 4)
        self.assertTrue(result["change_id"].startswith("onb_"))
        self.assertEqual(len(runner.calls), 1)
        doc = runner.calls[0]["doc"]
        self.assertFalse(runner.calls[0]["plan_only"])
        self.assertEqual(doc["actor"], "worker-1")
        self.assertIn("registration:req-1", doc["reason"])
        normalized = doc["ops"]
        self.assertEqual(normalized[0], {
            "op": "org.member.upsert", "user_id": "u-new", "organization_id": "org-a",
            "user_role": "org_member", "enabled": True,
        })
        self.assertEqual(normalized[1], {
            "op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-new",
            "role": "user", "enabled": True,
        })
        self.assertEqual(normalized[2]["op"], "team.upsert")
        self.assertEqual(normalized[2]["id"], "tm-a")
        self.assertEqual(normalized[2]["tenant_id"], "t1")
        self.assertEqual(normalized[2]["organization_id"], "org-a")
        self.assertEqual(normalized[2]["name"], "团队 A")
        self.assertEqual(normalized[2]["models"], ["m-one", "m-two"])
        self.assertTrue(normalized[2]["enabled"])
        self.assertEqual(normalized[3]["op"], "project.upsert")
        self.assertEqual(normalized[3]["id"], "p-a")
        self.assertEqual(normalized[3]["team_id"], "tm-a")
        self.assertEqual(normalized[3]["name"], "项目 A")
        self.assertEqual(normalized[3]["models"], ["m-one"])
        self.assertEqual(self._count("organization_memberships", "user_id='u-new' AND organization_id='org-a'"), 1)
        self.assertEqual(self._count("team_memberships", "team_id='tm-a' AND user_id='u-new'"), 1)
        self.assertEqual(json.loads(self._row("SELECT models FROM teams WHERE id='tm-a'")[0]), ["m-one", "m-two"])
        self.assertEqual(json.loads(self._row("SELECT models FROM projects WHERE id='p-a'")[0]), ["m-one"])

    async def test_repeated_idempotency_key_is_idempotent(self):
        ops = [
            {"op": "org.member.upsert", "user_id": "u-new", "organization_id": "org-a"},
            {"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-new"},
        ]
        runner = _FakeRunner(self.keys)
        first = await change_flow.apply_onboarding_identity_ops(
            ops, source_kind="invitation", source_id="inv-1", idempotency_key="invitation:inv-1", runner=runner,
        )
        second = await change_flow.apply_onboarding_identity_ops(
            ops, source_kind="invitation", source_id="inv-1", idempotency_key="invitation:inv-1", runner=runner,
        )
        self.assertTrue(first["ok"])
        self.assertTrue(second["ok"])
        self.assertEqual(first["change_id"], second["change_id"])
        self.assertTrue(second["replayed"])
        self.assertEqual(len(runner.calls), 2)
        self.assertEqual(runner.calls[0]["doc"]["ops"], runner.calls[1]["doc"]["ops"])
        self.assertEqual(self._count("organization_memberships", "user_id='u-new' AND organization_id='org-a'"), 1)
        self.assertEqual(self._count("team_memberships", "team_id='tm-a' AND user_id='u-new'"), 1)

    async def test_org_and_team_membership_batch_for_new_org_member(self):
        ops = [
            {"op": "org.member.upsert", "user_id": "u-new", "organization_id": "org-a"},
            {"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-new"},
        ]
        runner = _FakeRunner(self.keys)
        result = await change_flow.apply_onboarding_identity_ops(
            ops, source_kind="registration", source_id="r-batch", idempotency_key="registration:r-batch",
            runner=runner,
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(self._count("team_memberships", "team_id='tm-a' AND user_id='u-new'"), 1)

    async def test_team_member_requires_org_membership_or_batch_org_upsert(self):
        ops = [{"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-new"}]
        runner = _FakeRunner(self.keys)
        result = await change_flow.apply_onboarding_identity_ops(
            ops, source_kind="invitation", source_id="inv-x", idempotency_key="invitation:inv-x", runner=runner,
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "identity_scope_invalid")
        self.assertFalse(result["retryable"])
        self.assertEqual(runner.calls, [])
        # 已有组织成员关系可以单独加入团队
        ops_ok = [{"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-member"}]
        result_ok = await change_flow.apply_onboarding_identity_ops(
            ops_ok, source_kind="invitation", source_id="inv-y", idempotency_key="invitation:inv-y", runner=runner,
        )
        self.assertTrue(result_ok["ok"], result_ok)

    async def test_standalone_team_member_only_requires_user(self):
        ops = [{"op": "team.member.upsert", "team_id": "tm-standalone", "user_id": "u-new"}]
        runner = _FakeRunner(self.keys)
        result = await change_flow.apply_onboarding_identity_ops(
            ops, source_kind="invitation", source_id="inv-solo", idempotency_key="invitation:inv-solo", runner=runner,
        )
        self.assertTrue(result["ok"], result)

    async def test_unsupported_ops_and_payload_shapes_are_rejected(self):
        runner = _FakeRunner(self.keys)
        bad_payloads = [
            "not-a-list",
            {"op": "org.member.upsert"},
            ["not-a-dict"],
            [{"op": "org.member.remove", "user_id": "u-new", "organization_id": "org-a"}],
            [{"op": "user.upsert", "id": "u-new"}],
            [{"op": "team.disable", "id": "tm-a"}],
            [{"op": "team.upsert", "id": "tm-a", "models": "m-one"}],
            [{"op": "team.upsert", "id": "tm-a", "models": [1]}],
            [{"op": ["not-hashable"]}],
        ]
        for index, ops in enumerate(bad_payloads):
            with self.subTest(ops=ops):
                result = await change_flow.apply_onboarding_identity_ops(
                    ops, source_kind="test", source_id=str(index),
                    idempotency_key=f"test:{index}", runner=runner,
                )
                self.assertFalse(result["ok"], result)
                self.assertEqual(result["error"], "unsupported_provision_op")
                self.assertFalse(result["retryable"])
        self.assertEqual(runner.calls, [])

    async def test_missing_user_and_cross_org_or_disabled_targets(self):
        runner = _FakeRunner(self.keys)
        cases = [
            [{"op": "org.member.upsert", "organization_id": "org-a"}],
            [{"op": "team.member.upsert", "team_id": "tm-a"}],
            [{"op": "org.member.upsert", "user_id": "u-no-such", "organization_id": "org-a"}],
            [{"op": "org.member.upsert", "user_id": "u-new", "organization_id": "org-off"}],
            [{"op": "org.member.upsert", "user_id": "u-new", "organization_id": "org-a", "user_role": "platform_admin"}],
            [{"op": "org.member.upsert", "user_id": "u-new", "organization_id": "org-a", "user_role": ["x"]}],
            [{"op": "team.member.upsert", "team_id": "tm-b", "user_id": "u-new"}],
            [{"op": "team.member.upsert", "team_id": "tm-off", "user_id": "u-member"}],
            [{"op": "team.member.upsert", "team_id": "tm-a", "user_id": "u-new", "role": "owner"}],
            [{"op": "team.upsert", "id": "tm-off", "models": ["m-one"]}],
            [{"op": "project.upsert", "id": "p-off", "models": ["m-one"]}],
            [{"op": "project.upsert", "id": "p-no-such", "models": ["m-one"]}],
        ]
        for index, ops in enumerate(cases):
            with self.subTest(ops=ops):
                result = await change_flow.apply_onboarding_identity_ops(
                    ops, source_kind="test", source_id=str(index),
                    idempotency_key=f"scope:{index}", runner=runner,
                )
                self.assertFalse(result["ok"], result)
                self.assertEqual(result["error"], "identity_scope_invalid")
                self.assertFalse(result["retryable"])
        self.assertEqual(runner.calls, [])

    async def test_models_ops_cannot_modify_other_fields(self):
        runner = _FakeRunner(self.keys)
        cases = [
            {"op": "team.upsert", "id": "tm-a", "models": ["m-one"], "name": "被改名"},
            {"op": "team.upsert", "id": "tm-a", "models": ["m-one"], "organization_id": "org-b"},
            {"op": "team.upsert", "id": "tm-a", "models": ["m-one"], "enabled": False},
            {"op": "team.upsert", "id": "tm-a", "models": ["m-one"], "tenant_id": "t2"},
            {"op": "team.upsert", "id": "tm-a", "models": ["m-one"], "unexpected": "x"},
            {"op": "project.upsert", "id": "p-a", "models": ["m-one"], "team_id": "tm-b"},
            {"op": "project.upsert", "id": "p-a", "models": ["m-one"], "name": "改名"},
            {"op": "project.upsert", "id": "p-a", "models": ["m-one"], "extra": True},
        ]
        for index, op in enumerate(cases):
            with self.subTest(op=op):
                result = await change_flow.apply_onboarding_identity_ops(
                    [op], source_kind="test", source_id=str(index),
                    idempotency_key=f"fields:{index}", runner=runner,
                )
                self.assertFalse(result["ok"], result)
                self.assertEqual(result["error"], "unsupported_provision_op")
        # 显式携带与现状一致的字段（WP04 重建既有行再改 models）应允许
        op = {
            "op": "team.upsert", "id": "tm-a", "models": ["m-one"],
            "tenant_id": "t1", "organization_id": "org-a", "name": "团队 A",
            "team_alias": None, "description": None, "enabled": True,
        }
        result = await change_flow.apply_onboarding_identity_ops(
            [op], source_kind="test", source_id="same", idempotency_key="fields:same", runner=runner,
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(runner.calls[-1]["doc"]["ops"][0]["name"], "团队 A")
        self.assertEqual(runner.calls[-1]["doc"]["ops"][0]["models"], ["m-one"])

    async def test_empty_ops_is_noop_success(self):
        runner = _FakeRunner(self.keys)
        result = await change_flow.apply_onboarding_identity_ops(
            [], source_kind="test", source_id="empty", idempotency_key="empty", runner=runner,
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(result["ops_count"], 0)
        self.assertEqual(runner.calls, [])

    async def test_gateway_failures_map_to_retryable_without_leaking_output(self):
        ops = [{"op": "org.member.upsert", "user_id": "u-new", "organization_id": "org-a"}]
        outcomes = [
            (2, {"ok": False, "errors": ["SQL syntax secret=abc"]}, "raw stderr", None),
            (3, None, "change_id conflict", None),
            (4, None, "CLI EXPLODED", None),
            (0, None, "empty stdout", None),
            (0, {"ok": False, "errors": ["HTTP 400 invalid"]}, "", None),
            RuntimeError("HTTP 500 boom"),
        ]
        for index, outcome in enumerate(outcomes):
            with self.subTest(outcome=outcome):
                runner = _FakeRunner(self.keys, outcome=outcome)
                result = await change_flow.apply_onboarding_identity_ops(
                    ops, source_kind="test", source_id=str(index),
                    idempotency_key=f"fail:{index}", runner=runner,
                )
                self.assertFalse(result["ok"], result)
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["error"], "identity_apply_failed")
                self.assertTrue(result["retryable"])
                rendered = json.dumps(result, ensure_ascii=False)
                for forbidden in ("SQL", "secret", "stderr", "CLI EXPLODED", "boom", "HTTP 500"):
                    self.assertNotIn(forbidden, rendered)

    async def test_change_id_depends_on_idempotency_key_and_ops_deterministically(self):
        ops = [{"op": "org.member.upsert", "user_id": "u-new", "organization_id": "org-a"}]
        runner = _FakeRunner(self.keys)
        first = await change_flow.apply_onboarding_identity_ops(
            ops, source_kind="test", source_id="a", idempotency_key="key-a", runner=runner,
        )
        again = await change_flow.apply_onboarding_identity_ops(
            [dict(ops[0])], source_kind="test", source_id="a", idempotency_key="key-a", runner=runner,
        )
        other = await change_flow.apply_onboarding_identity_ops(
            ops, source_kind="test", source_id="b", idempotency_key="key-b", runner=runner,
        )
        self.assertEqual(first["change_id"], again["change_id"])
        self.assertNotEqual(first["change_id"], other["change_id"])


if __name__ == "__main__":
    unittest.main()
