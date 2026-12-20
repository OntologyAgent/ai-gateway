"""身份模型写链路的小校验：内置租户注入与身份库二进制判定（不连真实网关二进制）。"""

from __future__ import annotations

import unittest
from unittest import mock

import server.main as main
from server.system import change_flow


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


if __name__ == "__main__":
    unittest.main()
