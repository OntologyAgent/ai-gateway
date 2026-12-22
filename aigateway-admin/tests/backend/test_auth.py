"""server/auth.py 单元测试（标准库 unittest）。"""
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from server.auth.store import (
    ARGON2_HASH_BYTES,
    ARGON2_MEMORY_COST,
    ARGON2_PARALLELISM,
    ARGON2_TIME_COST,
    AuthError,
    AuthStore,
    LoginRateLimiter,
    SchemaError,
    hash_password,
    password_needs_rehash,
    validate_password_policy,
    verify_password,
)


class FakeClock:
    def __init__(self, start=1_800_000_000.0):
        self.t = float(start)

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


class AuthTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "admin.db")
        self.clock = FakeClock()
        self.store = AuthStore(self.db_path, now_fn=self.clock)
        self.store.initialize()

    def tearDown(self):
        self.tmp.cleanup()

    def create_account(self, login="alice", kind="internal"):
        account, invite = self.store.create_account(login, kind, "Alice", created_by="bootstrap")
        return account, invite

    def activate(self, invite, password="correct horse batter"):
        return self.store.accept_invite(invite["token"], password)


class PasswordPolicyTests(unittest.TestCase):
    def test_policy_length_and_unicode(self):
        validate_password_policy("a" * 12)
        validate_password_policy("a" * 128)
        validate_password_policy("密码密码密码密码密码密码")
        with self.assertRaises(AuthError):
            validate_password_policy("")
        with self.assertRaises(AuthError):
            validate_password_policy("short")
        with self.assertRaises(AuthError):
            validate_password_policy("x" * 129)

    def test_hash_parameters_and_verify(self):
        stored = hash_password("correct horse batter")
        self.assertTrue(stored.startswith("$argon2id$"))
        self.assertIn(f"m={ARGON2_MEMORY_COST},t={ARGON2_TIME_COST},p={ARGON2_PARALLELISM}", stored)
        self.assertTrue(verify_password("correct horse batter", stored))
        self.assertFalse(verify_password("wrong password!!", stored))
        self.assertFalse(verify_password("", stored))
        self.assertFalse(password_needs_rehash(stored))
        self.assertTrue(password_needs_rehash("legacy-hash"))
        self.assertEqual(len(hash_password("correct horse batter").split("$")[-1]), 43)


class AccountInviteTests(AuthTestCase):
    def test_create_account_and_login_name_conflict(self):
        account, invite = self.create_account("Alice")
        self.assertEqual(account["status"], "invited")
        self.assertEqual(account["id"][:2], "u-")
        self.assertIsNotNone(invite)
        self.assertNotIn("password_hash", account)
        with self.assertRaises(AuthError) as cm:
            self.store.create_account("alice", "external")
        self.assertEqual(cm.exception.code, "login_name_conflict")
        with self.assertRaises(AuthError):
            self.store.create_account("bad kind", "robot")

    def test_invite_accept_and_single_use(self):
        account, invite = self.create_account("bob")
        info = self.store.get_invite_info(invite["token"])
        self.assertTrue(info["valid"])
        self.assertEqual(info["login_name"], "bob")
        activated = self.activate(invite, "long enough pass 1")
        self.assertEqual(activated["status"], "active")
        self.assertTrue(self.store.authenticate_password("BOB", "long enough pass 1"))
        with self.assertRaises(AuthError) as cm:
            self.activate(invite, "long enough pass 2")
        self.assertEqual(cm.exception.code, "invite_used")
        # 邀请令牌明文不出现在库里
        raw = Path(self.db_path).read_bytes()
        self.assertNotIn(invite["token"].encode(), raw)

    def test_invite_expiry_and_reissue(self):
        account, invite = self.create_account("carol")
        self.clock.advance(7 * 24 * 3600 + 1)
        self.assertEqual(self.store.get_invite_info(invite["token"])["reason"], "expired")
        _, invite2 = self.store.issue_invite(account["id"])
        self.assertNotEqual(invite["token"], invite2["token"])
        self.assertEqual(self.store.get_invite_info(invite["token"])["reason"], "invalid")
        self.assertEqual(self.store.get_invite_info(invite2["token"])["valid"], True)

    def test_concurrent_invite_consumption_only_one_wins(self):
        account, invite = self.create_account("dave")
        results = []
        barrier = threading.Barrier(4)

        def worker(i):
            barrier.wait()
            try:
                self.store.accept_invite(invite["token"], f"password number {i}")
                results.append("ok")
            except AuthError as exc:
                results.append(exc.code)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads: t.start()
        for t in threads: t.join()
        self.assertEqual(results.count("ok"), 1, results)
        self.assertTrue(all(x in ("ok", "invite_used", "invite_invalid") for x in results))

    def test_disable_immediate_session_invalid(self):
        account, invite = self.create_account("erin")
        self.activate(invite, "long enough pass 9")
        session = self.store.create_session(account["id"], "10.0.0.1", "ua")
        self.assertIsNotNone(self.store.resolve_session(session["token"]))
        self.store.set_account_status(account["id"], False)
        self.assertIsNone(self.store.resolve_session(session["token"]))
        self.store.set_account_status(account["id"], True)
        self.assertIsNone(self.store.resolve_session(session["token"]))

    def test_admin_reset_password_requires_active_and_revokes_sessions(self):
        account, invite = self.create_account("frank")
        self.activate(invite, "long enough pass 10")
        session = self.store.create_session(account["id"], "10.0.0.2", "ua")
        self.store.admin_reset_password(account["id"], "another long pass 11")
        self.assertIsNone(self.store.resolve_session(session["token"]))
        self.assertTrue(self.store.get_account(account["id"])["must_change_password"])
        self.assertTrue(self.store.authenticate_password("frank", "another long pass 11"))

    def test_change_password_keeps_current_and_revokes_others(self):
        account, invite = self.create_account("grace")
        self.activate(invite, "long enough pass 12")
        with mock.patch.dict(os.environ, {"MAX_SESSIONS_PER_ACCOUNT": "5"}):
            s1 = self.store.create_session(account["id"], "10.0.0.3", "ua1")
            self.clock.advance(1)
            s2 = self.store.create_session(account["id"], "10.0.0.4", "ua2")
            self.store.change_password(account["id"], "long enough pass 12", "a newer long pass 13", s1["id"])
            self.assertIsNotNone(self.store.resolve_session(s1["token"]))
            self.assertIsNone(self.store.resolve_session(s2["token"]))
        self.assertFalse(self.store.authenticate_password("grace", "long enough pass 12"))
        self.assertTrue(self.store.authenticate_password("grace", "a newer long pass 13"))
        with self.assertRaises(AuthError) as cm:
            self.store.change_password(account["id"], "long enough pass 12", "x" * 12, s1["id"])
        self.assertEqual(cm.exception.code, "current_password_invalid")
        with self.assertRaises(AuthError) as cm:
            self.store.change_password(account["id"], "a newer long pass 13", "a newer long pass 13", s1["id"])
        self.assertEqual(cm.exception.code, "password_same")


