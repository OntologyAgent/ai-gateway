"""WP01：管理库 v12、账号邮箱与 OnboardingStore 仓储测试（标准库 unittest）。"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from server.auth.store import (
    AuthError,
    AuthStore,
    SCHEMA_VERSION,
    SchemaError,
    utc_iso,
)
from server.onboarding.store import (
    OnboardingStore,
    derive_invitation_status,
    derive_registration_request_status,
)

ONBOARDING_TABLES = (
    "admin_registration_requests",
    "admin_mail_settings",
    "admin_mail_templates",
    "admin_mail_template_versions",
    "admin_mail_deliveries",
    "admin_onboarding_policy",
    "admin_onboarding_jobs",
    "admin_account_identities",
    "admin_sso_transactions",
    "admin_sso_email_requests",
)

OLD_INVITATIONS_SQL = """
CREATE TABLE admin_invitations (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES admin_accounts(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    expires_at INTEGER NOT NULL,
    consumed_at INTEGER,
    created_by TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX idx_admin_invitations_account ON admin_invitations(account_id);
"""


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class FakeClock:
    def __init__(self, start=1_800_000_000.0):
        self.t = float(start)

    def __call__(self):
        return self.t

    def now(self):
        return int(self.t)

    def advance(self, seconds):
        self.t += seconds


class OnboardingTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "admin.db")
        self.clock = FakeClock()
        self.auth_store = AuthStore(self.db_path, now_fn=self.clock)
        self.auth_store.initialize()
        self.store = OnboardingStore(self.db_path, now_fn=self.clock)

    def tearDown(self):
        self.tmp.cleanup()

    def create_account(self, login="alice", kind="internal"):
        account, invite = self.auth_store.create_account(login, kind, "Alice", created_by="bootstrap")
        return account, invite

    def activate(self, invite, password="long enough pass 1"):
        return self.auth_store.accept_invite(invite["token"], password)

    def raw_conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def default_templates(self):
        return {
            "account_invite": {
                "subject": "账号邀请",
                "html_body": "<p>Hello {{invitation_link}}</p>",
                "text_body": "Hello {{invitation_link}}",
            },
            "organization_invite": {
                "subject": "组织邀请",
                "html_body": "<p>Org {{invitation_link}}</p>",
                "text_body": "Org {{invitation_link}}",
            },
            "team_invite": {
                "subject": "团队邀请",
                "html_body": "<p>Team {{invitation_link}}</p>",
                "text_body": "Team {{invitation_link}}",
            },
        }

    def downgrade_schema_to_v10(self, *, version=10, duplicate_invitation_hash=False):
        """把已初始化的 v12 库降级成 v10 形状，用于验证迁移路径。"""
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("PRAGMA foreign_keys=OFF")
            for table in ONBOARDING_TABLES:
                conn.execute(f"DROP TABLE IF EXISTS {table}")
            conn.execute("DROP INDEX IF EXISTS idx_admin_accounts_email")
            conn.execute("DROP INDEX IF EXISTS idx_admin_invitations_account")
            conn.execute("DROP TABLE admin_invitations")
            cols = {row[1] for row in conn.execute("PRAGMA table_info(admin_accounts)")}
            if "email" in cols:
                conn.execute("ALTER TABLE admin_accounts DROP COLUMN email")
            if "email_verified_at" in cols:
                conn.execute("ALTER TABLE admin_accounts DROP COLUMN email_verified_at")
            if duplicate_invitation_hash:
                conn.executescript(
                    "CREATE TABLE admin_invitations ("
                    "id TEXT PRIMARY KEY, account_id TEXT NOT NULL, token_hash TEXT NOT NULL,"
                    "expires_at INTEGER NOT NULL, consumed_at INTEGER, created_by TEXT,"
                    "created_at TEXT NOT NULL);"
                )
            else:
                conn.executescript(OLD_INVITATIONS_SQL)
            conn.execute(f"PRAGMA user_version={version}")
            conn.commit()
        finally:
            conn.close()


# ── T001：schema v12 迁移 ──────────────────────────────────────


class SchemaV11Tests(OnboardingTestCase):
    def test_fresh_admin_db_is_v11_with_onboarding_tables(self):
        self.assertEqual(SCHEMA_VERSION, 15)
        conn = self.raw_conn()
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 15)
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in ONBOARDING_TABLES:
                self.assertIn(table, tables)
            account_cols = {row[1] for row in conn.execute("PRAGMA table_info(admin_accounts)")}
            self.assertIn("email", account_cols)
            self.assertIn("email_verified_at", account_cols)
            invite_cols = {row[1] for row in conn.execute("PRAGMA table_info(admin_invitations)")}
            for col in (
                "target_type", "email", "account_id", "organization_id", "team_id", "role",
                "initial_team_ids_json", "token_hash", "expires_at", "consumed_at",
                "revoked_at", "created_at", "updated_at",
            ):
                self.assertIn(col, invite_cols)
            indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            for name in (
                "idx_admin_accounts_email",
                "idx_admin_invitations_account",
                "idx_admin_invitations_org",
                "idx_admin_invitations_team",
                "idx_admin_invitations_email",
            ):
                self.assertIn(name, indexes)
        finally:
            conn.close()

    def test_v10_to_v11_migration_preserves_old_invitations_and_is_idempotent(self):
        self.downgrade_schema_to_v10(version=10)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO admin_accounts(id, kind, login_name, display_name, password_hash, status,"
                " must_change_password, created_by, created_at)"
                " VALUES('acct-old','internal','old-admin','旧管理员',NULL,'invited',0,'bootstrap','2026-01-01T00:00:00Z')"
            )
            conn.execute(
                "INSERT INTO admin_invitations(id, account_id, token_hash, expires_at, consumed_at, created_by, created_at)"
                " VALUES('inv-old-1','acct-old',?,1800000100,NULL,'admin','2026-01-01T00:00:00Z')",
                (token_hash("old-token-1"),),
            )
            conn.execute(
                "INSERT INTO admin_invitations(id, account_id, token_hash, expires_at, consumed_at, created_by, created_at)"
                " VALUES('inv-old-2','acct-old',?,1800000000,1800000010,'admin','2026-01-01T00:00:00Z')",
                (token_hash("old-token-2"),),
            )
            conn.commit()
        finally:
            conn.close()

        AuthStore(self.db_path).initialize()
        AuthStore(self.db_path).initialize()  # 幂等重跑

        conn = self.raw_conn()
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 15)
            rows = {
                row["id"]: dict(row)
                for row in conn.execute("SELECT * FROM admin_invitations ORDER BY id").fetchall()
            }
            self.assertEqual(set(rows), {"inv-old-1", "inv-old-2"})
            first = rows["inv-old-1"]
            self.assertEqual(first["target_type"], "account")
            self.assertIsNone(first["email"])
            self.assertEqual(first["account_id"], "acct-old")
            self.assertEqual(first["initial_team_ids_json"], "[]")
            self.assertEqual(first["token_hash"], token_hash("old-token-1"))
            self.assertEqual(first["expires_at"], 1800000100)
            self.assertIsNone(first["consumed_at"])
            self.assertEqual(first["created_by"], "admin")
            self.assertEqual(first["created_at"], "2026-01-01T00:00:00Z")
            self.assertEqual(first["updated_at"], "2026-01-01T00:00:00Z")
            second = rows["inv-old-2"]
            self.assertEqual(second["consumed_at"], 1800000010)
            # 不回填 login_name 为 email
            account = conn.execute("SELECT email, email_verified_at FROM admin_accounts WHERE id='acct-old'").fetchone()
            self.assertIsNone(account["email"])
            self.assertIsNone(account["email_verified_at"])
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in ONBOARDING_TABLES:
                self.assertIn(table, tables)
        finally:
            conn.close()

        info = self.auth_store.get_invite_info("old-token-1")
        self.assertTrue(info["valid"])
        self.assertEqual(info["account_id"], "acct-old")
        self.assertEqual(self.auth_store.get_invite_info("old-token-2")["reason"], "used")

    def test_v9_database_migrates_to_v11(self):
        self.downgrade_schema_to_v10(version=9)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO admin_accounts(id, kind, login_name, display_name, status, must_change_password, created_at)"
                " VALUES('acct-v9','external','v9@example.com','V9','invited',0,'2026-01-01T00:00:00Z')"
            )
            conn.execute(
                "INSERT INTO admin_invitations(id, account_id, token_hash, expires_at, created_by, created_at)"
                " VALUES('inv-v9','acct-v9',?,1800000100,'admin','2026-01-01T00:00:00Z')",
                (token_hash("v9-token"),),
            )
            conn.commit()
        finally:
            conn.close()
        AuthStore(self.db_path).initialize()
        conn = self.raw_conn()
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 15)
            row = conn.execute("SELECT target_type, updated_at FROM admin_invitations WHERE id='inv-v9'").fetchone()
            self.assertEqual(row["target_type"], "account")
            self.assertEqual(row["updated_at"], "2026-01-01T00:00:00Z")
        finally:
            conn.close()

    def test_migration_rejects_duplicate_old_token_hash_and_rolls_back(self):
        self.downgrade_schema_to_v10(version=10, duplicate_invitation_hash=True)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO admin_accounts(id, kind, login_name, display_name, status, must_change_password, created_at)"
                " VALUES('acct-dup','internal','dup','Dup','invited',0,'2026-01-01T00:00:00Z')"
            )
            for invite_id in ("dup-1", "dup-2"):
                conn.execute(
                    "INSERT INTO admin_invitations(id, account_id, token_hash, expires_at, created_at)"
                    " VALUES(?,?,?,1800000100,'2026-01-01T00:00:00Z')",
                    (invite_id, "acct-dup", token_hash("same-token")),
                )
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(SchemaError):
            AuthStore(self.db_path).initialize()
        conn = self.raw_conn()
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 10)
            cols = {row[1] for row in conn.execute("PRAGMA table_info(admin_accounts)")}
            self.assertNotIn("email", cols)
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertNotIn("admin_mail_settings", tables)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM admin_invitations").fetchone()[0], 2)
        finally:
            conn.close()

    def test_future_schema_version_still_rejected(self):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("PRAGMA user_version=16")
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(SchemaError):
            AuthStore(self.db_path).initialize()


# ── T002：账号邮箱 ──────────────────────────────────────────────


class AccountEmailTests(OnboardingTestCase):
    def test_old_account_email_defaults_null_and_not_backfilled(self):
        account, invite = self.create_account("user@example.com", "external")
        self.assertIsNone(account["email"])
        self.assertIsNone(account["email_verified_at"])
        listed = self.auth_store.list_accounts()
        self.assertIsNone(listed[0]["email"])
        self.assertIsNone(self.auth_store.find_account_by_email("user@example.com"))
        self.activate(invite)
        self.assertIsNotNone(self.auth_store.authenticate_password("user@example.com", "long enough pass 1"))

    def test_set_email_normalizes_and_tracks_verification(self):
        account, _ = self.create_account("alice")
        updated = self.auth_store.set_account_email(account["id"], "  Alice@Example.COM ")
        self.assertEqual(updated["email"], "alice@example.com")
        self.assertIsNone(updated["email_verified_at"])
        self.assertFalse(self.auth_store.get_account_email_status(account["id"])["verified"])
        self.assertEqual(self.auth_store.find_account_by_email("ALICE@example.com")["id"], account["id"])

        verified = self.auth_store.set_account_email(account["id"], "alice@example.com", verified=True)
        self.assertEqual(verified["email_verified_at"], utc_iso(self.clock.now()))
        status = self.auth_store.get_account_email_status(account["id"])
        self.assertTrue(status["verified"])
        self.assertEqual(status["email"], "alice@example.com")

        self.clock.advance(10)
        refreshed = self.auth_store.set_account_email(account["id"], "alice@example.com", verified=True)
        self.assertEqual(refreshed["email_verified_at"], utc_iso(self.clock.now()))
        # 同一个邮箱默认不自动清除已验证状态
        same = self.auth_store.set_account_email(account["id"], "alice@example.com")
        self.assertEqual(same["email_verified_at"], refreshed["email_verified_at"])
        # 改换邮箱重置验证状态
        changed = self.auth_store.set_account_email(account["id"], "alice2@example.com")
        self.assertIsNone(changed["email_verified_at"])
        self.assertEqual(changed["email"], "alice2@example.com")

    def test_email_conflict_case_insensitive(self):
        first, _ = self.create_account("first")
        second, _ = self.create_account("second")
        self.auth_store.set_account_email(first["id"], "dup@example.com")
        with self.assertRaises(AuthError) as ctx:
            self.auth_store.set_account_email(second["id"], "DUP@Example.com")
        self.assertEqual(ctx.exception.code, "email_conflict")
        self.assertEqual(ctx.exception.status, 409)

    def test_concurrent_email_conflict_only_one_wins(self):
        accounts = [self.create_account(f"user{i}")[0]["id"] for i in range(4)]
        barrier = threading.Barrier(len(accounts))
        results = []

        def worker(account_id):
            barrier.wait()
            try:
                self.auth_store.set_account_email(account_id, "race@example.com")
                results.append("ok")
            except AuthError as exc:
                results.append(exc.code)

        threads = [threading.Thread(target=worker, args=(aid,)) for aid in accounts]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count("ok"), 1, results)
        self.assertEqual(results.count("email_conflict"), len(accounts) - 1, results)

    def test_clear_and_invalid_email(self):
        account, _ = self.create_account("alice")
        self.auth_store.set_account_email(account["id"], "alice@example.com", verified=True)
        cleared = self.auth_store.set_account_email(account["id"], "")
        self.assertIsNone(cleared["email"])
        self.assertIsNone(cleared["email_verified_at"])
        self.auth_store.set_account_email(account["id"], "alice@example.com")
        cleared_none = self.auth_store.set_account_email(account["id"], None)
        self.assertIsNone(cleared_none["email"])
        for bad in ("not-an-email", "a@b@c.com", "a b@example.com", "a@", "@example.com",
                    "a@example", "." + "a" * 250 + "@example.com", 123):
            with self.assertRaises(AuthError) as ctx:
                self.auth_store.set_account_email(account["id"], bad)
            self.assertEqual(ctx.exception.code, "invalid_email", bad)

    def test_public_account_fields_stable_and_auth_map(self):
        account, _ = self.create_account("alice")
        expected = {
            "id", "kind", "login_name", "display_name", "status", "must_change_password",
            "created_by", "created_at", "last_login_at", "disabled_at", "email", "email_verified_at",
        }
        self.assertTrue(expected.issubset(set(account)))
        self.assertEqual(account["email"], None)
        with self.assertRaises(AuthError) as ctx:
            self.auth_store.get_account_email_status("missing-account")
        self.assertEqual(ctx.exception.code, "account_not_found")


# ── T003：邮件配置、模板与投递 ──────────────────────────────────


class MailSettingsStoreTests(OnboardingTestCase):
    def test_default_settings_when_missing(self):
        cfg = self.store.get_mail_settings()
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["host"], "")
        self.assertEqual(cfg["port"], 0)
        self.assertEqual(cfg["security"], "starttls")
        self.assertFalse(cfg["password_configured"])
        self.assertNotIn("password_ciphertext", cfg)
        internal = self.store.get_mail_settings_internal()
        self.assertIsNone(internal["password_ciphertext"])
        self.assertEqual(internal["security"], "starttls")

    def test_save_and_redacted_read_separate_ciphertext(self):
        cfg = self.store.save_mail_settings({
            "enabled": True,
            "host": "smtp.example.com",
            "port": 587,
            "security": "starttls",
            "username": "mailer",
            "password_ciphertext": "gAAAA-ciphertext",
            "from_address": "no-reply@example.com",
            "from_name": "AI Gateway",
            "reply_to": "support@example.com",
            "public_base_url": "https://admin.example.com",
            "site_name": "AI Gateway",
            "support_email": "support@example.com",
        }, actor="admin-1")
        self.assertTrue(cfg["enabled"])
        self.assertEqual(cfg["host"], "smtp.example.com")
        self.assertEqual(cfg["port"], 587)
        self.assertTrue(cfg["password_configured"])
        self.assertEqual(cfg["password_set_at"], utc_iso(self.clock.now()))
        self.assertEqual(cfg["updated_by"], "admin-1")
        self.assertEqual(cfg["updated_at"], utc_iso(self.clock.now()))
        self.assertNotIn("password_ciphertext", cfg)
        self.assertNotIn("gAAAA-ciphertext", str(cfg))
        internal = self.store.get_mail_settings_internal()
        self.assertEqual(internal["password_ciphertext"], "gAAAA-ciphertext")
        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM admin_mail_settings").fetchone()[0], 1)
        finally:
            conn.close()

    def test_preserve_clear_ciphertext_and_reject_plaintext(self):
        self.store.save_mail_settings({
            "host": "smtp.example.com", "port": 465, "security": "ssl",
            "password_ciphertext": "cipher-1", "public_base_url": "https://admin.example.com",
        })
        set_at = self.store.get_mail_settings()["password_set_at"]
        self.clock.advance(5)
        kept = self.store.save_mail_settings({"site_name": "Renamed"})
        self.assertTrue(kept["password_configured"])
        self.assertEqual(kept["password_set_at"], set_at)
        self.assertEqual(kept["host"], "smtp.example.com")
        self.assertEqual(kept["site_name"], "Renamed")
        self.assertEqual(self.store.get_mail_settings_internal()["password_ciphertext"], "cipher-1")

        cleared = self.store.save_mail_settings({}, clear_password=True)
        self.assertFalse(cleared["password_configured"])
        self.assertIsNone(cleared["password_set_at"])
        self.assertIsNone(self.store.get_mail_settings_internal()["password_ciphertext"])

        with self.assertRaises(AuthError) as ctx:
            self.store.save_mail_settings({"password": "super-secret-plain"})
        self.assertEqual(ctx.exception.code, "mail_secret_plaintext_rejected")
        self.assertNotIn(b"super-secret-plain", Path(self.db_path).read_bytes())
        with self.assertRaises(AuthError) as ctx:
            self.store.save_mail_settings({"security": "plain"})
        self.assertEqual(ctx.exception.code, "invalid_mail_settings")
        with self.assertRaises(AuthError):
            self.store.save_mail_settings({"port": 70000})

    def test_internal_read_is_stable_subclass_integration(self):
        self.assertIsInstance(self.store, AuthStore)
        self.store.save_mail_settings({"password_ciphertext": "c"})
        self.assertEqual(self.store.get_mail_settings_internal()["password_ciphertext"], "c")


class MailTemplateStoreTests(OnboardingTestCase):
    def test_ensure_defaults_seeds_version_one_idempotently(self):
        defaults = self.default_templates()
        templates = self.store.ensure_default_templates(defaults, actor="system")
        self.assertEqual({t["template_key"] for t in templates},
                         {"account_invite", "organization_invite", "team_invite"})
        for tpl in templates:
            self.assertEqual(tpl["version"], 1)
            self.assertEqual(tpl["updated_by"], "system")
        versions = self.store.get_mail_template_versions("account_invite")
        self.assertEqual(len(versions), 1)
        self.assertEqual(versions[0]["version"], 1)
        self.assertEqual(versions[0]["created_by"], "system")

        self.clock.advance(1)
        again = self.store.ensure_default_templates(defaults, actor="system")
        self.assertTrue(all(t["version"] == 1 for t in again))
        self.assertEqual(len(self.store.get_mail_template_versions("account_invite")), 1)

    def test_save_template_increments_version_and_keeps_history(self):
        self.store.ensure_default_templates(self.default_templates(), actor="system")
        saved = self.store.save_mail_template(
            "account_invite", "新主题", "<p>新正文 {{invitation_link}}</p>", "新文本 {{invitation_link}}",
            actor="admin-1",
        )
        self.assertEqual(saved["version"], 2)
        self.assertEqual(saved["subject"], "新主题")
        self.assertEqual(saved["updated_by"], "admin-1")
        current = self.store.get_mail_template("account_invite")
        self.assertEqual(current["version"], 2)
        versions = self.store.get_mail_template_versions("account_invite")
        self.assertEqual([v["version"] for v in versions], [2, 1])
        self.assertEqual(versions[1]["subject"], "账号邀请")
        self.assertEqual(versions[0]["subject"], "新主题")

        self.clock.advance(10)
        reset = self.store.reset_mail_template(
            "account_invite", self.default_templates()["account_invite"], actor="admin-2",
        )
        self.assertEqual(reset["version"], 3)
        self.assertEqual(reset["subject"], "账号邀请")
        self.assertEqual([v["version"] for v in self.store.get_mail_template_versions("account_invite")], [3, 2, 1])

    def test_unknown_template_key_rejected(self):
        self.assertIsNone(self.store.get_mail_template("account_invite"))
        with self.assertRaises(AuthError) as ctx:
            self.store.save_mail_template("unknown_key", "s", "h", "t")
        self.assertEqual(ctx.exception.code, "invalid_template_key")
        with self.assertRaises(AuthError) as ctx:
            self.store.ensure_default_templates({"unknown_key": {"subject": "s", "html_body": "h", "text_body": "t"}})
        self.assertEqual(ctx.exception.code, "invalid_template_key")
        with self.assertRaises(AuthError) as ctx:
            self.store.get_mail_template("unknown_key")
        self.assertEqual(ctx.exception.code, "invalid_template_key")

    def test_concurrent_template_saves_serialize_versions(self):
        self.store.ensure_default_templates(self.default_templates(), actor="system")
        barrier = threading.Barrier(4)
        versions = []
        errors = []

        def worker(i):
            barrier.wait()
            try:
                result = self.store.save_mail_template(
                    "team_invite", f"主题 {i}", f"<p>{i}</p>", f"text {i}", actor=f"admin-{i}",
                )
                versions.append(result["version"])
            except Exception as exc:  # pragma: no cover - 失败时给出原因
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(sorted(versions), [2, 3, 4, 5])
        history = self.store.get_mail_template_versions("team_invite")
        self.assertEqual([v["version"] for v in history], [5, 4, 3, 2, 1])


class MailDeliveryStoreTests(OnboardingTestCase):
    def test_enqueue_and_validation(self):
        delivery = self.store.enqueue_mail_delivery(
            "account_invite", "  Bob@Example.COM ", template_key="account_invite",
            template_version=2, related_kind="invitation", related_id="inv-1",
        )
        self.assertTrue(delivery["id"].startswith("mail_"))
        self.assertEqual(delivery["status"], "pending")
        self.assertEqual(delivery["attempts"], 0)
        self.assertEqual(delivery["recipient_email"], "bob@example.com")
        self.assertEqual(delivery["next_attempt_at"], self.clock.now())
        self.assertEqual(delivery["template_version"], 2)
        self.assertEqual(delivery["related_id"], "inv-1")
        self.assertIsNone(delivery["last_error"])

        with self.assertRaises(AuthError) as ctx:
            self.store.enqueue_mail_delivery("unknown_type", "bob@example.com")
        self.assertEqual(ctx.exception.code, "invalid_mail_type")
        with self.assertRaises(AuthError) as ctx:
            self.store.enqueue_mail_delivery("account_invite", "bad-email")
        self.assertEqual(ctx.exception.code, "invalid_email")
        with self.assertRaises(AuthError) as ctx:
            self.store.enqueue_mail_delivery("account_invite", "bob@example.com", template_key="bad")
        self.assertEqual(ctx.exception.code, "invalid_template_key")

    def test_claim_lease_expiry_and_retry_schedule(self):
        delivery = self.store.enqueue_mail_delivery("registration_verify", "bob@example.com")
        claimed = self.store.claim_mail_delivery(delivery["id"], lease_seconds=120)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["status"], "sending")
        self.assertEqual(claimed["attempts"], 1)
        self.assertEqual(claimed["lease_until"], self.clock.now() + 120)
        self.assertIsNone(self.store.claim_mail_delivery(delivery["id"], lease_seconds=120))
        self.clock.advance(120)
        reclaimed = self.store.claim_mail_delivery(delivery["id"], lease_seconds=60)
        self.assertIsNotNone(reclaimed)
        self.assertEqual(reclaimed["attempts"], 2)

        self.store.schedule_mail_delivery_retry(delivery["id"], "smtp_timeout", self.clock.now() + 30)
        pending = self.store.get_mail_delivery(delivery["id"])
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(pending["last_error"], "smtp_timeout")
        self.assertIsNone(pending["lease_until"])
        self.assertIsNone(self.store.claim_mail_delivery(delivery["id"], lease_seconds=60))
        self.clock.advance(30)
        self.assertIsNotNone(self.store.claim_mail_delivery(delivery["id"], lease_seconds=60))

    def test_claim_next_only_claims_due_records(self):
        first = self.store.enqueue_mail_delivery(
            "test", "a@example.com", next_attempt_at=self.clock.now() + 100,
        )
        second = self.store.enqueue_mail_delivery("test", "b@example.com")
        claimed = self.store.claim_next_mail_delivery(lease_seconds=60)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], second["id"])
        self.assertTrue(self.store.mark_mail_delivery_sent(claimed["id"]))
        self.assertIsNone(self.store.claim_next_mail_delivery(lease_seconds=60))
        self.clock.advance(100)
        due = self.store.claim_next_mail_delivery(lease_seconds=60)
        self.assertEqual(due["id"], first["id"])

    def test_concurrent_claim_same_delivery_only_one_wins(self):
        delivery = self.store.enqueue_mail_delivery("test", "bob@example.com")
        barrier = threading.Barrier(4)
        results = []

        def worker():
            barrier.wait()
            results.append(self.store.claim_mail_delivery(delivery["id"], lease_seconds=60))

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(1 for r in results if r is not None), 1)
        self.assertEqual(self.store.get_mail_delivery(delivery["id"])["attempts"], 1)

    def test_mark_sent_failed_and_requeue(self):
        sent_delivery = self.store.enqueue_mail_delivery("test", "a@example.com")
        self.store.claim_mail_delivery(sent_delivery["id"], lease_seconds=60)
        self.assertTrue(self.store.mark_mail_delivery_sent(sent_delivery["id"]))
        sent = self.store.get_mail_delivery(sent_delivery["id"])
        self.assertEqual(sent["status"], "sent")
        self.assertEqual(sent["sent_at"], utc_iso(self.clock.now()))
        self.assertIsNone(sent["lease_until"])
        self.assertIsNone(sent["last_error"])
        self.assertFalse(self.store.mark_mail_delivery_sent(sent_delivery["id"]))

        failed_delivery = self.store.enqueue_mail_delivery("test", "b@example.com")
        self.store.claim_mail_delivery(failed_delivery["id"], lease_seconds=60)
        self.assertTrue(self.store.mark_mail_delivery_failed(failed_delivery["id"], "smtp_auth_failed"))
        failed = self.store.get_mail_delivery(failed_delivery["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["last_error"], "smtp_auth_failed")
        self.assertIsNone(failed["lease_until"])
        self.assertFalse(self.store.mark_mail_delivery_failed(failed_delivery["id"], "x"))
        with self.assertRaises(AuthError) as ctx:
            self.store.mark_mail_delivery_failed(failed_delivery["id"], "")
        self.assertEqual(ctx.exception.code, "invalid_error_code")

        self.clock.advance(5)
        # 模拟已重试到上限的记录（attempts=5），手动重试必须清零才能再获得完整重试次数
        with self.store._tx() as conn:
            conn.execute("UPDATE admin_mail_deliveries SET attempts=5 WHERE id=?", (failed_delivery["id"],))
        self.assertTrue(self.store.requeue_failed_mail_delivery(failed_delivery["id"]))
        requeued = self.store.get_mail_delivery(failed_delivery["id"])
        self.assertEqual(requeued["status"], "pending")
        self.assertIsNone(requeued["last_error"])
        self.assertEqual(requeued["attempts"], 0)
        self.assertEqual(requeued["next_attempt_at"], self.clock.now())
        self.assertFalse(self.store.requeue_failed_mail_delivery(failed_delivery["id"]))

    def test_list_deliveries_filters(self):
        self.store.enqueue_mail_delivery("test", "a@example.com", related_kind="invitation", related_id="inv-1")
        second = self.store.enqueue_mail_delivery("alert", "b@example.com", related_kind="alert", related_id="al-1")
        self.store.claim_mail_delivery(second["id"])
        self.store.mark_mail_delivery_sent(second["id"])
        by_status = self.store.list_mail_deliveries(status="sent")
        self.assertEqual([d["id"] for d in by_status], [second["id"]])
        by_related = self.store.list_mail_deliveries(related_kind="invitation", related_id="inv-1")
        self.assertEqual(len(by_related), 1)
        self.assertEqual(len(self.store.list_mail_deliveries(mail_type="test")), 1)
        self.assertEqual(len(self.store.list_mail_deliveries(limit=1)), 1)
        with self.assertRaises(AuthError) as ctx:
            self.store.list_mail_deliveries(status="weird")
        self.assertEqual(ctx.exception.code, "invalid_delivery_status")


# ── T004：入驻策略与注册请求 ────────────────────────────────────


class OnboardingPolicyTests(OnboardingTestCase):
    def test_default_policy_is_closed(self):
        policy = self.store.get_onboarding_policy()
        self.assertFalse(policy["self_registration_enabled"])
        self.assertEqual(policy["allowed_email_domains"], [])
        self.assertEqual(policy["default_account_kind"], "internal")
        self.assertEqual(policy["default_role"], "internal_member")
        self.assertEqual(policy["default_organization_id"], "")
        self.assertEqual(policy["default_org_role"], "org_member")
        self.assertEqual(policy["default_team_id"], "")
        self.assertEqual(policy["default_team_role"], "user")
        self.assertIsNone(policy["default_project_id"])
        self.assertEqual(policy["default_models"], [])
        self.assertIsNone(policy["updated_at"])

    def test_save_policy_roundtrip_and_upsert_singleton(self):
        saved = self.store.save_onboarding_policy({
            "self_registration_enabled": True,
            "allowed_email_domains": ["company.com", "corp.example"],
            "default_account_kind": "internal",
            "default_role": "internal_member",
            "default_organization_id": "org-1",
            "default_org_role": "org_member",
            "default_team_id": "team-1",
            "default_team_role": "user",
            "default_project_id": "proj-1",
            "default_models": ["gpt-4o", "claude-sonnet"],
        }, actor="admin-1")
        self.assertTrue(saved["self_registration_enabled"])
        self.assertEqual(saved["allowed_email_domains"], ["company.com", "corp.example"])
        self.assertEqual(saved["default_models"], ["gpt-4o", "claude-sonnet"])
        self.assertEqual(saved["default_project_id"], "proj-1")
        self.assertEqual(saved["updated_by"], "admin-1")
        self.assertEqual(saved["updated_at"], utc_iso(self.clock.now()))

        conn = self.raw_conn()
        try:
            row = conn.execute("SELECT allowed_email_domains_json, default_models_json FROM admin_onboarding_policy").fetchone()
            self.assertEqual(json.loads(row["allowed_email_domains_json"]), ["company.com", "corp.example"])
            self.assertEqual(json.loads(row["default_models_json"]), ["gpt-4o", "claude-sonnet"])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM admin_onboarding_policy").fetchone()[0], 1)
        finally:
            conn.close()

        self.clock.advance(7)
        updated = self.store.save_onboarding_policy({"self_registration_enabled": False}, actor="admin-2")
        self.assertFalse(updated["self_registration_enabled"])
        self.assertEqual(updated["allowed_email_domains"], ["company.com", "corp.example"])
        self.assertEqual(updated["updated_by"], "admin-2")
        self.assertEqual(updated["updated_at"], utc_iso(self.clock.now()))

    def test_policy_validation_fail_closed(self):
        with self.assertRaises(AuthError) as ctx:
            self.store.save_onboarding_policy({"allowed_email_domains": "company.com"})
        self.assertEqual(ctx.exception.code, "invalid_onboarding_policy")
        with self.assertRaises(AuthError) as ctx:
            self.store.save_onboarding_policy({"default_account_kind": "external"})
        self.assertEqual(ctx.exception.code, "invalid_onboarding_policy")
        with self.assertRaises(AuthError) as ctx:
            self.store.save_onboarding_policy({"self_registration_enabled": "maybe"})
        self.assertEqual(ctx.exception.code, "invalid_onboarding_policy")
        empty_project = self.store.save_onboarding_policy({"default_project_id": ""})
        self.assertIsNone(empty_project["default_project_id"])


class RegistrationRequestStoreTests(OnboardingTestCase):
    def test_create_and_query_request_only_stores_hash(self):
        raw_token = "registration-plain-token-value"
        request = self.store.create_registration_request(
            "  Alice@Example.COM ", token_hash(raw_token), source_ip="203.0.113.5",
        )
        self.assertTrue(request["id"].startswith("reg_"))
        self.assertEqual(request["email"], "alice@example.com")
        self.assertEqual(request["token_hash"], token_hash(raw_token))
        self.assertEqual(request["expires_at"], self.clock.now() + 1800)
        self.assertEqual(request["source_ip"], "203.0.113.5")
        self.assertIsNone(request["consumed_at"])
        self.assertIsNone(request["revoked_at"])
        self.assertEqual(self.store.get_registration_request_status(token_hash(raw_token)), "pending")
        fetched = self.store.get_registration_request_by_token_hash(token_hash(raw_token))
        self.assertEqual(fetched["id"], request["id"])
        raw = Path(self.db_path).read_bytes()
        self.assertNotIn(raw_token.encode(), raw)
        self.assertIn(token_hash(raw_token).encode(), raw)

    def test_env_ttl_and_invalid_hash(self):
        with mock.patch.dict(os.environ, {"REGISTRATION_TTL_SECONDS": "900"}):
            request = self.store.create_registration_request("a@example.com", token_hash("t1"))
        self.assertEqual(request["expires_at"], self.clock.now() + 900)
        request2 = self.store.create_registration_request("b@example.com", token_hash("t2"), ttl_seconds=60)
        self.assertEqual(request2["expires_at"], self.clock.now() + 60)
        with self.assertRaises(AuthError) as ctx:
            self.store.create_registration_request("c@example.com", "plain-token-not-a-hash")
        self.assertEqual(ctx.exception.code, "invalid_token_hash")
        with self.assertRaises(AuthError) as ctx:
            self.store.create_registration_request("bad-email", token_hash("t3"))
        self.assertEqual(ctx.exception.code, "invalid_email")

    def test_new_request_revokes_old_pending_same_email(self):
        first = self.store.create_registration_request("alice@example.com", token_hash("first"))
        self.clock.advance(10)
        second = self.store.create_registration_request("ALICE@example.com", token_hash("second"))
        old = self.store.get_registration_request_by_token_hash(token_hash("first"))
        self.assertEqual(old["revoked_at"], self.clock.now())
        self.assertEqual(old["updated_at"], utc_iso(self.clock.now()))
        self.assertEqual(self.store.get_registration_request_status(token_hash("first")), "revoked")
        self.assertEqual(self.store.get_registration_request_status(token_hash("second")), "pending")
        self.assertIsNone(self.store.consume_registration_request(token_hash("first")))
        # 其他邮箱不受影响
        other = self.store.create_registration_request("bob@example.com", token_hash("bob"))
        self.assertEqual(self.store.get_registration_request_status(token_hash("second")), "pending")
        self.assertEqual(self.store.get_registration_request_status(token_hash("bob")), "pending")
        self.assertIsNotNone(other)
        self.assertNotEqual(second["id"], first["id"])

    def test_consume_atomic_expiry_boundary_and_revoke(self):
        expired = self.store.create_registration_request("exp@example.com", token_hash("exp"), ttl_seconds=60)
        self.clock.advance(60)
        self.assertEqual(self.store.get_registration_request_status(token_hash("exp")), "expired")
        self.assertIsNone(self.store.consume_registration_request(token_hash("exp")))
        self.assertEqual(
            derive_registration_request_status({**expired, "consumed_at": None, "revoked_at": None}, self.clock.now()),
            "expired",
        )
        # 撤销
        revoked = self.store.create_registration_request("rev@example.com", token_hash("rev"))
        self.assertTrue(self.store.revoke_registration_request(revoked["id"]))
        self.assertFalse(self.store.revoke_registration_request(revoked["id"]))
        self.assertEqual(self.store.get_registration_request_status(token_hash("rev")), "revoked")
        self.assertIsNone(self.store.consume_registration_request(token_hash("rev")))
        # 消费一次
        active = self.store.create_registration_request("ok@example.com", token_hash("ok"))
        consumed = self.store.consume_registration_request(token_hash("ok"))
        self.assertEqual(consumed["id"], active["id"])
        self.assertEqual(consumed["consumed_at"], self.clock.now())
        self.assertIsNone(self.store.consume_registration_request(token_hash("ok")))
        self.assertEqual(self.store.get_registration_request_status(token_hash("ok")), "consumed")
        self.clock.advance(3600)
        self.assertEqual(self.store.get_registration_request_status(token_hash("ok")), "consumed")

    def test_concurrent_consume_only_one_wins(self):
        self.store.create_registration_request("race@example.com", token_hash("race"))
        barrier = threading.Barrier(4)
        results = []

        def worker():
            barrier.wait()
            results.append(self.store.consume_registration_request(token_hash("race")))

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(1 for r in results if r is not None), 1)


# ── T005：统一邀请仓储 ──────────────────────────────────────────


class InvitationStoreTests(OnboardingTestCase):
    def create_account_invitation(self, account_id, email="bob@example.com", token="tok"):
        return self.store.create_invitation(
            "account", email, token_hash(token), account_id=account_id, created_by="admin-1",
        )

    def test_create_invitation_targets_and_join_fields(self):
        account, _ = self.create_account("bob")
        account_invite = self.create_account_invitation(account["id"], "Bob@Example.COM", "acc-token")
        self.assertEqual(account_invite["target_type"], "account")
        self.assertEqual(account_invite["email"], "bob@example.com")
        self.assertEqual(account_invite["account_id"], account["id"])
        self.assertEqual(account_invite["initial_team_ids"], [])
        self.assertEqual(account_invite["expires_at"], self.clock.now() + 7 * 24 * 3600)
        self.assertEqual(account_invite["status"], "pending")
        self.assertEqual(account_invite["account_login_name"], "bob")
        self.assertEqual(account_invite["account_display_name"], "Alice")
        self.assertEqual(account_invite["job_status"], None)
        self.assertNotIn("acc-token", Path(self.db_path).read_bytes().decode("utf-8", "ignore"))
        self.assertEqual(self.store.get_invitation_by_token_hash(token_hash("acc-token"))["id"], account_invite["id"])
        self.assertEqual(self.store.get_invitation(account_invite["id"])["id"], account_invite["id"])

        org_invite = self.store.create_invitation(
            "organization", "Partner@Example.com", token_hash("org-token"),
            organization_id="org-1", role="org_member", initial_team_ids=["team-1", "team-2"],
            created_by="admin-1",
        )
        self.assertEqual(org_invite["target_type"], "organization")
        self.assertIsNone(org_invite["account_id"])
        self.assertEqual(org_invite["organization_id"], "org-1")
        self.assertEqual(org_invite["role"], "org_member")
        self.assertEqual(org_invite["initial_team_ids"], ["team-1", "team-2"])
        self.assertIsNone(org_invite["account_login_name"])

        team_invite = self.store.create_invitation(
            "team", "member@example.com", token_hash("team-token"),
            team_id="team-9", role="user", created_by="admin-1",
        )
        self.assertEqual(team_invite["target_type"], "team")
        self.assertEqual(team_invite["team_id"], "team-9")
        self.assertEqual(team_invite["role"], "user")

    def test_team_invitation_persists_supplied_organization_id(self):
        invite = self.store.create_invitation(
            "team", "member@example.com", token_hash("team-org-token"),
            team_id="team-9", organization_id="org-1", role="user", created_by="admin-1",
        )
        self.assertEqual(invite["organization_id"], "org-1")
        self.assertEqual(invite["team_id"], "team-9")
        self.assertEqual(self.store.get_invitation(invite["id"])["organization_id"], "org-1")
        self.assertEqual(
            self.store.get_invitation_by_token_hash(token_hash("team-org-token"))["organization_id"],
            "org-1",
        )
        self.assertEqual(
            [i["id"] for i in self.store.list_invitations(organization_id="org-1")],
            [invite["id"]],
        )
        standalone = self.store.create_invitation(
            "team", "solo@example.com", token_hash("team-solo-token"), team_id="team-10",
        )
        self.assertIsNone(standalone["organization_id"])

    def test_create_invitation_validation(self):
        with self.assertRaises(AuthError) as ctx:
            self.store.create_invitation("unknown", "a@example.com", token_hash("x"))
        self.assertEqual(ctx.exception.code, "invalid_invitation_target")
        with self.assertRaises(AuthError) as ctx:
            self.store.create_invitation("organization", "a@example.com", token_hash("x"))
        self.assertEqual(ctx.exception.code, "invalid_invitation_target")
        with self.assertRaises(AuthError) as ctx:
            self.store.create_invitation("team", "a@example.com", token_hash("x"))
        self.assertEqual(ctx.exception.code, "invalid_invitation_target")
        with self.assertRaises(AuthError) as ctx:
            self.store.create_invitation("organization", "bad-email", token_hash("x"), organization_id="org-1")
        self.assertEqual(ctx.exception.code, "invalid_email")
        with self.assertRaises(AuthError) as ctx:
            self.store.create_invitation("account", "a@example.com", token_hash("x"), account_id="missing")
        self.assertEqual(ctx.exception.code, "account_not_found")
        with self.assertRaises(AuthError) as ctx:
            self.store.create_invitation(
                "organization", "a@example.com", token_hash("x"), organization_id="org-1",
                initial_team_ids="team-1",
            )
        self.assertEqual(ctx.exception.code, "invalid_invitation")

    def test_reissue_revokes_old_within_same_scope_only(self):
        account, _ = self.create_account("carl")
        first = self.create_account_invitation(account["id"], "carl@example.com", "acc-1")
        self.clock.advance(10)
        second = self.create_account_invitation(account["id"], "carl@example.com", "acc-2")
        old = self.store.get_invitation(first["id"])
        self.assertEqual(old["revoked_at"], self.clock.now())
        self.assertEqual(old["updated_at"], utc_iso(self.clock.now()))
        self.assertEqual(old["status"], "revoked")
        self.assertIsNone(self.store.consume_invitation_by_token_hash(token_hash("acc-1")))
        self.assertEqual(self.store.get_invitation(second["id"])["status"], "pending")

        org_a = self.store.create_invitation("organization", "p@example.com", token_hash("org-a"), organization_id="org-1")
        self.clock.advance(10)
        org_b = self.store.create_invitation("organization", "p@example.com", token_hash("org-b"), organization_id="org-2")
        self.assertEqual(self.store.get_invitation(org_a["id"])["status"], "pending")
        self.clock.advance(10)
        org_a2 = self.store.create_invitation("organization", "P@Example.com", token_hash("org-a2"), organization_id="org-1")
        self.assertEqual(self.store.get_invitation(org_a["id"])["status"], "revoked")
        self.assertEqual(self.store.get_invitation(org_b["id"])["status"], "pending")
        self.assertEqual(self.store.get_invitation(org_a2["id"])["status"], "pending")
        self.store.create_invitation("organization", "other@example.com", token_hash("org-other"), organization_id="org-1")
        self.assertEqual(self.store.get_invitation(org_a2["id"])["status"], "pending")

        team_1 = self.store.create_invitation("team", "t@example.com", token_hash("team-1"), team_id="team-1")
        team_2 = self.store.create_invitation("team", "t@example.com", token_hash("team-2"), team_id="team-2")
        self.assertEqual(self.store.get_invitation(team_1["id"])["status"], "pending")
        self.store.create_invitation("team", "t@example.com", token_hash("team-3"), team_id="team-1")
        self.assertEqual(self.store.get_invitation(team_1["id"])["status"], "revoked")
        self.assertEqual(self.store.get_invitation(team_2["id"])["status"], "pending")

    def test_token_hash_conflict_rolls_back_prior_revocation(self):
        existing = self.store.create_invitation(
            "organization", "a@example.com", token_hash("shared"), organization_id="org-1",
        )
        target = self.store.create_invitation(
            "organization", "b@example.com", token_hash("b-token"), organization_id="org-2",
        )
        with self.assertRaises(AuthError) as ctx:
            self.store.create_invitation(
                "organization", "b@example.com", token_hash("shared"), organization_id="org-2",
            )
        self.assertEqual(ctx.exception.code, "invite_conflict")
        self.assertEqual(self.store.get_invitation(target["id"])["status"], "pending")
        self.assertIsNone(self.store.get_invitation(target["id"])["revoked_at"])
        self.assertEqual(self.store.get_invitation(existing["id"])["status"], "pending")

    def test_consume_atomic_expiry_and_revoke(self):
        active = self.store.create_invitation(
            "organization", "bob@example.com", token_hash("active"), organization_id="org-1", ttl_seconds=60,
        )
        self.clock.advance(60)
        self.assertEqual(self.store.get_invitation_status(active["id"]), "expired")
        self.assertIsNone(self.store.consume_invitation_by_token_hash(token_hash("active")))

        revoked = self.store.create_invitation(
            "organization", "rev@example.com", token_hash("revoked"), organization_id="org-1",
        )
        self.assertTrue(self.store.revoke_invitation(revoked["id"]))
        self.assertFalse(self.store.revoke_invitation(revoked["id"]))
        self.assertEqual(self.store.get_invitation(revoked["id"])["status"], "revoked")
        self.assertIsNone(self.store.consume_invitation_by_token_hash(token_hash("revoked")))

        consumable = self.store.create_invitation(
            "organization", "ok@example.com", token_hash("ok"), organization_id="org-1",
        )
        consumed = self.store.consume_invitation_by_token_hash(token_hash("ok"))
        self.assertEqual(consumed["id"], consumable["id"])
        self.assertEqual(consumed["consumed_at"], self.clock.now())
        self.assertEqual(consumed["status"], "applying")
        self.assertIsNone(self.store.consume_invitation_by_token_hash(token_hash("ok")))
        self.assertFalse(self.store.revoke_invitation(consumable["id"]))

    def test_concurrent_consume_only_one_wins(self):
        invite = self.store.create_invitation(
            "organization", "race@example.com", token_hash("race"), organization_id="org-1",
        )
        barrier = threading.Barrier(4)
        results = []

        def worker():
            barrier.wait()
            results.append(self.store.consume_invitation_by_token_hash(token_hash("race")))

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(1 for r in results if r is not None), 1)
        self.assertEqual(self.store.get_invitation(invite["id"])["status"], "applying")

    def test_status_derivation_with_jobs_and_listing(self):
        org_invite = self.store.create_invitation(
            "organization", "p@example.com", token_hash("status"), organization_id="org-1",
        )
        job, created = self.store.get_or_create_onboarding_job("invitation", org_invite["id"], {"ops": []})
        self.assertTrue(created)
        self.assertEqual(self.store.get_invitation_status(org_invite["id"]), "pending")
        self.store.consume_invitation_by_token_hash(token_hash("status"))
        self.assertEqual(self.store.get_invitation_status(org_invite["id"]), "applying")
        self.store.claim_onboarding_job(job["id"])
        self.assertEqual(self.store.get_invitation_status(org_invite["id"]), "applying")
        self.store.mark_onboarding_job_failed(job["id"], "identity_db_unavailable")
        self.assertEqual(self.store.get_invitation_status(org_invite["id"]), "failed")
        self.assertTrue(self.store.reset_failed_onboarding_job(job["id"]))
        self.assertEqual(self.store.get_invitation_status(org_invite["id"]), "applying")
        self.store.claim_onboarding_job(job["id"])
        self.assertTrue(self.store.mark_onboarding_job_applied(job["id"]))
        self.assertEqual(self.store.get_invitation_status(org_invite["id"]), "accepted")
        self.assertEqual(derive_invitation_status(
            {"consumed_at": None, "revoked_at": None, "expires_at": self.clock.now() + 1},
            job_status=None, now=self.clock.now(),
        ), "pending")

        account, _ = self.auth_store.create_account(
            "listing", "internal", "Listing", created_by="bootstrap", invite=False,
        )
        account_invite = self.create_account_invitation(account["id"], "listing@example.com", "listing")
        team_invite = self.store.create_invitation(
            "team", "p@example.com", token_hash("list-team"), team_id="team-7",
        )
        self.assertEqual(len(self.store.list_invitations(target_type="organization")), 1)
        self.assertEqual(len(self.store.list_invitations(target_type="team")), 1)
        self.assertEqual([i["id"] for i in self.store.list_invitations(account_id=account["id"])], [account_invite["id"]])
        self.assertEqual([i["id"] for i in self.store.list_invitations(organization_id="org-1")], [org_invite["id"]])
        self.assertEqual([i["id"] for i in self.store.list_invitations(team_id="team-7")], [team_invite["id"]])
        self.assertEqual(len(self.store.list_invitations(email="P@example.com")), 2)
        self.assertEqual([i["id"] for i in self.store.list_invitations(status="accepted")], [org_invite["id"]])
        self.assertEqual(len(self.store.list_invitations(limit=2)), 2)
        with self.assertRaises(AuthError) as ctx:
            self.store.list_invitations(status="unknown")
        self.assertEqual(ctx.exception.code, "invalid_invitation_status")

    def test_update_invitation_account_id(self):
        account, _ = self.create_account("binder")
        invite = self.store.create_invitation(
            "organization", "binder@example.com", token_hash("binder"), organization_id="org-1",
        )
        self.assertTrue(self.store.update_invitation_account_id(invite["id"], account["id"]))
        updated = self.store.get_invitation(invite["id"])
        self.assertEqual(updated["account_id"], account["id"])
        self.assertEqual(updated["account_login_name"], "binder")
        with self.assertRaises(AuthError) as ctx:
            self.store.update_invitation_account_id(invite["id"], "missing")
        self.assertEqual(ctx.exception.code, "account_not_found")
        self.assertTrue(self.store.update_invitation_account_id(invite["id"], None))
        self.assertIsNone(self.store.get_invitation(invite["id"])["account_id"])
        self.assertFalse(self.store.update_invitation_account_id("missing-invite", account["id"]))

    def test_old_account_invite_path_compatible_with_new_table(self):
        account, _ = self.create_account("legacy", "external")
        invite_info = self.create_account_invitation(account["id"], "legacy@example.com", "legacy-token")
        info = self.auth_store.get_invite_info("legacy-token")
        self.assertTrue(info["valid"])
        self.assertEqual(info["login_name"], "legacy")
        activated = self.auth_store.accept_invite("legacy-token", "long enough pass 1")
        self.assertEqual(activated["status"], "active")
        self.assertEqual(self.store.get_invitation(invite_info["id"])["status"], "accepted")
        # 活跃账号仍保持旧语义拒绝重发
        with self.assertRaises(AuthError) as ctx:
            self.auth_store.issue_invite(account["id"], created_by="admin")
        self.assertEqual(ctx.exception.code, "account_active")

        # 旧入口重发生成新令牌并撤销旧行
        pending_account, _ = self.create_account("reissue", "external")
        old_invite = self.create_account_invitation(pending_account["id"], "reissue@example.com", "old-token")
        _, issued = self.auth_store.issue_invite(pending_account["id"], created_by="admin")
        self.assertEqual(self.auth_store.get_invite_info("old-token")["reason"], "invalid")
        self.assertEqual(self.store.get_invitation(old_invite["id"])["status"], "revoked")
        self.assertTrue(self.auth_store.get_invite_info(issued["token"])["valid"])


# ── T006：幂等任务与外部身份绑定 ────────────────────────────────


class OnboardingJobStoreTests(OnboardingTestCase):
    def test_get_or_create_is_idempotent(self):
        payload = {"account_id": "u-1", "org_id": "org-1", "models": ["m1"]}
        job, created = self.store.get_or_create_onboarding_job("registration", "reg-1", payload)
        self.assertTrue(created)
        self.assertTrue(job["id"].startswith("job_"))
        self.assertEqual(job["idempotency_key"], "registration:reg-1")
        self.assertEqual(job["status"], "pending")
        self.assertEqual(job["attempts"], 0)
        self.assertEqual(job["payload"], payload)
        self.assertEqual(job["available_at"], self.clock.now())

        same, created_again = self.store.get_or_create_onboarding_job(
            "registration", "reg-1", {"different": True},
        )
        self.assertFalse(created_again)
        self.assertEqual(same["id"], job["id"])
        self.assertEqual(same["payload"], payload)
        self.assertIsNotNone(self.store.get_onboarding_job_by_idempotency_key("registration:reg-1"))
        self.assertEqual(self.store.get_onboarding_job_by_source("registration", "reg-1")["id"], job["id"])

    def test_concurrent_get_or_create_only_one_creates(self):
        barrier = threading.Barrier(4)
        results = []

        def worker():
            barrier.wait()
            results.append(self.store.get_or_create_onboarding_job("invitation", "inv-race", {"i": 1})[1])

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count(True), 1)
        conn = self.raw_conn()
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM admin_onboarding_jobs WHERE source_id='inv-race'").fetchone()[0],
                1,
            )
        finally:
            conn.close()

    def test_job_validation_and_payload_fail_closed(self):
        with self.assertRaises(AuthError) as ctx:
            self.store.get_or_create_onboarding_job("unknown", "x", {})
        self.assertEqual(ctx.exception.code, "invalid_onboarding_job")
        with self.assertRaises(AuthError) as ctx:
            self.store.get_or_create_onboarding_job("registration", "", {})
        self.assertEqual(ctx.exception.code, "invalid_onboarding_job")
        with self.assertRaises(AuthError) as ctx:
            self.store.get_or_create_onboarding_job("registration", "x", {"bad": object()})
        self.assertEqual(ctx.exception.code, "invalid_job_payload")
        with self.assertRaises(AuthError) as ctx:
            self.store.get_or_create_onboarding_job("registration", "y", "{not-json")
        self.assertEqual(ctx.exception.code, "invalid_job_payload")
        with self.assertRaises(AuthError) as ctx:
            self.store.get_or_create_onboarding_job("registration", "z", "123")
        self.assertEqual(ctx.exception.code, "invalid_job_payload")

        job, _ = self.store.get_or_create_onboarding_job("registration", "corrupt", {"ok": True})
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("UPDATE admin_onboarding_jobs SET payload_json='{broken' WHERE id=?", (job["id"],))
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(AuthError) as ctx:
            self.store.get_onboarding_job(job["id"])
        self.assertEqual(ctx.exception.code, "onboarding_job_payload_invalid")
        with self.assertRaises(AuthError):
            self.store.list_onboarding_jobs()
        with self.assertRaises(AuthError):
            self.store.claim_onboarding_job(job["id"])
        conn = self.raw_conn()
        try:
            self.assertEqual(
                conn.execute("SELECT status FROM admin_onboarding_jobs WHERE id=?", (job["id"],)).fetchone()[0],
                "pending",
            )
        finally:
            conn.close()

    def test_claim_state_transitions_and_lease(self):
        job, _ = self.store.get_or_create_onboarding_job("registration", "flow", {"ok": True})
        claimed = self.store.claim_onboarding_job(job["id"], lease_seconds=120)
        self.assertEqual(claimed["status"], "running")
        self.assertEqual(claimed["attempts"], 1)
        self.assertEqual(claimed["lease_until"], self.clock.now() + 120)
        self.assertIsNone(self.store.claim_onboarding_job(job["id"], lease_seconds=120))
        self.clock.advance(120)
        reclaimed = self.store.claim_onboarding_job(job["id"], lease_seconds=60)
        self.assertEqual(reclaimed["attempts"], 2)
        self.assertTrue(self.store.mark_onboarding_job_applied(job["id"]))
        self.assertIsNone(self.store.claim_onboarding_job(job["id"]))

        future, _ = self.store.get_or_create_onboarding_job(
            "registration", "future", {}, available_at=self.clock.now() + 100,
        )
        self.assertIsNone(self.store.claim_onboarding_job(future["id"]))
        self.clock.advance(100)
        self.assertIsNotNone(self.store.claim_onboarding_job(future["id"]))

    def test_job_applied_failed_reset_and_conditions(self):
        job, _ = self.store.get_or_create_onboarding_job("invitation", "done", {"ok": True})
        self.assertFalse(self.store.mark_onboarding_job_applied(job["id"]))
        self.assertFalse(self.store.mark_onboarding_job_failed(job["id"], "boom"))
        self.store.claim_onboarding_job(job["id"])
        self.assertFalse(self.store.reset_failed_onboarding_job(job["id"]))
        self.clock.advance(5)
        self.assertTrue(self.store.mark_onboarding_job_failed(job["id"], "identity_db_unavailable"))
        failed = self.store.get_onboarding_job(job["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["last_error"], "identity_db_unavailable")
        self.assertIsNone(failed["lease_until"])
        self.assertFalse(self.store.mark_onboarding_job_applied(job["id"]))
        self.assertTrue(self.store.reset_failed_onboarding_job(job["id"]))
        pending = self.store.get_onboarding_job(job["id"])
        self.assertEqual(pending["status"], "pending")
        self.assertIsNone(pending["last_error"])
        self.assertEqual(pending["available_at"], self.clock.now())
        self.store.claim_onboarding_job(job["id"])
        self.assertTrue(self.store.mark_onboarding_job_applied(job["id"]))
        applied = self.store.get_onboarding_job(job["id"])
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(applied["applied_at"], utc_iso(self.clock.now()))
        self.assertIsNone(applied["lease_until"])
        self.assertIsNone(applied["last_error"])
        self.assertFalse(self.store.mark_onboarding_job_applied(job["id"]))

    def test_concurrent_claim_and_terminal_update(self):
        job, _ = self.store.get_or_create_onboarding_job("registration", "conc", {})
        barrier = threading.Barrier(4)
        claims = []

        def claim_worker():
            barrier.wait()
            claims.append(self.store.claim_onboarding_job(job["id"]))

        threads = [threading.Thread(target=claim_worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(1 for c in claims if c is not None), 1)

        barrier2 = threading.Barrier(2)
        outcomes = []

        def apply_worker():
            barrier2.wait()
            outcomes.append(("applied", self.store.mark_onboarding_job_applied(job["id"])))

        def fail_worker():
            barrier2.wait()
            outcomes.append(("failed", self.store.mark_onboarding_job_failed(job["id"], "x_error")))

        t1 = threading.Thread(target=apply_worker)
        t2 = threading.Thread(target=fail_worker)
        t1.start(); t2.start(); t1.join(); t2.join()
        self.assertEqual(sum(1 for _, ok in outcomes if ok), 1, outcomes)
        final = self.store.get_onboarding_job(job["id"])
        self.assertIn(final["status"], ("applied", "failed"))

    def test_list_jobs_and_error_code_validation(self):
        self.store.get_or_create_onboarding_job("registration", "r1", {})
        self.store.get_or_create_onboarding_job("invitation", "i1", {})
        self.assertEqual(len(self.store.list_onboarding_jobs(source_kind="registration")), 1)
        self.assertEqual(len(self.store.list_onboarding_jobs(source_id="i1")), 1)
        self.assertEqual(len(self.store.list_onboarding_jobs(status="pending")), 2)
        job, _ = self.store.get_or_create_onboarding_job("registration", "bad-code", {})
        self.store.claim_onboarding_job(job["id"])
        with self.assertRaises(AuthError) as ctx:
            self.store.mark_onboarding_job_failed(job["id"], "bad\ncode")
        self.assertEqual(ctx.exception.code, "invalid_error_code")


class AccountIdentityStoreTests(OnboardingTestCase):
    def setUp(self):
        super().setUp()
        self.account, _ = self.create_account("ident-user")

    def test_create_get_list_and_normalize(self):
        identity = self.store.create_account_identity(
            "dingtalk", "subject-1", self.account["id"],
            email_at_provider="User@Provider.COM", verified_at="2026-01-01T00:00:00Z",
        )
        self.assertEqual(identity["provider"], "dingtalk")
        self.assertEqual(identity["external_subject"], "subject-1")
        self.assertEqual(identity["account_id"], self.account["id"])
        self.assertEqual(identity["email_at_provider"], "user@provider.com")
        self.assertEqual(identity["verified_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(identity["created_at"], utc_iso(self.clock.now()))
        self.assertEqual(self.store.get_account_identity("dingtalk", "subject-1")["account_id"], self.account["id"])
        listed = self.store.list_account_identities(self.account["id"])
        self.assertEqual([i["external_subject"] for i in listed], ["subject-1"])

    def test_uniqueness_maps_to_stable_errors(self):
        self.store.create_account_identity("feishu", "subject-1", self.account["id"])
        with self.assertRaises(AuthError) as ctx:
            self.store.create_account_identity("feishu", "subject-1", self.account["id"])
        self.assertEqual(ctx.exception.code, "identity_conflict")
        self.assertEqual(ctx.exception.status, 409)
        with self.assertRaises(AuthError) as ctx:
            self.store.create_account_identity("feishu", "subject-2", self.account["id"])
        self.assertEqual(ctx.exception.code, "identity_provider_conflict")
        other, _ = self.create_account("ident-other")
        self.store.create_account_identity("feishu", "subject-3", other["id"])
        with self.assertRaises(AuthError) as ctx:
            self.store.create_account_identity("feishu", "subject-4", "missing-account")
        self.assertEqual(ctx.exception.code, "account_not_found")

    def test_delete_does_not_touch_account_and_cascade(self):
        self.store.create_account_identity("entra", "sub-a", self.account["id"])
        self.store.create_account_identity("dingtalk", "sub-b", self.account["id"])
        self.assertTrue(self.store.delete_account_identity("entra", "sub-a"))
        self.assertFalse(self.store.delete_account_identity("entra", "sub-a"))
        self.assertEqual(self.auth_store.get_account(self.account["id"])["id"], self.account["id"])
        self.assertEqual(len(self.store.list_account_identities(self.account["id"])), 1)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("DELETE FROM admin_accounts WHERE id=?", (self.account["id"],))
            conn.commit()
            remaining = conn.execute(
                "SELECT COUNT(*) FROM admin_account_identities WHERE account_id=?", (self.account["id"],),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(remaining, 0)

    def test_invalid_identity_inputs(self):
        with self.assertRaises(AuthError) as ctx:
            self.store.create_account_identity("", "subject", self.account["id"])
        self.assertEqual(ctx.exception.code, "invalid_identity")
        with self.assertRaises(AuthError) as ctx:
            self.store.create_account_identity("feishu", "", self.account["id"])
        self.assertEqual(ctx.exception.code, "invalid_identity")
        with self.assertRaises(AuthError) as ctx:
            self.store.create_account_identity("feishu", "subject", self.account["id"], email_at_provider="bad")
        self.assertEqual(ctx.exception.code, "invalid_email")


if __name__ == "__main__":
    unittest.main()
