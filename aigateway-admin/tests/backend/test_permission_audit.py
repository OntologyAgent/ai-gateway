"""权限与账号变更审计视图（M9.10）单测：事件转换、差异白名单、合并读取与零明文。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from server.auth import permission_audit as permission_audit
from server.auth.store import AuthStore


class EventToChangeTests(unittest.TestCase):
    def test_role_changed_maps_to_permission_diff(self):
        row = permission_audit.event_to_change(
            {
                "id": 7,
                "ts": "2026-12-16T01:00:00Z",
                "event": "role_changed",
                "actor_id": "acct-root",
                "target_account_id": "acct-alice",
                "login_name": "alice",
                "actor_login": "root",
                "target_login": "alice",
                "source_ip": "10.0.0.1",
                "result": "success",
                "detail": json.dumps({"before": "internal_readonly", "after": "ops"}),
            }
        )
        self.assertIsNotNone(row)
        self.assertEqual(row["change_id"], "auth-7")
        self.assertEqual(row["category"], "permission")
        self.assertEqual(row["source"], "admin_auth_events")
        self.assertEqual(row["source_ip"], "10.0.0.1")
        self.assertEqual(row["result"], "applied")
        self.assertEqual(row["actor"], "root")
        self.assertEqual(row["ops"], [{"op": "account.role", "id": "alice"}])
        self.assertIn("内部只读", row["reason"])
        self.assertIn("运维", row["reason"])
        self.assertEqual(row["changes"][0]["diff"]["role"], ["内部只读", "运维"])
        self.assertIsNone(row["scope"])

    def test_account_lifecycle_and_session_events(self):
        created = permission_audit.event_to_change(
            {
                "id": 1, "ts": "2026-12-16T01:00:01Z", "event": "account_created",
                "actor_login": "root", "target_login": "bob", "result": "success",
                "detail": json.dumps({"kind": "internal", "role": "internal_readonly"}),
            }
        )
        self.assertEqual(created["changes"][0]["diff"]["kind"], [None, "内部账号"])
        self.assertEqual(created["changes"][0]["diff"]["role"], [None, "内部只读"])
        self.assertIn("创建账号 bob", created["reason"])

        disabled = permission_audit.event_to_change(
            {
                "id": 2, "ts": "2026-12-16T01:00:02Z", "event": "account_disabled",
                "actor_login": "root", "target_login": "bob", "result": "success",
                "detail": json.dumps({"status_before": "active", "status_after": "disabled"}),
            }
        )
        self.assertEqual(disabled["ops"], [{"op": "account.disable", "id": "bob"}])
        self.assertEqual(disabled["changes"][0]["diff"]["status"], ["启用中", "已停用"])

        enabled = permission_audit.event_to_change(
            {
                "id": 5, "ts": "2026-12-16T01:00:05Z", "event": "account_enabled",
                "actor_login": "root", "target_login": "bob", "result": "success",
                "detail": json.dumps({"status_before": "disabled", "status_after": "active"}),
            }
        )
        self.assertEqual(enabled["ops"], [{"op": "account.enable", "id": "bob"}])
        self.assertIn("启用账号 bob", enabled["reason"])

        invite = permission_audit.event_to_change(
            {
                "id": 6, "ts": "2026-12-16T01:00:06Z", "event": "invite_issued",
                "actor_login": "root", "target_login": "bob", "result": "success",
                "detail": json.dumps({}),
            }
        )
        self.assertEqual(invite["ops"], [{"op": "account.invite", "id": "bob"}])
        self.assertIn("重发邀请 bob", invite["reason"])
        created_invite = permission_audit.event_to_change(
            {
                "id": 8, "ts": "2026-12-16T01:00:08Z", "event": "invite_issued",
                "actor_login": "root", "target_login": "bob", "result": "success",
                "detail": json.dumps({"created_account": True}),
            }
        )
        self.assertIn("发出邀请 bob", created_invite["reason"])
        self.assertNotIn("重发", created_invite["reason"])

        reset = permission_audit.event_to_change(
            {
                "id": 3, "ts": "2026-12-16T01:00:03Z", "event": "password_reset",
                "actor_login": "root", "target_login": "bob", "result": "success",
                "detail": json.dumps({"must_change_password_before": False, "must_change_password_after": True}),
            }
        )
        self.assertEqual(reset["ops"], [{"op": "account.reset_password", "id": "bob"}])
        self.assertEqual(reset["changes"][0]["diff"]["must_change_password"], ["否", "是"])

        revoked = permission_audit.event_to_change(
            {
                "id": 4, "ts": "2026-12-16T01:00:04Z", "event": "session_revoked",
                "actor_login": "bob", "target_login": "bob", "result": "success",
                "detail": json.dumps({"revoked_others": 2}),
            }
        )
        self.assertEqual(revoked["ops"], [{"op": "session.revoke", "id": "bob"}])
        self.assertIn("2 个", revoked["reason"])

    def test_ignored_events_and_no_secret_leak(self):
        for name in ("login_success", "login_failed", "logout", "password_changed", "reauth_failed", "reauth_success"):
            self.assertIsNone(permission_audit.event_to_change({"id": 9, "event": name, "result": "success"}))
        # detail 里混入密码 / 令牌字段也不会被透出（只按白名单提取字段）
        row = permission_audit.event_to_change(
            {
                "id": 10, "ts": "2026-12-16T01:10:00Z", "event": "role_changed",
                "actor_login": "root", "target_login": "carol", "result": "success",
                "detail": json.dumps({
                    "before": "internal_readonly", "after": "ops",
                    "password": "should-not-leak", "token": "tok-secret-123",
                }),
            }
        )
        blob = json.dumps(row, ensure_ascii=False)
        self.assertNotIn("should-not-leak", blob)
        self.assertNotIn("tok-secret-123", blob)


class PermissionChangesReadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "admin.db"
        self.store = AuthStore(self.db)
        self.store.initialize()
        self.root, inv = self.store.create_account("root", "internal", "Root", created_by="bootstrap")
        self.store.accept_invite(inv["token"], "root long password 1")
        self.alice, inv = self.store.create_account("alice", "internal", "Alice", created_by=self.root["id"])
        self.store.accept_invite(inv["token"], "alice long password 1")
        self.root_id = self.root["id"]
        self.alice_id = self.alice["id"]

    def tearDown(self):
        self.tmp.cleanup()

    def _event(self, event, *, actor=None, target=None, detail=None, result="success", method="test"):
        self.store.record_auth_event(
            event, actor_id=actor or self.root_id, target_account_id=target or self.alice_id,
            login_name="alice", source_ip="10.0.0.5", method=method, result=result, detail=detail,
        )

    def test_reads_only_permission_events_newest_first_with_actor_login(self):
        self._event("login_success", method="password")
        self._event("account_created", detail={"kind": "internal", "role": "internal_readonly"})
        self._event("role_changed", detail={"before": "internal_readonly", "after": "ops"})
        self._event("account_disabled", detail={"status_before": "active", "status_after": "disabled"})
        self._event("reauth_failed", result="failed", detail={"reason": "invalid_credentials"})
        rows = permission_audit.permission_changes(self.db, limit=10)
        self.assertEqual([r["ops"][0]["op"] for r in rows], ["account.disable", "account.role", "account.create"])
        self.assertTrue(all(r["category"] == "permission" and r["source"] == "admin_auth_events" for r in rows))
        self.assertTrue(all(r["actor"] == "root" for r in rows))
        blob = json.dumps(rows, ensure_ascii=False)
        self.assertNotIn("long password", blob)
        self.assertNotIn("password_hash", blob)
        self.assertNotIn("token", blob)
        self.assertEqual(len(permission_audit.permission_changes(self.db, limit=2)), 2)

    def test_missing_or_broken_admin_db_is_safe(self):
        missing = Path(self.tmp.name) / "nope.db"
        self.assertEqual(permission_audit.permission_changes(missing), [])
        broken = Path(self.tmp.name) / "broken.db"
        broken.write_text("not a database", encoding="utf-8")
        self.assertEqual(permission_audit.permission_changes(broken), [])


if __name__ == "__main__":
    unittest.main()