class SessionTests(AuthTestCase):
    def test_idle_timeout_renews_activity_but_not_absolute_expiry(self):
        account, invite = self.create_account("heidi")
        self.activate(invite, "long enough pass 14")
        with mock.patch.dict(os.environ, {"SESSION_IDLE_TTL_SECONDS": "1000", "SESSION_MAX_TTL_SECONDS": "5000"}):
            session = self.store.create_session(account["id"])
            absolute_expiry = self.clock.t + 5000
            self.assertEqual(session["expires_at"], absolute_expiry)
            self.assertEqual(session["idle_ttl"], 1000)
            self.clock.advance(600)
            resolved = self.store.resolve_session(session["token"])
            self.assertIsNotNone(resolved)
            self.assertEqual(resolved["expires_at"], absolute_expiry)
            self.assertEqual(resolved["idle_expires_at"], self.clock.t + 1000)
            self.clock.advance(1001)
            self.assertIsNone(self.store.resolve_session(session["token"]))

    def test_absolute_max_lifetime_ends_active_session(self):
        account, invite = self.create_account("henry")
        self.activate(invite, "long enough pass 14b")
        with mock.patch.dict(os.environ, {"SESSION_IDLE_TTL_SECONDS": "1000", "SESSION_MAX_TTL_SECONDS": "3000"}):
            session = self.store.create_session(account["id"])
            for _ in range(5):
                self.clock.advance(500)
                self.assertIsNotNone(self.store.resolve_session(session["token"]))
            self.clock.advance(501)
            self.assertIsNone(self.store.resolve_session(session["token"]))

    def test_default_session_cap_is_single_and_new_login_kicks_old(self):
        account, invite = self.create_account("judy2")
        self.activate(invite, "long enough pass 16b")
        s1 = self.store.create_session(account["id"])
        self.clock.advance(1)
        s2 = self.store.create_session(account["id"])
        self.assertIsNone(self.store.resolve_session(s1["token"]))
        self.assertIsNotNone(self.store.resolve_session(s2["token"]))

    def test_logout_revokes_current_session(self):
        account, invite = self.create_account("ivan")
        self.activate(invite, "long enough pass 15")
        s = self.store.create_session(account["id"])
        self.assertEqual(self.store.revoke_session_by_token(s["token"]), account["id"])
        self.assertIsNone(self.store.resolve_session(s["token"]))
        self.assertEqual(self.store.list_sessions(account["id"]), [])

    def test_session_cap_revokes_oldest(self):
        account, invite = self.create_account("judy")
        self.activate(invite, "long enough pass 16")
        sessions = []
        import server.auth.store as auth_mod
        old = auth_mod.max_sessions_per_account
        auth_mod.max_sessions_per_account = lambda: 3
        try:
            for i in range(4):
                self.clock.advance(1)
                sessions.append(self.store.create_session(account["id"], source_ip=f"10.0.0.{i}"))
        finally:
            auth_mod.max_sessions_per_account = old
        self.assertIsNone(self.store.resolve_session(sessions[0]["token"]))
        for s in sessions[1:]:
            self.assertIsNotNone(self.store.resolve_session(s["token"]))
        listed = self.store.list_sessions(account["id"], sessions[-1]["id"])
        self.assertEqual(len(listed), 3)
        self.assertEqual(sum(1 for x in listed if x["is_current"]), 1)

    def test_revoked_session_token_not_in_db_and_listing_hides_hashes(self):
        account, invite = self.create_account("kate")
        self.activate(invite, "long enough pass 17")
        s = self.store.create_session(account["id"], "192.0.2.1", "test-agent")
        raw = Path(self.db_path).read_bytes()
        self.assertNotIn(s["token"].encode(), raw)
        listed = self.store.list_sessions(account["id"], s["id"])
        self.assertEqual(listed[0]["source_ip"], "192.0.2.1")
        self.assertNotIn("token", listed[0])
        self.assertNotIn("token_hash", listed[0])


class RateLimiterTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.limiter = LoginRateLimiter(window_seconds=60, limit=10, lock_seconds=300, clock=self.clock)

    def test_single_account_block_does_not_block_other_account_on_same_ip(self):
        for _ in range(10):
            self.limiter.record_failure("10.0.0.1", "alice")
        self.assertEqual(self.limiter.retry_after("10.0.0.1", "alice"), 300)
        self.assertIsNone(self.limiter.retry_after("10.0.0.1", "bob"))
        # alice 被封期间再次尝试不累加 IP
        self.limiter.record_failure("10.0.0.1", "alice")
        self.assertIsNone(self.limiter.retry_after("10.0.0.1", "bob"))

    def test_ip_block_across_accounts_and_expiry(self):
        names = ["u1", "u2"]
        for i in range(10):
            self.limiter.record_failure("10.0.0.1", names[i % 2])
        self.assertEqual(self.limiter.retry_after("10.0.0.1", "u3"), 300)
        self.clock.advance(301)
        self.assertIsNone(self.limiter.retry_after("10.0.0.1", "u3"))

    def test_success_clear(self):
        for _ in range(9):
            self.limiter.record_failure("10.0.0.1", "alice")
        self.limiter.clear("10.0.0.1", "alice")
        self.limiter.record_failure("10.0.0.1", "alice")
        self.assertIsNone(self.limiter.retry_after("10.0.0.1", "alice"))


