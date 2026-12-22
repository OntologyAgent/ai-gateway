"""WP03：SSO 首次登录决策、邀请/默认开通、绑定与审计测试（无网络）。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from server.auth.store import AuthError, AuthStore
from server.onboarding import mail
from server.onboarding.identities import ProviderIdentity
from server.onboarding.sso import (
    complete_sso_bind,
    complete_sso_login,
    start_sso_flow,
    unbind_sso_identity,
)
from server.onboarding.sso_providers import DingTalkAdapter
from server.onboarding.store import OnboardingStore

KEYS_SCHEMA = """
CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT, enabled INTEGER NOT NULL, name TEXT);
CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT, login_name TEXT, display_name TEXT, name TEXT, enabled INTEGER NOT NULL, status TEXT, created_at TEXT, updated_at TEXT);
CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id));
CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT);
CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY (team_id, user_id));
CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT);
"""


def make_keys_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(KEYS_SCHEMA)
        conn.executescript("""
            INSERT INTO organizations VALUES ('org-a','t1','internal',1,'组织 A');
            INSERT INTO teams VALUES ('tm-a','t1','org-a','团队 A',NULL,NULL,1,NULL);
            INSERT INTO projects VALUES ('p-a','t1','tm-a',NULL,'项目 A',NULL,1,NULL);
        """)
        conn.commit()
    finally:
        conn.close()


def make_registry_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript("CREATE TABLE endpoints (id TEXT PRIMARY KEY, model_name TEXT NOT NULL); INSERT INTO endpoints VALUES ('ep-1','m-one');")
        conn.commit()
    finally:
        conn.close()


class FakeClock:
    def __init__(self, start=1_800_000_000.0):
        self.t = float(start)

    def __call__(self):
        return self.t


class RecordingChangeFlow:
    def __init__(self, *, ok=True):
        self.ok = ok
        self.calls = []

    async def apply_onboarding_identity_ops(self, ops, **kwargs):
        self.calls.append((ops, kwargs))
        if not self.ok:
            return {"ok": False, "error": "identity_write_failed", "retryable": True}
        return {
            "ok": True, "status": "applied", "error": None, "retryable": False,
            "change_id": "chg-sso", "ops_count": len(ops),
        }


class SsoFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin_db = str(root / "admin.db")
        self.keys_db = str(root / "keys.db")
        self.registry_db = str(root / "registry.db")
        self.clock = FakeClock()
        AuthStore(self.admin_db, now_fn=self.clock).initialize()
        self.store = OnboardingStore(self.admin_db, now_fn=self.clock)
        make_keys_db(Path(self.keys_db))
        make_registry_db(Path(self.registry_db))
        self.main = SimpleNamespace(ADMIN_DB=self.admin_db, KEYS_DB=self.keys_db, REGISTRY_DB=self.registry_db)
        mail.clear_payloads()
        self.policy = self.store.save_onboarding_policy({
            "self_registration_enabled": True,
            "allowed_email_domains": ["example.com"],
            "default_account_kind": "internal",
            "default_role": "internal_member",
            "default_organization_id": "org-a",
            "default_org_role": "org_member",
            "default_team_id": "tm-a",
            "default_team_role": "user",
            "default_project_id": "p-a",
            "default_models": ["m-one"],
        }, actor="test")

    def tearDown(self):
        mail.clear_payloads()
        self.tmp.cleanup()

    def identity(self, subject="sub-1", email="alice@example.com", verified=True, provider="dingtalk"):
        return ProviderIdentity(
            provider=provider, subject=subject, email=email,
            email_verified=verified, display_name="Alice",
        )

    def active_account(self, login="existing", email=None, password="StrongPassw0rd!2026"):
        account, invite = self.store.create_account(login, "internal", "Existing", created_by="bootstrap")
        if password == "StrongPassw0rd!2026":
            self.store.accept_invite(invite["token"], password)
        if email:
            self.store.set_account_email(account["id"], email, verified=True)
        return self.store.get_account(account["id"])

    def rows(self, sql, params=()):
        conn = sqlite3.connect(self.admin_db)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def events(self, event):
        return self.store.list_auth_events(limit=200, event=event)

    def test_start_sso_flow_creates_transaction_and_url(self):
        adapter = DingTalkAdapter(client_id="cid", client_secret="sec")
        result = start_sso_flow(
            self.store, adapter, redirect_uri="https://admin.example.com/api/auth/sso/dingtalk/callback",
        )
        self.assertIn("login.dingtalk.com", result["authorization_url"])
        tx = self.rows("SELECT * FROM admin_sso_transactions")[0]
        self.assertEqual(tx["provider"], "dingtalk")
        self.assertEqual(tx["kind"], "login")
        self.assertEqual(tx["nonce"] and len(tx["nonce"]) > 10, True)
        self.assertNotIn("state", result)

    def test_bound_identity_login_uses_account_and_creates_session(self):
        account = self.active_account(email="alice@example.com")
        self.store.create_account_identity(
            "dingtalk", "sub-1", account["id"], email_at_provider="alice@example.com",
            verified_at="2026-12-22T00:00:00Z",
        )
        result = asyncio.run(complete_sso_login(self.store, self.main, self.identity()))
        self.assertEqual(result["path"], "bound")
        self.assertEqual(result["account"]["id"], account["id"])
        self.assertTrue(result["session"]["token"])
        self.assertEqual(self.store.get_account_identity("dingtalk", "sub-1")["last_login_at"], "2027-01-15T08:00:00Z")
        events = self.events("sso_login_success")
        self.assertEqual(events[0]["detail"]["path"], "bound")

    def test_invite_path_creates_passwordless_account_binds_and_accepts(self):
        invite = self.store.create_invitation(
            "organization", "invitee@example.com", hashlib.sha256(b"x").hexdigest(),
            organization_id="org-a", role="org_member", initial_team_ids=["tm-a"],
        )
        flow = RecordingChangeFlow()
        result = asyncio.run(complete_sso_login(
            self.store, self.main, self.identity(subject="sub-inv", email="invitee@example.com"),
            change_flow_module=flow,
        ))
        self.assertEqual(result["path"], "invite")
        self.assertTrue(result["provisioning"] == "applied")
        account = result["account"]
        self.assertIsNotNone(self.store.get_account_email_status(account["id"])["email_verified_at"])
        self.assertEqual(self.store.get_account_identity("dingtalk", "sub-inv")["account_id"], account["id"])
        consumed = self.store.get_invitation(invite["id"])["consumed_at"]
        self.assertIsNotNone(consumed)
        self.assertTrue(flow.calls)
        ops = flow.calls[0][0]
        self.assertIn("org.member.upsert", [op["op"] for op in ops])
        self.assertTrue(self.events("identity_bind"))
        self.assertEqual(self.events("sso_login_success")[0]["detail"]["path"], "invite")

    def test_whitelist_path_provisions_internal_member_without_password(self):
        flow = RecordingChangeFlow()
        result = asyncio.run(complete_sso_login(
            self.store, self.main, self.identity(subject="sub-new", email="new@example.com"),
            change_flow_module=flow,
        ))
        self.assertEqual(result["path"], "provision")
        account = result["account"]
        self.assertEqual(account["kind"], "internal")
        self.assertEqual(account["login_name"], "new@example.com")
        self.assertTrue(self.store.get_account_email_status(account["id"])["verified"])
        role = self.rows("SELECT role FROM admin_account_roles WHERE account_id=?", (account["id"],))[0]["role"]
        self.assertEqual(role, "internal_member")
        self.assertTrue(result["session"]["token"])
        self.assertTrue(self.events("identity_bind"))
        jobs = self.rows("SELECT status, source_kind FROM admin_onboarding_jobs")
        self.assertEqual(jobs[0]["status"], "applied")
        self.assertEqual(jobs[0]["source_kind"], "registration")

    def test_invite_without_verified_email_denied(self):
        self.store.create_invitation(
            "organization", "invitee@example.com", hashlib.sha256(b"y").hexdigest(),
            organization_id="org-a", role="org_member",
        )
        with self.assertRaises(AuthError) as ctx:
            asyncio.run(complete_sso_login(
                self.store, self.main, self.identity(email="invitee@example.com", verified=False),
            ))
        self.assertEqual(ctx.exception.code, "sso_login_denied")
        self.assertEqual(self.events("sso_login_denied")[0]["detail"]["reason"], "email_not_verified")

    def test_domain_not_allowed_denied_without_creating_account(self):
        with self.assertRaises(AuthError) as ctx:
            asyncio.run(complete_sso_login(
                self.store, self.main, self.identity(email="user@other.com"),
            ))
        self.assertEqual(ctx.exception.code, "sso_login_denied")
        self.assertEqual(self.events("sso_login_denied")[0]["detail"]["reason"], "domain_not_allowed")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM admin_accounts")[0][0], 0)

    def test_existing_local_account_not_auto_merged(self):
        self.active_account(login="local", email="alice@example.com")
        with self.assertRaises(AuthError) as ctx:
            asyncio.run(complete_sso_login(self.store, self.main, self.identity()))
        self.assertEqual(ctx.exception.code, "sso_account_exists_bind_required")

    def test_disabled_bound_account_rejected(self):
        account = self.active_account(email="alice@example.com")
        self.store.create_account_identity("dingtalk", "sub-1", account["id"])
        conn = sqlite3.connect(self.admin_db)
        conn.execute("UPDATE admin_accounts SET status='disabled' WHERE id=?", (account["id"],))
        conn.commit()
        conn.close()
        with self.assertRaises(AuthError) as ctx:
            asyncio.run(complete_sso_login(self.store, self.main, self.identity()))
        self.assertEqual(ctx.exception.code, "sso_account_disabled")

    def test_bind_and_unbind_keep_last_login_method(self):
        account = self.active_account(email="alice@example.com")
        binding = complete_sso_bind(self.store, self.identity(), account["id"])
        self.assertEqual(binding["provider"], "dingtalk")
        # password remains, so unbind allowed
        result = unbind_sso_identity(self.store, account["id"], "dingtalk")
        self.assertTrue(result["unbound"])
        self.assertEqual(len(self.events("identity_unbind")) >= 1, True)

    def test_passwordless_account_with_single_identity_cannot_unbind(self):
        result = asyncio.run(complete_sso_login(
            self.store, self.main, self.identity(subject="sub-new", email="new@example.com"),
            change_flow_module=RecordingChangeFlow(),
        ))
        account_id = result["account"]["id"]
        with self.assertRaises(AuthError) as ctx:
            unbind_sso_identity(self.store, account_id, "dingtalk")
        self.assertEqual(ctx.exception.code, "last_login_method")
        self.assertEqual(len(self.store.list_account_identities(account_id)), 1)

    def test_passwordless_session_creation_allowed_with_identity(self):
        result = asyncio.run(complete_sso_login(
            self.store, self.main, self.identity(subject="sub-new", email="new@example.com"),
            change_flow_module=RecordingChangeFlow(),
        ))
        # session already created inside login; verify it resolves
        resolved = self.store.resolve_session(result["session"]["token"])
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved["account_id"], result["account"]["id"])


if __name__ == "__main__":
    unittest.main()
