"""WP03：SSO 首次登录决策、邀请/默认开通、绑定与审计测试（无网络）。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from server.auth.store import AuthError, AuthStore
from server.core.read_helpers import _optional_columns
from server.onboarding import mail, sso_email
from server.onboarding.identities import ProviderIdentity
from server.onboarding.oidc import subject_digest
from server.onboarding.sso import (
    _AUDIT_DETAIL_WHITELIST,
    _csrf_binding,
    _safe_audit_detail,
    complete_sso_bind,
    complete_sso_login,
    complete_sso_login_with_email,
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
CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0);
CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0);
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
        self.main = SimpleNamespace(
            ADMIN_DB=self.admin_db, KEYS_DB=self.keys_db, REGISTRY_DB=self.registry_db,
            _optional_columns=_optional_columns,
        )
        self.env_patch = mock.patch.dict(
            os.environ, {"ADMIN_MAIL_SECRET_KEY": "test-mail-secret-key-0123456789abcdef"},
            clear=False,
        )
        self.env_patch.start()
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
        self.env_patch.stop()
        mail.clear_payloads()
        self.tmp.cleanup()

    def configure_mail(self) -> None:
        self.store.save_mail_settings({
            "enabled": True,
            "host": "127.0.0.1",
            "port": 2525,
            "security": "none",
            "username": None,
            "from_address": "admin@example.com",
            "from_name": "AI Gateway",
            "reply_to": "support@example.com",
            "public_base_url": "https://admin.example.com",
            "site_name": "AI Gateway",
            "support_email": "support@example.com",
        }, actor="test")

    def sso_email_token(self, request_id: str) -> str:
        deliveries = self.rows(
            "SELECT id FROM admin_mail_deliveries WHERE related_kind='sso_email_request' "
            "AND related_id=? ORDER BY rowid DESC",
            (request_id,),
        )
        for delivery in deliveries:
            payload = mail.get_pending_payload(delivery["id"])
            if payload is None:
                continue
            match = re.search(r"/sso/email#token=([^\s\"'<]+)", payload.text_body)
            if match:
                import urllib.parse
                return urllib.parse.unquote(match.group(1))
        raise AssertionError("测试邮件中没有找到 SSO 邮箱验证令牌")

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

    def test_invite_without_verified_email_requires_email_and_verification(self):
        self.configure_mail()
        invite = self.store.create_invitation(
            "organization", "invitee@example.com", hashlib.sha256(b"y").hexdigest(),
            organization_id="org-a", role="org_member",
        )
        pending = asyncio.run(complete_sso_login(
            self.store, self.main, self.identity(email="invitee@example.com", verified=False),
        ))
        self.assertEqual(pending["path"], "email_verify")
        self.assertTrue(pending["email_required"])
        self.assertTrue(pending["ticket"])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM admin_accounts")[0][0], 0)
        row = self.rows("SELECT * FROM admin_sso_email_requests")[0]
        self.assertEqual(row["email"], None)
        self.assertNotIn(pending["ticket"], json.dumps(dict(row)))
        required = self.events("sso_email_required")
        self.assertEqual(required[0]["result"], "pending")
        self.assertEqual(required[0]["detail"]["reason"], "email_unverified")
        self.assertEqual(required[0]["detail"]["request_id"], row["id"])
        self.assertNotIn("invitee@example.com", json.dumps(required[0], ensure_ascii=False))

        sent = sso_email.request_verification(self.store, pending["ticket"], " Invitee@Example.com ")
        self.assertTrue(sent["ok"])
        self.assertNotIn("token", json.dumps(sent, ensure_ascii=False).lower())
        token = self.sso_email_token(row["id"])
        stored = self.rows("SELECT * FROM admin_sso_email_requests WHERE id=?", (row["id"],))[0]
        self.assertEqual(stored["email"], "invitee@example.com")
        self.assertEqual(stored["send_count"], 1)
        db_bytes = Path(self.admin_db).read_bytes()
        self.assertNotIn(token.encode(), db_bytes)
        self.assertNotIn(pending["ticket"].encode(), db_bytes)
        mail_event = self.events("sso_email_verification_sent")[0]
        self.assertEqual(mail_event["detail"]["request_id"], row["id"])
        self.assertNotIn("invitee@example.com", json.dumps(mail_event["detail"], ensure_ascii=False))

        consumed = sso_email.consume_verification(self.store, token)
        identity = ProviderIdentity(
            provider=consumed["provider"], subject=consumed["external_subject"],
            email=consumed["email"], email_verified=True, display_name=consumed["display_name"],
        )
        done = asyncio.run(complete_sso_login_with_email(
            self.store, self.main, identity, consumed["email"], email_source="user_verified",
        ))
        self.assertEqual(done["path"], "invite")
        self.assertEqual(done["account"]["email"], "invitee@example.com")
        self.assertIsNotNone(self.store.get_invitation(invite["id"])["consumed_at"])
        self.assertEqual(self.store.get_account_identity("dingtalk", "sub-1")["account_id"], done["account"]["id"])
        self.assertEqual(self.events("sso_login_success")[0]["detail"]["email_source"], "user_verified")

    def test_domain_not_allowed_denied_without_creating_account(self):
        with self.assertRaises(AuthError) as ctx:
            asyncio.run(complete_sso_login(
                self.store, self.main, self.identity(email="user@other.com"),
            ))
        self.assertEqual(ctx.exception.code, "sso_login_denied")
        self.assertEqual(self.events("sso_login_denied")[0]["detail"]["reason"], "domain_not_allowed")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM admin_accounts")[0][0], 0)

    def test_existing_local_account_auto_merged_by_provider_verified_email(self):
        account = self.active_account(login="local", email="alice@example.com")
        result = asyncio.run(complete_sso_login(
            self.store, self.main, self.identity(subject="sub-merge"),
        ))
        self.assertEqual(result["path"], "merge")
        self.assertEqual(result["account"]["id"], account["id"])
        binding = self.store.get_account_identity("dingtalk", "sub-merge")
        self.assertEqual(binding["account_id"], account["id"])
        self.assertEqual(binding["email_at_provider"], "alice@example.com")
        self.assertTrue(binding["verified_at"])
        self.assertTrue(result["session"]["token"])
        self.assertEqual(result["session"]["via"], "sso")
        self.assertEqual(self.store.resolve_session(result["session"]["token"])["account_id"], account["id"])
        self.assertIsNotNone(self.rows("SELECT password_hash FROM admin_accounts WHERE id=?", (account["id"],))[0]["password_hash"])
        bind_events = self.events("identity_bind")
        self.assertEqual(bind_events[0]["detail"]["merge_method"], "email")
        self.assertEqual(bind_events[0]["detail"]["email_source"], "provider")
        success = self.events("sso_login_success")[0]
        self.assertEqual(success["detail"]["path"], "merge")
        self.assertEqual(success["detail"]["merge_method"], "email")
        self.assertEqual(success["detail"]["email_source"], "provider")

    def test_existing_local_account_merged_after_user_verified_email(self):
        self.configure_mail()
        account = self.active_account(login="local", email="alice@example.com")
        pending = asyncio.run(complete_sso_login(
            self.store, self.main, self.identity(subject="sub-user-verified", email=None, verified=False),
        ))
        self.assertEqual(pending["path"], "email_verify")
        self.assertEqual(self.events("sso_email_required")[0]["detail"]["reason"], "email_missing")
        request = self.rows("SELECT * FROM admin_sso_email_requests")[0]
        sso_email.request_verification(self.store, pending["ticket"], "Alice@Example.com")
        token = self.sso_email_token(request["id"])
        consumed = sso_email.consume_verification(self.store, token)
        identity = ProviderIdentity(
            provider=consumed["provider"], subject=consumed["external_subject"],
            email=consumed["email"], email_verified=True,
        )
        result = asyncio.run(complete_sso_login_with_email(
            self.store, self.main, identity, consumed["email"], email_source="user_verified",
        ))
        self.assertEqual(result["path"], "merge")
        self.assertEqual(result["account"]["id"], account["id"])
        self.assertEqual(self.store.get_account_identity("dingtalk", "sub-user-verified")["account_id"], account["id"])
        success = self.events("sso_login_success")[0]
        self.assertEqual(success["detail"]["path"], "merge")
        self.assertEqual(success["detail"]["email_source"], "user_verified")
        self.assertEqual(success["detail"]["merge_method"], "email")

    def test_bound_identity_login_ignores_missing_or_unverified_email(self):
        account = self.active_account(email="alice@example.com")
        self.store.create_account_identity("dingtalk", "sub-bound", account["id"])
        for identity in (
            self.identity(subject="sub-bound", email=None, verified=False),
            self.identity(subject="sub-bound", email="", verified=False),
        ):
            with self.subTest(email=identity.email):
                result = asyncio.run(complete_sso_login(self.store, self.main, identity))
                self.assertEqual(result["path"], "bound")
                self.assertEqual(result["account"]["id"], account["id"])

    def test_disabled_existing_account_blocks_email_merge(self):
        account = self.active_account(login="disabled-merge", email="alice@example.com")
        conn = sqlite3.connect(self.admin_db)
        conn.execute("UPDATE admin_accounts SET status='disabled' WHERE id=?", (account["id"],))
        conn.commit()
        conn.close()
        with self.assertRaises(AuthError) as ctx:
            asyncio.run(complete_sso_login(
                self.store, self.main, self.identity(subject="sub-disabled-merge"),
            ))
        self.assertEqual(ctx.exception.code, "sso_account_disabled")
        self.assertEqual(ctx.exception.status, 403)
        self.assertIsNone(self.store.get_account_identity("dingtalk", "sub-disabled-merge"))
        denied = self.events("sso_login_denied")[0]
        self.assertEqual(denied["detail"]["reason"], "account_disabled")
        self.assertEqual(denied["target_account_id"], account["id"])

    def test_existing_account_with_same_provider_identity_conflict_fails_closed(self):
        account = self.active_account(login="conflict-local", email="alice@example.com")
        self.store.create_account_identity(
            "dingtalk", "sub-other", account["id"], email_at_provider="other@example.com",
            verified_at="2026-12-22T00:00:00Z",
        )
        with self.assertRaises(AuthError) as ctx:
            asyncio.run(complete_sso_login(
                self.store, self.main, self.identity(subject="sub-new-merge"),
            ))
        self.assertEqual(ctx.exception.code, "sso_account_link_conflict")
        self.assertEqual(ctx.exception.status, 409)
        self.assertIsNone(self.store.get_account_identity("dingtalk", "sub-new-merge"))
        denied = self.events("sso_login_denied")[0]
        self.assertEqual(denied["detail"]["reason"], "identity_account_conflict")
        self.assertNotIn("sub-new-merge", json.dumps(denied, ensure_ascii=False))
        self.assertNotIn("alice@example.com", json.dumps(denied, ensure_ascii=False))

    def test_identity_binding_race_maps_to_link_conflict(self):
        self.active_account(login="race-local", email="alice@example.com")
        from server.onboarding.identities import IdentityBindingService
        with mock.patch.object(
            IdentityBindingService, "bind_identity",
            side_effect=AuthError("identity_already_bound", 409, "外部身份已绑定其他账号。"),
        ):
            with self.assertRaises(AuthError) as ctx:
                asyncio.run(complete_sso_login(
                    self.store, self.main, self.identity(subject="sub-race"),
                ))
        self.assertEqual(ctx.exception.code, "sso_account_link_conflict")
        self.assertEqual(ctx.exception.status, 409)
        denied = self.events("sso_login_denied")[0]
        self.assertEqual(denied["detail"]["reason"], "identity_already_bound")

    def test_pending_info_valid_expired_and_invalid_ticket(self):
        pending = sso_email.create_pending_request(
            self.store, self.identity(subject="sub-pending", email=None, verified=False),
        )
        info = sso_email.pending_info(self.store, pending["ticket"])
        self.assertEqual(
            set(info), {"valid", "provider", "expires_at"},
        )
        self.assertTrue(info["valid"])
        self.assertEqual(info["provider"], "dingtalk")
        self.assertEqual(info["expires_at"], pending["expires_at"])
        self.assertEqual(sso_email.pending_info(self.store, "nope"), {"valid": False, "reason": "invalid"})
        self.assertEqual(sso_email.pending_info(self.store, ""), {"valid": False, "reason": "invalid"})
        self.assertEqual(sso_email.pending_info(self.store, None), {"valid": False, "reason": "invalid"})
        self.clock.t += 601
        self.assertEqual(sso_email.pending_info(self.store, pending["ticket"]), {"valid": False, "reason": "expired"})
        with self.assertRaises(AuthError) as ctx:
            sso_email.request_verification(self.store, pending["ticket"], "alice@example.com")
        self.assertEqual(ctx.exception.code, "sso_email_ticket_expired")
        self.assertEqual(self.store.cleanup_expired_sso_email_requests(), 1)

    def test_request_verification_rejects_invalid_email_without_issuing_token(self):
        pending = sso_email.create_pending_request(
            self.store, self.identity(subject="sub-invalid-email", email=None, verified=False),
        )
        for bad in ("", "not-an-email", "a@", None, 123):
            with self.subTest(bad=bad):
                with self.assertRaises(AuthError) as ctx:
                    sso_email.request_verification(self.store, pending["ticket"], bad)
                self.assertEqual(ctx.exception.code, "invalid_email")
                self.assertEqual(ctx.exception.status, 422)
        row = self.rows("SELECT * FROM admin_sso_email_requests")[0]
        self.assertIsNone(row["email"])
        self.assertIsNone(row["token_hash"])
        self.assertEqual(row["send_count"], 0)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM admin_mail_deliveries")[0][0], 0)
        self.assertFalse(self.events("sso_email_verification_sent"))

    def test_resend_invalidates_previous_token_and_consumes_once(self):
        self.configure_mail()
        pending = sso_email.create_pending_request(
            self.store, self.identity(subject="sub-resend", email=None, verified=False),
        )
        request = self.rows("SELECT * FROM admin_sso_email_requests")[0]
        sso_email.request_verification(self.store, pending["ticket"], "first@example.com")
        first_token = self.sso_email_token(request["id"])
        sso_email.request_verification(self.store, pending["ticket"], "second@example.com")
        second_token = self.sso_email_token(request["id"])
        row = self.rows("SELECT * FROM admin_sso_email_requests")[0]
        self.assertEqual(row["email"], "second@example.com")
        self.assertEqual(row["send_count"], 2)
        self.assertNotEqual(first_token, second_token)
        with self.assertRaises(AuthError) as ctx:
            sso_email.consume_verification(self.store, first_token)
        self.assertEqual(ctx.exception.code, "sso_email_invalid")
        consumed = sso_email.consume_verification(self.store, second_token)
        self.assertEqual(consumed["email"], "second@example.com")
        self.assertEqual(consumed["attempts"], 1)
        with self.assertRaises(AuthError) as ctx:
            sso_email.consume_verification(self.store, second_token)
        self.assertEqual(ctx.exception.code, "sso_email_used")
        self.assertEqual(sso_email.pending_info(self.store, pending["ticket"])["reason"], "invalid")

    def test_request_verification_send_limit(self):
        self.configure_mail()
        pending = sso_email.create_pending_request(
            self.store, self.identity(subject="sub-limit", email=None, verified=False),
        )
        for _ in range(sso_email.SSO_EMAIL_MAX_SENDS):
            result = sso_email.request_verification(self.store, pending["ticket"], "limit@example.com")
            self.assertTrue(result["ok"])
        with self.assertRaises(AuthError) as ctx:
            sso_email.request_verification(self.store, pending["ticket"], "limit@example.com")
        self.assertEqual(ctx.exception.code, "too_many_attempts")
        self.assertEqual(ctx.exception.status, 429)
        row = self.rows("SELECT * FROM admin_sso_email_requests")[0]
        self.assertEqual(row["send_count"], 5)

    def test_verification_token_expiry(self):
        self.configure_mail()
        pending = sso_email.create_pending_request(
            self.store, self.identity(subject="sub-exp", email=None, verified=False),
        )
        request = self.rows("SELECT * FROM admin_sso_email_requests")[0]
        sso_email.request_verification(self.store, pending["ticket"], "exp@example.com", ttl_seconds=60)
        token = self.sso_email_token(request["id"])
        self.clock.t += 61
        with self.assertRaises(AuthError) as ctx:
            sso_email.consume_verification(self.store, token)
        self.assertEqual(ctx.exception.code, "sso_email_expired")
        self.assertEqual(ctx.exception.status, 400)

    def test_mail_failure_fails_closed_without_returning_link_or_token(self):
        pending = sso_email.create_pending_request(
            self.store, self.identity(subject="sub-mail-fail", email=None, verified=False),
        )
        request = self.rows("SELECT * FROM admin_sso_email_requests")[0]
        with mock.patch.object(mail, "enqueue_system_mail", side_effect=RuntimeError("smtp down")):
            with self.assertRaises(AuthError) as ctx:
                sso_email.request_verification(self.store, pending["ticket"], "fail@example.com")
        self.assertEqual(ctx.exception.code, "sso_email_delivery_unavailable")
        self.assertEqual(ctx.exception.status, 503)
        self.assertNotIn("token", str(ctx.exception).lower())
        self.assertNotIn("fail@example.com", str(ctx.exception))
        failed = self.events("sso_email_verification_failed")[0]
        self.assertEqual(failed["result"], "failed")
        self.assertEqual(failed["detail"]["reason"], "mail_unavailable")
        self.assertEqual(failed["detail"]["request_id"], request["id"])
        self.assertNotIn("fail@example.com", json.dumps(failed["detail"], ensure_ascii=False))
        self.assertNotIn("token", json.dumps(failed["detail"], ensure_ascii=False).lower())
        self.assertFalse(self.events("sso_email_verification_sent"))
        row = self.rows("SELECT * FROM admin_sso_email_requests")[0]
        self.assertIsNotNone(row["token_hash"])
        self.assertEqual(row["send_count"], 1)

    def test_mail_delivery_failed_status_fails_closed(self):
        self.configure_mail()
        pending = sso_email.create_pending_request(
            self.store, self.identity(subject="sub-mail-status", email=None, verified=False),
        )
        request = self.rows("SELECT * FROM admin_sso_email_requests")[0]
        with mock.patch.object(
            mail, "enqueue_system_mail", return_value={"id": "mdl-1", "status": "failed"},
        ):
            with self.assertRaises(AuthError) as ctx:
                sso_email.request_verification(self.store, pending["ticket"], "status@example.com")
        self.assertEqual(ctx.exception.code, "sso_email_delivery_unavailable")
        failed = self.events("sso_email_verification_failed")[0]
        self.assertEqual(failed["detail"]["reason"], "mail_delivery_failed")
        self.assertEqual(failed["detail"]["request_id"], request["id"])

    def test_sso_email_delivery_audit_detail_stays_in_whitelist(self):
        self.configure_mail()
        pending = sso_email.create_pending_request(
            self.store, self.identity(subject="sub-audit-email", email=None, verified=False),
        )
        sso_email.request_verification(self.store, pending["ticket"], "audit-email@example.com")
        rows = self.rows(
            "SELECT event, result, detail FROM admin_auth_events WHERE event LIKE 'sso_email_%'"
        )
        self.assertGreaterEqual(len(rows), 1)
        for row in rows:
            detail = json.loads(row["detail"] or "{}")
            self.assertTrue(set(detail) <= _AUDIT_DETAIL_WHITELIST, detail)
            rendered = json.dumps(detail, ensure_ascii=False)
            self.assertNotIn("audit-email@example.com", rendered)
            self.assertNotIn("sub-audit-email", rendered)
            self.assertNotIn(pending["ticket"], rendered)
            for value in detail.values():
                self.assertIn(type(value), (str, int, bool, type(None)))

    def test_user_supplied_email_still_subject_to_domain_policy(self):
        self.configure_mail()
        pending = asyncio.run(complete_sso_login(
            self.store, self.main, self.identity(subject="sub-other-domain", email=None, verified=False),
        ))
        request = self.rows("SELECT * FROM admin_sso_email_requests")[0]
        sso_email.request_verification(self.store, pending["ticket"], "user@other.com")
        token = self.sso_email_token(request["id"])
        consumed = sso_email.consume_verification(self.store, token)
        identity = ProviderIdentity(
            provider=consumed["provider"], subject=consumed["external_subject"],
            email=consumed["email"], email_verified=True,
        )
        with self.assertRaises(AuthError) as ctx:
            asyncio.run(complete_sso_login_with_email(
                self.store, self.main, identity, consumed["email"], email_source="user_verified",
            ))
        self.assertEqual(ctx.exception.code, "sso_login_denied")
        self.assertEqual(self.events("sso_login_denied")[0]["detail"]["reason"], "domain_not_allowed")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM admin_accounts")[0][0], 0)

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
        self.assertEqual(ctx.exception.status, 403)
        denied = self.events("sso_login_denied")
        self.assertEqual(denied[0]["detail"]["reason"], "account_disabled")
        self.assertEqual(denied[0]["target_account_id"], account["id"])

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


    # ── M17.17 start_sso_flow 参数边界与事务清理 ─────────────────────
    def test_start_sso_flow_rejects_invalid_kind_redirect_uri_and_provider_id(self):
        adapter = StubAdapter()
        cases = [
            (adapter, {"kind": "bogus", "redirect_uri": "https://admin.example.com/cb"}, "invalid_sso_transaction", 400),
            (adapter, {"kind": "bind", "redirect_uri": "https://admin.example.com/cb"}, "invalid_sso_transaction", 400),
            (adapter, {"kind": "bind", "account_id": "", "redirect_uri": "https://admin.example.com/cb"}, "invalid_sso_transaction", 400),
            (adapter, {"redirect_uri": ""}, "sso_public_url_missing", 400),
            (adapter, {"redirect_uri": "   "}, "sso_public_url_missing", 400),
            (adapter, {"redirect_uri": None}, "sso_public_url_missing", 400),
            (SimpleNamespace(provider_id=None), {"redirect_uri": "https://admin.example.com/cb"}, "sso_provider_not_configured", 404),
            (SimpleNamespace(provider_id=""), {"redirect_uri": "https://admin.example.com/cb"}, "sso_provider_not_configured", 404),
            (SimpleNamespace(), {"redirect_uri": "https://admin.example.com/cb"}, "sso_provider_not_configured", 404),
        ]
        for target_adapter, kwargs, code, status in cases:
            with self.subTest(code=code, kwargs=kwargs):
                with self.assertRaises(AuthError) as ctx:
                    start_sso_flow(self.store, target_adapter, **kwargs)
                self.assertEqual(ctx.exception.code, code)
                self.assertEqual(ctx.exception.status, status)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM admin_sso_transactions")[0][0], 0)

    def test_start_sso_flow_clamps_ttl_and_derives_csrf_binding(self):
        adapter = StubAdapter()
        base = self.clock.t
        now = int(base)
        cases = [(1, 60), (0, 60), (-50, 60), (59, 60), (60, 60), (300, 300), (600, 600), (601, 600), (99999, 600)]
        for ttl, expected in cases:
            with self.subTest(ttl=ttl):
                self.clock.t = base
                result = start_sso_flow(
                    self.store,
                    adapter,
                    redirect_uri="https://admin.example.com/api/auth/sso/dingtalk/callback",
                    ttl_seconds=ttl,
                )
                self.assertEqual(result["expires_at"], now + expected)
                state = adapter.last_state
                self.assertTrue(state)
                self.assertEqual(len(result["csrf_binding"]), 64)
                self.assertEqual(result["csrf_binding"], _csrf_binding(state))
                self.assertEqual(
                    result["csrf_binding"],
                    hashlib.sha256(("sso-csrf:" + state).encode("utf-8")).hexdigest(),
                )
                self.assertNotEqual(result["csrf_binding"], state)
                self.assertNotIn(state, result["csrf_binding"])
                self.assertNotIn("state", result)
                self.assertEqual(
                    set(result),
                    {"authorization_url", "expires_at", "transaction_id", "csrf_binding"},
                )
                stored = self.rows(
                    "SELECT * FROM admin_sso_transactions WHERE id=?", (result["transaction_id"],)
                )[0]
                self.assertEqual(stored["expires_at"], now + expected)
                self.assertEqual(stored["kind"], "login")
                self.assertNotIn(state, json.dumps(dict(stored), ensure_ascii=False))

    def test_start_sso_flow_cleans_expired_transactions_before_creating_new(self):
        now = int(self.clock.t)
        expired_hash = hashlib.sha256(b"expired-state").hexdigest()
        live_hash = hashlib.sha256(b"live-state").hexdigest()
        self.store.create_sso_transaction(
            "dingtalk", expired_hash,
            redirect_uri="https://admin.example.com/api/auth/sso/dingtalk/callback",
            kind="login", expires_at=now - 1,
        )
        self.store.create_sso_transaction(
            "dingtalk", live_hash,
            redirect_uri="https://admin.example.com/api/auth/sso/dingtalk/callback",
            kind="login", expires_at=now + 300,
        )
        self.assertEqual(self.rows("SELECT COUNT(*) FROM admin_sso_transactions")[0][0], 2)
        adapter = StubAdapter()
        result = start_sso_flow(
            self.store, adapter,
            redirect_uri="https://admin.example.com/api/auth/sso/dingtalk/callback",
        )
        rows = self.rows("SELECT state_hash FROM admin_sso_transactions")
        hashes = {row["state_hash"] for row in rows}
        self.assertNotIn(expired_hash, hashes)
        self.assertIn(live_hash, hashes)
        self.assertIn(hashlib.sha256(adapter.last_state.encode()).hexdigest(), hashes)
        self.assertEqual(len(rows), 2)
        self.assertEqual(result["expires_at"], now + 300)

    # ── M17.22 complete_sso_bind 冲突分支与审计 ────────────────────────
    def _bind_events(self, event="sso_login_denied"):
        return [e for e in self.events(event) if e.get("method") == "sso"]

    def test_complete_sso_bind_conflict_branches_write_whitelisted_audit(self):
        account_a = self.active_account(login="bind-a", email="binda@example.com")
        account_b = self.active_account(login="bind-b", email="bindb@example.com")
        disabled = self.active_account(login="bind-off", email="bindoff@example.com")
        conn = sqlite3.connect(self.admin_db)
        conn.execute("UPDATE admin_accounts SET status='disabled' WHERE id=?", (disabled["id"],))
        conn.commit()
        conn.close()

        with self.assertRaises(AuthError) as ctx:
            complete_sso_bind(
                self.store, self.identity(subject="sub-disabled"), disabled["id"],
                actor_id=account_a["id"],
            )
        self.assertEqual(ctx.exception.code, "sso_account_disabled")
        self.assertEqual(ctx.exception.status, 403)

        first = complete_sso_bind(
            self.store, self.identity(subject="sub-shared"), account_a["id"], actor_id=account_a["id"]
        )
        self.assertEqual(first["account_id"], account_a["id"])
        self.assertEqual(self.events("identity_bind")[0]["detail"]["provider"], "dingtalk")

        with self.assertRaises(AuthError) as ctx:
            complete_sso_bind(
                self.store, self.identity(subject="sub-shared"), account_b["id"], actor_id=account_b["id"]
            )
        self.assertEqual(ctx.exception.code, "identity_already_bound")
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(self.store.list_account_identities(account_b["id"]), [])

        with self.assertRaises(AuthError) as ctx:
            complete_sso_bind(
                self.store, self.identity(subject="sub-other"), account_a["id"], actor_id=account_a["id"]
            )
        self.assertEqual(ctx.exception.code, "identity_account_conflict")
        self.assertEqual(ctx.exception.status, 409)

        # 同账号重复绑定同一身份幂等：返回现有绑定，不新增绑定与拒绝审计。
        denied_before = len(self._bind_events("sso_login_denied"))
        bind_before = len(self.events("identity_bind"))
        repeated = complete_sso_bind(
            self.store, self.identity(subject="sub-shared"), account_a["id"], actor_id=account_a["id"]
        )
        self.assertEqual(repeated["account_id"], account_a["id"])
        self.assertEqual(len(self.store.list_account_identities(account_a["id"])), 1)
        self.assertEqual(len(self.events("identity_bind")), bind_before)
        self.assertEqual(len(self._bind_events("sso_login_denied")), denied_before)

        denied = sorted(self._bind_events("sso_login_denied"), key=lambda e: e["id"])
        reasons = [e["detail"].get("reason") for e in denied]
        self.assertEqual(
            reasons, ["account_disabled", "identity_already_bound", "identity_account_conflict"]
        )
        expected_subjects = {
            "account_disabled": "sub-disabled",
            "identity_already_bound": "sub-shared",
            "identity_account_conflict": "sub-other",
        }
        for event in denied:
            detail = event["detail"]
            self.assertTrue(set(detail) <= _AUDIT_DETAIL_WHITELIST)
            reason = detail["reason"]
            self.assertEqual(detail["provider"], "dingtalk")
            self.assertEqual(detail["subject_digest"], subject_digest(expected_subjects[reason]))
            rendered = json.dumps(event, ensure_ascii=False)
            self.assertNotIn(expected_subjects[reason], rendered)
            for forbidden in ("access_token", "refresh_token", "id_token", "authorization_code", "token_hash", "password"):
                self.assertNotIn(forbidden, rendered)

    def test_unbind_last_login_method_failure_is_audited_without_raw_subject(self):
        result = asyncio.run(complete_sso_login(
            self.store, self.main, self.identity(subject="sub-new", email="new@example.com"),
            change_flow_module=RecordingChangeFlow(),
        ))
        account_id = result["account"]["id"]
        events_before = len(self.events("identity_unbind"))
        with self.assertRaises(AuthError) as ctx:
            unbind_sso_identity(
                self.store, account_id, "dingtalk",
                actor_id="admin-audit", source_ip="203.0.113.9", user_agent="pytest-agent",
            )
        self.assertEqual(ctx.exception.code, "last_login_method")
        self.assertEqual(ctx.exception.status, 409)
        events = self.events("identity_unbind")
        self.assertEqual(len(events), events_before + 1)
        event = events[0]
        self.assertEqual(event["result"], "failed")
        self.assertEqual(event["actor_id"], "admin-audit")
        self.assertEqual(event["target_account_id"], account_id)
        self.assertEqual(
            event["detail"],
            {
                "provider": "dingtalk",
                "subject_digest": subject_digest("sub-new"),
                "reason": "last_login_method",
            },
        )
        self.assertTrue(set(event["detail"]) <= _AUDIT_DETAIL_WHITELIST)
        rendered = json.dumps(event, ensure_ascii=False)
        self.assertNotIn("sub-new", rendered)
        self.assertNotIn("new@example.com", rendered)
        self.assertEqual(len(self.store.list_account_identities(account_id)), 1)

    def test_invite_path_disabled_account_writes_sso_login_denied(self):
        account = self.active_account(login="invited", email="invited@example.com")
        disabled = {**account, "status": "disabled"}
        mocked = mock.AsyncMock(return_value={
            "account": disabled, "provisioning": "applied", "job_id": None,
        })
        with mock.patch("server.onboarding.sso.accept_invitation_for_identity", new=mocked):
            with self.assertRaises(AuthError) as ctx:
                asyncio.run(complete_sso_login(
                    self.store, self.main,
                    self.identity(subject="sub-disabled-invite", email="invited@example.com"),
                ))
        self.assertEqual(ctx.exception.code, "sso_account_disabled")
        self.assertEqual(ctx.exception.status, 403)
        denied = self._bind_events("sso_login_denied")
        self.assertEqual(denied[0]["detail"]["reason"], "account_disabled")
        self.assertEqual(denied[0]["target_account_id"], account["id"])
        self.assertTrue(set(denied[0]["detail"]) <= _AUDIT_DETAIL_WHITELIST)
        rendered = json.dumps(denied[0], ensure_ascii=False)
        self.assertNotIn("sub-disabled-invite", rendered)
        self.assertEqual(self.store.list_account_identities(account["id"]), [])

    def test_sso_session_records_via_sso(self):
        result = asyncio.run(complete_sso_login(
            self.store, self.main, self.identity(subject="sub-via", email="via@example.com"),
            change_flow_module=RecordingChangeFlow(),
        ))
        self.assertEqual(result["session"]["via"], "sso")
        resolved = self.store.resolve_session(result["session"]["token"])
        self.assertEqual(resolved["via"], "sso")
        sessions = self.store.list_sessions(result["account"]["id"])
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["via"], "sso")

    def test_safe_audit_detail_whitelist_strips_sensitive_fields(self):
        filtered = _safe_audit_detail({
            "provider": "dingtalk",
            "subject_digest": subject_digest("sub-raw"),
            "reason": "denied",
            "code": "sso_callback_invalid",
            "retryable": True,
            "account_id": 123,
            "access_token": "access-secret",
            "refresh_token": "refresh-secret",
            "id_token": "id-secret",
            "token": "tok-secret",
            "token_hash": "hash-secret",
            "password": "pw-secret",
            "authorization_code": "code-secret",
            "state": "state-secret",
            "subject": "sub-raw",
            "nested": {"access_token": "nested-secret"},
            "long": "x" * 500,
        })
        self.assertEqual(filtered, {
            "provider": "dingtalk",
            "subject_digest": subject_digest("sub-raw"),
            "reason": "denied",
            "code": "sso_callback_invalid",
            "retryable": True,
            "account_id": 123,
        })
        rendered = json.dumps(filtered, ensure_ascii=False)
        for secret in (
            "access-secret", "refresh-secret", "id-secret", "tok-secret", "hash-secret",
            "pw-secret", "code-secret", "state-secret", "sub-raw", "nested-secret",
        ):
            self.assertNotIn(secret, rendered)
        self.assertIsNone(_safe_audit_detail(None))
        self.assertIsNone(_safe_audit_detail({"only_sensitive": "x"}))
        # 长字符串截断到 200。
        self.assertEqual(_safe_audit_detail({"reason": "r" * 500})["reason"], "r" * 200)

    def test_generated_sso_audit_events_only_use_whitelisted_detail(self):
        account = self.active_account(login="audit", email="alice@example.com")
        self.store.create_account_identity(
            "dingtalk", "sub-1", account["id"], email_at_provider="alice@example.com",
            verified_at="2026-12-22T00:00:00Z",
        )
        asyncio.run(complete_sso_login(self.store, self.main, self.identity()))
        with self.assertRaises(AuthError):
            asyncio.run(complete_sso_login(
                self.store, self.main, self.identity(subject="sub-2", email="x@other.com"),
            ))
        pending = asyncio.run(complete_sso_login(
            self.store, self.main, self.identity(subject="sub-3", email="y@example.com", verified=False),
        ))
        self.assertEqual(pending["path"], "email_verify")
        self.active_account(login="conflict", email="conflict@example.com")
        asyncio.run(complete_sso_login(
            self.store, self.main, self.identity(subject="sub-4", email="conflict@example.com"),
        ))
        disabled = self.active_account(login="disabled-audit", email="disabled@example.com")
        conn = sqlite3.connect(self.admin_db)
        conn.execute("UPDATE admin_accounts SET status='disabled' WHERE id=?", (disabled["id"],))
        conn.commit()
        conn.close()
        with self.assertRaises(AuthError):
            asyncio.run(complete_sso_login(
                self.store, self.main, self.identity(subject="sub-5", email="disabled@example.com"),
            ))
        rows = self.rows("SELECT event, result, detail FROM admin_auth_events WHERE method='sso'")
        self.assertGreaterEqual(len(rows), 6)
        sensitive_values = (
            "access_token", "refresh_token", "id_token", "authorization_code",
            "token_hash", "sub-1", "sub-2", "sub-3", "sub-4", "sub-5",
            "alice@example.com", "conflict@example.com", "disabled@example.com",
            pending["ticket"],
        )
        for row in rows:
            detail = json.loads(row["detail"] or "{}")
            self.assertTrue(set(detail) <= _AUDIT_DETAIL_WHITELIST, detail)
            rendered = json.dumps(detail, ensure_ascii=False)
            for sensitive in sensitive_values:
                self.assertNotIn(sensitive, rendered)
            for value in detail.values():
                self.assertIn(type(value), (str, int, bool, type(None)))


class StubAdapter:
    """可控 provider_id 与 state 记录的最小适配器。"""

    def __init__(self, provider_id: str = "dingtalk"):
        self.provider_id = provider_id
        self.last_state = None
        self.last_redirect_uri = None

    def authorization_url(self, *, state, redirect_uri, nonce=None, code_challenge=None):
        self.last_state = state
        self.last_redirect_uri = redirect_uri
        return f"https://provider.example/auth?state={state}&redirect_uri={redirect_uri}"



if __name__ == "__main__":
    unittest.main()