class AccountEmailTests(AuthTestCase):
    def test_email_is_null_by_default_and_not_backfilled_from_login_name(self):
        account, invite = self.create_account("legacy@example.com", "external")
        self.assertIsNone(account["email"])
        self.assertIsNone(account["email_verified_at"])
        self.assertIsNone(self.store.find_account_by_email("legacy@example.com"))
        self.activate(invite, "long enough pass 21")
        # 旧 login_name 登录逻辑不变
        self.assertTrue(self.store.authenticate_password("legacy@example.com", "long enough pass 21"))
        with self.assertRaises(AuthError) as cm:
            self.store.get_account_email_status("missing-account")
        self.assertEqual(cm.exception.code, "account_not_found")

    def test_set_email_normalizes_and_conflicts_case_insensitively(self):
        alice, _ = self.create_account("alice")
        bob, _ = self.create_account("bob")
        updated = self.store.set_account_email(alice["id"], "  Alice@Example.COM ")
        self.assertEqual(updated["email"], "alice@example.com")
        self.assertIsNone(updated["email_verified_at"])
        verified = self.store.set_account_email(alice["id"], "alice@example.com", verified=True)
        self.assertIsNotNone(verified["email_verified_at"])
        status = self.store.get_account_email_status(alice["id"])
        self.assertTrue(status["verified"])
        self.assertEqual(self.store.find_account_by_email("ALICE@EXAMPLE.COM")["id"], alice["id"])
        with self.assertRaises(AuthError) as cm:
            self.store.set_account_email(bob["id"], "ALICE@example.com")
        self.assertEqual(cm.exception.code, "email_conflict")
        self.assertEqual(cm.exception.status, 409)
        for bad in ("", "not-an-email"):
            if bad == "":
                cleared = self.store.set_account_email(alice["id"], "")
                self.assertIsNone(cleared["email"])
                self.assertIsNone(cleared["email_verified_at"])
            else:
                with self.assertRaises(AuthError) as cm2:
                    self.store.set_account_email(alice["id"], bad)
                self.assertEqual(cm2.exception.code, "invalid_email")

    def test_account_public_includes_email_fields_and_old_keys_stay(self):
        account, _ = self.create_account("public")
        self.store.set_account_email(account["id"], "public@example.com", verified=True)
        fetched = self.store.get_account(account["id"])
        for key in (
            "id", "kind", "login_name", "display_name", "status", "must_change_password",
            "created_by", "created_at", "last_login_at", "disabled_at",
        ):
            self.assertIn(key, fetched)
        self.assertEqual(fetched["email"], "public@example.com")
        self.assertIsNotNone(fetched["email_verified_at"])
        listed = [a for a in self.store.list_accounts() if a["id"] == account["id"]]
        self.assertEqual(listed[0]["email"], "public@example.com")

    def test_account_public_context_exposes_email_fields(self):
        from server.auth import context as auth_context

        account, invite = self.create_account("ctxmail")
        self.activate(invite)
        self.store.set_account_email(account["id"], "Ctx@Example.com", verified=True)
        session = self.store.create_session(account["id"])
        ctx = self.store.resolve_session(session["token"])
        with mock.patch("server.main._role_of", return_value="platform_admin"):
            public = auth_context._account_public(ctx)
        for key in (
            "id", "login_name", "display_name", "kind", "role", "binding", "must_change_password",
        ):
            self.assertIn(key, public)
        self.assertEqual(public["id"], account["id"])
        self.assertEqual(public["login_name"], "ctxmail")
        self.assertEqual(public["email"], "ctx@example.com")
        self.assertIsNotNone(public["email_verified_at"])

        plain, plain_invite = self.create_account("ctxplain")
        self.activate(plain_invite)
        plain_session = self.store.create_session(plain["id"])
        plain_ctx = self.store.resolve_session(plain_session["token"])
        with mock.patch("server.main._role_of", return_value="platform_admin"):
            plain_public = auth_context._account_public(plain_ctx)
        self.assertIsNone(plain_public["email"])
        self.assertIsNone(plain_public["email_verified_at"])

    def test_reissued_account_invite_revokes_old_row_but_keeps_history(self):
        account, old = self.create_account("reissue")
        _, new = self.store.issue_invite(account["id"])
        self.assertEqual(self.store.get_invite_info(old["token"])["reason"], "invalid")
        self.assertTrue(self.store.get_invite_info(new["token"])["valid"])
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT id, target_type, consumed_at, revoked_at FROM admin_invitations WHERE account_id=? ORDER BY created_at",
                (account["id"],),
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["target_type"] == "account" for row in rows))
        old_row = next(row for row in rows if row["id"] == old["id"])
        self.assertIsNotNone(old_row["revoked_at"])
        self.assertIsNone(old_row["consumed_at"])


class SchemaAndAuditTests(AuthTestCase):
    def test_schema_version_and_missing_table_fail_closed(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA user_version=99")
        conn.commit()
        conn.close()
        with self.assertRaises(SchemaError):
            AuthStore(self.db_path).initialize()

    def test_missing_column_fail_closed(self):
        bad = str(Path(self.tmp.name) / "bad.db")
        conn = sqlite3.connect(bad)
        conn.execute("CREATE TABLE admin_accounts(id TEXT PRIMARY KEY)")
        conn.execute("PRAGMA user_version=1")
        conn.commit()
        conn.close()
        with self.assertRaises(SchemaError):
            AuthStore(bad).initialize()

    def test_audit_has_no_secrets_and_records_events(self):
        account, invite = self.create_account("nina")
        self.activate(invite, "long enough pass 18")
        self.store.record_auth_event("login_success", target_account_id=account["id"], login_name="nina",
                                     source_ip="10.1.1.1", user_agent="ua", method="password", result="success")
        self.store.record_auth_event("login_failed", login_name="nina", source_ip="10.1.1.1", method="password",
                                     result="failed", detail={"reason": "invalid_credentials"})
        events = self.store.list_auth_events()
        self.assertEqual(len(events), 2)
        blob = str(events)
        self.assertNotIn("long enough pass 18", blob)
        self.assertNotIn(invite["token"], blob)
        self.assertNotIn("$argon2id$", blob)
        filtered = self.store.list_auth_events(event="login_failed")
        self.assertEqual(len(filtered), 1)
        by_account = self.store.list_auth_events(account_id=account["id"])
        self.assertEqual(len(by_account), 2)


if __name__ == "__main__":
    unittest.main()
