"""敏感操作二次验证（M9.4）单测：一次性凭证存储、核销、过期与 v3→v4 迁移。"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from server import main as admin_main
from server.auth.store import AuthStore


class ReauthStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "admin.db"
        self.store = AuthStore(self.db)
        self.store.initialize()
        self.account, inv = self.store.create_account("steward", "internal", "Steward", created_by="bootstrap")
        self.store.accept_invite(inv["token"], "steward long password 1")
        self.account_id = self.account["id"]

    def tearDown(self):
        self.tmp.cleanup()

    def test_issue_consume_once_and_hash_only(self):
        issued = self.store.issue_reauth_token(self.account_id, "sess_1", "change.apply", "ctx-1", 300)
        token = issued["token"]
        self.assertGreaterEqual(len(token), 20)
        # 库里只有哈希，没有明文
        conn = sqlite3.connect(self.db)
        row = conn.execute("SELECT token_hash, consumed_at FROM admin_reauth_tokens").fetchone()
        conn.close()
        self.assertEqual(len(row[0]), 64)
        self.assertNotEqual(row[0], token)
        self.assertNotIn(token, row[0])
        self.assertIsNone(row[1])

        ok, reason = self.store.consume_reauth_token(token, self.account_id, "sess_1", "change.apply", "ctx-1")
        self.assertTrue(ok)
        self.assertIsNone(reason)
        again_ok, again_reason = self.store.consume_reauth_token(token, self.account_id, "sess_1", "change.apply", "ctx-1")
        self.assertFalse(again_ok)
        self.assertEqual(again_reason, "consumed")

    def test_scope_account_session_and_expiry_bindings(self):
        issued = self.store.issue_reauth_token(self.account_id, "sess_1", "change.apply", "ctx-1", 300)
        token = issued["token"]
        cases = [
            ("wrong context", self.account_id, "sess_1", "change.apply", "ctx-2", "scope_mismatch"),
            ("wrong scope", self.account_id, "sess_1", "other.scope", "ctx-1", "scope_mismatch"),
            ("wrong session", self.account_id, "sess_2", "change.apply", "ctx-1", "invalid"),
            ("wrong account", "acct-other", "sess_1", "change.apply", "ctx-1", "invalid"),
        ]
        for label, account_id, session_id, scope, context, expected in cases:
            ok, reason = self.store.consume_reauth_token(token, account_id, session_id, scope, context)
            self.assertFalse(ok, label)
            self.assertEqual(reason, expected, label)
        # 失败的核销不消耗凭证：正确参数仍可使用
        ok, reason = self.store.consume_reauth_token(token, self.account_id, "sess_1", "change.apply", "ctx-1")
        self.assertTrue(ok, reason)

        expired = self.store.issue_reauth_token(self.account_id, "sess_1", "change.apply", "ctx-2", 300)
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE admin_reauth_tokens SET expires_at=1 WHERE context='ctx-2'")
        conn.commit()
        conn.close()
        ok, reason = self.store.consume_reauth_token(expired["token"], self.account_id, "sess_1", "change.apply", "ctx-2")
        self.assertFalse(ok)
        self.assertEqual(reason, "expired")

        missing_ok, missing_reason = self.store.consume_reauth_token("", self.account_id, "sess_1", "change.apply", "ctx-1")
        self.assertFalse(missing_ok)
        self.assertEqual(missing_reason, "missing")

    def test_v3_database_is_migrated_to_v4_with_reauth_table(self):
        conn = sqlite3.connect(self.db)
        conn.execute("DROP TABLE admin_reauth_tokens")
        conn.execute("PRAGMA user_version=3")
        conn.commit()
        conn.close()
        AuthStore(self.db).initialize()
        conn = sqlite3.connect(self.db)
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
        self.assertEqual(version, 13)
        self.assertIn("admin_reauth_tokens", tables)
        issued = self.store.issue_reauth_token(self.account_id, "sess_1", "change.apply", "ctx-m", 300)
        ok, _ = self.store.consume_reauth_token(issued["token"], self.account_id, "sess_1", "change.apply", "ctx-m")
        self.assertTrue(ok)

    def test_sensitive_ops_and_repeat_issue(self):
        self.assertEqual(
            admin_main._sensitive_ops([{"op": "key.revoke", "id": "k1"}, {"op": "org.upsert"}]),
            ["key.revoke"],
        )
        self.assertEqual(
            admin_main._sensitive_ops([{"op": "provider.set_secret"}, {"op": "key.create"}, {"op": "key.revoke"}]),
            ["key.create", "key.revoke", "provider.set_secret"],
        )
        self.assertEqual(admin_main._sensitive_ops([{"op": "org.upsert"}, "bad"]), [])
        self.assertEqual(
            admin_main._sensitive_ops([{"op": "price.publish", "id": "p1"}, {"op": "provider.upsert"}]),
            ["price.publish"],
        )
        first = self.store.issue_reauth_token(self.account_id, "sess_1", "change.apply", "ctx-a", 300)
        second = self.store.issue_reauth_token(self.account_id, "sess_1", "change.apply", "ctx-b", 300)
        self.assertNotEqual(first["token"], second["token"])


if __name__ == "__main__":
    unittest.main()
