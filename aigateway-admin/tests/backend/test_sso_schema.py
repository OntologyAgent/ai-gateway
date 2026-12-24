"""WP01/M17.22：管理库 schema v15、SSO 事务与邮箱补录仓储测试（标准库 unittest）。"""

from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from server.auth.store import AuthError, AuthStore, SCHEMA_VERSION
from server.onboarding.store import OnboardingStore


class FakeClock:
    def __init__(self, start=1_800_000_000.0):
        self.t = float(start)

    def __call__(self):
        return self.t


def state_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class SsoSchemaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "admin.db")
        self.clock = FakeClock()
        self.auth = AuthStore(self.db, now_fn=self.clock)
        self.auth.initialize()
        self.store = OnboardingStore(self.db, now_fn=self.clock)

    def tearDown(self):
        self.tmp.cleanup()

    def _account(self, login="alice"):
        account, _ = self.auth.create_account(login, "internal", "Alice", created_by="bootstrap")
        return account

    def test_fresh_db_is_v15_with_sso_transaction_and_email_tables(self):
        self.assertEqual(SCHEMA_VERSION, 15)
        conn = sqlite3.connect(self.db)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 15)
            cols = {row[1] for row in conn.execute("PRAGMA table_info(admin_sso_transactions)")}
            self.assertTrue({
                "id", "provider", "state_hash", "nonce", "code_verifier", "redirect_uri",
                "kind", "account_id", "expires_at", "consumed_at", "created_at",
            }.issubset(cols))
            email_cols = {row[1] for row in conn.execute("PRAGMA table_info(admin_sso_email_requests)")}
            self.assertTrue({
                "id", "ticket_hash", "provider", "external_subject", "display_name", "email",
                "token_hash", "expires_at", "consumed_at", "revoked_at", "send_count",
                "attempts", "source_ip", "user_agent", "created_at", "updated_at",
            }.issubset(email_cols))
            indexes = {row[1] for row in conn.execute(
                "SELECT type, name FROM sqlite_master WHERE type='index' "
                "AND tbl_name='admin_sso_email_requests'"
            )}
            self.assertIn("idx_admin_sso_email_requests_expires", indexes)
            self.assertIn("idx_admin_sso_email_requests_email", indexes)
        finally:
            conn.close()

    def test_v11_migration_adds_sso_table_idempotently(self):
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("DROP TABLE admin_sso_transactions")
            conn.execute("PRAGMA user_version=11")
            conn.commit()
        finally:
            conn.close()
        AuthStore(self.db).initialize()
        AuthStore(self.db).initialize()
        conn = sqlite3.connect(self.db)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 15)
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='admin_sso_transactions'"
            ).fetchone())
        finally:
            conn.close()

    def test_v14_migration_adds_sso_email_table_idempotently(self):
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("DROP TABLE admin_sso_email_requests")
            conn.execute("PRAGMA user_version=14")
            conn.commit()
        finally:
            conn.close()
        auth_store_module = __import__("server.auth.store", fromlist=["_migrate_to_v15"])
        conn = sqlite3.connect(self.db)
        try:
            auth_store_module._migrate_to_v15(conn)
            auth_store_module._migrate_to_v15(conn)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 15)
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='admin_sso_email_requests'"
            ).fetchone())
        finally:
            conn.close()
        AuthStore(self.db).initialize()
        AuthStore(self.db).initialize()
        conn = sqlite3.connect(self.db)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 15)
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='admin_sso_email_requests'"
            ).fetchone())
        finally:
            conn.close()

    def test_sso_email_request_and_token_store_only_hashes(self):
        ticket_hash = state_hash("ticket-1")
        row = self.store.create_sso_email_request(
            "dingtalk", "sub-1", "Alice", ticket_hash,
            expires_at=int(self.clock()) + 300, source_ip="203.0.113.9", user_agent="ua-test",
        )
        self.assertTrue(row["id"].startswith("sso_em_"))
        self.assertEqual(row["ticket_hash"], ticket_hash)
        self.assertIsNone(row["email"])
        self.assertIsNone(row["token_hash"])
        fetched = self.store.get_sso_email_request_by_ticket_hash(ticket_hash)
        self.assertEqual(fetched["id"], row["id"])
        token_hash = state_hash("token-1")
        updated = self.store.issue_sso_email_token(
            row["id"], "Alice@Example.com", token_hash, int(self.clock()) + 300,
        )
        self.assertEqual(updated["email"], "alice@example.com")
        self.assertEqual(updated["token_hash"], token_hash)
        self.assertEqual(updated["send_count"], 1)
        self.assertEqual(
            self.store.get_sso_email_request_by_token_hash(token_hash)["id"], row["id"],
        )
        consumed = self.store.consume_sso_email_token(token_hash)
        self.assertEqual(consumed["email"], "alice@example.com")
        self.assertEqual(consumed["attempts"], 1)
        with self.assertRaises(AuthError) as ctx:
            self.store.consume_sso_email_token(token_hash)
        self.assertEqual(ctx.exception.code, "sso_email_used")

    def test_concurrent_sso_email_token_consume_only_one_succeeds(self):
        row = self.store.create_sso_email_request(
            "dingtalk", "sub-race-email", "Race", state_hash("ticket-race"),
            expires_at=int(self.clock()) + 300,
        )
        token_hash = state_hash("token-race")
        self.store.issue_sso_email_token(row["id"], "race@example.com", token_hash, int(self.clock()) + 300)
        barrier = threading.Barrier(4)
        results: list[str] = []
        lock = threading.Lock()

        def worker():
            barrier.wait()
            try:
                self.store.consume_sso_email_token(token_hash)
                result = "ok"
            except AuthError as exc:
                result = exc.code
            with lock:
                results.append(result)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count("ok"), 1)
        self.assertTrue(all(code in ("ok", "sso_email_used") for code in results))

    def test_create_get_and_consume_transaction(self):
        account = self._account()
        row = self.store.create_sso_transaction(
            "dingtalk", state_hash("state-1"), redirect_uri="https://admin.example/callback",
            kind="bind", expires_at=int(self.clock()) + 300, nonce="nonce-1",
            code_verifier="verifier-1", account_id=account["id"],
        )
        self.assertEqual(row["provider"], "dingtalk")
        self.assertEqual(row["account_id"], account["id"])
        fetched = self.store.get_sso_transaction_by_state_hash(state_hash("state-1"))
        self.assertEqual(fetched["id"], row["id"])
        consumed = self.store.consume_sso_transaction(state_hash("state-1"))
        self.assertEqual(consumed["id"], row["id"])
        self.assertEqual(consumed["consumed_at"], int(self.clock()))
        with self.assertRaises(AuthError) as ctx:
            self.store.consume_sso_transaction(state_hash("state-1"))
        self.assertEqual(ctx.exception.code, "sso_transaction_invalid")

    def test_expired_transaction_rejected_and_cleaned(self):
        self.store.create_sso_transaction(
            "feishu", state_hash("state-exp"), redirect_uri="https://admin.example/callback",
            kind="login", expires_at=int(self.clock()) + 1,
        )
        self.clock.t += 1
        with self.assertRaises(AuthError) as ctx:
            self.store.consume_sso_transaction(state_hash("state-exp"))
        self.assertEqual(ctx.exception.code, "sso_transaction_expired")
        self.assertEqual(self.store.cleanup_expired_sso_transactions(), 1)
        self.assertIsNone(self.store.get_sso_transaction_by_state_hash(state_hash("state-exp")))

    def test_concurrent_consume_only_one_succeeds(self):
        self.store.create_sso_transaction(
            "entra", state_hash("state-race"), redirect_uri="https://admin.example/callback",
            kind="login", expires_at=int(self.clock()) + 300,
        )
        barrier = threading.Barrier(4)
        results: list[str] = []
        lock = threading.Lock()

        def worker():
            barrier.wait()
            try:
                self.store.consume_sso_transaction(state_hash("state-race"))
                result = "ok"
            except AuthError as exc:
                result = exc.code
            with lock:
                results.append(result)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count("ok"), 1)
        self.assertTrue(all(code in ("ok", "sso_transaction_invalid") for code in results))

    def test_touch_identity_login_updates_last_login(self):
        account = self._account()
        self.store.create_account_identity(
            "feishu", "ou_1", account["id"], email_at_provider="alice@example.com",
        )
        updated = self.store.touch_account_identity_login("feishu", "ou_1", "2026-12-22T00:00:00Z")
        self.assertEqual(updated["last_login_at"], "2026-12-22T00:00:00Z")
        with self.assertRaises(AuthError) as ctx:
            self.store.touch_account_identity_login("feishu", "missing")
        self.assertEqual(ctx.exception.code, "identity_not_found")

    def test_invalid_transaction_parameters_fail_closed(self):
        with self.assertRaises(AuthError):
            self.store.create_sso_transaction(
                "dingtalk", "not-a-sha256", redirect_uri="https://x", kind="login", expires_at=1,
            )
        with self.assertRaises(AuthError):
            self.store.create_sso_transaction(
                "dingtalk", state_hash("state-bad-kind"), redirect_uri="https://x",
                kind="other", expires_at=int(self.clock()) + 10,
            )
        with self.assertRaises(AuthError):
            self.store.create_sso_transaction(
                "dingtalk", state_hash("state-missing-account"), redirect_uri="https://x",
                kind="bind", expires_at=int(self.clock()) + 10, account_id="missing",
            )


if __name__ == "__main__":
    unittest.main()
