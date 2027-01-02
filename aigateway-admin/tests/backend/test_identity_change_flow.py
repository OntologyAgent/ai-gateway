"""身份模型写链路的小校验：内置租户注入与身份库二进制判定（不连真实网关二进制）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import server.main as main
from server.auth.store import AuthStore
from server.system import change_flow
from server.system.change_routes import _sync_auth_account_status


class IdentityChangeFlowTests(unittest.TestCase):
    def test_touches_keys_store_for_new_identity_ops(self):
        for op in (
            {"op": "org.upsert", "id": "o1"},
            {"op": "user.upsert", "id": "u1"},
            {"op": "org.member.upsert", "user_id": "u1", "organization_id": "o1"},
            {"op": "team.upsert", "id": "t1"},
            {"op": "team.member.remove", "team_id": "t1", "user_id": "u1"},
            {"op": "project.upsert", "id": "p1", "team_id": "t1"},
            {"op": "key.create", "user_id": "u1"},
        ):
            self.assertTrue(change_flow._touches_keys_store({"ops": [op]}), op)
        for op in ({"op": "setting.upsert", "key": "usage.day_offset"}, {"op": "provider.upsert", "id": "p"}):
            self.assertFalse(change_flow._touches_keys_store({"ops": [op]}), op)

    def test_inject_builtin_tenant_covers_new_identity_ops(self):
        ops = [
            {"op": "org.upsert", "id": "o1"},
            {"op": "dictionary.upsert", "kind": "application", "id": "a1"},
            {"op": "user.upsert", "id": "u1"},
            {"op": "team.upsert", "id": "t1"},
            {"op": "project.upsert", "id": "p1", "team_id": "t1"},
        ]
        with mock.patch.object(main, "KEYS_DB", ""):
            main._inject_builtin_tenant(ops)
        for op in ops:
            self.assertEqual(op.get("tenant_id"), "t1", op)


class OrgMemberScopeTests(unittest.TestCase):
    def test_org_admin_can_manage_members_only_in_own_org(self):
        scope = {
            "unrestricted": False, "invalid": False, "org_id": "o1", "org_ids": ["o1"],
            "projects": None, "role": "org_admin", "admin_org_ids": ["o1"],
        }
        with mock.patch.object(main.bindings_module, "scope_for_ctx", return_value=scope):
            allowed = change_flow._scope_problem(
                main, {"account_id": "u1"},
                [{"op": "org.member.upsert", "user_id": "u2", "organization_id": "o1"}],
                "org_admin",
            )
            self.assertIsNone(allowed)
            denied = change_flow._scope_problem(
                main, {"account_id": "u1"},
                [{"op": "org.member.remove", "user_id": "u2", "organization_id": "o2"}],
                "org_admin",
            )
            self.assertIsNotNone(denied)
            member_denied = change_flow._scope_problem(
                main, {"account_id": "u1"},
                [{"op": "org.member.upsert", "user_id": "u2", "organization_id": "o1"}],
                "org_member",
            )
            self.assertIsNotNone(member_denied)


class AuthStatusSyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_user_toggle_syncs_linked_login_account_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            admin_db = Path(tmp) / "admin.db"
            keys_db = Path(tmp) / "keys.db"
            store = AuthStore(str(admin_db))
            store.initialize()
            account, invite = store.create_account("linked", "internal", "Linked", created_by="test")
            store.accept_invite(invite["token"], "StrongPassw0rd!")
            request = SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"))
            ctx = {"account_id": "tester"}
            with mock.patch.object(main, "_get_auth_store", return_value=store), \
                 mock.patch.object(main, "KEYS_DB", str(keys_db)):
                await _sync_auth_account_status(
                    main, ctx, request, [{"op": "user.disable", "id": account["id"]}], {"ok": True}
                )
                self.assertEqual(store.get_account(account["id"])["status"], "disabled")
                await _sync_auth_account_status(
                    main, ctx, request, [{"op": "user.enable", "id": account["id"]}], {"ok": True}
                )
                self.assertEqual(store.get_account(account["id"])["status"], "active")
                await _sync_auth_account_status(
                    main, ctx, request, [{"op": "user.disable", "id": account["id"]}], {"ok": False}
                )
                self.assertEqual(store.get_account(account["id"])["status"], "active")


if __name__ == "__main__":
    unittest.main()
